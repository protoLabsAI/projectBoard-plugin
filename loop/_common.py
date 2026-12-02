"""The orchestration loop — the deterministic state machine around the spine.

A background surface (ADR 0018 ``register_surface``) that pulls ``ready`` features
and drives each: worktree → coder → PR → review. It is the ONLY thing that moves a
feature forward through the build states; ``done`` it never sets — that is the
merge webhook (``api.record_merge``), the single external edge (invariant #2).

    ready ──claim──▶ in_progress
       worktree add  →  delegate_to(coder) in worktree  →  push + gh pr create
       │                       [finally: reap coder subprocess]
       └──▶ in_review  ──delegate_to(reviewer)──▶  (CI + review on the PR)
                 │
   merge webhook ▼                 CI fail ▼                 any failure ▼
   /merge poll                in_progress (bounce)     blocked (flag + reason)
              done

CI status arrives out-of-band via the board API (``api.py``). ``done`` is set by
the merge webhook (``api.record_merge``) — or, when no public webhook URL is
reachable, by the loop's **PR reconcile** (``merge_poll``), which asks ``gh`` for
each ``in_review`` PR's state and drives the terminal edges: merged → done (the same
idempotent edge), closed-unmerged → blocked. Up to ``max_concurrent`` features build
concurrently, each in its own worktree.

**coder.solve() board seam (ADR 0064 P2, opt-in, see ``coder_seam.py``).** On a
fresh build (not a keep-worktree/CI-bounce re-dispatch), when the `coder` plugin is
importable AND the feature has acceptance criteria AND a runnable acceptance-test
command is configured, ``delegate_to(coder)`` is replaced by
``coder_seam.dispatch()`` — an execution-grounded ladder (greedy → best-of-k →
tree-search) that runs the feature's acceptance tests in real candidate worktrees
and gates on them actually PASSING, never an LLM judge. It composes WITH the
`coders`-map tier ladder below (search happens WITHIN a tier; a search that never
passes is a capability failure that escalates/blocks exactly like a no-diff
dispatch). Missing any of the three gates ⇒ honest degrade to the single shot above.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import types
from collections.abc import Callable

from .. import (
    _TERMINAL_STATES,
    br_fetch,
    coder_seam,
    config,
    health,
    release_freeze,
    setup_check,
    work_snapshot,
    worktree,
)
from .. import gates as publish_gates

# Shared with the solve oracle; coder_seam never imports the loop.
from ..coder_seam import _GATE_NOT_FOUND_EXITS, _MISSING_CMD_RE, _missing_gate_command_hint
from ..failures import (
    DESIGN_BLOCK_CLASS,
    HOST_DISK_CLASS,
    ORACLE_MISSING_CLASS,
    ORACLE_TIMEOUT_CLASS,
    PRE_MODEL_DISPATCH_CLASS,
    PREFLIGHT_HOLD_CLASS,
    STRANDED_WORK_CLASS,
    TOO_WIDE_CLASS,
    classify,
    is_pre_model_dispatch_failure,
)
from ..projects import canonical_tier
from ..projects import default_project as resolve_default_project
from ..projects import resolve_projects
from .. import store as store_mod
from ..store import (
    BR_FAILURES,
    AlreadyDelivered,
    BoardError,
    LABEL_BLOCKED,
    LABEL_CHANGES_REQUESTED,
    LABEL_IN_REVIEW,
    LABEL_MERGED_VERIFIED_PREFIX,
    LABEL_REVIEW_CLEAN,
    LABEL_REVIEW_PENDING,
    LABEL_REVIEWED_HEAD_PREFIX,
    LABEL_TASK,
    _REQ_HEADING_RE,
    _REQ_LINE_RE,
    _all_items_declined,
    _all_items_disposed,
    apply_requirement_dispositions,
    budgets_from_labels,
    coder_timeout_from_labels,
    escalation_enabled,
    get_store,
    knob_bool,
    merge_posture,
    parse_requirement_dispositions,
    reconfigure_cached_store,
    resolve_difficulty_tiers,
    unparsed_requirement_lines,
)

log = logging.getLogger("protoagent.plugins.project_board")

# The merged-state verdict stamp (#131) rides a ``merged-verified:<sha>`` LABEL, and
# beads caps labels at 50 chars. The 16-char prefix + a full 40-char sha = 56 chars, so
# EVERY real write died VALIDATION_FAILED (#135) — the stamp #132 promised was silently
# never written (the fake-``_run`` unit tests accepted any label and hid it). A 12-char
# short sha (28 chars total) fits with room to spare and still uniquely identifies an
# origin/<base> commit (git's own default abbreviation). The read-back comparison in
# ``_verify_merged_state`` truncates the live origin/<base> to the SAME width so the
# ``stamped == current`` currency check stays exact.
_MERGED_VERIFIED_SHA_LEN = 12

# Consecutive merged-state re-verifies of one card that may hit INFRA (a failed
# `setup_cmd` install, or a gate run over a broken dependency tree) before the loop stops
# retrying: each infra run is retried next poll without a stamp or a budget unit, and the
# Nth surfaces one clearly-labelled INFRA warning (log + card comment) and records the
# run as a no-verdict one — stamped like a timed-out gate, one merged-verify unit spent —
# so a project whose install is broken does not reinstall every poll forever.
_MERGED_VERIFY_INFRA_MAX = 3

# The auto-merge blocker phrase for a repo mid-release (release_freeze.py). The merge
# edge records the hold under it; the listing reads the hold back as
# `held: release freeze (<evidence>)`.
RELEASE_FREEZE_BLOCKER = "release freeze"

# The claim-scan skip reason for a ready card whose publish gates (`waits_for`, gates.py)
# are not all met. Not a livelock: the card is waiting on the outside world, visibly.
WAITING_ON_PUBLISH = "waiting-on-publish"

# The review-verdict head stamp (#328) rides a ``reviewed-head:<sha>`` LABEL under the
# SAME 50-char beads label cap that forced ``merged-verified:`` short (#135) — so the PR
# head sha is abbreviated to the same 12-char width, and the reconcile's stale-verdict
# check truncates the live head to this width before comparing (``stamped == current``
# stays exact only when both sides use the same abbreviation).
_REVIEWED_HEAD_SHA_LEN = 12

# The title the review gate renders its blocking-findings block under (``_render_findings``)
# and records on the bead alongside ``changes-requested`` (set_review_substate's ``note``).
# The #340 recovery scans the comment history for this anchor to re-derive the fix feedback
# a shutdown dropped from the in-memory ``_ci_feedback`` — so the two MUST stay in sync.
_REVIEW_FINDINGS_TITLE = "Review findings (blocking)"
# The diff the review gate grounds findings against (#381) must be the WHOLE diff — the
# prompt-sized default would make a hunk past the cut look absent and demote a real
# finding. Large enough that a truncated diff means a genuinely huge PR, which the gate
# then declines to ground at all rather than judging from a fragment.
_GROUNDING_DIFF_MAX_CHARS = 400_000


# After this many consecutive failed reap attempts for the same worktree path, stop
# logging at WARNING and downgrade to DEBUG to avoid log spam (e.g. 464 lines for
# one stuck path — the bug this constant defends against).
_REAP_WARN_CAP = 5

# The block-reason prefix a preflight hold stamps on a card (#90) — the marker boot
# recovery scans for (#186). The holds live in the loop's in-memory `_preflight_held`,
# which dies with the process: without this marker a restart could never tell its own
# holds from an operator's blocks, and the cards would stay held forever (blocked cards
# are invisible to both `_ready_projects` and a fresh `_preflight_state`).
PREFLIGHT_BLOCK_PREFIX = "gate preflight failed"
# What moves a card under a preflight hold (#3585): nothing on the card. Its project's gate
# must run on clean base again, and then the loop lifts the hold itself.
PREFLIGHT_HOLD_STEP = (
    "fix the project's gate environment (local_gate_cmd); the loop releases the hold itself "
    "once the gate runs on clean base"
)
# `flag_blocked` records its reason as a `blocked: <reason>` bead comment (the same
# format retro.py mines); the LAST such comment is the card's CURRENT block reason.
_BLOCKED_COMMENT_RE = re.compile(r"^\s*blocked:\s*(.*)", re.I | re.S)


def _last_block_reason(feat: dict) -> str:
    """The most recent ``blocked: <reason>`` comment on a raw ``br`` dict — a card
    requeued and re-blocked carries older reasons too, and only the last one says why
    it is blocked NOW. Returns "" when no reason was ever recorded."""
    reason = ""
    for c in feat.get("comments") or []:
        text = (c.get("text") or c.get("body") or c.get("content") or "") if isinstance(c, dict) else str(c or "")
        m = _BLOCKED_COMMENT_RE.match(text.strip())
        if m:
            reason = m.group(1).strip()
    return reason


# ── external re-dispatch feedback bridge (the /review route → the loop) ──────────
# An adverse-review bounce POSTed to /features/{fid}/review is handled in the API
# router — a DIFFERENT object from the running loop (register() mounts both, so they
# share a process but not an instance). This dict is the seam between them: the
# router stashes the findings here and the loop drains them into its per-run
# ``_ci_feedback`` the next time it builds a dispatch prompt — the same lever the
# in-loop review gate writes directly. Keyed by feature id; briefs accumulate until dispatch.
#
# A plain module global here was reload-unstable (#256): a plugin reload re-imports
# this module as a FRESH object while the running loop keeps the old one, so the
# newly-mounted router wrote a NEW dict and the loop drained the old — the findings
# were silently stranded. The dict now lives on a process-stable ``sys.modules``
# data slot (the coder_seam #178 pattern, same as ``_drive_slot`` below), which a
# reload never replaces — every module instance binds the SAME dict. Shared, not
# copied: a copy would orphan the other instance's future writes all over again.
_FEEDBACK_SLOT_PREFIX = "project_board.review_feedback::"


def _feedback_slot():
    # The plugin-root package (`project_board` / the host's `protoagent_plugin_<id>`),
    # NOT the module's parent. loop.py used to live at `<root>.loop`, so its
    # `rsplit(".", 1)[0]` was the root; after the #268 split this module is
    # `<root>.loop._common`, so we take the first component to keep the SAME
    # process-stable slot key the monolith used (a reload must find the same slot).
    pkg = __name__.split(".")[0] if "." in __name__ else __name__
    name = _FEEDBACK_SLOT_PREFIX + pkg
    holder = sys.modules.get(name)
    if holder is None:
        holder = types.ModuleType(name)
        holder.__doc__ = (
            "Process-stable holder for project_board's queued review-bounce findings (#256) — data, not code."
        )
        holder.pending = {}
        holder = sys.modules.setdefault(name, holder)  # atomic install — see store._br_lock
    return holder


_PENDING_FEEDBACK: dict[str, str] = _feedback_slot().pending


def _queue_feedback(fid: str, text: str, message: str) -> None:
    text = str(text or "").strip()
    if not text:
        return
    brief = message + "\n\n" + text
    previous = _PENDING_FEEDBACK.get(fid, "")
    _PENDING_FEEDBACK[fid] = previous + "\n\n" + brief if previous else brief


def queue_review_feedback(fid: str, findings: str) -> None:
    """Stash an adverse-review bounce's ``findings`` so the loop leads ``fid``'s next
    dispatch prompt with them — the cross-instance sibling of the in-loop review
    gate's ``_ci_feedback`` write (``POST /features/{fid}/review`` calls this). Blank
    findings are a no-op (nothing to carry back)."""
    _queue_feedback(
        fid,
        findings,
        "An adverse code review REQUESTED CHANGES on your PR. Fix every finding "
        "below in the existing branch (the PR updates on push) — do not rewrite "
        "unrelated code.",
    )


def queue_ci_feedback(fid: str, ci_failure: str) -> None:
    """Stash concrete CI failure feedback for a bounced open-PR feature so the next
    dispatch fixes the existing branch. Blank feedback is a no-op; the public CI-fix
    route validates before calling this."""
    _queue_feedback(
        fid,
        ci_failure,
        "CI FAILED on your PR after review opened. Fix the failure below in the "
        "existing branch (the PR updates on push) — do not rewrite unrelated code.",
    )


_FEEDBACK_DELIVERED_PREFIX = "fix-round feedback delivered: "


def _undelivered_fix_feedback(board, fid: str) -> list[tuple[str, str]]:
    """Fresh history, with receipts for exact occurrences, not a moving watermark.

    Hash plus occurrence count distinguishes identical repeated bounces without
    optional comment IDs/timestamps. Concurrent bounces cannot be acknowledged
    by a receipt for an older snapshot. Read failures propagate.
    """
    delivered = set()
    queued = []
    occurrences = {}
    for text in board.feature_comments(fid):
        if text.startswith(_FEEDBACK_DELIVERED_PREFIX):
            try:
                ids = json.loads(text[len(_FEEDBACK_DELIVERED_PREFIX) :])
                if isinstance(ids, list) and all(isinstance(i, str) for i in ids):
                    delivered.update(ids)
            except ValueError:
                pass  # Malformed receipts do not prove delivery.
        for prefix in (store_mod.REVIEW_BOUNCE_PREFIX + ":", "CI fix requested:"):
            if not text.startswith(prefix):
                continue
            if text[len(prefix) :].strip():
                digest = hashlib.sha256(text.encode()).hexdigest()
                occurrences[digest] = occurrences.get(digest, 0) + 1
                queued.append((f"{digest}:{occurrences[digest]}", text))
            break
    return [(key, text) for key, text in queued if key not in delivered]


def has_undelivered_fix_feedback(board, fid: str) -> bool:
    """Whether the next dispatch owes this card an operator fix-round brief."""
    return bool(_undelivered_fix_feedback(board, fid) or _PENDING_FEEDBACK.get(fid))


def _parse_gate_files(raw: object) -> list[str]:
    """Read ``project_board.gate_files`` — the repo standing gate files (#108) that
    ride every coder prompt regardless of a card's ``files_to_modify``.

    Accepts a list/tuple of paths, or a single comma-/whitespace-separated string
    (so both ``["CHANGELOG.md", "docs/api.json"]`` and ``"CHANGELOG.md docs/api.json"``
    work — mirrors ``config.parse_env_passthrough``). Returns a de-duplicated list,
    order preserved. Missing/blank ⇒ empty (the documented default)."""
    if not raw:
        return []
    parts = raw.replace(",", " ").split() if isinstance(raw, str) else raw
    seen: dict[str, None] = {}
    for name in parts:
        name = str(name).strip()
        if name:
            seen.setdefault(name, None)
    return list(seen)


# ── auto gate resolution ────────────────────────────────────────────────────────
# The pre-PR gate is repo-specific, and hard-coding one repo's check steps into the
# orchestrator (or the operator's dispatch) rots two ways: the repo's CI changes and
# the transcription silently goes stale (green-locally / red-in-CI), or the same team
# is pointed at a DIFFERENT repo and the gate is simply wrong. So ``local_gate_cmd:
# "auto"`` asks the loop to DISCOVER the gate from the bound checkout.
#
# WHAT the gate is (and isn't): the coder's iterate-to-green loop, so it must be the
# FAST, HERMETIC, deterministic slice of CI — lint + typecheck + unit tests, runnable
# in a worktree in minutes with no services/secrets/matrix/image-builds. It is NOT a
# full-CI replica. A complex CI's heavy jobs (integration, cross-platform matrix,
# docker publish, release, deploy) stay CI-only; they run once on the PR as the human's
# merge gate, and anything the local slice missed comes back via the CI-bounce re-
# dispatch. So a repo with a big CI declares a dedicated ``gate`` target = that fast
# slice, distinct from a heavy ``ci`` — which is why ``gate`` is the top precedence.
#
# ECOSYSTEM-NEUTRAL: node is just one case. The contract is "declare ONE gate target
# your own CI also calls"; the runner is inferred from how the repo builds:
#   1. package.json script  gate / ci / check / verify   → ``pnpm run <name>``   (node)
#   2. Makefile / justfile   gate / ci / check target     → ``make <name>`` / ``just <name>``
#      (this is the path for Python / Rust / Go / anything — e.g. `make gate` =
#       `ruff check . && pytest -q`)
#   3. package.json present, none declared               → ``pnpm -r --if-present typecheck build test``
#   4. nothing recognized                                → "" (no gate; fail-open, warns)
# An explicit command always passes through unchanged; blank still means "no gate".
# Resolved once at construction (the coder only ever touches worktrees, so the bound
# checkout is a stable base); the deployment clones the repo before the loop starts.
_PNPM_INSTALL = "pnpm install --frozen-lockfile --prefer-offline"

# WHICH package manager, read from the LOCKFILE rather than assumed. A repo's lockfile is
# the authoritative statement of how it installs, and guessing wrong produces a gate that
# can never pass: `pnpm install --frozen-lockfile` in an npm-workspaces repo dies with
# ERR_PNPM_NO_LOCKFILE, which the fail-closed preflight then reads as "this project's gate
# is not runnable" and holds EVERY card in the project (observed 2026-08-31 — a whole
# board stalled on a repo whose only sin was using npm).
#
# (name, install, run-one, recursive-run) per manager. The recursive form is the no-declared
# -script fallback; a manager with no clean workspace-recursive flag gets None, and the
# caller degrades to "no gate discovered" — no gate is safer than a wrong one.
# pnpm stays the default when NO lockfile is present, so existing behaviour is untouched.
_NODE_PACKAGE_MANAGERS = (
    ("pnpm-lock.yaml", "pnpm", _PNPM_INSTALL, "pnpm run", "pnpm -r --if-present"),
    ("package-lock.json", "npm", "npm ci", "npm run", "npm run --workspaces --if-present"),
    ("yarn.lock", "yarn", "yarn install --frozen-lockfile", "yarn run", None),
    ("bun.lockb", "bun", "bun install --frozen-lockfile", "bun run", None),
    ("bun.lock", "bun", "bun install --frozen-lockfile", "bun run", None),
)


def _node_package_manager(repo_path: str):
    """``(install, run_one, recursive_run)`` for the repo's Node package manager, chosen by
    which lockfile is committed. Falls back to pnpm when no lockfile is present — that case
    is genuinely ambiguous and pnpm is the prior behaviour."""
    for lockfile, _name, install, run_one, recursive in _NODE_PACKAGE_MANAGERS:
        if os.path.isfile(os.path.join(repo_path, lockfile)):
            return install, run_one, recursive
    return _PNPM_INSTALL, "pnpm run", "pnpm -r --if-present"


# Precedence of DECLARED target names. ``gate`` first: it is the unambiguous "this is
# the pre-PR coder gate (the fast slice)", so a repo whose ``ci`` is the whole heavy
# suite can point coders at ``gate`` without the loop grabbing the heavy target.
_GATE_TARGET_NAMES = ("gate", "ci", "check", "verify")


def _resolve_gate_cmd(raw: str, repo_path: str) -> str:
    """Resolve ``local_gate_cmd``. Only the sentinel ``"auto"`` triggers discovery;
    an explicit command (or blank = no gate) is returned unchanged."""
    raw = (raw or "").strip()
    if raw != "auto":
        return raw
    pkg = os.path.join(repo_path, "package.json")
    if os.path.isfile(pkg):
        try:
            with open(pkg, encoding="utf-8") as fh:
                scripts = (json.load(fh) or {}).get("scripts", {}) or {}
        except (OSError, ValueError):
            scripts = {}
        install, run_one, recursive = _node_package_manager(repo_path)
        for name in _GATE_TARGET_NAMES:
            if name in scripts:
                return f"{install} && {run_one} {name}"
        # No declared entrypoint — run the standard checks any workspace exposes.
        # ``--if-present`` self-skips workspaces missing the script, so this is a safe
        # superset: a repo with only tests runs only tests. A manager with no clean
        # recursive form falls through to the no-gate warning below rather than getting a
        # command that cannot run.
        if recursive:
            return f"{install} && {recursive} typecheck && {recursive} build && {recursive} test"
    for fname, runner in (("Makefile", "make"), ("makefile", "make"), ("justfile", "just"), ("Justfile", "just")):
        fpath = os.path.join(repo_path, fname)
        if os.path.isfile(fpath):
            try:
                with open(fpath, encoding="utf-8") as fh:
                    body = fh.read()
            except OSError:
                body = ""
            for target in _GATE_TARGET_NAMES:
                if re.search(rf"(?m)^{target}:", body):
                    return f"{runner} {target}"
    log.warning(
        "[project_board] local_gate_cmd=auto but no gate could be discovered in %s "
        "(no package.json gate/ci/check script, no Makefile/justfile gate/ci target) — "
        "running gateless. Declare a `gate` target (e.g. `make gate` = lint + unit tests) "
        "to make this repo team-ready.",
        repo_path,
    )
    return ""


# Deterministic test-coverage gate (path-based — no LLM, no diff). A code change must
# ship a test; checking the changed-file LIST is instant and immune to the truncation
# that made the old LLM-eyeballs-the-diff verifier false-reject tests it couldn't see.
_TEST_PATH_RE = re.compile(r"(^|/)tests?/|(^|/)(test_[^/]+|conftest)\.py$|(^|/)[^/]+_test\.py$|\.(test|spec)\.[jt]sx?$")
_CODE_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".go", ".rs")


def _is_test_path(p: str) -> bool:
    return bool(_TEST_PATH_RE.search(p))


def _is_code_path(p: str) -> bool:
    return p.endswith(_CODE_EXTS)


# Error/summary lines worth keeping from a failing CI log — the ones that name the
# ACTUAL failure (pytest's "FAILED … - AssertionError: golden field map …", ruff's
# "F841"/"would reformat", a conflict, version drift) so the attempt comment the retro
# mines is CLASSIFIABLE, not a generic "checks red".
_CI_SIGNAL_RE = re.compile(
    r"FAILED|Error|assert|\bF\d{3}\b|reformat|no column|out of sync|conflict|drift|lint-imports", re.I
)


def _ci_failure_reason(summary: str, max_chars: int = 500) -> str:
    """Distill a CI summary into a compact but classifiable failure reason for the
    attempt comment (the loop-retro mines these to bucket recurring failures).

    The useful signal is NOT the ``Failing checks:`` header — it's the failing check
    NAMES plus the tail of the failing log, where pytest/ruff print the real error.
    Falls back to the header / ``checks red`` when there's nothing better."""
    if not summary:
        return "checks red"
    checks = [ln[2:].strip() for ln in summary.splitlines() if ln.startswith("- ")]
    head = "; ".join(checks) if checks else summary.splitlines()[0].strip()
    detail = ""
    if "Failing log" in summary:
        log = summary.split("Failing log", 1)[1]
        errs = [ln.strip() for ln in log.splitlines() if ln.strip() and _CI_SIGNAL_RE.search(ln)]
        if errs:
            detail = " · ".join(errs[-4:])
        else:
            tail = [ln.strip() for ln in log.splitlines() if ln.strip()]
            detail = tail[-1] if tail else ""
    reason = f"{head} — {detail}" if detail else head
    return reason[:max_chars]


def _ci_failed_check_names(summary: str) -> str:
    """The failing check names from a ``pr_ci_status`` summary (``- <name>: <CONCLUSION>``
    lines above the log excerpt), joined for one log line — what a CI rerun (#487) was
    spent on. ``""`` when the summary names none."""
    head = (summary or "").split("\n\nFailing log", 1)[0]
    lines = [ln[2:].strip() for ln in head.splitlines() if ln.startswith("- ")]
    return ", ".join(ln.rpartition(":")[0].strip() or ln for ln in lines)


_PR_URL_RE = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")


def _parse_pr_url(pr_url: str) -> tuple[str, str]:
    """``https://github.com/owner/name/pull/123`` → ``("123", "owner/name")``;
    ``("", "")`` when it doesn't look like a GitHub PR url."""
    m = _PR_URL_RE.search(pr_url or "")
    return (m.group(2), m.group(1)) if m else ("", "")


# The coder is asked to END its reply with a `## Summary` section — but the reply is
# the whole ACP message, so the summary sits after pages of step-by-step narration.
# Match the heading at line start; keep from the LAST occurrence so an early mention
# of the phrase mid-narration doesn't truncate the real section (#56).
_SUMMARY_HEADING_RE = re.compile(r"^##\s*Summary\b", re.MULTILINE)

# The requirement-ledger disposition section (#113) — parsed by the STORE now
# (`store.parse_requirement_dispositions`, with its two regexes), because task delivery
# applies the same section (#399) and the store can't reach up into the loop. Kept under
# its historical name so the coder drive and every existing import read it unchanged.
_parse_requirements_reply = parse_requirement_dispositions
# Its companion (#861): the non-blank lines of that same section the parser SKIPPED, so a
# req-fix re-dispatch can quote them back to the coder instead of repeating the format miss.
# Re-exported here (and in ``__all__``) exactly as the parser is.


# ── grounding a review finding against the diff (#381) ────────────────────────
#
# ADR 0077's contract already tells finders that `evidence` "must quote the diff/file
# VERBATIM" and that "a quote that isn't byte-for-byte cannot be grounded against the
# file, so its finding is downgraded to `uncertain` and loses the power to block". That
# rule was written down and never enforced — it was a prompt asking the model to police
# itself. This is the enforcement.
#
# The failure it exists for (protoAgent#3306): a finding quoted
# `secret = "[REDACTED]"` from a test whose actual line is
# `secret = "sk-ABCDEF…"`, concluded the test asserted a contradiction, and blocked.
# The coder cannot fix code that already says what it should; the card burned both
# bounces and terminal-blocked with a green branch discarded. A finding whose quote is
# not in the diff is unfalsifiable by construction, whatever mangled it.

# Below this, a normalized line carries too little signal to ground anything ("}", "...",
# "return"). Skipped rather than matched — demanding they appear would ground nothing.
_MIN_GROUNDABLE_LINE_CHARS = 8
# An elision is the finder's OWN annotation, not a quote — ADR 0077 forbids stitching a
# composite line out of separate lines, so "… rest unchanged" between two real hunks is the
# honest way to quote a gap. Requiring it to appear in the diff would demote a good finding.
_ELISION_MARKERS = ("...", "\u2026")


def _normalize_for_grounding(line: str) -> str:
    """One line reduced to what a VERBATIM quote must still share with the diff: the
    leading diff marker dropped, surrounding space stripped, internal runs of whitespace
    collapsed. Re-indentation and re-wrapping survive this; a changed literal does not —
    which is exactly the line the contract draws."""
    if line[:1] in ("+", "-", " "):
        line = line[1:]
    return " ".join(line.split())


def _groundable_lines(evidence: str) -> list[str]:
    """The lines of ``evidence`` substantial enough to ground, normalized — elisions and
    lines too short to carry signal dropped."""
    out = []
    for raw in (evidence or "").splitlines():
        n = _normalize_for_grounding(raw)
        if len(n) >= _MIN_GROUNDABLE_LINE_CHARS and not any(m in n for m in _ELISION_MARKERS):
            out.append(n)
    return out


def evidence_is_grounded(evidence: str, diff: str) -> bool:
    """Is every substantial line of ``evidence`` actually present in ``diff``?

    Deliberately fails OPEN — returns True — in every case where a False would be a
    guess rather than a finding:

    - no diff to check against (unreadable, empty),
    - evidence with nothing substantial to match (an empty or one-token quote): the
      contract's own out is "cite file:line and describe the scenario", so absence of a
      quote is not evidence of mangling,

    so the only False is a quote with real content that the diff demonstrably does not
    contain. Callers must handle a TRUNCATED diff before calling (see
    ``worktree.DIFF_TRUNCATED_MARKER``) — a fragment cannot disprove a quote."""
    if not (diff or "").strip():
        return True
    lines = _groundable_lines(evidence)
    if not lines:
        return True
    haystack = "\n".join(_normalize_for_grounding(raw) for raw in diff.splitlines())
    # EVERY substantial line, not merely one. #3306's mangled quote had two of its three
    # lines verbatim — grounding on "any line matches" would have passed it straight
    # through and fixed nothing. Substring rather than line equality, deliberately: a
    # quote legitimately clips a line mid-way, and erring toward "grounded" keeps a
    # finding blocking, which is the safe direction for a guard that only ever demotes.
    return all(line in haystack for line in lines)


# ADR 0077's category for a finding whose whole point is a file the diff did NOT change.
# Such a finding names the changed file but quotes the untouched one, so grounding it
# against the diff would demote exactly the findings hardest to make and easiest to lose.
_CROSS_FILE_CATEGORY = "cross-file"
# The category excuses a quote from matching the diff, not from existing (#782): a finder
# that opens its evidence by admitting it has no quote is describing a scenario, and a
# scenario alone must not terminal-block a card. Matched case-insensitively at the START
# of the evidence, on a word boundary so a real quoted line (`no_quote = True`) is not caught.
_DECLARED_NO_QUOTE_PREFIXES = ("no verbatim quote available", "no quote", "not quoted")
_DECLARED_NO_QUOTE_RE = re.compile(
    r"\s*(?:" + "|".join(re.escape(p) for p in _DECLARED_NO_QUOTE_PREFIXES) + r")(?![\w])",
    re.IGNORECASE,
)


def _carries_quote(evidence: str) -> bool:
    """Does ``evidence`` quote anything at all? False when it is empty, is nothing but
    whitespace and elision markers, or declares up front that it has no quote.

    Deliberately NOT ``_groundable_lines``: that drops lines too short to be worth
    matching against a diff, but a short line (``pass``, ``x = 1``) quoted from an
    untouched file is still a real quote and must keep its finding blocking."""
    if _DECLARED_NO_QUOTE_RE.match(evidence or ""):
        return False
    rest = evidence or ""
    for marker in _ELISION_MARKERS:
        rest = rest.replace(marker, "")
    return bool(rest.strip())


def repo_file_checker(root: str | os.PathLike | None) -> Callable[[str], bool] | None:
    """An existence check for ``partition_by_grounding`` resolving paths against ``root``
    — the PR's project checkout, never the host's cwd (#843).

    None (no foreign-file demotion) when ``root`` is unknown or is not a directory on
    this machine: a checkout we cannot read cannot prove a file absent. The returned
    check treats an absolute path, or one whose normalized form escapes the root via
    ``..``, as NOT in the repository."""
    if not root:
        return None
    base = os.path.realpath(os.fspath(root))
    if not os.path.isdir(base):
        return None

    def exists(path: str) -> bool:
        rel = str(path or "").strip()
        if not rel or os.path.isabs(rel) or rel.startswith(("/", "\\")):
            return False
        norm = os.path.normpath(rel)
        if norm == ".." or norm.startswith(".." + os.sep) or os.path.isabs(norm):
            return False
        return os.path.lexists(os.path.join(base, norm))

    return exists


def is_foreign_file_finding(f, diff: str, file_exists: Callable[[str], bool] | None) -> bool:
    """Does ``f`` cite a file outside the PR's repository (#843)? True only when its
    ``file`` is non-empty, absent from ``diff`` (a file the PR adds is named there, so
    it is never foreign) and ``file_exists`` says the checkout lacks it. False whenever
    no check is supplied, so callers without one keep the #819 pass-through."""
    if file_exists is None:
        return False
    path = str(getattr(f, "file", "") or "")
    if not path or path in diff:
        return False
    try:
        return not file_exists(path)
    except Exception:  # noqa: BLE001 — an unreadable check must not demote a finding
        return False


def partition_by_grounding(
    findings: list, diff: str, file_exists: Callable[[str], bool] | None = None
) -> tuple[list, list]:
    """``(grounded, ungrounded)`` for ``findings`` against ``diff``.

    Two pass-throughs, both for findings that legitimately quote something `gh pr diff`
    never carries: one whose ``file`` is absent from the diff, and one whose ``category``
    is ``cross-file`` and whose evidence carries a quote of any length (see
    ``_carries_quote``) — empty evidence, or evidence declaring it has no quote, is
    ungrounded. That keeps the guard aimed at the cases it was built for — a quote from
    a CHANGED file that the changed file does not contain, and a cross-file claim with
    no quote behind it at all.

    Attributes are read defensively: the ``Finding`` shape comes from the HOST
    (``graph.review.findings``, imported lazily by ``_parse_findings``), so an older host
    may not carry every field this plugin knows about.

    ``file_exists`` (#843), when given, narrows the first pass-through: a finding whose
    ``file`` is absent from the diff AND absent from the PR's repository (see
    ``is_foreign_file_finding``) is ungrounded — the coder cannot fix a file that is not
    in the repo they are working in. Without it, behavior is unchanged."""
    grounded, ungrounded = [], []
    for f in findings:
        path = str(getattr(f, "file", "") or "")
        category = str(getattr(f, "category", "") or "").strip().lower()
        evidence = str(getattr(f, "evidence", "") or "")
        if is_foreign_file_finding(f, diff, file_exists):
            ungrounded.append(f)
        elif path and path not in diff:
            grounded.append(f)
        elif category == _CROSS_FILE_CATEGORY:
            # The quote can come from an untouched file, so it is never matched against
            # the diff — but the category alone cannot ground an empty quote or an
            # explicitly speculative scenario.
            if _carries_quote(evidence):
                grounded.append(f)
            else:
                ungrounded.append(f)
        elif evidence_is_grounded(evidence, diff):
            grounded.append(f)
        else:
            ungrounded.append(f)
    return grounded, ungrounded


# ── "the gate was killed" vs "the gate said no" (#386) ────────────────────────
#
# A gate that dies on a signal reached NO verdict, and a verdict is what the caller
# needs. `subprocess` says so with a NEGATIVE return code, but only when the gate
# process is the one that died: a WRAPPER script (protoAgent's `scripts/gate.py`, most
# repos' `make check`) runs the real tool as ITS child, so the signal lands one level
# down and the wrapper's own exit code is whatever it chooses to return. Flattening that
# to 1 is the common choice, and it makes a killed gate byte-identical to a red one.
#
# 128+N — the shell's own convention for "killed by signal N" — is the portable way to
# carry that across the process boundary, so this reads BOTH forms. Deliberately a
# numeric convention and not an output marker: this loop gates many repos and must not
# learn any one repo's log format.
#
# Cost of the ambiguity (#386): pytest took a SIGTERM at 65%, the wrapper returned 1, and
# a card was terminal-blocked ~40 minutes as "the RESULT is broken" with a merged state
# that was fully green — holding its dependent behind it.

# Highest real signal number on any platform this runs on; above it, 128+N stops being a
# plausible signal death and is just a large exit code.
_MAX_SIGNAL = 64


def killed_by_signal(returncode: int | None) -> int | None:
    """The signal that killed the gate, or None if it exited under its own control.

    Reads both the direct form (`-N`, the gate process itself died) and the shell
    convention (`128+N`, a wrapper reporting a child's signal death). Ambiguity is
    resolved toward "killed", because the two failure modes are not symmetric: calling a
    killed gate red states something false about the code and blocks, while calling a red
    gate killed only re-runs it — and the genuine failure is still there on the next run."""
    if returncode is None:
        return None
    if returncode < 0:
        return -returncode
    if 128 < returncode <= 128 + _MAX_SIGNAL:
        return returncode - 128
    return None


# A gate that ran over a BROKEN DEPENDENCY TREE judged nothing about the code: it never
# got as far as the code. Seen 2026-09-29/30 (designSystem, two docs-only cards): in the
# merged-state worktree pnpm printed its "modules directories will be removed and
# reinstalled from scratch. Proceed?" prompt (auto-answered), the install left
# node_modules half-built, and `tsc` died with MODULE_NOT_FOUND for
# node_modules/typescript/bin/tsc. The board filed "gate FAILED on the merged state —
# the RESULT is broken" and terminal-blocked a card whose PR CI was green.
#
# These are signatures of the TOOLCHAIN failing, not the repo's code: a module that
# cannot be found UNDER node_modules (an installed package's own files are missing —
# a bare `Cannot find module 'lodash'` from the code's own import is NOT matched, that
# is a real, fixable failure), pnpm's reinstall prompt, and pnpm's own ERR_PNPM_* codes.
# ERR_PNPM_OUTDATED_LOCKFILE is the one pnpm code deliberately left a verdict: a
# lockfile that disagrees with package.json is the repo's state (CI's frozen install
# fails the same way), something a coder can and should fix.
_BROKEN_TREE_SIGNATURES = (
    re.compile(r"""Cannot find module ['"][^'"\n]*node_modules[/\\][^'"\n]*['"]"""),
    re.compile(r"The modules directories will be removed and reinstalled from scratch"),
    re.compile(r"\bERR_PNPM_(?!OUTDATED_LOCKFILE\b)[A-Z0-9_]+"),
)


# A gate that failed because the HOST ran out of a resource reached NO verdict about the
# code either — exactly like the broken dependency tree above, and the same asymmetry
# applies. Seen 2026-10 on nerdsville-site (card bd-ufs / PR #77): the merged-state
# re-verify ran 194/194 green, then vitest died with `ENOSPC: no space left on device`
# while writing its output. The board read it as "the PR merges clean but the RESULT is
# broken", spent 2 retries and terminal-blocked a card whose PR CI was green.
#
# These are signatures of the ENVIRONMENT failing, not the repo's code: the disk is full
# (ENOSPC / "no space left on device"), the filesystem is read-only (EROFS / "read-only
# file system"), or the OS denied a filesystem syscall (EACCES). EACCES is kept NARROW on
# purpose — only an errno-style line naming a filesystem syscall AND a quoted path counts
# (`EACCES: permission denied, open '…'`), never arbitrary test output that merely
# contains the word "EACCES": a permission *assertion* a coder wrote is a real, fixable
# verdict and must stay red. ENOSPC/EROFS are rare enough as tokens to match on the code
# or its phrase; the spelled-out phrases are matched case-insensitively (Node emits them
# lowercase).
_ENV_FAULT_SIGNATURES = (
    re.compile(r"\bENOSPC\b|no space left on device", re.IGNORECASE),
    re.compile(r"\bEROFS\b|read-only file system", re.IGNORECASE),
    re.compile(r"\bEACCES: permission denied, (?:open|mkdir|unlink|rename) ['\"]"),
)


def broken_dependency_tree(output: str | bytes | None) -> str:
    """The first line of gate output that shows the gate reached NO verdict on the code —
    the dependency tree itself was broken (#516: a half-built ``node_modules``, pnpm's
    reinstall prompt, an ``ERR_PNPM_*`` failure) or the HOST hit an environment fault
    (#535: a full disk, a read-only filesystem, an errno-style EACCES) — or ``""`` when
    nothing matches.

    Same asymmetry as ``killed_by_signal``: calling a toolchain/environment failure red
    states something false about the code and blocks; calling it no-verdict only re-runs
    it (and CI still gates)."""
    if not output:
        return ""
    text = output.decode("utf-8", "replace") if isinstance(output, bytes) else str(output)
    for pat in (*_BROKEN_TREE_SIGNATURES, *_ENV_FAULT_SIGNATURES):
        m = pat.search(text)
        if m:
            start = text.rfind("\n", 0, m.start()) + 1
            end = text.find("\n", m.end())
            return text[start : end if end != -1 else len(text)].strip()[:300]
    return ""


def _requirement_gate_diagnostics(result: str, open_items: list[dict]) -> dict:
    """The requirement-gate diagnostic payload (#284). When the completion gate bounces
    a feature for unresolved dispositions, these are the fields that tell a *parse* miss
    (the coder wrote a ``## Requirements`` section the loop failed to read) apart from
    genuine *silence* (no section at all): the dispositions the loop DID parse, the ids
    still open, the reply length, whether a ``## Requirements`` heading is present, and
    the first 200 chars after the LAST such heading (the same last-occurrence discipline
    as ``_parse_requirements_reply``). Shared by the gate's INFO log and the persisted
    bounce comment so the card and the log always report the identical picture."""
    text = result or ""
    headings = list(_REQ_HEADING_RE.finditer(text))
    return {
        "dispositions": _parse_requirements_reply(text),
        "open_ids": [i.get("id") for i in open_items],
        "result_len": len(text),
        "has_requirements_heading": bool(headings),
        "after_heading": text[headings[-1].end() :][:200] if headings else "",
        # #861: the section's lines the parser could not read — a format miss, named.
        "unparsed_lines": unparsed_requirement_lines(text),
    }


def _requirement_gate_diag_line(diag: dict) -> str:
    """One-line rendering of ``_requirement_gate_diagnostics`` for BOTH the gate's INFO
    log and the persisted bounce comment — one source so the two can never drift."""
    return (
        f"dispositions={diag['dispositions']!r} "
        f"open_ids={diag['open_ids']!r} "
        f"len(result)={diag['result_len']} "
        f"has_requirements_heading={diag['has_requirements_heading']} "
        f"after_heading={diag['after_heading']!r} "
        f"unparsed_lines={diag.get('unparsed_lines', [])!r}"
    )


def summary_fields(text: str) -> dict:
    """Parse optional summary lines; the last occurrence wins, even if invalid.

    Labels ignore case and surrounding whitespace. Only door has an enumerated
    value; empty values and unrecognised doors are omitted. This does not gate PRs.
    """
    fields = {}
    labels = {"intent": "intent", "door": "door", "cleanup": "cleanup", "manual verification": "manual_verification"}
    for line in text.splitlines():
        label, separator, value = line.strip().partition(":")
        key = labels.get(label.strip().lower())
        if not separator or key is None:
            continue
        value = value.strip()
        if key == "door":
            value = value.lower()
            if value not in {"one-way", "two-way"}:
                value = ""
        fields.pop(key, None)
        if value:
            fields[key] = value
    return fields


# The coder's optional `## Friction` section: up to three bullets naming what made the
# card slower or harder (a flaky test, a missing script, misleading docs, context it
# loaded but did not need). The loop files each one in the host friction ledger; the
# section never reaches the PR body (that keeps only the `## Summary`).
_FRICTION_HEADING_RE = re.compile(r"^##\s*Friction\b[^\n]*$", re.MULTILINE)
_ANY_HEADING_RE = re.compile(r"^#{1,6}\s", re.MULTILINE)
_FRICTION_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*\S)\s*$")
FRICTION_MAX_LINES = 3
FRICTION_MAX_CHARS = 300


def friction_lines(text: str) -> list[str]:
    """The bullets of the reply's last ``## Friction`` section: at most
    :data:`FRICTION_MAX_LINES`, each trimmed to :data:`FRICTION_MAX_CHARS`. ``[]`` for a
    missing section, ``none``, or prose without bullets — a malformed section is ignored."""
    headings = list(_FRICTION_HEADING_RE.finditer(str(text or "")))
    if not headings:
        return []
    rest = text[headings[-1].end() :]
    nxt = _ANY_HEADING_RE.search(rest)
    section = rest[: nxt.start()] if nxt else rest
    lines: list[str] = []
    for raw in section.splitlines():
        m = _FRICTION_BULLET_RE.match(raw)
        if not m:
            continue
        item = " ".join(m.group(1).split())
        if item.strip("`*_. ").lower() in ("none", "n/a", ""):
            continue
        if len(item) > FRICTION_MAX_CHARS:
            item = item[: FRICTION_MAX_CHARS - 1].rstrip() + "…"
        if item not in lines:
            lines.append(item)
        if len(lines) >= FRICTION_MAX_LINES:
            break
    return lines


def _pr_body(result: str, feature: dict) -> str:
    """The feature PR's description: the coder's ``## Summary`` section, never the
    raw output stream. Control-marker lines (``NO_TEST_NEEDED: …``) are dropped from
    the kept text; with no summary heading at all, a short template stands in — the
    raw reply is never the fallback."""
    headings = list(_SUMMARY_HEADING_RE.finditer(result or ""))
    if headings:
        kept = result[headings[-1].start() :]
        lines = [ln for ln in kept.splitlines() if not ln.strip().startswith("NO_TEST_NEEDED")]
        body = "\n".join(lines).strip()
    else:
        body = f"## Summary\n\n{feature.get('title') or ''} (`{feature.get('id') or ''}`)\n\nSee the diff for details."
    return body[:4000]


def _declined_coder_reason(result: str, *, limit: int = 800) -> str:
    """The coder's stated reason from its final reply, for a block that quotes it (#653).

    When a fix round that an EXTERNAL review bounce triggered produces no commit, the
    coder's reply is its explanation for DECLINING the finding. Prefer the coder's own
    ``## Summary`` section (its deliberate statement, the same one ``_pr_body`` keeps)
    over earlier narration; fall back to the whole reply. ``""`` when the reply is empty
    — the caller appends the reason only "when its result text has one". Truncated to
    ``limit`` chars so a verbose reply can't bloat the block comment."""
    text = str(result or "").strip()
    if not text:
        return ""
    headings = list(_SUMMARY_HEADING_RE.finditer(text))
    if headings:
        summary = text[headings[-1].start() :].strip()
        if summary:
            text = summary
    return text[:limit].strip()


def _collapse_ws(text: str) -> str:
    """One run of ``text`` with every whitespace run — newlines included — collapsed to a
    single space and the ends stripped. The bounded-tail idiom (#667) rides on this so a
    block comment stays one readable clause instead of echoing the coder's raw layout."""
    return " ".join(str(text or "").split())


# #667 — a DELIBERATE coder refusal: a line that STARTS `BLOCKED-ON-<WORD>:` anywhere in
# the final reply (multiline). The word is upper-case and may carry hyphens
# (`BLOCKED-ON-SPEC`, `BLOCKED-ON-DEP-GRAPH`); the colon terminates it.
_BLOCKED_ON_RE = re.compile(r"^[ \t]*BLOCKED-ON-[A-Z][A-Z-]*:", re.MULTILINE)
# Just the `BLOCKED-ON-<WORD>` token (no colon) for the friction summary label.
_BLOCKED_ON_LABEL_RE = re.compile(r"BLOCKED-ON-[A-Z][A-Z-]*")


def _coder_refusal(result: str, *, limit: int = 1500) -> str:
    """The coder's DELIBERATE refusal from its final reply, or ``""`` (#667).

    A card may tell the coder to end with ``BLOCKED-ON-<WORD>: <why>`` and open no PR
    when the spec itself is unbuildable as written. When that marker line is present,
    return it plus the rest of its paragraph (up to the next blank line), whitespace-
    collapsed and bounded to ``limit`` — that is the operator-facing reason the block
    quotes. ``""`` when there is no such line, so the caller treats a no-commit run as an
    ordinary empty/no-change result, unchanged."""
    text = str(result or "")
    m = _BLOCKED_ON_RE.search(text)
    if not m:
        return ""
    para = text[m.start() :]
    end = re.search(r"\n[ \t]*\n", para)  # the paragraph ends at the first blank line
    if end:
        para = para[: end.start()]
    return _collapse_ws(para)[:limit]


_NO_CHANGE_NEEDED_RE = re.compile(r"^[ \t]*NO-CHANGE-NEEDED:[ \t]*([^\r\n]*)", re.MULTILINE)


def _coder_no_change_reason(result: str, *, limit: int = 1500) -> str:
    """A line-starting explicit no-change judgment; ordinary prose is not a verdict."""
    match = _NO_CHANGE_NEEDED_RE.search(str(result or ""))
    return _collapse_ws(match.group(1))[:limit] if match else ""


def _blocked_on_label(refusal: str) -> str:
    """The ``BLOCKED-ON-<WORD>`` token (no colon) from a refusal line, for the friction
    summary (#667). ``"BLOCKED-ON"`` if the token can't be isolated — the summary stays
    stable rather than leaking a verbose reason into the ledger key."""
    m = _BLOCKED_ON_LABEL_RE.search(str(refusal or ""))
    return m.group(0) if m else "BLOCKED-ON"


def _coder_reply_tail(result: str, *, limit: int = 1500) -> str:
    """The whitespace-collapsed TAIL (≤ ``limit`` chars) of the coder's final reply (#667).

    Mirrors how the gate-red path carries the gate's output tail (``_run_local_gate``):
    an over-long reply keeps its END — where the coder says why it stopped — and a leading
    ``…`` marks the elided start. ``""`` when the reply is empty, so a no-commit block with
    no reply text keeps today's message verbatim."""
    text = _collapse_ws(result)
    if not text:
        return ""
    if len(text) > limit:
        text = "…" + text[-(limit - 1) :]
    return text


# The NO_TEST_NEEDED escape hatch (#264) — structural evidence, not a substring
# scan: the marker only counts when it stands at line start inside the FINAL
# ``## Summary`` section (the ``_pr_body`` last-occurrence discipline), which ends
# at the next heading of ANY level — ``#`` through ``######``, not just ``##``,
# else a marker parked under a later ``# Appendix`` would slip past the gate. A
# mention mid-narration, or one outside the summary, is prose — not a declaration —
# and the reason is mandatory: a bare marker carries no evidence.
_NO_TEST_MARKER_RE = re.compile(r"^NO_TEST_NEEDED\s*:\s*(?P<reason>\S.*)$")


def _no_test_marker(reply: str) -> str | None:
    """The coder's ``NO_TEST_NEEDED: <reason>`` declaration, or ``None``. Keeps the
    LAST ``## Summary`` heading (a mid-narration mention must not shadow the real
    section), reads until the next heading of ANY level — a marker in a LATER
    section is outside the summary and must not count — and accepts only a
    line-start ``NO_TEST_NEEDED: <reason>`` row inside it — anything else is
    narration, and narration is not a declaration."""
    headings = list(_SUMMARY_HEADING_RE.finditer(reply or ""))
    if not headings:
        return None
    for line in reply[headings[-1].end() :].splitlines():
        if line.strip().startswith("#"):
            break  # the next section, at any heading level — the summary block ended
        m = _NO_TEST_MARKER_RE.match(line.strip())
        if m:
            return m.group("reason").strip()
    return None


# ── source-issue → PR "Fixes #N" line (pure metadata; the coder never touches it) ─
# At PR-open the loop stamps the ORIGINATING issue onto the generated body itself.
# The source issue is either an explicit ``source_issue`` field or the FIRST GitHub
# issue URL in the feature's text. When that issue lives in the PR's OWN target repo,
# ``Fixes #N`` (GitHub's repo-scoped closing keyword) auto-closes it on merge; a
# cross-repo issue can't be closed by a bare ``#N`` there, so it gets a plain
# ``Refs <full-url>`` link instead. One line of pure metadata — no coder round-trip.
_ISSUE_URL_RE = re.compile(r"https://github\.com/([^/\s]+/[^/\s]+)/issues/(\d+)")
# GitHub's issue-closing keywords (close/fix/resolve + their conjugations).
_CLOSING_KW = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"


def _source_issue(feature: dict) -> tuple[str, int] | None:
    """The issue this feature's PR should reference: ``(slug, n)`` — ``slug`` is the
    issue's ``owner/repo`` (``""`` when the source is a bare number ⇒ same repo) and
    ``n`` the issue number — or ``None`` when the feature names no source issue.

    Precedence: an explicit ``source_issue`` field (a full URL, ``owner/repo#n``, or a
    bare ``#n``/``n``) wins; otherwise the FIRST GitHub issue URL in the feature text.
    The explicit field is the store's projection of the bead-notes ``source-issue:``
    metadata line (#101 — beads' label charset can't carry ``/``/``#``, so the record
    lives off-label in `notes`); this reader only ever sees the projected value."""
    raw = str(feature.get("source_issue") or "").strip()
    if raw:
        m = _ISSUE_URL_RE.search(raw)
        if m:
            return (m.group(1), int(m.group(2)))
        m = re.fullmatch(r"([^/\s]+/[^/\s]+)#(\d+)", raw)
        if m:
            return (m.group(1), int(m.group(2)))
        m = re.fullmatch(r"#?(\d+)", raw)
        if m:
            return ("", int(m.group(1)))
        return None
    text = "\n".join(
        str(feature.get(k) or "") for k in ("description", "spec", "design", "acceptance_criteria", "title")
    )
    m = _ISSUE_URL_RE.search(text)
    return (m.group(1), int(m.group(2))) if m else None


def _inject_source_issue_line(body: str, issue_slug: str, n: int, target_repo: str, refs_only: bool = False) -> str:
    """Append the source-issue reference to ``body`` (idempotently).

    Same-repo (the issue's ``owner/repo`` equals the PR's ``target_repo``, or the
    source was a bare number) ⇒ ``Fixes #n`` (auto-closes on merge); cross-repo ⇒
    ``Refs <full-url>`` — a bare ``#n`` can't refer to another repo's issue, and an
    unresolvable ``target_repo`` (``repo_slug`` failed open) degrades to the safe
    ``Refs`` link rather than a possibly-wrong ``Fixes``.

    ``refs_only`` (#533) makes the SAME-repo line ``Refs #n`` instead of ``Fixes #n``:
    an issue split across several cards must NOT be closed by the first merged slice,
    so every slice but the last open one references rather than closes it. Cross-repo
    is always a ``Refs`` link, so the flag is a no-op there.

    Suppression is scope-aware: a full-URL reference to THIS issue (``\\b``-bounded, so
    ``issues/12`` never matches ``issues/123``) suppresses in either case; the
    ``Fixes/Closes #n`` shorthand only suppresses SAME-repo — cross-repo it cannot
    name this issue, so it must NOT block the ``Refs`` line."""
    url = f"https://github.com/{issue_slug}/issues/{n}" if issue_slug else ""
    same_repo = (not issue_slug) or (bool(target_repo) and issue_slug.lower() == target_repo.lower())
    url_present = bool(url) and re.search(rf"https://github\.com/{re.escape(issue_slug)}/issues/{n}\b", body)
    if same_repo:
        if refs_only:
            # This slice must NOT close the issue, so a ``Fixes/Closes #n`` already in the
            # body (a coder wrote one into their summary) is REWRITTEN to ``Refs #n`` — not
            # left in place, which would still close the issue on merge and defeat the whole
            # point. After that rewrite a bare ``Refs #n`` (our own output, re-stamped) or
            # the full URL already references without closing, so nothing more is appended.
            if re.search(rf"{_CLOSING_KW}\s+#{n}\b", body, re.I):
                body = re.sub(rf"{_CLOSING_KW}(\s+#{n}\b)", r"Refs\1", body, flags=re.I)
            bare_ref = re.search(rf"Refs\s+#{n}\b", body, re.I)
            if bare_ref or url_present:
                return body
            return f"{body.rstrip()}\n\nRefs #{n}"
        shorthand = re.search(rf"{_CLOSING_KW}\s+#{n}\b", body, re.I)
        if shorthand or url_present:
            return body
        return f"{body.rstrip()}\n\nFixes #{n}"
    if url_present:
        return body
    return f"{body.rstrip()}\n\nRefs {url}"


# A conventional-commit type prefix (``feat:``/``fix:``/…) — the leading token the drive
# prepends to a squash subject, and a common card-title opener. Kept next to _CLOSING_KW:
# together they are the two leads before which a ``#n`` in a PR title would make GitHub
# read the squash commit subject as a closing reference (#533).
_CC_PREFIX = r"(?:build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)"
# A ``#n`` in a PR title that a squash subject could read as a closing reference: it
# follows a closing keyword (``fixes #6``) or a conventional-commit prefix (``fix: #6``),
# either with an optional colon. The digit run is captured as ``n``; a trailing
# ``.<digits>`` slice tag (``#6.3``) is captured as ``rest`` so only the ``#`` is dropped.
_TITLE_CLOSING_RE = re.compile(
    rf"(?P<lead>\b(?:{_CLOSING_KW}|{_CC_PREFIX})\s*:?\s+)#(?P<n>\d+)(?P<rest>\.\d+)?",
    re.I,
)


def _sanitize_pr_title(title: str, own: tuple[str, int] | None, refs_only: bool = False) -> str:
    """Neutralise a closing reference in a PR title (#533).

    The squash commit subject is ``feat: {title}``; a title like ``fix: #6.3 address
    review`` makes GitHub read ``#6`` from the subject and close issue #6 on merge —
    even when the PR body already says ``Refs #6``. For every ``#n`` that follows a
    closing keyword or a conventional-commit prefix, drop the ``#`` (``#6.3`` → ``6.3``)
    so the subject can't close it.

    ``own`` is the parsed ``(slug, n)`` of this card's source issue. By default the
    card's OWN same-repo source issue, written as a clean ``#n`` (no slice tag), is left
    intact — that reference is legitimate and the sole / last open slice is meant to
    close it. Only a bare / same-repo own issue (empty slug) is protected: a bare ``#n``
    in a title can never name a cross-repo issue, so when the source lives elsewhere every
    ``#n`` is foreign.

    ``refs_only`` (#533) is the split-card switch — this slice must NOT close its shared
    source issue because another slice is still being coded. drive.py builds the body with
    ``Refs #n`` in that mode, but the squash subject is a SECOND closing path: a title like
    ``fix #6 login part`` would still close #6 on merge. So in ``refs_only`` mode even the
    card's OWN clean ``#n`` is neutralised — the subject matches the body and nothing closes
    the issue early. The flag is threaded from the same ``_source_issue_has_open_sibling``
    scan that decides ``Fixes`` vs ``Refs`` for the body, so the two always agree."""
    own_n = own[1] if (own is not None and not own[0]) else None

    def _repl(m: re.Match) -> str:
        n = int(m.group("n"))
        rest = m.group("rest") or ""
        # A clean ``#own`` (no ``.<digits>`` slice tag) is the legitimate self-reference →
        # keep it, UNLESS this slice must not close the issue (``refs_only``): then the
        # subject would close it just as a bare ``Fixes #n`` body line would, so the own
        # reference is neutralised too. A slice tag like ``#6.3`` is never clean — GitHub
        # reads the leading ``#6`` and closes it — so it is neutralised either way.
        if not refs_only and not rest and own_n is not None and n == own_n:
            return m.group(0)
        return f"{m.group('lead')}{m.group('n')}{rest}"

    return _TITLE_CLOSING_RE.sub(_repl, title)


# A title that ALREADY opens with a conventional-commit type (``chore: release v0.67.0``,
# ``docs: …``) — matched at the start only, with the colon required, so an ordinary card
# whose summary merely mentions one of those words ("fix the login race") is not treated
# as pre-typed.
_CC_PREFIXED_RE = re.compile(rf"^\s*{_CC_PREFIX}(?:\([^)]*\))?!?\s*:", re.I)
# A release card's title: "Release <name> vX.Y.Z[anything]" → "chore: release vX.Y.Z", the
# subject release.yml's ``startsWith(…, 'chore: release v')`` guard fires on.
_RELEASE_CARD_TITLE_RE = re.compile(r"^\s*release\s+\S+\s+v(\d+\.\d+\.\d+)", re.I)


def pr_title_for(title: str, own: tuple[str, int] | None, refs_only: bool = False) -> str:
    """The PR title AND the branch commit subject for a card (one string, two uses — the
    drive seeds the solve offload's commit message with it).

    ``feat: `` is prepended only when the sanitised title does not already carry a
    conventional-commit type. An unconditional prefix double-typed any card the author
    wrote as ``chore:``/``fix:``/``docs:`` — and that is not cosmetic (#566): the squash
    subject of a release card became ``feat: chore: release v0.67.0``, which
    ``release.yml``'s ``startsWith(…, 'chore: release v')`` guard does not match, so the
    push-triggered run was SKIPPED. A green merge, no release, no error. Correcting the PR
    title by hand does not help either: these PRs carry ONE commit, and GitHub's default
    ``squash_merge_commit_title`` (``COMMIT_OR_PR_TITLE``) takes a single-commit PR's
    subject from the COMMIT, not the PR title.

    Sanitisation (#533) runs first and is unchanged, so a ``#n`` the subject could read as
    a closing reference is still neutralised whichever branch is taken.

    A release card titled ``Release <name> vX.Y.Z…`` (any case, anything after the version
    ignored) returns exactly ``chore: release vX.Y.Z`` — without it such cards squashed as
    ``feat: Release <name> vX.Y.Z: bump …`` and ``release.yml`` skipped, the same silent
    no-release as #566."""
    clean = _sanitize_pr_title(title, own, refs_only=refs_only)
    release = _RELEASE_CARD_TITLE_RE.match(clean)
    if release:
        return f"chore: release v{release.group(1)}"
    return clean if _CC_PREFIXED_RE.match(clean) else f"feat: {clean}"


async def _source_issue_still_open(source_issue_raw: str, cwd: str) -> bool:
    """Re-check the source issue's state before opening a PR (#166).

    Returns True (proceed) when the issue is open, when the gh call fails for
    any reason (fail-open — a failed read must not block a legitimate PR), or
    when the slug can't be resolved. Returns False only when gh exits 0 and
    reports a state other than 'open'."""
    if not source_issue_raw:
        return True
    parsed = _source_issue({"source_issue": source_issue_raw})
    if parsed is None:
        return True  # unparseable reference → fail-open
    slug, n = parsed
    if not slug:
        # Bare issue number — resolve owner/repo from the worktree's remote.
        try:
            slug = await worktree.repo_slug(cwd=cwd)
        except Exception:  # noqa: BLE001
            return True  # fail-open
    if not slug:
        return True  # couldn't resolve → fail-open
    try:
        rc, out, _err = await worktree._gh("api", f"repos/{slug}/issues/{n}", "--jq", ".state", cwd=cwd, timeout=15)
    except Exception:  # noqa: BLE001 — timeout / infra error → fail-open
        return True
    if rc != 0:
        return True  # gh error → fail-open
    state = out.strip().strip('"').lower()
    return state == "open"


def _issue_closed_by_board_sibling(store, feature: dict) -> bool:
    """Did the current board's OWN work close this feature's source issue (#253)?

    A multi-slice board can put several features under one ``source_issue`` (one
    issue split across cards). When one slice merges first, its ``Fixes #N``
    closes the shared issue — at which point the #166 closed-issue guard would
    wrongly cancel every REMAINING sibling as "superseded", even though each
    still has its own slice of work to ship. This distinguishes that case from a
    genuine external supersede: a SIBLING feature (a different card carrying the
    same source issue) sitting in ``done`` WITH a ``pr_url`` is the board's own
    merged PR that closed the issue, so the current feature should still open its
    own PR rather than be cancelled.

    Returns True when such a sibling exists (⇒ skip the #166 cancel, keep
    working) OR when the store read fails — the check fails OPEN in the same
    direction as ``_source_issue_still_open``: a read error must never turn into
    a cancel that throws away completed coder work. Returns False only when the
    store was read cleanly and named no done sibling for this issue (⇒ the
    closure came from outside the board, so the #166 cancel proceeds unchanged).
    Source issues are compared in parsed ``(slug, n)`` form so a URL, an
    ``owner/repo#N`` and a bare ``#N`` for the same issue all match."""
    parsed = _source_issue(feature)
    if parsed is None:
        return False  # no resolvable source issue → nothing a sibling could share
    try:
        siblings = store.list_features(state="done")
    except Exception:  # noqa: BLE001 — store read failed → fail open (skip the cancel)
        return True
    fid = feature.get("id")
    for s in siblings:
        # A sibling is another card whose merged PR could have closed the issue:
        # skip self, and skip a done card that never opened a PR (nothing of its
        # could have carried the closing `Fixes #N`).
        if s.get("id") == fid or not s.get("pr_url"):
            continue
        if _source_issue(s) == parsed:
            return True
    return False


def _slice_work_uncaptured(s: dict) -> bool:
    """Does this sibling card still hold WORK that is not yet captured in a PR (#533)?

    This is the only state that must keep a shared source issue OPEN: a slice whose
    change is still being coded. The three ways a slice's work is already captured —
    and so no longer blocks the close — are:

    * terminal (``done``/``cancelled``) — merged, or abandoned;
    * ``in_review`` — its PR is open and merely awaiting review/merge;
    * it carries a ``pr_url`` — its work is in a PR regardless of lane.

    Using "captured in a PR" rather than "non-terminal" is the fix for the review
    finding: counting an ``in_review`` sibling as still-open made two slices that reach
    review at the same time BOTH stamp ``Refs`` — then neither closes the issue and it
    stays open after all slices merge. An in-review slice's work is done; only the
    still-coding slices may keep the issue open (``Refs``), and once they are all in a
    PR the last one to publish stamps ``Fixes``."""
    if s.get("board_state") in _TERMINAL_STATES or s.get("board_state") == "in_review":
        return False
    if s.get("pr_url"):
        return False
    return True


def _source_issue_has_open_sibling(store, feature: dict) -> bool:
    """Does this feature's source issue have ANOTHER slice whose work is not yet in a
    PR (#533)?

    The mirror of ``_issue_closed_by_board_sibling``: that one looks at DONE siblings
    after a merge, to avoid cancelling the rest of a split; this one looks BEFORE
    stamping the PR body, to decide ``Fixes`` vs ``Refs``. When an issue is split across
    several cards, a slice must carry ``Refs #N`` (not ``Fixes #N``) while ANY other
    slice is still coding, so the first merged PR does not close the umbrella issue out
    from under a sibling that hasn't shipped yet (nerdsville-site#6 closed by slice PR
    #39). Once every other slice's work is captured in a PR (``in_review``/``done``, or a
    ``pr_url`` present), the next slice to publish carries ``Fixes`` and closes it.

    A blocking sibling is another card (not self) whose parsed source issue matches and
    whose work is still uncaptured (``_slice_work_uncaptured``). Returns True when such a
    sibling exists ⇒ the caller stamps ``Refs`` (and the blocking sibling's id is logged,
    #834). Fails SAFE: a store read error is first retried (``_SIBLING_READ_BACKOFF``);
    only when every attempt fails does it log a WARNING and return True (⇒ ``Refs``),
    because closing a shared issue on an uncertain read is the
    unrecoverable mistake — the opposite fail direction from the fail-OPEN guards above,
    on purpose. Returns False only when the store was read cleanly and named no still-
    coding sibling (⇒ this is the sole or last-to-publish slice ⇒ ``Fixes``). Source
    issues are compared in parsed ``(slug, n)`` form so a URL, an ``owner/repo#N`` and a
    bare ``#N`` for the same issue all match."""
    parsed = _source_issue(feature)
    if parsed is None:
        return False  # no resolvable source issue → nothing a sibling could share
    fid = feature.get("id")
    issue = _format_source_issue(parsed)
    # #834: a busy store (heavy `br` load) can fail ONE read; that used to flip the
    # decision to Refs silently, so the last slice of a split issue merged without
    # closing it. Retry a transient failure before giving up; when every attempt fails,
    # keep the fail-SAFE answer (Refs) but say so in the log.
    attempts = len(_SIBLING_READ_BACKOFF) + 1
    siblings = None
    last_err: Exception | None = None
    for attempt in range(attempts):
        try:
            siblings = store.list_features()
            break
        except Exception as e:  # noqa: BLE001 — retried, then fail SAFE (stamp Refs, never close)
            last_err = e
            if attempt < attempts - 1:
                time.sleep(_SIBLING_READ_BACKOFF[attempt])
    if siblings is None:
        log.warning(
            "[project_board] %s stamps Refs (not Fixes) for source issue %s: the board store could "
            "not be read to check for open sibling slices (%d attempts, last error: %s)",
            fid,
            issue,
            attempts,
            last_err,
        )
        return True
    for s in siblings:
        # Skip self, and any sibling whose work is already in a PR (terminal, in_review,
        # or pr_url present): only a slice still being coded needs the issue left open.
        if s.get("id") == fid or not _slice_work_uncaptured(s):
            continue
        if _source_issue(s) == parsed:
            log.info(
                "[project_board] %s stamps Refs (not Fixes) for source issue %s: sibling slice %s "
                "(%s) still has work not captured in a PR",
                fid,
                issue,
                s.get("id"),
                s.get("board_state") or "?",
            )
            return True
    return False


# #834: the pauses between attempts to read the board store for sibling slices (three
# attempts in all). Short: the read runs on a worker thread just before a PR is stamped.
_SIBLING_READ_BACKOFF: tuple[float, ...] = (0.25, 0.75)


def _format_source_issue(parsed: tuple[str, int]) -> str:
    """``owner/repo#N`` (or ``#N`` for a bare source issue) — for log lines."""
    slug, n = parsed
    return f"{slug}#{n}" if slug else f"#{n}"


def _title_own_issue(own: tuple[str, int] | None, target_repo: str) -> tuple[str, int] | None:
    """The card's source issue as ``pr_title_for``'s ``own`` argument (#834).

    ``_sanitize_pr_title`` protects only a BARE own issue (empty slug), because a ``#N``
    in a title always names an issue of the PR's target repo. A source issue written as
    ``owner/repo#N`` (or a URL) for THAT SAME repo is the same issue, so it is normalised
    to ``("", N)`` and the last slice keeps its closing ``#N`` in the title. A different
    or unknown target (``repo_slug`` failed open → ``""``) leaves ``own`` as is, so the
    title's ``#N`` is neutralised — the safe direction."""
    if own and own[0] and target_repo and own[0].strip().lower() == target_repo.strip().lower():
        return ("", own[1])
    return own


# ── live concurrency knobs ─────────────────────────────────────────────────────
# The scalar cfg keys a config reload re-applies to the RUNNING loop (BoardLoop.reload,
# wired through ADR 0018 ``register_surface(reload=)``). Project routing is also live,
# but is handled as one validated unit below rather than as independent scalar knobs.
# Everything else in cfg is read once and needs a restart. Keep this list in
# step with the manifest's ``settings:`` block (those are the console fields) and
# the "Concurrency" section of docs/configuration.md. The manifest half is enforced
# by tests/test_docs_reference.py; the doc half is enforced by its config-key coverage.
LIVE_KNOBS = (
    "max_concurrent",
    "max_pending_reviews",
    "max_concurrent_sessions",
    "auto_merge",
    "coder",
    "br_autofetch",
    "merged_verify_max",
    "archive_after_days",
    "archive_keep_done",
    "purge_after_days",
)
LIVE_KNOB_FLOORS = {
    "max_concurrent": 1,
    "max_pending_reviews": 0,
    "max_concurrent_sessions": 0,
    "merged_verify_max": 0,
    "archive_after_days": 1,
    "archive_keep_done": 0,
    "purge_after_days": 0,
}
# Knobs that are booleans (coerced by _knob_bool) or strings (stripped); everything
# else in LIVE_KNOBS uses integer coercion with a floor in LIVE_KNOB_FLOORS.
# archive_after_days retains float storage for compatibility with construction.
# `br_autofetch` (v0.43.0) is live so an operator who left it off can flip it on and
# have the paused loop fetch `br` on its next setup check — no restart.
LIVE_BOOL_KNOBS = ("auto_merge", "br_autofetch")
# `coder` is live since v0.42.0 (review on #212): the drive resolves `self.coder_name`
# per attempt, so a reload can hand the running loop a new delegate name — and the
# setup preflight's coder gap (the fresh-archetype case: boot with no coder, pick one
# in Settings) then clears and the paused loop resumes WITHOUT a restart. The `coders`
# ladder and routing policy are also live (#577). `repo` remains a restart knob;
# `setup_status` reports it as `loop_cfg_stale` after a change.
_RUNG_CURSOR = 0
_RUNG_CURSOR_LOCK = threading.Lock()


def _next_rung_cursor() -> int:
    """A per-process counter so consecutive cards do not all open on the same provider.

    Deliberately NOT persisted: spread is a statistical property across many dispatches,
    not a guarantee about any one card, and a restart re-seeding at zero costs nothing."""
    global _RUNG_CURSOR
    with _RUNG_CURSOR_LOCK:
        current = _RUNG_CURSOR
        _RUNG_CURSOR += 1
        return current


def peek_rung_cursor() -> int:
    """Snapshot the next dispatch seed without consuming a round-robin turn."""
    with _RUNG_CURSOR_LOCK:
        return _RUNG_CURSOR


def dispatch_rung(coders, tier, *, escalation_on, exclusive, base_coder):
    """Initial siblings before live-delegate resolution, shared with the console."""
    siblings = coders.get(tier) if escalation_on else None
    if not siblings:
        siblings = [] if exclusive and escalation_on else [base_coder]
    return siblings


# The failure classes that say "this PROVIDER can't serve the rung right now" rather
# than anything about the model's ability or the card — the two cases rotation exists
# for. A quota is spent (#362); a provider that can't serve its model at all — retired,
# refused for the account, client too old — is the same shape one level down (#420).
# Only ever honoured for a DISPATCH failure: the same words quoted in a reviewer's gap or
# a failing test's output say nothing about the provider that produced them.
_ROTATABLE_CATEGORIES = frozenset({"rate_limit", "provider_unavailable"})


def provider_failure_category(exc: BaseException) -> str | None:
    """The provider class (``rate_limit`` / ``provider_unavailable``) of a coder DISPATCH
    failure, or ``None`` when ``exc`` is anything else — the one definition of "the
    provider failed, not the model". The drive rotates on it; max-mode asks it of every
    candidate before it decides what the drive is told (#425)."""
    text = str(exc)
    if not text.startswith("coder dispatch failed"):
        return None
    category = classify(text).category
    return category if category in _ROTATABLE_CATEGORIES else None


def representative_failure(errors: list[Exception]) -> Exception | None:
    """The ONE error that speaks for a max-mode fan-out in which EVERY candidate raised
    (#425). No candidate returned anything to judge, so the drive is handed this instead
    of a "no diff" and its own handling applies, as for a single dispatch. The most
    specific edge wins:

    0. a provider that refused its model — beside a quota too: the provider is at least
       partly broken, and a capability climb is wrong either way;
    1. a spent quota — rotate within the rung, or back off;
    2. a timeout — so #378's timeout counter, and its decompose ask, see it;
    3. a dispatch failure the drive does not retry — #339 blocks it as pre-model unless a
       candidate reached the model;
    4. any other dispatch failure (a retryable one: back off and re-run);
    5. any other ``WorktreeError``, as it was raised.

    Ties go to the earliest candidate. Only a ``WorktreeError`` can speak: anything else
    (a raw ``BrokenPipeError`` from an untapped host, say) returns None, and the caller
    keeps its old "no diff" verdict — which the drive's shutdown and cancel checks see
    first, where a raw error would skip them and block the card as `unexpected`. Pure,
    like ``rotation_target``, so the order is testable without driving a card."""

    def rank(exc: Exception) -> int:
        category = provider_failure_category(exc)
        if category == "provider_unavailable":
            return 0
        if category == "rate_limit":
            return 1
        if isinstance(exc, worktree.CoderTimeout):
            return 2
        text = str(exc)
        if text.startswith("coder dispatch failed"):
            return 4 if classify(text).retryable else 3
        return 5

    speakers = [e for e in errors if isinstance(e, worktree.WorktreeError)]
    return min(speakers, key=rank) if speakers else None


# ── #420: remember a provider that can't serve its model ────────────────────────────
# Rotation alone rediscovers a dead provider card by card: the rung cursor spreads cards
# across a rung's siblings, so every card that happens to open on it pays one failed
# dispatch before rotating. A retired model is not coming back in a minute, so the loop
# marks it and later picks prefer its siblings — for a while, not forever, because the
# operator can repoint a delegate at a live model without a restart
# (`PUT /api/delegates/{name}`), and the 2026-09-09 "retired" model answered one probe in
# six the next day.
#
# Per-process and in memory, like the rung cursor: a restart forgetting the marks costs
# one failed dispatch per dead provider. Keyed by delegate NAME, which is what a rung
# lists. A mark is a PREFERENCE, never a verdict: it reorders which sibling goes first and
# keeps a quota rotation off a provider that would refuse anyway, but nothing is ever
# skipped on a mark alone when skipping would leave the rung without a real attempt, and
# no card blocks because of one.
_PROVIDER_DOWN_TTL_S = 30 * 60.0
_PROVIDER_DOWN: dict[str, float] = {}  # delegate name → monotonic time the mark lapses


def mark_provider_down(name: str, *, now: float | None = None) -> None:
    """Record that ``name`` just refused to serve its model (#420)."""
    if name:
        _PROVIDER_DOWN[name] = (time.monotonic() if now is None else now) + _PROVIDER_DOWN_TTL_S


def clear_provider_down(name: str) -> None:
    """``name`` just served a dispatch — whatever marked it down no longer holds."""
    _PROVIDER_DOWN.pop(name, None)


def provider_is_down(name: str, *, now: float | None = None) -> bool:
    """Is ``name`` inside an unexpired down mark? A lapsed mark is dropped on read."""
    until = _PROVIDER_DOWN.get(name)
    if until is None:
        return False
    if (time.monotonic() if now is None else now) >= until:
        _PROVIDER_DOWN.pop(name, None)
        return False
    return True


# ── #579: subscription-headroom steering (ADR 0122 D7/D8) ───────────────────────────
# U7 (bd-1i5y.10) exposes a delegate's live subscription usage through
# ``graph.sdk.provider_usage(delegate=…)`` → ``{usable, headroom_pct, binding_window,
# resets_at}`` or None. The board reads it ONLY through that seam (D8) and keeps the
# routing POLICY here, in pure functions, so it is testable on a snapshot dict without
# driving a card. The whole slice turns on D4's invariant: UNKNOWN must equal today, so a
# sibling with no snapshot (the host lacks the call, or the read was flaky) is never
# preferred over and never penalised, and a rung on which NO sibling is known behaves
# byte-for-byte as it did before this slice.


def _headroom_room(snap) -> float | None:
    """How much of ``snap``'s binding window is still free (``headroom_pct``), or None
    when the snapshot is unknown — a non-dict (the SDK returned None / lacks the call) or
    one without a numeric ``headroom_pct`` (#579)."""
    if not isinstance(snap, dict):
        return None
    room = snap.get("headroom_pct")
    return room if isinstance(room, (int, float)) and not isinstance(room, bool) else None


def _headroom_blocked(snap, now_wall) -> bool:
    """Is ``snap`` a sibling that is DOWN until its reset — ``usable: False`` with a
    ``resets_at`` still in the future (#579 D8 decided default: blocked = down until
    resets_at)? Unknown (non-dict) and usable siblings are never blocked. A ``resets_at``
    we cannot compare to ``now_wall`` leaves a ``usable: False`` sibling blocked — never
    steer onto one the host calls unusable."""
    if not isinstance(snap, dict) or snap.get("usable", True):
        return False
    resets = snap.get("resets_at")
    if resets is None:
        return False
    try:
        return resets > now_wall
    except TypeError:
        return True


def rotation_target(
    category: str,
    siblings: list[str],
    current: int,
    spent: set[str],
    *,
    now: float | None = None,
    ignore_marks: bool = False,
    usage: dict | None = None,
) -> int | None:
    """Which sibling at this rung a PROVIDER failure should move to — or ``None`` to stay
    (#362, #420, #579). The next sibling after ``current``, in rung order, that has not
    already failed for this card at this rung (``spent``, by name).

    Rotating within a rung means "this model is fine, its provider is not", so only a
    provider failure rotates: a spent quota must not burn the transient-retry budget on
    the exhausted provider (60s × 5), and a refused model must not burn the capability
    ladder (a stronger model won't bring it back, and when the dead provider is listed at
    every rung, climbing doesn't escape it). Everything else returns ``None`` and keeps its
    existing behaviour: transient infra backs off, capability climbs, terminal blocks.

    The two provider failures treat a sibling MARKED as unable to serve its model
    differently, and deliberately:

    * a QUOTA failure never rotates onto one. It would refuse, and the card would block as
      "no live provider" when all the rung needed was a backoff on the sibling that is
      merely rate-limited — so it stays, and takes that backoff;
    * a REFUSAL does. The mark is evidence, not a verdict: a delegate the operator has
      since repointed at a live model must get its real attempt before the card blocks.

    ``ignore_marks`` is the quota path's LAST resort: once its backoff on the live sibling
    is spent, a marked sibling gets that real attempt too, rather than the card blocking
    while a possibly-repaired provider sits untried.

    ``usage`` maps a sibling name to its ``graph.sdk.provider_usage`` snapshot (or None).
    When any eligible sibling has a known snapshot the rotation prefers the one with the
    MOST headroom, so a provider failure moves the card to the sibling least likely to be
    throttled next (#579). A sibling the snapshot calls down until its reset is skipped
    like a down-marked one. When every eligible sibling is unknown — the default, and
    every host that lacks ``provider_usage`` — today's order stands: the first eligible
    sibling after ``current`` (D4: unknown == today).

    Kept pure and separate from the drive loop so the POLICY is testable on its own — the
    decision is the whole feature, and it was previously buried in a 565-line function
    where the only way to exercise it was to drive an entire card."""
    if category not in _ROTATABLE_CATEGORIES or len(siblings) < 2:
        return None
    n = len(siblings)
    snaps = usage or {}
    now_wall = time.time() if now is None else now
    eligible: list[int] = []
    for step in range(1, n):
        i = (current + step) % n
        name = siblings[i]
        if name in spent:
            continue
        if category == "rate_limit" and not ignore_marks and provider_is_down(name, now=now):
            continue
        if _headroom_blocked(snaps.get(name), now_wall):
            continue
        eligible.append(i)
    if not eligible:
        return None
    best, best_room = None, None
    for i in eligible:
        room = _headroom_room(snaps.get(siblings[i]))
        if room is None:
            continue
        if best_room is None or room > best_room:
            best, best_room = i, room
    return best if best is not None else eligible[0]


def prefer_live_sibling(siblings: list[str], current: int, spent: set[str], *, now: float | None = None) -> int:
    """Where a dispatch at this rung should start: ``current``, unless that sibling is
    marked down (#420) and one that is NOT marked — and has not already failed for this
    card — exists, in which case the first such one after it.

    It only ever moves from a marked sibling to an unmarked one. Between two marked
    siblings it stays put, so a stale mark costs a place in the queue and never an attempt:
    after an operator repoints a delegate and unblocks the card, the repaired provider is
    dispatched, not skipped past."""
    n = len(siblings)
    if n < 2 or not provider_is_down(siblings[current % n], now=now):
        return current
    for step in range(1, n):
        i = (current + step) % n
        if siblings[i] not in spent and not provider_is_down(siblings[i], now=now):
            return i
    return current


def prefer_headroom_sibling(
    siblings: list[str],
    current: int,
    spent: set[str],
    usage: dict,
    *,
    prefer_at: int = 90,
    now: float | None = None,
) -> int:
    """Where a dispatch at this rung should start when the board steers by subscription
    headroom (#579, ADR 0122 D7/D8). Like ``prefer_live_sibling`` it only ever REORDERS —
    it never drops a sibling — and it is a PREFERENCE, not a verdict.

    ``usage`` maps a sibling name to its ``graph.sdk.provider_usage`` snapshot
    (``{usable, headroom_pct, binding_window, resets_at}``) or None when unknown. The
    ``current`` sibling is left where it is unless its own snapshot shows it at or above
    ``prefer_at``% of the binding window used (headroom ≤ ``100 - prefer_at``), or it is
    ``usable: False`` with a reset still in the future; then the dispatch moves to the
    eligible sibling with the most headroom. A sibling is skipped while the snapshot calls
    it down until its ``resets_at``, or while it is still marked down from a refusal
    (#420), and a sibling that already failed this card is never a target.

    Unknown siblings are treated exactly as today — never preferred over, never penalised.
    When NO sibling has a known snapshot there is nothing to steer by, so the result is
    byte-for-byte ``prefer_live_sibling``'s (ADR 0122 D4: unknown == today), which is what
    a host without ``provider_usage`` and ``routing.headroom: false`` both reduce to.

    Pure, like ``rotation_target`` — the policy is the whole feature, so it is tested on a
    snapshot dict without driving a card."""
    n = len(siblings)
    if n < 2:
        return current
    snaps = usage or {}
    if not any(isinstance(snaps.get(s), dict) for s in siblings):
        return prefer_live_sibling(siblings, current, spent, now=now)
    now_wall = time.time() if now is None else now
    floor = 100 - prefer_at  # headroom ≤ this ⇔ at/above prefer_at% of the window used
    # Honour today's down-mark reordering first: it moves off a refused ``current`` onto a
    # live sibling (an unknown one included), a move headroom must not undo.
    start = prefer_live_sibling(siblings, current, spent, now=now)
    cur_snap = snaps.get(siblings[start % n])
    cur_room = _headroom_room(cur_snap)
    cur_low = cur_room is not None and cur_room <= floor
    if not (cur_low or _headroom_blocked(cur_snap, now_wall)):
        return start
    best, best_room = None, None
    for step in range(n):
        i = (start + step) % n
        name = siblings[i]
        if i != start % n and name in spent:
            continue
        if _headroom_blocked(snaps.get(name), now_wall) or provider_is_down(name, now=now):
            continue
        room = _headroom_room(snaps.get(name))
        if room is None:
            continue
        if best_room is None or room > best_room:
            best, best_room = i, room
    return best if best is not None else start


# ── #581: usage_policy — keep an account under a target % (ADR 0122 D8) ──────────────
# The LOWEST-precedence routing reorder: exclusive > gates > down/blocked > headroom >
# policy. A rule ``{account, keep_under, prefer, tiers}`` keeps ``account``'s used-% of
# its binding window UNDER ``keep_under`` by opening a matching-tier card on the ``prefer``
# delegate — but only when ``prefer`` is already in the rung (after the B2 exclusive
# filter) and ELIGIBLE: not already spent this card, not down-marked (#420), not blocked
# (``usable: False`` with a future reset). Like the headroom functions it only ever
# REORDERS within the rung; it never adds a delegate the rung lacks, never overrides
# exclusive/gates/down marks, and — D4 — an UNKNOWN account snapshot leaves the pick
# byte-for-byte as B5 left it. Applied AFTER headroom, with the same used-% threshold
# so policy cannot steer back onto a sibling headroom just left.
#
# Kept PURE and split from the drive, like ``rotation_target`` / ``prefer_headroom_sibling``,
# so the policy is testable on a snapshot dict — and so B7b's effective-routes view can call
# ``policy_decision`` and explain the pick identically to how dispatch makes it.


def _rule_tiers(rule) -> set[str]:
    """The canonical tiers a usage_policy rule applies to. A missing/empty ``tiers`` means
    EVERY tier — the rule is unconditional on difficulty — returned here as the empty set,
    which ``policy_decision`` reads as "matches any tier"."""
    raw = rule.get("tiers") if isinstance(rule, dict) else None
    if not raw:
        return set()
    if isinstance(raw, str):
        raw = [raw]
    return {canonical_tier(str(t).strip()) for t in raw if str(t).strip()}


def _account_used_pct(snap) -> float | None:
    """An account's used-% of its binding window (``100 - headroom_pct``), or None when the
    snapshot is unknown — the D4 "unknown == today" case a policy rule never fires on."""
    room = _headroom_room(snap)
    return None if room is None else 100 - room


def policy_decision(siblings, current, tier, usage, policy, *, spent=None, now=None, prefer_at=90):
    """Which sibling the usage_policy steers this rung's next dispatch onto, and why
    (#581, ADR 0122 D8). PURE — the drive's ``apply_usage_policy`` and B7b's effective-routes
    view both call this, so the display can never drift from the dispatch decision.

    ``usage`` maps a name (a rule's ``account`` AND each rung sibling) to its
    ``graph.sdk.provider_usage`` snapshot (or None when unknown). ``spent`` is the set of
    sibling names that already failed this card at this rung; ``now`` overrides wall time
    for the reset comparisons (tests). ``prefer_at`` is the live headroom used-%
    threshold; pass None when headroom routing is disabled. A known preferred sibling
    at/above that threshold cannot be selected by policy; unknown headroom is unchanged.

    Returns a dict: ``index`` — the sibling index to open on (== ``current`` when no rule
    fires); ``rule`` — the rule that fired, or None; ``reason`` — a one-line explanation, or
    None when nothing fired; ``account`` / ``used_pct`` / ``prefer`` — the fired rule's
    account, its used-%, and the delegate steered to (for the view), all None otherwise.

    A rule fires when ALL hold: its (canonical) tier set contains ``tier`` (or it names no
    tiers); its account's snapshot is KNOWN and used-% ≥ ``keep_under``; and ``prefer`` is
    in ``siblings`` and eligible — not spent, not down-marked, not blocked, and below the
    enabled headroom threshold when its usage is known. The FIRST rule
    in list order that fully fires wins; everything else leaves ``current`` in place. A
    ``keep_under`` outside 1..100 or an otherwise malformed rule is skipped defensively (the
    config seam refuses them up front; this stays safe if one slips through)."""
    none = {"index": current, "rule": None, "reason": None, "account": None, "used_pct": None, "prefer": None}
    n = len(siblings)
    if n == 0 or not policy:
        return none
    spent = spent or set()
    snaps = usage if isinstance(usage, dict) else {}
    now_wall = time.time() if now is None else now
    tier_c = canonical_tier(str(tier or ""))
    for rule in policy:
        if not isinstance(rule, dict):
            continue
        tiers = _rule_tiers(rule)
        if tiers and tier_c not in tiers:
            continue
        try:
            keep_under = int(rule.get("keep_under"))
        except (TypeError, ValueError):
            continue
        if not 1 <= keep_under <= 100:
            continue
        account = str(rule.get("account") or "").strip()
        prefer = str(rule.get("prefer") or "").strip()
        # Never ADD a delegate the rung (after the exclusive filter) doesn't contain.
        if not account or not prefer or prefer not in siblings:
            continue
        used = _account_used_pct(snaps.get(account))
        if used is None or used < keep_under:
            continue  # unknown == today; still under the target leaves the pick alone
        # Never steer onto a spent, down (#420) or blocked (usable:False) sibling — the
        # same bars headroom honours, and the precedence levels above policy.
        if prefer in spent or provider_is_down(prefer, now=now) or _headroom_blocked(snaps.get(prefer), now_wall):
            continue
        prefer_used = _account_used_pct(snaps.get(prefer))
        if prefer_at is not None and prefer_used is not None and prefer_used >= prefer_at:
            continue
        reason = (
            f"usage_policy: {account} at {used:.0f}% used ≥ keep_under {keep_under}% "
            f"→ prefer {prefer} for {tier_c or 'default'}"
        )
        return {
            "index": siblings.index(prefer),
            "rule": rule,
            "reason": reason,
            "account": account,
            "used_pct": used,
            "prefer": prefer,
        }
    return none


def apply_usage_policy(siblings, current, tier, usage, policy, *, spent=None, now=None, prefer_at=90):
    """The usage_policy pick for the drive's sibling selection: ``(index, reason | None)``
    (#581). A thin wrapper over ``policy_decision`` — applied AFTER B5's headroom preference
    and LOWEST in precedence, it only reorders within the already exclusive-filtered, live
    rung and never fires on an unknown account (D4). ``reason`` is set only when a rule
    actually fired, so the caller logs exactly the rule that steered the card."""
    decision = policy_decision(siblings, current, tier, usage, policy, spent=spent, now=now, prefer_at=prefer_at)
    return decision["index"], decision["reason"]


def rung_delegates(value) -> list[str]:
    """One ladder rung → its interchangeable delegate names, in declaration order.

    A rung is a CAPABILITY tier. The delegates WITHIN a rung are interchangeable
    PROVIDERS of that capability — that distinction is the whole point (#362):

    * climbing a rung means "a stronger model may succeed where a weaker one failed";
    * rotating within a rung means "this model is fine, its PROVIDER is not" — a spent
      quota (#362), or a provider that can't serve its model at all (#420).

    A rate limit is not a capability signal, and before this it consumed the capability
    ladder's budget as though it were — the same category error #339 fixed for infra
    dispatch failures. 644 rate-limit lines in one agent's log, each one sleeping 60s and
    re-dispatching the SAME exhausted provider up to five times before blocking the card,
    while five other declared, working ACP coders sat idle.

    ``"sonnet"`` → ``["sonnet"]``, so a string rung behaves EXACTLY as before and every
    existing config is untouched. Blanks and duplicates are dropped, order preserved."""
    raw = value if isinstance(value, (list, tuple)) else [value]
    out: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name and name not in out:
            out.append(name)
    return out


LIVE_STR_KNOBS = ("coder",)
_CONFIG_SECTION = "project_board"


def _knob_int(cfg: dict, key: str, default: int, *, floor: int) -> int:
    """``int(cfg[key])`` floored — the one coercion every live knob shares, so the
    constructor and ``reload()`` can't drift on what "1" or "-1" means."""
    return max(floor, int(cfg.get(key, default)))


# The bool-knob coercion lives in store.knob_bool (ONE helper — store.annotate_next_action
# reads the same knobs and must not drift on what "false" means); the loop's name stays.
_knob_bool = knob_bool


def _plugin_section(new_config) -> dict:
    """The ``project_board`` section out of whatever the host handed ``reload()``:
    the ``LangGraphConfig`` (``.plugin_config[section]``, the documented ADR 0018
    payload), or a plain dict — either the section itself or a ``{section: {...}}``
    wrapper. Anything else ⇒ ``{}`` (reload becomes a no-op, never a crash)."""
    if new_config is None:
        return {}
    pconf = getattr(new_config, "plugin_config", None)
    if isinstance(pconf, dict):
        sec = pconf.get(_CONFIG_SECTION)
        return sec if isinstance(sec, dict) else {}
    if isinstance(new_config, dict):
        inner = new_config.get(_CONFIG_SECTION)
        if isinstance(inner, dict):
            return inner
        return new_config
    return {}


# ── operator cancel of an in-flight drive (#211) ──────────────────────────────
# The cancel verbs (the board_cancel_feature tool, POST …/cancel) live in the same
# process as the loop but hold no handle on it. This process-stable sys.modules slot
# (the coder_seam #178 pattern — survives a plugin reload, which re-imports this
# module while the loop surface keeps running) maps fid → the running drive task, so
# a cancel can stop the coder instead of letting the drive run on to open a PR.
_DRIVE_SLOT_PREFIX = "project_board.live_drives::"


def _drive_slot():
    # The plugin-root package (`project_board` / the host's `protoagent_plugin_<id>`),
    # NOT the module's parent. loop.py used to live at `<root>.loop`, so its
    # `rsplit(".", 1)[0]` was the root; after the #268 split this module is
    # `<root>.loop._common`, so we take the first component to keep the SAME
    # process-stable slot key the monolith used (a reload must find the same slot).
    pkg = __name__.split(".")[0] if "." in __name__ else __name__
    name = _DRIVE_SLOT_PREFIX + pkg
    holder = sys.modules.get(name)
    if holder is None:
        holder = types.ModuleType(name)
        holder.__doc__ = "Process-stable holder for project_board's running drive tasks (#211) — data, not code."
        holder.drives = {}
        holder = sys.modules.setdefault(name, holder)  # atomic install — see store._br_lock
    return holder


def _register_drive(fid: str, task) -> None:
    _drive_slot().drives[fid] = task


def _unregister_drive(fid: str, task) -> None:
    drives = _drive_slot().drives
    if drives.get(fid) is task:
        drives.pop(fid, None)


def live_drive(fid: str):
    """The running drive task for ``fid``, or None."""
    task = _drive_slot().drives.get(fid)
    return None if task is None or task.done() else task


DRIVE_CANCEL_TIMEOUT = 5.0


class DriveStopUnconfirmed(RuntimeError):
    """A live drive could not be confirmed stopped by the cancel deadline."""


def request_drive_cancel(fid: str) -> bool:
    """Cancel and wait for the drive, including dispatch_coder's teardown.

    Call from a worker thread (the API uses asyncio.to_thread), never the drive's
    event loop. False means no live drive; an unconfirmed stop raises instead of
    claiming that a scheduled cancellation has already stopped the coder.
    """
    task = _loop.live_drive(fid)
    if task is None:
        return False
    loop = task.get_loop()
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is loop:
        raise DriveStopUnconfirmed("cannot wait on the drive's event loop; use a worker thread")

    stopped = threading.Event()

    def cancel_and_watch():
        if task.done():
            stopped.set()
            return
        task.add_done_callback(lambda _task: stopped.set())
        # A second cancel can interrupt the awaited subprocess teardown itself.
        if not task.cancelling():
            task.cancel()

    try:
        loop.call_soon_threadsafe(cancel_and_watch)
    except RuntimeError as exc:
        raise DriveStopUnconfirmed("drive event loop is unavailable; stop not confirmed") from exc
    if not stopped.wait(DRIVE_CANCEL_TIMEOUT):
        raise DriveStopUnconfirmed(f"drive did not stop within {DRIVE_CANCEL_TIMEOUT:g}s")
    if getattr(task, "_board_coder_teardown_failed", False):
        raise DriveStopUnconfirmed("coder teardown failed; subprocess stop not confirmed")
    return True


# ── live-loop registry (ADR 0326, #326) ──────────────────────────────────────
# The merged-verify budget reset verb (the board_reset_merged_verify_budget tool)
# must clear the RUNNING loop's in-process budget cache, not just the persisted label:
# ``_budget_get`` lets that cache win over the bead's labels (#259), so a cached
# exhausted count would keep holding the auto-merge edge even after the label is gone.
# The verb holds no handle on the loop, so — like ``_drive_slot`` — the live loop
# publishes itself into a process-stable ``sys.modules`` data slot (survives a plugin
# reload, which re-imports this module while the loop surface keeps running). One loop
# per process; last writer wins. Distinct from setup_check's `project_board.live_loop::`
# snapshot slot — that one holds the running loop's CONFIG snapshot, this one the live
# loop OBJECT; a shared name would cross the two holders' attributes.
_LOOP_SLOT_PREFIX = "project_board.loop_instance::"


def _loop_slot():
    # The plugin-root package (`project_board` / the host's `protoagent_plugin_<id>`),
    # NOT the module's parent. loop.py used to live at `<root>.loop`, so its
    # `rsplit(".", 1)[0]` was the root; after the #268 split this module is
    # `<root>.loop._common`, so we take the first component to keep the SAME
    # process-stable slot key the monolith used (a reload must find the same slot).
    pkg = __name__.split(".")[0] if "." in __name__ else __name__
    name = _LOOP_SLOT_PREFIX + pkg
    holder = sys.modules.get(name)
    if holder is None:
        holder = types.ModuleType(name)
        holder.__doc__ = "Process-stable holder for project_board's running loop (#326) — data, not code."
        holder.loop = None
        holder = sys.modules.setdefault(name, holder)  # atomic install — see store._br_lock
    return holder


def _register_loop(loop) -> None:
    _loop_slot().loop = loop


def _unregister_loop(loop) -> None:
    slot = _loop_slot()
    if slot.loop is loop:
        slot.loop = None


def live_loop():
    """The running BoardLoop for this process, or None (loop never started)."""
    return _loop_slot().loop


def worked_by_the_loop(fid: str, *, own_task=None) -> str:
    """What the loop is doing with ``fid`` right now, or ``""`` when nothing (#398). Three
    signals span a card's time in the loop's hands: a live drive task (the process-stable
    registry the cancel verbs read), a claimed build's file hold, and a running review gate.
    The review reconcile applies this same liveness guard before it touches a card (#340,
    #323), and so does #437's attach.

    ``own_task`` is the caller's own PR-reconcile task. An edge running INSIDE that task
    (the external-review bounce, #473) must not count its own reconcile as "the loop is
    still working it" — it IS that work, and the check would refuse it on every pass."""
    if _loop.live_drive(fid) is not None:
        return "a coder drive is still building it"
    loop = _loop.live_loop()
    if loop is not None and (fid in loop._inflight_files or fid in loop._review_inflight):
        return "the loop is still working it (a claimed build or a running review gate)"
    card_task = getattr(loop, "_card_tasks", {}).get(fid) if loop is not None else None
    if card_task is not None and (own_task is None or card_task is not own_task):
        return "the loop is still working it (its PR reconcile — rebase, merge gate or review — is running)"
    return ""


def requeue_refusal(fid: str, *, own_task=None) -> str:
    """Why ``fid`` must not be requeued right now, or ``""`` (#398). Every edge that puts a
    card back to ready from outside the loop — board_requeue_feature, board_requeue_ci_fix,
    POST /features/{fid}/ci and /review — refuses while the loop is still working it. A
    requeue pulled `bd-p8ft` out from under its own live CI-fix round. The round's hand-off
    then failed and the card went terminal with an open PR, and a first build requeued the
    same way loses its finished work to the rebuild. Refused, not overridden: the round
    moves the card on by itself when it ends."""
    doing = worked_by_the_loop(fid, own_task=own_task)
    if not doing:
        return ""
    return (
        f"{fid} can't be requeued while {doing} — a requeue now would pull the card out from "
        "under a round that has not finished. Wait for the round to end (it moves the card on by "
        "itself, and you can requeue from there), or cancel the card (board_cancel_feature) if the "
        "build must stop"
    )


def reset_merged_verify_budget(fid: str, store) -> bool:
    """Invalidate the live loop's in-process merged-verify budget for ``fid`` so an
    operator's budget reset takes effect on the NEXT reconcile without a host restart
    (ADR 0326, #326). The store already dropped the persisted `budget:merged-verify:<n>`
    label, but ``_budget_get`` lets the loop's cache win over the labels (#259), so a
    cached exhausted count would keep holding the auto-merge edge. Delegates to the live
    loop's ``_invalidate_merged_verify_budget`` (PINS the count to 0 under the reset lock
    and re-clears the label there too) so a reconcile that has ALREADY read the at-cap
    count can't slip its ``max+1`` exhaustion sentinel in after the reset — the sentinel
    write is a compare-and-set under the same lock and now reads the pinned 0. Thread-safe
    across the worker thread the reset verb runs on and the loop's async reconcile (the
    same cross-thread pattern as ``live_drive``). Returns True when a live loop was found
    to invalidate (False when the loop never started — nothing in-process to invalidate,
    the store's label clear alone suffices for the next process)."""
    loop = live_loop()
    if loop is None:
        return False
    loop._invalidate_merged_verify_budget(fid, store)
    return True


def forget_timeout_count(fid: str) -> bool:
    """Drop the live loop's cached timeout count for ``fid`` after an operator unblock
    (#378), so the next ``_budget_get`` re-reads it from the bead. ``clear_blocked`` resets
    the persisted count when it releases a card parked as `too-wide`, but the loop's cache
    wins over the labels (#259): without this, a retry after raising `coder_timeout_s`
    would re-park on its very first timeout. Forgetting — not pinning 0 — is right for any
    unblock: the cache simply re-syncs with whatever the bead now says. No lock needed: a
    blocked card has no drive in flight to race. Returns False when no loop is running."""
    loop = live_loop()
    if loop is None:
        return False
    loop._budget_cache("timeout").pop(fid, None)
    return True


def cancel_pr_comment(fid: str) -> str:
    return f"cancelled by operator — see card {fid}"


def cancel_side_effects(fid: str, pr_url: str = "", *, cwd: str = ".") -> dict:
    """What a cancel must do BEYOND the store edge (#211): close the card's open PR
    (best-effort — a gh failure logs a warning and never blocks the cancel) and stop
    its in-flight drive, if any. Shared by the tool and the route; sync, so it runs
    in the tool's worker thread as-is and via ``asyncio.to_thread`` from the route."""
    out = {"pr_closed": False, "pr_detail": "", "drive_cancelled": False}
    if pr_url:
        ok, detail = worktree.close_pr_sync(pr_url, comment=cancel_pr_comment(fid), cwd=cwd)
        if ok and detail in (worktree.PR_ALREADY_MERGED, worktree.PR_ALREADY_CLOSED):
            # Nothing to close — say which, never "closed" (and never ask for a by-hand
            # close of merged work).
            out["pr_detail"] = detail
            log.info("[project_board] %s cancelled — %s %s, nothing to close", fid, pr_url, detail)
        elif ok:
            out["pr_closed"] = True
            log.info("[project_board] %s cancelled — closed %s", fid, pr_url)
        else:
            out["pr_detail"] = detail[:300]
            log.warning("[project_board] %s cancelled — could not close %s: %s", fid, pr_url, detail[:300])
    try:
        out["drive_cancelled"] = _loop.request_drive_cancel(fid)
    except DriveStopUnconfirmed as exc:
        out.update(drive_stopped=False, drive_detail=str(exc))
        log.warning("[project_board] %s cancelled — %s", fid, exc)
    if out["drive_cancelled"]:
        log.info("[project_board] %s cancelled — stopped its in-flight drive", fid)
    return out


# ── operator unblock of a review-gate block (#512) ───────────────────────────────
# When the in-loop review gate exhausts its fix budget it BLOCKS the card — either
# "review findings persist after N fix attempt(s) — needs human review" (the same finding
# survived every round) or "new findings each round after N fix attempt(s) (rounds
# conflict) — needs a design call; needs human review" (#514 slice 2: disjoint findings
# each round) — AND leaves a `failure`
# status under worktree.GATE_STATUS_CONTEXT on the PR head (reconcile.py ~2938).
# ``store.clear_blocked`` alone lifts the blocked flag but touches neither the review
# substate nor that status, so the card lands back in_review with no review substate and a
# board-authored `failure` the #323 adoption reads as fail-closed — it can promote only if
# an operator hand-edits GitHub statuses (the careercoach#17 symptom #512 fixes). An unblock
# of such a card must therefore also DECIDE the gate: re-arm it (the default — the next
# reconcile re-reviews the live head) or, on an explicit operator override, SUPERSEDE the
# board's own failure with a recorded human acceptance.
_UNBLOCK_GH_TIMEOUT = 30.0
_UNBLOCK_REARM_STATUS_DESC = "Review gate re-armed by operator unblock"
_UNBLOCK_OVERRIDE_STATUS_DESC = "Operator override — review findings accepted by a human"
# The reason shape the in-loop review gate writes when it exhausts its review-fix budget
# (reconcile.py ~3384). Since #514 slice 2 that budget block takes one of TWO wordings —
# "review findings persist after … fix attempt(s) — needs human review" (same finding
# survived) and "new findings each round after … fix attempt(s) (rounds conflict) — needs
# a design call; needs human review" (disjoint findings) — so the fingerprint can no longer
# key off "review findings persist after", which only the first carries. Both wordings DO
# share "<n> fix attempt(s)" and "needs human review", and those two together still
# fingerprint THAT block and nothing else: a hand block (board_block_feature / POST /block)
# carries an operator reason, a transient failure carries a classifier reason ("needs
# triage", not "needs human review"), and the external-review block says "external review
# FAILED … after N review fix round(s)" (a DIFFERENT panel, "fix round(s)" not "fix
# attempt(s)") — none match both markers.
_REVIEW_GATE_BLOCK_MARKERS = ("fix attempt(s)", "needs human review")


# #653: the reason a drive writes when a fix round that an EXTERNAL review bounce
# triggered produces NO new commit — the coder ran and DECLINED the finding rather than
# committing a change it judged out of scope. A terminal block owned by the operator: the
# ladder is never climbed (a stronger model would decline the same finding), and the
# operator either pushes a fix by hand or rules the finding out of scope
# (``board_unblock_feature --override-review``), which ``unblock_side_effects`` audits. The
# ``ext-review-bounced:<sha>`` stamp is LEFT on the head through all of this, so reconcile's
# panel edge keeps HOLDING that head instead of dispatching another fix round for it.
EXTERNAL_FINDING_DECLINED_REASON = "needs operator: external finding the coder declined"


def _is_external_finding_block(feature_before: dict) -> bool:
    """True ONLY for a card the drive terminal-blocked because a fix round an EXTERNAL
    review bounce triggered produced no commit (#653) — the coder declined the finding.
    Keyed off the #653 marker in the ``blocked_reason``, the same shape
    ``_is_review_gate_block`` uses, and only while the card is still blocked (so a stale
    reason comment on an already-unblocked card reads False)."""
    labels = set(feature_before.get("labels") or [])
    blocked_now = LABEL_BLOCKED in labels or feature_before.get("board_state") == "blocked"
    reason = str(feature_before.get("blocked_reason") or "")
    return blocked_now and EXTERNAL_FINDING_DECLINED_REASON in reason


def _external_bounce_head(feature: dict) -> str:
    """The short sha stamped in this card's ``ext-review-bounced:<sha>`` label (#473), or
    ``""``. The head an external review bounced; #653 names it in the out-of-scope audit
    comment so the trail records exactly which head the operator ruled on."""
    prefix = store_mod.LABEL_EXTERNAL_REVIEW_BOUNCED_PREFIX
    for label in feature.get("labels") or []:
        text = str(label)
        if text.startswith(prefix):
            return text[len(prefix) :]
    return ""


def _is_review_gate_block(feature_before: dict) -> bool:
    """True ONLY for a card the in-loop review gate itself blocked by exhausting its
    review-fix budget. Requires BOTH that the card is still blocked (the projection is read
    pre-``clear_blocked``, so a review-gate block shows the ``blocked`` label / state) AND
    that its latest ``blocked_reason`` is the gate's exhaustion marker. A hand block, a
    different failure, or a STALE ``blocked_reason`` comment left on a card that is no longer
    blocked all read False — so an unblock leaves their review verdict, SHA pin, budget and
    gate status untouched (#512 review: a blanket in_review+pr_url guard clobbered them)."""
    labels = set(feature_before.get("labels") or [])
    blocked_now = LABEL_BLOCKED in labels or feature_before.get("board_state") == "blocked"
    reason = str(feature_before.get("blocked_reason") or "")
    return blocked_now and all(marker in reason for marker in _REVIEW_GATE_BLOCK_MARKERS)


def _post_gate_status_sync(
    slug: str, head: str, *, state: str, description: str, target_url: str = "", cwd: str = "."
) -> tuple[bool, str]:
    """Publish a commit status under ``worktree.GATE_STATUS_CONTEXT`` at ``head``, synchronously
    — the sync sibling of ``worktree.post_review_status`` for the unblock verbs (a worker thread
    with no event loop). Mirrors its fields (state / context / description + an optional
    ``target_url``), coerces an unknown state to ``error`` and truncates the description to
    GitHub's 140-char cap exactly as it does, and NEVER posts under the external panel's legacy
    ``QA panel`` context (#512 r4). Returns ``(ok, detail)``; never raises."""
    if not slug or not head:
        return False, "missing slug/head"
    if state not in worktree._STATUS_STATES:
        state = "error"
    description = (description or "")[: worktree._STATUS_DESCRIPTION_MAX]
    fields = [
        "-f",
        f"state={state}",
        "-f",
        f"context={worktree.GATE_STATUS_CONTEXT}",
        "-f",
        f"description={description}",
    ]
    if target_url:
        fields += ["-f", f"target_url={target_url}"]
    try:
        rc, _out, err = worktree._gh_sync(
            "api", "--method", "POST", f"/repos/{slug}/statuses/{head}", *fields, cwd=cwd, timeout=_UNBLOCK_GH_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001 — missing gh / timeout / bad cwd
        return False, str(exc)[:300]
    return (rc == 0), ("" if rc == 0 else (err or "").strip()[:300])


def unblock_side_effects(
    fid: str, feature_before: dict, store, *, override_review: bool = False, cwd: str = "."
) -> dict:
    """What an unblock must do BEYOND ``store.clear_blocked`` when the card was a review-gated
    in_review PR (#512). Shared by the route and the tool; sync, so it runs in the tool's
    worker thread as-is and via ``asyncio.to_thread`` from the route. NEVER raises — the unblock
    itself already happened, so every gh/store failure is logged and reported in the returned
    dict rather than thrown.

    ``store`` is the caller's OWN board (``get_store(**store_kw)`` with the operator's configured
    ``db_path``), threaded in so the substate/budget writes land in the SAME database the
    ``clear_blocked`` before them did — resolving it afresh here would fall back to the instance
    default and write to the wrong store (#512 review).

    ``feature_before`` is the card's projection read BEFORE ``clear_blocked`` (it still carries
    the ``in-review`` label, ``pr_url`` and ``blocked_reason`` a blocked card has). The helper
    handles an external-finding-declined block with an explicit override by posting an
    out-of-scope audit comment, preserving the bounce stamp and returning
    ``{"review": "out-of-scope", "head": head}``. It posts no gate status or review-clean pin.
    Otherwise it acts ONLY on a card the REVIEW GATE itself blocked while it was an in_review PR (see
    ``_is_review_gate_block``) and that the loop is NOT still working — anything else (a hand
    block, a different failure, a card no longer blocked, or one the loop still drives) returns
    ``{"review": "n/a"}`` and does nothing. When it acts it reads the PR's LIVE head
    synchronously; an unreadable head posts no status and returns ``{"review": "head-unknown"}``
    (the unblock still succeeds, r3).

    - Default (``override_review=False``) — **re-arm the gate.** Set the review substate to
      ``review-pending`` and reset the ``review-fix`` budget, so the next reconcile's resume
      edge (reconcile.py ~1291) re-runs the gate on the CURRENT head with a fresh budget; and
      post a ``pending`` ``board/review-gate`` status at that head, superseding the board's own
      ``failure``. Returns ``{"review": "re-armed", "head": head}``.
    - ``override_review=True`` — **explicit operator override.** Post a ``success``
      ``board/review-gate`` status at the live head, set ``review-clean`` PINNED to that head,
      and record an audit comment naming the override, the head and the prior block reason. The
      ordinary merged-state / CI / auto-merge gates still decide the merge; a later push leaves
      the pin stale, so an override never covers an unreviewed head. Returns ``{"review":
      "overridden", "head": head}``.
    """
    feature_before = feature_before or {}
    labels = set(feature_before.get("labels") or [])
    pr_url = str(feature_before.get("pr_url") or "").strip()
    in_review = LABEL_IN_REVIEW in labels or feature_before.get("board_state") == "in_review"
    # #653: an EXTERNAL-finding-declined block is the drive's terminal hold for a no-commit
    # fix round after an external review bounce (the coder judged the finding out of scope).
    # It is NOT a review-gate block, so the re-arm / override-the-gate machinery below does
    # not apply — its override meaning is the OPERATOR ruling the finding out of scope. Record
    # that in an audit comment and stop. The ``ext-review-bounced:<sha>`` stamp is LEFT on the
    # head on purpose: reconcile's panel edge keeps HOLDING that head, so the loop never
    # dispatches another fix round for it. Only on an explicit override — a plain unblock of
    # such a card asks the coder to try again, which is today's unchanged path.
    if override_review and _is_external_finding_block(feature_before):
        short = _external_bounce_head(feature_before)
        result = {"review": "out-of-scope"}
        if short:
            result["head"] = short
        note = f"operator ruled out of scope: external finding at head {short or '?'}"
        try:
            store.comment(fid, note)
        except Exception as exc:  # noqa: BLE001 — the unblock already happened; the trail is best-effort
            result["comment_error"] = str(exc)[:300]
            log.warning("[project_board] %s unblock out-of-scope: audit comment not posted: %s", fid, exc)
        return result
    # Act ONLY on a card the REVIEW GATE itself blocked while it was an in_review PR with a PR.
    # A blanket in_review+pr_url guard also re-armed a hand-blocked card, a card blocked for a
    # different reason, and (with override) a card carrying a valid review-clean verdict — each
    # time removing that verdict + its SHA pin, resetting the review-fix budget and posting a
    # pending status over a passing head (#512 review). ``_is_review_gate_block`` keeps the verb
    # to the one block it was built to lift.
    if not (in_review and pr_url and _is_review_gate_block(feature_before)):
        return {"review": "n/a"}
    # And never decide the gate out from under the loop — a live coder drive, a claimed build or
    # a RUNNING review gate (#512 review: there was no liveness guard). Its own verdict write
    # would race ours; a re-arm or override mid-review could land review-pending/clean over a
    # head the gate is still judging. A blocked card normally has no drive in flight, but this is
    # the same liveness check the review reconcile (#323) and attach (#437) apply before touching
    # a card. Refused, not forced: the loop moves the card on by itself, and the operator can
    # unblock once it has.
    busy = worked_by_the_loop(fid)
    if busy:
        log.info("[project_board] %s unblock: review gate left undecided — %s", fid, busy)
        return {"review": "n/a"}

    _number, slug = _parse_pr_url(pr_url)
    head = ""
    try:
        rc, out, _err = worktree._gh_sync(
            "pr", "view", pr_url, "--json", "headRefOid", "--jq", ".headRefOid", cwd=cwd, timeout=_UNBLOCK_GH_TIMEOUT
        )
        if rc == 0:
            head = (out or "").strip()
    except Exception as exc:  # noqa: BLE001 — missing gh / timeout / bad cwd
        log.warning("[project_board] %s unblock: could not read live PR head for %s: %s", fid, pr_url, exc)
    if not head or not slug:
        # An unreadable head means we cannot name the commit a verdict would pin to, so NOTHING
        # is posted — a status must never land against a head we did not read (r3).
        log.warning("[project_board] %s unblock: live PR head unreadable for %s — no gate status posted", fid, pr_url)
        return {"review": "head-unknown"}

    if override_review:
        result = {"review": "overridden", "head": head}
        ok, detail = _post_gate_status_sync(
            slug, head, state="success", description=_UNBLOCK_OVERRIDE_STATUS_DESC, target_url=pr_url, cwd=cwd
        )
        result["status_posted"] = ok
        if not ok:
            result["status_detail"] = detail
            log.warning("[project_board] %s unblock override: gate success status not posted: %s", fid, detail)
        prior = str(feature_before.get("blocked_reason") or "").strip()
        note = (
            "review-clean set by operator override — review findings accepted by a human; "
            f"board/review-gate marked success on head {head[:12]}"
            + (f" (prior block: {prior})" if prior else "")
            + f": {pr_url}"
        )
        try:
            # PIN the clean verdict to the live head: a later push leaves the pin stale and the
            # merge gate declines, so an override never covers a head nothing reviewed.
            store.set_review_substate(fid, LABEL_REVIEW_CLEAN, note=note, head_sha=head)
        except Exception as exc:  # noqa: BLE001 — the unblock already happened
            result["substate_error"] = str(exc)[:300]
            log.warning("[project_board] %s unblock override: review-clean not set: %s", fid, exc)
        return result

    result = {"review": "re-armed", "head": head}
    try:
        store.set_review_substate(
            fid,
            LABEL_REVIEW_PENDING,
            note=f"review gate re-armed by operator unblock — re-reviewing the current head {head[:12]}: {pr_url}",
        )
    except Exception as exc:  # noqa: BLE001 — the unblock already happened
        result["substate_error"] = str(exc)[:300]
        log.warning("[project_board] %s unblock: review-pending not set: %s", fid, exc)
    try:
        store.clear_budgets(fid, ["review-fix"])
    except Exception as exc:  # noqa: BLE001 — bookkeeping must never break the unblock
        result["budget_error"] = str(exc)[:300]
        log.warning("[project_board] %s unblock: review-fix budget not reset: %s", fid, exc)
    # The running loop's in-process budget cache wins over the label the store just reset
    # (#259); a blocked card has no drive in flight to race, so popping is safe (the next
    # reconcile re-derives 0 from the now-cleared label).
    loop = live_loop()
    if loop is not None:
        loop._budget_cache("review-fix").pop(fid, None)
    ok, detail = _post_gate_status_sync(
        slug, head, state="pending", description=_UNBLOCK_REARM_STATUS_DESC, target_url=pr_url, cwd=cwd
    )
    result["status_posted"] = ok
    if not ok:
        result["status_detail"] = detail
        log.warning("[project_board] %s unblock: re-arm pending status not posted: %s", fid, detail)
    return result


_MAX_MODE_JUDGE_SYS = (
    "You are a strict code reviewer choosing the best of several diffs for the same "
    "task. Pick the one that most completely and correctly satisfies the acceptance "
    "criteria. Answer with ONLY the candidate number."
)

# The loop's bounded re-dispatch counters ↔ their persisted `budget:<kind>` label
# kinds (#259): budget kind → the fid-keyed cache dict on BoardLoop. Bead state is
# the durable source of truth — every consult goes through `_budget_get` (cache
# miss → derive from the bead's labels), every spend through `_budget_set` and
# every reset through `_budget_reset` (cache + label together), so a freshly
# constructed loop resumes each budget where the old process left it and an
# exhausted budget blocks instead of silently re-arming.
_BUDGET_KINDS: dict[str, str] = {
    "ci-fix": "_ci_fix_attempts",
    "goal-fix": "_goal_fix_attempts",
    "gate-fix": "_gate_fix_attempts",
    "req-fix": "_req_fix_attempts",
    "empty-result": "_empty_results",
    "rebase": "_rebase_attempts",
    "merged-verify": "_merged_verify_attempts",
    "auto-merge": "_auto_merge_failures",
    "review-fix": "_review_fix_attempts",
    "ext-review-fix": "_ext_review_fix_attempts",  # #473: the external QA panel's fix rounds
    "review-run": "_review_run_failures",
    # Cumulative CoderTimeouts on this card (#378). Not a fix budget like its siblings —
    # nothing retries on it — but it wants exactly their durability: the count must survive
    # a loop restart, or an oversized card resets to zero every reload and never reaches the
    # threshold that asks for a decomposition.
    "timeout": "_timeout_attempts",
    # #753: the raised coder timeout (milliseconds) a card earned with its FIRST timeout —
    # 1.5x the budget that expired, granted once per card. 0/absent = never raised. Durable
    # for the same reason as `timeout`: a restart must neither forget the raise nor grant a
    # second one. Not reset by a review pass or an unblock (only the terminal edges clear it).
    "timeout-raise-ms": "_timeout_raise_ms",
    "unblock-retry": "_unblock_retries",
    "ledger-only": "_ledger_only_attempts",
}

# How many ledger-only follow-ups one card may get before the requirement gate falls
# through to its ordinary `req-fix` bounce (#382). ONE: a coder that ignores an
# instruction whose entire content is "write these lines" is not going to be talked
# round by a second identical ask — at that point the miss stops looking like a slip,
# and the normal bounce, which also re-examines the work itself, is the right next move.
_LEDGER_ONLY_MAX = 1

# Which classifier categories the blocked sweep will clear on its own. A block self-heals
# only when the thing that caused it is the kind that passes: a rate limit, a network or
# timeout blip, a base that moved under the build. `auth` and `terminal` are deliberately
# absent — no amount of waiting fixes a bad credential or an unrecognised failure, and
# silently re-running those burns budget while looking like progress.
_SELF_HEALING_BLOCKS = frozenset({"rate-limit", "transient", "merge-conflict"})
# How many times one card may be auto-unblocked before the operator is told instead.
# Deliberately small: a card that has failed transiently three times is not unlucky, it
# has a problem a human needs to see.
_UNBLOCK_RETRY_MAX = 2
# How long one blocked-card alert suppresses an identical repeat. Long, because a blocked
# card can sit for hours and the inbox's 300s default would re-alert on every restart —
# the exact noise #341 opened with. The KEY carries the incident, so a genuinely new
# failure is never suppressed by this window.
_ALERT_DEDUP_S = 7 * 24 * 3600


def _inbox_db_path():
    """This agent's inbox SQLite file, or None when it can't be resolved.

    Mirrors the host's own resolution (``server.agent_init._agent_store_db("inbox")``),
    which the plugin must not import — ``server`` is off-limits to plugins, and reaching
    into it for a notification would be a layering break. ``infra.paths.instance_paths``
    IS the sanctioned seam (already used by br_fetch and the board store), and the store
    dir is per-instance, so a fleet member resolves inside its own workspace.

    Two filenames, in the host's order: the constant ``agent.db``, else — for an install
    predating that constant — the single name-keyed ``*.db`` left in the dir. Two or more
    is genuinely ambiguous (an agent renamed before the host's fix); picking wrong would
    file the alert into a database nobody reads, so that returns None and the caller
    falls back to its loud log line."""
    try:
        from infra.paths import instance_paths

        base = Path(instance_paths().store("inbox"))
    except Exception:  # noqa: BLE001 — host without instance paths / no inbox store
        return None
    if not base.is_dir():
        return None
    target = base / "agent.db"
    if target.exists():
        return target
    legacy = sorted(p for p in base.glob("*.db") if p.name != "agent.db")
    return legacy[0] if len(legacy) == 1 else None


# The loop package object, resolved once. Rebindable seams (get_store, merge_posture,
# ...) are read through it so a test that monkeypatches ``project_board.loop.<name>``
# is still observed by helpers/methods that moved into sibling edge modules (#268).
_loop = sys.modules[__package__]

# Re-export the full loop kernel (constants, regexes, helpers, imported modules and
# process-stable state) so every edge module shares the exact globals BoardLoop had
# before the split. Underscore names are listed explicitly so ``import *`` picks
# them up.
__all__ = [
    "killed_by_signal",
    "broken_dependency_tree",
    "_GROUNDING_DIFF_MAX_CHARS",
    "evidence_is_grounded",
    "partition_by_grounding",
    "is_foreign_file_finding",
    "repo_file_checker",
    "_LEDGER_ONLY_MAX",
    "rung_delegates",
    "rotation_target",
    "prefer_live_sibling",
    "prefer_headroom_sibling",
    "apply_usage_policy",
    "policy_decision",
    "_account_used_pct",
    "_rule_tiers",
    "_headroom_room",
    "_headroom_blocked",
    "_ROTATABLE_CATEGORIES",
    "provider_failure_category",
    "representative_failure",
    "_next_rung_cursor",
    "peek_rung_cursor",
    "dispatch_rung",
    "_PROVIDER_DOWN_TTL_S",
    "_PROVIDER_DOWN",
    "mark_provider_down",
    "clear_provider_down",
    "provider_is_down",
    "asyncio",
    "Path",
    "hashlib",
    "json",
    "logging",
    "os",
    "re",
    "shutil",
    "sys",
    "threading",
    "time",
    "types",
    "br_fetch",
    "coder_seam",
    "config",
    "health",
    "setup_check",
    "work_snapshot",
    "worktree",
    "publish_gates",
    "release_freeze",
    "RELEASE_FREEZE_BLOCKER",
    "WAITING_ON_PUBLISH",
    "DESIGN_BLOCK_CLASS",
    "HOST_DISK_CLASS",
    "ORACLE_MISSING_CLASS",
    "ORACLE_TIMEOUT_CLASS",
    "PRE_MODEL_DISPATCH_CLASS",
    "PREFLIGHT_HOLD_CLASS",
    "STRANDED_WORK_CLASS",
    "TOO_WIDE_CLASS",
    "classify",
    "is_pre_model_dispatch_failure",
    "resolve_default_project",
    "resolve_projects",
    "store_mod",
    "BR_FAILURES",
    "AlreadyDelivered",
    "BoardError",
    "LABEL_CHANGES_REQUESTED",
    "LABEL_IN_REVIEW",
    "LABEL_MERGED_VERIFIED_PREFIX",
    "LABEL_REVIEW_CLEAN",
    "LABEL_REVIEW_PENDING",
    "LABEL_REVIEWED_HEAD_PREFIX",
    "LABEL_TASK",
    "_all_items_declined",
    "_all_items_disposed",
    "apply_requirement_dispositions",
    "budgets_from_labels",
    "coder_timeout_from_labels",
    "escalation_enabled",
    "get_store",
    "knob_bool",
    "merge_posture",
    "reconfigure_cached_store",
    "resolve_difficulty_tiers",
    "log",
    "_MERGED_VERIFIED_SHA_LEN",
    "_MERGED_VERIFY_INFRA_MAX",
    "_REVIEWED_HEAD_SHA_LEN",
    "_REVIEW_FINDINGS_TITLE",
    "_REAP_WARN_CAP",
    "PREFLIGHT_BLOCK_PREFIX",
    "PREFLIGHT_HOLD_STEP",
    "_GATE_NOT_FOUND_EXITS",
    "_MISSING_CMD_RE",
    "_missing_gate_command_hint",
    "_BLOCKED_COMMENT_RE",
    "_last_block_reason",
    "_FEEDBACK_SLOT_PREFIX",
    "_feedback_slot",
    "_PENDING_FEEDBACK",
    "queue_ci_feedback",
    "queue_review_feedback",
    "has_undelivered_fix_feedback",
    "_undelivered_fix_feedback",
    "_FEEDBACK_DELIVERED_PREFIX",
    "_parse_gate_files",
    "_PNPM_INSTALL",
    "_node_package_manager",
    "_GATE_TARGET_NAMES",
    "_resolve_gate_cmd",
    "_TEST_PATH_RE",
    "_CODE_EXTS",
    "_is_test_path",
    "_is_code_path",
    "_CI_SIGNAL_RE",
    "_ci_failed_check_names",
    "_ci_failure_reason",
    "_PR_URL_RE",
    "_parse_pr_url",
    "_SUMMARY_HEADING_RE",
    "_REQ_HEADING_RE",
    "_REQ_LINE_RE",
    "_parse_requirements_reply",
    "unparsed_requirement_lines",
    "_requirement_gate_diagnostics",
    "_requirement_gate_diag_line",
    "_pr_body",
    "friction_lines",
    "FRICTION_MAX_LINES",
    "_declined_coder_reason",
    "_collapse_ws",
    "_coder_refusal",
    "_coder_no_change_reason",
    "_blocked_on_label",
    "_coder_reply_tail",
    "EXTERNAL_FINDING_DECLINED_REASON",
    "_is_external_finding_block",
    "_external_bounce_head",
    "_NO_TEST_MARKER_RE",
    "_no_test_marker",
    "_ISSUE_URL_RE",
    "_CLOSING_KW",
    "_source_issue",
    "_inject_source_issue_line",
    "_sanitize_pr_title",
    "pr_title_for",
    "_source_issue_still_open",
    "_issue_closed_by_board_sibling",
    "_slice_work_uncaptured",
    "_source_issue_has_open_sibling",
    "_title_own_issue",
    "_format_source_issue",
    "LIVE_KNOBS",
    "LIVE_KNOB_FLOORS",
    "LIVE_BOOL_KNOBS",
    "LIVE_STR_KNOBS",
    "_CONFIG_SECTION",
    "_knob_int",
    "_knob_bool",
    "_plugin_section",
    "_DRIVE_SLOT_PREFIX",
    "_drive_slot",
    "_register_drive",
    "_unregister_drive",
    "live_drive",
    "worked_by_the_loop",
    "requeue_refusal",
    "request_drive_cancel",
    "_LOOP_SLOT_PREFIX",
    "_loop_slot",
    "_register_loop",
    "_unregister_loop",
    "live_loop",
    "reset_merged_verify_budget",
    "forget_timeout_count",
    "cancel_pr_comment",
    "cancel_side_effects",
    "unblock_side_effects",
    "_post_gate_status_sync",
    "_UNBLOCK_REARM_STATUS_DESC",
    "_UNBLOCK_OVERRIDE_STATUS_DESC",
    "_MAX_MODE_JUDGE_SYS",
    "_BUDGET_KINDS",
    "_SELF_HEALING_BLOCKS",
    "_UNBLOCK_RETRY_MAX",
    "_ALERT_DEDUP_S",
    "_inbox_db_path",
]
