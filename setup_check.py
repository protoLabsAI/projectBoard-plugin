"""Setup preflight (v0.42.0) — can this board run at all, and if not, say so
where the operator looks.

A fresh "Project Manager" archetype member used to boot GREEN — ``/status`` said
``bound: true``, the host's operator warnings stayed empty — and then tick into a
full traceback every ``loop_interval_s`` (``crash recovery failed`` / ``loop tick
failed``) because the host had no ``br``, the configured coder was a delegate name
that existed only on the maintainer's machine, or ``gh`` was missing. Every one of
those is a knowable fact BEFORE the first tick. This module computes them as a
pure, never-raising status dict, and :class:`GapReporter` forwards the failing ones
to the host's setup-gap seam so they surface as operator warnings in the console.

Four checks, keyed ``br`` / ``gh`` / ``coder`` / ``repo``:

* ``br``   — the beads CLI on PATH (``BR_BIN`` honored, same as store.py). Its
             ``--version`` is sampled once per resolved path (3 s cap) — never a
             board op.
* ``gh``   — the GitHub CLI on PATH (worktree.py's PR edge shells out to it).
* ``coder`` — EVERY configured coder name (``coder``, the ``coders`` tier map, and
             each ``projects:`` entry's ``coders``) resolves to a live ``acp``
             delegate in the host's delegate roster. NO names configured is a
             failure, not a pass — there is deliberately no default coder name.
* ``repo`` — the board is bound to a checkout that exists (or, for the shipped
             ``repo: "."`` default, the cwd already carries a ``.beads/``
             workspace — the one case that default legitimately works).

``ready`` is the AND of all four. ``loop_blockers`` is the subset the puller refuses
to tick without (``br``, ``coder``, ``repo``): each of those turns every tick into a
traceback, while a missing ``gh`` only fails the PR edge of a build — reported, not
paused on.

One ADVISORY beyond the checks (D3, #260), info-level: reported through the same gap
seam, rendered as a callout on the board page, but never a failing check and never a
pause. The MIGRATION advisory: with no explicit ``db_path`` the board reads the
instance store — but the SAME config on a pre-D3 board kept its cards inside the
configured repo (`br` per-repo discovery), so a repo that still carries a ``.beads/``
workspace is the upgrade signature: any cards left there are invisible to this board
until the operator pins ``db_path`` back to that file or migrates them. Surfaced under
its own ``db_legacy`` key (``legacy_store_hint``), so the switch is never a silently
empty board.

There used to be a second one — a "stale blank ``db_path`` override" warning — removed
in #419. It fired on ``"db_path" in cfg``, on the reasoning that a present-and-blank key
must be an operator's choice because the host passes a config section verbatim. This
plugin's own manifest declares ``db_path: ""``, so the key is ALWAYS present: the
advisory fired on every multi-project board and told operators to delete a line that was
not in their config. It also had nothing to report — the manifest documents that a blank
value is the same as leaving the key out, and ``store_db_path`` resolves both to the
instance default. Its tests all built ``cfg`` by hand, which is the one shape where its
premise holds, so nothing caught it.

Everything the checks touch is injectable (``which``, ``delegates``, ``run``) so the
suite exercises every pass/fail branch without a host, a PATH, or a subprocess.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import types

from . import br_fetch
from . import store as store_mod
from .projects import default_project as resolve_default_project
from .projects import normalize_coder_tiers, normalize_tier_config, parse_github_remote, resolve_projects
from .store import TIER_LADDER, escalation_enabled

log = logging.getLogger("protoagent.plugins.project_board")

# The check keys, in the order they render. Also the keys handed to the host's
# ``report_setup_gap(key, message)`` seam.
SETUP_KEYS: tuple[str, ...] = ("br", "gh", "coder", "repo")
# The checks the puller will not tick without (see module docstring).
LOOP_BLOCKING_KEYS: tuple[str, ...] = ("br", "coder", "repo")
# Two extra host-gap keys beyond the checks: the running loop's config snapshot lagging
# the live config on a restart-only knob (see ``loop_cfg_stale`` below), and the pre-D3
# per-repo workspace migration advisory (see ``legacy_store_repos``) — both advisories:
# reported through the seam, never a failing check, never a pause.
LOOP_STALE_KEY = "loop"
LEGACY_STORE_KEY = "db_legacy"
# The #354 review-status publication-capability advisory: with the review gate on, whether the
# board's `gh` credential can publish the gate's `QA panel` verdict as a commit status. An
# ADVISORY (reported through the seam, never a failing check, never a pause) — the gate still
# records its verdict on the bead; this only warns the operator when the PR-visible status can't
# be written. A single startup probe, so the board never silently degrades on every card (r6).
REVIEW_STATUS_KEY = "review_status"
# The release-freeze blind-signal advisory (#457 review, M2): a freeze signal the gh credential
# cannot read (403 — e.g. no Actions: read) is SKIPPED rather than holding every merge; this
# names it so the operator knows the guard is partly blind. Advisory only, never a pause.
RELEASE_FREEZE_KEY = "release_freeze"
# protoAgent#3692: a `coders` rung naming a delegate that no longer exists. Advisory only, and
# never a pause: the rung degrades at dispatch. Only a missing BASE coder fails `coder`.
CODER_RUNGS_KEY = "coder_rungs"
# #578 follow-up: a project's coder limit (`routing.exclusive`) names a delegate that isn't set
# up, so that project's cards can't start. A real setup gap — reported through the seam with a
# Configure action pointing at the board's Delegates/routing settings — but NOT a pause: dispatch
# blocks only the affected card, the loop and every other project keep running. Distinct from
# `coder_rungs` (a deleted ladder rung) and from the review/helper coverage note, which is
# informational and lives on the routing/effective view, never a gap.
ROUTING_EXCLUSIVE_KEY = "routing_exclusive"
# #456 / #459: a gate preflight that can't finish inside its timeout, and a project whose
# coder.solve() oracle is unwinnable. Both are published by the running loop. Advisory only.
PREFLIGHT_KEY = "preflight"
# The legacy-binding advisory (#454): a flat `repo` (and maybe `local_gate_cmd`) left over
# from the single-repo binding, still set alongside a `projects:` map — ambiguous about which
# checkout a card uses, worst when it is ANOTHER clone of a project's own GitHub remote.
# Advisory only, never a pause.
LEGACY_BINDING_KEY = "legacy_binding"
# The claim-stall health signal (#462): ready work, a free slot, and no claim scan finished for
# `claim_stall_ticks` ticks. A health gap, not a setup check: reported, never a pause.
CLAIM_STALL_KEY = "claim_stall"
# The card export (issues.jsonl) disagrees with the db after a br upgrade and br refused to
# overwrite it; the false alarm is healed in place, a real disagreement lands here.
STORE_EXPORT_KEY = "store_export"
REPORT_KEYS: tuple[str, ...] = SETUP_KEYS + (
    LOOP_STALE_KEY,
    LEGACY_STORE_KEY,
    REVIEW_STATUS_KEY,
    RELEASE_FREEZE_KEY,
    CODER_RUNGS_KEY,
    ROUTING_EXCLUSIVE_KEY,
    PREFLIGHT_KEY,
    LEGACY_BINDING_KEY,
    CLAIM_STALL_KEY,
    STORE_EXPORT_KEY,
)
# The config keys the running loop reads ONCE at construction and cannot pick up on a
# reload (``coder`` is live since v0.42.0 — see loop.LIVE_STR_KNOBS). A reload that
# changes one of these leaves the running loop on the old value until a restart, so
# ``/status`` says so instead of reporting the NEW config as the loop's state.
LOOP_RESTART_KEYS: tuple[str, ...] = ("repo", "base_branch", "db_path")

# The subprocess runner ``_br_version`` uses — a module attribute (not a bare
# ``subprocess.run`` reference) so the suite's autouse fixture can pin it without
# touching ``subprocess`` itself (the real-br integration tier still shells out).
_subprocess_run = subprocess.run

# Operator-facing copy. Each hint is a complete sentence the console can show
# verbatim (as a runtime warning and on the board page's setup card).
# The plain "no br, nothing fetching" hint — br_fetch.hint_for's idle copy, so the
# preflight and the auto-fetch never disagree on the install wording (v0.43.0).
BR_HINT = br_fetch.hint_for({"state": "idle"})
GH_HINT = (
    "GitHub CLI 'gh' not found on PATH — install it (brew install gh) and run `gh auth login`; "
    "builds can't push branches or open PRs until then"
)
_PROTO_DEFAULT_GONE = "(the former implicit default `proto` no longer applies — set `coder: proto` to keep it)"
NO_CODER_HINT = (
    "no coder configured — pick a delegate in Settings ▸ Project Board or let the agent "
    f"propose_delegate; the board is paused until then {_PROTO_DEFAULT_GONE}"
)
# protoAgent#3405: the plain hint told an operator with ZERO delegates to "pick a delegate"
# — an empty dropdown and no next step, and the fix lives in CORE's Settings ▸ Capabilities ▸
# Delegates, not the board's own settings. When the roster is readable and empty, say plainly
# that no coder can be selected yet, name the exact core Delegates surface, and that an ACP
# delegate must be DECLARED there before it can be named as the board's coder.
NO_DELEGATE_HINT = (
    "no coder configured, and none can be selected yet — this agent has no ACP coding delegate "
    "to choose. Declare one first in core Settings ▸ Capabilities ▸ Delegates (an ACP coding "
    "agent, e.g. Claude Code via claude-agent-acp) or ask the agent to propose_delegate, then "
    "name it as the coder in Settings ▸ Project Board; the board is paused until then"
)
RESTART_NOTE = "the running loop still has the previous value — restart the agent to apply"
# protoAgent#3405: name the board panel's own Add-project path (the Projects panel's
# "Add project" editor) AND its onboarding-root prerequisite — that path is gated on core
# Project onboarding being on with an Onboarding root the repo resolves under (view/projects.js
# refuses the edit otherwise), so pointing an operator at it without the prerequisite is another
# dead end. The direct project_board.repo / db_path / projects: binding stays as the alternative
# that needs no onboarding root.
REPO_UNBOUND_HINT = (
    "board not bound to a repo — add one from the board panel's Projects ▸ Add project (this "
    "needs core Project onboarding switched on with an Onboarding root set in Settings ▸ "
    "Capabilities ▸ Project onboarding, and the repo must resolve under that root), or bind one "
    "directly by setting project_board.repo to the absolute path of the git checkout this agent "
    "manages (or db_path, or a projects: map) in Settings ▸ Project Board; the board is paused "
    "until then"
)


def legacy_store_hint(repos: list[str]) -> str:
    """Operator copy for the pre-D3 migration advisory — names every configured repo
    still carrying a ``.beads/`` workspace the board no longer reads. ``""`` when
    there are none (the advisory's quiet state)."""
    if not repos:
        return ""
    listed = ", ".join(repr(r) for r in repos)
    return (
        f"repo {listed} carries a .beads/ workspace the board does not read — with no db_path "
        "configured the board keeps its own instance store (one shared db). A pre-D3 board with "
        "this config kept its cards IN the repo's .beads/; if yours did, those cards are not on "
        "this board: set db_path to that .beads/<file>.db in Settings ▸ Project Board to keep "
        "reading them, or migrate them into the instance store. If the workspace belongs to the "
        "repo's own beads tracking, set an explicit db_path to pin the board and quiet this note"
    )


def legacy_store_repos(cfg: dict, isdir=None, has_cards=None) -> list[str]:
    """The configured project repos still carrying a ``.beads/`` workspace while the
    board rides the instance store (no explicit ``db_path``) — the pre-D3 upgrade
    signature: per-repo discovery made each of those the board's store, so cards left
    there are invisible until ``db_path`` pins back to the file or they are migrated.
    A workspace holding NO cards strands nothing, so it is not reported (#411) — see
    ``_workspace_has_cards``; ``has_cards`` is injectable for the suite.
    Empty when ``db_path`` is set (the operator's pin decides, wherever it points — an
    EXPLICITLY blank value is not a pin, it rides the instance store like an absent
    key), when the ``projects:`` map is malformed (the repo check owns that finding),
    or when no repo carries one. De-duplicated in first-seen order (several projects
    may share a repo)."""
    cfg = cfg or {}
    isdir = isdir or os.path.isdir
    has_cards = has_cards or _workspace_has_cards
    if str(cfg.get("db_path") or "").strip():
        return []
    try:
        resolved = resolve_projects(cfg)
    except Exception:  # noqa: BLE001 — a malformed projects: map is the repo check's finding
        return []
    out: list[str] = []
    for entry in resolved.values():
        path = str((entry or {}).get("repo") or "").strip()
        if path and path not in out and isdir(os.path.join(path, ".beads")) and has_cards(path):
            out.append(path)
    return out


def _workspace_has_cards(repo: str) -> bool:
    """Does this repo's ``.beads/`` actually hold cards?

    The advisory is about cards STRANDED by the D3 switch, so a workspace with none
    strands nothing and there is nothing to migrate. Presence of the directory alone is
    not the upgrade signature it was taken for: ``br init`` creates an empty workspace,
    and protoAgent's own onboard-project skill runs it — so onboarding a repo produced a
    board warning that the operator's cards might be invisible when the count was zero
    (#411). An empty schema file is ~276KB, so size is no proxy either; count the rows.

    Fails SAFE: anything unreadable, unexpected, or simply unknown counts as "has cards"
    and keeps the warning. Silence is only for a workspace we can prove is empty."""
    import contextlib
    import glob
    import sqlite3

    dbs = sorted(glob.glob(os.path.join(repo, ".beads", "*.db")))
    if not dbs:
        return True  # a workspace whose shape we don't recognise — say something
    for db in dbs:
        try:
            # `with sqlite3.connect(...)` is a TRANSACTION context, not a closing one — it
            # commits or rolls back and leaves the handle open until GC. This runs on every
            # preflight, so close it explicitly rather than leaning on refcounting.
            with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as conn:
                if conn.execute("select 1 from issues limit 1").fetchone() is not None:
                    return True
        except Exception:  # noqa: BLE001 — unreadable/foreign schema: warn rather than guess
            return True
    return False


# ── #354: review-status publication capability probe ─────────────────────────────────
_REVIEW_STATUS_PROBE_TIMEOUT_S = 5.0
# The credential-capability probe result, sampled ONCE per process (like _BR_VERSION_CACHE):
# a token's status-write capability doesn't change mid-run, so the per-tick / per-page-load
# re-check never re-shells gh — this is what keeps the probe a bounded startup cost, not a
# per-card degrade (r6).
_REVIEW_STATUS_CACHE: dict[str, tuple[bool, str]] = {}
# The App-only credential signature (the #347/#354 fault line): the board's user/PAT token
# can't act as a GitHub App. `POST /check-runs` needs an App token and 403s under a PAT ("You
# must authenticate via a GitHub App"); symmetrically, an App INSTALLATION token reached for
# status publication reports "not accessible by integration". Either string names an App-only
# credential — the case this probe distinguishes from a status-capable PAT.
_APP_ONLY_RE = re.compile(r"authenticate (?:via|as) a GitHub App|not accessible by integration", re.I)
# gh fills these templated placeholders from the checkout's OWN remote, so the per-repo
# capability read targets the SAME repository the reviewed status will be published to — not a
# repo the operator merely named, and not a repo a PAT happens to be valid on elsewhere.
# `repos/{owner}/{repo}` is gh's documented equivalent of `repos/{slug}` scoped to the cwd.
_REPO_CAPABILITY_PATH = "repos/{owner}/{repo}"
# Classic-PAT OAuth scopes that carry commit-status write (`repo` → private+public,
# `public_repo` → public only). Read from the `X-OAuth-Scopes` response header ONLY as a
# secondary, diagnostic fallback when the per-repo `.permissions.push` read is ambiguous —
# repository-specific permission is always preferred (r3). A fine-grained token reports an EMPTY
# scope header, so an absent/blank list proves nothing and stays fail-open.
_STATUS_WRITE_SCOPES = ("repo", "public_repo")
_OAUTH_SCOPES_RE = re.compile(r"^x-oauth-scopes:[ \t]*(.*?)[ \t]*$", re.I | re.M)

# Operator-facing detail fragments for the three positively-proven-incapable credentials the
# probe can name (each is wrapped by ``review_status_hint`` into the full advisory).
_APP_ONLY_DETAIL = (
    "the board's gh credential is a GitHub App installation token — it can't create the commit "
    "status the review gate publishes (that needs a user/PAT token)"
)
_NO_PUSH_DETAIL = (
    "the board's gh credential has no write access to this repository — it can't create the "
    "commit status the review gate publishes (a status needs `repo`/`statuses:write` on THIS "
    "repo; a token valid on another repo, lapsed SSO, or a fine-grained token without Commit "
    "Statuses is not enough)"
)
_NO_SCOPE_DETAIL = (
    "the board's gh token's OAuth scopes do not include `repo` or `public_repo`, so it can't "
    "create the commit status the review gate publishes"
)


def review_status_hint(detail: str) -> str:
    """Operator copy for the #354 review-status capability advisory — the board can't publish
    the review gate's ``QA panel`` verdict as a PAT-compatible commit status. ``""`` when the
    credential is capable (the advisory's quiet state)."""
    if not detail:
        return ""
    return (
        "the board can't publish review-gate verdicts as a `QA panel` commit status — "
        + detail
        + ". The gate still runs and records its verdict on the bead, but the PR won't show the "
        "status; give the board's gh token `repo` (or `statuses:write`) scope and re-run "
        "`gh auth login`"
    )


def _default_status_probe(run, cwd: str = ".") -> tuple[bool, str]:
    """The default #354 capability detection: can the board's ``gh`` credential publish the review
    gate's commit status ON THE REPOSITORY THIS CHECKOUT TARGETS? Two bounded, read-only ``gh``
    reads, in order — neither mutates anything (r4):

    1. ``gh api user`` distinguishes credential SHAPE. A GitHub App INSTALLATION token 403s
       ("must authenticate as a GitHub App" / "not accessible by integration") — the one
       credential model that structurally cannot create a commit status — and returns
       ``(False, …)`` at once. A user/PAT token returns its login (rc 0), which proves the token
       is user-shaped but NOT that it can write THIS repo (a PAT valid on another repo, lapsed
       SSO, or a fine-grained token without Commit Statuses all pass ``gh api user``); it is
       necessary, not sufficient — so the probe continues to step 2.
    2. ``gh api repos/{owner}/{repo} --jq .permissions.push`` (run in ``cwd``, gh fills the
       placeholders from the checkout's remote) reads the PER-REPOSITORY capability publication
       actually needs, against the SAME repo the verdict will be published to. ``push`` true ⇒
       status-write on this repo (statuses:write rides repo push access) ⇒ ``(True, "")``;
       ``push`` false ⇒ a credential with no write on THIS repo ⇒ ``(False, …)`` — the exact
       former-``gh api user`` false-positive this fix closes (r2).

    Fail-OPEN throughout (r3): a probe that can't run, an unresolvable slug, an offline / ambiguous
    read, or scope evidence that proves nothing all return ``(True, "")`` rather than a startup
    false alarm. ``(False, detail)`` ONLY on a positively-proven-incapable credential (App-only,
    or user/PAT with no push on this repo). Never raises."""
    try:
        proc = run(
            ["gh", "api", "user", "--jq", ".login"],
            capture_output=True,
            text=True,
            timeout=_REVIEW_STATUS_PROBE_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 — a probe that can't run never manufactures a warning
        return True, ""
    if getattr(proc, "returncode", 1) != 0:
        text = str(getattr(proc, "stderr", "") or "") + str(getattr(proc, "stdout", "") or "")
        if _APP_ONLY_RE.search(text):
            return False, _APP_ONLY_DETAIL
        # Any other `gh api user` failure (offline, unauthenticated) is the `gh` check's / per-run
        # logs' story — fail open, don't manufacture a second, possibly-spurious status warning.
        return True, ""
    # The credential is user/PAT-shaped — necessary but NOT sufficient. Prove the per-repository
    # capability against the checkout the status will actually be published to.
    return _repo_push_capability(run, cwd)


def _repo_push_capability(run, cwd: str) -> tuple[bool, str]:
    """Step 2 of ``_default_status_probe``: does the (already-confirmed user/PAT) credential have
    push — hence commit-status write — on the repo THIS checkout targets? Reads
    ``.permissions.push`` off ``gh api repos/{owner}/{repo}`` in ``cwd`` (gh resolves the slug
    from the remote), so the capability is assessed for the SAME repo the verdict publishes to.
    ``true`` ⇒ capable; ``false`` ⇒ proven-incapable for this repo (r2); anything
    unreadable/ambiguous defers to the scope-header fallback, which itself fails open (r3). A
    read-only GET — mutates nothing (r4). Never raises."""
    try:
        proc = run(
            ["gh", "api", _REPO_CAPABILITY_PATH, "--jq", ".permissions.push"],
            capture_output=True,
            text=True,
            timeout=_REVIEW_STATUS_PROBE_TIMEOUT_S,
            cwd=cwd,
        )
    except Exception:  # noqa: BLE001 — an unreadable per-repo probe never false-alarms
        return True, ""
    rc = getattr(proc, "returncode", 1)
    out = str(getattr(proc, "stdout", "") or "").strip().lower()
    if rc == 0 and out == "true":
        return True, ""  # push ⇒ statuses:write on THIS repo
    if rc == 0 and out == "false":
        return False, _NO_PUSH_DETAIL  # user/PAT-shaped but no write on the reviewed repo (r2)
    # rc 0 with `.permissions` absent/blank, or a non-zero read (offline, an SSO wall, repo not
    # found) — the per-repo signal is AMBIGUOUS. An App-only token could surface only here too;
    # otherwise consult the scope header as a secondary, still-fail-open fallback.
    text = str(getattr(proc, "stderr", "") or "") + str(getattr(proc, "stdout", "") or "")
    if _APP_ONLY_RE.search(text):
        return False, _APP_ONLY_DETAIL
    return _scope_header_fallback(run, cwd)


def _scope_header_fallback(run, cwd: str) -> tuple[bool, str]:
    """Secondary, DIAGNOSTIC-only capability evidence for when the per-repo ``.permissions.push``
    read is ambiguous (r3): the token's OAuth scopes from the ``X-OAuth-Scopes`` response header
    (``gh api user --include``). A classic PAT lists its scopes there; if that list is present and
    non-empty yet carries NONE of ``_STATUS_WRITE_SCOPES``, the credential cannot write a status →
    ``(False, …)``. Every other outcome fails OPEN (``(True, "")``): a header that DOES carry the
    scope, an EMPTY header (fine-grained tokens report no scopes — absence proves nothing), a
    missing header, or any gh error. Repository-specific permission is always preferred; this only
    runs as the fallback and never overrides a decisive per-repo verdict. Never raises."""
    try:
        proc = run(
            ["gh", "api", "user", "--include"],
            capture_output=True,
            text=True,
            timeout=_REVIEW_STATUS_PROBE_TIMEOUT_S,
            cwd=cwd,
        )
    except Exception:  # noqa: BLE001 — an unreadable fallback never false-alarms
        return True, ""
    if getattr(proc, "returncode", 1) != 0:
        return True, ""
    headers = str(getattr(proc, "stdout", "") or "")
    m = _OAUTH_SCOPES_RE.search(headers)
    if not m:
        return True, ""  # no scope header at all → prove nothing → fail open
    scopes = [s.strip() for s in m.group(1).split(",") if s.strip()]
    if not scopes:
        return True, ""  # fine-grained token (empty scope list) → fail open
    if any(s in _STATUS_WRITE_SCOPES for s in scopes):
        return True, ""  # a status-write scope is present → capable
    return False, _NO_SCOPE_DETAIL


def _cached_status_probe(probe, run, cwd: str) -> tuple[bool, str]:
    """Run ``probe`` once per process and cache it (see ``_REVIEW_STATUS_CACHE``). A probe that
    raises degrades to capable — a broken probe must never manufacture a warning."""
    key = "review_status"
    if key not in _REVIEW_STATUS_CACHE:
        try:
            _REVIEW_STATUS_CACHE[key] = probe(run, cwd)
        except Exception:  # noqa: BLE001 — a broken probe never false-alarms
            _REVIEW_STATUS_CACHE[key] = (True, "")
    return _REVIEW_STATUS_CACHE[key]


def _review_status_capability(cfg: dict, *, gh_ok: bool, run, probe, cwd: str = ".") -> tuple[bool, str]:
    """The #354 review-status publication-capability check → ``(ok, hint)``. Quiet (``ok`` True,
    ``hint`` "") when the review gate is OFF (nothing to publish), when ``gh`` is missing (the
    ``gh`` check already owns that — no double-warn), or when the credential is status-capable.
    ``ok`` False + an actionable hint ONLY on a proven-incapable credential — a distinct startup
    warning, computed ONCE (cached), so the board never silently degrades on every card (r6)."""
    if not bool(cfg.get("review_gate", False)):
        return True, ""
    if not gh_ok:
        return True, ""
    ok, detail = _cached_status_probe(probe or _default_status_probe, run, cwd)
    return (True, "") if ok else (False, review_status_hint(detail))


_BR_VERSION_TIMEOUT_S = 3.0
# ``br --version`` output per resolved binary path — sampled once per process per
# path, so the per-tick / per-page-load re-check stays a ``which`` and nothing more.
_BR_VERSION_CACHE: dict[str, str] = {}


_LOOP_SLOT_PREFIX = "project_board.live_loop::"


def _loop_slot_name() -> str:
    pkg = __name__.rsplit(".", 1)[0] if "." in __name__ else __name__
    return _LOOP_SLOT_PREFIX + pkg


def _loop_slot():
    """The process-stable holder for the RUNNING loop's config snapshot — a
    ``sys.modules`` data slot (the coder_seam #178 pattern) so it survives a plugin
    reload: the reload re-imports this module and rebuilds the routers, but the
    surface (the loop) keeps running on its construction-time config."""
    name = _loop_slot_name()
    holder = sys.modules.get(name)
    if holder is None:
        holder = types.ModuleType(name)
        holder.__doc__ = "Process-stable holder for project_board's running-loop config snapshot — data, not code."
        holder.snapshot = None
        holder = sys.modules.setdefault(name, holder)  # atomic install — see store._br_lock
    return holder


def snapshot_of(cfg: dict) -> dict:
    """The restart-only keys of ``cfg`` (plus ``coder``), as the loop reads them."""
    cfg = normalize_tier_config(cfg)
    out = {k: cfg.get(k) for k in LOOP_RESTART_KEYS}
    out["coder"] = str(cfg.get("coder") or "").strip()
    return out


def publish_loop_snapshot(cfg: dict | None) -> None:
    """Record the config the RUNNING loop is on (``BoardLoop.start``/``reload``), or
    clear it (``None``, on stop)."""
    _loop_slot().snapshot = snapshot_of(cfg) if cfg is not None else None


def live_loop_snapshot() -> dict | None:
    """The running loop's config snapshot, or None when no loop has started."""
    snap = getattr(_loop_slot(), "snapshot", None)
    return dict(snap) if isinstance(snap, dict) else None


def stale_loop_keys(cfg: dict, snapshot: dict | None) -> list[str]:
    """The restart-only keys on which the running loop's snapshot differs from the
    live ``cfg`` — empty when no loop is running or nothing drifted."""
    if not snapshot:
        return []
    want = snapshot_of(cfg)
    snapshot = snapshot_of(snapshot)
    return [k for k in LOOP_RESTART_KEYS if want.get(k) != snapshot.get(k)]


def _rung_names(value) -> list[str]:
    """One rung → its delegate names. A rung may hold SEVERAL interchangeable providers
    (#362), so a list is flattened and a bare string stays a one-element rung. Kept local
    to setup_check so the preflight never imports the loop package."""
    raw = value if isinstance(value, (list, tuple)) else [value]
    return [n for n in (str(x or "").strip() for x in raw) if n]


def _normalize_coders(raw) -> dict[str, list[str]]:
    """Tier → its delegate names. Values are LISTS since #362; a string rung normalises
    to one element, so a pre-#362 config reads identically."""
    return {str(k): _rung_names(v) for k, v in normalize_coder_tiers(raw).items()} if isinstance(raw, dict) else {}


def uncovered_tiers(coders: dict) -> list[str]:
    """The ``TIER_LADDER`` rungs a ``coders`` map leaves unmapped (or blank)."""
    coders = _normalize_coders(coders)
    return [t for t in TIER_LADDER if not coders.get(t)]


def coder_names(cfg: dict) -> list[str]:
    """Every coder delegate name the board could dispatch to, de-duplicated in
    first-seen order: the flat ``coder``, every value of the ``coders`` tier map, and
    every value of each ``projects:`` entry's own ``coders`` map. Blanks are dropped —
    an unset ``coder`` is ``""``, never a phantom name."""
    cfg = cfg or {}
    out: list[str] = []

    def _add(v) -> None:
        # A rung may name several interchangeable providers (#362) — validate EVERY one,
        # so a typo'd sibling fails the preflight's coder gap check rather than at
        # dispatch. Shipping the loop half without this gated a live board: the ladder
        # stringified to "['codex', 'sonnet']" and read as one missing delegate.
        for name in _rung_names(v):
            if name not in out:
                out.append(name)

    _add(cfg.get("coder"))
    cfg = normalize_tier_config(cfg)
    tiers = cfg.get("coders")
    if isinstance(tiers, dict):
        for v in tiers.values():
            _add(v)
    try:
        projects = resolve_projects(cfg)
    except Exception:  # noqa: BLE001 — a malformed projects map is the repo check's finding
        projects = {}
    for entry in projects.values():
        tiers = (entry or {}).get("coders")
        if isinstance(tiers, dict):
            for v in tiers.values():
                _add(v)
    return out


def _default_delegates():
    """The live lookup — ONE roster read for the whole call (``coder_seam.
    delegate_resolver("acp")``: every name resolved against the same
    ``DelegateRegistry``, not a YAML re-parse per name). Lazy, because the delegates
    plugin is a host package this standalone module must not import at load time
    (and may be disabled, in which case every name resolves to None)."""
    from .coder_seam import delegate_resolver

    return delegate_resolver("acp")


def _default_acp_delegate_names() -> list[str] | None:
    """The names of this agent's ACP delegates — what the operator can actually pick as a
    coder — or None when the roster can't be read (no host `plugins.delegates` to import,
    or the read fails). Raw roster, not the secret-overlaid one: only names and types are
    needed."""
    try:
        from plugins.delegates.store import read_delegates_raw

        return sorted(
            str(d.get("name"))
            for d in read_delegates_raw()
            if isinstance(d, dict) and d.get("type") == "acp" and str(d.get("name") or "").strip()
        )
    except Exception:  # noqa: BLE001 — no roster ⇒ unknown, not "none"
        return None


def _no_coder_hint(acp_delegates) -> str:
    """The hint for a board with no coder: follow-able advice for the roster it has. An
    unreadable roster keeps the generic hint rather than claim there's nothing to pick."""
    try:
        available = acp_delegates() if acp_delegates is not None else None
    except Exception:  # noqa: BLE001
        available = None
    if available is None:
        return NO_CODER_HINT
    if not available:
        return NO_DELEGATE_HINT
    listed = ", ".join(repr(n) for n in available)
    return (
        f"no coder configured — pick one of this agent's coding delegates ({listed}) in "
        "Settings ▸ Project Board or let the agent propose_delegate; the board is paused until "
        f"then {_PROTO_DEFAULT_GONE}"
    )


def _br_version(path: str, run) -> str:
    """``br --version`` for the binary at ``path`` (first line, stripped), cached per
    path. Any failure — timeout, non-zero exit, OSError — yields ``""``; the version is
    informational, never a gate."""
    if path in _BR_VERSION_CACHE:
        return _BR_VERSION_CACHE[path]
    version = ""
    try:
        proc = run([path, "--version"], capture_output=True, text=True, timeout=_BR_VERSION_TIMEOUT_S)
        if getattr(proc, "returncode", 1) == 0:
            version = str(getattr(proc, "stdout", "") or "").strip().splitlines()[0:1]
            version = version[0].strip() if version else ""
    except Exception:  # noqa: BLE001 — informational only
        version = ""
    _BR_VERSION_CACHE[path] = version
    return version


#: ``(path, runner) -> (monotonic ts, slug)`` — the legacy-binding advisory's remote reads,
#: cached (#454 review m7): ``/status`` is polled every 10 s, and a remote URL doesn't change
#: between polls. Keyed by the runner too, so an injected test runner never sees another's.
_ORIGIN_CACHE: dict[tuple[str, int], tuple[float, str]] = {}
_ORIGIN_TTL_S = 300.0


def _origin_slug(path: str, run) -> str:
    """``owner/repo`` of ``path``'s GitHub ``origin`` (a local ``git remote`` read, cached for
    ``_ORIGIN_TTL_S``), or ``""``."""
    key = (os.path.realpath(os.path.expanduser(path)), id(run))
    hit = _ORIGIN_CACHE.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < _ORIGIN_TTL_S:
        return hit[1]
    slug = _read_origin_slug(path, run)
    _ORIGIN_CACHE[key] = (now, slug)
    return slug


def _read_origin_slug(path: str, run) -> str:
    try:
        proc = run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=5)
    except Exception:  # noqa: BLE001 — no git / no remote is "unknown", never a failure
        return ""
    if getattr(proc, "returncode", 1) != 0:
        return ""
    return parse_github_remote(str(getattr(proc, "stdout", "") or ""))


def _same_dir(a: str, b: str) -> bool:
    try:
        return os.path.realpath(os.path.expanduser(a)) == os.path.realpath(os.path.expanduser(b))
    except (OSError, ValueError):
        return a == b


def legacy_binding(cfg: dict, *, run=None, isdir=None) -> dict:
    """The legacy single-repo binding still set alongside a ``projects:`` map (#454), or
    ``{}`` when there is none.

    ``{repo, github, same_path, same_remote, default_project, local_gate_cmd,
    gate_fallback_projects}``: ``same_path`` names projects whose repo IS the flat repo
    (a harmless duplicate), ``same_remote`` those registering the SAME GitHub remote at a
    DIFFERENT path — two clones of one repo, the ambiguous case. ``gate_fallback_projects``
    are the projects whose entry sets no ``local_gate_cmd`` and so still run the flat one."""
    cfg = cfg or {}
    raw = cfg.get("projects")
    if not (isinstance(raw, dict) and raw):
        return {}
    flat = str(cfg.get("repo") or "").strip()
    if flat in ("", "."):
        return {}
    run = run or _subprocess_run
    isdir = isdir or os.path.isdir
    try:
        projects = resolve_projects(cfg)
    except Exception:  # noqa: BLE001 — the repo check owns a malformed map
        return {}
    flat = os.path.expanduser(flat)
    same_path = sorted(n for n, e in projects.items() if _same_dir(str(e.get("repo") or ""), flat))
    github = _origin_slug(flat, run) if isdir(flat) else ""
    same_remote = []
    if github:
        for name, entry in sorted(projects.items()):
            path = str(entry.get("repo") or "")
            if name not in same_path and path and isdir(path) and _origin_slug(path, run) == github:
                same_remote.append(name)
    gate = bool(str(cfg.get("local_gate_cmd") or "").strip())
    return {
        "repo": flat,
        "github": github,
        "same_path": same_path,
        "same_remote": same_remote,
        "default_project": resolve_default_project(cfg),
        "local_gate_cmd": gate,
        "gate_fallback_projects": sorted(n for n, e in projects.items() if "local_gate_cmd" not in e) if gate else [],
    }


def legacy_binding_hint(info: dict) -> str:
    """Operator copy for the legacy-binding advisory — ``""`` when there is none."""
    if not info:
        return ""
    repo = info["repo"]
    parts = [f"project_board.repo ({repo}) is still set alongside a projects: map"]
    if info.get("same_remote"):
        names = ", ".join(repr(n) for n in info["same_remote"])
        parts.append(
            f" — and it is ANOTHER clone of {info['github']}, which project(s) {names} register at a different "
            "path, so two checkouts of one repo are in play"
        )
    elif info.get("same_path"):
        names = ", ".join(repr(n) for n in info["same_path"])
        parts.append(f" (the same checkout as project(s) {names}, so it only duplicates it)")
    default = info.get("default_project") or "(none — set default_project)"
    parts.append(
        ". Which one wins: a card labeled with a registered project builds, runs its gate and passes the Ready "
        "gate in THAT project's repo (project_board.projects.<name>.repo). The flat project_board.repo is used "
        "only by the Ready gate's path check for unlabeled cards and cards whose project isn't registered — "
        f"and the loop builds those in the default project's repo ({default}), not in {repo}"
    )
    if info.get("gate_fallback_projects"):
        names = ", ".join(repr(n) for n in info["gate_fallback_projects"])
        parts.append(f". project_board.local_gate_cmd is still the gate for project(s) whose entry sets none: {names}")
    parts.append(
        ". Remove the legacy project_board.repo (and move local_gate_cmd into each project entry) so every card "
        "resolves to one checkout"
    )
    return "".join(parts)


def _is_bound(cfg: dict) -> bool:
    """The SAME binding rule the ``/status`` route has answered since v0.40.0: an
    explicit ``db_path``, an explicit ``projects:`` map, or a ``repo`` other than the
    shipped ``"."`` default."""
    raw_projects = cfg.get("projects")
    explicit_projects = isinstance(raw_projects, dict) and bool(raw_projects)
    return bool(cfg.get("db_path")) or explicit_projects or str(cfg.get("repo") or ".").strip() not in ("", ".")


def _repo_check(cfg: dict, isdir) -> dict:
    default_repo = os.path.expanduser(str(cfg.get("repo") or ".").strip() or ".")
    try:
        projects = resolve_projects(cfg)
    except Exception as exc:  # noqa: BLE001 — a malformed projects: map IS the finding
        return {"ok": False, "path": default_repo, "hint": f"projects: map is invalid — {exc}"}
    if not _is_bound(cfg):
        # The shipped default only works when the process cwd IS the target repo —
        # honor exactly that case (a `.beads/` already there) and nothing looser.
        if isdir(os.path.join(default_repo, ".beads")):
            return {"ok": True, "path": default_repo, "hint": ""}
        return {"ok": False, "path": default_repo, "hint": REPO_UNBOUND_HINT}
    # NB: a multi-entry projects: map with an explicitly blank db_path is NOT a repo
    # failure — since D3 (#260) the blank resolves to the instance store, so the board
    # runs correctly on one shared db. The stale override is the `db` ADVISORY in
    # setup_status, not a pause.
    missing = {
        name: str((entry or {}).get("repo") or "").strip()
        for name, entry in projects.items()
        if not isdir(str((entry or {}).get("repo") or "").strip())
    }
    if not missing:
        return {"ok": True, "path": default_repo, "hint": ""}
    default = resolve_default_project(cfg)
    blocked = default in missing or len(missing) == len(projects)
    explicit = isinstance(cfg.get("projects"), dict) and bool(cfg.get("projects"))
    hints = []
    for name, path in missing.items():
        where = f" (project {name!r})" if explicit else ""
        if blocked and (name == default or not explicit):
            # The repo the board itself is bound to: "remove the project" is not the fix.
            action = (
                "fix project_board.repo (or the projects: entry) in Settings ▸ Project Board, or restore the folder"
            )
        else:
            action = "remove the project or restore the folder"
        hints.append(f"repo {path or default_repo!r} does not exist{where} — {action}")
    # Keep the finding visible even when healthy siblings can continue.
    return {
        "ok": not blocked,
        "path": missing.get(default, next(iter(missing.values()))) if blocked else default_repo,
        "hint": "; ".join(hints),
        "missing_projects": missing,
    }


def setup_status(
    cfg: dict,
    *,
    which=None,
    delegates=None,
    acp_delegates=None,
    run=None,
    isdir=None,
    loop_snapshot=None,
    status_probe=None,
) -> dict:
    """The board's setup preflight as a plain dict — pure, never raises, never shells out to
    ``br`` for a board op (one cached ``--version`` at most). With the review gate on it ALSO
    runs at most one cached ``gh`` capability probe (#354, ``status_probe``) — the bounded
    startup cost that replaces #347's silent per-card check-run 403.

    Shape::

        {
          "br":    {"ok", "path", "version", "hint"},
          "gh":    {"ok", "path", "hint"},
          "coder": {"ok", "name", "names", "missing", "missing_rungs", "hint"},
          "repo":  {"ok", "path", "hint"},
          "loop_enabled": bool,
          "loop_blockers": [key, …],   # the failing checks the puller pauses on
          "loop_cfg_stale": bool,      # the RUNNING loop is on an older restart-only knob
          "loop_cfg_stale_keys": [k…], # which ones (coders/repo/base_branch/db_path/projects)
          "loop_cfg_stale_hint": str,  # operator copy, "" when not stale
          "loop_restart_required": bool, # loop configured ON *and* running on a stale knob — a
                                       # restart is needed to apply the change (distinct from
                                       # loop configured OFF, which has nothing running to restart)
          "legacy_store_repos": [p…],  # repos still carrying a pre-D3 `.beads/` workspace (D3 #260)
          "legacy_store_hint": str,    # migration copy, "" when the advisory is quiet
          "review_status_ok": bool,    # the review gate can publish its QA-panel commit status (#354)
          "review_status_hint": str,   # capability-warning copy, "" when capable / gate off
          "release_freeze_hint": str,  # freeze signals the gh credential can't read (403), "" when none
          "coder_rungs_hint": str,     # coders rungs naming deleted delegates (skipped, not a pause)
          "preflight_hint": str,       # slow preflights / unwinnable solve oracles, "" when none
          "legacy_binding": dict,      # flat repo/local_gate_cmd still set beside projects: (#454), {} when none
          "legacy_binding_hint": str,  # which binding wins for which cards, "" when none
          "claim_stall_hint": str,  # #462: ready work, a free slot, no claim scan for N ticks; "" when none
          "store_export_hint": str,  # issues.jsonl disagrees with the db and br won't overwrite it; "" when none
          "ready": bool,               # every check ok
        }

    The ``coder`` rule: with ``coder`` set, every configured name must resolve. With
    ``coder`` BLANK the ladder is the only dispatch path, and dispatch resolves
    ``coders.get(tier, coder)`` → ``""`` for any unmapped rung — so blank ``coder``
    passes only when escalation is on (>1 distinct delegate) AND the instance map and
    every ``projects:`` entry's map cover EVERY ``TIER_LADDER`` rung; otherwise a card
    at the unmapped tier blocks with ``coder delegate '' not configured``.

    ``which``/``delegates``/``run``/``isdir``/``loop_snapshot`` are injection points
    for tests (defaults: ``shutil.which``, one ``coder_seam.delegate_resolver("acp")``
    per call, ``_subprocess_run``, ``os.path.isdir``, ``live_loop_snapshot()`` —
    resolved at call time so a monkeypatch on the module globals takes);
    ``delegates(name)`` returns a truthy object for a resolvable acp delegate, else None.
    ``acp_delegates()`` lists the ACP delegate names that exist (None = unknown), used only
    to make the no-coder hint followable; it defaults to the live roster only when
    ``delegates`` isn't injected either, so a test injecting one keeps the generic hint.
    """
    cfg = normalize_tier_config(cfg)
    which = which or shutil.which
    if acp_delegates is None and delegates is None:
        acp_delegates = _default_acp_delegate_names
    if delegates is None:
        try:
            delegates = _default_delegates()
        except Exception:  # noqa: BLE001 — no roster at all ⇒ nothing resolves
            delegates = lambda _name: None  # noqa: E731
    run = run or _subprocess_run
    isdir = isdir or os.path.isdir
    if loop_snapshot is None:
        loop_snapshot = live_loop_snapshot()

    def _which(name: str) -> str:
        try:
            return str(which(name) or "")
        except Exception:  # noqa: BLE001 — a broken PATH lookup is "not found"
            return ""

    # Probe the SAME binary name the store shells (`store.BR`, the BR_BIN override),
    # read at call time so the preflight can never disagree with the board op.
    br_bin = str(store_mod.BR or "br")
    br_path = _which(br_bin)
    fetch = br_fetch.fetch_state()
    # v0.43.0: every "no br" hint is the auto-fetch's story (hint_for renders idle /
    # fetching / failed / disabled / unsupported — idle is the plain install hint).
    br_hint = "" if br_path else br_fetch.hint_for(fetch, br_bin=br_bin)
    br = {
        "ok": bool(br_path),
        "path": br_path,
        "version": _br_version(br_path, run) if br_path else "",
        "hint": br_hint,
        # How the binary was resolved (env / fetched / path) + the auto-fetch state, so
        # the board page can say "br fetched to …" / "fetching br …".
        "source": "env"
        if str(os.environ.get(br_fetch.ENV_BR_BIN) or "").strip()
        else ("fetched" if fetch["state"] == "done" and fetch.get("path") else "path"),
        "fetch": {
            "state": fetch["state"],
            "version": fetch.get("version", ""),
            "platform": fetch.get("platform", ""),
            "path": fetch.get("path", ""),
            "error": fetch.get("error", ""),
        },
    }

    gh_path = _which("gh")
    gh = {"ok": bool(gh_path), "path": gh_path, "hint": "" if gh_path else GH_HINT}

    names = coder_names(cfg)
    missing: list[str] = []
    for name in names:
        try:
            found = delegates(name)
        except Exception:  # noqa: BLE001 — delegates plugin disabled / host-free
            found = None
        if found is None:
            missing.append(name)
    coder_name = str(cfg.get("coder") or "").strip()
    ladder_gap = _ladder_gap(cfg) if not coder_name else ""
    # Only a missing BASE coder pauses the loop (protoAgent#3692). A rung naming a deleted
    # delegate degrades at dispatch (its live siblings, the base coder, the nearest live
    # rung), so it is an advisory here. It used to pause every card, including ones that
    # would have run on a rung that was still there. With `coder` blank the ladder IS the
    # base, so it pauses only when no name on it resolves at all.
    blocking = (
        ([coder_name] if coder_name in missing else [])
        if coder_name
        else (missing if len(missing) == len(names) else [])
    )
    if not names:
        coder_hint = _no_coder_hint(acp_delegates)
    elif ladder_gap:
        coder_hint = ladder_gap
    elif blocking:
        listed = ", ".join(repr(n) for n in blocking)
        coder_hint = (
            f"coder delegate {listed} is not declared as an acp delegate — declare it under "
            "Settings ▸ Delegates (plugins.enabled must include delegates) or pick another coder "
            "in Settings ▸ Project Board; the board is paused until then"
        )
    else:
        coder_hint = ""
    coder = {
        "ok": bool(names) and not blocking and not ladder_gap,
        "name": coder_name,
        "names": names,
        "missing": missing,
        "missing_rungs": _missing_rungs(cfg, set(missing) - set(blocking)),
        "hint": coder_hint,
    }

    repo = _repo_check(cfg, isdir)

    status = {"br": br, "gh": gh, "coder": coder, "repo": repo}
    status["loop_enabled"] = bool(cfg.get("loop_enabled", False))
    status["loop_blockers"] = [k for k in LOOP_BLOCKING_KEYS if not status[k]["ok"]]
    # Restart-only drift (review on #212): the running loop reads `coders`/`repo`/…
    # once; after a reload the routers (and this status) see the NEW config while
    # the loop is still on the old one. Say so — on the failing hints and as its own
    # line — instead of reporting the new config as the loop's state.
    stale_keys = stale_loop_keys(cfg, loop_snapshot)
    status["loop_cfg_stale"] = bool(stale_keys)
    status["loop_cfg_stale_keys"] = stale_keys
    status["loop_cfg_stale_hint"] = (
        f"config changed since the loop started ({', '.join(stale_keys)}) — {RESTART_NOTE}" if stale_keys else ""
    )
    # r3 (protoAgent#3405): the stale-knob drift is only ACTIONABLE while the loop is configured
    # ON — a board with `loop_enabled` off has nothing running to restart. Surface that as its
    # own explicit preflight result so the restart-required case is distinguished from a loop
    # that is simply configured off, instead of being buried in the loop_cfg_stale advisory.
    status["loop_restart_required"] = bool(status["loop_enabled"] and stale_keys)
    for key in ("coder", "repo"):
        drifted = [k for k in stale_keys if k in _STALE_KEYS_PER_CHECK[key]]
        if drifted and not status[key]["ok"]:
            status[key]["hint"] = f"{status[key]['hint']} ({RESTART_NOTE}: {', '.join(drifted)})"
    # The D3 "stale db_path override" advisory (#260) was REMOVED in #419. It could not
    # be correct: it fired on `"db_path" in cfg`, justified by the claim that the host
    # hands a plugin its config section verbatim so a present-and-blank key must be an
    # operator's choice — but THIS PLUGIN'S OWN MANIFEST declares `db_path: ""`, so the
    # key is always present and the advisory fired on every multi-project board, telling
    # operators to delete a line that was not in their config. There was also nothing to
    # warn about: the manifest itself documents that "a blank value is the same as
    # leaving the key out", and `store_db_path` resolves both to the instance default.
    # The real pre-D3 migration risk is covered precisely by `legacy_store_repos` below,
    # which names actual repos still carrying a `.beads/` workspace instead of firing
    # unconditionally.
    # The D3 MIGRATION advisory (#260): with no explicit db_path the board reads the
    # instance store — but the SAME config on a pre-D3 board kept its cards in the
    # repo's `.beads/` (per-repo discovery), so a repo still carrying one means any
    # cards left there are invisible here until db_path pins back to that file or
    # they are migrated. Info-level like the override above: the board itself is
    # healthy, so it never fails a check or pauses the loop.
    legacy = legacy_store_repos(cfg, isdir=isdir)
    status["legacy_store_repos"] = legacy
    status["legacy_store_hint"] = legacy_store_hint(legacy)
    # The #354 review-status capability advisory: with the review gate on, can the board's gh
    # credential publish the gate's `QA panel` commit status? A single cached probe — quiet when
    # the gate is off, gh is missing (the gh check owns that), or the credential is capable;
    # an actionable warning only on a proven-incapable (App-only / no-push / no-scope) credential.
    # Never a failing check or a pause — the verdict still rides the bead. The probe runs in the
    # board's OWN checkout so its per-repo `.permissions.push` read assesses the SAME repository
    # the reviewed status will be published to (r1) — not the process cwd.
    repo_cwd = os.path.expanduser(str(cfg.get("repo") or ".").strip() or ".")
    rs_ok, rs_hint = _review_status_capability(cfg, gh_ok=gh["ok"], run=run, probe=status_probe, cwd=repo_cwd)
    status["review_status_ok"] = rs_ok
    status["review_status_hint"] = rs_hint
    from . import release_freeze  # lazy: keep the preflight's import surface small

    status["release_freeze_hint"] = release_freeze.unavailable_hint()
    status["coder_rungs_hint"] = coder_rungs_hint(coder["missing_rungs"])
    # The coder-limit gap (#578 follow-up) is its OWN setup gap reported under ROUTING_EXCLUSIVE_KEY
    # with a Configure action — never folded into coder_rungs_hint, so the informational
    # "which paths the limit doesn't govern" note can no longer masquerade as a coder-rungs banner.
    status["routing_exclusive_hint"] = routing_exclusive_hint(cfg, delegates)
    from . import health  # lazy, like release_freeze

    # #456 / #459: a preflight that can't finish in its timeout, and a project whose
    # coder.solve() oracle is unwinnable. The running loop publishes both. Advisory only.
    status["preflight_hint"] = health.advisory_hint()
    # The legacy-binding advisory (#454): never a failing check, never a pause.
    legacy_bind = legacy_binding(cfg, run=run, isdir=isdir)
    status["legacy_binding"] = legacy_bind
    status["legacy_binding_hint"] = legacy_binding_hint(legacy_bind)
    status["claim_stall_hint"] = health.claim_stall_hint()
    # br 0.7.x refused its automatic JSONL export and the export really disagrees with
    # the db (the false alarm after an upgrade is re-exported in place, store.py).
    status["store_export_hint"] = store_mod.export_conflict_hint()
    status["ready"] = all(status[k]["ok"] for k in SETUP_KEYS)
    return status


def _and_join(names: list[str]) -> str:
    """``["a"] -> "a"``, ``["a", "b"] -> "a and b"``, ``["a", "b", "c"] -> "a, b and c"`` —
    plain operator phrasing for a short delegate list (no quotes, no internal syntax)."""
    if len(names) <= 1:
        return names[0] if names else ""
    return f"{', '.join(names[:-1])} and {names[-1]}"


def routing_exclusive_hint(cfg: dict, delegates) -> str:
    """The ONE real setup gap a project's coder limit (``routing.exclusive``) can create: it
    names a delegate that isn't set up, so that project's cards can't start. One plain-worded
    sentence per such (project, delegate), joined — no internal routing names.

    The limit resolves per project exactly as ``routing.effective_routes`` does (a project's own
    ``exclusive`` else the board default), so each affected project is named once and a board
    default no project uses is never reported. The informational "which lifecycle paths the
    limit does NOT govern" note is NOT a gap: it lives on the routing/effective view, never here
    (so it is never folded into ``coder_rungs_hint`` nor raised as a setup-problem banner)."""
    try:
        projects = resolve_projects(cfg)
    except Exception:  # noqa: BLE001 — the repo check owns malformed projects
        projects = {}
    board_exclusive = (cfg.get("routing") or {}).get("exclusive")
    hints = []
    for project, entry in projects.items():
        names = _rung_names((entry.get("routing") or {}).get("exclusive", board_exclusive))
        if not names:
            continue
        listed = _and_join(names)
        for name in names:
            try:
                found = delegates(name)
            except Exception:  # noqa: BLE001 — unavailable roster
                found = None
            if found is None:
                hints.append(
                    f"{project} cards can only use {listed}, but {name} isn't set up, so those "
                    f"cards can't start. Set up {name}, or remove it from {project}'s coder limit."
                )
    return " ".join(hints)


def _missing_rungs(cfg: dict, missing: set[str]) -> list[dict]:
    """Each ``coders`` rung naming a delegate in ``missing`` (protoAgent#3692), as
    ``{tier, project, names}``. ``project`` is "" for the instance map."""
    if not missing:
        return []
    out: list[dict] = []

    def _scan(raw, project: str) -> None:
        for tier, names in _normalize_coders(raw).items():
            gone = [n for n in names if n in missing]
            if gone:
                out.append({"tier": tier, "project": project, "names": gone})

    _scan(cfg.get("coders"), "")
    explicit = isinstance(cfg.get("projects"), dict) and bool(cfg.get("projects"))
    if explicit:
        try:
            projects = resolve_projects(cfg)
        except Exception:  # noqa: BLE001 — the repo check owns a malformed map
            projects = {}
        for name, entry in projects.items():
            _scan((entry or {}).get("coders"), name)
    return out


def coder_rungs_hint(missing_rungs: list[dict]) -> str:
    """The advisory line for rungs naming deleted delegates (protoAgent#3692), or ""."""
    if not missing_rungs:
        return ""
    parts = []
    for r in missing_rungs:
        where = f"rung {r['tier']!r}" + (f" (project {r['project']!r})" if r.get("project") else "")
        parts.append(f"{where}: {', '.join(repr(n) for n in r['names'])}")
    return (
        "coders ladder names delegate(s) that are not declared as acp delegates — "
        + "; ".join(parts)
        + ". Those are skipped: cards run on the rung's other delegates, the base coder, or the nearest "
        "live rung, and the board keeps running. Declare them under Settings ▸ Delegates or remove them from `coders`."
    )


# Which restart-only knobs feed which check — for the per-check restart note.
_STALE_KEYS_PER_CHECK = {
    "coder": ("coders", "projects", "routing"),
    "repo": ("repo", "base_branch", "db_path", "projects"),
}


def _ladder_gap(cfg: dict) -> str:
    """With ``coder`` blank, the reason the ``coders`` ladder can't stand alone — or
    ``""`` when it covers every rung everywhere dispatch can land."""
    cfg = cfg or {}
    coders = _normalize_coders(cfg.get("coders"))
    if not coders:
        return ""  # no ladder either — the no-coder hint covers it
    if not escalation_enabled(cfg):
        return (
            "`coder:` is unset and the coders map has only one distinct delegate, so escalation "
            "is OFF and the loop dispatches `coder:` — set `coder:` (or map >1 distinct delegates "
            "across every tier)"
        )
    gaps: list[str] = []
    missing = uncovered_tiers(coders)
    if missing:
        gaps.append(", ".join(missing))
    try:
        projects = resolve_projects(cfg)
    except Exception:  # noqa: BLE001 — the repo check owns a malformed map
        projects = {}
    explicit = isinstance(cfg.get("projects"), dict) and bool(cfg.get("projects"))
    for name, entry in projects.items():
        pmap = _normalize_coders((entry or {}).get("coders"))
        if not pmap or not explicit:
            continue  # an empty project map falls back to the instance map (checked above)
        pm = uncovered_tiers(pmap)
        if pm:
            gaps.append(f"{', '.join(pm)} (project {name!r})")
    if not gaps:
        return ""
    return (
        f"`coder:` is unset and the coders ladder doesn't cover tier(s) {'; '.join(gaps)} — "
        "a card at an unmapped tier dispatches to '' and blocks; set `coder:` as the fallback "
        "(or map every tier: " + ", ".join(TIER_LADDER) + ")"
    )


def loop_blockers(status: dict) -> list[str]:
    """The checks in ``status`` the puller refuses to tick without."""
    return [k for k in LOOP_BLOCKING_KEYS if not (status.get(k) or {}).get("ok", False)]


def blocker_summary(status: dict) -> str:
    """One line for the ``loop paused:`` log — ``key: hint; key: hint``."""
    return "; ".join(f"{k}: {(status.get(k) or {}).get('hint') or 'failed'}" for k in loop_blockers(status))


# The plugin's stable id + operator-visible label. The configured id stays
# ``project_board`` (what the host keys config on and what the structured action
# targets); the operator sees ``Project Board``. Kept here so the setup-gap action
# and the manifest can never drift on the name.
CONFIG_PLUGIN_ID = "project_board"
CONFIG_PLUGIN_LABEL = "Project Board"
# The setup-gap keys that name a CONFIGURATION blocker the operator resolves in Project
# Board's OWN Configure dialog — an unresolved ``coder`` and an unbound/invalid ``repo`` — each
# carrying :func:`plugin_config_action` for its own config field. (The ``routing_exclusive``
# coder-limit gap also carries a Configure action, built by :func:`routing_exclusive_action`
# rather than from this set, since its config field is ``routing`` not the gap key.) ``br`` /
# ``gh`` are PATH/install faults (fixed on the shell, not in settings) and the advisories
# (``loop`` / ``db`` / ``db_legacy`` / ``review_status``) are not config blockers, so
# none of them gets the (misleading) "open Project Board settings" CTA (r4).
CONFIG_ACTION_KEYS: tuple[str, ...] = ("coder", "repo")


def plugin_config_action(key: str) -> dict:
    """A declarative, host-allowlisted ``plugin_config`` action that opens THIS plugin's
    Configure dialog — the surface where a ``coder`` / ``repo`` gap is actually resolved.

    The plugin manufactures no coder and mutates no config: the action only *navigates*
    the operator to the configuration surface (the console renders it as a button on the
    setup-gap banner). The shape is the host's CLOSED action schema
    (protoAgent ``graph/plugins/setup_gaps.py``): ``kind``, plus optional plain-text
    ``label`` (the button text) and ``fields`` (the config keys at fault — here the gap's
    own key, which IS its config key). No target: the host force-targets a
    ``plugin_config`` action at the plugin that reported it, and drops any key outside
    that schema."""
    return {"kind": "plugin_config", "label": f"Configure {CONFIG_PLUGIN_LABEL}", "fields": [key]}


def routing_exclusive_action() -> dict:
    """The fix action for the coder-limit gap: a ``plugin_config`` CTA that opens Project
    Board's settings focused on its Delegates/routing surface (``fields: ["routing"]``) — where
    the operator either sets the named delegate up or removes it from the project's coder limit.
    Same closed host schema as :func:`plugin_config_action`; a host that can't focus the field
    just opens the board's settings page (the intended fallback), and a host without the
    ``action=`` seam degrades to the plain hint, which already names both remedies."""
    return {"kind": "plugin_config", "label": f"Open {CONFIG_PLUGIN_LABEL} settings", "fields": ["routing"]}


def _seam_accepts_action(fn) -> bool:
    """Does the host's ``report_setup_gap`` seam take the structured ``action=`` keyword —
    protoAgent ≥ v0.162.0: ``report_setup_gap(key, message, *, label=None, action=None)`` —
    or is it the prior ``report_setup_gap(key, message, *, label=None)`` seam (v0.146–v0.161)?

    True when the signature names an ``action`` parameter OR accepts ``**kwargs`` (which
    swallows any keyword). The keyword is SINGULAR: an earlier version of this adapter
    probed for ``actions=``, which no host ever had, so it always took the plain call and
    the Project Board gaps never carried their Configure button. Anything that cannot be
    introspected — a C builtin, some mocks, a signature-less callable — is treated as NOT
    accepting it, so the plugin degrades to the plain call rather than risk a
    ``TypeError`` that would drop the warning entirely (r3). Never raises."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind is p.VAR_KEYWORD:
            return True
        if p.name == "action" and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY):
            return True
    return False


class GapReporter:
    """Forwards setup gaps to the host's ``report_setup_gap`` seam — the protoAgent
    registry hook whose messages surface as operator warnings in the console's
    ``GET /api/runtime/status``. GUARDED: the seam may not exist on the host yet
    (``getattr(registry, "report_setup_gap", None)`` — older hosts, the host-free
    suite), in which case every report is a recorded no-op.

    Structured-action adapter: when the host's seam takes the ``action=`` keyword (see
    :func:`_seam_accepts_action`), an ACTIVE ``coder`` / ``repo`` configuration blocker is
    forwarded with an allowlisted ``plugin_config`` action that opens Project Board's
    Configure dialog (:func:`plugin_config_action`). On a host that exposes only the prior
    ``report_setup_gap(key, message, *, label=None)`` seam the same gap degrades to its
    plain hint string — the message text, key identity and edge-triggering are identical
    either way. Feature-detected per instance, so the plugin never couples to a host
    version; a host whose signature over-promises ``action=`` but rejects the call is
    caught (``TypeError``) and downgraded in place so the warning still lands.

    Edge-triggered AFTER the first evaluation: ``report(status)`` calls the seam
    for checks whose message CHANGED since the last report — a newly failing check
    sends its hint, a recovered one sends ``None`` (the clear), a steady state sends
    nothing — so a 30 s tick never spams the host. The FIRST evaluation sends every
    key unconditionally (``None`` for a passing check included): a reload builds a
    fresh reporter with no memory of what the previous instance reported, and a
    warning it raised must not outlive the gap (the host's clear is idempotent).
    Never raises."""

    def __init__(self, registry=None):
        fn = getattr(registry, "report_setup_gap", None) if registry is not None else None
        self._fn = fn if callable(fn) else None
        self._supports_action = _seam_accepts_action(self._fn) if self._fn is not None else False
        self._reported: dict[str, str | None] = {}
        self._primed = False

    @property
    def available(self) -> bool:
        """True when the host exposes the seam."""
        return self._fn is not None

    @property
    def action_supported(self) -> bool:
        """True when the host's seam takes the structured ``action=`` keyword."""
        return self._supports_action

    @property
    def reported(self) -> dict[str, str | None]:
        """The last message sent per key (None = cleared / never failed)."""
        return dict(self._reported)

    def report(self, status: dict) -> dict[str, str | None]:
        """Diff ``status`` against the last report and forward the changes. Returns
        ``{key: message_or_None}`` for exactly the keys forwarded this call."""
        changes: dict[str, str | None] = {}
        first = not self._primed
        self._primed = True
        for key in REPORT_KEYS:
            if key == LOOP_STALE_KEY:
                msg = str((status or {}).get("loop_cfg_stale_hint") or "") or None
            elif key == LEGACY_STORE_KEY:
                msg = str((status or {}).get("legacy_store_hint") or "") or None
            elif key == REVIEW_STATUS_KEY:
                msg = str((status or {}).get("review_status_hint") or "") or None
            elif key == RELEASE_FREEZE_KEY:
                msg = str((status or {}).get("release_freeze_hint") or "") or None
            elif key == CODER_RUNGS_KEY:
                msg = str((status or {}).get("coder_rungs_hint") or "") or None
            elif key == ROUTING_EXCLUSIVE_KEY:
                msg = str((status or {}).get("routing_exclusive_hint") or "") or None
            elif key == PREFLIGHT_KEY:
                msg = str((status or {}).get("preflight_hint") or "") or None
            elif key == LEGACY_BINDING_KEY:
                msg = str((status or {}).get("legacy_binding_hint") or "") or None
            elif key == CLAIM_STALL_KEY:
                msg = str((status or {}).get("claim_stall_hint") or "") or None
            elif key == STORE_EXPORT_KEY:
                msg = str((status or {}).get("store_export_hint") or "") or None
            else:
                check = (status or {}).get(key) or {}
                msg = None if check.get("ok", False) else (str(check.get("hint") or "") or f"{key} check failed")
                # #803: a missing SECONDARY project no longer fails the repo check (healthy
                # projects keep building), but the operator must still see it — keep the
                # warning up until the folder is restored or the project removed.
                if msg is None and key == "repo" and check.get("missing_projects"):
                    msg = str(check.get("hint") or "") or None
            if not first and key in self._reported and self._reported[key] == msg:
                continue
            self._reported[key] = msg
            changes[key] = msg
            if self._fn is None:
                continue
            try:
                self._emit(key, msg)
            except Exception:  # noqa: BLE001 — a host-side failure must never break the loop
                log.warning("[project_board] report_setup_gap(%r) failed", key, exc_info=True)
        return changes

    def report_key(self, key: str, msg: str | None) -> bool:
        """Forward ONE key's message, edge-triggered like ``report`` — for a signal the loop
        raises between full preflights (the claim stall, #462, fires while a tick is stuck,
        when no preflight runs). True when it forwarded. Never raises."""
        if key in self._reported and self._reported[key] == msg:
            return False
        self._reported[key] = msg
        if self._fn is None:
            return True
        try:
            self._emit(key, msg)
        except Exception:  # noqa: BLE001 — a host-side failure must never break the loop
            log.warning("[project_board] report_setup_gap(%r) failed", key, exc_info=True)
        return True

    def _action_for(self, key: str, msg: str | None) -> dict | None:
        """The structured action for one gap: the ``plugin_config`` CTA for an ACTIVE
        ``coder`` / ``repo`` configuration blocker, the coder-limit CTA for an ACTIVE
        ``routing_exclusive`` gap, the first advisory's fix button for an ACTIVE ``preflight``
        advisory (#728), else ``None`` — a cleared gap (``msg`` None), or a gap
        Project Board's settings can't resolve (``br`` / ``gh`` / advisories, r4). No coder is
        manufactured and no config is touched — the action only opens the config surface."""
        if msg is None:
            return None
        if key in CONFIG_ACTION_KEYS:
            return plugin_config_action(key)
        if key == ROUTING_EXCLUSIVE_KEY:
            return routing_exclusive_action()
        if key == PREFLIGHT_KEY:
            # #728: the slow-gate / slow-preflight / unwinnable-oracle advisory carries the
            # first active entry's plugin_config fix button (the settings named in its fix).
            from . import health  # lazy, like setup_status

            return health.advisory_fix_action()
        return None

    def _emit(self, key: str, msg: str | None) -> None:
        """Forward one ``(key, message)`` to the host seam, attaching the structured
        action when the seam takes one AND this is an active configuration gap.

        Degrades to the plain call on a host without ``action=``, and — if a seam whose
        signature promised ``action=`` rejects it at call time (``TypeError``) — falls back
        to the plain call and stops probing, so the plain warning always lands (r3)."""
        action = self._action_for(key, msg)
        if self._supports_action and action:
            try:
                self._fn(key, msg, action=action)
                return
            except TypeError:
                # The signature advertised `action=` but the call rejected it (a
                # decorated / mis-reported seam). Never drop the warning: fall through to
                # the plain seam and stop probing actions for this reporter.
                self._supports_action = False
        self._fn(key, msg)
