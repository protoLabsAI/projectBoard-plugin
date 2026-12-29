"""Drive / dispatch edge of the board loop (extracted from loop.py, #268).

Behavior-preserving move: these methods were lifted verbatim from ``BoardLoop``
and run as a mixin on the assembled ``BoardLoop`` in :mod:`.core`. Cross-edge
``self.<method>()`` calls resolve through the MRO, unchanged. The shared loop
kernel (constants, helpers, process-stable state) is re-exported from
:mod:`._common`; rebindable seams are read through the live package (``_loop``)
so tests that monkeypatch ``project_board.loop.<name>`` still take effect.
"""

from __future__ import annotations

import inspect
import math
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import sys

from .prompt import LEDGER_ONLY_OPENING, STRANDED_RESUME_NOTE, is_execution_task, task_ledger_instructions

from ._common import *  # noqa: F401,F403 — share the loop kernel namespace
from .. import block_pages
from .. import host_friction, work_location_sweep, work_location_capture, work_locations
from ..failures import PROVIDER_STALL_CLASS
from . import host_disk
from .host_disk import HostDiskMixin

# #753: the work-location id a timed-out dispatch's worktree is recorded under.
TIMEOUT_WORKTREE_LOCATION_ID = "timeout-worktree"


def _host_shutdown(exc: BaseException | None) -> bool:
    """Whether a dispatch failure is the HOST killing the coder as it shuts down: the
    host's ``AcpError`` then carries ``host_shutdown=True`` (protoAgent bd-eec0n). The
    seam re-raises every below-seam failure as a ``WorktreeError`` built from its text, so
    the original rides the exception chain — walked here, bounded, cycle-safe. Read with
    ``getattr(..., False)``: an older host sets no such attribute and reads as False."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(seen) < 16:
        if getattr(exc, "host_shutdown", False) is True:
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


# How long the repo's auto-fix command (`format_cmd`) may run before its tree is killed.
# Best-effort — a slow formatter only loses its fixups; CI still gates lint.
_FIXUPS_TIMEOUT_S = 180.0

_loop = sys.modules[__package__]  # the loop package, for monkeypatch-visible seams


def _timeout_idle_s(message: str) -> float | None:
    """Parse an "age since last tool event" a HOST baked into its timeout message (#585).

    The FALLBACK source, not the primary one: the plugin's own seam raises a plain
    ``coder timed out after {timeout}s`` (``coder_seam``/``worktree``) with no age, so in
    this repo's dispatch path the age comes from the progress ring buffer instead
    (``_timeout_idle_gap``). This still honours a protoAgent DelegateError/CoderTimeout
    that DID pre-format the age into its text. Missing, malformed, negative or
    non-finite ages are unknown and preserve the ordinary timeout policy. Only seconds
    qualify.
    """
    match = re.search(
        r"\b(?:age since last tool event|last tool event(?: age)?)\s*[:=]?\s*"
        r"(\d+(?:\.\d+)?)\s*(?:seconds?|s)\b",
        message,
        re.I,
    )
    if match is None:
        return None
    age = float(match[1])
    return age if math.isfinite(age) else None


def _reset_timestamp(value) -> float | None:
    """Accept SDK epoch seconds or ISO / HTTP dates; normalize to UTC."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            dt = datetime.fromtimestamp(value, timezone.utc)
        else:
            raw = str(value or "").strip()
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                dt = parsedate_to_datetime(raw)
        return dt.replace(tzinfo=dt.tzinfo or timezone.utc).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _text_reset(text: str, *, now: float) -> float | None:
    """Best-effort parser; relative resets are anchored at the failure."""
    candidates = []
    for match in re.finditer(r"(?:resets?\s+at|try\s+again\s+at)\s+([^;\n]+)", text, re.I):
        raw = match[1].strip()
        iso = re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}| UTC)?", raw, re.I)
        stamp = _reset_timestamp(iso[0].replace(" UTC", "+00:00") if iso else raw)
        if stamp is not None:
            candidates.append(stamp)
    for match in re.finditer(r"resets?\s+in\s+(\d+(?:\.\d+)?)\s*(seconds?|minutes?|hours?)", text, re.I):
        scale = {"s": 1, "m": 60, "h": 3600}[match[2][0].lower()]
        candidates.append(now + float(match[1]) * scale)
    for match in re.finditer(r"retry[- ]after\s*[:=]?\s*(\d+(?:\.\d+)?)", text, re.I):
        candidates.append(now + float(match[1]))
    candidates = [t for t in candidates if _reset_timestamp(t) is not None]
    return min(candidates) if candidates else None


def _recorded_reset(reason: str) -> float | None:
    match = re.search(r"(?:^|\s)resets-at:([^\s;]+)", reason)
    return _reset_timestamp(match[1]) if match else None


# ── ready-queue livelock bound (#356) ────────────────────────────────────────────
# A genuinely-ready card the puller skips every tick for the SAME unresolved reason is
# not transient — it is a livelock (a stuck dispatch target, a claim race that never
# clears). After this many CONSECUTIVE identical skips the card is flagged blocked, so
# the existing blocked sweep / operator escalation makes the otherwise-invisible
# ready-but-unclaimable state visible. Read from the `ready_skip_max` cfg key with this
# default; floored (see `_ready_skip_max`) so a single/transient claim race is NEVER
# terminal (r5). NOT a manifest setting — an internal liveness bound, so it never widens
# the operator config surface (the packaging gate stays truthful about live-vs-restart).
_READY_SKIP_MAX_DEFAULT = 5
# Skip reasons NOT bounded into a livelock block (their counter is still tracked so a
# later reason CHANGE resets cleanly, but reaching the threshold does not block):
#  - "hot-file": an in-flight build is actively progressing and (bounded by
#    coder_timeout) will free the file — a RESOLVING skip, transient by construction.
#  - "blocked" / "preflight-hold": the card already sits in the visible blocked/held
#    path — re-blocking is redundant and would clobber its real reason.
#  - WAITING_ON_PUBLISH: the card waits on an external fact (a publish, a release, a
#    merged PR — `waits_for`, gates.py) and says so on its next_action. Waiting days for
#    a release is the design, not a stuck dispatch.
#  - "host-disk": the volume holding the card's checkout is out of room (#801). The loop
#    pages the operator once for the volume and claims again when space is back; a
#    terminal block per card is exactly what that hold replaces.
#  - "unpullable-type": a legacy ready card whose issue_type the board never claims
#    (#775). It is a type mismatch, not a stuck dispatch or a claim race: no retry clears
#    it and the livelock evidence would misdescribe it. It stays visible in
#    claim_decision every tick until the card is recreated as a feature or task.
# Waiting for a verdict is not a code failure or claim livelock.
_NON_LIVELOCK_SKIP_REASONS = frozenset(
    {
        "missing-repo",
        "hot-file",
        "blocked",
        "preflight-hold",
        "preflight-pending",
        "reserved",
        "worktree-hold",
        "unpullable-type",
        WAITING_ON_PUBLISH,
        HOST_DISK_CLASS,
    }
)


def _is_livelock_skip_reason(reason: str) -> bool:
    """A skip reason whose indefinite repetition IS a livelock — nothing is working to
    make the ready card claimable (a lost claim race, a stuck dispatch target). vs a
    RESOLVING skip (hot-file: an in-flight build will free the file) or one that is
    already visible/blocked. Any reason not explicitly exempted is treated as a livelock,
    so a future genuinely-stuck skip reason is bounded by default rather than retrying
    forever (#356 — the liveness invariant is generic, not claim-race-specific). A
    `state=…` skip means the card is no longer `ready`, so it is never a ready-queue
    livelock."""
    r = str(reason or "")
    return bool(r) and r not in _NON_LIVELOCK_SKIP_REASONS and not r.startswith("state=")


# ── what is holding the board when nothing is claimable (board_dispatch, #406) ──────
# `empty-queue` used to be the whole answer whenever the claim scan found nothing, and on
# a live board it was said while a ready card sat waiting on an open dependency (#398's
# thread) and while backlog cards sat stranded with every dependency closed (#406). The
# queue WAS empty; the board was not. This names what is held and what moves it — using
# the same classification the listing and the sweep use (store.stranded_posture), so the
# three surfaces cannot disagree. Bounded: a count per reason and its first few ids.
_HELD_IDS_MAX = 5
# (key, label for the detail sentence, the step that moves it). Order is the order they
# are reported in: the ones owed a step first, then the ones that will move by themselves.
_HELD_REASONS = (
    (
        "dependencies-closed-promote",
        "backlog with every dependency closed",
        "board_mark_ready — nothing else promotes it (if a dependency was cancelled rather than merged, "
        "confirm the card still makes sense first); the Ready gate still applies",
    ),
    (
        "blocked-dependencies-closed",
        "blocked in backlog, every dependency closed",
        "read its block reason; if the dependencies were why, board_unblock_feature then board_mark_ready",
    ),
    (
        "ready-waiting-on-dependencies",
        "ready, waiting on open dependencies",
        "none — claimable by itself the moment its last dependency closes",
    ),
    (
        "backlog-waiting-on-dependencies",
        "backlog, waiting on open dependencies",
        "none yet — once they close it still needs board_mark_ready",
    ),
    (
        "waiting-on-publish",
        "waiting on a publish gate (waits_for)",
        "none — claimable by itself the moment every gate holds (board_check_gates checks now)",
    ),
)


# #757: how many extra passes a drive spends delivering fix-round findings a finished pass
# did not carry before it stops and asks for triage instead of handing the PR to review.
_FIX_FEEDBACK_REDISPATCH_MAX = 2


def _held_summary(feats) -> dict:
    """``{reason: {count, ids, next}}`` for every open card that is held rather than
    claimable (#406) — the stranded shapes, dependency waits, and blocked cards by class
    (``blocked:<class>``). A card lands in ONE reason, the most specific: a blocked card
    whose dependencies closed is reported as that, not also under its class. Ready cards
    that are simply claimable, backlog cards with nothing recorded to wait for, and
    in-flight cards are not "held" and are left out. Pure over projected rows."""
    groups: dict[str, list[str]] = {}
    rows: dict[str, dict] = {}
    cancelled = frozenset(str(f.get("id")) for f in feats or [] if f.get("board_state") == "cancelled")
    for f in feats or []:
        fid = str(f.get("id") or "")
        if not fid:
            continue
        rows[fid] = f
        state = f.get("board_state")
        stranded = store_mod.stranded_posture(f, cancelled=cancelled)["next_action"]
        if stranded == store_mod.NEXT_ACTION_DEPS_CLEARED:
            key = "dependencies-closed-promote"
        elif stranded == store_mod.NEXT_ACTION_BLOCKED_DEPS_CLEARED:
            key = "blocked-dependencies-closed"
        elif f.get("blocked"):
            key = f"blocked:{f.get('blocked_class') or 'unclassified'}"
        elif state == "ready" and (f.get("dag_blocked") or f.get("open_depends_on")):
            key = "ready-waiting-on-dependencies"
        elif state == "backlog" and f.get("open_depends_on"):
            key = "backlog-waiting-on-dependencies"
        elif state == "ready" and store_mod.publish_gate_posture(f)["next_action"]:
            key = "waiting-on-publish"
        else:
            continue
        groups.setdefault(key, []).append(fid)
    steps = {key: step for key, _label, step in _HELD_REASONS}
    order = [key for key, _label, _step in _HELD_REASONS] + sorted(k for k in groups if k.startswith("blocked:"))
    held = {}
    for key in order:
        ids = groups.get(key)
        if not ids:
            continue
        if key.startswith("blocked:"):
            cls = key.split(":", 1)[1]
            # The sweep's own test, per card — never promised for a card it will not touch:
            # one whose auto-retries are spent is escalated, and one blocked in backlog is
            # never moved at all (store.blocked_before_ready).
            from .reconcile import _review_rate_limit_wait  # lazy: reconcile imports this module

            healing = [
                fid
                for fid in ids
                if cls in _SELF_HEALING_BLOCKS
                and not store_mod.blocked_before_ready(rows[fid])
                and (
                    (rows[fid].get("budgets") or {}).get("unblock-retry", 0) < _UNBLOCK_RETRY_MAX
                    # #776: a review-gate rate-limit wait is retried whatever the budget reads.
                    or _review_rate_limit_wait(rows[fid], str(rows[fid].get("blocked_reason") or ""))
                )
            ]
            if cls == PREFLIGHT_HOLD_CLASS:
                step = PREFLIGHT_HOLD_STEP
            elif cls == HOST_DISK_CLASS and all(host_disk.is_hold_reason(rows[fid]) for fid in ids):
                step = host_disk.HOLD_STEP  # the loop releases these itself (#801)
            elif healing and len(healing) == len(ids):
                step = f"none — the health sweep retries a {cls} block by itself (up to {_UNBLOCK_RETRY_MAX} times)"
            elif healing:
                step = (
                    f"the health sweep retries {', '.join(healing[:_HELD_IDS_MAX])} by itself; the rest have spent "
                    "their retries or were blocked by hand — read the block reason, a human decides, then "
                    "board_unblock_feature"
                )
            else:
                step = "read its block reason; a human decides, then board_unblock_feature"
        else:
            step = steps[key]
        held[key] = {"count": len(ids), "ids": ids[:_HELD_IDS_MAX], "next": step}
    return held


def _held_sentence(held: dict) -> str:
    """``held`` as one bounded clause for a dispatch record's ``detail``."""
    labels = {key: label for key, label, _step in _HELD_REASONS}
    parts = []
    for key, group in held.items():
        label = labels.get(key) or f"blocked ({key.split(':', 1)[1]})"
        more = ", …" if group["count"] > len(group["ids"]) else ""
        parts.append(f"{group['count']} {label} ({', '.join(group['ids'])}{more})")
    return "; ".join(parts)


def _unparsed_requirement_rows_note(diag: dict) -> str:
    """The #861 addendum to the req-fix follow-up: when the reply HAD a ``## Requirements``
    heading but the parser skipped some of its lines, quote those lines back with the
    accepted forms — so a format miss costs one round, not the whole budget (bd-xhirv
    re-sent `- rN: done. <note>` twice because the follow-up never said it went unread).
    "" when nothing was skipped (or there was no heading), leaving the message unchanged."""
    lines = (diag.get("unparsed_lines") or []) if diag.get("has_requirements_heading") else []
    if not lines:
        return ""
    quoted = "\n".join(f"    {ln}" for ln in lines)
    return (
        "\n\nThese lines in your `## Requirements` section were not understood:\n\n"
        + quoted
        + "\n\nAccepted forms: `- r1: done`, `- r1: done — <note>`, `- r1: done (note)`, `- r1: declined — <reason>`."
    )


def _ledger_only_followup(listing: str) -> str:
    """The #382 ledger-only re-prompt: the implementation stays on disk and the coder is
    asked for the disposition ledger ALONE. Module-level so tests pin its text directly.

    It must carry the bd-bkvgk command rules itself: on that card the follow-up round
    re-ran the full suite the card's text asked for, the harness backgrounded it at the
    foreground limit, the coder ended its turn "waiting", and the board read the waiting
    note as the final result — the identical miss the follow-up was dispatched to fix.
    The run-nothing rule is justified by the round's own nature (nothing here changes,
    so nothing needs verifying), NOT by a board-runs-the-gate claim — that claim is
    false on a project with no ``local_gate_cmd`` (#400), and this text has no feature
    in hand to check one. Opens with ``LEDGER_ONLY_OPENING`` so ``_build_prompt``
    recognizes the round and keeps its fix-round verify line out of the same brief."""
    return (
        LEDGER_ONLY_OPENING + " The ONLY thing missing is the "
        "disposition ledger, which your last reply left out entirely.\n\n"
        "Reply with TWO sections and nothing else:\n\n"
        "1. `## Requirements` — ONE line per item below, each exactly "
        "`- <id>: done` or `- <id>: declined — <concrete reason>`. Every "
        "item needs a line; silence is not a disposition. Mark an item "
        "`done` if the work already in the worktree satisfies it.\n"
        "2. `## Summary` — RE-EMIT your previous summary of this work, "
        "including any `NO_TEST_NEEDED: <reason>` line it carried, "
        "verbatim. The PR body is built from this section and the pre-PR "
        "gates re-read it, so dropping it loses work you already did.\n\n"
        "Run NO commands this round — in particular, do NOT start the repo's full "
        "test suite (or any tests): the implementation is already complete and is "
        "not changing, so nothing here needs verifying. Never end your reply while "
        "a command you started is still running: your final message is the result "
        "the board reads.\n\n" + listing
    )


# ── on-demand queue dispatch diagnostic (board_dispatch, #390) ────────────────────
async def request_dispatch() -> dict:
    """Ask the RUNNING board loop to evaluate its ready queue immediately and return its
    structured decision record — the seam the ``board_dispatch`` tool calls.

    Reaches the live loop through the process-stable registry (``live_loop`` — the same
    handle the operator cancel / budget-reset verbs use, monkeypatch-visible via the
    ``_loop`` package). Delegates every gate to :meth:`BoardLoop.dispatch_now`, which uses
    the ORDINARY scheduling path and bypasses nothing (loop_enabled, project isolation,
    concurrency, review-WIP, hot-file). Answers ``loop-not-running`` when no loop surface
    is live in this process (never started, or already stopped) — there is nothing to ask;
    a DISABLED loop is registered and is answered by ``dispatch_now`` itself
    (``loop-disabled``)."""
    loop = _loop.live_loop()
    if loop is None:
        return {
            "dispatched": [],
            "outcome": "loop-not-running",
            "detail": (
                "no board loop surface is running in this process (it was never started, or has "
                "stopped) — there is nothing to ask to evaluate the queue"
            ),
            "skipped": [],
            "parked": [],
            "held": {},
        }
    return await loop.dispatch_now()


class DriveMixin(HostDiskMixin):
    def _labels_as_record(self) -> bool:
        """Label this card's PR as the board's to review (#318): only while the board's own
        review gate is on, since the gate's verdict is what the label hands the panel."""
        return bool(getattr(self, "review_gate", False) and getattr(self, "reviewer_of_record_label", ""))

    # ── lifecycle (register_surface start/stop) ───────────────────────────────
    def start(self):
        # Publish this loop into the process-stable registry BEFORE the enabled gate so
        # the merged-verify budget reset verb can reach its in-process cache (ADR 0326).
        # A disabled loop registers too (harmless — its budget cache stays empty).
        _register_loop(self)
        if not self.enabled:
            log.info("[project_board] loop disabled (project_board.loop_enabled=false) — board API still serves")
            return None
        self._started_at = time.monotonic()  # the claim-stall clock before the first scan (#462)
        self._task = asyncio.create_task(self._run(), name="project-board-loop")
        # The working-state snapshot has a refresher of its own, not a step of the tick: a
        # loop paused at its setup gate runs no ticks, and the snapshot must not go stale
        # for as long as the pause lasts (#401).
        self._snapshot_task = asyncio.create_task(
            self._keep_work_snapshot_current(), name="project-board-work-snapshot"
        )
        # The RUNNING loop's config, in a process-stable slot: after a reload the
        # routers see the new config while this loop keeps its construction-time
        # `repo`/`base_branch`/…; /status compares the two and says "restart to apply".
        setup_check.publish_loop_snapshot(self.cfg)
        log.info(
            "[project_board] loop started (coder=%s reviewer=%s every %ss, max_concurrent=%d, "
            "merge_poll=%s, coder_timeout=%ss; live on config reload: %s, projects — everything else "
            "needs a restart)",
            self.coder_name or "<unset>",
            self.reviewer_name,
            self.interval,
            self.max_concurrent,
            self.merge_poll,
            self.coder_timeout,
            ", ".join(LIVE_KNOBS),
        )
        self._warn_if_review_gate_unrunnable()
        if self.coder_solve and self.coder_solve_k > 1:
            peak = self.max_concurrent * self.coder_solve_k
            cap_note = f", capped at {self.max_concurrent_sessions}" if self.max_concurrent_sessions > 0 else ""
            log.info(
                "[project_board] coder_solve_k=%d: peak concurrent ACP sessions = "
                "max_concurrent × coder_solve_k = %d × %d = %d%s "
                "(set max_concurrent_sessions to cap this)",
                self.coder_solve_k,
                self.max_concurrent,
                self.coder_solve_k,
                peak,
                cap_note,
            )
        return self._task

    def reload(self, new_config) -> dict:
        """Apply live knobs and project routing to the RUNNING loop.

        The host fires this on every config reload with the new ``LangGraphConfig``
        (ADR 0018 ``register_surface(reload=)``) — the running surface survives a
        settings save, so without this hook a ``max_concurrent`` edit in the console
        only took effect after a restart (the loop reads ``cfg`` once, at
        construction). ``new_config`` may be the host config object (``.plugin_config
        [section]``) or the plain section dict; a section with no such key leaves that
        knob alone (a host without the manifest's defaults merged in). Returns the
        ``{knob: (old, new)}`` diff and logs it, so the splunk line for "did my
        settings change land" is one grep. Never raises: a malformed value logs a
        warning and keeps the current knob — a typo in Settings must not stall the
        loop mid-drive."""
        section = _plugin_section(new_config)
        changed: dict[str, tuple] = {}

        # A project's fields form one routing policy: resolving a repo with the old
        # base/gate/coder map (or vice versa) would cross streams. Validate a complete
        # candidate first, then atomically replace both the loop's map and the shared
        # board's map. In-flight drives have already resolved their checkout; new
        # claims and every subsequent dispatch use the replacement.
        # The host hands the WHOLE saved section, and neither `coders` nor `routing` has a
        # manifest default to fill a gap — so from the host, a policy key that is missing
        # was deleted (turning strict routing off is deleting `routing:`). A plain-dict
        # reload stays a partial update: a missing key leaves the knob alone.
        plugin_config = getattr(new_config, "plugin_config", None)
        complete = isinstance(plugin_config, dict) and isinstance(plugin_config.get("project_board"), dict)
        cleared = tuple(
            k
            for k in ("coders", "routing", "claim_file_lock", "hot_files")
            if complete and k not in section and k in self.cfg
        )
        if cleared or any(
            key in section
            for key in ("projects", "default_project", "coders", "routing", "claim_file_lock", "hot_files")
        ):
            candidate = dict(self.cfg)
            if "projects" in section:
                candidate["projects"] = section.get("projects")
            if "default_project" in section:
                candidate["default_project"] = section.get("default_project")
            for key in ("coders", "routing", "claim_file_lock", "hot_files"):
                if key in section:
                    candidate[key] = section[key]
                elif key in cleared:
                    candidate.pop(key)
            try:
                from ..projects import normalize_tier_config
                from ..routing import validate_routing

                candidate = normalize_tier_config(candidate)
                # Validate changed policy fields only. Unchanged legacy policy must not
                # prevent a projects/default_project save from reaching the running loop.
                # Delegate availability remains a write-time check: dispatch already
                # skips disabled delegates, allowing operators to repair one field at a time.
                candidate = validate_routing(candidate, resolve=False, previous=self.cfg)
                projects = resolve_projects(candidate)
                default = resolve_default_project(candidate)
            except Exception as exc:  # noqa: BLE001 — retain the last valid policy
                log.warning("[project_board] reload: project routing is malformed — keeping current map: %s", exc)
            else:
                for key in ("coders", "routing", "claim_file_lock", "hot_files"):
                    if (key in section or key in cleared) and self.cfg.get(key) != candidate.get(key):
                        changed[key] = (self.cfg.get(key), candidate.get(key))
                        if key in candidate:
                            self.cfg[key] = candidate[key]
                        else:
                            self.cfg.pop(key, None)
                self.coders = {k: rung_delegates(v) for k, v in (candidate.get("coders") or {}).items()}
                # Keep the escalation gate in step with the live ladder: `escalation_on` is
                # otherwise set once at construction (core.py), so a live single-coder↔ladder
                # change would leave `_drive_captured`'s gate stale — a new ladder never
                # climbing, a removed one still escalating. The next claim reads the fresh
                # value; in-flight drives captured theirs at drive start.
                self.escalation_on = escalation_enabled(candidate)
                old_projects = self._projects
                old_default = self._default_project
                if projects != old_projects or default != old_default:
                    self._projects = projects
                    self._default_project = default
                    if "projects" in section:
                        self.cfg["projects"] = candidate.get("projects")
                    if "default_project" in section:
                        self.cfg["default_project"] = section.get("default_project")
                    self._store_kw["projects"] = projects
                    self._store_kw["default_project"] = default
                    _loop.reconfigure_cached_store(
                        db=self._store_kw["db"],
                        repo=self._store_kw["repo"],
                        base_branch=self._store_kw["base_branch"],
                        projects=projects,
                        default_project=default,
                    )
                    # Every project whose routing CHANGED gets a fresh preflight, a held one
                    # included: `_maybe_preflight` re-checks projects it holds cards for, so
                    # clearing a held project's verdict can no longer strand its holds (#393).
                    # An unchanged project keeps its verdict, so a save to one project doesn't
                    # re-run every other project's suite. A new default re-homes every unlabeled
                    # card, so then all verdicts go. Retain `_preflight_held`: it records cards
                    # the loop itself blocked and is needed to release them on recovery.
                    if old_default != default:
                        stale = set(old_projects) | set(projects)
                    else:
                        stale = {n for n in set(old_projects) | set(projects) if old_projects.get(n) != projects.get(n)}
                    for verdicts in (
                        self._preflight_state,
                        self._last_preflight,
                        self._preflight_dirty,
                        self._preflight_failed_at,
                        self._preflight_detail,
                        # #456/#459: the per-commit cache, the slow flag and the gate timing
                        # describe the OLD command, and so does an oracle verdict built on it.
                        self._preflight_sha,
                        self._preflight_slow,
                        self._gate_seconds,
                        self._gate_measured_at,
                        self._oracle_unwinnable,
                        self._oracle_tripped,
                    ):
                        for stale_name in stale:
                            verdicts.pop(stale_name, None)
                    self._preflight_slow_warned.difference_update(stale)
                    self._preflight_no_command.difference_update(stale)
                    changed["projects"] = (tuple(old_projects), tuple(projects))
                    if old_default != default:
                        changed["default_project"] = (old_default, default)
        # difficulty_tiers (bd-l8sqf): the difficulty→starting-tier map is LIVE like project
        # routing — a save reconfigures the shared board in place so the NEXT dispatch's
        # current_tier reads the new map, no restart and no plugin update. Validated like
        # construction; a malformed map logs a warning and keeps the current one (a typo in
        # Settings must not stall the loop mid-drive). A reload that omits the key leaves it
        # alone. Per-project overrides ride the `projects:` map and are applied above.
        if "difficulty_tiers" in section:
            override = section.get("difficulty_tiers")
            try:
                resolve_difficulty_tiers(override)  # validate only; raises on a bad map
            except BoardError as exc:
                log.warning("[project_board] reload: difficulty_tiers is malformed — keeping current map: %s", exc)
            else:
                if override != self.cfg.get("difficulty_tiers"):
                    old = self.cfg.get("difficulty_tiers")
                    self.cfg["difficulty_tiers"] = override
                    self._store_kw["difficulty_tiers"] = override
                    _loop.reconfigure_cached_store(
                        db=self._store_kw["db"],
                        repo=self._store_kw["repo"],
                        base_branch=self._store_kw["base_branch"],
                        difficulty_tiers=override,
                    )
                    changed["difficulty_tiers"] = (old, override)
        # YAML/project risk policy is live; list overrides replace rather than extend.
        for key in ("risk_hold", "risk_paths"):
            if key not in section:
                continue
            try:
                value = section[key]
                if key == "risk_hold":
                    value = _knob_bool(section, key, False)
                elif not isinstance(value, list) or not all(isinstance(p, str) for p in value):
                    raise ValueError("risk_paths must be a list of glob strings")
                else:
                    value = list(value)
            except (TypeError, ValueError):
                log.warning("[project_board] reload: malformed %s — keeping current risk policy", key)
                continue
            if value != self.cfg.get(key):
                changed[key] = (self.cfg.get(key), value)
                self.cfg[key] = value
        for key in LIVE_KNOBS:
            if key not in section:
                continue
            attr = "coder_name" if key == "coder" else key
            cur = getattr(self, attr)
            try:
                if key in LIVE_BOOL_KNOBS:
                    new = _knob_bool(section, key, cur)
                elif key in LIVE_STR_KNOBS:
                    new = str(section.get(key) or "").strip()
                else:
                    new = _knob_int(section, key, cur, floor=LIVE_KNOB_FLOORS[key])
                    if key == "archive_after_days":
                        # Settings uses whole days; preserve the constructor/store's float type.
                        new = float(new)
            except (TypeError, ValueError):
                log.warning("[project_board] reload: %s=%r is malformed — keeping %r", key, section.get(key), cur)
                continue
            if new != cur:
                setattr(self, attr, new)
                # Write the knob back into the SHARED cfg dict — `self.cfg` is the very
                # dict register() handed the routers and the tools (one `dict(cfg)`,
                # never copied), so this is how a live edit reaches every read path that
                # takes its posture from cfg rather than from the loop: the preflight's
                # `_setup_status` (a `coder` edit clears the coder gap here, not only on
                # the router's /status) and store.annotate_next_action (#208: a board_list
                # / /features after an `auto_merge` save says "auto-merge pending", not
                # "awaiting-merge", without a restart). Tested in test_next_action.py.
                self.cfg[key] = new
                changed[key] = (cur, new)
        if changed:
            try:
                # A project's gate command may have changed: drop its slow-gate entry (#728).
                self._forget_stale_slow_gates()
            except Exception:  # noqa: BLE001 — never raises, as above
                log.warning("[project_board] reload: slow-gate advisory refresh failed", exc_info=True)
            setup_check.publish_loop_snapshot(self.cfg)
            # The working-state hints read these knobs (auto_merge, review_gate, …), so what
            # the snapshot renders changed without a board write: mark it stale (#401).
            work_snapshot.mark_stale()
            log.info(
                "[project_board] reload applied live: %s (in-flight drives: %d)",
                ", ".join(f"{k} {o}→{n}" for k, (o, n) in changed.items()),
                len(self._drives),
            )
        return changed

    async def stop(self):
        self._shutting_down = True
        self._stop.set()
        _unregister_loop(self)  # drop the process-stable handle (ADR 0326)
        if self._claim_stall:
            self._claim_stall = ""
            health.publish_claim_stall("")  # a stopped loop is not a stalled one (#462)
        if self._task:
            setup_check.publish_loop_snapshot(None)  # no running loop → nothing to be stale against
        for task in (
            self._task,
            self._snapshot_task,
            getattr(self, "_base_refresh_task", None),
            getattr(self, "_location_sweep_task", None),
            getattr(self, "_sweep_task", None),  # a health sweep that outlived its tick (#794)
        ):
            if task:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        # Cancel any in-flight drives and await them out. A drive cancelled mid-flight
        # can't run its own cleanup, so its worktree stays in self._inflight — reaped
        # below. (A completed/blocked drive already popped itself.)
        # A preflight still in flight (#456) runs a gate in the operator's base checkout;
        # cancelling it kills that process tree (`communicate_or_kill`).
        preflights = [t for t in self._preflight_tasks.values() if not t.done()]
        for t in preflights:
            t.cancel()
        if preflights:
            await asyncio.gather(*preflights, return_exceptions=True)
        drives, self._drives = list(self._drives), set()
        cards = list(self._card_tasks.values())  # per-card reconciles (#462) go with them
        for t in (*drives, *cards):
            t.cancel()
        if drives or cards:
            await asyncio.gather(*drives, *cards, return_exceptions=True)
        inflight, self._inflight = dict(self._inflight), {}
        for fid, (repo, wt, branch) in inflight.items():
            try:
                # Saving whatever the tree holds first (#405). A restart mid-drive used to
                # reap it, and a finished implementation waiting on its gate went with it.
                # Now its work lands on a `stranded/…` branch, the card says where, and the
                # next boot rebuilds as before. If saving fails the tree is kept, and the
                # card's next dispatch tries again — and blocks, naming it, if it still can't.
                # A stranded contents-only commit cannot reconstruct a merge index or
                # MERGE_HEAD. Restart discovery needs this exact recovery checkout.
                if await worktree.recovery_context(wt, branch) or any(
                    [
                        await worktree._operation_present(wt, name)
                        for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply")
                    ]
                ):
                    log.info("[project_board] recovery worktree kept on shutdown: %s", wt)
                    continue
                # …and the card records WHERE (`resume=True`), so the next boot hands the
                # saved work back to a coder instead of paying for the same build twice.
                trail = await self._discard_tree(None, fid, repo, wt, branch, resume=True)
                log.info("[project_board] in-flight worktree on shutdown: %s — %s", wt, trail)
            except Exception:  # noqa: BLE001 — teardown must not raise out of shutdown
                log.warning("[project_board] worktree reap on shutdown failed: %s", wt, exc_info=True)

    async def _discard_tree(
        self, store, fid: str, repo: str, wt, branch, *, base: str = "", comment: bool = True, resume: bool = False
    ) -> str:
        """End this drive's own tree at a terminal edge — a block, a cancel, shutdown —
        SAVING any work in it that exists nowhere else first (``worktree.discard_worktree``,
        #405). A push GitHub refuses (a token without `workflow` scope) is a terminal block
        on a finished, committed implementation; removing the tree used to take it along.

        Returns a one-line trail for the caller's own note. With ``comment`` (the default),
        a save — or a tree kept because it could not be saved — is also written to the card
        (``store`` may be None: resolved lazily, best-effort). A clean tree is removed exactly
        as before, with nothing written.

        ``resume`` (shutdown only) also records the ``stranded/…`` branch and its commit on
        the card (``store.record_stranded_work``), which is what lets boot recovery resume
        the card from that work. Only for a save onto a branch whose tree then left its
        path: a husk moved aside, or a tree still on disk, has nothing to resume from."""
        if not wt:
            return ""
        removed, record = await worktree.discard_worktree(repo, wt, branch or "", base=base, why="clearing")
        if removed or not os.path.exists(wt):
            # Keep the timeout's evidence, but stop probing a deliberately discarded
            # checkout. A failed save/removal leaves the location live for recovery.
            await self._retire_timeout_worktree(store, fid, wt)
        if record is None:
            return (
                "worktree reaped" if removed or not os.path.exists(wt) else "worktree reap failed (directory remains)"
            )
        if isinstance(record, worktree.StrandedTree):
            text = f"worktree KEPT at {record.path}: it holds work that could not be cleared safely — {record.summary}"
            trail = f"worktree KEPT (its work could not be saved): {record.path}"
        else:
            text = worktree.preserved_note(repo, [record], base=base)
            where = record.ref or record.moved_to
            trail = f"its work saved on {where}" + ("" if record.removed else f", but the tree remains: {record.why}")
        if comment:
            await self._comment(store, fid, text)
        if resume and isinstance(record, worktree.PreservedTree) and record.ref and record.commit and record.removed:
            try:
                await asyncio.to_thread(
                    (store or self._store()).record_stranded_work, fid, ref=record.ref, sha=record.commit
                )
                trail += " (recorded on the card for resume)"
            except Exception:  # noqa: BLE001 — the work is safe on its branch; only the resume is lost
                log.warning(
                    "[project_board] %s: could not record %s for resume — the next boot rebuilds fresh",
                    fid,
                    record.ref,
                    exc_info=True,
                )
        return trail

    async def _keep_tree_for_salvage(
        self, store, fid: str, repo: str, wt, branch, *, base: str = "", missing_command: bool = False
    ) -> None:
        """#538/#542: an oracle infrastructure block's answer to ``_discard_tree`` — KEEP the card's
        worktree and tell the operator where it is and how to publish it. An oracle timeout
        says nothing about the code, so the kept tree is often green; discarding it forced a
        rebuild, and ``board_salvage_feature`` (which publishes from a LIVE worktree) refused
        with "no worktree of <id> has changes". Keeping it lets the salvage ship that work.

        The ``coder.solve`` offload builds and reaps its OWN candidate worktrees, so the
        drive's ``wt`` is None here — the tree that survived is the ONE candidate
        ``coder_seam.dispatch`` chose to keep, handed up on the oracle exception's ``kept`` field and passed
        straight in as ``wt``. We name EXACTLY that tree (guarded by ``tree_exists``). We do
        NOT scan ``feature_worktrees`` for a fallback: that would surface a stale ``feat-<id>``
        tree an earlier run left on disk and wrongly report it as this run's green build
        (#538). Best-effort, like every trail: the tree is safe where it is, this is only the
        pointer (the reaper skips a blocked card, and ``oracle-timeout`` is not self-healing,
        so the blocked sweep never requeues or removes it)."""
        trees = [(wt, branch or "")] if wt else []
        kept = [(p, b) for p, b in trees if p and worktree.tree_exists(p)]
        salvage = f"board_salvage_feature (POST /features/{fid}/salvage)"
        if missing_command:
            where = "; ".join(f"{p} (branch {b or '?'})" for p, b in kept)
            detail = f"Its worktree is KEPT at {where}." if kept else "No candidate worktree survived to keep."
            await self._comment(
                store,
                fid,
                f"Blocked {ORACLE_MISSING_CLASS}: the acceptance oracle command is missing; "
                f"the build is unverified. {detail} Repair the project's local_gate_cmd environment "
                f"and verify the candidate, then unblock the card or publish it with {salvage}.",
            )
            return
        if kept:
            where = "; ".join(f"{p} (branch {b or '?'})" for p, b in kept)
            text = (
                f"Blocked {ORACLE_TIMEOUT_CLASS}: the acceptance oracle timed out, which is not a verdict on the "
                f"code — this build is often green. Its worktree is KEPT, not discarded, at {where}. "
                f"Publish that work with {salvage} once the oracle is sized (a faster coder_solve_test_cmd, a "
                f"coder_solve_test_paths map, or a larger coder_solve_test_timeout_s), or cancel the card if the "
                "work is unwanted."
            )
        else:
            text = (
                f"Blocked {ORACLE_TIMEOUT_CLASS}: the acceptance oracle timed out (not a verdict on the code). No "
                f"worktree of {fid} survived to keep; unblocking rebuilds it, or salvage it with {salvage} if one "
                "reappears."
            )
        await self._comment(store, fid, text)

    async def _comment(self, store, fid: str, text: str) -> None:
        """A best-effort card comment — the trail must never break an edge."""
        log.info("[project_board] %s %s", fid, text.splitlines()[0])
        try:
            await asyncio.to_thread((store or self._store()).comment, fid, text)
        except Exception:  # noqa: BLE001 — the work is safe (or kept); this is only the pointer
            log.warning("[project_board] %s: could not write to the card: %s", fid, text[:160], exc_info=True)

    async def _note_preserved(self, fid: str, repo: str, saved: list, *, base: str = "", store=None) -> None:
        """Tell the card where its stranded work went (#405): each ``stranded/…`` branch,
        what it holds, and how to inspect or salvage it. Best-effort — the work is already
        safe on its branch, so a failed comment costs only the pointer, and the WARNING
        ``worktree`` logged when it saved the tree still names the branch."""
        await self._comment(store, fid, worktree.preserved_note(repo, saved, base=base))

    @block_pages.serialized
    def _notify_operator(self, fid: str, text: str, *, incident: str = "", store=None) -> None:
        """Put ONE item in the operator's inbox for a card that has stopped moving.

        Outstanding block pages deduplicate by card, regardless of the inbox's time
        window. The incident key remains stable across sweeps; retiring an old row
        lets the same failure create a fresh row after an unblock. Non-block notices
        retain their incident-based dedup and their original copy.

        Feature-detected: the inbox is a host module this plugin must not hard-depend on.
        A host without it still gets the WARNING below, which is strictly louder than the
        silence a block used to leave.

        STALE-ALERT GUARD (#536): a sweep can decide to alert and only then find the card
        already shipped — operators were paged for cards whose PR had merged minutes earlier
        (bd-g1d3 after #4184, bd-b93u after #4177, nerdsville bd-5go after #41). So right
        before the inbox row the card is re-read (through ``store``, else ``self._store()``)
        and a ``done`` / ``cancelled`` card drops the alert at debug. FAIL OPEN: a read that
        raises never hides a real block — the alert still goes out with whatever is known."""
        now = {}
        is_block = not incident.startswith(("work-location:", "gate-override|", "external-review|", "base-checkout:"))
        try:
            now = (store or self._store()).get_feature(fid)
            state = str((now or {}).get("board_state") or "")
            # Completion does not prove that external work was pushed or preserved.
            # Keep the existing stale-block guard for every other incident class.
            if state in ("done", "cancelled") and not incident.startswith("work-location:"):
                log.debug("[project_board] %s is %s — dropping stale block alert", fid, state)
                if is_block:
                    block_pages.retire(now)
                return
        except Exception:  # noqa: BLE001 — a re-read we can't make must never swallow the alert
            log.debug("[project_board] %s: could not re-read state before alerting; sending anyway", fid, exc_info=True)
        if is_block and now and now.get("board_state") not in (None, "", "blocked"):
            block_pages.retire(now)
            return
        if is_block and self._host_disk_holds(now):
            # #801: a full disk is one condition of the host, paged ONCE for its volume
            # (`host-disk:<volume>`, loop/host_disk.py) — never once per waiting card.
            # Only for a card under the loop's hold: one merely classified `host-disk`
            # from its reason's text keeps its own page.
            log.debug("[project_board] %s is held for disk space — covered by the host-disk page", fid)
            return
        if is_block:
            text = block_pages.page_text(fid, now or {})
        key = f"blocked:{fid}"
        if incident.strip():
            key += ":" + hashlib.sha1(incident.encode("utf-8", "replace")).hexdigest()[:12]
        try:
            from inbox import InboxStore  # host module — absent on older hosts

            db = _loop._inbox_db_path()
            if db is None:
                raise RuntimeError("no resolvable inbox store for this instance")
            inbox = InboxStore(str(db), dedup_window_s=_ALERT_DEDUP_S)
            if is_block and hasattr(inbox, "list"):
                if any(block_pages.card_id(r) == fid for r in block_pages.pending(inbox)):
                    log.debug("[project_board] %s still blocked — operator already notified of this incident", fid)
                    return
            # Route the alert back to the chat that caused the card (ADR 0131 P2b-3): the
            # origin the create tool bound it to, projected onto the card and passed as
            # InboxStore.add's `origin_session` (core P2a-1). "" for a card with no recorded
            # origin (an older create, or a host that had no resolver) — the add then behaves
            # exactly as before.
            row = inbox.add(
                text,
                priority="now",
                source="project_board",
                dedup_key=key,
                origin_session=str((now or {}).get("origin_session") or ""),
            )
            if is_block and row is not None:
                # Close the read/add race with a transition that already retired its pages.
                try:
                    block_pages.retire((store or self._store()).get_feature(fid), inbox=inbox)
                except Exception:
                    pass  # The sweep retries if the card cannot currently be read.
            if row is None:
                # Deduped (`add` returns None): the operator already has THIS incident. The
                # sweep re-runs every few minutes, and logging "operator notified" on each
                # pass read as an alert storm — twelve WARNINGs an hour for one inbox item.
                log.debug("[project_board] %s still blocked — operator already notified of this incident", fid)
            else:
                log.warning("[project_board] %s blocked — operator notified: %s", fid, text[:160])
        except Exception:  # noqa: BLE001 — no inbox seam, or it refused; say so loudly anyway
            log.warning(
                "[project_board] %s blocked and NOT self-healing (no operator inbox reachable): %s",
                fid,
                text[:200],
                exc_info=True,
            )

    # ── setup preflight (v0.42.0) ─────────────────────────────────────────────
    def _ensure_br(self) -> dict:
        """Arm the `br` auto-fetch for THIS loop's config (br_fetch.ensure_br — once per
        process, returns at once). Tests swap this."""
        return br_fetch.ensure_br(self.cfg, which=self._which)

    def _delegate_resolver(self):
        """ONE roster read per preflight (``coder_seam.delegate_resolver``) — the
        dispatch path's ``_resolve_delegate`` re-parses the YAML per name, which is
        fine for one lookup and not for every name every tick. Tests swap this."""
        return coder_seam.delegate_resolver("acp")

    def _setup_status(self) -> dict:
        """The board's setup preflight for THIS loop's config — `br`/`gh` via the
        injectable PATH probe, the coder names against one roster read. Compared to
        its OWN config it is never stale; the `/status` route owns the stale view."""
        return setup_check.setup_status(
            self.cfg,
            which=self._which,
            delegates=self._delegate_resolver(),
            loop_snapshot=setup_check.snapshot_of(self.cfg),
        )

    def _report_missing_repos(self, repo_status: dict) -> None:
        """Refresh availability and warn once per project/path disappearance."""
        missing = repo_status.get("missing_projects", {})
        previous = getattr(self, "_missing_repos", {})
        for name, path in missing.items():
            if previous.get(name) != path:
                log.warning(
                    "[project_board] skipping project %r: repo folder %r is missing — "
                    "remove the project or restore the folder",
                    name,
                    path,
                )
        self._missing_repos = dict(missing)

    async def _setup_gate(self) -> bool:
        """Hold the puller until the setup preflight has no loop blockers (no `br`,
        an unresolvable coder, an unbound repo — each of which turned EVERY tick into
        a traceback before v0.42.0). Re-checks every `loop_interval_s`, so installing
        `br` or declaring the delegate recovers WITHOUT a restart; logs ONE warning
        when it pauses and one info line when it resumes. Every check is also
        forwarded to the host's setup-gap seam (edge-triggered, so a steady state is
        silent). Returns False only when the loop was stopped while paused."""
        paused = False
        while not self._stop.is_set() and not self._shutting_down:
            try:
                # Off the event loop: the preflight may shell `br --version` (once per
                # path) and reads the delegates YAML — neither belongs on the loop.
                # ensure_br first: a no-op once br resolves / the fetch is in flight or
                # spent; it arms the fetch when `br_autofetch` was flipped on live.
                await asyncio.to_thread(self._ensure_br)
                status = await asyncio.to_thread(self._setup_status)
                self._report_missing_repos(status.get("repo", {}))
                self._gap_reporter.report(status)
                blockers = setup_check.loop_blockers(status)
            except Exception:  # noqa: BLE001 — a broken probe must fail OPEN, never wedge the loop
                log.warning("[project_board] setup preflight errored — proceeding", exc_info=True)
                blockers = []
            if not blockers:
                if paused:
                    log.info("[project_board] loop resumed — setup gaps cleared")
                self._setup_paused = False
                return True
            if not paused:
                log.warning("[project_board] loop paused: %s", setup_check.blocker_summary(status))
                paused = True
            self._setup_paused = True  # its own gap names why; no claim-stall signal on top (#462)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass
        return False

    # ── the puller ────────────────────────────────────────────────────────────
    async def _run(self):
        # Setup gate FIRST: with no `br` the recovery below can't even build a store,
        # and with no coder the first dispatch blocks every card. Pause (one warning,
        # cheap re-check each interval) instead of entering the tick loop.
        if not await self._setup_gate():
            return
        try:
            await self._recover()
        except Exception as exc:  # noqa: BLE001 — recovery must never stop the loop from starting
            log.exception("[project_board] crash recovery failed")
            host_friction.record(
                f"board loop crash recovery failed ({type(exc).__name__})", str(exc)[:500], severity="major"
            )
        log.info("[project_board] recovery done — entering tick loop")
        while not self._stop.is_set() and not self._shutting_down:
            # Re-check at every tick boundary: a gap that opens mid-run (br removed,
            # the delegate deleted) pauses the ticks again; a passing preflight is a
            # `which` + a roster read and changes nothing about the tick itself.
            if not await self._setup_gate():
                return
            spawned = await self._tick()
            # Idle (nothing started, nothing running) → sleep the full interval. Busy
            # → re-check soon so a freed concurrency slot refills and merges land
            # promptly (the poll itself stays rate-limited by merge_poll_interval).
            idle = not spawned and not self._drives
            timeout = self.interval if idle else min(self.interval, 3.0)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def _tick(self) -> bool:
        """One tick's phases, in order — True if the claim scan started a drive."""
        self._sample_tick_clocks()
        spawned = False
        try:
            # A fixed gate command or a raised timeout clears the slow-gate advisory now,
            # without waiting for a gate run that may never come (#728).
            self._forget_stale_slow_gates()
        except Exception:  # noqa: BLE001 — an advisory refresh must never stop a tick
            log.warning("[project_board] slow-gate advisory refresh failed", exc_info=True)
        # Each phase runs on its OWN (#404). A phase that FAILS — a `br` call refused, a
        # bug — is logged by name and runs again on its own next turn, and the others go
        # ahead: before, any exception anywhere took the whole tick down with a traceback.
        #
        # A STALLED store is different: the next phase would only stall on it too, one
        # full timeout per call, while holding the single-flight lock every board read
        # queues behind (a wedged store made seven stalled calls in one tick). So the first
        # stall ends the tick, logged as a stall, and the next tick tries again.
        #
        # The health sweep phase only STARTS the sweep and waits `sweep_tick_budget_s` for it
        # (#794). A slower sweep finishes as its own task while this tick goes on to claim.
        sweep_before = self._last_sweep
        status = "ok"
        for phase, step in (("PR reconcile", self._maybe_reconcile), ("health sweep", self._maybe_sweep)):
            status, _ = await self._tick_phase(phase, step)
            if status == "stalled":
                break
        sweep = getattr(self, "_sweep_task", None)
        if status != "stalled" and self._last_sweep != sweep_before and (sweep is None or sweep.done()):
            # After the sweep, as before. One that outlived this tick starts it when it ends (#794).
            self._start_location_sweep()
        # Preserve the phase-failure guard: a failed preflight evaluation stops this
        # tick's claim scan, as it does in dispatch_now. A successfully evaluated scan
        # may leave runs in flight; the per-project claim barrier defers unknowns.
        if status != "stalled":
            # Before the claim scan (#801): a volume with room again releases its held cards
            # in time for this tick's scan to claim them. Its failure never stops a claim.
            await self._tick_phase("host-disk hold", self._host_disk_tick)
            status, _ = await self._tick_phase("gate preflight", self._maybe_preflight)
            if status == "ok":
                # Under the claim lock so an on-demand board_dispatch (#390) evaluating the
                # SAME queue can never interleave with this tick into over-claiming past
                # max_concurrent or double-dispatching a card.
                async with self._claim_guard():
                    if not self._wake_settle_remaining:
                        scan, spawned = await self._tick_phase("claim scan", self._spawn_ready)
                        if scan == "ok":
                            self._last_claim_at = time.monotonic()
        self._check_claim_stall()
        return bool(spawned)

    def _sample_tick_clocks(self) -> None:
        """Hold claims after sleep; keep the hold through the interval after each tick."""
        wall, mono = self._wall_clock(), self._monotonic_clock()
        previous = self._last_tick_clocks
        self._last_tick_clocks = (wall, mono)
        self._wake_settle_remaining = max(0, self._wake_settle_remaining - 1)
        if previous is not None:
            gap = (wall - previous[0]) - (mono - previous[1])
            if gap > self.wake_settle_gap_s:
                self._wake_settle_remaining = self.wake_settle_ticks
                log.info(
                    "[project_board] settling-after-wake: wall/monotonic gap %.1fs; holding claims for %d ticks",
                    gap,
                    self.wake_settle_ticks,
                )

    def _start_location_sweep(self):
        if self._shutting_down:
            return
        task = getattr(self, "_location_sweep_task", None)
        if task and not task.done():
            return
        sweep = getattr(self, "_location_sweep", None)
        if sweep is None or sweep.stop.is_set():
            sweep = self._location_sweep = work_location_sweep.Sweep()

        async def run():
            try:
                await sweep.run(self._store(), self._notify_operator)
            except Exception:
                log.warning("[project_board] work-location sweep failed", exc_info=True)

        self._location_sweep_task = asyncio.create_task(run())

    async def _tick_phase(self, phase: str, step) -> tuple[str, object]:
        """Run one phase of a tick, isolated from the rest (#404) — ``(status, result)``,
        status ``ok``, ``failed`` or ``stalled``.

        A failure never escapes: a bad phase must not kill the loop. A BoardError (a `br`
        call that failed) is an understood outcome, so it is one WARNING naming the phase
        and the call, and the tick goes on. A ``BoardTimeout`` is ``stalled``: the store
        did not answer, and the caller skips the rest of the tick rather than queue more
        calls behind it. Anything else is a bug and keeps its traceback. Nothing is retried
        here: each phase already runs on its own cadence (the merge poll interval, the sweep
        interval, the next tick), and that cadence is the retry."""
        self._tick_phase_now = (phase, time.monotonic())  # what a claim stall names (#462)
        try:
            return "ok", await step()
        except store_mod.BoardTimeout as exc:
            log.warning(
                "[project_board] loop tick: %s stalled on the board store — the rest of this tick is skipped, "
                "and the next tick tries again: %s",
                phase,
                exc,
            )
            return "stalled", None
        except BoardError as exc:
            log.warning("[project_board] loop tick: %s failed, the rest of the tick continues: %s", phase, exc)
            host_friction.record(f"board loop phase failed on a board store error: {phase}", str(exc)[:500])
        except Exception as exc:  # noqa: BLE001 — a bad phase must never kill the loop
            log.exception("[project_board] loop tick: %s failed, the rest of the tick continues", phase)
            host_friction.record(
                f"board loop phase crashed: {phase} ({type(exc).__name__})",
                str(exc)[:500],
                severity="major",
            )
        finally:
            self._tick_phase_now = None
        return "failed", None

    # ── claim-stall health signal (#462) ──────────────────────────────────────────
    def _claim_stall_reason(self, now: float | None = None) -> str:
        """Why the board is idle while it should be claiming, or "" when it is not.

        Stalled means: ready cards (at the last snapshot read), a free drive slot, and no
        claim scan FINISHED for ``claim_stall_ticks`` ticks' worth of time. That is the
        shape of #462 — 32 ready cards, 0 in progress, four hours without a
        ``claim_decision`` — and nothing on the board said so. A scan that finished and
        claimed nothing (every card held, a WIP limit) is a decision, and is explained
        where it is made (``board_dispatch``, the held cards' own hints)."""
        if self._wake_settle_remaining:
            return ""
        if not self.claim_stall_ticks or not self.enabled or self._setup_paused or self._shutting_down:
            return ""
        ready = self._ready_count
        if not ready or len(self._drives) >= self.max_concurrent:
            return ""
        now = time.monotonic() if now is None else now
        since = self._last_claim_at if self._last_claim_at is not None else getattr(self, "_started_at", None)
        if since is None:
            return ""
        threshold = max(self.claim_stall_ticks * self.interval, 60.0)
        idle = now - since
        if idle < threshold:
            return ""
        where = self._tick_phase_now
        stuck = (
            f"the tick has been in its {where[0]} phase for {int(now - where[1])}s"
            if where
            else "the tick is not reaching its claim scan"
        )
        # A sweep in flight names its step (#794): "the health sweep phase" told nobody which
        # of its GitHub or store calls was the slow one. It replaces the phase when the tick
        # is waiting on the sweep (or on nothing it can name), and follows any other phase.
        step = getattr(self, "_sweep_step_now", None)
        if step:
            sweeping = f"the health sweep is in its {step[0]} step for {int(now - step[1])}s"
            stuck = sweeping if not where or where[0] == "health sweep" else f"{stuck}; {sweeping}"
        return (
            f"no claim decision for {int(idle)}s (> {self.claim_stall_ticks} ticks) with {ready} ready card(s) "
            f"and {len(self._drives)}/{self.max_concurrent} drive slot(s) in use — {stuck}"
        )

    def _check_claim_stall(self) -> None:
        """Publish the claim-stall signal on a CHANGE: one WARNING when it opens, one INFO
        when it clears, and the host setup-gap seam either way. Cheap (no I/O) — it runs at
        every tick's end and from the snapshot refresher, which keeps running while a tick
        is stuck (that is the case it exists for). Never raises."""
        try:
            reason = self._claim_stall_reason()
            if reason == self._claim_stall:
                return
            opened = bool(reason) and not self._claim_stall
            self._claim_stall = reason
            health.publish_claim_stall(reason)
            if opened:
                log.warning("[project_board] claim stall: %s", reason)
            elif not reason:
                log.info("[project_board] claim stall cleared — the claim scan is running again")
            self._gap_reporter.report_key(setup_check.CLAIM_STALL_KEY, health.claim_stall_hint() or None)
        except Exception:  # noqa: BLE001 — a health signal must never break the loop
            log.warning("[project_board] claim-stall check failed", exc_info=True)

    async def _spawn_ready(self) -> bool:
        """Claim Ready features up to the concurrency cap and spawn a drive for each,
        with two back-pressure gates: pause when too many PRs already await review
        (``max_pending_reviews``), and skip a candidate whose ``files_to_modify``
        overlap an in-flight build on paths protected by its project's
        ``claim_file_lock`` policy (unless labeled ``parallel-ok``). Returns True if it started at
        least one drive (so the runner stays hot). Async so every store read/claim
        rides ``asyncio.to_thread`` (#258) — the scan must not stall the event loop;
        the drives themselves are still spawned on the loop (``create_task``).

        Every tick that reaches the claim scan emits ONE parseable ``claim_decision``
        ``log.info`` (#124): the fid(s) selected this tick and, for each higher-priority
        ``ready_queue`` candidate passed over, the structured reason it was skipped
        (hot-file overlap with which in-flight fid, ``claim()`` returned None, not
        ready/blocked). That is the evidence to tell a lost claim race from the hot-file
        guard from a ``ready_queue`` mis-ordering when a lower-priority card claims ahead
        of a higher one — the payload is JSON, so a future observer parses it without
        grepping log levels."""
        if len(self._drives) >= self.max_concurrent:
            self._last_claim_decision = {
                "gate": "max_concurrent",
                "selected": [],
                "skipped": [],
                "parked": [],
                "running": len(self._drives),
                "max_concurrent": self.max_concurrent,
            }
            return False
        # Fail-closed gate preflight, per-project (#90): a project whose gate can't run on
        # clean base HOLDS its own ready work (surfaced on the board) rather than dispatch
        # coders that can never pass it — but a broken gate in project A must NOT hold
        # project B, so this holds only the failed projects and the claim loop below skips
        # their candidates while continuing to dispatch every runnable project.
        if any(isinstance(v, str) for v in self._preflight_state.values()):
            await asyncio.to_thread(self._hold_ready_for_preflight)
        store = self._store()
        # Review-queue WIP limit — don't claim new work while the review queue is full.
        # (list_features is only read when the limit is enabled, exactly as before; the
        # count is captured so the board_dispatch diagnostic can report it, #390.)
        if self.max_pending_reviews:
            pending_reviews = len(await asyncio.to_thread(store.list_features, state="in_review"))
            if pending_reviews >= self.max_pending_reviews:
                self._last_claim_decision = {
                    "gate": "max_pending_reviews",
                    "selected": [],
                    "skipped": [],
                    "parked": [],
                    "pending_reviews": pending_reviews,
                    "max_pending_reviews": self.max_pending_reviews,
                }
                return False
        spawned = False
        # file → the in-flight (or claimed-this-tick) fid that owns it, so a hot-file
        # skip can NAME the build it collides with, not just report "some overlap".
        file_owner: dict[tuple[str, str], str] = {}
        for owner_fid, owner_files in self._inflight_files.items():
            for key in owner_files:
                file_owner.setdefault(key, owner_fid)
        busy = set(file_owner)
        selected: list[str] = []
        overlaps: list[dict] = []  # advisory collisions, including allowed parallel work
        # {fid, reason, …} per passed-over candidate, priority order. Legacy unpullable-type
        # rows (#775) lead the list: they were never candidates, so they hold no queue position.
        skipped: list[dict] = []
        parked: list[str] = []  # #217: task beads claimed to in_progress without a slot (human-wait)
        ready = await asyncio.to_thread(store.ready_queue, relaxed=self.relaxed_gate)
        skipped.extend(
            {"fid": row["id"], "reason": "unpullable-type", "issue_type": row["issue_type"]}
            for row in getattr(store, "ready_queue_unpullable", ())
        )
        disk_probed: dict = {}  # checkout → this scan's free-space reading (#801)
        self._host_disk_scan_start()
        for candidate in ready:  # priority order, dep-unblocked
            if len(self._drives) >= self.max_concurrent:
                break  # remaining candidates are lower priority than what we already selected
            cid = candidate["id"]
            if await self._worktree_hold_current(store, candidate):
                skipped.append({"fid": cid, "reason": "worktree-hold"})
                continue
            if cid in self._inflight_files:
                # Already held in this process — a live drive, or an operator salvage mid-publish
                # (#427). A second claim would race it; it resolves on its own, so this is not
                # a livelock either.
                skipped.append({"fid": cid, "reason": "reserved"})
                continue
            if candidate.get("board_state") != "ready" or candidate.get("blocked"):
                # a blocked-flagged feature can carry the `ready` label too
                reason = "blocked" if candidate.get("blocked") else f"state={candidate.get('board_state')}"
                skipped.append({"fid": cid, "reason": reason})
                continue
            # Per-project preflight hold (#90): this candidate's project can't run its
            # gate on clean base — skip it (it was flag_blocked above), but keep scanning
            # so a sibling in a HEALTHY project still gets claimed this tick.
            pname = self._project_name(candidate)
            if pname in getattr(self, "_missing_repos", {}):
                skipped.append({"fid": cid, "reason": "missing-repo", "project": pname})
                continue
            if isinstance(self._preflight_state.get(pname), str):
                skipped.append({"fid": cid, "reason": "preflight-hold", "project": pname})
                continue
            # A project can become ready after preflight's snapshot (#542). Defer
            # unknown work to the next snapshot, without stopping healthy siblings.
            # Disabled preflight and no command retain their dispatch semantics.
            if self.preflight and self._preflight_state.get(pname) is not True and self._preflight_cmd_for(candidate):
                skipped.append({"fid": cid, "reason": "preflight-pending", "project": pname})
                continue
            # Host-disk hold (#801): the volume holding this card's checkout is nearly full
            # (or cards already failed on it for disk space). Claim nothing there — every
            # claim would fail at `worktree add` — and keep scanning: a card whose project
            # lives on another volume still goes.
            disk_skip = await self._host_disk_claim_skip(candidate, disk_probed)
            if disk_skip:
                skipped.append(disk_skip)
                continue
            # Publish gates (`waits_for`, gates.py): an external fact — a version on npm, a
            # GitHub release, a merged PR — the card needs before a coder can start. Checked
            # here, at the claim, so only a card that is otherwise claimable costs a read,
            # and through the shared per-spec cache (TTL + error backoff), so N cards on one
            # package ask the registry once. Unmet — or unanswerable — keeps it unclaimed.
            if candidate.get("waits_for"):
                if not await self._publish_gates_clear(store, candidate):
                    skipped.append(
                        {
                            "fid": cid,
                            "reason": WAITING_ON_PUBLISH,
                            "gates": list(candidate["waits_for"]),
                        }
                    )
                    continue
            # #217: task-type dispatch — a `task` bead ships a DELIVERABLE (a doc, a
            # decision, an artifact ref), not a diff, so it takes NO git worktree and
            # skips the hot-file guard below (with no worktree there is no file to
            # collide on). A sister-agent assignee — an ACP coder OR an A2A agent
            # (#304) — is driven via its native adapter (a real drive → counts toward
            # max_concurrent); a task assigned to the board's OWN agent (its coder name,
            # or the self/agent aliases) is driven first-party through HOST.invoke (#311,
            # also a real drive); a human/unassigned task is parked in_progress to await
            # async delivery (API/chat) and does NOT hold a slot.
            if candidate.get("issue_type") == LABEL_TASK:
                outcome = await self._dispatch_task(store, candidate)
                if outcome in ("acp", "a2a", "self", "swarm"):
                    selected.append(cid)
                    spawned = True
                elif outcome == "parked":
                    parked.append(cid)
                else:  # Preserve ownership diagnostics; all repeated skips remain bounded.
                    skipped.append({"fid": cid, "reason": "claim-race" if outcome == "race" else outcome})
                continue
            # #197: key by (project, path) — bare paths false-collide across projects
            # (every repo has PROTO.md); an unstamped card ("" project) behaves as before.
            files = {(pname, p) for p in (candidate.get("files_to_modify") or [])}
            overlap = files & busy
            if overlap:
                evidence = {
                    "fid": cid,
                    "overlaps": sorted({file_owner[k] for k in overlap}),
                    "files": sorted(path for _proj, path in overlap),
                }
                overlaps.append(evidence)
                policy = self._project_cfg(candidate)
                mode = policy.get("claim_file_lock", "hot_only")
                if mode not in ("hot_only", "all", "off"):
                    log.warning("[project_board] invalid claim_file_lock %r; using hot_only", mode)
                    mode = "hot_only"
                hot = store_mod.parse_glob_list(policy.get("hot_files"))
                locked = mode == "all" or (
                    mode == "hot_only"
                    and any(store_mod.path_matches_glob(path, glob) for _, path in overlap for glob in hot)
                )
                if locked and "parallel-ok" not in (candidate.get("labels") or []):
                    skipped.append({**evidence, "reason": "hot-file"})
                    continue
            if await self._worktree_hold_current(store, candidate):
                skipped.append({"fid": cid, "reason": "worktree-hold"})
                continue
            claimed = await asyncio.to_thread(store.claim, cid, assignee=self.coder_name)
            if claimed is None:
                skipped.append({"fid": cid, "reason": "claim-race"})  # raced / no longer ready
                continue
            self._inflight_files[claimed["id"]] = files
            for key in files:
                file_owner.setdefault(key, claimed["id"])
            task = asyncio.create_task(self._drive(claimed), name=f"pb-drive-{claimed['id']}")
            self._drives.add(task)
            _register_drive(claimed["id"], task)  # reachable by the cancel verbs (#211)
            task.add_done_callback(self._make_drive_done_cb(claimed["id"]))
            busy |= files
            selected.append(claimed["id"])
            spawned = True
        logged_skips = [s for s in skipped if s["reason"] != "worktree-hold"]
        if selected or logged_skips or parked:
            log.info(
                "[project_board] claim_decision %s",
                json.dumps(
                    {"parked": parked, "selected": selected, "skipped": logged_skips, "overlaps": overlaps},
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )
        # Record the claim scan for the on-demand dispatch diagnostic (board_dispatch, #390):
        # the same selected/skipped/parked the claim_decision line carries, read back by
        # dispatch_now so an empty board is distinguishable from a held/stalled one.
        self._last_claim_decision = {
            "gate": "scan",
            "overlaps": overlaps,
            "selected": list(selected),
            "skipped": list(skipped),
            "parked": list(parked),
            "running": len(self._drives),
            "max_concurrent": self.max_concurrent,
        }
        # #356: bound ready-queue skip livelocks — an indefinitely repeating skip enters
        # the blocked/escalation path rather than retrying forever.
        await self._bound_ready_skips(store, selected, parked, skipped)
        return spawned

    async def _publish_gates_clear(self, store, candidate: dict) -> bool:
        """True when every publish gate on ``candidate`` holds. Logs the transition both
        ways ONCE per card (held → the what; cleared → a comment on the card too), never
        per tick. Never raises: gates.evaluate fails closed on its own."""
        fid = candidate["id"]
        waiting = getattr(self, "_gate_waiting", None)
        if waiting is None:
            waiting = self._gate_waiting = set()

        def _resolve(card_id):
            try:
                return store.get_feature(card_id)
            except Exception:  # noqa: BLE001 — unreadable = not found = unmet, never a crash
                return None

        try:
            results = await asyncio.to_thread(
                publish_gates.evaluate, candidate["waits_for"], token=self._npm_token(), resolve_card=_resolve
            )
        except Exception as exc:  # noqa: BLE001 — belt: a gate bug holds ONE card, never the scan
            log.warning("[project_board] %s publish-gate evaluation crashed — held: %s", fid, exc, exc_info=True)
            return False
        sentence = publish_gates.unmet_sentence(results)
        if sentence:
            if fid not in waiting:
                waiting.add(fid)
                getattr(self, "_gate_cleared", set()).discard(fid)
                log.info("[project_board] %s held out of the claim — %s", fid, sentence)
            return False
        met = "; ".join(r["detail"] for r in results)
        cleared = getattr(self, "_gate_cleared", None)
        if cleared is None:
            cleared = self._gate_cleared = set()
        if fid not in cleared:  # once per card per process, not once per tick
            cleared.add(fid)
            log.info("[project_board] %s publish gates cleared (%s) — claimable", fid, met)
        if fid in waiting:
            waiting.discard(fid)
            try:
                await asyncio.to_thread(store.comment, fid, f"publish gates cleared: {met}")
            except Exception:  # noqa: BLE001 — bookkeeping must never kill the scan
                log.warning("[project_board] %s gates-cleared comment failed", fid, exc_info=True)
        return True

    def _ready_skip_max(self) -> int:
        """The consecutive-skip threshold before a livelocked ready card is flagged
        blocked (#356) — the `ready_skip_max` cfg key, floored at 2 so a single/transient
        claim race can NEVER be terminal (r5). A malformed value falls back to the
        default. Read live (not cached at construction) so an operator can retune it
        without a restart, like the other cfg-read knobs."""
        try:
            n = int(self.cfg.get("ready_skip_max", _READY_SKIP_MAX_DEFAULT))
        except (TypeError, ValueError):
            n = _READY_SKIP_MAX_DEFAULT
        return max(2, n)

    async def _bound_ready_skips(self, store, selected: list, parked: list, skipped: list) -> None:
        """Bound ready-queue skip livelocks (#356).

        Track CONSECUTIVE identical skip outcomes per ``(fid, reason)``; after
        ``_ready_skip_max`` repeats of the same UNRESOLVED reason
        (``_is_livelock_skip_reason`` — a lost claim race, a stuck dispatch target, or any
        future genuinely-stuck reason, but NOT a hot-file wait an in-flight build is
        actively resolving), flag the card blocked with actionable evidence so the
        existing blocked sweep / operator-notification machinery surfaces the
        otherwise-invisible ready-but-unclaimable state.

        The counter RESETS on any sign of progress, so a single/transient claim race never
        blocks prematurely: a successful claim (drive started) or park (task reached
        in_progress), a CHANGED skip reason (a fresh window), or the card LEAVING the ready
        queue entirely (claimed elsewhere, become dependency-blocked, or closed — it is no
        longer a candidate this tick, so its counter is dropped). Best-effort: a bookkeeping
        failure never kills the tick."""
        counters = getattr(self, "_ready_skips", None)
        if counters is None:
            counters = self._ready_skips = {}
        threshold = self._ready_skip_max()
        # A card claimed (drive started) or parked (task reached in_progress) made
        # progress — its skip window is over.
        seen: set[str] = set(selected) | set(parked)
        for fid in list(seen):
            counters.pop(fid, None)
        for item in skipped:
            fid = item.get("fid")
            if not fid:
                continue
            reason = str(item.get("reason") or "")
            seen.add(fid)
            prev = counters.get(fid)
            # Same reason as last tick → advance the streak; a changed reason (or a first
            # sighting) opens a fresh window — a reason change is itself progress (r5).
            count = prev[1] + 1 if (prev and prev[0] == reason) else 1
            counters[fid] = (reason, count)
            if count >= threshold and _is_livelock_skip_reason(reason):
                counters.pop(fid, None)  # now blocked → leaves the ready lane; stop counting it
                evidence = (
                    f"ready-queue livelock: skipped {count} consecutive ticks as {reason!r} and never "
                    "claimed — a ready card the puller cannot dispatch (a stuck dispatch target, or a "
                    "claim race that will not clear). Flagged blocked for operator triage (#356)."
                )
                log.warning(
                    "[project_board] %s ready-queue livelock — flagging blocked after %d consecutive %r skips",
                    fid,
                    count,
                    reason,
                )
                try:
                    # category=terminal → the blocked sweep escalates to the operator
                    # (not a self-healing class), making the stall visible (r6).
                    await asyncio.to_thread(self._flag_blocked, store, fid, evidence, category="terminal")
                except Exception:  # noqa: BLE001 — bookkeeping must never kill the tick
                    log.warning("[project_board] %s ready-queue livelock flag_blocked failed", fid, exc_info=True)
        # Any card tracked from a prior tick but NOT seen this tick left the ready queue
        # (claimed elsewhere, dependency-blocked, or closed) — progress → drop its counter.
        for fid in list(counters):
            if fid not in seen:
                counters.pop(fid, None)

    # ── on-demand queue dispatch (board_dispatch, #390) ───────────────────────────
    def _claim_guard(self):
        """The ``asyncio.Lock`` serializing the ready-queue claim scan. The periodic tick
        and the on-demand ``dispatch_now`` both hold it around ``_spawn_ready``, so an
        interactive dispatch can never race the tick into over-claiming past
        ``max_concurrent`` or double-dispatching a card (r3/r4). Lazily created — no
        BoardLoop ``__init__`` change — so it binds to whichever running event loop first
        drives a scan (the one the surface and the tools share)."""
        lock = getattr(self, "_claim_lock", None)
        if lock is None:
            lock = self._claim_lock = asyncio.Lock()
        return lock

    def _loop_enabled_in_live_config(self) -> bool | None:
        """``project_board.loop_enabled`` as CONFIGURED right now, or ``None`` when it
        can't be read (no host — tests, CLI). The loop captured its own value at start
        (``core.py``: ``self.enabled``) and ``loop_enabled`` is restart-only, so after an
        operator enables it the two legitimately disagree until the member restarts."""
        try:
            from graph.sdk import config as host_config

            # `plugin_cfg` is the host's WHOLE plugin_config map; `section` (this repo's
            # word for the board's own config) is what comes out of it. Naming the map
            # `section` reads as "the board section", which is also how the docs gate
            # parses it — it flagged `project_board` as an undocumented config key.
            plugin_cfg = getattr(host_config(), "plugin_config", None) or {}
            section = plugin_cfg["project_board"] if isinstance(plugin_cfg, dict) else None
            if not isinstance(section, dict) or "loop_enabled" not in section:
                return None
            return bool(section.get("loop_enabled"))
        except Exception:  # noqa: BLE001 — no host: fall back to the plain disabled copy
            return None

    def _dispatch_disabled_record(self) -> dict:
        """The decision record for a DISABLED loop — no scan, no claim (r4). A disabled
        loop is still registered (``start`` publishes it before the enabled gate), so the
        diagnostic can report the disabled state rather than a silent no-op.

        Distinguishes "off in config" from "on, pending a restart" (#410). ``loop_enabled``
        is restart-only, so an operator who just enabled it sees a setting reading `true`
        and, previously, a tool insisting it was `false` and telling them to go set it —
        the one thing they had already done. Report the runtime value as what it is."""
        configured = self._loop_enabled_in_live_config()
        if configured:
            detail = (
                "the board loop is enabled in config but this member started before that "
                f"changed — {setup_check.RESTART_NOTE}. No card is dispatched until then"
            )
        else:
            detail = (
                "the board loop is disabled (project_board.loop_enabled=false) — no card is "
                "dispatched until it is enabled in Settings ▸ Project Board"
            )
        return {
            "dispatched": [],
            "outcome": "loop-disabled",
            "detail": detail,
            "restart_pending": bool(configured),
            "running": len(self._drives),
            "max_concurrent": self.max_concurrent,
            "skipped": [],
            "parked": [],
            "held": {},
        }

    def _dispatch_error_record(self, stage: str, exc: Exception, dispatched=None) -> dict:
        """The decision record for an UNEXPECTED crash in an on-demand dispatch stage (the
        fail-closed preflight or the claim scan raised — not a gate verdict, which never
        raises). A crashed diagnostic is a result, never an exception into the agent loop.
        If the claim scan had already started drive(s) before it raised, their feature ids
        are carried in ``dispatched`` so a partial-then-crashed pass is reported rather than
        silently lost (the claim is real; the caller must still see it)."""
        dispatched = sorted(dispatched or [])
        detail = f"the {stage} errored: {type(exc).__name__}: {exc}"
        if dispatched:
            detail = f"dispatched {', '.join(dispatched)} before " + detail
        return {
            "dispatched": dispatched,
            "outcome": "error",
            "detail": detail,
            "running": len(self._drives),
            "max_concurrent": self.max_concurrent,
            "skipped": [],
            "parked": [],
            "held": {},
        }

    def _drive_fids(self, tasks) -> list:
        """Feature ids for the given drive tasks, recovered from their ``pb-*-<fid>`` task
        names (``pb-drive-`` coding drives, ``pb-task-`` sister-agent tasks, ``pb-self-``
        first-party tasks). ``self._drives`` holds asyncio Tasks, not ids, so a task-set
        diff has to be mapped back through the stable drive-name prefixes to report which
        cards an on-demand scan had already dispatched when it raised mid-pass."""
        prefixes = ("pb-drive-", "pb-task-", "pb-self-")
        fids = []
        for t in tasks:
            name = t.get_name() if hasattr(t, "get_name") else ""
            for prefix in prefixes:
                if name.startswith(prefix):
                    fids.append(name[len(prefix) :])
                    break
        return sorted(fids)

    async def dispatch_now(self) -> dict:
        """Evaluate the ready queue right now instead of waiting for the next interval —
        the observable entry point behind the ``board_dispatch`` tool (#390).

        This is NOT a second scheduler: it runs the very ``_spawn_ready`` a periodic tick
        runs, under the same claim lock, and bypasses nothing — ``loop_enabled``, the
        per-project preflight hold, ``max_concurrent``, the review-WIP limit and the
        hot-file guard all apply exactly as in a tick. In particular it runs the SAME
        fail-closed ``_maybe_preflight`` a tick runs immediately before its claim scan
        (``_run``): without it an interactive kick could claim work past a newly required
        or freshly failing per-project gate that the next tick would have held. So a
        repeated or concurrent call can never double-claim or over-dispatch an in-flight
        feature: a card the tick already claimed is gone from the ready queue, and a full
        slot / WIP ceiling / preflight hold holds the scan (r3/r4).

        Returns a decision record — ``{dispatched, outcome, detail, running,
        max_concurrent, skipped, parked, held}`` — whose ``outcome`` tells the principal
        cases apart: ``dispatched`` (with the claimed feature id[s] in ``dispatched``),
        ``empty-queue`` (nothing is claimable AND nothing is held), ``held`` (nothing is
        claimable, but cards are held — see ``held``, #406), ``at-capacity``,
        ``review-wip-limit``, ``all-candidates-held`` (every ready card was
        blocked/held/hot-file-deferred or lost a claim race — see ``skipped``), ``parked``
        (a task claimed to in_progress awaiting async delivery),
        ``loop-disabled``, or ``error`` (a dispatch stage — the preflight or the claim scan
        — raised unexpectedly; it is captured as a record, never re-raised into the agent
        loop, and any drive already started before the crash is still named in
        ``dispatched``)."""
        if not self.enabled:
            return self._dispatch_disabled_record()
        repo_status = await asyncio.to_thread(setup_check._repo_check, self.cfg, os.path.isdir)
        self._report_missing_repos(repo_status)
        if repo_status.get("missing_projects") and not repo_status["ok"]:
            return self._dispatch_error_record("repository setup", BoardError(repo_status["hint"]))
        # Fail-closed preflight FIRST, exactly as the periodic tick does before its claim
        # scan (`_run`): a newly-required or freshly-failing per-project gate must hold this
        # on-demand dispatch too, or an interactive kick could claim work the next tick
        # would have held. Run it OUTSIDE the claim lock — same as the tick — since it
        # smokes a gate subprocess and must not serialize the claim scan.
        try:
            await self._maybe_preflight()
        except Exception as exc:  # noqa: BLE001 — a preflight crash is a diagnostic result, not a crash
            log.warning("[project_board] board_dispatch: preflight evaluation failed", exc_info=True)
            return self._dispatch_error_record("preflight evaluation", exc)
        async with self._claim_guard():
            if self._wake_settle_remaining:
                return {
                    "dispatched": [],
                    "outcome": "settling-after-wake",
                    "detail": "New work is held while the machine settles after waking from sleep.",
                    "running": len(self._drives),
                    "max_concurrent": self.max_concurrent,
                    "skipped": [],
                    "parked": [],
                    "held": {},
                }
            drives_before = set(getattr(self, "_drives", ()) or ())  # drive-task snapshot
            try:
                await self._spawn_ready()
            except Exception as exc:  # noqa: BLE001 — a failed scan is a diagnostic result, not a crash
                log.warning("[project_board] board_dispatch: ready-queue evaluation failed", exc_info=True)
                # `_spawn_ready` writes `_last_claim_decision` only on a clean pass, so a
                # mid-scan crash loses it — recover the feature ids of any drive it DID
                # start from the drive-task set diff, so a partial-then-crashed pass still
                # reports what it dispatched rather than swallowing it (r1/r3).
                started = self._drive_fids(set(getattr(self, "_drives", ()) or ()) - drives_before)
                return self._dispatch_error_record("ready-queue evaluation", exc, dispatched=started)
            self._last_claim_at = time.monotonic()
            decision = dict(getattr(self, "_last_claim_decision", None) or {})
        record = self._dispatch_decision_record(decision)
        if record["outcome"] == "review-wip-limit":
            from ..store import read_review_queue

            queue = await asyncio.to_thread(read_review_queue)
            if queue:
                evidence = {k: queue[k] for k in ("depth", "gateway_degraded") if queue.get(k) is not None}
                record.update(evidence)
                if evidence:
                    record["detail"] += "; " + ", ".join(f"{k}={v}" for k, v in evidence.items())
        if record["outcome"] in ("empty-queue", "all-candidates-held"):
            await self._explain_held(record)
        return record

    async def _explain_held(self, record: dict) -> None:
        """Nothing was claimable — say what IS on the board and what moves it (#406).

        A bare ``empty-queue`` told the PM the board was idle while a ready card waited on
        an open dependency and a backlog card sat stranded with every dependency closed.
        When anything is held, the outcome becomes ``held``, ``detail`` names each reason
        with its count and first ids, and ``held`` carries the same breakdown with the step
        that moves each (``_held_summary``). ``all-candidates-held`` keeps its outcome, since
        its ``skipped`` already explains the ready candidates, and gains the board-wide breakdown.

        One fresh board read, on the no-dispatch path only. Best-effort: if the read fails,
        the record is returned exactly as the scan produced it — the explanation is extra,
        and must never turn a diagnostic into an error."""
        try:
            feats = await asyncio.to_thread(self._store().list_features)
        except Exception:  # noqa: BLE001 — never fail the diagnostic over its explanation
            log.warning(
                "[project_board] board_dispatch: could not read the board to explain what is held", exc_info=True
            )
            return
        held = _held_summary(feats)
        record["held"] = held
        if not held:
            return  # genuinely nothing waiting — a bare empty queue is the honest answer
        preflight = held.get(f"blocked:{PREFLIGHT_HOLD_CLASS}")
        if preflight is not None:
            # What each held project's gate printed (redacted): the step that failed and
            # the output's tail, so the agent can say what broke without a shell.
            failures = health.preflight_snapshot()["failures"]
            names = {self._project_name(f) for f in feats if f.get("blocked_class") == PREFLIGHT_HOLD_CLASS}
            shown = {n: failures[n] for n in sorted(names) if n in failures}
            if shown:
                preflight["preflight_failures"] = shown
        total = sum(group["count"] for group in held.values())
        if record["outcome"] == "empty-queue":
            record["outcome"] = "held"
            record["detail"] = f"nothing is claimable, but {total} card(s) are held: {_held_sentence(held)}"
        else:
            record["detail"] += f". Held across the board: {_held_sentence(held)}"

    def _dispatch_decision_record(self, decision: dict) -> dict:
        """Turn a ``_spawn_ready`` scan decision into the human-readable dispatch record.
        Pure over ``decision`` (+ the current knobs) so the outcome mapping is testable on
        its own and the tick's claim path stays untouched."""
        gate = decision.get("gate")
        selected = list(decision.get("selected") or [])
        skipped = list(decision.get("skipped") or [])
        parked = list(decision.get("parked") or [])
        running = decision.get("running", len(self._drives))
        if gate == "max_concurrent":
            outcome = "at-capacity"
            detail = (
                f"concurrency limit reached: {running}/{self.max_concurrent} drives already in flight — "
                "no new card is claimed until a slot frees (max_concurrent)"
            )
        elif gate == "max_pending_reviews":
            pending = decision.get("pending_reviews")
            outcome = "review-wip-limit"
            detail = (
                f"review WIP limit reached: {pending}/{self.max_pending_reviews} PRs already await review — "
                "the loop pauses new claims until the review queue drains (max_pending_reviews)"
            )
        elif selected:
            outcome = "dispatched"
            detail = f"dispatched {', '.join(selected)} — the loop claimed it and a drive is now running"
        elif not skipped and not parked:
            outcome = "empty-queue"
            detail = "the ready queue is empty — no card is ready to dispatch"
        elif parked and not skipped:
            outcome = "parked"
            detail = (
                f"claimed {', '.join(parked)} to in_progress awaiting async delivery — no coding drive was "
                "started and no concurrency slot is held"
            )
        else:
            reasons = sorted({str(s.get("reason") or "") for s in skipped if s.get("reason")})
            outcome = "all-candidates-held"
            detail = (
                "every ready candidate was passed over ("
                + (", ".join(reasons) or "no runnable candidate")
                + ") — blocked/held cards, a per-project preflight hold, a hot-file wait, or a lost claim "
                "race; nothing could be dispatched this pass"
            )
        return {
            "dispatched": selected,
            "outcome": outcome,
            "detail": detail,
            "running": running,
            "max_concurrent": self.max_concurrent,
            "skipped": skipped,
            "parked": parked,
            "held": {},
        }

    def _make_drive_done_cb(self, fid: str):
        """A drive task's done-callback: drop it from the running set and release the
        files it held (so a deferred file-conflicting candidate can be claimed next)."""

        def _cb(task: asyncio.Task):
            self._drives.discard(task)
            self._inflight_files.pop(fid, None)
            _unregister_drive(fid, task)
            self._cancel_done.discard(fid)  # a later drive of the same card gets its own cancel edge
            # #258: drop any write-back futures a failed dispatch left un-awaited —
            # the executor still runs them (fire-and-forget); only the parking is freed.
            self._bg_records.pop(fid, None)

        return _cb

    # ── task-type dispatch (#217) ─────────────────────────────────────────────
    async def _dispatch_task(self, store, candidate: dict) -> str:
        """Claim + dispatch a ``task`` bead, branching on its assignee. Returns:

        - ``"swarm"`` — a local swarm takes one normal task drive slot.
        - ``"acp"`` / ``"a2a"`` — the assignee resolves to a sister-agent delegate of
          that type (ACP coder or A2A agent, #304) → claimed and a ``_drive_task`` was
          spawned (into ``self._drives``, so it counts toward ``max_concurrent`` exactly
          like a coding drive). The caller treats both alike: a drive was started.
        - ``"self"`` — the assignee is the board's OWN agent (#311) → a first-party
          ``_drive_self_task`` was spawned through ``HOST.invoke`` (also into
          ``self._drives`` → counts toward ``max_concurrent``). Caller: a drive started.
        - ``"parked"`` — a human/unassigned task, or a name that resolves to NEITHER
          type (or a self task with no host seam / one already in flight) → claimed to
          ``in_progress`` and left there to await async delivery (API/chat). No drive,
          no slot held.
        - ``"race"`` — the atomic claim was lost (someone else took it); still ready.
        - ``"claim-ownership-rejected"`` — unchanged ownership was rejected by br; inspect the claim diagnostic.

        A task assigned to THIS board's OWN agent (its coder name, or the reserved
        ``self``/``agent`` aliases) is NOT a sister-agent dispatch — it is first-party
        work the host does itself through ``HOST.invoke`` (#311). That is detected BEFORE
        delegate resolution and delegated to ``_dispatch_self``, which can also return
        ``"self"`` (a first-party drive spawned). Execution tasks are the exception (#654):
        a self/unassigned EXECUTION card uses the project's opening coder rung and scratch
        directory, because it needs a shell. A #378 decompose task is NOT — it is also
        self-assigned and its spec embeds the oversized card's commands, but its job is to
        call the board's own feature tools over the first-party path (which an ACP coder
        cannot do), so it stays self whatever the copied text names (``is_decompose_task``).

        The assignee is read from the CANDIDATE (the pre-claim projection) and passed
        as the expected claim owner, separately from the resolved execution destination.
        Routing must not turn an alias into a different owner for the guarded claim."""
        cid = candidate["id"]
        if await self._worktree_hold_current(store, candidate):
            return "worktree-hold"
        assignee = str(candidate.get("assignee") or "").strip()
        self_or_none = (not assignee) or self._is_self_assignee(assignee)
        route_to_coder = self_or_none and is_execution_task(candidate) and not store_mod.is_decompose_task(candidate)
        if route_to_coder:
            coder, delegate = await self._execution_task_coder(candidate)
            if delegate is not None:
                assignee = coder
                log.info("[project_board] execution task %s → %s (not self)", cid, coder)
            else:
                log.info(
                    "[project_board] execution task %s parked — no coder resolves under the project's routing policy",
                    cid,
                )
        elif self._is_self_assignee(assignee):
            return await self._dispatch_self(store, candidate, assignee)
        else:
            delegate = self._resolve_task_delegate(assignee)
        # #356: claim_task, NOT claim — a task's assignee is its DISPATCH TARGET, so the
        # transition to in_progress must PRESERVE it (`br --claim` would reassign to the
        # actor and refuse the already-assigned bead, the livelock this fixes).
        try:
            claim_options = (
                {"expected_assignee": str(candidate.get("assignee") or "").strip()} if route_to_coder else {}
            )
            claimed = await asyncio.to_thread(store.claim_task, cid, assignee=assignee, **claim_options)
        except store_mod.TaskClaimOwnershipError as exc:
            log.warning("[project_board] %s", exc)
            return "claim-ownership-rejected"
        if claimed is None:
            return "race"
        if delegate is None:
            # Human assignee, none, or a name that resolves to NEITHER an ACP coder nor
            # an A2A sister agent: nothing to dispatch. The task is now in_progress; its
            # deliverable arrives out-of-band (record_delivery via the API/chat). The
            # loop moves on and this parked card holds no slot.
            log.info(
                "[project_board] %s task parked in_progress — awaiting %s delivery (assignee=%s)",
                cid,
                "human" if assignee else "unassigned",
                assignee or "<none>",
            )
            if route_to_coder:
                why = (
                    "task parked: this execution task needs a coder, but no coder is available under "
                    "the project's routing policy, so nothing was dispatched. It waits in progress until "
                    "someone delivers it or a coder is configured."
                )
            elif assignee:
                why = (
                    f"task parked: assigned to {assignee}, which is not this board's own agent or a coder "
                    f"or agent the board can dispatch, so nothing was started. It waits in progress for "
                    f"{assignee} to deliver the result."
                )
            else:
                why = (
                    "task parked: it has no assignee, so nothing was dispatched. It waits in progress for "
                    "someone to deliver the result; assign it to an agent to have the board start it."
                )
            await self._note_task_park(store, cid, why)
            return "parked"
        # A sister-agent assignee (ACP coder OR A2A agent, #304) → drive it via its
        # native adapter. No worktree, so it owns no files (empty set: present so the
        # done-callback's pop and the sweep's live-drive check both see it, but colliding
        # with nothing in the hot-file guard).
        self._park_noted.pop(cid, None)  # a dispatch ends any earlier park (#750)
        self._inflight_files[cid] = set()
        task = asyncio.create_task(self._drive_task(claimed, delegate), name=f"pb-task-{cid}")
        self._drives.add(task)
        _register_drive(cid, task)  # reachable by the cancel verbs (#211)
        task.add_done_callback(self._make_drive_done_cb(cid))
        return str(getattr(delegate, "type", "") or "acp")

    async def _execution_task_coder(self, feature: dict):
        """Select the opening coder rung using the coding drive's routing helpers."""
        coders = self._coders_for(feature)
        exclusive = self._exclusive_for(feature)
        tiers = store_mod.TIER_LADDER if self.escalation_on else [""]
        for tier in tiers:
            siblings = dispatch_rung(
                coders, tier, escalation_on=self.escalation_on, exclusive=exclusive, base_coder=self.coder_name
            )
            siblings = self._live_rung(tier, siblings, coders, exclusive=exclusive)
            siblings = [name for name in siblings if self._resolve_delegate(name, "acp") is not None]
            if not siblings:
                continue
            headroom_on = self._headroom_on_for(feature)
            prefer_at = self._prefer_sibling_at_for(feature) if headroom_on else None
            usage = await asyncio.to_thread(self._rung_usage, siblings, on=headroom_on)
            sib = _next_rung_cursor()
            if headroom_on:
                sib = prefer_headroom_sibling(siblings, sib, set(), usage, prefer_at=prefer_at)
            else:
                sib = prefer_live_sibling(siblings, sib, set())
            policy = self._usage_policy_for(feature)
            if policy:
                usage = await asyncio.to_thread(self._policy_usage, siblings, policy, dict(usage))
                sib, _reason = apply_usage_policy(siblings, sib, tier, usage, policy, prefer_at=prefer_at)
            name = siblings[sib % len(siblings)]
            return name, self._resolve_delegate(name, "acp")
        return "", None

    def _is_self_assignee(self, assignee: str) -> bool:
        """True when a task's assignee names THIS board's own agent — the reserved
        ``self``/``agent`` aliases, the host agent's own name from the loop process's
        ``AGENT_NAME`` environment variable (#750), or the board's configured ``coder``
        name (#311). Such
        a task is dispatched through ``HOST.invoke`` (first-party), NOT a sister-agent
        delegate. Case-insensitive; an empty assignee (human/unassigned) is never self,
        and the aliases resolve even when no ``coder`` name is configured."""
        a = assignee.strip().lower()
        if not a:
            return False
        if a in self._SELF_ASSIGNEE_ALIASES:
            return True
        # #750: the host agent's own name (``AGENT_NAME`` in the loop's environment) —
        # read per call, so it matches the process the loop runs in, not a boot snapshot.
        host_name = str(os.environ.get(self._SELF_AGENT_NAME_ENV) or "").strip().lower()
        if host_name and a == host_name:
            return True
        return bool(self.coder_name) and a == self.coder_name.strip().lower()

    async def _note_task_park(self, store, cid: str, text: str) -> None:
        """Say on the card, in plain words, why a task parked and who must deliver it
        (#750). One comment per park reason: the same reason again (a self task the sweep
        requeued while another self run is still going) adds nothing. Best-effort — a
        failed write is logged and never undoes the park."""
        if self._park_noted.get(cid) == text:
            return
        try:
            await asyncio.to_thread(store.comment, cid, text)
        except Exception:  # noqa: BLE001 — the trail is best-effort; the park stands
            log.warning("[project_board] %s park comment failed", cid, exc_info=True)
            return
        self._park_noted[cid] = text

    async def _dispatch_self(self, store, candidate: dict, assignee: str) -> str:
        """Dispatch a task assigned to the board's OWN agent through ``HOST.invoke`` (#311)
        — the first-party sibling of ``_dispatch_task``'s sister-agent path. The board is
        the assignee: rather than shell out to a delegate, it drives its own ``invoke``
        seam with the task prompt + a stable per-card session id and records the reply via
        the SAME ``record_delivery`` lifecycle (→ in_review for independent board_verify).
        Returns like ``_dispatch_task``:

        - ``"self"`` — a first-party drive was spawned (into ``self._drives`` → counts
          toward ``max_concurrent``, exactly like an ACP/A2A task drive).
        - ``"parked"`` — the host predates the ``invoke`` seam (r2), OR a self-dispatch is
          already in flight for this board (r3): claimed to ``in_progress`` and left, no
          drive, no slot. Preserves the existing park behaviour when self work can't run.
        - ``"race"`` — the atomic claim was lost.

        Only ONE self-dispatch runs per board at a time (``self._self_inflight``): a second
        self-assigned task parks rather than invoking the host recursively/concurrently."""
        cid = candidate["id"]
        invoke = coder_seam.resolve_self_invoke()
        # r2: a host with no HOST.invoke seam (older host / host-free env) parks with the
        # existing log line. r3: a self-dispatch already in flight → park the second
        # rather than recurse. Both claim to in_progress and hold no slot, exactly like a
        # human/unassigned park.
        # r3b: `_self_inflight` is cleared by the drive's done-callback, which fires as soon
        # as the drive is CANCELLED — while an uncancellable worker thread may still be
        # executing on the host. `host_invoke_busy()` is owned by that thread, so it stays
        # true until the call really returns and the second task parks instead of racing it.
        if invoke is None or self._self_inflight or coder_seam.host_invoke_busy():
            # #356: claim_task preserves the self dispatch target (`self`/`agent`/the
            # board's own name) — `--claim` would rewrite it to the actor and refuse it.
            claimed = await asyncio.to_thread(store.claim_task, cid, assignee=assignee)
            if claimed is None:
                return "race"
            why = "no HOST.invoke seam" if invoke is None else "a self-dispatch is already in flight"
            log.info(
                "[project_board] %s self task parked in_progress — awaiting agent delivery (%s)",
                cid,
                why,
            )
            if invoke is None:
                note = (
                    f"task parked: assigned to the board's own agent ({assignee}), but this host gives the "
                    f"board no way to wake it, so nothing was started. It waits in progress for {assignee} "
                    "to deliver the result."
                )
            else:
                note = (
                    f"task parked: assigned to the board's own agent ({assignee}), which is already working "
                    "on another board task. It waits until that run ends; the health sweep then returns it "
                    f"to ready and the board wakes {assignee} for it."
                )
            await self._note_task_park(store, cid, note)
            return "parked"
        # #356: claim_task preserves the self dispatch target on the transition to
        # in_progress (see the park branch above) — never `--claim`.
        claimed = await asyncio.to_thread(store.claim_task, cid, assignee=assignee)
        if claimed is None:
            return "race"
        # Raise the one-in-flight guard BEFORE the drive is spawned, and clear it from the
        # drive's done-callback (``_make_self_done_cb``) — which asyncio runs for EVERY
        # terminal state, including a cancel before the coroutine ever starts — so the
        # guard can never leak. A self-drive owns no worktree/files (empty set, like the
        # sister-agent task path) but IS a real drive counting toward max_concurrent.
        self._self_inflight = True
        self._park_noted.pop(cid, None)  # a dispatch ends any earlier park (#750)
        self._inflight_files[cid] = set()
        session_id = f"board-self-{cid}"  # stable per card
        task = asyncio.create_task(self._drive_self_task(claimed, invoke, session_id), name=f"pb-self-{cid}")
        self._drives.add(task)
        _register_drive(cid, task)  # reachable by the cancel verbs (#211)
        task.add_done_callback(self._make_self_done_cb(cid))
        return "self"

    def _make_self_done_cb(self, fid: str):
        """Done-callback for a self-dispatch drive (#311): clear the one-in-flight guard —
        so the next self-assigned task can dispatch — on TOP of the standard drive cleanup.
        Runs for every terminal state asyncio can reach (success, failure, or a cancel
        even before the coroutine starts), so ``_self_inflight`` can never leak."""
        base = self._make_drive_done_cb(fid)

        def _cb(task: asyncio.Task):
            self._self_inflight = False
            base(task)

        return _cb

    async def _drive_self_task(self, feature: dict, invoke, session_id: str) -> None:
        """Drive a task assigned to the board's OWN agent through ``HOST.invoke`` (#311) —
        the first-party sibling of ``_drive_task``. No worktree, no git, no PR: build the
        same deliverable prompt, drive ``coder_seam.dispatch_self`` (bounded by
        ``coder_timeout_s``), then record the reply as the deliverable (``record_delivery``
        → in_review, where the board's independent ``board_verify`` closes it). A dispatch
        failure/timeout is classified and blocks the card EXACTLY like the sister-agent
        task path (r5) — a self task has no model ladder to climb (the assignee is the
        host itself), so the capability-escalation edge collapses to a terminal block."""
        store = self._store()
        fid = feature["id"]
        if await self._worktree_hold_current(store, feature):
            return
        prompt = self._build_task_prompt(feature) + work_location_capture.reporting_instructions()
        try:
            reply = await coder_seam.dispatch_self(invoke, prompt, session_id, timeout=self._coder_timeout_for(feature))
        except asyncio.CancelledError:
            raise  # operator cancel / shutdown owns the edge — never a block
        except (worktree.WorktreeError, worktree.CoderTimeout) as exc:
            if self._shutting_down:
                log.info("[project_board] %s self task dispatch aborted by shutdown — no block", fid)
                return
            if isinstance(exc, worktree.CoderTimeout):
                await self._raise_coder_timeout_once(store, feature)  # #753: a longer run next time
            await self._task_dispatch_failed(store, fid, "self task", f"{classify(str(exc)).category}: {exc}")
            return
        except Exception as exc:  # noqa: BLE001 — unexpected; block, don't crash the loop
            log.exception("[project_board] %s self task dispatch unexpected failure", fid)
            await self._task_dispatch_failed(store, fid, "self task", f"unexpected: {type(exc).__name__}: {exc}")
            return
        await self._record_task_reply(store, fid, reply, "self task")

    async def _drive_task(self, feature: dict, delegate) -> None:
        """Drive a ``task`` bead with a sister-agent assignee — an ACP coder OR an A2A
        agent (#217/#304) — the task sibling of ``_drive``. No git, no PR: dispatch the
        spec + acceptance criteria to the assignee delegate over its native adapter
        (``coder_seam.dispatch_task`` picks acp/a2a by the delegate's type), then record
        the reply as the deliverable (``record_delivery`` → in_review, where a human or
        auto-verify closes it). A dispatch failure/timeout is classified like a coder
        failure and blocks the card for triage — a task has no model ladder to climb (the
        assignee is fixed), so the capability-escalation edge collapses to the coder path's
        terminal block.

        An ACP assignee is handed a scratch workdir (#654) — a worktree of the card's
        project at its base branch, or a bare temp dir when the card has no resolvable
        project repo — so it has a checkout to run in. That tree NEVER commits, pushes or
        opens a PR: the deliverable stays the reply. A worktree is reaped on the task's
        terminal edges (cancel / verify approve, by the ``feat-<id>`` naming); a temp dir is
        removed in the ``finally`` below."""
        store = self._store()
        fid = feature["id"]
        if await self._worktree_hold_current(store, feature):
            return
        coder_seam.note_card(fid, feature.get("title"))  # what its run is for, on the host's ledger
        cwd, tmp_dir = await self._task_workdir(feature, delegate)
        # Pass ``cwd`` only when a scratch dir was cut, so an A2A task / an unscoped double
        # reaches ``dispatch_task`` with the exact pre-#654 argument list (no ``cwd`` kwarg).
        kw: dict = {"timeout": self._coder_timeout_for(feature)}
        if cwd is not None:
            kw["cwd"] = cwd
            kw["env_passthrough"] = self.env_passthrough
        try:
            try:
                if isinstance(delegate, coder_seam.SwarmTask):
                    if is_execution_task(feature):
                        raise worktree.WorktreeError("Swarms cannot run shell commands. Assign this task to a coder.")
                    # Only the final reviewer reports the ledger. Sending it to the
                    # authors leaks board bookkeeping into the actual deliverables.
                    prompt = self._build_task_prompt(dict(feature, requirements=[]))
                    reply = await delegate.dispatch(fid, prompt, task_ledger_instructions(feature), kw["timeout"])
                else:
                    prompt = self._build_task_prompt(feature, cwd=cwd) + work_location_capture.reporting_instructions()
                    reply = await coder_seam.dispatch_task(delegate, prompt, **kw)
            except coder_seam.SwarmUnavailable as exc:
                if await asyncio.to_thread(store.requeue_swarm, fid):
                    log.info("[project_board] %s swarm deferred until next tick (%s)", fid, exc)
                return
            except asyncio.CancelledError:
                raise  # operator cancel / shutdown owns the edge — never a block
            except (worktree.WorktreeError, worktree.CoderTimeout) as exc:
                if self._shutting_down:
                    log.info("[project_board] %s task dispatch aborted by shutdown — no block", fid)
                    return
                if isinstance(exc, worktree.CoderTimeout):
                    await self._raise_coder_timeout_once(store, feature)  # #753: a longer run next time
                await self._task_dispatch_failed(store, fid, "task", f"{classify(str(exc)).category}: {exc}")
                return
            except Exception as exc:  # noqa: BLE001 — unexpected; block, don't crash the loop
                log.exception("[project_board] %s task dispatch unexpected failure", fid)
                await self._task_dispatch_failed(store, fid, "task", f"unexpected: {type(exc).__name__}: {exc}")
                return
            await self._record_task_reply(store, fid, reply, "task")
        finally:
            # A worktree scratch tree is left for the terminal-edge reap (cancel / verify
            # approve, the same feat-<id> naming the health sweep uses); a bare temp dir has
            # no card-naming to find it later, so it is removed here. Best-effort — cleanup
            # must never turn a delivered task into a failed drive.
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    async def _task_workdir(self, feature: dict, delegate) -> tuple[str | None, str | None]:
        """The scratch working directory an ACP task is dispatched into (#654), and the
        temp dir (if any) the drive must remove afterwards. Returns ``(cwd, tmp_dir)``:

        - A non-ACP (A2A) assignee, or a delegate the board can't scope (a bare test double
          / any shape ``dataclasses.replace`` can't copy): ``(None, None)`` — it runs in its
          own context, today's behaviour, and ``dispatch_task`` is called with no ``cwd``.
        - A real ACP delegate whose card has a resolvable project repo: a WORKTREE of that
          repo at its base branch, cut with the SAME ``create_worktree`` naming a coding
          drive uses — so ``feature_worktrees`` / ``reap_feature_worktree`` / the health
          sweep all find and reap it on the task's terminal edges. Its deps install via
          ``_prepare_tree`` (best-effort). ``(wt, None)`` — NOT a temp dir, so the drive's
          finally leaves it for the terminal-edge reap.
        - A real ACP delegate whose card has NO resolvable project repo: an empty
          ``mkdtemp`` — no card-naming can find it later, so it comes back as ``tmp_dir``
          for the drive's finally to remove.

        A worktree that can't be cut (a transient git failure) degrades to a temp dir
        rather than failing the drive — the task still runs somewhere."""
        import dataclasses as _dc
        import tempfile

        kind = str(getattr(delegate, "type", "") or "acp")
        if kind != "acp" or not _dc.is_dataclass(delegate):
            return None, None
        fid = feature["id"]
        repo = self._repo_for(feature)
        if await self._is_git_repo(repo):
            base = self._base_branch_for(feature)
            try:
                wt, _branch = await worktree.create_worktree(
                    repo, base, fid, self.root, title=feature.get("title") or ""
                )
            except worktree.WorktreeError:
                log.warning(
                    "[project_board] %s task worktree could not be cut off %s@%s — using a temp dir instead",
                    fid,
                    repo,
                    base,
                    exc_info=True,
                )
            else:
                await self._prepare_tree(wt, feature)  # the project's deps, before the coder
                return wt, None
        tmp = await asyncio.to_thread(tempfile.mkdtemp, prefix=f"pb-task-{fid}-")
        return tmp, tmp

    async def _is_git_repo(self, repo: str) -> bool:
        """Is ``repo`` a usable git checkout a task worktree can be cut from? A board with
        no real repo configured, or a card whose project has none, falls back to a bare
        temp dir (#654)."""
        if not repo or not await asyncio.to_thread(os.path.isdir, repo):
            return False
        rc, _out, _err = await worktree._git(repo, "rev-parse", "--is-inside-work-tree")
        return rc == 0

    async def _task_dispatch_failed(self, store, fid: str, kind: str, reason: str) -> None:
        """Block a task whose dispatch failed — or answered with nothing — for triage, but
        ONLY while the card is still this drive's: in_progress, read fresh. The task-side
        twin of ``_block_or_stand_aside`` (#398), and the same rule.

        - Delivered under the drive (in_review / done): a self task's agent has its board
          tools live during the turn, so it can board_deliver and THEN time out or error.
          Blocking that card stamped `blocked` over a delivered deliverable, and the
          verifier could no longer approve it (#432 review). The delivery stands.
        - Moved on under the drive otherwise (held by a human, requeued, cancelled): the
          move stands. A block would overwrite the hold's own reason and class.
        - UNREADABLE: never assumed to be the drive's own. This used to block "as it always
          did" — over whatever decision the drive could not see. It is logged instead, and
          a card still in_progress with no drive is the sweep's to reconcile.

        Neither a failed read nor a failed block escapes the drive task."""
        moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid)
        if moved_to == "unknown":
            log.warning(
                "[project_board] %s %s failed and the card could not be re-read — not blocking a card the "
                "drive cannot see (the health sweep reconciles it): %s",
                fid,
                kind,
                reason,
            )
            return
        if moved_to in ("in_review", "done"):
            log.info(
                "[project_board] %s %s failed after the card was delivered (%s) — the delivery stands, not blocking: %s",
                fid,
                kind,
                moved_to,
                reason,
            )
            return
        if moved_to:
            log.info(
                "[project_board] %s %s failed after the card was moved to %s — the move stands, not blocking: %s",
                fid,
                kind,
                moved_to,
                reason,
            )
            return
        log.warning("[project_board] %s %s blocked: %s", fid, kind, reason)
        try:
            await asyncio.to_thread(self._flag_blocked, store, fid, reason)
        except BR_FAILURES as exc:
            log.warning("[project_board] %s %s could not be blocked: %s", fid, kind, exc)

    async def _record_task_reply(self, store, fid: str, reply: str, kind: str) -> None:
        """Record a task drive's reply as the card's deliverable (``record_delivery`` →
        in_review) — the shared tail of ``_drive_task`` and ``_drive_self_task``.

        The card can leave in_progress while the delegate works, and the store then
        refuses the write. That is an outcome of the race, not a failure of the drive, so
        it must not escape the drive task — it used to, as an unretrieved-task-exception
        traceback on every such run (#403):

        - ``AlreadyDelivered`` — a DIFFERENT deliverable was recorded first. For a self
          task that is typically the agent itself: its board tools are live during the
          turn, and it called board_deliver in-turn before replying. That explicit
          delivery stands; the reply is not written over it. (An IDENTICAL repeat never
          reaches here — the store takes it as a no-op.)
        - any other refusal — the card was requeued, blocked or cancelled under the
          drive, or the write itself failed (a `br` timeout included, #432 review).
          Whoever moved the card owns it now, so the reply is logged and dropped rather
          than forced back in; not blocked either, which would stamp a state onto a card
          the drive no longer holds. A card still in_progress with no live drive is the
          sweep's to re-dispatch.

        An EMPTY reply is not a delivery (#432 review): it goes down the failed-dispatch
        path — blocked for triage, unless the agent delivered in-turn — rather than being
        recorded as a task in review with nothing in it."""
        chars = len(reply or "")
        if not (reply or "").strip():
            why = "empty reply: the assignee returned no deliverable, so there is nothing to record"
            await self._task_dispatch_failed(store, fid, kind, f"{classify(why).category}: {why}")
            return
        try:
            await asyncio.to_thread(store.record_delivery, fid, text=reply)
        except AlreadyDelivered as exc:
            log.info("[project_board] %s %s reply (%d chars) not recorded — %s", fid, kind, chars, exc)
            return
        except BR_FAILURES as exc:
            log.warning("[project_board] %s %s reply (%d chars) not recorded: %s", fid, kind, chars, exc)
            return
        except Exception:  # noqa: BLE001 — unexpected; log it, never an unretrieved task exception
            log.exception("[project_board] %s %s reply (%d chars) not recorded (unexpected failure)", fid, kind, chars)
            return
        log.info("[project_board] %s %s delivered (%d chars) → in_review", fid, kind, chars)

    async def _branch_title(self, store, feature: dict, repo: str) -> str:
        """The value to slug onto this card's branch/dir tail (#716) — every
        ``create_worktree`` / recovery helper the build and fix round call takes it as
        ``title``. The branch is named ONCE: a card with a recorded slug (or a legacy card
        whose PR head names it) keeps that branch across a rename, because a slug slugs to
        itself and so names the same branch/dir. A card with no recorded slug records the
        one its current title gives; a legacy card whose PR head can't be read keeps
        today's title-derived name and records nothing (``worktree.resolve_branch``)."""
        ident = await worktree.resolve_branch(feature, cwd=repo)
        if ident.should_record:
            await self._record_branch_slug(store, feature["id"], ident.slug)
        if ident.source in ("recorded", "pr"):
            return ident.slug
        return feature.get("title") or ""

    async def _record_coder_friction(self, fid: str, pr_url: str | None, lines: list) -> None:
        """File each of the coder's ``## Friction`` bullets in the host friction ledger,
        once per card and bullet (the key), so a retried drive does not file it again.
        Side channel only: nothing here can fail the drive or touch the PR."""
        for line in lines or ():
            summary = f"coder friction: {host_friction.stable_phrase(line, drop=(fid,))}"
            detail = f"card {fid} ({pr_url or 'no PR url'}): {line}"
            try:
                await asyncio.to_thread(host_friction.record, summary, detail, key=f"coder-friction|{fid}|{line}")
            except Exception:  # noqa: BLE001 — friction is a side channel; never fail a published drive
                log.debug("[project_board] %s coder friction record failed", fid, exc_info=True)

    async def _record_branch_slug(self, store, fid: str, slug: str) -> None:
        """Record the card's branch slug (#716) — best-effort: a `br` hiccup (or a store
        without the method) costs only the record, and the next drive records it then."""
        record = getattr(store, "record_branch_slug", None)
        if not callable(record):
            return
        try:
            await asyncio.to_thread(record, fid, slug)
        except Exception:  # noqa: BLE001 — never block a dispatch on the record
            log.warning("[project_board] %s: could not record its branch slug %r", fid, slug, exc_info=True)

    def _record_bg(self, fid: str, label: str, fn, *args, **kwargs) -> None:
        """Run one store write-back on a worker thread WITHOUT awaiting it (#258) —
        the offload for coder_seam's ``record_gens``/``record_verified`` callbacks,
        which are sync and invoked ON the event loop mid-dispatch (so the call site
        can't reach ``asyncio.to_thread`` itself). The future is parked per fid;
        ``_await_bg_records`` is the drive's barrier. Failures are logged and dropped
        — both call sites are documented fire-and-forget/best-effort."""

        def _call() -> None:
            try:
                fn(*args, **kwargs)
            except Exception:  # noqa: BLE001 — fire-and-forget: never raise into the executor
                log.warning("[project_board] %s background %s write failed (ignored)", fid, label, exc_info=True)

        self._bg_records.setdefault(fid, []).append(asyncio.get_running_loop().run_in_executor(None, _call))

    async def _await_bg_records(self, fid: str) -> None:
        """Barrier for ``_record_bg``'s in-flight write-backs. The drive awaits it as
        soon as dispatch returns, so gens/verified records have landed on the bead
        before the PR opens — the same ordering the synchronous callbacks gave, just
        off the event loop. Never raises (``_record_bg`` swallows per-write)."""
        for fut in self._bg_records.pop(fid, []):
            await fut

    async def _dispatch_captured(self, dispatch):
        """Persist this attempt before retry, hold, or cleanup can lose its context."""
        capture = work_location_capture.active.get()
        if capture is not None:
            # A later attempt can advance a previously published checkout immediately.
            capture.seen.clear()
            capture.probed_at.clear()
        try:
            return await dispatch
        finally:
            await work_location_capture.drain()

    async def _drive(self, feature: dict):
        capture = work_location_capture.Capture(self._store(), feature["id"], self._repo_for(feature))
        token = work_location_capture.active.set(capture)
        try:
            return await self._drive_captured(feature)
        finally:
            # Final safety net outside dispatches; each dispatch drains before retry/hold.
            # The coder's tool stream only ACCUMULATED
            # external paths (cheap, never touching git); this is where they are probed,
            # their attributable identity persisted, and a committed WIP/evidence ref
            # published early — on a clean result, a partial/error, a timeout, or an
            # operator cancel alike (the drain shields its durable write so cancellation
            # still records before context is lost). It never raises: a monitoring
            # concern must not turn a built card into a failed drive.
            try:
                await capture.drain()
            finally:
                work_location_capture.active.reset(token)

    async def _drive_captured(self, feature: dict):
        """Drive one feature ready→in_review (or →blocked). `done` is set later by
        the merge webhook. With per-tier coders configured, a *capability* failure
        (coder errored / produced no diff) climbs the ladder; with a single coder
        it blocks at once — no redundant tier dance."""
        store = self._store()
        fid = feature["id"]
        if await self._worktree_hold_current(store, feature):
            return
        coder_seam.note_card(fid, feature.get("title"))  # what its runs are for, on the host's ledger
        # #90: resolve repo/base/coders from THIS feature's project, not the instance
        # default — so a multi-repo board builds each feature in its own checkout and
        # escalates through the ladder its project declares.
        repo = self._repo_for(feature)
        base = self._base_branch_for(feature)
        coders = self._coders_for(feature)
        exclusive = self._exclusive_for(feature)
        # Strict routing filters delegates; it must not turn a single-coder
        # configuration into a ladder or make difficulty affect its dispatch.
        escalation_on = self.escalation_on
        # #533: strip any `#n` the squash subject could read as a closing ref — a foreign
        # `fix: #6.3` → `fix: 6.3`, and in `refs_only` mode (another slice of this card's
        # source issue is still being coded) the card's OWN clean `#n` too, so the subject
        # can't close a shared issue early. This title seeds the solve offload's commit
        # message (another squash-subject source); `refs_only` is computed from the board
        # here (no worktree needed) and recomputed at PR-open for the body + final title,
        # since siblings ship during the coding run.
        refs_only = await asyncio.to_thread(_source_issue_has_open_sibling, store, feature)
        title = await self._card_pr_title(feature, repo, refs_only)
        # #227: slugged onto the branch/dir tail — #716: the card's RECORDED branch tail,
        # so a rename after the PR opened still resumes the PR's branch.
        raw_title = await self._branch_title(store, feature, repo)
        tier = (await asyncio.to_thread(store.current_tier, fid)) if escalation_on else ""
        retries = 0  # transient-failure retries at the current tier (reset on a climb)
        # Which sibling of the current rung to use. Seeded from a per-process counter so
        # consecutive cards do not all open on the same provider — spread is the ordinary
        # case; the failover below is the exceptional one.
        sib = _next_rung_cursor()
        # Siblings at THIS rung that already failed this card with a PROVIDER failure, by
        # name — `spent_here` for rotation, `refused_here` for the ones that refused their
        # model outright (#420). Both reset on a climb: a new rung has its own providers.
        spent_here: set[str] = set()
        refused_here: set[str] = set()
        reset_here: dict[str, float] = {}
        wt = branch = None
        pr_url = None  # set once open_pr returns — the cancel paths below close it (#211)
        # The coder's `## Friction` bullets from this drive's replies, filed in the host
        # friction ledger once a PR opens or updates (never part of the PR body).
        coder_friction: list[str] = []
        keep_wt = False  # reuse the worktree on a goal-fix retry (keep the impl; add tests)
        # Retained unpublished recovery progress survives provider retries and
        # restart until a gate requests a repair, which needs new progress.
        preserved_repair = False
        # #476: the commit a fix round's resumed tree started on ("" = not a resumed fix
        # round, or unknown). Kept across a keep-worktree retry of the same tree; a fresh
        # tree records its own.
        round_start = ""
        requirement_followup_pending = False
        goal_followup_pending = False
        attempt = 0
        # #757: re-dispatches spent because a finished pass had not carried the card's
        # queued fix-round findings (bounded — each one writes a delivery receipt).
        feedback_redispatches = 0
        # #757: every fix-round brief a prompt build in THIS drive delivered. History
        # marks it delivered once built, so each later rebuild here (a resumed retained
        # integration replacing the first prompt, a provider retry) carries it forward.
        findings_capture: list[str] = []
        carried_feedback = ""
        self.__dict__.setdefault("_delivered_fix_briefs", {}).pop(fid, None)

        def _carry_delivered() -> None:
            nonlocal carried_feedback
            delivered = self._delivered_fix_briefs.pop(fid, "")
            if delivered and delivered not in carried_feedback:
                carried_feedback = "\n\n".join(b for b in (carried_feedback, delivered) if b)

        # "A prior attempt timed out" (#146) for the NEXT dispatch after a timeout climb.
        # Drive-local on purpose (#425 review): it rode `_ci_feedback`, which persists
        # across drives and marks a carried-forward FIX — so one all-timeout fan-out
        # switched max-mode off for that card for good, and every later drive still
        # opened with "a PREVIOUS attempt TIMED OUT". A timeout climb is a fresh build.
        timeout_note = ""
        # Boot recovery recreated this card's tree from the work a shutdown interrupted
        # (`_resume_stranded_work`): continue IN it, on the tier the card already has, and
        # say so in the prompt. Drive-local like `timeout_note` — it describes this tree, and
        # is dropped the moment the drive builds a fresh one. Every gate below still runs.
        resume_note = ""
        stranded_resume = False
        if feature.get("stranded_sha") and not feature.get("pr_url"):
            resumed = None
            try:
                resumed = await worktree.stranded_resume_tree(
                    repo, self.root, fid, raw_title, str(feature.get("stranded_sha") or "")
                )
            except Exception:  # noqa: BLE001 — any doubt is a fresh build, which saves the tree first
                log.warning("[project_board] %s: could not read its resumed worktree — building fresh", fid)
            if resumed:
                wt, branch = resumed
                keep_wt = stranded_resume = True
                resume_note = STRANDED_RESUME_NOTE
                log.info("[project_board] %s continuing the work a restart interrupted, in %s", fid, wt)
        try:
            while True:
                if await self._worktree_hold_current(store, feature):
                    return
                # Every attempt after the first is a RETRY of a card the drive may no longer
                # own (#398): a human hold placed mid-round used to be retried under — the
                # coder re-dispatched three times on the held card, which was then re-blocked
                # `transient` and auto-cleared by the sweep, the hold lost. Ask first.
                if attempt:
                    moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid)
                    if moved_to:
                        await self._stand_aside(
                            store,
                            fid,
                            moved_to,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                            why="its next attempt was due, and was not started",
                        )
                        return
                attempt += 1
                # Scope ledger progress to the requested requirement follow-up.
                # Later review/CI/goal/gate repairs must still change the implementation.
                requirement_followup_round = requirement_followup_pending
                goal_followup_round = goal_followup_pending
                # Rebuild the prompt each attempt so a re-dispatch (CI bounce,
                # goal-verify gap, or tier escalation) picks up the latest
                # _ci_feedback + _ci_prior_diff. Fetch this area's distilled lessons
                # from the KG (best-effort, async) and inject them — the flywheel READ.
                # #651: requeue preserves changes-requested. It is the durable
                # outstanding verdict; a spent budget alone can refer to an old round.
                missing_review_findings = False
                if feature.get("pr_url") and not self._has_review_feedback(fid):
                    if store_mod.LABEL_CHANGES_REQUESTED in (feature.get("labels") or []):
                        await self._reinject_review_feedback(store, fid, feature["pr_url"], repo)
                    if not self._has_review_feedback(fid):
                        missing_review_findings = await self._budget_get(store, fid, "review-fix", feature) > 0
                lessons = await self._fetch_kg_lessons(feature)
                prompt = self._build_prompt(
                    feature,
                    lessons=lessons,
                    timeout_note=timeout_note,
                    resume_note=resume_note,
                    carried_feedback=carried_feedback,
                    findings_capture=findings_capture,
                )
                _carry_delivered()
                prompt += work_location_capture.reporting_instructions()
                # Which PROVIDER at this rung. `siblings` are interchangeable delegates for
                # the same capability tier (#362); `sib` advances only on a provider failure
                # (below) or round-robin across dispatches, never on a capability failure —
                # that is what climbing a rung is for. A sibling another card found unable
                # to serve its model goes behind its live siblings rather than being
                # rediscovered (#420).
                siblings = dispatch_rung(
                    coders, tier, escalation_on=escalation_on, exclusive=exclusive, base_coder=self.coder_name
                )
                # A rung naming a delegate that no longer exists degrades instead of
                # blocking (protoAgent#3692): its live siblings, else the base coder, else
                # the nearest live rung. Only when nothing resolves does the block below
                # name the missing delegate.
                siblings = self._live_rung(tier, siblings, coders, exclusive=exclusive)
                if exclusive and not siblings:
                    reason = f"routing.exclusive [{', '.join(exclusive)}]: no eligible configured coder at or above {tier or 'default'}"
                    nxt = await asyncio.to_thread(store.escalate, fid, reason) if escalation_on else None
                    if nxt:
                        tier = nxt
                        retries = 0
                        spent_here.clear()
                        refused_here.clear()
                        reset_here.clear()
                        continue
                    await self._block_or_stand_aside(
                        store, fid, reason, repo=repo, wt=wt, branch=branch, pr_url=pr_url, friction=True
                    )
                    return
                # Steer the opening provider by subscription headroom (#579) when it is
                # on, else fall back to today's down-mark reorder. `siblings` is already
                # the exclusive-filtered live rung, so neither pick can leave the B2 set.
                # Read live each attempt so a B3 reload of `routing.headroom` /
                # `routing.prefer_sibling_at` applies without a restart.
                headroom_on = self._headroom_on_for(feature)
                prefer_at = self._prefer_sibling_at_for(feature) if headroom_on else None
                # The host usage store may hold a threading lock and poll HTTPS.
                # Keep that blocking work off the event loop shared by card drives.
                rung_usage = await asyncio.to_thread(self._rung_usage, siblings, on=headroom_on)
                if headroom_on:
                    preferred = prefer_headroom_sibling(siblings, sib, spent_here, rung_usage, prefer_at=prefer_at)
                else:
                    preferred = prefer_live_sibling(siblings, sib, spent_here)
                if preferred != sib:
                    log.info(
                        "[project_board] %s starting on %s rather than %s at the %s rung — "
                        "subscription headroom / a down-marked provider",
                        fid,
                        siblings[preferred % len(siblings)],
                        siblings[sib % len(siblings)],
                        tier or "default",
                    )
                    sib = preferred
                # #581: the LOWEST-precedence reorder — a usage_policy rule keeps an account
                # under its target % by preferring a specific delegate, applied AFTER the B5
                # headroom pick with its threshold so policy cannot undo that steer. `siblings` is the
                # exclusive-filtered live rung and the policy only reorders within it, so it
                # can never leave the B2 set. Read live each attempt (B3 reload), and only
                # poll usage when a rule is actually configured — no policy ⇒ byte-identical
                # to B5. Account usage reuses the snapshots headroom already gathered.
                policy = self._usage_policy_for(feature)
                if policy:
                    policy_usage = await asyncio.to_thread(self._policy_usage, siblings, policy, dict(rung_usage))
                    policy_sib, policy_reason = apply_usage_policy(
                        siblings, sib, tier, policy_usage, policy, spent=spent_here, prefer_at=prefer_at
                    )
                    if (
                        policy_reason is not None
                        and siblings[policy_sib % len(siblings)] != siblings[sib % len(siblings)]
                    ):
                        log.info(
                            "[project_board] %s starting on %s rather than %s at the %s rung — %s",
                            fid,
                            siblings[policy_sib % len(siblings)],
                            siblings[sib % len(siblings)],
                            tier or "default",
                            policy_reason,
                        )
                        sib = policy_sib
                coder_name = siblings[sib % len(siblings)]
                coder = self._resolve_delegate(coder_name, "acp")
                if coder is None:
                    await self._block_or_stand_aside(
                        store,
                        fid,
                        f"coder delegate {coder_name!r} not configured/enabled",
                        repo=repo,
                        wt=wt,
                        branch=branch,
                        pr_url=pr_url,
                        # Not a raised drive failure, so _friction_drive_failure never sees
                        # it: a misconfigured coder is machinery friction, recorded here.
                        friction=True,
                    )
                    return
                # #667: THIS attempt's coder reply, read in the except handler below to
                # surface a deliberate `BLOCKED-ON-<WORD>:` refusal or a bounded tail. Reset
                # per attempt so a failure raised BEFORE dispatch (worktree creation, prepare)
                # shows no stale reply from a prior round.
                result = None
                try:
                    # How this attempt gets its worktree + coder result:
                    #  • keep_wt  → REUSE the kept worktree (impl intact), one re-dispatch.
                    #    A goal-fix/gate-fix retry must not throw the implementation away —
                    #    the coder only ADDS what the reviewer flagged (usually tests); a
                    #    fresh rebuild makes it re-implement and never reach the tests (the
                    #    bd-2fd/bd-3cj block).
                    #  • coder.solve (ADR 0064 P2, opt-in) → the execution-grounded
                    #    ladder over the feature's acceptance tests (coder_seam.py).
                    #    Same "from-scratch build only" rule as max-mode: a carried-
                    #    forward re-dispatch FIXES the existing diff with one coder.
                    #    Only preempts max-mode when max_mode_n<=1 (_use_coder_solve) —
                    #    a board already running Max-Mode keeps that behavior.
                    #  • max-mode → N parallel candidates, judge, promote the winner (#21).
                    #    ONLY for a from-scratch build: a carried-forward re-dispatch (a CI
                    #    bounce / goal-fix / gate-fix — all signalled by _ci_feedback) FIXES
                    #    the existing diff with one coder, so it must NOT re-fan-out N.
                    #  • otherwise → one fresh worktree, one dispatch.
                    if await self._worktree_hold_current(store, feature):
                        return
                    pending = None
                    recovery_before = None
                    if feature.get("pr_url") and wt is None:
                        pending = await worktree.pending_integration(repo, self.root, fid, raw_title)
                        if pending:
                            wt, branch = pending
                            preserved_repair = await worktree.preserved_recovery_progress(wt, branch)
                            recovery = await worktree.recovery_context(wt, branch)
                            requirement_followup_pending = bool(recovery.get("requirement_followup_pending"))
                            requirement_followup_round = requirement_followup_pending
                            goal_followup_pending = bool(recovery.get("goal_followup_pending"))
                            goal_followup_round = goal_followup_pending
                            keep_wt = True
                            # A deleted PR branch leaves this checkout as the only copy of
                            # the recovery work: continue it (publishing recreates the branch)
                            # instead of blocking every later dispatch. An unreachable remote
                            # still raises IntegrationRequired.
                            round_start = await worktree.recovery_round_start(wt, branch)
                    reusing = keep_wt and wt is not None
                    if not reusing:
                        preserved_repair = False
                        round_start = ""  # a fresh tree: only a resumed checkout records one
                        if resume_note:
                            # The resumed tree is being replaced: a fresh build must not be
                            # told its work is on disk. (The stranded branch still holds it.)
                            resume_note = ""
                            stranded_resume = False
                            prompt = self._build_prompt(
                                feature,
                                lessons=lessons,
                                timeout_note=timeout_note,
                                carried_feedback=carried_feedback,
                                findings_capture=findings_capture,
                            )
                            _carry_delivered()
                            prompt += work_location_capture.reporting_instructions()
                        # A FRESH build first clears the ground, and the two halves are one
                        # rule (#405). This drive's own earlier attempt is its to throw away:
                        # the handler below already judged it, and a retry has always rebuilt
                        # from scratch (`create_worktree` used to wipe it implicitly). Anything
                        # ELSE the card holds on disk, a run left without deciding — a coder
                        # that died before promotion, a drive a restart interrupted — and it
                        # may be the only copy of a finished implementation. Save each such
                        # tree to a `stranded/…` branch, say so on the card, and build on;
                        # only a tree whose work could NOT be saved stops the card.
                        if wt is not None:
                            # …but only while the card is still its own, re-read right here
                            # (#398). A hold that landed after this attempt's check at the top
                            # of the loop (while its prompt was built) makes that tree a moved
                            # build's, and a moved build keeps its tree: whatever ends it later
                            # saves it first.
                            moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid)
                            if moved_to:
                                await self._stand_aside(
                                    store,
                                    fid,
                                    moved_to,
                                    repo=repo,
                                    wt=wt,
                                    branch=branch,
                                    pr_url=pr_url,
                                    why="its next attempt was due, and was not started",
                                )
                                return
                            await worktree.remove_worktree(repo, wt, branch or "")
                            # #753: a retry, tier climb or provider-stall rebuild removes the
                            # timed-out tree here; its ledger entry stops being probed.
                            await self._retire_timeout_worktree(store, fid, wt)
                            self._inflight.pop(fid, None)
                            wt = branch = None
                        saved, unsaved = await worktree.set_aside_stranded_worktrees(repo, self.root, fid, base=base)
                        for kept in saved:
                            if kept.removed:  # #753: a timed-out tree a rebuild set aside
                                await self._retire_timeout_worktree(store, fid, kept.path)
                        if saved:
                            await self._note_preserved(fid, repo, saved, base=base, store=store)
                        if unsaved:
                            raise worktree.StrandedWorkError(repo, unsaved)
                    if reusing:
                        keep_wt = False  # consume the reuse
                        if not worktree.tree_exists(wt):
                            # A fix round continues the tree its last round left (#461). Gone
                            # (reaped under the drive), the coder can only fail below the seam
                            # — misread as a pre-model infra failure — so say what happened.
                            raise worktree.WorktreeMissing(wt, "before its keep-worktree re-dispatch")
                        self._inflight[fid] = (repo, wt, branch)
                        if stranded_resume:
                            # Boot recovery recreated this tree bare: give it its deps once,
                            # as a fresh tree gets them, before the coder continues in it.
                            stranded_resume = False
                            await self._prepare_tree(wt, feature)
                        if feature.get("pr_url") and (pending or await worktree.recovery_context(wt, branch)):
                            from .prompt import integration_feedback

                            if await self._worktree_hold_current(store, feature):
                                return
                            context = await worktree.prepare_integration(wt, branch, base)
                            recovery_before = await worktree.recovery_edit_state(wt)
                            self._ci_feedback[fid] = integration_feedback(self._ci_feedback.get(fid, ""), context)
                            prompt = self._build_prompt(
                                feature,
                                lessons=lessons,
                                timeout_note=timeout_note,
                                carried_feedback=carried_feedback,
                                findings_capture=findings_capture,
                            )
                            _carry_delivered()
                            prompt += work_location_capture.reporting_instructions()
                        # Tap this re-dispatch into the live monitor (#84) — same gen 1,
                        # continuing the current build (no progress_new_run, so the drawer
                        # keeps the prior history rather than blanking on a keep-worktree fix).
                        # new_dispatch opens a fresh model-reached epoch WITHOUT clearing the
                        # buffer, so the prior dispatch's still-visible gens can't answer the
                        # pre-model check for this re-dispatch (#339 review): a re-run that
                        # dies below the seam reads as "no model work THIS dispatch" and
                        # blocks for infra triage instead of climbing the tier ladder.
                        result = await self._dispatch_captured(
                            coder_seam.dispatch_coder_tapped(
                                coder,
                                wt,
                                self._worktree_environment(wt, feature, prompt),
                                fid=fid,
                                gen=1,
                                tier=tier,
                                timeout=self._coder_timeout_for(feature),
                                new_dispatch=True,
                            )
                        )
                    elif (
                        self._use_coder_solve(feature) and not self._ci_feedback.get(fid) and not feature.get("pr_url")
                    ):
                        files_to_modify = feature.get("files_to_modify") or []
                        # #90: every solve() knob resolves from THIS feature's project.
                        solve = self._coder_solve_settings(feature)
                        fusion = (
                            self._resolve_delegate(solve["fusion_delegate"], "openai")
                            if solve["fusion_delegate"]
                            else None
                        )
                        if fusion is not None:
                            # Gate BEFORE dispatch: fusion can't tool-call and returns
                            # whole-file replacements, so an oversized file risks a
                            # silent truncated rewrite (coder_seam.fusion_viable_for_files).
                            # Not viable ⇒ this dispatch just skips the fusion rung — the
                            # ladder still runs greedy/best-of-k/tree-search unchanged.
                            viable, reason = coder_seam.fusion_viable_for_files(
                                repo,
                                files_to_modify,
                                max_file_chars=solve["fusion_max_file_chars"],
                                max_total_chars=solve["fusion_max_total_chars"],
                            )
                            if not viable:
                                log.info("[project_board] %s fusion rung skipped for this dispatch: %s", fid, reason)
                                fusion = None
                        coder_seam.progress_new_run(fid)  # fresh build → fresh monitor (#84)
                        wt, branch, result = await self._dispatch_captured(
                            coder_seam.dispatch(
                                task=prompt,
                                coder=coder,
                                repo=repo,
                                base=base,
                                root=self.root,
                                fid=fid,
                                dispatch_timeout=self._coder_timeout_for(feature),
                                test_cmd=solve["test_cmd"],
                                test_paths=solve["test_paths"],
                                test_timeout=solve["test_timeout"],
                                budget=solve["budget"],
                                k=solve["k"],
                                tree_depth=solve["tree_depth"],
                                record_gens=lambda n: self._record_bg(
                                    fid, "record_gens", store.record_gens_spent, fid, n
                                ),
                                fusion_delegate=fusion,
                                fusion_k=solve["fusion_k"],
                                files_to_modify=files_to_modify,
                                fusion_max_file_chars=solve["fusion_max_file_chars"],
                                # #86: same host-env strip the gate/preflight/format spawns
                                # get — keep the whitelist consistent across every subprocess.
                                env_passthrough=self.env_passthrough,
                                # Each ladder candidate installs its own deps too (`setup_cmd`).
                                setup_cmd=self._setup_cmd_for(feature),
                                setup_timeout=self.setup_timeout,
                                # #719: the explicit format stage + bounded in-place repair.
                                format_check_cmd=solve["format_check_cmd"],
                                format_fix_cmd=solve["format_fix_cmd"],
                                format_repair_attempts=solve["format_repair_attempts"],
                                tier=tier,  # #84: label each solve gen with the current tier
                                # #91: persist the verified candidate on the bead at the
                                # verify boundary, so a crash before open_pr is salvageable.
                                record_verified=lambda br_name, sha, wt_path: self._record_bg(
                                    fid,
                                    "record_verified",
                                    store.record_verified_candidate,
                                    fid,
                                    branch=br_name,
                                    sha=sha,
                                    worktree=wt_path,
                                ),
                                commit_message=title,
                                title=raw_title,  # #227: canonical branch/dir slug tail
                                max_concurrent_sessions=solve["max_concurrent_sessions"],
                            )
                        )
                        self._inflight[fid] = (repo, wt, branch)
                    elif self.max_mode_n > 1 and not self._ci_feedback.get(fid) and not feature.get("pr_url"):
                        coder_seam.progress_new_run(fid)  # fresh build → fresh monitor (#84)
                        wt, branch, result = await self._dispatch_captured(
                            self._dispatch_max_mode(
                                feature, coder, prompt, repo, base, fid, tier, branch_title=raw_title
                            )
                        )
                        self._inflight[fid] = (repo, wt, branch)
                    else:
                        coder_seam.progress_new_run(fid)  # fresh build → fresh monitor (#84)
                        # A card with an open PR is on a FIX ROUND: resume its branch so
                        # the coder sees the change it is being asked to correct (#332 —
                        # three 30-minute rounds off a clean base, zero commits).
                        wt, branch = await worktree.create_worktree(
                            repo,
                            base,
                            fid,
                            self.root,
                            title=raw_title,
                            resume=bool(feature.get("pr_url")),
                            integrate=bool(feature.get("pr_url")),
                        )
                        self._inflight[fid] = (repo, wt, branch)  # track for shutdown reaping
                        # #476: the commit this fix round STARTS on — the PR head it resumed. A
                        # round that ends here changed nothing. Recorded now, never re-read from
                        # the live remote ref, which a coder's own push would move.
                        round_start = await worktree.checkout_head_sha(wt) if feature.get("pr_url") else ""
                        if feature.get("pr_url"):
                            from .prompt import integration_feedback

                            context = await worktree.recovery_context(wt, branch)
                            if context:
                                self._ci_feedback[fid] = integration_feedback(self._ci_feedback.get(fid, ""), context)
                                prompt = self._build_prompt(
                                    feature,
                                    lessons=lessons,
                                    timeout_note=timeout_note,
                                    carried_feedback=carried_feedback,
                                    findings_capture=findings_capture,
                                )
                                _carry_delivered()
                                prompt += work_location_capture.reporting_instructions()
                        await self._prepare_tree(wt, feature)  # its own deps, before the coder
                        if feature.get("pr_url") and context:
                            recovery_before = await worktree.recovery_edit_state(wt)
                        result = await self._dispatch_captured(
                            coder_seam.dispatch_coder_tapped(
                                coder,
                                wt,
                                self._worktree_environment(wt, feature, prompt),
                                fid=fid,
                                gen=1,
                                tier=tier,
                                timeout=self._coder_timeout_for(feature),
                            )
                        )  # taps live monitor (#84); reaps subprocess; CoderTimeout if it overruns
                    # #258 barrier: any record_gens/record_verified write-backs the
                    # dispatch scheduled on worker threads land before the drive
                    # proceeds toward open_pr (the pre-offload ordering).
                    await self._await_bg_records(fid)
                    if wt and not worktree.tree_exists(wt):
                        # Reaped while the coder ran (#461): every step from here — fixups, the
                        # gate, the PR — would act on a directory that is gone. Stop now.
                        raise worktree.WorktreeMissing(wt, "removed while its coder ran")
                    # Preserve implementation context before any gate can request a repair.
                    from .. import pr_description

                    for line in friction_lines(result or ""):
                        if line not in coder_friction and len(coder_friction) < FRICTION_MAX_LINES:
                            coder_friction.append(line)
                    await pr_description.record(
                        wt,
                        fid,
                        _pr_body(result, feature),
                        repair=bool(feature.get("pr_url") or self._ci_feedback.get(fid)),
                        fallback=_pr_body("", feature),
                    )
                    timeout_note = ""  # the dispatch that carried it has run — consumed
                    resume_note = ""  # likewise: later rounds in this tree carry their own feedback
                    # The provider served this dispatch, so a down mark on it (#420) — set
                    # by another card, or one that was stale when every sibling was marked
                    # and this one got the rung's last attempt — no longer holds.
                    clear_provider_down(coder_name)
                    # Requirement-ledger write-back (#113): merge the reply's
                    # `## Requirements` dispositions into the ledger and persist it on
                    # the bead — the LOOP writes dispositions, never the coder, and the
                    # completion gate below reads the ledger, never the reply text.
                    # Silence leaves an item open. The bead write is best-effort (the
                    # gate still checks the in-hand merged ledger), but a re-dispatch
                    # after requeue re-projects from the bead, so a lost write only
                    # costs a repeat disposition, never a false "disposed".
                    # Consume the drive-local follow-up when a reply reaches ledger
                    # processing. Its journal survives restart until a gate requests
                    # new edits or publication retires it. Provider retries retain it.
                    requirement_followup_pending = False
                    goal_followup_pending = False
                    ledger = list(feature.get("requirements") or [])
                    open_before = {
                        str(i.get("id")) for i in ledger if str(i.get("status", "")).lower() not in ("done", "declined")
                    }
                    if ledger:
                        ledger = apply_requirement_dispositions(ledger, _parse_requirements_reply(result or ""))
                        feature["requirements"] = ledger
                        try:
                            await asyncio.to_thread(store.set_requirements, fid, ledger)
                        except Exception:  # noqa: BLE001 — bookkeeping must not fail the build
                            log.warning(
                                "[project_board] %s requirement write-back failed (gate still checks "
                                "the merged ledger)",
                                fid,
                                exc_info=True,
                            )
                    ledger_progress = requirement_followup_round and any(
                        str(i.get("id")) in open_before and i.get("status") in ("done", "declined") for i in ledger
                    )
                    # Malformed/silent follow-ups reach the bounded requirement gate;
                    # only actual ledger progress can authorize publication.
                    requirement_retry = requirement_followup_round and not _all_items_disposed(ledger)
                    # A requested declaration may reach verification; the marker itself
                    # does not satisfy the verifier or authorize publication.
                    goal_progress = goal_followup_round and _no_test_marker(result or "") is not None
                    if feature.get("pr_url") and wt:
                        recovery_unchanged = (
                            recovery_before is not None and recovery_before == await worktree.recovery_edit_state(wt)
                        )
                        await worktree.finish_integration(wt, branch, base)
                        if preserved_repair:
                            preserved_repair = await worktree.preserved_recovery_progress(wt, branch)
                        if recovery_unchanged and not (
                            preserved_repair or ledger_progress or requirement_retry or goal_progress
                        ):
                            raise worktree.NoChangesError(
                                "fix round produced no commit or edits beyond the board-prepared integration; "
                                "nothing new to push or review"
                            )
                        # Keep durable provenance until a gate requests a repair.
                        # Restart before verification/publication still owns this candidate.
                        preserved_repair = False
                    await self._restore_promoted_environment(wt, feature)
                    # Goal-verification gate: confirm the diff meets the acceptance
                    # criteria before opening a PR. A gap is a capability failure (the
                    # coder didn't deliver) → escalate/block, don't open the PR.
                    if self.goal_verify:
                        gap = await self._verify_goal(feature, wt, base, result or "")
                        if gap:
                            # A goal-verify gap (e.g. the coder skipped tests) is
                            # fixable by the SAME coder told what's missing — not a
                            # model-capability failure. Carry the gap (+ the rejected
                            # diff, stashed by _verify_goal) as feedback and re-dispatch
                            # the same tier, bounded by goal_fix_max, BEFORE escalating.
                            n = await self._budget_get(store, fid, "goal-fix", feature)
                            if n < self.goal_fix_max:
                                await worktree.consume_recovery_progress(wt, branch, goal_followup=True)
                                goal_followup_pending = True
                                await self._budget_set(store, fid, "goal-fix", n + 1)
                                # KEEP the worktree (the impl is in its files); the coder
                                # only ADDS what the reviewer flagged. The diff is on disk,
                                # so don't also carry it as prompt text (redundant/confusing).
                                self._ci_prior_diff.pop(fid, None)
                                self._ci_feedback[fid] = (
                                    "Your implementation from the previous attempt is ALREADY in this "
                                    "worktree's files. A reviewer rejected it before it could open a PR "
                                    f"for: {gap}. ADD what's missing to the existing files (usually the "
                                    "tests) — do NOT rewrite or delete the working implementation. Then stop."
                                )
                                log.info(
                                    "[project_board] %s goal-verify gap — re-dispatch %d/%d (tier=%s, keep worktree): %s",
                                    fid,
                                    n + 1,
                                    self.goal_fix_max,
                                    tier or "default",
                                    gap,
                                )
                                keep_wt = True  # reuse the worktree (impl intact) on the retry
                                continue
                            raise worktree.WorktreeError(f"goal verification failed: {gap}")
                    # Auto-fix lint/format before the PR — the coder can't run the repo's
                    # formatter (edit-only), so this clears trivial nits that would fail CI.
                    await self._run_fixups(wt, feature)
                    # Pre-PR local gate: run the repo's real checks in the worktree and, on
                    # failure, hand the coder the actual output to fix IN-WORKTREE before a PR
                    # (and a CI round-trip) ever opens. Same-tier, keep-worktree, bounded by
                    # local_gate_max; on exhaustion open the PR anyway (CI is the backstop).
                    gate_out = await self._run_local_gate(wt, feature)
                    if gate_out is not None:
                        n = await self._budget_get(store, fid, "gate-fix", feature)
                        if n < self.local_gate_max:
                            await worktree.consume_recovery_progress(wt, branch)
                            await self._budget_set(store, fid, "gate-fix", n + 1)
                            self._ci_prior_diff.pop(fid, None)  # impl is on disk; don't echo it back
                            self._ci_feedback[fid] = (
                                "Your changes are ALREADY in this worktree's files, but the pre-PR "
                                "gate failed. FIX what it reports in the existing files, then stop — "
                                "the loop opens the PR. Do NOT rewrite working code. Gate output:\n\n" + gate_out
                            )
                            log.info(
                                "[project_board] %s pre-PR gate failed — re-dispatch %d/%d (tier=%s, keep worktree)",
                                fid,
                                n + 1,
                                self.local_gate_max,
                                tier or "default",
                            )
                            keep_wt = True
                            continue
                        log.warning(
                            "[project_board] %s pre-PR gate still failing after %d fix(es) — opening PR anyway (CI backstop)",
                            fid,
                            n,
                        )
                    # Completion gate (#113, the planSpec mechanism): a feature may NOT
                    # reach in_review with OPEN requirement items — the ledger decides,
                    # not the coder's say-so. Same seam as the local gate (after the
                    # coder's fix rounds, before the PR opens). Open items bounce back
                    # same-tier/keep-worktree with the list, bounded by the goal-fix
                    # budget; exhaustion is a capability failure (escalate/block via
                    # the handler below), NEVER a PR with unaddressed requirements —
                    # unlike the local gate, this one does not fail open: a `declined`
                    # with a reason is always available, so "can't" has a valid exit.
                    if ledger and not _all_items_disposed(ledger):
                        open_items = [i for i in ledger if str(i.get("status", "")).lower() not in ("done", "declined")]
                        # #284: instrument the gate. An unresolved-disposition bounce is
                        # only diagnosable if we can tell a PARSE miss (the coder wrote a
                        # `## Requirements` section the loop failed to read) from genuine
                        # SILENCE. Record — at the gate, on the merged ledger the write-back
                        # above produced — the parsed dispositions, the still-open ids,
                        # len(result), whether the reply carried a `## Requirements` heading,
                        # and the first 200 chars after it.
                        diag = _requirement_gate_diagnostics(result or "", open_items)
                        log.info(
                            "[project_board] %s requirement gate diagnostics: %s",
                            fid,
                            _requirement_gate_diag_line(diag),
                        )
                        listing = "\n".join(f"- {i.get('id')}: {i.get('text')}" for i in open_items)
                        # #382: SILENCE (no `## Requirements` heading at all) is a protocol
                        # miss, not a capability failure — and the two must not share a
                        # remedy. The diagnostic above has always been able to tell them
                        # apart; nothing acted on it, so a coder that simply forgot the
                        # section got the full ladder: two `req-fix` re-dispatches, a tier
                        # escalation, two more, then a terminal block that reaps the
                        # worktree. bd-neiz burned seven ACP sessions and ~40 minutes that
                        # way and lost an implementation which had ALREADY passed its
                        # acceptance tests, because escalating the model cannot fix a
                        # missing markdown heading — the same "a timeout teaches nothing"
                        # shape as #143/#378: attempt N+1 gets a byte-identical instruction.
                        #
                        # So ask for the ledger ALONE first: implementation untouched on
                        # disk, same tier, `req-fix` unspent. On exhaustion this falls
                        # through to the ordinary bounce below — no new terminal edge.
                        if not diag["has_requirements_heading"]:
                            m = await self._budget_get(store, fid, "ledger-only", feature)
                            if m < _LEDGER_ONLY_MAX:
                                await self._budget_set(store, fid, "ledger-only", m + 1)
                                self._ci_prior_diff.pop(fid, None)  # impl is on disk; don't echo it back
                                self._ci_feedback[fid] = _ledger_only_followup(listing)
                                try:
                                    await asyncio.to_thread(
                                        store.comment,
                                        fid,
                                        f"requirement ledger missing — ledger-only follow-up "
                                        f"{m + 1}/{_LEDGER_ONLY_MAX} (no tier escalation, req-fix "
                                        f"unspent) — diagnostics: {_requirement_gate_diag_line(diag)}",
                                    )
                                except Exception:  # noqa: BLE001 — bookkeeping must not fail the build
                                    log.warning(
                                        "[project_board] %s ledger-only follow-up comment failed",
                                        fid,
                                        exc_info=True,
                                    )
                                log.info(
                                    "[project_board] %s requirement ledger absent — ledger-only "
                                    "follow-up %d/%d (tier=%s, keep worktree, req-fix unspent)",
                                    fid,
                                    m + 1,
                                    _LEDGER_ONLY_MAX,
                                    tier or "default",
                                )
                                keep_wt = True
                                await worktree.request_requirement_followup(wt, branch)
                                requirement_followup_pending = True
                                continue
                        n = await self._budget_get(store, fid, "req-fix", feature)
                        if n < self.goal_fix_max:
                            await self._budget_set(store, fid, "req-fix", n + 1)
                            self._ci_prior_diff.pop(fid, None)  # impl is on disk; don't echo it back
                            self._ci_feedback[fid] = (
                                "Your implementation is ALREADY in this worktree's files, but these "
                                "requirement items are still OPEN on the ledger — no disposition was "
                                "recorded for them. Address each one, then END your reply with a "
                                "`## Requirements` section marking EVERY item `done` or `declined — "
                                "<concrete reason>` (silence is not a disposition):\n\n"
                                + listing
                                + _unparsed_requirement_rows_note(diag)
                            )
                            # #284: persist the SAME diagnostic payload on the bead so the
                            # NEXT occurrence is diagnosable from the card, not only the log
                            # — the log line is process-local, the comment survives a restart.
                            try:
                                await asyncio.to_thread(
                                    store.comment,
                                    fid,
                                    f"requirement gate bounce (re-dispatch {n + 1}/{self.goal_fix_max}) — "
                                    f"diagnostics: {_requirement_gate_diag_line(diag)}",
                                )
                            except Exception:  # noqa: BLE001 — bookkeeping must not fail the build
                                log.warning(
                                    "[project_board] %s requirement gate diagnostic comment failed",
                                    fid,
                                    exc_info=True,
                                )
                            log.info(
                                "[project_board] %s requirement gate: %d open item(s) — re-dispatch %d/%d "
                                "(tier=%s, keep worktree)",
                                fid,
                                len(open_items),
                                n + 1,
                                self.goal_fix_max,
                                tier or "default",
                            )
                            keep_wt = True
                            await worktree.request_requirement_followup(wt, branch)
                            requirement_followup_pending = True
                            continue
                        raise worktree.WorktreeError(
                            f"requirements unresolved: {len(open_items)} item(s) still open after "
                            f"{n} fix round(s): " + ", ".join(str(i.get("id")) for i in open_items)
                        )
                    # #715 publication gate: the disposition gate above passed, but a CODING
                    # card whose coder DECLINED every requirement built NOTHING — `declined`
                    # is a closed status, so an all-declined ledger is "disposed" yet has no
                    # delivery behind it. Opening a normal PR here would stamp `Fixes #N` and,
                    # once reviewed and auto-merged, CLOSE the source issue with the work
                    # undone: on protoAgent#4953 the coder declined all six requirements,
                    # shipped one docs file, and the PR still said `Fixes #4725`. So do NOT
                    # open a ready PR — block the card for the OPERATOR (a terminal,
                    # owner=operator hold the sweep never lifts, mapping `terminal` →
                    # MANUAL_BLOCK_CLASS like the #166 source-issue-closed guard just below)
                    # to decide whether to accept a scope reduction, and KEEP the worktree
                    # (no `_discard_tree`, no reap) so the coder's prerequisite report
                    # survives for that decision. Tasks never reach this seam (they drive
                    # through `_drive_task`); the issue_type guard states the coding-only
                    # intent explicitly. A partial delivery (any `done`) is NOT all-declined,
                    # so it publishes exactly as today.
                    if ledger and _all_items_declined(ledger) and feature.get("issue_type") != LABEL_TASK:
                        declines = "; ".join(
                            f"{i.get('id')}: {str(i.get('decline_reason') or '').strip() or 'no reason given'}"
                            for i in ledger
                        )
                        reason = (
                            "all requirements declined — nothing built; operator decides whether to accept a "
                            f"scope reduction. Decline reasons: {declines}"
                        )
                        log.warning(
                            "[project_board] %s all %d requirement(s) declined — blocking for operator, keeping worktree",
                            fid,
                            len(ledger),
                        )
                        if await self._block_or_stand_aside(
                            store, fid, reason, repo=repo, wt=wt, branch=branch, category="terminal"
                        ):
                            self._inflight.pop(fid, None)
                        return
                    # Is the card still this drive's to publish for (#398, and the #211
                    # operator cancel before it)? Re-read right before any edge that would act
                    # on it. A card held, marked done, cancelled or taken into review elsewhere
                    # while the coder finished gets NO PR from this build: the work stays in
                    # the worktree, unpushed and intact, and the card gets the trail. A
                    # requeued card is still published for — its next round resumes the PR,
                    # which keeps the work instead of rebuilding off base over it.
                    moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid)
                    if moved_to and moved_to not in self._PUBLISH_THROUGH_MOVES:
                        await self._stand_aside(
                            store,
                            fid,
                            moved_to,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=None,
                            why="it finished, and opened no PR for a card that is no longer its own",
                        )
                        return
                    # Source-issue closed guard (#166): re-check the issue before
                    # opening a PR. A closed source issue MAY mean another PR already
                    # resolved the ticket. Fail-open: any gh error lets the PR proceed.
                    # #253: on a MULTI-SLICE board several features share one
                    # source_issue — a sibling slice's merged `Fixes #N` closes it, and
                    # the remaining siblings must still publish.
                    # The guard NEVER destroys finished work (protoAgent#3832): a closed
                    # issue is a question for a human, not proof the change is unwanted —
                    # 9 verified builds were once cancelled and their trees discarded
                    # because an unrelated PR closed a design-decision issue they cited.
                    #  • a source issue in ANOTHER repo is skipped outright: this PR can't
                    #    close it (cross-repo it gets a `Refs` link, never `Fixes`), so its
                    #    closure says nothing about whether THIS change is still wanted;
                    #  • a same-repo closure not by a sibling BLOCKS the card and keeps the
                    #    worktree as it is, for a human to cancel or salvage.
                    si_raw = str(feature.get("source_issue") or "").strip()
                    si_foreign = await self._source_issue_is_foreign(feature, wt) if si_raw else ""
                    if si_foreign:
                        log.info(
                            "[project_board] %s source issue %s is in another repo than this card's %s — "
                            "not checking its state (a PR here cannot close it); publishing",
                            fid,
                            si_raw,
                            si_foreign,
                        )
                    elif (
                        si_raw
                        and not await _loop._source_issue_still_open(si_raw, wt)
                        and not await asyncio.to_thread(_issue_closed_by_board_sibling, store, feature)
                    ):
                        reason = (
                            f"source issue {si_raw} was closed while this card was building (not by a board "
                            f"sibling). The finished work is kept, unpublished, on {branch or '?'} in worktree "
                            f"{wt or '?'} — confirm it is superseded (cancel the card) or still wanted "
                            "(salvage it: board_salvage_feature / POST /features/<id>/salvage publishes that tree)"
                        )
                        log.warning("[project_board] %s holding PR, work kept — %s", fid, reason)
                        if await self._block_or_stand_aside(
                            store, fid, reason, repo=repo, wt=wt, branch=branch, category="terminal"
                        ):
                            self._inflight.pop(fid, None)
                        return
                    if feature.get("pr_url") and wt:
                        # #476: a FIX ROUND must move the PR head. One that ends on the same
                        # commit with nothing uncommitted changed nothing — a failed attempt
                        # (NoChangesError: counted, escalated or blocked like any empty build),
                        # never "coder done", and never a re-review of the head the bounce was about.
                        still = await worktree.fix_round_unchanged(wt, round_start)
                        if still and not ledger_progress:
                            raise worktree.NoChangesError(
                                f"fix round produced no commit — {branch} is still at {still[:12]}, the head "
                                "the bounce was about; nothing new to push or review"
                            )
                    body = await pr_description.render(wt, branch, fid, _pr_body("", feature))
                    body, refs_only = await self._with_source_issue_ref(feature, wt, body)
                    # #533: the PR title IS the squash subject, so sanitise it with the SAME
                    # refs_only the body was stamped with (recomputed just now, not the drive-
                    # start value — a sibling may have shipped during the coding run). In
                    # refs_only mode the card's own `#n` is dropped from the subject too, so it
                    # can't close a shared issue while the body only says `Refs #n`.
                    pr_title = await self._card_pr_title(feature, wt, refs_only)
                    # #207: un-draft an adopted PR only on the card's FIRST adoption (no
                    # pr_url yet → the draft is the coder's). A re-dispatch of a card that
                    # already owns its PR (CI-fail bounce) leaves a draft alone: that is
                    # the operator's hold on the loop's own PR, not the coder's.
                    # #691: the card's FIRST PR opens as a draft while the review gate is on;
                    # the gate marks it ready when clean. A re-dispatch (pr_url set) leaves the
                    # PR's draft state alone, as before.
                    board_draft = bool(self.review_gate and self.draft_until_review and not feature.get("pr_url"))
                    pr_url = await worktree.open_pr(
                        wt,
                        branch,
                        base=base,
                        title=pr_title,
                        body=body,
                        promote_draft=not feature.get("pr_url") and not board_draft,
                        **({"draft": True} if board_draft else {}),
                        **({"labels": (self.reviewer_of_record_label,)} if self._labels_as_record() else {}),
                    )
                    if board_draft:
                        await self._note_board_draft(store, fid, pr_url, repo)
                    # …and again after: a move that landed during the push/create. A cancel
                    # closes the PR it just opened (#211); any other move keeps the PR and
                    # records it on the card, rather than handing it to open_review (#398).
                    moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid)
                    if moved_to and moved_to != "unknown":
                        await self._stand_aside(
                            store,
                            fid,
                            moved_to,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                            why="it finished and published, but the card had moved on",
                        )
                        return
                    await self._record_coder_friction(fid, pr_url, coder_friction)
                except worktree.IntegrationRequired as exc:
                    # Preserve the merge index and unique edits. Recovery is not a review/CI round.
                    from .prompt import integration_feedback

                    context = await worktree.recovery_context(wt, branch) if wt and branch else {}
                    if context:
                        self._ci_feedback[fid] = integration_feedback(self._ci_feedback.get(fid, ""), context)
                    await self._block_or_stand_aside(
                        store, fid, str(exc), repo=repo, wt=wt, branch=branch, category="merge-conflict"
                    )
                    self._inflight.pop(fid, None)
                    return
                except (worktree.NoChangesError, worktree.WorktreeError) as exc:
                    fix_findings = findings_capture[0] if findings_capture else ""
                    # #879: an EXTERNAL-bounce round (#653) is triggered by the card's
                    # `ext-review-bounced:<head>` stamp, not by in-loop findings, and its block
                    # reason must keep leading with the #653 operator marker. Its empty prompt
                    # findings still reach the friction detail below; only the reason note skips it.
                    round_head = round_start[: store_mod.SHORT_SHA_LEN] if round_start else ""
                    external_bounce_round = bool(round_head) and (
                        f"{store_mod.LABEL_EXTERNAL_REVIEW_BOUNCED_PREFIX}{round_head}" in (feature.get("labels") or [])
                    )
                    missing_findings_note = (
                        "fix round dispatched without review findings (lost on restart?) — "
                        if isinstance(exc, worktree.NoChangesError) and missing_review_findings
                        else (
                            "fix round dispatched without findings or CI failure (lost on restart?) — "
                            if isinstance(exc, worktree.NoChangesError)
                            and feature.get("pr_url")
                            and not fix_findings.strip()
                            and not external_bounce_round
                            else ""
                        )
                    )
                    if missing_findings_note:
                        exc = worktree.NoChangesError(missing_findings_note + str(exc))
                    idle_s = self._timeout_idle_gap(fid, exc) if isinstance(exc, worktree.CoderTimeout) else None
                    if idle_s is not None:
                        exc = worktree.CoderTimeout(f"{exc}; last event {idle_s:.0f}s before timeout")
                    # The HOST killed the coder on its way down (`host_shutdown=True` on the
                    # error, protoAgent bd-eec0n), or the loop itself is stopping. Neither is
                    # a verdict on the coder or the provider: it used to be classified
                    # `transient`, spend a retry and sleep the backoff through the shutdown
                    # (protoAgent#5267). End the drive here and leave the card in progress
                    # for boot recovery. An error with no such attribute (an older host)
                    # takes the ordinary path below, as before.
                    host_down = _host_shutdown(exc)
                    stopping = self._shutting_down or self._stop.is_set()
                    if stopping or host_down:
                        log.info(
                            "[project_board] %s dispatch aborted by %s — no retry, no escalation; "
                            "the card stays in progress for boot recovery",
                            fid,
                            "host shutdown" if host_down else "shutdown",
                        )
                        if not feature.get("pr_url"):
                            # Save the tree and record where NOW, exactly as `stop()` does
                            # for a drive it cancels: this drive ends here and drops its
                            # `_inflight` entry, so `stop()` will not see the tree — and may
                            # never run at all, if the host kills the process first. A card
                            # with a PR keeps its tree on disk as before: its fix round
                            # resumes from the PR branch (or its kept integration checkout),
                            # never from a stranded one. (Cancelled mid-save by `stop()`, the
                            # entry is still there for it.)
                            try:
                                trail = await self._discard_tree(store, fid, repo, wt, branch, base=base, resume=True)
                                if trail:
                                    log.info(
                                        "[project_board] %s in-flight worktree on shutdown: %s — %s", fid, wt, trail
                                    )
                            except Exception:  # noqa: BLE001 — the tree stays on disk; the next dispatch saves it
                                log.warning(
                                    "[project_board] %s: could not save its worktree on shutdown: %s",
                                    fid,
                                    wt,
                                    exc_info=True,
                                )
                        self._inflight.pop(fid, None)
                        return
                    if await asyncio.to_thread(self._cancelled, store, fid):
                        # The cancel verb reaped the worktree under the coder (#175) and the
                        # dispatch/commit failed on it — that is the cancel, not a blockable
                        # failure on a closed card.
                        log.info("[project_board] %s dispatch ended by operator cancel: %s", fid, exc)
                        await self._end_cancelled_drive(store, fid, repo, wt, branch)
                        return
                    # #667: a no-commit NoChangesError carries no sight of what the coder
                    # said, so a DELIBERATE `BLOCKED-ON-<WORD>:` refusal looked identical to
                    # an empty run. Read the reply once here — the friction summary below
                    # names the refusal, and the NoChangesError handler routes it to its own
                    # `design` block (no retry, no climb) instead of the capability ladder.
                    if isinstance(exc, worktree.NoChangesError):
                        coder_refusal = _coder_refusal(result or "")
                    elif isinstance(exc, coder_seam.SolveRefused):
                        # Every best-of-k candidate refused the spec and a sibling upheld it after
                        # checking (see SolveRefused) — the same deliberate design block below.
                        coder_refusal = exc.refusal
                    else:
                        coder_refusal = ""
                    # Into the host's friction ledger, whatever happens to the card next: a
                    # drive's failure happens outside any agent turn, so nothing else records it.
                    fix_no_commit = isinstance(exc, worktree.NoChangesError) and bool(feature.get("pr_url"))
                    reply_tail = _coder_reply_tail(result or "", limit=200) if fix_no_commit else ""
                    no_change_reason = (
                        _coder_no_change_reason(result or "") if fix_no_commit and not coder_refusal else ""
                    )
                    if no_change_reason:
                        await self._comment(
                            store, fid, f"Fix round: coder judged no change needed — {no_change_reason}"
                        )
                    self._friction_drive_failure(
                        fid,
                        exc,
                        feature,
                        base=base,
                        branch=branch,
                        refusal=coder_refusal,
                        findings=fix_findings if fix_no_commit else None,
                        reply_tail=reply_tail,
                        no_change_reason=no_change_reason,
                    )
                    if await self._host_disk_failure(exc, repo):
                        # #801: the HOST is out of room, not the card — and the host says
                        # so itself (its free space, or a refused write), not just the
                        # error's text. No retry and no tier
                        # climb (both fail the same way on the same disk), and no terminal
                        # block: the card goes back to ready under a `host-disk` hold the
                        # loop releases itself once space is freed. Like every drive-side
                        # block, never over a card someone moved meanwhile (#398).
                        if await self._block_or_stand_aside(
                            store,
                            fid,
                            f"{host_disk.HOLD_REASON_PREFIX}{exc}",
                            category=HOST_DISK_CLASS,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                        ):
                            await self._host_disk_hold(store, feature, repo)
                            if not isinstance(exc, worktree.EnvironmentPreparationError):
                                # As on any block: save what the tree holds, then remove it (#405).
                                await self._discard_tree(store, fid, repo, wt, branch, base=base)
                            self._inflight.pop(fid, None)
                        return
                    if isinstance(exc, worktree.EnvironmentPreparationError):
                        if await self._block_or_stand_aside(
                            store,
                            fid,
                            str(exc),
                            category="environment-preparation",
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                        ):
                            self._inflight.pop(fid, None)
                        return
                    if isinstance(exc, worktree.StrandedWorkError):
                        # Stranded work that could not be saved to a branch (#405). Not a
                        # failure of this build — it never started — so no retry, no tier
                        # climb, and nothing reaped: that tree is the only copy. The loop's
                        # own non-healing class, so the blocked sweep tells the operator once,
                        # with the paths and the reason saving failed. Like every drive-side
                        # block, never over a card someone moved meanwhile (#398).
                        log.warning("[project_board] %s blocked (%s): %s", fid, STRANDED_WORK_CLASS, exc)
                        if await self._block_or_stand_aside(
                            store,
                            fid,
                            str(exc),
                            category=STRANDED_WORK_CLASS,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                        ):
                            self._inflight.pop(fid, None)
                        return
                    if isinstance(exc, coder_seam.OracleMissingCommand):
                        project = self._project_name(feature)
                        # Not PREFLIGHT_BLOCK_PREFIX: restart recovery re-adopts blocks with that
                        # prefix as preflight holds, which a clean preflight then releases.
                        reason = (
                            f"acceptance oracle could not run — infrastructure failure for project {project!r}: "
                            f"command `{exc.test_cmd}` (exit {exc.returncode})\n{exc.output}\n"
                            + _missing_gate_command_hint(project, exc.test_cmd, exc.output)
                        )
                        if not await self._block_or_stand_aside(
                            store,
                            fid,
                            reason,
                            category=ORACLE_MISSING_CLASS,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                        ):
                            return
                        kept_wt, kept_branch = exc.kept if exc.kept is not None else (wt, branch)
                        await self._keep_tree_for_salvage(
                            store, fid, repo, kept_wt, kept_branch, base=base, missing_command=True
                        )
                        self._inflight.pop(fid, None)
                        return
                    if isinstance(exc, coder_seam.OracleTimeout):
                        # #459: the acceptance ORACLE can't finish, whatever the candidates
                        # do. So no tier climb (a stronger model times out the same way), and
                        # no `transient` class: the sweep would unblock the card to spend its
                        # whole budget again. It blocks at once, for a human, under its own
                        # class. When the oracle was the gate FALLBACK, the project's later
                        # cards skip solve() too, rather than each paying for the discovery.
                        await self._record_oracle_timeout(feature, exc)
                        reason = str(exc)
                        log.warning("[project_board] %s blocked (%s): %s", fid, ORACLE_TIMEOUT_CLASS, reason)
                        if not await self._block_or_stand_aside(
                            store,
                            fid,
                            reason,
                            category=ORACLE_TIMEOUT_CLASS,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                        ):
                            return
                        # #538: a timeout is not a verdict on the CODE — the build it judged is
                        # often green (bd-b4pr: a dependency bump whose build and tests passed).
                        # So, alone among the block classes, KEEP the worktree instead of
                        # `_discard_tree`ing it, and point the operator at the salvage that can
                        # publish it. Nothing reaps it meanwhile: the health sweep's reaper only
                        # takes done/cancelled/gone trees, and `oracle-timeout` is not self-
                        # healing, so the blocked sweep neither requeues nor removes it — it waits
                        # for a human to salvage or cancel (the same keep-the-tree stance the
                        # closed-source-issue guard takes, protoAgent#3832).
                        #
                        # The solve offload reaps its OWN candidate trees, so the drive's `wt`
                        # is None here — the surviving tree is the ONE candidate dispatch() kept,
                        # handed up on `exc.kept` (path, branch). Name exactly it; never scan for
                        # a stale `feat-<fid>` an earlier run left (#538).
                        kept_wt, kept_branch = exc.kept if exc.kept is not None else (wt, branch)
                        await self._keep_tree_for_salvage(store, fid, repo, kept_wt, kept_branch, base=base)
                        self._inflight.pop(fid, None)
                        return
                    if isinstance(exc, worktree.WorktreeMissing):
                        # The tree was removed under the drive (#461). Nothing to retry on,
                        # escalate or publish: fail the drive clearly. `transient`, so the
                        # blocked sweep requeues it for a fresh build (a card with a PR
                        # resumes its branch) — and tells the operator if it keeps happening.
                        log.warning("[project_board] %s blocked (worktree missing): %s", fid, exc)
                        if await self._block_or_stand_aside(
                            store, fid, str(exc), category="transient", repo=repo, wt=None, branch=branch, pr_url=pr_url
                        ):
                            self._inflight.pop(fid, None)
                        return
                    if isinstance(exc, coder_seam.SolveRefused) and coder_refusal:
                        # Every candidate refused with no diff, and at least one did so after
                        # being asked to check a sibling's refusal: the claim held up, so a
                        # stronger tier would refuse the same gap. Block once for the project
                        # manager (design class, no climb, no retry). The solve offload already
                        # reaped its candidate trees.
                        reason = (
                            missing_findings_note
                            + f"every coder attempt refused the spec (deliberate design block, no PR): {coder_refusal}"
                        )
                        log.warning(
                            "[project_board] %s blocked (%s — all candidates refused, no tier climb, no retry): %s",
                            fid,
                            DESIGN_BLOCK_CLASS,
                            reason,
                        )
                        if await self._block_or_stand_aside(
                            store,
                            fid,
                            reason,
                            category=DESIGN_BLOCK_CLASS,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                        ):
                            self._inflight.pop(fid, None)
                        return
                    # #753: a timed-out dispatch's tree is recorded on the card BEFORE anything
                    # below can discard it or block/park the card, and every block that follows
                    # names that tree and the coder's last output (on lines after the first, so
                    # the reason's leading `coder timed out after …` text is unchanged).
                    timeout_detail = ""
                    if isinstance(exc, worktree.CoderTimeout):
                        await self._record_timeout_worktree(store, fid, wt, branch)
                        timeout_detail = self._timeout_block_detail(fid, wt)
                    policy = classify(str(exc))
                    # A PROVIDER failure is only ever the dispatch's own. The same words in a
                    # reviewer's gap, a failing test's output or a `gh` error say nothing
                    # about the coder's provider — a gap quoting `model_not_found` would
                    # otherwise mark a working provider down and block the card (#420 review).
                    # Such text is re-classified WITHOUT the provider rule, so it lands in the
                    # class it would otherwise have had (a `502 … timeout` stays transient).
                    dispatch_error = str(exc).startswith("coder dispatch failed")
                    if policy.category == "provider_unavailable" and not dispatch_error:
                        policy = classify(str(exc), provider_rules=False)
                    provider_failure = provider_failure_category(exc) is not None
                    # A dispatch that failed on a fix round's KEPT worktree left it untouched:
                    # its files hold the implementation and the feedback says so. Whatever
                    # re-dispatches next — a sibling, or the same provider after a backoff —
                    # continues THAT round on THAT worktree, never a rebuild over it.
                    keep_for_retry = reusing and wt is not None and dispatch_error
                    # Empty result (#198, retry policy #2991): a dispatch that COMPLETED
                    # with no worktree diff AND no tool-call activity is its own failure
                    # class — the coder connected but never executed. That is often a
                    # transient ACP hiccup, so the first occurrence at a tier retries
                    # ONCE on the SAME tier with the same prompt BEFORE any failure is
                    # counted (pre-escalation: the ladder is not consulted, no escalation
                    # attempt spent). Only when the retry ALSO comes back empty is the
                    # failure recorded — with the ACP stop-reason the monitor tap stashed
                    # (the WHY the retro and drawer show) — and the normal escalation
                    # ladder proceeds (single coder / ladder top → blocked, reason naming
                    # the class + evidence).
                    if isinstance(exc, worktree.NoChangesError):
                        had_tools, stop = self._empty_result_signals(fid)
                        ext_head = round_start[: store_mod.SHORT_SHA_LEN] if round_start else ""
                        external_decline = (
                            had_tools
                            and ext_head
                            and (
                                f"{store_mod.LABEL_EXTERNAL_REVIEW_BOUNCED_PREFIX}{ext_head}"
                                in (feature.get("labels") or [])
                            )
                        )
                        # #667: a DELIBERATE refusal — the coder ended with `BLOCKED-ON-<WORD>:
                        # <why>` and opened no PR, judging the spec unbuildable as written. A
                        # stronger model refuses the same gap, so there is no ladder to climb
                        # and no empty-result retry to spend: block ONCE for the operator under
                        # the `design` class (not self-healing), the reason quoting the marker
                        # line plus the rest of its paragraph. Preserve #653's external-finding
                        # decline when tools ran on the stamped head: its reason lets the operator
                        # rule the finding out of scope with --override-review.
                        if coder_refusal and not external_decline:
                            reason = (
                                missing_findings_note
                                + f"coder refused (deliberate design block, no commit, no PR): {coder_refusal}"
                            )
                            log.warning(
                                "[project_board] %s blocked (%s — coder refused, no tier climb, no retry): %s",
                                fid,
                                DESIGN_BLOCK_CLASS,
                                reason,
                            )
                            if await self._block_or_stand_aside(
                                store,
                                fid,
                                reason,
                                category=DESIGN_BLOCK_CLASS,
                                repo=repo,
                                wt=wt,
                                branch=branch,
                                pr_url=pr_url,
                            ):
                                # Nothing was committed, so the tree holds no unpushed work —
                                # save first all the same (#405), then reap like the other blocks.
                                await self._discard_tree(store, fid, repo, wt, branch, base=base)
                                self._inflight.pop(fid, None)
                            return
                        # Ordinary no-change or external decline: fold the reply tail into the exc so the
                        # block reason and the escalation's attempt note say what the coder
                        # actually said (the gate-red tail idiom). An EMPTY reply changes
                        # nothing — today's "coder produced no commits…" message stands verbatim.
                        # Done AFTER classify()/provider_failure above (which ran on the clean
                        # message, #420) so coder prose can never be re-read into a provider class.
                        tail = _coder_reply_tail(result or "")
                        if tail:
                            exc = worktree.NoChangesError(f"{exc}. Coder's final message (tail): {tail}")
                        if not had_tools:
                            n = await self._budget_get(store, fid, "empty-result", feature) + 1
                            await self._budget_set(store, fid, "empty-result", n)
                            evidence = (
                                f"empty coder reply — no diff, no tool calls (stop_reason={stop or 'none reported'})"
                            )
                            if n < self.empty_result_max:
                                # The same_tier_retry marker on the attempt comment is how
                                # the retro tells this retry from an escalation: the tier
                                # is unchanged and no failure is counted yet.
                                try:
                                    await asyncio.to_thread(
                                        store.record_attempt,
                                        fid,
                                        tier=tier or await asyncio.to_thread(store.current_tier, fid),
                                        outcome=f"empty_result: {evidence} — same_tier_retry (pre-escalation)",
                                    )
                                except Exception:  # noqa: BLE001 — attempt bookkeeping must never mask the verdict
                                    log.warning(
                                        "[project_board] %s empty_result attempt record failed", fid, exc_info=True
                                    )
                                log.info(
                                    "[project_board] %s Retrying on same tier (empty reply) %d/%d — "
                                    "no failure counted: %s",
                                    fid,
                                    n,
                                    self.empty_result_max,
                                    evidence,
                                )
                                continue
                            # The same-tier retry also returned empty — NOW it is a coder
                            # failure: record it, then let the normal ladder climb.
                            reason = (
                                missing_findings_note
                                + f"empty_result: {evidence} — {n} occurrence(s), same-tier retry exhausted"
                            )
                            try:
                                await asyncio.to_thread(
                                    store.record_attempt,
                                    fid,
                                    tier=tier or await asyncio.to_thread(store.current_tier, fid),
                                    outcome=reason,
                                )
                            except Exception:  # noqa: BLE001 — attempt bookkeeping must never mask the verdict
                                log.warning("[project_board] %s empty_result attempt record failed", fid, exc_info=True)
                            await self._budget_reset(store, fid, "empty-result")  # a climb gets its own retry window
                            if escalation_on:
                                nxt = await asyncio.to_thread(store.escalate, fid, reason[:200])
                                if nxt:
                                    log.info(
                                        "[project_board] %s escalating %s→%s (empty-reply retry exhausted): %s",
                                        fid,
                                        tier,
                                        nxt,
                                        evidence,
                                    )
                                    tier = nxt
                                    retries = 0
                                    timeout_note = ""  # a new rung: an older timeout note is stale
                                    spent_here.clear()  # a NEW rung has its own providers (#362)
                                    refused_here.clear()
                                    reset_here.clear()
                                    # Fresh per-tier budgets on the climb — mirrors the
                                    # shared capability-escalation path below.
                                    await self._budget_reset(
                                        store, fid, "goal-fix", "gate-fix", "req-fix", "ledger-only"
                                    )
                                    continue
                            if exclusive:
                                reason += f"; routing.exclusive [{', '.join(exclusive)}] exhausted"
                            log.warning("[project_board] %s blocked (%s)", fid, reason)
                            if not await self._block_or_stand_aside(
                                store, fid, reason, repo=repo, wt=wt, branch=branch, pr_url=pr_url
                            ):
                                return
                            # Saving what the tree holds first: a terminal block can land on a finished,
                            # committed implementation (a push GitHub refused), and removing the tree used
                            # to take it along (#405).
                            await self._discard_tree(store, fid, repo, wt, branch, base=base)
                            self._inflight.pop(fid, None)
                            return
                        # #653: after tool activity, a no-commit fix round from an EXTERNAL bounce is
                        # the coder DECLINING the finding, not a failed attempt. The card carries
                        # this card's `ext-review-bounced:<sha>` stamp (reconcile's
                        # `_record_external_bounce`) for the head the round resumed (`round_start`),
                        # and the round ended on that very head with nothing new — so the coder read
                        # the finding and chose not to act. A stronger model would decline the same
                        # finding, so there is no ladder to climb: block ONCE for the operator on the
                        # FIRST occurrence — no attempt counted, no tier climb, no retry. The operator
                        # then either pushes a fix by hand or rules the finding out of scope
                        # (`board_unblock_feature --override-review`, audited in `unblock_side_effects`).
                        # Internal-gate and CI-fix no-commit rounds carry no such stamp for the current
                        # head, so they fall through and keep today's escalation ladder unchanged.
                        if external_decline:
                            pr = str(feature.get("pr_url") or pr_url or "").strip()
                            reason = (
                                missing_findings_note
                                + f"{EXTERNAL_FINDING_DECLINED_REASON} — {pr or '(PR url unknown)'}"
                            )
                            coder_reason = _declined_coder_reason(result)
                            if coder_reason:
                                reason += f"\n\ncoder: {coder_reason}"
                            log.warning(
                                "[project_board] %s blocked (external finding declined — no tier climb, no retry): %s",
                                fid,
                                reason,
                            )
                            if await self._block_or_stand_aside(
                                store,
                                fid,
                                reason,
                                category="terminal",
                                repo=repo,
                                wt=wt,
                                branch=branch,
                                pr_url=pr_url,
                            ):
                                # Nothing new was committed, so the tree holds no unpushed work — save
                                # first all the same (#405), then reap it like the other terminal blocks.
                                await self._discard_tree(store, fid, repo, wt, branch, base=base)
                                self._inflight.pop(fid, None)
                            return
                    # A capability failure = the coder didn't deliver (no diff / dispatch
                    # error / timed out). Those are NOT transient-retried (re-running the
                    # same coder won't help) — they escalate a tier or block. Only true
                    # infra failures (push/fetch/gh network/rate-limit) get the backoff.
                    # A dispatch failure is a capability failure ONLY when the classifier
                    # does not recognize it as transient. A rate limit / session limit /
                    # network blip inside "coder dispatch failed: …" is the PROVIDER
                    # refusing the call, not the coder failing the task — escalating on
                    # it burned the whole tier ladder in ten seconds (three attempts,
                    # three tiers, a block; 2026-08-28, bd-cwpv.12/.16) and left `tier:`
                    # labels that misrouted the card when it was requeued after the reset.
                    dispatch_failed = str(exc).startswith("coder dispatch failed") and not policy.retryable
                    capability = (
                        isinstance(exc, (worktree.NoChangesError, worktree.CoderTimeout, coder_seam.SolveExhausted))
                        or dispatch_failed
                        or str(exc).startswith("goal verification failed")
                        or str(exc).startswith("requirements unresolved")
                    )
                    # A capability failure that happened BEFORE the model could influence
                    # the result (a seam/adapter refusal, a missing delegate, a
                    # non-TappedResult reply, or a timeout before the first token) is NOT a
                    # model-capability ceiling — a stronger model can't clear it. The ladder
                    # used to escalate on it anyway, burning smart→reasoning→opus in seconds
                    # with no model work and leaving a `tier:opus` label that misrouted the
                    # card's next real build (bd-cwpv). Decide it from the classifier's seam
                    # signature AND the dispatch-lifecycle evidence (did a tool call, thought
                    # or non-zero token usage reach the ring buffer — streamed text alone does
                    # not count, an adapter talks on that channel too, #422): a recognised seam
                    # failure with no model activity is pre-model. Fail-safe — an unreadable
                    # snapshot reads as "model not reached", so an ambiguous dispatch failure
                    # blocks for triage rather than climbing an expensive ladder (#339).
                    pre_model = capability and is_pre_model_dispatch_failure(
                        str(exc), model_reached=self._dispatch_reached_model(fid)
                    )
                    # 1. Transient infra → back off and retry the SAME tier (a re-dispatch
                    #    off the latest base also clears a merge conflict).
                    # 0.5 PROVIDER failure with a sibling left to try at this rung → switch
                    #     provider IMMEDIATELY. For a spent quota (#362): sleeping 60s to
                    #     re-dispatch the same exhausted provider, five times, then blocking
                    #     the card, is what this replaces. For a provider that can't serve
                    #     its model at all (#420): climbing a rung is what this replaces — a
                    #     retired model burned the whole ladder, re-picked at every rung it
                    #     was listed on, while a working sibling sat one entry over. Neither
                    #     says anything about the model's ability, so neither may spend the
                    #     retry budget or the capability ladder. A refusing provider is also
                    #     MARKED, so the next card starts on a live sibling instead.
                    if policy.category == "rate_limit":
                        reset = _text_reset(str(exc), now=time.time())
                        if reset is not None:
                            reset_here[coder_name] = min(reset, reset_here.get(coder_name, reset))
                    if provider_failure:
                        spent_here.add(coder_name)
                        if policy.category == "provider_unavailable":
                            refused_here.add(coder_name)
                            mark_provider_down(coder_name)
                        target = rotation_target(policy.category, siblings, sib, spent_here, usage=rung_usage)
                        if target is not None:
                            if keep_for_retry:
                                keep_wt = True
                            log.info(
                                "[project_board] %s %s on %s — switching to %s at the same rung "
                                "(no backoff, no tier climb): %s",
                                fid,
                                policy.category,
                                coder_name,
                                siblings[target],
                                str(exc)[:120],
                            )
                            sib = target
                            continue
                    if policy.retryable and not capability and retries < policy.max_attempts - 1:
                        retries += 1
                        if keep_for_retry:
                            keep_wt = True
                        log.info(
                            "[project_board] %s %s — retry %d/%d in %ss: %s",
                            fid,
                            policy.category,
                            retries + 1,
                            policy.max_attempts,
                            policy.base_delay_s,
                            exc,
                        )
                        await asyncio.sleep(policy.base_delay_s)
                        continue
                    # 1.2 A QUOTA failure whose backoff is spent, with a sibling it skipped only
                    #     because that one is MARKED as refusing its model (#420) → give the
                    #     marked one its real attempt before blocking. The mark may be stale
                    #     (the operator repointed that delegate), and the card was about to
                    #     block anyway, so this can only help: it either serves, refuses (and
                    #     1.4 says so truthfully), or rate-limits too.
                    if provider_failure and policy.category == "rate_limit":
                        target = rotation_target(
                            policy.category, siblings, sib, spent_here, ignore_marks=True, usage=rung_usage
                        )
                        if target is not None:
                            if keep_for_retry:
                                keep_wt = True
                            log.info(
                                "[project_board] %s rate_limit backoff spent on %s — trying %s, marked as "
                                "refusing its model, before blocking: %s",
                                fid,
                                coder_name,
                                siblings[target],
                                str(exc)[:120],
                            )
                            sib = target
                            continue
                    # 1.4 No provider at this rung can take the card, and the last one REFUSED
                    #     its model (#420) → block, no tier climb. Every sibling has now
                    #     failed this card with a provider failure (rotation above ran out),
                    #     and what the block says depends on how they failed — decided from
                    #     what happened on THIS card, never from marks:
                    #     • every one REFUSED its model → a config problem (a delegate pinned to
                    #       a retired model, a plan that refuses it, a client too old). A
                    #       stronger rung can't fix that, only hide it behind a pricier model
                    #       the operator never learns about. `dispatch-infra`: notify, don't
                    #       auto-heal, leave the tier posture as real model work left it.
                    #     • some were only RATE-LIMITED → the rung will have capacity again, so
                    #       block as `rate_limit`, which the blocked sweep heals on its own.
                    #     Decided from the message, not #339's model-reached evidence: the
                    #     provider refusing the model IS the proof it never ran.
                    if provider_failure and policy.category == "provider_unavailable":
                        rung = list(dict.fromkeys(siblings))
                        refused = [s for s in rung if s in refused_here]
                        limited = [s for s in rung if s not in refused_here]
                        if not limited:
                            category = PRE_MODEL_DISPATCH_CLASS
                            reason = (
                                f"provider unavailable — every coder at the {tier or 'default'} rung "
                                f"({', '.join(refused)}) refused its model; repoint the delegate at a live "
                                f"model or add a working sibling to the rung (no tier climb): {exc}"
                            )
                        else:
                            category = "rate_limit"
                            reason = (
                                f"rate_limit: {', '.join(limited)} rate-limited and {', '.join(refused)} "
                                f"refused its model — no coder at the {tier or 'default'} rung can take the "
                                f"card right now (no tier climb): {exc}"
                            )
                        if category == "rate_limit":
                            reason = await asyncio.to_thread(self._reset_block_reason, reason, limited, reset_here)
                        log.warning("[project_board] %s blocked (%s, tier untouched): %s", fid, category, reason)
                        if not await self._block_or_stand_aside(
                            store, fid, reason, category=category, repo=repo, wt=wt, branch=branch, pr_url=pr_url
                        ):
                            return
                        # Saving what the tree holds first: a terminal block can land on a finished,
                        # committed implementation (a push GitHub refused), and removing the tree used
                        # to take it along (#405).
                        await self._discard_tree(store, fid, repo, wt, branch, base=base)
                        self._inflight.pop(fid, None)
                        return
                    # 1.5 Pre-model dispatch/infra failure → block DIRECTLY for triage, no
                    #     tier climb. This is not an escalation: `store.escalate` is never
                    #     called, so no `tier:`/`attempt:` label is added and no ladder
                    #     budget is spent. It blocks under the `dispatch-infra` class the
                    #     blocked sweep never auto-heals, so the operator is notified with the
                    #     original infra evidence. An operator unblock (store.clear_blocked)
                    #     drops the class and leaves the card's `tier:` labels alone: the
                    #     incident added none, so the next build resumes the tier the card
                    #     had earned, or its difficulty-selected one (#339).
                    if pre_model:
                        reason = f"pre-model dispatch failure — infra triage, no tier climb: {exc}" + timeout_detail
                        log.warning(
                            "[project_board] %s blocked (pre-model dispatch — no model work, tier untouched): %s",
                            fid,
                            exc,
                        )
                        if not await self._block_or_stand_aside(
                            store,
                            fid,
                            reason,
                            category=PRE_MODEL_DISPATCH_CLASS,
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                        ):
                            return
                        # Saving what the tree holds first: a terminal block can land on a finished,
                        # committed implementation (a push GitHub refused), and removing the tree used
                        # to take it along (#405).
                        await self._discard_tree(store, fid, repo, wt, branch, base=base)
                        self._inflight.pop(fid, None)
                        return
                    # 1.7 A card whose FRESH builds keep timing out → PARK it, and hand its split to
                    #     the board's own agent (#378). A repeated timeout is a SIZE signal: no diff,
                    #     no CI output, so neither a stronger rung nor a rebuild has anything new to
                    #     work with (on a ladder, the first timeout's climb already carried #146's
                    #     timeout context). Only a timeout that IS that signal counts:
                    #     • one that reached the model — a pre-first-token timeout is infra, and 1.5
                    #       above has already blocked it, uncounted;
                    #     • on a fresh build — a fix round (a kept worktree, or a card whose PR is
                    #       open) is fixing a card that already BUILT in one dispatch, so it is not
                    #       too wide. It takes the ordinary path below. Parked, it would ask to split
                    #       a card with an open PR, and the split's cancel would close that PR.
                    #     The count is durable (a `budget:` label, so a restart can't reset it) and
                    #     is cleared when a build reaches review or an operator unblocks the park.
                    #     Counting it here, before the climb/block fork, is what lets bd-sxxf's shape
                    #     — timed out, climbed, timed out again — reach the threshold at all. The ask
                    #     used to wait for the ladder to run out, beside a self-healing `transient`
                    #     block: a three-rung ladder timed out three times before it asked, and the
                    #     sweep then rebuilt the card twice more, racing its own split.
                    if isinstance(exc, worktree.CoderTimeout) and not reusing and not feature.get("pr_url"):
                        if idle_s is not None and idle_s >= self.provider_stall_idle_s:
                            stalls = await self._budget_get(store, fid, "provider-stall")
                            if stalls < self.provider_stall_max:
                                await self._budget_set(store, fid, "provider-stall", stalls + 1)
                                reason = (
                                    f"{PROVIDER_STALL_CLASS}: {exc}; same-tier retry "
                                    f"{stalls + 1}/{self.provider_stall_max}"
                                )
                                await self._comment(store, fid, reason)
                                await asyncio.sleep(classify(PROVIDER_STALL_CLASS).base_delay_s)
                                continue
                        # #753: the card's first timeout earns its next dispatch (the retry or
                        # climb below, or the rebuild after a park/block) 1.5x the budget that
                        # just expired — once per card. Recorded before the park so a card
                        # parked on this timeout still gets the longer run after an unblock.
                        await self._raise_coder_timeout_once(store, feature)
                        timeouts = await self._budget_get(store, fid, "timeout") + 1
                        await self._budget_set(store, fid, "timeout", timeouts)
                        threshold = self._too_wide_threshold(feature)  # 0 = never park (block as before)
                        if threshold and timeouts >= threshold:
                            # Parking blocks the card and files its split — never over a card
                            # someone else has moved on (#398): a held card is not re-blocked
                            # as too wide, and no split is filed for it.
                            moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid)
                            if moved_to:
                                await self._stand_aside(
                                    store,
                                    fid,
                                    moved_to,
                                    repo=repo,
                                    wt=wt,
                                    branch=branch,
                                    pr_url=pr_url,
                                    why=f"it then timed out ({str(exc)[:200]}), and was not parked for a split",
                                )
                                return
                            await self._park_for_split(
                                store, fid, timeouts, exc, feature=feature, detail=timeout_detail
                            )
                            await self._discard_tree(store, fid, repo, wt, branch, base=base)  # save first (#405)
                            self._inflight.pop(fid, None)
                            return
                    elif isinstance(exc, worktree.CoderTimeout):
                        # #753: a fix round's timeout (kept worktree / open PR) is no size
                        # signal, but its next dispatch still gets the once-per-card raise.
                        await self._raise_coder_timeout_once(store, feature)
                    # 2. Capability failure + a ladder → climb a model tier (fresh budget).
                    if escalation_on and capability:
                        nxt = await asyncio.to_thread(store.escalate, fid, str(exc)[:200])
                        if nxt:
                            log.info("[project_board] %s escalating %s→%s: %s", fid, tier, nxt, exc)
                            # Keep the worktree ONLY across the escalation classes whose repair
                            # rounds explicitly retained it (#282): a goal-verify / requirement-
                            # ledger gate exhausts its keep-worktree fix budget with the VERIFIED
                            # impl still on disk and _ci_feedback seeded to "your work is already
                            # in this worktree". Carry that worktree into the escalated dispatch so
                            # the stronger tier sees the work and the feedback stays truthful.
                            # Anything else is a from-scratch build: the seeded feedback would lie
                            # about a worktree that no longer exists, so clear it (+ the prior diff)
                            # to keep prompt and worktree consistent.
                            keep_wt_class = str(exc).startswith(("goal verification failed", "requirements unresolved"))
                            timeout_note = ""  # a new rung: an older timeout note is stale
                            if keep_wt_class and wt is not None:
                                keep_wt = True  # reuse the verified worktree; _ci_feedback is truthful
                            elif isinstance(exc, worktree.CoderTimeout):
                                # A timeout carries NO diff and NO CI output, so the stronger tier
                                # would otherwise get a BYTE-IDENTICAL prompt — blind to the fact a
                                # prior attempt ran out of time and what it was doing when killed
                                # (#146). Lead the escalated dispatch with the ring buffer's timeout
                                # context — as a drive-local note, NOT `_ci_feedback`: this is a fresh
                                # build, so a max-mode/solve board fans out again at the new rung.
                                timeout_note = self._timeout_escalation_context(fid)
                                self._ci_feedback.pop(fid, None)  # fresh worktree ahead: no fix to carry
                                self._ci_prior_diff.pop(fid, None)  # a timeout produced no diff to echo back
                            else:
                                # Fresh worktree ahead — drop any gate-fix feedback describing the
                                # OLD worktree's files so the new build isn't told its work is on
                                # disk when it isn't.
                                self._ci_feedback.pop(fid, None)
                                self._ci_prior_diff.pop(fid, None)
                            tier = nxt
                            retries = 0
                            spent_here.clear()  # a NEW rung has its own providers (#362)
                            refused_here.clear()
                            reset_here.clear()
                            # Fresh goal-fix / local-gate / ledger budgets at the new tier —
                            # otherwise a tier that exhausted its retries hands the next
                            # (stronger) tier a spent budget, so it blocks on its first gap
                            # without a real shot.
                            await self._budget_reset(store, fid, "goal-fix", "gate-fix", "req-fix", "ledger-only")
                            continue
                    # 3. Terminal, or retries/ladder exhausted → Blocked.
                    log.warning("[project_board] %s blocked (%s): %s", fid, policy.category, exc)
                    # The class is passed, not re-derived from the reason text: the store's own
                    # classify() would read a refusal phrase quoted in a goal gap back into
                    # `provider-unavailable`, undoing the re-classification above.
                    reason = f"{policy.category}: {exc}"
                    if policy.category == "rate_limit":
                        reason = await asyncio.to_thread(
                            self._reset_block_reason,
                            reason,
                            list(spent_here - refused_here) or [coder_name],
                            reset_here,
                        )
                    if not await self._block_or_stand_aside(
                        store,
                        fid,
                        reason
                        + (f"; routing.exclusive [{', '.join(exclusive)}] exhausted" if exclusive else "")
                        + timeout_detail,
                        category=policy.category,
                        repo=repo,
                        wt=wt,
                        branch=branch,
                        pr_url=pr_url,
                    ):
                        return
                    # Saving what the tree holds first: a terminal block can land on a finished,
                    # committed implementation (a push GitHub refused), and removing the tree used
                    # to take it along (#405).
                    await self._discard_tree(store, fid, repo, wt, branch, base=base)
                    self._inflight.pop(fid, None)
                    return
                # Built + PR opened. The fleet PR-review pipeline reviews it on open;
                # only dispatch an explicit review when configured to (review_dispatch).
                log.info("[project_board] %s coder done (%d chars) → %s", fid, len(result or ""), pr_url)
                # #757: a pass whose prompt never carried the card's queued fix-round
                # findings (a resumed integration repair, or findings queued mid-pass) must
                # not hand the PR to review looking finished. Run the fix round on the same
                # tree, branch and PR first; the rebuilt prompt delivers the findings.
                if feature.get("pr_url") and await asyncio.to_thread(self._fix_feedback_undelivered, store, fid):
                    feedback_redispatches += 1
                    if feedback_redispatches > _FIX_FEEDBACK_REDISPATCH_MAX:
                        await self._block_or_stand_aside(
                            store,
                            fid,
                            "queued fix-round findings could not be delivered to the coder "
                            f"after {_FIX_FEEDBACK_REDISPATCH_MAX} re-dispatch(es) — needs triage: {pr_url}",
                            repo=repo,
                            wt=wt,
                            branch=branch,
                            pr_url=pr_url,
                            category="terminal",
                        )
                        self._inflight.pop(fid, None)
                        return
                    log.info(
                        "[project_board] %s fix-round feedback still pending after this pass — "
                        "re-dispatching on the same PR before review (%s)",
                        fid,
                        pr_url,
                    )
                    keep_wt = True
                    continue
                try:
                    await asyncio.to_thread(store.open_review, fid, pr_url=pr_url)
                except BoardError as exc:
                    # #398: a hand-off refused because the card is no longer this drive's —
                    # moved in the moment between the check above and this write. Live:
                    # the PM requeued a card mid-round, `open_review` refused (`expects
                    # in_progress, got 'ready'`), and the catch-all blocked it TERMINALLY,
                    # a card with an open PR and no new cause. The refusal names the state
                    # it found, so even an unreadable board cannot turn it back into a block.
                    moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid, str(exc))
                    if not moved_to:
                        raise  # still this drive's card: a real refusal, blocked below
                    await self._stand_aside(
                        store,
                        fid,
                        moved_to,
                        repo=repo,
                        wt=wt,
                        branch=branch,
                        pr_url=pr_url,
                        why="it finished and published, but the card had moved on",
                    )
                    return
                # Gate passed — reset the pre-PR budgets (goal-fix, local-gate, the
                # requirement ledger #113, and the empty-result count #198), and the timeout
                # count (#378): a card that built in one dispatch is demonstrably not too wide.
                await self._budget_reset(
                    store,
                    fid,
                    "goal-fix",
                    "gate-fix",
                    "req-fix",
                    "empty-result",
                    "ledger-only",
                    "timeout",
                    "provider-stall",
                )
                if self.review_gate:
                    # Blocking adversarial review (M5). May requeue the feature with
                    # findings injected — the next drive carries them in the prompt.
                    await self._review_gate(store, fid, pr_url, repo)
                elif self.review_dispatch:
                    await self._request_review(fid, pr_url)
                # Keep the worktree (a CI-fail bounce re-dispatches); reaping happens
                # on a terminal block above, and the coder subprocess is already reaped.
                self._inflight.pop(fid, None)  # built OK — not an interrupted build to reap
                return
        except asyncio.CancelledError:
            if self._shutting_down or self._stop.is_set():
                raise  # shutdown owns the reap (stop() sweeps _inflight)
            # An operator cancel stopped this drive mid-flight (#211): the coder
            # subprocess is already reaped by dispatch_coder's finally; close any PR
            # it opened, reap the worktree, leave the trail on the card — and end
            # quietly (the task completes, never a CancelledError in the loop log).
            log.info("[project_board] %s drive stopped by operator cancel", fid)
            await self._end_cancelled_drive(store, fid, repo, wt, branch, pr_url=pr_url)
        except BoardError as exc:
            if await asyncio.to_thread(self._cancelled, store, fid):
                # The card closed under us (open_review refused a cancelled card): a
                # cancel edge, not a block — and the PR it would have handed over is ours
                # to close.
                log.info("[project_board] %s cancelled under the drive: %s", fid, exc)
                await self._end_cancelled_drive(store, fid, repo, wt, branch, pr_url=pr_url)
                return
            log.warning("[project_board] %s blocked (board): %s", fid, exc)
            if await self._block_or_stand_aside(
                store, fid, str(exc), refusal=str(exc), repo=repo, wt=wt, branch=branch, pr_url=pr_url
            ):
                self._inflight.pop(fid, None)
        except Exception as exc:  # noqa: BLE001 — unexpected; block, don't crash the loop
            log.exception("[project_board] %s unexpected failure", fid)
            host_friction.record(
                f"coder drive crashed with an unexpected {type(exc).__name__}",
                f"card {fid}: {str(exc)[:500]}",
                severity="major",
                key=f"drive-crash|{type(exc).__name__}|{fid}",
            )
            if await self._block_or_stand_aside(
                store, fid, f"unexpected: {type(exc).__name__}: {exc}", repo=repo, wt=wt, branch=branch, pr_url=pr_url
            ):
                # Saving what the tree holds first: a terminal block can land on a finished,
                # committed implementation (a push GitHub refused), and removing the tree used
                # to take it along (#405).
                await self._discard_tree(store, fid, repo, wt, branch, base=base)
                self._inflight.pop(fid, None)

    def _coder_timeout_for(self, feature: dict) -> float | None:
        """The time budget for one coder dispatch of ``feature`` (#753) — the ONE place every
        dispatch site resolves it. The card's own ``coder_timeout_s`` when it carries one,
        else the board-wide ``coder_timeout_s``; then, when the card has earned its
        once-per-card raise (its first ``CoderTimeout``, see ``_raise_coder_timeout_once``),
        the larger of that and the raised value. ``None`` = unbounded (a global 0)."""
        base = self._base_coder_timeout(feature)
        raised = self._timeout_raise_s(feature)
        if raised and base:
            return max(base, raised)
        return base or None

    def _base_coder_timeout(self, feature: dict) -> float:
        """The card's own ``coder_timeout_s`` (a positive number), else the global one."""
        own = (feature or {}).get("coder_timeout_s")
        if own is None:
            own = coder_timeout_from_labels((feature or {}).get("labels"))
        try:
            own = float(own) if own is not None else 0.0
        except (TypeError, ValueError):
            own = 0.0
        return own if own > 0 and math.isfinite(own) else float(self.coder_timeout or 0)

    def _timeout_raise_s(self, feature: dict) -> float:
        """The raised timeout (seconds) ``feature`` earned with its first timeout, or 0.
        The loop's cache wins (a raise granted mid-drive, or a terminal reset), else the
        bead's durable `budget:timeout-raise-ms:<n>` label — the ``_budget_get`` order."""
        fid = (feature or {}).get("id")
        cache = self._budget_cache("timeout-raise-ms")
        if fid in cache:
            ms = cache[fid]
        else:
            ms = budgets_from_labels((feature or {}).get("labels")).get("timeout-raise-ms", 0)
        return ms / 1000.0 if ms else 0.0

    async def _raise_coder_timeout_once(self, store, feature: dict) -> None:
        """Grant ``feature`` its once-per-card raised coder timeout (#753): 1.5x the budget
        that just expired, for every later dispatch. A card that already holds a raise
        keeps it — a second timeout never raises again; from there the ordinary timeout
        policy (tier climb, the too-wide park at its threshold) carries on unchanged."""
        fid = feature["id"]
        if await self._budget_get(store, fid, "timeout-raise-ms", feature):
            return
        expired = self._base_coder_timeout(feature)
        if not expired:
            return  # unbounded: nothing expired that a raise could lengthen
        raised_ms = max(1, int(math.ceil(expired * 1.5 * 1000)))
        await self._budget_set(store, fid, "timeout-raise-ms", raised_ms)
        log.info(
            "[project_board] %s timed out at %ss — its next dispatch gets %ss (raised once per card)",
            fid,
            f"{expired:g}",
            f"{raised_ms / 1000:g}",
        )

    def _too_wide_threshold(self, feature: dict) -> int:
        difficulty = str(feature.get("difficulty", "")).strip().lower()
        return self.decompose_after_timeouts_by_difficulty.get(difficulty, self.decompose_after_timeouts)

    async def _park_for_split(
        self, store, fid: str, timeouts: int, exc: Exception, *, feature: dict | None = None, detail: str = ""
    ) -> None:
        """Park a card whose fresh builds keep timing out, and hand its split to the board's
        own agent (#378) — in the one order that is safe:

        1. FILE the decompose task. ``request_decomposition`` leaves it in backlog, where the
           puller cannot see it, and returns the task still open for this card (new, or filed
           earlier), or None.
        2. PARK the card under ``too-wide`` — never auto-healed; an operator unblock resets the
           count — with a reason built from what step 1 returned: it names the task, or says
           plainly that none was filed and what to do instead. (Building the reason before the
           ask told a card re-parked after an operator requeue that a split was on its way
           when none had been filed.)
        3. RELEASE the task, only now: the agent that picks it up ends by cancelling this card,
           which must never be found still in flight."""
        # Some cards are never split (#585): a RELEASE CHORE (chore: release …, or only
        # version/lockfile files) has no buildable slices, and a DECOMPOSE TASK split again
        # is a loop (the timed-out decompose that motivated this). Block them with a PLAIN
        # timeout reason and skip the split entirely — the fix is a longer coder budget, not
        # more slices. TOO_WIDE_CLASS keeps the park out of the self-healing sweep and makes
        # an operator unblock reset the timeout count, exactly what the reason asks for.
        feat = feature
        if feat is None:
            try:
                feat = await asyncio.to_thread(store.get_feature, fid) or {}
            except Exception:  # noqa: BLE001 — an unreadable card is treated as splittable
                feat = {}
        no_split = store_mod.no_decompose_reason(str(feat.get("title") or ""), feat.get("files_to_modify") or [])
        if no_split:
            reason = (
                f"timed out {timeouts}x; not split: {no_split}; raise coder_timeout_s and unblock it "
                f"(unblocking resets its timeout count): {exc}"
            ) + detail
            log.warning(
                "[project_board] %s timed out %dx — blocked as too wide, NOT split (%s)", fid, timeouts, no_split
            )
            await asyncio.to_thread(self._flag_blocked, store, fid, reason, category=TOO_WIDE_CLASS)
            return
        ask = getattr(store, "request_decomposition", None)  # older/stub store: skip
        try:
            learned = self._timeout_escalation_context(fid)
        except Exception:  # noqa: BLE001 — timeout context must never prevent the park
            learned = ""
        task = None
        if callable(ask):
            try:
                inspect.signature(ask).bind(fid, timeouts=timeouts, learned=learned)
            except (TypeError, ValueError):  # older/stub or uninspectable store: retain the old call
                task = await asyncio.to_thread(ask, fid, timeouts=timeouts)
            else:
                task = await asyncio.to_thread(ask, fid, timeouts=timeouts, learned=learned)
        task_id = str((task or {}).get("id") or "")
        retry = "raise coder_timeout_s and unblock it (unblocking resets its timeout count)"
        if task_id:
            reason = (
                f"too wide to build in one dispatch — timed out {timeouts}x; parked while this agent splits "
                f"it into slices ({task_id}). No tier climb and no auto-retry; to retry it whole instead, "
                f"{retry}: {exc}"
            )
        else:
            reason = (
                f"too wide to build in one dispatch — timed out {timeouts}x, and NO split task was filed (one "
                f"was requested for this card before, or the store refused): split it by hand, or {retry}: {exc}"
            )
        reason += detail  # #753: the timed-out tree and the coder's last output
        log.warning(
            "[project_board] %s timed out %dx on fresh builds — parked as too wide (%s)",
            fid,
            timeouts,
            f"split task {task_id}" if task_id else "no split task filed",
        )
        # Keep the exception in the diagnostic reason: TOO_WIDE_CLASS tells
        # _flag_blocked this park is an outcome, not a second machinery failure (#556).
        await asyncio.to_thread(self._flag_blocked, store, fid, reason, category=TOO_WIDE_CLASS)
        release = getattr(store, "mark_ready", None)
        if task_id and str(task.get("board_state") or "backlog") == "backlog" and callable(release):
            try:
                await asyncio.to_thread(release, task_id)
            except Exception:  # noqa: BLE001 — the park stands; a human can promote the task
                log.warning(
                    "[project_board] %s split task %s is filed but the Ready gate refused it — it waits in backlog",
                    fid,
                    task_id,
                    exc_info=True,
                )
                try:
                    await asyncio.to_thread(
                        store.comment,
                        fid,
                        f"split task {task_id} is filed but NOT ready — the Ready gate refused it; promote it by hand",
                    )
                except Exception:  # noqa: BLE001 — the trail is best-effort
                    log.debug("[project_board] %s split-task comment failed", fid, exc_info=True)

    # ── operator cancel during a drive (#211) ────────────────────────────────
    @staticmethod
    def _cancelled(store, fid: str) -> bool:
        """Is the card ``cancelled`` NOW? A fresh store read at the PR seam — fail OPEN
        (a read failure is not a cancel): the drive then proceeds exactly as before."""
        try:
            f = store.get_feature(fid)
        except Exception:  # noqa: BLE001 — BoardError, a fake store without the read
            return False
        return bool(f) and str(f.get("board_state") or "") == "cancelled"

    # ── a card moved under a live drive (#398) ───────────────────────────────
    # A drive owns its card only while the card is in_progress. Anyone else can move it on
    # while the coder works: a human hold (which projects as `blocked`), `mark_done`, a
    # cancel, a requeue. The move is the NEWER decision, so every edge where the drive would
    # change the card (block it, retry it, publish it, hand it to review) first asks whether
    # the card is still its own, and a drive that has lost its card stands aside instead:
    # it leaves the trail, keeps its work, and changes nothing. Live, the hand-off was the
    # one place that did NOT ask — `bd-p8ft` was requeued mid-round, and the drive blocked
    # it terminally on "open_review expects in_progress, got 'ready'", with an open PR.

    # The state a refused `open_review` names — the drive's one move it learns of by being
    # told no, and so the one it can still read when the board itself cannot be (#398).
    _REFUSED_STATE_RE = re.compile(r"expects in_progress, got '([a-z_]+)'")
    # A moved card the build still publishes for: a requeued card's next round resumes the
    # PR (so the work is kept, not rebuilt over), and an unreadable card is left for the
    # hand-off to settle. Any other move — held, done, cancelled, in review elsewhere —
    # gets no PR from a build that is no longer its own.
    _PUBLISH_THROUGH_MOVES = frozenset({"ready", "unknown"})
    # The drive's own fix budgets. A drive that stands aside resets them: whoever moved the
    # card decides the next round, and that round starts fresh rather than inheriting the
    # attempts an interrupted build spent (#398).
    _DRIVE_FIX_BUDGETS = ("goal-fix", "gate-fix", "req-fix", "empty-result", "ledger-only")

    @staticmethod
    def _moved_under_drive(store, fid: str, refusal: str = "") -> str:
        """Where the card went, if this drive no longer owns it — ``""`` while it still does.

        Owned means ``in_progress``: a hold on an in_progress card projects as ``blocked``,
        so it reads as moved too. ``cancelled`` is returned like any move; the caller routes
        it to the cancel edge, which also closes a PR.

        FAILS TOWARD NOT OVERWRITING. An unreadable card is never assumed to be the drive's
        own: blocking or retrying it could overwrite a decision the drive cannot see, which
        is the original incident. A refused hand-off names the state it found, so that is
        used; with nothing to go on the answer is ``unknown``, and the drive stands aside —
        a card left in_progress with no drive is the sweep's to reconcile. Only a store with
        NO read at all (a stub) or a row with no state reads as still owned."""
        read = getattr(store, "get_feature", None)
        if read is None:
            return ""
        try:
            f = read(fid)
        except Exception:  # noqa: BLE001 — BoardError, a timed-out `br`: the card is unknowable
            m = DriveMixin._REFUSED_STATE_RE.search(refusal or "")
            return m.group(1) if m else "unknown"
        state = str((f or {}).get("board_state") or "")
        return "" if state in ("", "in_progress") else state

    def _friction_drive_failure(
        self,
        fid: str,
        exc: BaseException,
        feature: dict,
        *,
        base: str = "",
        branch=None,
        refusal: str = "",
        findings: str | None = None,
        reply_tail: str = "",
        no_change_reason: str = "",
    ) -> None:
        """Record a failed drive in the host's friction ledger (``host_friction``), under a
        summary that names the KIND of failure and never the card: a hung or disconnected
        coder, a worktree gone under the drive, no commits vs base, stranded work, an
        unwinnable oracle. Each card is let through once per window per kind. Never raises.

        ``refusal`` (#667): the coder's ``BLOCKED-ON-<WORD>:`` line when the no-commit
        NoChangesError was a DELIBERATE refusal — then the summary names the refusal at
        minor severity, not "nothing to open a PR from" (a design call, not an empty run)."""
        try:
            msg = str(exc)
            low = msg.lower()
            if refusal:
                summary, severity = f"coder refused: {_blocked_on_label(refusal)}", "minor"
            elif no_change_reason:
                summary, severity = "fix round: coder judged no change needed", "minor"
            elif isinstance(exc, worktree.WorktreeMissing):
                summary, severity = "a drive's worktree went missing under it", "major"
            elif isinstance(exc, worktree.StrandedWorkError):
                summary, severity = "stranded work in a worktree could not be saved to a branch", "major"
            elif isinstance(exc, coder_seam.OracleTimeout):
                summary, severity = "coder.solve() acceptance oracle timed out", "minor"
            elif isinstance(exc, worktree.CoderTimeout):
                summary, severity = "coder drive timed out and was killed (hung or too slow)", "major"
            elif isinstance(exc, worktree.NoChangesError):
                summary, severity = "coder produced no commits vs base (nothing to open a PR from)", "minor"
            elif msg.startswith("coder dispatch failed"):
                severity = "major"
                if any(
                    w in low
                    for w in ("disconnect", "connection", "closed", "eof", "reset by peer", "broken pipe", "incomplete")
                ):
                    summary = "coder dispatch lost its connection (ACP or model stream dropped)"
                elif "returned nonetype" in low or "empty" in low or "no result" in low:
                    summary = "coder dispatch returned no result"
                else:
                    rest = msg[len("coder dispatch failed") :].lstrip(": ")
                    summary = (
                        f"coder dispatch failed: {host_friction.stable_phrase(rest, drop=(fid, str(branch or '')))}"
                    )
            else:
                summary = f"drive failed: {host_friction.stable_phrase(msg, drop=(fid, str(branch or '')))}"
                severity = "minor"
            project = self._project_name(feature or {})
            detail = f"card {fid} (project {project}, base {base or '?'}, branch {branch or '?'}): {msg[:400]}"
            if findings is not None:
                # The host ledger caps the entire detail at 600 characters. Reserve room
                # for BOTH pieces of evidence, even with long card/project/branch names.
                context = f"card {fid} (project {project}, base {base or '?'}, branch {branch or '?'})"[:100]
                excerpt = findings.strip()[:200] or "no findings or CI failure in the prompt"
                detail = f"{context}\nPrompt findings: {excerpt}\nCoder's final message (tail): {reply_tail}"
            host_friction.record(summary, detail, severity=severity, key=f"{summary}|{fid}")
        except Exception:  # noqa: BLE001 — a side channel must never change the drive's outcome
            log.debug("[project_board] %s drive-failure friction record failed", fid, exc_info=True)

    @staticmethod
    def _fix_feedback_undelivered(store, fid: str) -> bool:
        """#757: whether ``fid`` still owes its coder a queued fix-round brief.

        Slice 1's helper over the durable bounce history plus the in-process queue. A
        store without comment history (a host-free fake) reads only the queue; a failed
        history read keeps today's hand-off rather than stalling a finished PR.
        """
        if not callable(getattr(store, "feature_comments", None)):
            return bool(_PENDING_FEEDBACK.get(fid))
        try:
            return has_undelivered_fix_feedback(store, fid)
        except Exception:  # noqa: BLE001 — unreadable history: hand off as today, loudly
            log.warning("[project_board] %s: could not read fix-round feedback history", fid, exc_info=True)
            return bool(_PENDING_FEEDBACK.get(fid))

    async def _block_or_stand_aside(
        self,
        store,
        fid: str,
        reason: str,
        *,
        repo: str,
        wt,
        branch,
        pr_url=None,
        category: str = "",
        refusal="",
        friction: bool = False,
    ) -> bool:
        """THE way a drive blocks its card (#398): block it for this drive's own failure —
        unless it is no longer the drive's card, in which case the failure is recorded as a
        comment and the drive stands aside. Every drive-side block goes through here, so a
        human's hold is never overwritten, a requeue's fresh round is never turned into a
        terminal block, and a card marked done is never re-blocked. Returns True when it
        blocked (the caller finishes its cleanup), False when the drive stood aside (the
        drive is over — the caller returns at once)."""
        moved_to = await asyncio.to_thread(self._moved_under_drive, store, fid, refusal)
        if moved_to:
            await self._stand_aside(
                store,
                fid,
                moved_to,
                repo=repo,
                wt=wt,
                branch=branch,
                pr_url=pr_url,
                why=f"it then failed ({reason[:300]}), and that was neither blocked nor retried",
            )
            return False
        kwargs = {"category": category} if category else {}
        # A raised drive failure is already in the friction ledger by kind
        # (_friction_drive_failure); a caller blocking for a machinery cause of its own
        # (a coder delegate that isn't configured) passes friction=True.
        await asyncio.to_thread(self._flag_blocked, store, fid, reason, friction=friction, **kwargs)
        return True

    async def _stand_aside(self, store, fid: str, moved_to: str, *, repo: str, wt, branch, pr_url, why: str) -> None:
        """End a drive whose card was moved to ``moved_to`` under it (#398). Not a failure
        and not a block: the move stands, and the drive changes nothing but the trail.

        - ``cancelled`` takes the cancel edge (#211): it closes a PR this build opened.
        - A PR this build opened is RECORDED on the card, state untouched, so a requeued
          card's next round resumes that branch instead of rebuilding off base over it.
        - The worktree is kept: any work not on a PR stays where it is, never destroyed.
        - The drive's fix budgets reset, so the round that follows starts fresh.
        - One comment says what happened. Every write here is best-effort — a failure of
          the trail must never escape into a handler that blocks the card."""
        if moved_to == "cancelled":
            await self._end_cancelled_drive(store, fid, repo, wt, branch, pr_url=pr_url)
            return
        log.info("[project_board] %s moved to %s under its drive — standing aside: %s", fid, moved_to, why)
        recorded = False
        if pr_url:
            try:
                await asyncio.to_thread(store.record_pr_url, fid, pr_url)
                recorded = True
            except Exception:  # noqa: BLE001 — the PR is on GitHub either way; the card just won't point at it
                log.warning("[project_board] %s: could not record %s on the moved card", fid, pr_url, exc_info=True)
        await self._budget_reset(store, fid, *self._DRIVE_FIX_BUDGETS)
        if pr_url:
            where = f"its work is pushed and on {pr_url}" + (
                ", recorded on this card, so the next round resumes from it"
                if recorded
                else " (recording it on this card failed — attach it by hand)"
            )
        elif wt:
            where = f"it opened no PR; its work stays in worktree {wt} (branch {branch or '?'}), not pushed"
        else:
            where = "it had no work of its own to keep"
        if moved_to == "unknown":
            lead = (
                "this card could not be read as its build ended, so the build stood aside rather than "
                "risk overwriting a decision it could not see"
            )
            tail = "Nothing was blocked, retried or sent to review; the health sweep reconciles the card."
        else:
            lead = f"this card was moved to {moved_to} while its build was running, so the build stood aside"
            tail = "The move stands — nothing was blocked, retried or sent to review."
        note = f"{lead}: {why}. {where[0].upper()}{where[1:]}. {tail}"
        try:
            await asyncio.to_thread(store.comment, fid, note)
        except Exception:  # noqa: BLE001 — the trail is best-effort, never a reason to block
            log.warning("[project_board] %s: could not leave the stand-aside note", fid, exc_info=True)
        self._inflight.pop(fid, None)

    async def _end_cancelled_drive(self, store, fid: str, repo: str, wt, branch, *, pr_url: str | None = None) -> None:
        """Finish a drive whose card was cancelled by the operator: close the PR if one
        opened (with a comment pointing at the card), reap the worktree (#1 lifecycle
        rule), comment the trail on the card, release the slot. No flag_blocked, no
        escalation, nothing raised — a cancel is a terminal edge, not a failure.

        Runs ONCE per drive and to completion: a second cancel verb landing while this
        is awaiting gh/git cancels the drive task again, which would re-enter via the
        CancelledError handler — the ``_cancel_done`` mark makes that re-entry a no-op,
        and the body runs shielded so the repeat cancel can't abandon the reap or the
        trail halfway (a shutdown cancel is still honoured: ``stop()`` owns that reap)."""
        if fid in self._cancel_done:
            return
        self._cancel_done.add(fid)
        inner = asyncio.ensure_future(self._finish_cancelled_drive(store, fid, repo, wt, branch, pr_url=pr_url))
        while True:
            try:
                await asyncio.shield(inner)
                return
            except asyncio.CancelledError:
                if inner.done() or self._shutting_down or self._stop.is_set():
                    inner.cancel()
                    raise
                log.info("[project_board] %s repeat cancel during cancel cleanup — finishing it", fid)

    async def _finish_cancelled_drive(self, store, fid: str, repo: str, wt, branch, *, pr_url: str | None) -> None:
        if not pr_url and branch:
            # The cancel may have landed INSIDE `git push` / `gh pr create` (the task
            # cancel kills the child, but GitHub may already have the PR) — the drive
            # never got a URL back, so look the branch up before declaring "no PR".
            try:
                pr_url = await worktree.pr_url_for_branch(branch, cwd=repo) or None
            except Exception:  # noqa: BLE001 — a gh failure here is not a cancel failure
                log.debug("[project_board] %s cancel: pr lookup for %s failed", fid, branch, exc_info=True)
        note = f"cancelled by operator — drive ended without a PR (branch {branch or '?'})"
        if pr_url:
            ok, detail = await worktree.close_pr(pr_url, comment=cancel_pr_comment(fid), cwd=repo)
            if ok and detail in (worktree.PR_ALREADY_MERGED, worktree.PR_ALREADY_CLOSED):
                note = f"cancelled by operator — {pr_url} {detail}, nothing to close"
                log.info("[project_board] %s cancelled — %s %s", fid, pr_url, detail)
            elif ok:
                note = f"cancelled by operator — closed {pr_url}"
                log.info("[project_board] %s cancelled — closed %s", fid, pr_url)
            else:
                note = f"cancelled by operator — could not close {pr_url} ({detail[:200]}); close it by hand"
                log.warning("[project_board] %s cancelled — could not close %s: %s", fid, pr_url, detail[:300])
        if wt:
            # Save-then-remove, like every other edge that ends a tree (#405): the cancel verb's
            # route reaps the same tree, and the two are serialized per path.
            note += "; " + await self._discard_tree(store, fid, repo, wt, branch, comment=False)
        try:
            await asyncio.to_thread(store.comment, fid, note)
        except Exception:  # noqa: BLE001 — the trail is best-effort
            log.debug("[project_board] %s cancel comment failed", fid, exc_info=True)
        self._inflight.pop(fid, None)
        log.info("[project_board] %s %s", fid, note)

    async def _source_issue_is_foreign(self, feature: dict, wt) -> str:
        """The card's own GitHub ``owner/repo`` when its source issue lives in a DIFFERENT
        repo, else ``""``. Used by the #166 closed-issue guard: a PR can only close an issue
        in its own repo, so a closed issue elsewhere (a design decision, a tracking issue in
        another repo) says nothing about whether this card's change is still wanted
        (protoAgent#3832). A bare ``#N`` is same-repo by definition. An unresolvable target
        repo reads as same-repo (``""``) — the guard then only ever blocks and keeps the
        work, never discards it."""
        parsed = _source_issue(feature)
        if not parsed or not parsed[0] or not wt:
            return ""
        try:
            target = str(await worktree.repo_slug(cwd=wt) or "").strip()
        except Exception:  # noqa: BLE001 — unknown target ⇒ treat as same repo (block, keep work)
            return ""
        if target and target.lower() != parsed[0].strip().lower():
            return target
        return ""

    async def _with_source_issue_ref(self, feature: dict, wt: str, body: str) -> tuple[str, bool]:
        """Stamp the feature's source issue onto the PR body — ``Fixes #n`` when the
        issue is in the PR's own target repo, ``Refs <url>`` cross-repo. No source
        issue ⇒ body unchanged (and no ``gh`` round-trip). ``worktree.repo_slug`` fails
        open, so an unresolvable target repo degrades to a ``Refs`` link — never a
        wrong ``Fixes`` and never a blocked PR.

        Split-aware (#533): if ANY other slice of the same source issue still has work not
        yet captured in a PR (a card still being coded — see ``_source_issue_has_open_sibling``),
        stamp ``Refs #n`` rather than ``Fixes #n`` — only the last slice to publish closes
        the shared issue. The sibling scan fails SAFE to ``Refs`` on a store read error, so
        an uncertain read never closes an issue early.

        Returns ``(body, refs_only)``: the caller sanitises the PR title with the SAME
        ``refs_only`` the body was stamped with, so the squash subject (the second closing
        path) agrees with the body and neither closes a shared issue early. ``refs_only`` is
        False when there is no source issue (nothing to close, so the title's foreign-ref
        pass is a no-op anyway)."""
        parsed = _source_issue(feature)
        if not parsed:
            return body, False
        issue_slug, n = parsed
        target_repo = await worktree.repo_slug(cwd=wt)
        # #715: an all-declined card that an operator later unblocks or salvages must
        # REFERENCE, never CLOSE, its source issue — the work was declined, so a merged
        # `Fixes #N` would close the issue with nothing built. OR it into refs_only so the
        # body AND the title (the drive sanitises it with this same flag) both say `Refs #N`.
        refs_only = await asyncio.to_thread(_source_issue_has_open_sibling, self._store(), feature)
        if not refs_only and _all_items_declined(feature.get("requirements") or []):
            # #834: every refs_only decision is logged with its reason (the sibling scan
            # logs its own: a blocking sibling, or a store it could not read).
            log.info(
                "[project_board] %s stamps Refs (not Fixes) for source issue %s: every requirements "
                "ledger item was declined (#715)",
                feature.get("id"),
                _format_source_issue(parsed),
            )
            refs_only = True
        return _inject_source_issue_line(body, issue_slug, n, target_repo, refs_only=refs_only), refs_only

    async def _card_pr_title(self, feature: dict, cwd: str, refs_only: bool, title: str | None = None) -> str:
        """The PR title / squash subject for ``feature`` (#533, #834): ``pr_title_for``
        with the card's own source issue normalised against the repo the PR targets, so
        an ``owner/repo#N`` source issue in that same repo keeps its closing ``#N`` (the
        sanitiser protects only a bare own issue). The target is looked up only when the
        source issue carries a slug; an unresolvable target fails toward neutralising."""
        own = _source_issue(feature)
        if own and own[0] and cwd:
            own = _title_own_issue(own, await worktree.repo_slug(cwd=cwd))
        return pr_title_for(title if title is not None else feature["title"], own, refs_only=refs_only)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _use_coder_solve(self, feature: dict) -> bool:
        """The P2 board-seam dispatch decision (ADR 0064) — see coder_seam.py.
        `coder_solve` is this repo's own opt-out valve (default on); the actual
        grounding gate (coder plugin importable + acceptance criteria + a runnable
        test command) lives in ``coder_seam.should_use_solve``.

        Max-Mode takes precedence when both are configured (`max_mode_n>1`): a
        board already relying on Max-Mode's judge-fallback (always ships a
        best-effort PR) must not have that silently swapped for solve()'s harder
        "block if nothing passes" behavior just because the separate `coder`
        plugin became importable. Enabling coder.solve on such a board is a
        deliberate config change (set `max_mode_n<=1`), never a side effect of
        installing `coder` for something else."""
        if not self.coder_solve:
            return False
        if self.max_mode_n > 1:
            return False
        oracle = self._coder_solve_oracle_for(feature)
        # A paths map is an oracle by itself, even with no default command (#459).
        test_cmd = oracle["cmd"] or ("coder_solve_test_paths" if oracle["paths"] else "")
        if not coder_seam.should_use_solve(feature, test_cmd=test_cmd):
            return False
        why = self._unwinnable_oracle(feature, oracle)
        name = self._project_name(feature)
        if why:
            if name not in self._oracle_unwinnable:
                self._oracle_unwinnable[name] = why
                log.warning(
                    "[project_board] project %s: coder.solve() is OFF — %s. Its cards take the plain coder "
                    "path, and the pre-PR gate still runs. It turns back on by itself when the gate measures "
                    "under the budget or the budget is raised; or set coder_solve_test_cmd / "
                    "coder_solve_test_paths.",
                    name,
                    why,
                )
                self._publish_preflight_health()
            return False
        if self._oracle_unwinnable.pop(name, None) is not None:
            log.info("[project_board] project %s: coder.solve() is back ON — its oracle fits the budget again", name)
            self._publish_preflight_health()
        return True

    def _live_rung(
        self, tier: str, siblings: list[str], coders: dict, *, exclusive: list[str] | None = None
    ) -> list[str]:
        """The delegates this rung can actually dispatch to (protoAgent#3692).

        A ``coders`` rung can name a delegate the operator has since deleted. That used to
        pause the whole loop through the setup check, and a card that reached the rung
        blocked with "not configured", even while other rungs were fine. Now a missing
        delegate is skipped, and the operator is told once per rung and name (the setup
        check flags it too). If the rung has no live delegate left, the card goes to the
        nearest live rung: stronger rungs first, then the nearest weaker one, and the base
        ``coder`` last. A card that climbed to a rung must not drop to the weakest model
        just because its rung is gone (#467 review). With nothing live at all, the list
        comes back unchanged, and the caller's block names the missing delegate as before."""
        if exclusive:
            # Strict routing never falls back down the ladder or to a foreign base coder.
            # The drive persists each climb before resolving the next rung.
            return [n for n in siblings if n in exclusive and self._resolve_delegate(n, "acp") is not None]
        live = [n for n in siblings if self._resolve_delegate(n, "acp") is not None]
        if len(live) == len(siblings):
            return siblings
        for name in siblings:
            if name not in live and (tier, name) not in self._missing_rung_warned:
                self._missing_rung_warned.add((tier, name))
                log.warning(
                    "[project_board] coders rung %r names delegate %r, which is not a configured acp delegate "
                    "— skipping it (the rest of the ladder keeps running). Remove it from `coders` or declare it.",
                    tier or "default",
                    name,
                )
        if live:
            return live
        ladder = list(store_mod.TIER_LADDER)
        at = ladder.index(tier) if tier in ladder else -1
        order = ladder[at + 1 :] + list(reversed(ladder[: max(at, 0)])) if at >= 0 else ladder
        for name in [n for t in order for n in (coders.get(t) or [])] + [self.coder_name]:
            if name and name not in siblings and self._resolve_delegate(name, "acp") is not None:
                if (tier, "→" + name) not in self._missing_rung_warned:
                    self._missing_rung_warned.add((tier, "→" + name))
                    log.warning(
                        "[project_board] coders rung %r has no configured delegate left — dispatching %r instead",
                        tier or "default",
                        name,
                    )
                return [name]
        return siblings

    def _unwinnable_oracle(self, feature: dict, oracle: dict) -> str:
        """Why this feature's solve() oracle can't pass whatever the code does (#459), or "".

        This applies only to the gate FALLBACK (no ``coder_solve_test_cmd``, no paths map).
        An oracle the operator chose explicitly is theirs to size, and the timeout breaker
        still covers it. It is worked out again on every call, from the latest evidence and
        the CURRENT ``coder_solve_test_timeout_s`` (#467 review), so one cold preflight or a
        since-raised budget can't switch solve() off for the life of the process. The
        evidence is either:

        * the gate's duration from the last preflight that ran it (a timeout there is a
          lower bound), which must reach the budget; or
        * a card whose candidates tripped the timeout breaker on this fallback. That lifts
          once the budget is raised past the one it tripped under, or once a later preflight
          measures the gate under budget."""
        if oracle.get("source") != "gate" or oracle.get("paths"):
            return ""
        name = self._project_name(feature)
        budget = self._coder_solve_settings(feature)["test_timeout"]
        measured = self._gate_seconds.get(name)
        at = self._gate_measured_at.get(name, 0.0)
        tripped = self._oracle_tripped.get(name)
        if tripped is not None:
            tripped_budget, tripped_at = tripped
            fresh_fit = measured is not None and at > tripped_at and not measured[1] and measured[0] < budget
            if budget > tripped_budget or fresh_fit:
                self._oracle_tripped.pop(name, None)
            else:
                return (
                    f"its oracle falls back to the gate (`{oracle['cmd']}`), which ran out the "
                    f"{tripped_budget:.0f}s coder_solve_test_timeout_s on candidates in consecutive rounds"
                )
        if not measured:
            return ""
        seconds, lower_bound = measured
        if seconds < budget:
            return ""
        took = f"at least {seconds:.0f}s (the preflight timed out)" if lower_bound else f"{seconds:.0f}s"
        return (
            f"its oracle falls back to the gate (`{oracle['cmd']}`), which took {took} on the last "
            f"preflight, over coder_solve_test_timeout_s={budget:.0f}s, so no candidate could pass it"
        )

    async def _record_oracle_timeout(self, feature: dict, exc) -> None:
        """Remember an oracle that tripped the timeout breaker (#459) when it was the gate
        FALLBACK, so the project's next cards skip solve() instead of each paying for two
        rounds of timeouts to learn the same thing. The flag lifts on its own (see
        ``_unwinnable_oracle``). An explicit command or a paths map is left alone. That
        card is blocked, and the next one may touch paths that pick a faster command."""
        oracle = self._coder_solve_oracle_for(feature)
        if oracle.get("source") != "gate" or oracle.get("paths"):
            return
        name = self._project_name(feature)
        budget = float(getattr(exc, "timeout", 0.0) or self._coder_solve_settings(feature)["test_timeout"])
        self._oracle_tripped[name] = (budget, time.monotonic())
        self._oracle_unwinnable[name] = self._unwinnable_oracle(feature, oracle)
        log.warning(
            "[project_board] project %s: coder.solve() is OFF for its later cards — %s",
            name,
            self._oracle_unwinnable[name],
        )
        self._publish_preflight_health()

    def _reset_block_reason(self, reason: str, limited: list[str], resets: dict[str, float]) -> str:
        """Persist metadata in the store's existing blocked-reason comment."""
        candidates = [resets[name] for name in limited if name in resets]
        for name in limited:
            snap = self._provider_usage(name)
            if snap and snap.get("usable") is False:
                reset = _reset_timestamp(snap.get("resets_at"))
                if reset is not None:
                    candidates.append(reset)
        if candidates:
            iso = datetime.fromtimestamp(min(candidates), timezone.utc).isoformat()
            reason += f"; rate-limited until {iso}; resets-at:{iso}"
        return reason

    def _provider_usage(self, name: str) -> dict | None:
        """One sibling's live subscription-usage snapshot via the host SDK (U7, #579):
        ``{usable, headroom_pct, binding_window, resets_at}``, or None when it can't be
        read. getattr-guarded (ADR 0122 D8) — a board release on an OLDER host that lacks
        ``graph.sdk.provider_usage`` degrades every sibling to unknown, and unknown ==
        today (D4). Never raises: a missing host or a flaky usage read is "unknown", never
        a dispatch failure."""
        try:
            import graph.sdk as graph_sdk
        except Exception:  # noqa: BLE001 — no host package at all (tests, CLI)
            return None
        fn = getattr(graph_sdk, "provider_usage", None)
        if fn is None:
            return None
        try:
            snap = fn(delegate=name)
        except Exception:  # noqa: BLE001 — a flaky usage read is unknown, not a failure
            return None
        return snap if isinstance(snap, dict) else None

    def _rung_usage(self, siblings: list[str], *, on: bool) -> dict[str, dict | None]:
        """Usage snapshots for a rung's siblings, keyed by name (#579). All-None when
        headroom steering is off (`routing.headroom: false`) or the host lacks the call,
        so ``prefer_headroom_sibling`` / ``rotation_target`` fall back to today's order.
        ``siblings`` is already the exclusive-filtered, live rung, so steering by headroom
        can never leave ``routing.exclusive`` (B2)."""
        if not on:
            return {name: None for name in siblings}
        return {name: self._provider_usage(name) for name in siblings}

    def _policy_usage(self, siblings: list[str], policy: list[dict], base: dict) -> dict[str, dict | None]:
        """Usage snapshots the usage_policy (#581) needs, keyed by name: the rung siblings
        (for the ``prefer`` delegate's eligibility) plus each rule's ``account`` (whose
        used-% the rule caps). Reuses ``base`` — the snapshots headroom steering already
        gathered this attempt — and polls only the names still missing, so the policy adds
        at most one ``graph.sdk.provider_usage`` read per sibling headroom left unread
        (``routing.headroom: false``) and per distinct account. Read through the SAME D8
        seam as headroom; a host without the call degrades every name to unknown == today
        (D4). ``siblings`` is already the exclusive-filtered, live rung, so nothing here can
        steer outside ``routing.exclusive`` (B2)."""
        usage = dict(base)
        for name in siblings:
            if usage.get(name) is None:
                usage[name] = self._provider_usage(name)
        for rule in policy:
            account = str((rule or {}).get("account") or "").strip()
            if account and account not in usage:
                usage[account] = self._provider_usage(account)
        return usage

    def _resolve_delegate(self, name: str, expect_type: str):
        """Look up a live delegate by name from the delegates registry. Returns the
        Delegate or None (not configured / wrong type / plugin disabled). Thin
        wrapper — the real lookup is shared with api.py's test-rung route via
        ``coder_seam.resolve_delegate``."""
        return coder_seam.resolve_delegate(name, expect_type)

    def _resolve_task_delegate(self, assignee: str):
        """Resolve configured ACP and A2A delegates first, then the local swarm executor.

        Return None for human or unassigned tasks. Reconciliation uses the same
        precedence to distinguish abandoned drives from parked tasks.
        """
        if not assignee:
            return None
        delegate = self._resolve_delegate(assignee, "acp") or self._resolve_delegate(assignee, "a2a")
        # Explicit delegates retain priority. Reconciliation uses this same resolver.
        if delegate is None and assignee == "swarm":
            return coder_seam.SwarmTask()
        return delegate

    async def _restore_promoted_environment(self, wt: str, feature: dict | None) -> None:
        if not wt:
            return
        cmd = self._setup_cmd_for(feature) if feature is not None else self.setup_cmd
        await worktree.restore_worktree_environment(wt, cmd, env=self._child_env(), timeout=self.setup_timeout)

    async def _prepare_tree(self, wt: str, feature: dict | None) -> str:
        """Install a fresh worktree's dependencies (the project's ``setup_cmd``) before a
        coder or a gate runs in it. Best-effort: a failed or timed-out install is logged and
        the work proceeds — the coder can install what it needs itself.

        Returns the failure reason (``""`` on success or with no ``setup_cmd``) so a caller
        that must NOT proceed on a half-installed tree can tell: the merged-state re-verify
        skips its gate on one rather than read the toolchain's failure as the code's.
        Pending promotion setup is strict and raises an infrastructure error first."""
        await self._restore_promoted_environment(wt, feature)
        cmd = self._setup_cmd_for(feature) if feature is not None else self.setup_cmd
        if not hasattr(self, "_worktree_setup_reasons"):
            self._worktree_setup_reasons = {}
        self._worktree_setup_reasons.pop(wt, None)
        if not (cmd or "").strip():
            note = worktree.missing_js_dependencies(wt)
            if note:
                log.warning("[project_board] %s: %s", (feature or {}).get("id") or wt, note)
            return ""
        try:
            reason = await worktree.prepare_worktree(wt, cmd, env=self._child_env(), timeout=self.setup_timeout)
        except Exception as exc:  # noqa: BLE001 — a setup hiccup must never fail the build
            reason = f"setup_cmd could not run: {exc}"
        self._worktree_setup_reasons[wt] = reason
        # #880: a setup_cmd may install the repo's hooks (husky) — put them behind the
        # tree's push guard so the coder's commits still run them.
        await worktree.sync_base_push_guard(wt)
        if reason:
            log.warning(
                "[project_board] %s: worktree setup failed, proceeding without it — %s",
                (feature or {}).get("id") or wt,
                reason,
            )
        return reason or ""

    async def _run_fixups(self, wt: str, feature: dict | None = None) -> None:
        """Run the repo's auto-fix command (``format_cmd``, e.g.
        ``ruff check --fix . && ruff format .``) in the worktree before opening the PR.
        The coder is edit-only — it can't run the linter/formatter, so trivial lint/format
        nits would otherwise fail CI and burn a bounce/escalation. Best-effort: no command
        configured, or any error/timeout, just proceeds (CI is still the real lint gate).
        Resolves ``format_cmd`` from the feature's project when given (#90)."""
        await self._restore_promoted_environment(wt, feature)
        cmd = self._format_cmd_for(feature) if feature is not None else self.format_cmd
        if not cmd:
            return
        try:
            proc = await worktree.spawn_shell(
                cmd,
                cwd=wt,
                env=self._child_env(),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            # A timeout here used to kill NOTHING (#423): wait_for raised, the except below
            # swallowed it, and the formatter kept running in a worktree about to be PR'd.
            await worktree.communicate_or_kill(proc, timeout=_FIXUPS_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — best-effort; CI still gates lint
            log.info("[project_board] fixups command failed (proceeding — CI still gates): %s", exc)

    async def _verify_goal(self, feature: dict, wt: str, base: str, coder_reply: str = "") -> str | None:
        """Pre-PR gate — DETERMINISTIC: no LLM, no diff dump. The one thing it adds over
        CI is requiring a test to EXIST for a code change (CI runs tests but can't require
        their presence). So it just checks the changed-file LIST for a test file — cheap,
        instant, and immune to the truncation that made the old "LLM eyeballs the diff"
        version false-reject tests it couldn't see (smart/reasoning/opus each "failed" on
        tests they'd actually written — tests sort LAST by path and fell off the cap, ~40
        min of cycles wasted). CORRECTNESS is CI's job — it runs the tests the coder wrote;
        a wrong diff fails CI and the CI-feedback edge bounces it back.

        ESCAPE HATCH: not every code change needs a test (a pure refactor, config/docs-as-
        code, a constant tweak). The coder — which saw the actual change — can declare
        ``NO_TEST_NEEDED: <reason>`` at line start inside its final ``## Summary`` section
        (#264 — structural via ``_no_test_marker``, not a substring scan: a mid-narration
        mention is not a declaration); we log the reason and pass, rather than burning
        retries on a test that doesn't apply. Returns a gap string (→ re-dispatch/
        escalate) or None. Fails OPEN on any error (never blocks a good PR on infra)."""
        ac = (feature.get("acceptance_criteria") or "").strip()
        if not ac:
            return None
        try:
            await worktree.stage_all(wt)
            _rc, names, _err = await worktree._git(wt, "diff", "--cached", "--name-only", f"origin/{base}")
        except Exception:  # noqa: BLE001 — best-effort
            return None
        changed = [n for n in (names or "").split() if n]
        if not changed:
            return None  # an empty diff is open_pr's NoChangesError job, not ours
        code = [n for n in changed if _is_code_path(n) and not _is_test_path(n)]
        if code and not any(_is_test_path(n) for n in changed):
            reason = _no_test_marker(coder_reply or "")
            if reason is not None:
                log.info(
                    "[project_board] %s no-test accepted (coder declared): %s",
                    feature.get("id"),
                    reason[:200],
                )
                return None
            head = ", ".join(code[:6]) + ("…" if len(code) > 6 else "")
            return (
                "no test was added/updated for the code change — add a test covering the new "
                f"behavior, or declare `NO_TEST_NEEDED: <reason>` on its own line in your final "
                f"`## Summary` section if a test genuinely doesn't apply (refactor/config/docs) "
                f"(code: {head})"
            )
        return None

    async def _gate_all(self, trees: list[str], feature: dict) -> list:
        """Run the pre-PR gate over several candidate trees at once (Max-Mode selection). If
        one raises (a candidate tree reaped under it, #461), the others are cancelled and
        awaited — their gate process trees die with them — before it propagates; a plain
        gather left them running, orphaned (#471 review)."""
        tasks = [asyncio.ensure_future(self._run_local_gate(t, feature)) for t in trees]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        except asyncio.CancelledError:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        failed = next((t for t in done if not t.cancelled() and t.exception() is not None), None)
        if failed is not None:
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise failed.exception()
        return [t.result() for t in tasks]

    async def _judge_candidates(self, feature: dict, base: str, worktrees: list[str]) -> int | None:
        """Max-Mode best-of-N judge: given N candidate worktrees for the same feature,
        pick the index whose diff best satisfies the ``acceptance_criteria``. Returns
        the winning index, or ``None`` when there's no non-empty candidate.

        Reuses the goal-verify diff+``complete()`` seam. Best-effort: candidates with no
        diff are skipped; if the judge errors or is unparseable, falls back to the first
        non-empty candidate (never returns a worse-than-arbitrary answer). The N-parallel
        dispatch that produces ``worktrees`` is tracked in #21; this is the judge it calls."""
        ac = (feature.get("acceptance_criteria") or "").strip()
        diffs: list[str] = []
        for wt in worktrees:
            try:
                await worktree.stage_all(wt)
                _rc, d, _err = await worktree._git(wt, "diff", "--cached", f"origin/{base}")
            except Exception:  # noqa: BLE001 — judging is best-effort
                d = ""
            diffs.append((d or "").strip())

        nonempty = [i for i, d in enumerate(diffs) if d]
        if not nonempty:
            return None
        if len(nonempty) == 1:
            return nonempty[0]

        blocks = "\n\n".join(f"### Candidate {i}\n```diff\n{diffs[i][:4000]}\n```" for i in nonempty)
        prompt = (
            f"{len(nonempty)} coding agents each attempted the same task.\n\n"
            f"Acceptance criteria:\n{ac or '(none given)'}\n\n"
            f"{blocks}\n\n"
            "Which candidate BEST satisfies every acceptance criterion (most correct, "
            "complete, and clean)? Reply with ONLY the candidate number."
        )
        try:
            from graph.sdk import complete

            verdict = (await complete(prompt, system=_MAX_MODE_JUDGE_SYS) or "").strip()
        except Exception as exc:  # noqa: BLE001 — never fail the build on the judge
            log.warning(
                "[project_board] %s max-mode judge errored (using first candidate): %s",
                feature.get("id"),
                exc,
            )
            return nonempty[0]

        for tok in re.findall(r"\d+", verdict):
            idx = int(tok)
            if idx in nonempty:
                return idx
        return nonempty[0]  # judge unclear → first non-empty candidate

    async def _candidate_diff_indices(self, base: str, worktrees: list[str]) -> list[int]:
        """Indices of candidates that produced a non-empty staged diff vs ``origin/<base>``.
        Cheap name-only check; best-effort (a candidate we can't stage/diff is skipped)."""
        out: list[int] = []
        for i, wt in enumerate(worktrees):
            try:
                await worktree.stage_all(wt)
                _rc, names, _err = await worktree._git(wt, "diff", "--cached", "--name-only", f"origin/{base}")
            except Exception:  # noqa: BLE001 — best-effort, like _judge_candidates
                names = ""
            if (names or "").strip():
                out.append(i)
        return out

    async def _select_candidate(self, feature: dict, base: str, worktrees: list[str]) -> int | None:
        """Pick the winning Max-Mode candidate — EXECUTION-GROUNDED (ADR 0064).

        When a pre-PR gate (``local_gate_cmd``) is configured, PREFER candidates whose
        gate actually PASSES: run the candidates, don't just judge their diffs. An LLM
        judge of code rewards plausible-looking diffs and can't catch subtle wrongness —
        only running the tests discriminates. The judge (``_judge_candidates``) then only
        breaks ties among the PASSING set (quality among the correct), or decides when no
        gate is configured / none pass. With no gate this is exactly the old behavior.

        Returns the winning index, or ``None`` when no candidate produced a diff."""
        # No oracle → judge exactly as before (it does its own emptiness handling and
        # returns None when every candidate is empty). Avoids a redundant diff pass.
        if not self._local_gate_cmd_for(feature):
            return await self._judge_candidates(feature, base, worktrees)

        nonempty = await self._candidate_diff_indices(base, worktrees)
        if not nonempty:
            return None
        if len(nonempty) == 1:
            return nonempty[0]

        fid = feature.get("id")
        gates = await self._gate_all([worktrees[i] for i in nonempty], feature)
        passing = [i for i, gap in zip(nonempty, gates) if gap is None]
        if not passing:
            log.info(
                "[project_board] %s execution-select: 0/%d candidates pass the gate — judging diffs", fid, len(nonempty)
            )
            return await self._judge_candidates(feature, base, worktrees)
        log.info(
            "[project_board] %s execution-select: %d/%d candidates pass the gate", fid, len(passing), len(nonempty)
        )
        if len(passing) == 1:
            return passing[0]
        # Tie-break among the PASSING (correct) candidates by quality, via the judge.
        j = await self._judge_candidates(feature, base, [worktrees[i] for i in passing])
        return passing[j] if j is not None else passing[0]

    async def _dispatch_max_mode(
        self,
        feature: dict,
        coder,
        prompt: str,
        repo: str,
        base: str,
        fid: str,
        tier: str = "",
        *,
        branch_title: str | None = None,
    ) -> tuple[str, str, str]:
        """Max-Mode (#21): build the feature N ways in parallel and ship the best diff.

        Creates ``max_mode_n`` throwaway candidate worktrees off the same base (suffixed
        ``feat-<id>.c<k>`` so none collides with the canonical name), dispatches the coder
        into ALL of them concurrently — each keeps its own ``coder_timeout`` watchdog +
        ``finally`` subprocess teardown (``dispatch_coder``), and ``return_exceptions``
        means one candidate timing out / erroring leaves an empty tree the selector skips
        rather than sinking the batch. ``_select_candidate`` picks the winning index —
        EXECUTION-GROUNDED when a pre-PR gate is configured (prefer candidates whose tests
        pass; ADR 0064), else the best-of-N LLM judge; the winner is PROMOTED into the canonical
        ``feat-<id>`` worktree / ``feat/<id>`` branch (so the rest of the lifecycle is
        unchanged) and the losers are reaped. All-empty → ``NoChangesError``, which
        ``_drive`` escalates/blocks exactly like a single coder that produced nothing —
        unless EVERY candidate raised, when the one error that speaks for them
        (``representative_failure``) is re-raised instead, so the drive handles it as it
        would a single dispatch's (#425).

        Returns (canonical_wt, canonical_branch, winner_reply). The fan-out is bounded by
        ``max_concurrent`` × ``max_mode_n`` coders; size those to the host."""
        n = self.max_mode_n
        cand_ids = [f"{fid}.c{i}" for i in range(n)]
        # Create the N worktrees sequentially (git serializes worktree-list writes); the
        # slow part — the coder dispatch — is what we then fan out in parallel.
        cands: list[tuple[str, str]] = []
        for cid in cand_ids:
            cands.append(await worktree.create_worktree(repo, base, cid, self.root))
        # Each candidate's own deps (`setup_cmd`); the installs are independent, so in parallel.
        await asyncio.gather(*(self._prepare_tree(wt, feature) for wt, _b in cands))
        log.info("[project_board] %s max-mode: dispatching %d parallel candidates", fid, n)
        # Tap each candidate into the live monitor as its own gen (#84) — the drawer
        # shows all N building in parallel; a tap that can't wire degrades per-candidate.
        results = await asyncio.gather(
            *(
                coder_seam.dispatch_coder_tapped(
                    coder,
                    wt,
                    self._worktree_environment(wt, feature, prompt),
                    fid=fid,
                    gen=i + 1,
                    tier=tier,
                    timeout=self._coder_timeout_for(feature),
                )
                for i, (wt, _b) in enumerate(cands)
            ),
            return_exceptions=True,
        )
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                log.info("[project_board] %s max-mode candidate %d failed (skipped): %s", fid, i, r)
        idx = await self._select_candidate(feature, base, [wt for wt, _b in cands])
        # The candidates are this drive's own, judged just above, so they are discarded by
        # PATH — like the solve ladder's losers. Never through `reap_feature_worktree`: that
        # is the sweep for trees a finished run left behind, and it keeps any holding work
        # (#405) — which every losing candidate does.
        if idx is None:
            for wt, branch in cands:
                await worktree.remove_worktree(repo, wt, branch)
            # #425: "no diff" is a CAPABILITY verdict, and the drive climbs a rung on it. That is
            # only true when a candidate RETURNED — ran, and came back with nothing. When EVERY
            # candidate raised there is nothing to judge, and swallowing the errors hid what
            # actually happened: a quota (#362) or a refused model (#420) climbed instead of
            # rotating, a timeout never reached #378's counter, a pre-model seam failure never
            # reached #339's block. So hand the drive ONE of those errors — the most specific
            # edge, `representative_failure` — and its own handling applies exactly as for a
            # single dispatch. A CancelledError child neither returned nor raised, and a raw
            # (non-WorktreeError) error can't speak for the fan-out: both keep the old verdict.
            raised = [r for r in results if isinstance(r, Exception)]
            rep = representative_failure(raised) if len(raised) == len(results) else None
            if rep is not None:
                log.info(
                    "[project_board] %s max-mode: all %d candidates raised — handing the drive the "
                    "failure that speaks for them, not a no-diff: %s",
                    fid,
                    n,
                    str(rep)[:160],
                )
                raise rep
            raise worktree.NoChangesError(f"max-mode: all {n} candidates produced no diff")
        log.info("[project_board] %s max-mode: candidate %d/%d wins → promoting", fid, idx, n)
        win_wt, win_branch = cands[idx]
        canon_wt, canon_branch = await worktree.promote_worktree(
            repo,
            win_wt,
            win_branch,
            fid,
            self.root,
            # #716: the card's resolved branch tail, so the promoted branch is the recorded one
            title=(feature.get("title") or "") if branch_title is None else branch_title,
        )
        # Discard the losers (the winner was moved out of its candidate name by promote).
        for i, (wt, branch) in enumerate(cands):
            if i != idx:
                await worktree.remove_worktree(repo, wt, branch)
        winner_reply = results[idx] if not isinstance(results[idx], Exception) else ""
        return canon_wt, canon_branch, winner_reply

    async def _fetch_kg_lessons(self, feature: dict) -> str:
        """Query memory and legacy knowledge for lessons relevant to THIS feature.
        Builds the query from the feature's title + files, pulls the top
        ``kg_lessons_k`` hits per store (the new ``memories`` store semantically; the
        legacy ``chunks`` store scoped to the ``kg_lessons_domain`` bucket), dedupes
        by content, and merges them for ``_build_prompt``. Best-effort: a retrieval
        hiccup in one store must neither hide the other's lessons nor block a build."""
        if not self.kg_lessons:
            return ""
        query = " ".join(
            p
            for p in (
                feature.get("title", ""),
                " ".join(feature.get("files_to_modify") or []),
                feature.get("difficulty", ""),
            )
            if p
        ).strip()
        if not query:
            return ""
        try:
            from graph import sdk
        except Exception as exc:  # noqa: BLE001 — retrieval is best-effort; never block a build
            log.info("[project_board] kg-lessons fetch skipped (%s)", exc)
            return ""
        hits = []
        # ADR 0125 moves agent-written lessons out of the knowledge ``chunks`` table
        # (scoped by ``domain``) and into a ``memories`` table that has NO ``domain``
        # field — so ``memory_search`` takes only (query, k) while legacy
        # ``knowledge_search`` still scopes by domain. Passing ``domain=`` to
        # ``memory_search`` would raise and the per-store except would hide every
        # migrated lesson. Read both stores: migrated lessons live in memories,
        # un-migrated ones still live in chunks. Each store is independently best-effort.
        stores = (
            ("memory_search", {}),
            ("knowledge_search", {"domain": self.kg_lessons_domain or None}),
        )
        for name, extra in stores:
            search = getattr(sdk, name, None)
            if search is None:
                continue
            try:
                hits.extend(await search(query, k=self.kg_lessons_k, **extra) or [])
            except Exception as exc:  # noqa: BLE001 — each store is independently best-effort
                log.info("[project_board] kg-lessons %s skipped (%s)", name, exc)
        lines = []
        seen = set()
        for h in hits:
            text = (h.get("preview") or h.get("content") or "").strip()
            content = (h.get("content") or text).strip()
            if text and content not in seen:
                seen.add(content)
                lines.append(f"- {text}")
        return "\n".join(lines)

    @staticmethod
    def _empty_result_signals(fid: str) -> tuple[bool, str]:
        """(had_tool_activity, stop_reason) for the dispatch that just failed with no
        diff, mined from the live-monitor ring buffer (#198). No tool events across
        any gen ⇒ the coder connected but never executed — the ``empty_result``
        class ``_drive`` retries once on the same tier before counting a failure
        (#2991). ``stop_reason`` is whatever
        signal the ACP adapter reported (``progress_stop_reason``), latest gen wins.
        Best-effort: an unreadable snapshot reports activity=True, so a monitor
        hiccup can never misclassify a real capability failure as empty."""
        try:
            gens = coder_seam.progress_snapshot(fid).get("gens") or []
        except Exception:  # noqa: BLE001 — a monitor read must never break the drive
            return True, ""
        if not gens:  # no record of the run at all (evicted) — can't call it empty
            return True, ""
        had_tools = any(g.get("recent_tools") or g.get("current_tool") for g in gens)
        stop = next((str(g["stop_reason"]) for g in reversed(gens) if g.get("stop_reason")), "")
        return had_tools, stop

    @staticmethod
    def _dispatch_reached_model(fid: str) -> bool:
        """Did the coder dispatch that just failed REACH the model — i.e. produce any
        first-token evidence only a model produces (a tool call, a thought, or non-zero
        token usage; NOT streamed answer text, which an ACP adapter can emit itself before
        the model is called, #422 — and a failed dispatch records no usage, so on a
        failure it is tool calls and thoughts)? A dispatch that failed with NONE of these
        never got past the seam / adapter, so the model could not have influenced the
        result and a stronger model cannot clear it (it must block for infra triage, not
        climb the tier ladder).

        Delegates to ``coder_seam.dispatch_reached_model``, which scopes the check to
        the CURRENT dispatch's run epoch so a stale gen an earlier dispatch left in the
        feature's ring buffer can't misclassify a later pre-model failure as model-
        reachable (the review finding on the first cut). Fail-safe toward "no model
        work" so an ambiguous dispatch failure blocks rather than climbs (#339)."""
        return coder_seam.dispatch_reached_model(fid)

    def _timeout_idle_gap(self, fid: str, exc) -> float | None:
        """Seconds the coder sat idle — no tool/thought/plan/answer — before the timeout
        (#585). This is what tells a stalled backend (a long silence after real work,
        then killed) from a card that was too wide to finish inside the budget.

        The PRIMARY source is the progress ring buffer — the same
        ``coder_seam.progress_snapshot`` ``_timeout_escalation_context`` mines, and the
        only idle signal populated in the plugin's own dispatch path (its seam raises a
        plain ``timed out after {timeout}s``). Each gen stamps ``last_event`` on every
        tool/thought/plan/answer and ``snapshot()`` exposes ``idle_s`` = wall-time from
        that last event to when the gen was killed. Scoped to the gen the seam stamped
        TIMED OUT so a sibling max-mode candidate's clock can't answer for this one (the
        last gen is the fallback for an unstamped buffer) — exactly as the escalation
        note scopes itself.

        A host that DID pre-format an "age since last tool event" into its CoderTimeout
        message is honoured as a fallback (``_timeout_idle_s``). Missing, malformed,
        negative or non-finite gaps are unknown and preserve the ordinary timeout policy.
        Best-effort: a monitor read must never break the drive."""
        try:
            gens = coder_seam.progress_snapshot(fid).get("gens") or []
        except Exception:  # noqa: BLE001 — a monitor read must never break the drive
            gens = []
        timed_out = [g for g in gens if str(g.get("stop_reason") or "").startswith(coder_seam.TIMED_OUT_REASON)]
        gen = (timed_out or gens or [{}])[-1]
        idle = gen.get("idle_s")
        try:
            idle = float(idle)
        except (TypeError, ValueError):
            idle = None
        if idle is not None and math.isfinite(idle) and idle >= 0:
            return idle
        # No usable ring-buffer gap (an evicted/empty buffer, an untapped host) — fall
        # back to an age the host itself may have baked into the message.
        return _timeout_idle_s(str(exc))

    async def _record_timeout_worktree(self, store, fid: str, wt, branch) -> None:
        """#753: record a timed-out dispatch's worktree in the card's work-location ledger,
        so ``board_list_work_locations`` shows where the coder's partial work lives. Runs
        before the drive discards the tree or blocks/parks the card. Best-effort: a missing
        tree records nothing, and any failure (an unreadable HEAD, a store refusal) is
        logged and never breaks the drive."""
        if not wt or not os.path.isdir(str(wt)):
            return
        try:
            sha = ""
            try:
                rc, out, _err = await worktree._git(str(wt), "rev-parse", "--verify", "HEAD")
                if rc == 0 and re.fullmatch(r"[0-9a-fA-F]{7,64}", out.strip()):
                    sha = out.strip()
            except Exception:  # noqa: BLE001 — the head is optional evidence
                sha = ""
            entry = {
                "id": TIMEOUT_WORKTREE_LOCATION_ID,
                "path": str(wt),
                "purpose": (
                    "worktree of a coder dispatch that timed out (#753) — the coder's partial work at "
                    "the moment it was killed; the drive saves its commits before removing the tree"
                ),
                "branch": str(branch or ""),
                "sha": sha,
            }
            await asyncio.to_thread(store.record_work_location, fid, entry)
        except Exception:  # noqa: BLE001 — recording must never break the drive
            log.warning(
                "[project_board] %s could not record its timed-out worktree %s as a work location",
                fid,
                wt,
                exc_info=True,
            )

    async def _retire_timeout_worktree(self, store, fid: str, wt) -> None:
        """#753: mark the card's live ``timeout-worktree`` work location for ``wt`` retired —
        the ONE place every removal or rebuild of this drive's tree retires it (the terminal
        ``_discard_tree``, and the fresh-build removal a retry, tier climb or provider-stall
        retry goes through), so the health sweep never probes a missing or reused path.
        The entry keeps its path, branch and sha as evidence. Best-effort: a ledger failure
        is logged and never interrupts tree cleanup."""
        if not wt:
            return
        try:
            ledger_store = store or self._store()
            if not hasattr(ledger_store, "list_work_locations"):
                return
            ledger = await asyncio.to_thread(ledger_store.list_work_locations, fid)
            for entry in ledger.get("entries") or []:
                if (
                    entry.get("id") == TIMEOUT_WORKTREE_LOCATION_ID
                    and entry.get("path") == str(wt)
                    and not entry.get("retired")
                ):
                    state = {k: v for k, v in entry.items() if k in work_locations.FIELDS}
                    await asyncio.to_thread(ledger_store.record_work_location, fid, {**state, "retired": True})
        except Exception:  # noqa: BLE001 — ledger failure must not interrupt tree cleanup
            log.warning("[project_board] %s could not retire its timed-out worktree %s", fid, wt, exc_info=True)

    def _timeout_block_detail(self, fid: str, wt) -> str:
        """#753: the lines a timeout's block/park reason gains — the worktree the dispatch ran
        in and a bounded tail (``coder_seam.TIMEOUT_TAIL_CAP``) of the timed-out gen's last
        output. Starts with a blank line, so the reason's first line stays as it was.
        Best-effort: an unreadable buffer yields just the worktree line (or nothing)."""
        try:
            tail = coder_seam.timeout_output_tail(fid)
        except Exception:  # noqa: BLE001 — a monitor read must never break the drive
            tail = ""
        lines = []
        if wt:
            lines.append(f"timed-out worktree: {wt}")
        if tail:
            lines.append(f"coder's last output before the timeout:\n{tail}")
        return ("\n\n" + "\n".join(lines)) if lines else ""

    def _timeout_escalation_context(self, fid: str) -> str:
        """Feedback for an escalated dispatch whose PRIOR attempt TIMED OUT (#146).

        A ``CoderTimeout`` climbs the tier ladder (``_drive``), but on its own the
        stronger model would get a BYTE-IDENTICAL prompt: zero signal that a prior
        attempt ran out of time, how long it ran, or what it was doing when killed.
        Mine the progress ring buffer (``coder_seam.progress_snapshot``) for the
        timed-out gen's elapsed time, the last tool in flight, and the thought tail,
        and lead the re-dispatch with them. Returned as the drive's timeout note, which
        rides the same rejected-attempt block a CI/review bounce uses. Best-effort: a
        missing/empty snapshot still yields a usable "prior attempt timed out, produced
        no diff" note — a monitor read must never break escalation.

        Mined from the gen that TIMED OUT — the seam stamps its stop reason — not simply
        the last one: in a max-mode fan-out that is just the last candidate, which may
        have failed fast on something else, and the note then described the wrong
        attempt ("ran ~0.0s", no tool; #425 review). The last gen is only the fallback
        for a buffer that carries no stamp (an older gen, an untapped host)."""
        try:
            gens = coder_seam.progress_snapshot(fid).get("gens") or []
        except Exception:  # noqa: BLE001 — a monitor read must never break escalation
            gens = []
        timed_out = [g for g in gens if str(g.get("stop_reason") or "").startswith(coder_seam.TIMED_OUT_REASON)]
        gen = (timed_out or gens or [{}])[-1]
        elapsed = gen.get("elapsed_s")
        ran_for = f"ran ~{elapsed}s and " if elapsed is not None else ""
        lines = [
            "A PREVIOUS attempt at this feature TIMED OUT and was killed — it "
            f"{ran_for}produced NO diff (nothing was committed). You are a stronger "
            "model taking over: be decisive, avoid open-ended exploration, and make "
            "the edits early rather than reading indefinitely.",
        ]
        cur = gen.get("current_tool") or {}
        if cur.get("name"):
            locs = ", ".join(cur.get("locations") or [])
            where = f" on {locs}" if locs else ""
            lines.append(
                f"- Last tool in flight when it was killed: {cur['name']} ({cur.get('status', 'running')}){where}."
            )
        else:
            recent = gen.get("recent_tools") or []
            if recent:
                last = recent[-1]
                lines.append(f"- Last observed tool: {last.get('name', 'tool')} ({last.get('status', '')}).")
        tail = (gen.get("thought_tail") or "").strip()
        if tail:
            lines.append(f"- Its last reasoning before the timeout (it never converged):\n{tail}")
        return "\n".join(lines)
