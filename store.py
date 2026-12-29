"""Board store — a thin wrapper over **beads** (`br`), the DAG/status authority (D8).

The board is no longer a separate SQLite store; it's a **projection over beads**
(`.beads/*.db` + git-committed JSONL) — so there is nothing to drift out of sync
with the work graph (the 82-phantom class is structurally impossible). Each feature
is a `br` issue; the 6-state board is a projection of `br` status + labels:

    backlog       status=open      (no `ready` label)
    ready         status=open      + label `ready`     (gate: spec + acceptance_criteria)
    in_progress   status=in_progress
    in_review     status=in_progress + label `in-review` (+ external_ref = pr_url)
    done          status=closed
    blocked       (flag) label `blocked` (+ a comment with the reason)

Hierarchy is `br` issue types (epic → milestone → feature) linked by parent-child
deps; the DAG is `blocks` edges. `br ready` is the puller's unblocked queue — and
because a dependent leaves `ready` until its blocker is **closed**, the foundation
**merge-gate** falls out for free (only the merge webhook closes a bead → done).
Escalation rides as labels (`diff:`, `tier:`, `attempt:`).

Two invariants live here, as before:
  1. **Ready gate** — `mark_ready` adds the `ready` label only if the bead carries a
     description (spec) + acceptance_criteria.
  2. **One Done edge** — only `record_merge` (the webhook) runs `br close`.

Notes on `br` quirks pinned down empirically (br 0.1.x):
  - `br ready --type X --label Y` returns nothing (filter AND bug); use `--label`
    alone and filter `issue_type` in Python.
  - parent-child deps do NOT block `br ready` (epics can stay open); `blocks` do.
  - create takes `--description` but NOT `--acceptance-criteria`/`--design`; set
    those with a follow-up `br update`.
"""

from __future__ import annotations

from .block_pages import after_transition
from .link_events import after_terminal

import asyncio
import contextlib
import contextvars
import functools
import json
import logging
import math
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import types
import time
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse
from urllib.request import urlopen

from . import _TERMINAL_STATES, br_fetch, work_locations, work_snapshot
from . import gates as publish_gates
from . import merge_state_hold, release_freeze, review_coverage_hold, risk_hold
from .projects import IMPLICIT_MARKER, canonical_tier, normalize_coder_tiers

log = logging.getLogger("protoagent.plugins.project_board")

# The binary every board op shells. Resolution (br_fetch.resolve_br_bin): an explicit
# `BR_BIN` env > a previously auto-fetched binary (v0.43.0, the instance plugin-data
# dir) > plain `br` on PATH. A module ATTRIBUTE read at call time — the auto-fetch
# re-points it in place when a fetch lands (no restart), and setup_check probes it.
BR = br_fetch.resolve_br_bin()

# `br` surfaces a DATABASE_ERROR (SQLite `database is locked`/`busy`) when two br
# processes write the same `.beads/*.db` concurrently (the loop + a tool call, say) —
# transient contention that clears on a short retry. Retry ONLY that class (a bad-arg
# failure is not going to fix itself) with a small exponential backoff so a create/
# update isn't lost to a lock it merely lost the race for.
#
# The window is sized for REAL WAL contention, not a token retry (#116): the loop polls
# the same DB on a 30s tick while boarding writes, so a create-plus-enrich races the
# poller by construction and a budget shorter than a WAL checkpoint keeps losing. 6
# attempts backing off 0.1 → 0.2 → 0.4 → 0.8 → 1.6 → 3.2s give a ~6.3s total window —
# enough to outlast typical write contention without holding a turn for minutes. The old
# 4-attempt, 0.7s budget lost the `bd-ud1` enrichment write, dropping its `source_issue`.
_DB_RETRY_ATTEMPTS = 6
_DB_RETRY_DELAY = 0.1  # seconds; doubles each retry (0.1 → 0.2 → 0.4 → 0.8 → 1.6 → 3.2, ~6.3s total)
_DB_CONTENTION_RE = re.compile(r"DATABASE_ERROR|database is (?:locked|busy)", re.IGNORECASE)

# How long ONE `br` subprocess may run before it is stopped (#404). `br` normally answers
# in well under a second — a `br list` on a 16 MB production board measured 0.058s right
# after four stalls — so a call that reaches this is stalled, not slow, and waiting longer
# only holds the single-flight lock below while every other board read queues behind it.
# It sits ABOVE br's own write-lock wait (30s on br 0.2.16): at exactly 30s the store
# stopped br milliseconds before br would have reported the lock itself, turning a
# diagnosable DATABASE_ERROR (which `_run` retries) into an opaque stall. A stall is NOT
# retried here: the caller's own cadence (the next tick, the next poll) is the retry.
_BR_TIMEOUT_S = 45.0
# A stalled `br` is asked to stop before it is killed: SIGTERM to its process group, this
# long to exit, then SIGKILL. br handles SIGTERM so it does not strand frames in the WAL,
# which a SIGKILL mid-write could; the group (its own session) takes any child with it.
_BR_TERM_GRACE_S = 2.0
# A call that SUCCEEDED but took this long is logged, so the timeout above can be judged
# against real latencies instead of guessed at — and a board creeping toward it is visible
# before a tick fails, not after.
_BR_SLOW_S = 10.0
# The most ids one `br show` projection read carries (#404). `list_features` used to show
# every row in ONE call — ~350 ids on a board with a long Done history — so a single
# contended read ran past the timeout and took the whole loop tick down with it. Batches
# bound each call's work and let other board reads take the lock between them.
_SHOW_BATCH = 100

# ONE `br` at a time per process (the DB-race issue). beads-rust readers can see a
# short WAL read while another `br` process checkpoints ("WAL file is corrupt: short
# read at frame N", "could not open storage cursor on root page N") — transient, but
# the loop, the API routers and the agent's tools all shell `br` from their own
# threads now (#258), so two `br` processes from THIS member overlap routinely. The
# lock lives in a process-stable sys.modules slot (the #178 pattern): a plain module
# global would hand a reloaded router module a DIFFERENT lock from the running loop's.
_BR_LOCK_SLOT = "project_board.br_lock::" + (__name__.rsplit(".", 1)[0] if "." in __name__ else __name__)


def _br_lock() -> threading.Lock:
    """The process-wide `br` mutex, installed ATOMICALLY.

    `get`-then-`set` is two operations: two threads racing the first call each see an
    absent slot, each build a holder with its OWN Lock, and each return the one it
    built — so both "hold the lock" at once and two `br` subprocesses overlap, which is
    the exact race the lock exists to remove. `sys.modules` is a plain dict, so
    `setdefault` settles it under the GIL: every caller gets whichever holder landed
    first, including the thread whose holder lost."""
    holder = sys.modules.get(_BR_LOCK_SLOT)
    if holder is None:
        holder = types.ModuleType(_BR_LOCK_SLOT)
        holder.__doc__ = "Process-stable holder for project_board's single-flight `br` lock — data, not code."
        holder.lock = threading.Lock()
        holder = sys.modules.setdefault(_BR_LOCK_SLOT, holder)
    return holder.lock


# ONE task delivery/verification at a time per CARD, per process (#432 review). The task
# edges are check-then-act across several `br` calls — read the state, then write the
# deliverable, the stamp, the label, the ledger — and `_br_lock` single-flights each CALL,
# not the sequence. So two deliveries of one card from two threads (the #399 timeline: the
# self-drive's board_deliver and a PM "repair" three seconds apart, one process) both read
# in_progress and BOTH landed, the second silently becoming the deliverable of record.
# Held across the whole edge, the read and its writes are one step: the second caller sees
# in_review and is no-op'd or refused. Same process-stable slot as `_br_lock`, for the same
# reason. RE-entrant: a rejection in record_verification runs requeue, which takes it too.
# It does not serialize two PROCESSES sharing one store; beads offers nothing to CAS on.
_CARD_LOCK_SLOT = "project_board.card_locks::" + (__name__.rsplit(".", 1)[0] if "." in __name__ else __name__)


def idempotency_label(key) -> str:
    """The `idem:<hash>` label for a caller's idempotency key (#717), or "" when no key is
    given. Hashed so any string (spaces, `/`, `#`, any length) fits beads' label rules; the
    key is stripped first, so a retry that adds whitespace names the same work."""
    k = str(key or "").strip()
    if not k:
        return ""
    import hashlib

    return LABEL_IDEM_PREFIX + hashlib.sha256(k.encode("utf-8")).hexdigest()[:24]


def dup_of_label(fid: str) -> str:
    """The `dup-of:<id>` label a guarded duplicate cancel stamps (#717). Beads labels allow
    only alphanumerics, `-`, `_` and `:`, so any other character of the id (the `.` of a
    child id like `bd-0ia51.33`) is written as `_`; the audit reason keeps the exact id."""
    return LABEL_DUP_OF_PREFIX + re.sub(r"[^A-Za-z0-9_:-]", "_", str(fid))


def _card_lock_for(key: tuple[str, str]) -> threading.RLock:
    """The process-wide lock for one card (``key`` = (board store, fid)), created on first
    use. Installed like ``_br_lock`` — `setdefault` on the slot and on the map settles a
    first-call race so every caller gets the SAME lock."""
    holder = sys.modules.get(_CARD_LOCK_SLOT)
    if holder is None:
        holder = types.ModuleType(_CARD_LOCK_SLOT)
        holder.__doc__ = "Process-stable holder for project_board's per-card task-edge locks — data, not code."
        holder.guard = threading.Lock()
        holder.locks = {}
        holder = sys.modules.setdefault(_CARD_LOCK_SLOT, holder)
    with holder.guard:
        return holder.locks.setdefault(key, threading.RLock())


def _task_edge(method):
    """Run a BeadsBoard task-edge method (``method(self, fid, …)``) under its card's lock
    — see ``_card_lock_for``. A decorator rather than a wrapper method so each edge's
    `br` calls stay in the method that owns them (tests/test_external_seams.py)."""

    @functools.wraps(method)
    def locked(self, fid, *args, **kwargs):
        with self._card_lock(fid):
            return method(self, fid, *args, **kwargs)

    return locked


# The `br` subcommands that can change what a card PROJECTS as: its status, labels, title
# or external ref. One outdates the agent's working-state snapshot (#401, see `_run`).
# `comments` and `dep` cannot: the working-state line is id + state + title + next-action
# hint, and none of those read either one.
_PROJECTION_WRITES = frozenset({"create", "update", "close", "reopen", "delete"})
# The `br` commands that change nothing. Anything else may change what a listing row shows
# (a comment carries a blocked reason, a dependency edge sets dag_blocked).
_BR_READS = frozenset({"list", "show", "ready"})

# `br` plain-mode not-found text (stderr). The --json path is matched on the structured
# ISSUE_NOT_FOUND code instead, so this only backstops a non-json `show`.
_NOT_FOUND_RE = re.compile(r"\bissue not found\b", re.IGNORECASE)


def _format_br_error(err: dict) -> str:
    """Render a `br --json` error object as one readable line for a BoardError."""
    if not err:
        return ""
    msg = str(err.get("message") or "").strip()
    code = str(err.get("code") or "").strip()
    hint = str(err.get("hint") or "").strip()
    head = f"{code}: {msg}" if code and msg else (msg or code)
    return f"{head} ({hint})" if head and hint else head


def _contention_in_json(out) -> str:
    """Detect DB contention that `br` wrote as structured JSON on stdout with a ZERO
    exit code (#116) — a failure shape a bare `returncode == 0` check sails right past,
    so the retry loop never fires and the write is silently lost. Parse stdout and, if
    it's an error-shaped object (an ``error`` / ``message`` / ``code`` / ``status`` /
    ``detail`` field whose text names contention), return that text so ``_run`` retries
    it exactly like a stderr DATABASE_ERROR. Returns '' for a normal payload (a list of
    beads, a bead object, empty) — only error-shaped keys are sniffed, so a legit
    `status: "open"` can never be mistaken for a lock."""
    s = str(out or "").strip()
    if not s.startswith("{"):  # normal br JSON payloads are lists ('[') or empty
        return ""
    try:
        obj = json.loads(s)
    except ValueError:
        return ""
    if not isinstance(obj, dict):
        return ""
    # br 0.2.x nests the failure: {"error": {"code": "DATABASE_ERROR", "message": …}} —
    # the flat 0.1.x shape this sniff was written for put the text straight on the key.
    # Look inside a dict-valued `error` too, or every 0.2.x contention error is
    # invisible here and the retry built for it never fires (#290).
    nested = obj.get("error")
    if isinstance(nested, dict):
        for key in ("code", "message", "detail"):
            val = nested.get(key)
            if isinstance(val, str) and _DB_CONTENTION_RE.search(val):
                return f"{nested.get('code') or ''}: {nested.get('message') or val}".strip(": ")
    for key in ("error", "message", "code", "status", "detail"):
        val = obj.get(key)
        if isinstance(val, str) and _DB_CONTENTION_RE.search(val):
            return val
    return ""


def _issues_envelope(parsed):
    """Normalize `br --json` across the two envelope shapes beads has shipped (#138).

    beads 0.1.x returns a BARE list for `br list`/`br ready` (``[]`` / ``[{…}, …]``) and a
    single-element list for `br show`. beads 0.2.x (≥0.2.16) wraps list payloads in an
    envelope — ``{"issues": [...], "total": N, "has_more": bool, …}``. Every call site here
    consumes the *list* (or a bare `br show` bead dict), so unwrap the envelope to its
    ``issues`` list and pass everything else through untouched::

        [ … ]                → [ … ]        (0.1.x list, unchanged)
        {"issues": [ … ], …} → [ … ]        (0.2.x envelope, unwrapped)
        {"id": "bd-1", …}    → {"id": …}    (bare `br show` bead, unchanged — no "issues" key)
        None                 → None

    Non-breaking in BOTH directions: neither a br upgrade nor a downgrade needs a code
    change, so the move stays reversible (the whole point — #138 was rolled back live in
    ~30s when the raw envelope reached iterators that expected a list)."""
    if isinstance(parsed, dict) and "issues" in parsed:
        return parsed["issues"]
    return parsed


def _warn_blocking_on_event_loop(op: str) -> None:
    """Detect a blocking ``br`` invocation ON an asyncio event-loop thread (#258).

    ``_run`` blocks on a `br` subprocess (``_BR_TIMEOUT_S``) and ``time.sleep`` (the
    contention backoff, ~6.3s worst case) — on the event-loop thread that stalls
    EVERY coroutine (the tick, all routes) for the duration. Async callers must
    offload store work via ``asyncio.to_thread``; this module-level seam is how
    that contract is detected — tests patch/observe it, production logs a warning.
    Observational, NOT a raise: the loop/API offloads land in their own cards, so
    the legacy on-loop call sites must degrade to a loud log, not a dead tick."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # a worker/plain thread with no running loop — the right place to block
    log.warning(
        "[project_board] blocking `br %s` on the event-loop thread — wrap the store call in asyncio.to_thread (#258)",
        op,
    )


# A call that waited this long IN TOTAL for the single-flight `br` lock says so (#805): the
# board tool's reply carries one line, and the lock wait is logged at WARNING. `br` itself
# was not slow in that case, it had not started; `_BR_SLOW_S` covers a slow `br`.
_BR_WAIT_NOTICE_S = 2.0


class BrWait:
    """Seconds one logical call (a board tool call) spent waiting for the `br` lock,
    summed over every `br` command it ran. One call can fan out across threads
    (``asyncio.to_thread`` copies the context, so the workers share this object), hence
    the lock around the sum."""

    __slots__ = ("_lock", "_seconds", "wrote")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seconds = 0.0
        # Set once the call ran a `br` command that is not a plain read. The tool wrapper
        # then tells the shared read cache, so board_list never answers that agent with a
        # listing from before its own write (#805).
        self.wrote = False

    def add(self, seconds: float) -> None:
        with self._lock:
            self._seconds += max(0.0, seconds)

    @property
    def seconds(self) -> float:
        with self._lock:
            return self._seconds


# The CURRENT call's counter, or None outside a tracked call (the loop, the sweep, the
# routes: they pay nothing but the one `.get()`). Context-local, so two calls on two
# threads, or two tasks on one event loop, never see each other's counter.
_BR_WAIT: contextvars.ContextVar[BrWait | None] = contextvars.ContextVar("project_board_br_wait", default=None)


@contextlib.contextmanager
def track_br_wait():
    """Count the `br`-lock wait of everything run inside the ``with`` block, per call.

    Yields the ``BrWait`` to read once the work is done. A nested block gets its own
    counter and adds its total to the enclosing one on exit, so neither loses time."""
    outer = _BR_WAIT.get()
    wait = BrWait()
    token = _BR_WAIT.set(wait)
    try:
        yield wait
    finally:
        _BR_WAIT.reset(token)
        if outer is not None:
            outer.add(wait.seconds)
            outer.wrote = outer.wrote or wait.wrote


def credit_br_wait(seconds: float) -> None:
    """Add ``seconds`` of `br`-lock wait to the current call's counter: a wait that was
    paid on another thread on this call's behalf (the shared read cache's listing)."""
    wait = _BR_WAIT.get()
    if wait is not None:
        wait.add(seconds)


def br_wait_notice(seconds: float, *, failed: bool = False) -> str:
    """The one line a board tool adds to its reply when it waited ``seconds`` in total for
    the board store, or ``""`` under ``_BR_WAIT_NOTICE_S`` (the reply is then unchanged)."""
    if seconds < _BR_WAIT_NOTICE_S:
        return ""
    waited = f"Waited {seconds:.1f} s for the board store (busy with other board work)"
    if failed:
        return f"{waited} before this error; the wait was a queue, not a hang."
    return f"{waited}; the answer is current."


def _note_br_lock_wait(args: tuple[str, ...], waited: float) -> None:
    """Record one `br` command's wait for ``_br_lock`` (#805): add it to the current
    call's counter, and warn when this one wait alone passed ``_BR_WAIT_NOTICE_S``."""
    wait = _BR_WAIT.get()
    if wait is not None:
        wait.add(waited)
    if waited >= _BR_WAIT_NOTICE_S:
        log.warning(
            "[project_board] `br %s` waited %.1fs for the board store lock (other board work "
            "held it) before it started; that is queueing, not a slow `br`",
            _brief_cmd(args),
            waited,
        )


# Labels that encode board state / escalation (everything else is free-form).
LABEL_READY = "ready"
LABEL_IN_REVIEW = "in-review"
LABEL_BLOCKED = "blocked"
# WHY a feature is blocked, as the failure classifier's category (failures.classify):
# `blocked-class:transient` / `-rate-limit` / `-merge-conflict` / `-auth` / `-terminal` /
# `-provider-unavailable` (#420), plus the loop's own `-dispatch-infra` (#339),
# `-too-wide` (#378: parked for a split after repeated timeouts) and `-stranded-work` (#405).
# A single REPLACED label (the `gens:` pattern) so the projection can tell a block that
# will clear itself from one that needs a human — WITHOUT a `br show` per card to read
# the `blocked:` comment. Underscores in a category are hyphenated: beads' label
# validator takes alphanumerics and hyphens (the #101 lesson).
LABEL_BLOCKED_CLASS_PREFIX = "blocked-class:"
# The class for an operator-owned block set BY HAND (#406): board_block_feature with
# owner='operator' (owner is REQUIRED there, bd-t3286) and POST /features/{fid}/block's
# default — a person or the PM parking a card on something outside the
# board. `flag_blocked` otherwise infers a class from the reason with the coder-failure
# classifier, and that classifier reads prose as an error message: "waiting on the network
# team" matched `network` → transient, and the blocked sweep cleared the hold and REQUEUED
# the card to ready — promoting a backlog card straight past the Ready gate. A human's
# block is a decision, not a failure; only its author knows when it is over, so it is
# never self-healing.
MANUAL_BLOCK_CLASS = "terminal"
# Explicit agent-owned holds require release, never failure recovery.
AGENT_HOLD_CLASS = "agent-hold"
# A SECOND terminal edge (#47): a feature closed because it was created in error
# (bad decomposition, duplicate, scope cut) — closed like `done`, but tagged so the
# projection shows a distinct `cancelled` state and reconcilers/retro never mistake it
# for shipped work. Preserves the one-Done-edge invariant (only record_merge → `done`).
LABEL_CANCELLED = "cancelled"
# #717: a card created with an idempotency key carries `idem:<hash>` (stamped by `br create`
# itself, so it is durable from the first write), and a duplicate cancel records the card it
# deferred to as `dup-of:<id>`.
LABEL_IDEM_PREFIX = "idem:"
LABEL_DUP_OF_PREFIX = "dup-of:"
# Archival (#115): a terminal feature (done/cancelled — `_TERMINAL_STATES`, shared
# with the tool-boundary dedup) whose `closed_at` has aged past the archive window is
# labeled `archived` by the loop's health sweep. It leaves the DEFAULT list_features
# projection (and so board_list + the board view) but is NEVER deleted: the bead, its
# history, and the git-backed JSONL are untouched, and `include_archived=True`
# restores the exhaustive view. Consumers whose reads must span history (board_retro)
# opt in explicitly — inheriting the default exclusion would silently turn "all time"
# into "the last archive_after_days days" (the #114 class, one layer up).
LABEL_ARCHIVED = "archived"
ARCHIVE_AFTER_DAYS_DEFAULT = 7.0
# The count half of archival (#793): a busy board closes more cards inside the age
# window than a Done column can show, so `archive_stale(keep_done=N)` also keeps only
# the newest N terminal cards live. This is the default the loop will pass; the store
# method's own default stays 0 (no cap), so a caller that does not ask gets age-only.
ARCHIVE_KEEP_DONE_DEFAULT = 100
# The purge: archival only adds a label, so the store kept every card it ever closed, and
# every `br` read and write paid for all of them (one board: a 25 MB issues.jsonl, 99%
# archived cards, re-read about once a second). `compact_store` removes cards that are
# archived AND closed longer than `purge_after_days` by REBUILDING the store from a trimmed
# issues.jsonl, never with `br delete`: bulk `br delete --hard` corrupted the board db
# (br 0.2.16, "Rowid out of order") and took ~1 min per 100 cards (#872). Each removed
# record goes to a cold `archive.jsonl` beside the db first. 0 (the default) keeps
# everything. A rebuild runs only once COMPACT_MIN_CARDS cards are due, so a busy board
# rebuilds about once a day, not every sweep.
PURGE_AFTER_DAYS_DEFAULT = 0
PURGE_COLD_FILE = "archive.jsonl"
COMPACT_MIN_CARDS = 50
COMPACT_RETRY_AFTER_S = 6 * 3600  # after a failed rebuild, wait this long before trying again
_NEVER_USED = re.compile(r"^Page \d+: never used$")
# br 0.7.x refuses its automatic JSONL export when issues.jsonl disagrees with the db's
# record of its last export ("Sync conflict"). The write itself landed; only the export
# stopped. On a store last written by br <= 0.3 this is a false alarm (0.7.x hashes
# timestamps differently): the content is identical, so one forced export re-baselines it.
# When the JSONL really holds changes the db lacks, nothing is overwritten and the
# operator is told what to run (``export_conflict_hint``).
_EXPORT_FAIL_RE = re.compile(r"AUTO_FLUSH_FAILED|automatic JSONL export failed|Sync conflict", re.I)
EXPORT_HEAL_RETRY_S = 600.0
_EXPORT_STATE: dict[str, dict] = {}  # db path -> {"checked_at": float, "hint": str, "rechecked_at": float}
_COMPACT_CONFLICT_LOGGED_AT = 0.0  # compaction's conflict-skip warning, at most once per EXPORT_HEAL_RETRY_S
EXPORT_HINT_RECHECK_S = 60.0  # how often a raised store_export warning re-checks whether it was fixed
_EXPORT_STATE_LOCK = threading.Lock()
_EXPORT_CONFLICT = object()  # compaction's "br refused the flush with a sync conflict" sentinel


def _export_differences_at(db: str) -> int | None:
    """How many cards the JSONL holds that the db would lose to a forced export: a card
    only in the JSONL, a JSONL copy updated later than the db's, or the same update time
    with a different status or title (an edit that kept the stamp). A card the db holds
    newer is not counted: the export lags it because br refused to write it. Times
    compare as instants, so 0.2's ``+00:00`` and 0.7's ``Z`` agree. None when either
    side can't be read."""
    import sqlite3

    jsonl = os.path.join(os.path.dirname(db), "issues.jsonl")
    try:
        on_disk: dict[str, tuple] = {}
        with open(jsonl, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    r = json.loads(line)
                    on_disk[r["id"]] = (r.get("status"), r.get("title"), _parse_closed_at(r.get("updated_at")))
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            in_db = {
                row[0]: (row[1], row[2], _parse_closed_at(row[3]))
                for row in con.execute("select id, status, title, updated_at from issues")
            }
        finally:
            con.close()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return None  # unreadable, or a line that isn't a card object: no verdict, nothing forced
    ahead = 0
    for fid, (status, title, stamp) in on_disk.items():
        mine = in_db.get(fid)
        if mine is None:
            ahead += 1
            continue
        db_status, db_title, db_stamp = mine
        if stamp is not None and db_stamp is not None and stamp > db_stamp:
            ahead += 1
        elif stamp == db_stamp and (status, title) != (db_status, db_title):
            ahead += 1
    return ahead


def export_conflict_hint(*, now: float | None = None) -> str:
    """Operator copy for a board whose card export really disagrees with its db, "" when
    none does (the setup check's ``store_export_hint``). A raised warning re-checks its
    store at most every EXPORT_HINT_RECHECK_S and clears once the export holds nothing the
    db lacks, so it goes away after the operator runs either fix, without a restart."""
    now = time.time() if now is None else now
    with _EXPORT_STATE_LOCK:
        due = [
            db
            for db, st in _EXPORT_STATE.items()
            if st.get("hint") and now - st.get("rechecked_at", 0.0) >= EXPORT_HINT_RECHECK_S
        ]
        for db in due:
            _EXPORT_STATE[db]["rechecked_at"] = now
    for db in due:
        if _export_differences_at(db) == 0:
            with _EXPORT_STATE_LOCK:
                _EXPORT_STATE[db]["hint"] = ""
            log.info("[project_board] the card export for %s matches the board database again", db)
    with _EXPORT_STATE_LOCK:
        return " ".join(st["hint"] for st in _EXPORT_STATE.values() if st.get("hint"))


def _export_conflict_copy(db: str, differing: int) -> str:
    beads = os.path.dirname(db)
    return (
        f"The board's card export ({os.path.join(beads, 'issues.jsonl')}) has stopped updating. "
        f"It holds changes to {differing} card(s) that the board's database doesn't have, and br "
        "won't overwrite them. The board keeps working. If those changes should be kept (for "
        f"example a teammate's edits pulled with git), merge them: in {beads} run "
        f"`br sync --merge --db {db}`. If the export is only out of date, rebuild it from the "
        f"board: run `br sync --flush-only --force --db {db}`."
    )


# A feature others build *on*: dependents gate on its MERGE, never its review (vs a
# non-foundation blocker, which can release dependents at in_review under dep_gate:
# review). Inert under the default dep_gate: merge (then every blocker gates on merge).
LABEL_FOUNDATION = "foundation"
# Review-gate sub-states of `in_review` (plan M5, blocking review). `review-pending`
# marks a PR whose adversarial review is running (or was interrupted — the PR
# reconcile finishes it); `changes-requested` marks a feature bounced back to the
# coder with findings (it rides through the requeue so the board shows WHY the
# feature went back). Both are inert when the review gate is off.
LABEL_REVIEW_PENDING = "review-pending"
LABEL_CHANGES_REQUESTED = "changes-requested"
# `review-clean` is the POSITIVE record that the gate ran and found nothing blocking
# — the auto-merge edge requires it when the gate is on. Its absence is NOT proof of
# a review (an inert/unrunnable gate also clears review-pending, lapsing to advisory,
# projectBoard#181), which is exactly why the merge edge can't key off "no
# review-pending". Swapped with the other two by set_review_substate; any requeue
# re-enters via review-pending, which drops it.
LABEL_REVIEW_CLEAN = "review-clean"
# `merge-hold`: the operator's per-card veto on the auto-merge edge — a green,
# verified, reviewed PR the operator still wants to QA by hand (a console layout
# change, a risky migration). The loop never sets or clears it.
LABEL_MERGE_HOLD = "merge-hold"
# A per-card hands-off hold while an agent or operator rewrites its worktree branch.
LABEL_WORKTREE_HOLD = "worktree-hold"
# Pre-ready DESIGN state (plan M6, optional): a large/architectural feature parked
# while its design/due-diligence is worked out (`mark_designing`). Informational for
# the projection/console — the HARD gate is in `mark_ready` (a design referencing an
# ADR is required at that size before the feature can go ready).
LABEL_DESIGNING = "designing"
# Task-type work (#217): a bead with `issue_type: task` rides the SAME board rails as
# a coding feature (ready → claim → in_progress → in_review) but ships a DELIVERABLE
# (a doc, a decision, an artifact ref) instead of a PR: `record_delivery` moves it to
# in_review with no PR, and `record_verification` is its Done edge — a SECOND
# `br close` edge beside record_merge (the cancel_feature precedent), auditable via
# the `verified: <actor>` close reason so the projection/retro can tell the two
# terminal paths apart.
LABEL_TASK = "task"
# Where a task's deliverable rides: `record_delivery` writes a `deliverable: <text>`
# comment (free text can't ride a label — beads' validator, the #101 lesson) and
# `_project` reads the LATEST one back into the `deliverable` field (only `br show`
# carries comments; a `br list` row projects ""). A `deliverable:<ref>` label is the
# fallback for beads authored outside record_delivery with a label-safe ref.
LABEL_DELIVERABLE_PREFIX = "deliverable:"
# Who delivered the task (#316): `record_delivery` stamps a `delivered-by: <actor>`
# comment beside the `deliverable:` record — the actor is the task's assignee AT
# DELIVERY TIME (falling back to the store actor when unassigned), captured then so a
# later reassignment can't rewrite who actually delivered. A comment, not a label:
# actor values are free text (spaces, punctuation) that beads' label validator would
# reject (the #101 lesson, same reason the deliverable text rides a comment). `_project`
# reads the LATEST one back into `delivered_by`, mirroring the deliverable scan; a task
# delivered before this stamp existed has none, so it falls back to `assignee`.
DELIVERED_BY_PREFIX = "delivered-by:"
# Where flag_blocked's human-readable reason rides — free text can't ride a label
# (beads' validator, the #101 lesson), so it is a comment and `_project` reads the
# LATEST one back into `blocked_reason`.
BLOCKED_REASON_PREFIX = "blocked:"
# The two ways a delivered TASK is sent back with something to say: a verifier's rejection
# (`record_verification(approved=False)` writes `verification failed: <feedback>`) and a
# requeue with findings (`record_review_bounce` writes `review requested changes: <why>`).
# `_project` reads whichever came after the task's latest delivery into
# `rejection_feedback`, which the next round's prompt leads with (#432 review).
VERIFICATION_FAILED_PREFIX = "verification failed:"
REVIEW_BOUNCE_PREFIX = "review requested changes"
# Self-verification (#316 S2): when the verifier who approves a task is the same identity
# that delivered it, `record_verification` FLAGS the close with this label rather than
# refusing it — refusal is deliberately out of scope for this slice. Label-safe (a fixed
# token, not free-text actor values, so beads' validator accepts it, unlike the
# `delivered-by:` stamp) and a LABEL so the projection/view can surface self-verified work.
LABEL_SELF_VERIFIED = "self-verified"
# The task Done edge's verifier record (#316 S3a): `record_verification` closes an
# approved task with a `verified: <by>` reason (br surfaces it as the `close_reason`
# field), appending ` (self-verified)` when the verifier was the deliverer — the flag
# itself rides `LABEL_SELF_VERIFIED`, projected separately. `_project` reads the `<by>`
# back into `verified_by`, stripping that suffix so the field is the verifier identity
# alone. ONLY reasons with this prefix are parsed, so the other terminal edges' close
# reasons (`merged:`/`cancelled:`/`done:`) never leak a verifier; a feature or an
# undelivered task has no such reason and projects "". Mirrors record_verification's
# `f"verified: {by}"` format (kept in sync there — this slice is projection-only).
VERIFIED_REASON_PREFIX = "verified:"
SELF_VERIFIED_REASON_SUFFIX = " (self-verified)"
# What the puller admits (#217): coding features AND task-type beads — everything
# else (epics, milestones) stays structural and is never claimed.
PULLABLE_ISSUE_TYPES = ("feature", "task")
# The board states a MANUAL Done edge (#228, mark_done) accepts: only a feature already
# in flight can be hand-closed. backlog/ready have shipped nothing to record; done/
# cancelled are already terminal (re-closing is a no-op or an unwanted state-flip).
_MANUAL_DONE_SOURCE_STATES = ("in_progress", "in_review", "blocked")
# The lanes a card must sit in, UNDERNEATH any block, to take an externally opened PR (#402,
# attach_pr): lanes a card reaches only by passing the Ready gate. It is the lane, not the
# board state: `blocked` is a flag on top of a lane, and deciding on the flag let a backlog
# card that was merely blocked (the Ready gate never run) skip straight into review.
# backlog has not passed the gate (there are no acceptance criteria to review against);
# done/cancelled are terminal. A card IN review takes only its own PR again, as a no-op;
# in_review underneath a block is a card whose earlier PR was closed.
_ATTACH_SOURCE_LANES = ("ready", "in_progress", "in_review")
# Which PROJECT a feature belongs to (#90): a `project:<name>` label naming the entry
# in the board's `projects:` map (projects.py) that owns this feature — so one board
# instance can serve multiple repos, the Ready gate validating each feature's paths
# against ITS project's repo, not the instance default. Stamped at create time from
# the `project` param (default = the board's `default_project`). A label, not a notes
# line: project names are alphanumeric/hyphen, safe for beads' label validator (vs the
# `/`/`#` in a source-issue, which had to move off-label, see NOTES_SOURCE_PREFIX).
LABEL_PROJECT_PREFIX = "project:"
# A project name must round-trip cleanly through a beads label — alphanumeric plus
# hyphen/underscore (colon is the label separator, so it's excluded). A name with any
# other character is rejected at create time with a named error rather than stamping a
# label beads' validator would reject (VALIDATION_FAILED) after the bead already exists.
_PROJECT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")

# Difficulties whose blast radius demands a written design + an ADR reference before
# the feature may go ready (the M6 DESIGN gate in `mark_ready`).
DESIGN_GATED_DIFFICULTIES = ("large", "architectural")
# What counts as "references an ADR": `ADR 0076` / `ADR-76` / `adr/0076` /
# a `docs/adr/0076-…` path — case-insensitive, number required.
ADR_REF_RE = re.compile(r"(?i)\badr[\s/_-]{0,2}\d{1,4}\b|docs/adr/\d{4}-")
# Breadth cap (#143): the most files_to_modify a card of a given difficulty may name
# before the Ready gate refuses it. A card wider than this times out before it lands —
# and a timeout teaches nothing (the single worst failure mode: it burns the tiers with
# zero diff). So the gate forces the author to SPLIT the work.
#
# `large` IS capped (#378). It originally was not, on the theory that a wide card would be
# caught by the design gate instead — large/architectural owe a design citing an ADR. That
# theory was wrong, and a live board disproved it: bd-sxxf was `large` with EIGHT paths, had
# a design citing ADR 0071, passed the design gate cleanly, and then timed out at 1800s
# twice. All four best-of-k candidates had written a complete implementation and simply ran
# out of clock. Design quality and buildable width are different properties, and only the
# second one causes timeouts, so the design gate cannot stand in for a breadth cap.
#
# `architectural` stays uncapped deliberately: it is a decision-shaped card that should
# spawn children rather than be built directly, so a cap there would be measuring the wrong
# thing. Configurable via the `max_files_by_difficulty` config key (threaded to BeadsBoard
# through store_kw, beside repo/base_branch); a None override keeps this default.
MAX_FILES_BY_DIFFICULTY = {"small": 4, "medium": 4, "large": 6}
# Spec-width advisory (#548): the breadth cap above measures a card by its COUNTED
# files_to_modify, but a card can be conceptually wide while naming few files — ds-syt
# (protoContent#609) had 4 files at difficulty medium, yet its spec asked for a radio-menu
# composition + theme-safe portals for menu AND submenu + a focus handoff, and it timed out
# twice at 1800s. Width in the SPEC, not just the file list, is what predicts those
# timeouts. These thresholds trip a non-blocking advisory (it can never refuse — prose
# heuristics are too soft to gate on); they live here beside the breadth cap so both knobs
# are tuned in one place. They are deliberately per-difficulty-free (one threshold each).
SPEC_WIDTH_MAX_CHARS = 2500  # spec prose longer than this looks like several concerns
SPEC_WIDTH_MAX_CRITERIA = 6  # more acceptance-criteria items than this (counted via _decompose_ac)
SPEC_WIDTH_MAX_JOINS = 3  # more "and also"-style concern joins than this
# Case-insensitive phrases that tack a second concern onto a spec sentence. Counted as plain
# substrings of the lower-cased spec; leading/trailing spaces keep them from matching inside
# a word (" plus " won't fire on "plushie"; " additionally" catches "additionally," too).
SPEC_WIDTH_JOINERS = (" and also ", " as well as ", " additionally", " plus ", "; also")
# Files nobody AUTHORS don't count toward the breadth cap (#455). A one-token change in a
# changesets monorepo touches tokens.js + dist/tokens.css + dist/tokens.json (built and
# committed) + a mandatory `.changeset/*.md` — four files, already at the medium cap, for
# one authored edit. The excluded files still reach the coder brief (they are real work the
# PR must carry); they just aren't a measure of how wide the card is. Per project via the
# `breadth_exclude` config key (top-level = every project's fallback). A glob with no `/`
# matches the file name at any depth (gitignore-style); `**` spans directories. The token
# `defaults` inside a configured list expands to this tuple, so a project can ADD globs
# without restating these; a configured list without it REPLACES them (`[]` = count all).
DEFAULT_BREADTH_EXCLUDE = (
    ".changeset/**",
    "pnpm-lock.yaml",
    "package-lock.json",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
    "Cargo.lock",
    "**/dist/**",
    "*.generated.*",
    "CHANGELOG.md",
    "changelog.d/**",
)
_GLOB_DEFAULTS_TOKENS = ("defaults", "default")
# The `(new)` marker a files_to_modify entry carries for a file the card CREATES (#110).
# Stripped before any glob match or cross-card comparison, so `package.json` and
# `package.json (new)` are the same file to the shared-file gate.
_NEW_MARKER_RE = re.compile(r"\s*\(new\)\s*", re.IGNORECASE)


def _files_are_disjoint(a: dict, b: dict) -> bool:
    """The #778 comparison: both cards name files, with no shared path."""
    left = {strip_new_marker(p) for p in a.get("files_to_modify") or [] if str(p).strip()}
    right = {strip_new_marker(p) for p in b.get("files_to_modify") or [] if str(p).strip()}
    return bool(left and right and not left & right)


def _graph_summary(project: str, rows: list[dict]) -> dict | None:
    """Pure snapshot summary with id ordering for stable ties.

    Longest paths are exact for a DAG. For corrupt cycles, ignore DFS back edges
    and report a simple path. Iterative traversal also handles deep chains.
    """
    by_id = {r["id"]: r for r in rows}
    opened = {
        fid: row
        for fid, row in sorted(by_id.items())
        if row.get("board_state") not in _TERMINAL_STATES and str(row.get("project") or "") == project
    }
    if sum(bool(row.get("depends_on")) for row in opened.values()) < 2:
        return None
    deps = {fid: sorted(set(row.get("depends_on") or []) & opened.keys()) for fid, row in opened.items()}
    paths: dict[str, list[str]] = {}
    active: set[str] = set()
    for root in opened:
        if root in paths:
            continue
        active.add(root)
        stack = [(root, iter(deps[root]), [])]
        while stack:
            fid, pending, best = stack[-1]
            dep = next(pending, None)
            if dep is None:
                paths[fid] = best + [fid]
                active.remove(fid)
                stack.pop()
                if stack and len(paths[fid]) > len(stack[-1][2]):
                    stack[-1][2][:] = paths[fid]
            elif dep in paths:
                if len(paths[dep]) > len(best):
                    best[:] = paths[dep]
            elif dep not in active:
                active.add(dep)
                stack.append((dep, iter(deps[dep]), []))
    return {
        "startable_now": [
            fid
            for fid, row in opened.items()
            if all(by_id.get(dep, {}).get("board_state") in _TERMINAL_STATES for dep in row.get("depends_on") or [])
        ],
        "longest_chain": max(paths.values(), key=len, default=[]),
        "no_shared_file_edges": [
            {"feature_id": fid, "depends_on": dep}
            for fid in opened
            for dep in deps[fid]
            if _files_are_disjoint(opened[fid], opened[dep])
        ],
    }


def strip_new_marker(path) -> str:
    """``path`` without its ``(new)`` marker (#110) or a leading ``./``, trimmed — the file
    itself, so `./shared.py` and `shared.py (new)` compare as the same file."""
    p = _NEW_MARKER_RE.sub(" ", str(path or "")).strip()
    while p.startswith("./"):
        p = p[2:]
    return p


@functools.lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern:
    """Compile a path glob, `.gitignore`-style: ``**`` spans any number of directories
    (including none), ``*`` and ``?`` stay inside one path segment. A pattern with no ``/``
    (other than a trailing one) matches at any depth; a leading ``/`` anchors it at the repo
    root. A pattern that matches a directory matches everything under it, so a bare
    ``dist`` covers `dist/x.css` and `pkg/dist/y.js`, as `dist/` does."""
    pat = pattern.strip()
    while pat.startswith("./"):
        pat = pat[2:]
    anchored = pat.startswith("/")
    pat = pat.lstrip("/").rstrip("/")
    if not anchored and "/" not in pat:
        pat = "**/" + pat
    out = []
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile("".join(out) + r"(?:/.*)?\Z")


def path_matches_glob(path, pattern) -> bool:
    """True when the files_to_modify entry ``path`` (marker stripped, leading ``./``
    dropped) matches ``pattern`` (see ``_glob_regex``)."""
    p = strip_new_marker(path)
    pattern = str(pattern or "").strip()
    return bool(p and pattern and _glob_regex(pattern).match(p))


def parse_glob_list(raw, default: tuple = ()) -> tuple[str, ...]:
    """A configured glob list (a YAML list, or one comma/newline separated string). Unset
    (None) is ``default``; the token ``defaults`` inside a list expands to ``default``, so a
    project can add to the built-in list instead of restating it; ``[]`` is an empty list."""
    if raw is None:
        return tuple(default)
    if isinstance(raw, str):
        items = raw.replace("\n", ",").split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        # A typo'd value (`breadth_exclude: true`) must not break every Ready check: say so
        # and keep the default policy.
        log.warning("[project_board] ignoring a glob list of type %s (%r) — using the default", type(raw).__name__, raw)
        return tuple(default)
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if not s:
            continue
        for g in default if s.lower() in _GLOB_DEFAULTS_TOKENS else (s,):
            if g not in out:
                out.append(g)
    return tuple(out)


def split_breadth(files, patterns) -> tuple[list[str], list[str]]:
    """``files`` split into (counted toward the breadth cap, excluded by ``patterns``)."""
    counted: list[str] = []
    excluded: list[str] = []
    for p in files or ():
        if not str(p).strip():
            continue
        (excluded if any(path_matches_glob(p, g) for g in patterns) else counted).append(str(p))
    return counted, excluded


# Files whose only change in a release is a version bump or a regenerated lockfile. A card
# that touches ONLY these is a release chore (#585): decomposing it yields no independently
# buildable slices, so a repeated timeout parks it for a longer coder budget rather than
# filing a split. Matched `.gitignore`-style via ``path_matches_glob`` (so `*.lock` catches
# any lockfile and `changelog.d/**` any changelog fragment), after the `(new)` marker is
# stripped.
RELEASE_FILE_GLOBS = (
    "pyproject.toml",
    "protoagent.plugin.yaml",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "uv.lock",
    "*.lock",
    "CHANGELOG.md",
    "changelog.d/**",
)

# A #378 timeout-decomposition task is filed with this title prefix (``Decompose <card> —
# …``). It is the single authoritative signal for "this is a decompose task", shared by
# ``no_decompose_reason`` (never split a split) and ``is_decompose_task`` (keep it on the
# self-dispatch path) so the two can never disagree about what one is.
DECOMPOSE_TITLE_PREFIX = "Decompose bd-"


def no_decompose_reason(title, files_to_modify) -> str:
    """Pure predicate (#585): the reason a card must NOT be auto-decomposed on a repeated
    coder timeout, or ``""`` when it may be split as usual (#378).

    A repeated ``CoderTimeout`` normally parks a card and files a decompose task. Two kinds
    of card must never take that path, because splitting them produces nothing useful:

    - a RELEASE CHORE — its title starts with ``chore: release``, or EVERY file it touches
      is a version manifest or lockfile (``RELEASE_FILE_GLOBS``: pyproject.toml, *.lock,
      CHANGELOG.md, changelog.d/**, …). A version/lockfile bump has no buildable slices.
    - a DECOMPOSE TASK itself — its title starts with ``Decompose bd-``. Splitting a split
      is a loop (the timed-out decompose task that motivated #585).

    For either, the fix is a longer coder budget (raise ``coder_timeout_s`` and unblock),
    not more slices. An empty ``files_to_modify`` is NOT treated as version/lockfile-only —
    a card that declares no files is left splittable, falling through to ``""``."""
    t = str(title or "").strip()
    if t.startswith("chore: release"):
        return "release chore (title starts with 'chore: release')"
    if t.startswith(DECOMPOSE_TITLE_PREFIX):
        return "decompose task (never split a split)"
    files = [p for p in (files_to_modify or []) if str(p).strip()]
    if files and all(any(path_matches_glob(p, g) for g in RELEASE_FILE_GLOBS) for p in files):
        return "only version/lockfile files touched"
    return ""


def is_decompose_task(feature: dict) -> bool:
    """True for a #378 timeout-decomposition task — a self-assigned board-management task
    the board files with the title ``Decompose <card> — …``.

    Such a task embeds the oversized card's spec and acceptance criteria VERBATIM
    (``ORIGINAL SPEC`` / ``ORIGINAL ACCEPTANCE CRITERIA``), so a command named in that
    copied text would otherwise make :func:`project_board.loop.prompt.is_execution_task`
    read it as an execution task (#654). But its real job is to call the board's own
    feature tools (``board_create_feature`` / ``board_cancel_feature`` /
    ``board_mark_ready``) over the first-party self-dispatch path (#311) — an ACP coder has
    none of those tools — so ``_dispatch_task`` must keep it on ``_dispatch_self`` whatever
    the copied text names. Recognized by the same title convention
    :func:`no_decompose_reason` uses."""
    return str(feature.get("title") or "").strip().startswith(DECOMPOSE_TITLE_PREFIX)


PRIORITY_MIN = 0
PRIORITY_MAX = 4
# Cumulative generations `coder.solve()` has spent on this feature (ADR 0064 P2 board
# seam) — `gens:<total>`, replaced (not accumulated as separate labels) each time so a
# single label always carries the running total for `portfolio_rollup` to read.
LABEL_GENS_PREFIX = "gens:"
# Persisted loop fix budgets (#259) — `budget:<kind>:<n>`, ONE label per kind,
# replaced (never accumulated) each write: the `gens:` pattern. The loop's bounded
# re-dispatch counters (ci-fix, goal-fix, rebase, …) used to live only in fid-keyed
# dicts that died with the process, so a restart re-armed every exhausted budget and
# a bead the old loop was about to block got re-dispatched forever. Bead state is
# the durable source of truth: the loop's dicts are CACHES seeded back from these
# labels on first consult, and the merge / tier-climb edges clear label and cache
# together (`clear_budgets`).
LABEL_BUDGET_PREFIX = "budget:"
# A card's own coder time budget (#753) — `coder-timeout:<seconds>`, ONE label, replaced
# each write (the `diff:` pattern). Set by board_create_feature/board_update_feature for a
# card whose run needs longer than the board-wide `coder_timeout_s` (a long measurement
# task); the loop's dispatches use it in place of the global value. Whole seconds, so the
# label is a plain digit run the beads label validator always accepts.
LABEL_CODER_TIMEOUT_PREFIX = "coder-timeout:"
# Crash-salvage record (#91) — `verified:<sha>`, replaced (never accumulated) each time
# coder.solve()'s verify boundary promotes a test-PASSING candidate. Written on the bead
# (not loop memory) so it survives a crash between verify and open_pr; recovery's no-PR
# path checks it and resumes at promote→fixups→gate→open_pr instead of rebuilding fresh.
# The branch/worktree are the CANONICAL `feat/<id>` / `feat-<id>` names (the record is
# written post-promote), so the sha is the only piece that must ride the label; the full
# {branch, sha, worktree} triple lands in a comment for the audit trail.
LABEL_VERIFIED_PREFIX = "verified:"
# Shutdown-resume record — `stranded:<sha>`, replaced (never accumulated) when `stop()`
# saves a mid-dispatch card's dirty tree to a `stranded/…` branch. The sha is that
# branch's tip; the branch NAME holds `/` and a timestamp, so it rides a
# `stranded resume: ref=… sha=…` comment (the `verified:` label-plus-comment pattern).
# Boot recovery reads both and hands the saved work back to a coder instead of
# rebuilding fresh. It only ever resumes work INTO a coder — it publishes nothing.
# Cleared when the card opens a PR, is cancelled, or the record fails recovery's checks.
LABEL_STRANDED_PREFIX = "stranded:"
# Branch identity (#716) — `slug:<slug>`, recorded ONCE, the first time the loop names
# the card's branch, and never replaced. A card's branch is `feat/<id>-<slug>`; deriving
# the slug from the CURRENT title meant a rename after the PR opened pointed the fix round
# at a branch that does not exist, so it rebuilt off base and opened a second PR. Only the
# SLUG rides the label: `worktree.slugify` yields `[a-z0-9-]` capped at 40 chars, so it has
# no `/` (which beads rejects) and `slug:` + 40 fits beads' 50-char label cap. An empty
# value (`slug:`) records the bare `feat/<id>` shape of a title that slugged to nothing.
LABEL_BRANCH_SLUG_PREFIX = "slug:"
_BRANCH_SLUG_RE = re.compile(r"^(?:[a-z0-9]+(?:-[a-z0-9]+)*)?$")
_BRANCH_SLUG_MAX = 40
STRANDED_RESUME_PREFIX = "stranded resume:"
# In-review VERDICT currency (#131) — `merged-verified:<sha>`, replaced (never
# accumulated) each time the merge-poll reconciler re-runs the gate against the
# MERGED state (branch tip + current origin/<base>) after base moved under an
# `in_review` PR. The sha is the origin/<base> commit the verdict was verified
# against — the ONE field an adjudicator checks: label sha == current
# origin/<base> ⇒ the gate ran on the state that will actually land; anything
# else ⇒ the verdict is stale (unverified, not broken — staleness alone never
# blocks; only a gate FAILURE on the merged state does).
LABEL_MERGED_VERIFIED_PREFIX = "merged-verified:"
# WHICH HEAD a `review-clean` verdict was made against (#323): `review-clean-sha:<sha>`.
# A clean verdict is only meaningful for the code it examined, so it carries that code's
# identity and the merge gate requires the two to match. That is what makes the write
# SAFE without a race window: a push landing at ANY point after the review — before the
# write, during it, or long after — leaves this sha pointing at a dead head, the gate
# refuses, and the card goes back for review. Nothing to check-then-act on, so nothing to
# lose a race to. (Distinct from the reviewed-head stamp, which a clean verdict
# deliberately clears so a LATER changes-requested can't be judged stale — #328.)
LABEL_REVIEW_CLEAN_SHA_PREFIX = "review-clean-sha:"
# How much of a sha a `<prefix>:<sha>` label may carry. beads caps a label at 50 chars
# and refuses the whole `br update` past it, so a long prefix must shorten its sha.
# 12 is git's own abbreviation length and what `merged-verified:` already uses.
SHORT_SHA_LEN = 12
# In-review REVIEW-verdict currency (#328) — `reviewed-head:<sha>`, replaced (never
# accumulated) each time the review gate lands a verdict for an `in_review` PR. The sha
# is the PR HEAD commit the verdict was rendered against, SHORT-abbreviated for the same
# 50-char label cap that forced `merged-verified:` short (#135). It lets the merge-poll
# reconciler tell a `changes-requested` verdict whose head an external/human push moved
# out from under (stale — re-arm the gate for the new head) from one still pinned to the
# reviewed head (current — the rejection stands). Recorded SHA identity, not a timestamp
# or the label's mere presence, so an UNCHANGED rejected head remains rejected.
LABEL_REVIEWED_HEAD_PREFIX = "reviewed-head:"
# The loop opened this card's PR as a DRAFT and holds it there until its own review gate is
# clean (#691), so an external reviewer (the fleet QA panel skips drafts) never races the
# board's gate on a head the board is about to replace. Only a PR carrying this label is
# un-drafted by the gate: a draft the operator set by hand (#207's hold) is never touched.
LABEL_BOARD_DRAFT = "board-draft"
# The board mirrored this card's `merge-hold` onto its GitHub PR (bd-t266a) — the PR's
# `merge-hold` label is the board's, so releasing the bead hold removes it. A PR label with
# no such marker (a human put it on) is never removed by the board.
LABEL_GH_MERGE_HOLD = "gh-merge-hold"
# The PR head an EXTERNAL QA-panel FAIL already bounced the card for (#473) —
# `ext-review-bounced:<sha>`, replaced (never accumulated), SHORT for the 50-char label
# cap. The reconcile bounces a card into a fix round the first time it sees the panel's
# FAIL at a head, and this is what makes it ONCE per head: the same head FAILING again
# after the round (the coder pushed nothing) is held for a human instead of re-bounced,
# and a new push is a new head, which re-arms it. On the bead, not in memory, so a
# restart can't re-bounce a head the last process already bounced.
LABEL_EXTERNAL_REVIEW_BOUNCED_PREFIX = "ext-review-bounced:"
# The PR head whose failed CI jobs the reconcile already RERAN (#487) —
# `ci-rerun:<sha>:<n>`, replaced (never accumulated), SHORT for the 50-char label cap. A
# red rollup is rerun (`gh run rerun --failed`) up to `ci_rerun_max` times per head before
# a coder fix round is spent on what may be a flake; `<n>` is how many reruns this head has
# had. On the bead, not in memory, so a restart can't rerun a head the last process already
# reran. A new push is a new head, which re-arms the allowance; a green rollup clears it.
LABEL_CI_RERUN_PREFIX = "ci-rerun:"
# The PR head a SIGNED external result was already applied at (#767) — `ext-ci:<sha>` for a
# `POST /features/{fid}/ci` failure, `ext-rv:<sha>` for a `POST /features/{fid}/review`
# bounce. Replaced (never accumulated), SHORT for the 50-char label cap. It makes those
# routes apply ONE result per head: a redelivered or repeated result for a head the card
# already acted on is ignored instead of climbing the ladder (or bouncing) a second time.
# A new push is a new head, which re-arms it. On the bead, so a restart can't re-apply.
LABEL_EXTERNAL_RESULT_PREFIX = {"ci": "ext-ci:", "review": "ext-rv:"}
# The ORIGINATING GitHub issue (#97) — a structured `source-issue: owner/repo#N`
# metadata line in the bead `notes` field, beside the files_to_modify path lines.
# NOT a label: beads' label validator only allows alphanumeric/hyphen/underscore/
# colon, so the original `source:owner/repo#N` label died with VALIDATION_FAILED
# on every real write (#101) — `/` and `#` can never ride a label. Set through
# create/update's `source_issue`, projected back as the `source_issue` field the
# loop's PR opener reads to stamp `Fixes #N` (same-repo) / `Refs <url>`
# (cross-repo) on the PR body; absent, the opener falls back to scanning the
# feature text for an issue URL.
NOTES_SOURCE_PREFIX = "source-issue:"
# What `source_issue` accepts: a full GitHub issue URL, or the `owner/repo#N`
# shorthand it normalizes to. Anything else (a bare number, a PR url, free text) is
# rejected with a named error — the field is explicit provenance, so a value that
# can't name ONE exact issue must fail loudly, not store junk the PR opener would
# silently drop.
_SOURCE_ISSUE_URL_RE = re.compile(r"https://github\.com/([^/\s#]+)/([^/\s#]+)/issues/(\d+)/?")
_SOURCE_ISSUE_SLUG_RE = re.compile(r"[^/\s#]+/[^/\s#]+#\d+")
# The requirement LEDGER (#113): acceptance criteria decomposed into tracked items —
# `{id, text, status, decline_reason?}`, status ∈ open|done|declined — one JSON line
# per item in the bead `notes` (`req: {...}`), beside the files_to_modify paths and
# the `source-issue:` metadata line. Prose AC stays the authoring interface; the
# board decomposes it at `mark_ready` (the same seam as the DESIGN gate), and the
# loop's completion gate reads the ledger back — so partial completion is
# distinguishable from completion (a coder satisfying two of five requirements no
# longer produces the same board state as one satisfying five).
NOTES_REQ_PREFIX = "req:"
# Publish gates (`waits_for`): one `waits-for: <spec>` line per external condition the
# card waits on (gates.py has the grammar). NOT a label: beads caps a label at 50 chars
# and refuses the whole `br update` past it (#353), and a real spec
# (`npm:@protolabsai/ui@>=0.63.0 <1.0.0-0`) is routinely longer — and carries `/`, `#`,
# `@`, spaces and `<`, which the label validator would refuse on its own. The notes
# field has none of those limits and already carries structured lines.
NOTES_WAITS_PREFIX = "waits-for:"
NOTES_DECISIONS_PREFIX = "waits-on-decision:"
# The originating chat for the card (ADR 0131 P2b-3): the chat session the create tool
# resolved from its turn's injected state (``origin_session_for``, core P2b-1) — so a card
# minted on a cron/inbox turn binds to the chat that caused it, and a later block page can
# route back to it (loop/drive._notify_operator passes it as InboxStore.add's
# ``origin_session``, core P2a-1). NOT a label: a session id can carry characters (and a
# length) the label validator refuses, and it is single-valued metadata exactly like the
# `source-issue:` line, so it rides the same notes field.
NOTES_ORIGIN_PREFIX = "origin-session:"
# A merge-hold's checkable release condition (#676): one `merge-hold-until: <spec>` line
# per gate spec (the `waits_for` grammar, gates.py), plus ONE `merge-hold-reason: "<json>"`
# line holding the operator's reason so a re-hold can record old → new. Written only for
# a hold that carries an `until`; a plain hold stores nothing here (its reason lives in the
# `merge-hold set:` audit comment, as before). Release clears both. The lines are only
# MEANINGFUL while the `merge-hold` label is on the card — a stale line under no label is
# ignored and dropped on the next hold/release write.
NOTES_MERGE_HOLD_UNTIL_PREFIX = "merge-hold-until:"
NOTES_MERGE_HOLD_REASON_PREFIX = "merge-hold-reason:"
REQ_CLOSED_STATUSES = ("done", "declined")
# A markdown bullet (-/*/+ or `1.`/`1)`) opens a new requirement item; anything else
# is a continuation of the current one (or, with no bullets at all, plain prose = ONE item).
_AC_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")


def budgets_from_labels(labels) -> dict[str, int]:
    """The persisted loop fix-budget counters (#259) from a bead's labels — one
    `budget:<kind>:<n>` label per kind (see ``LABEL_BUDGET_PREFIX``). Shared by the
    projection and the loop's derive-on-claim path so both decode the labels the
    same way. A malformed label (no kind, non-numeric count) is ignored — never
    guess a count."""
    out: dict[str, int] = {}
    for label in labels or []:
        if not str(label).startswith(LABEL_BUDGET_PREFIX):
            continue
        kind, _, num = str(label)[len(LABEL_BUDGET_PREFIX) :].rpartition(":")
        if kind and num.isdigit():
            out[kind] = int(num)
    return out


def external_result_head(labels, kind: str) -> str:
    """The short PR head a signed external ``kind`` (``ci`` / ``review``) result was last
    applied at (#767), or ``""`` when none was."""
    prefix = LABEL_EXTERNAL_RESULT_PREFIX[kind]
    for label in labels or []:
        if str(label).startswith(prefix):
            return str(label)[len(prefix) :]
    return ""


def ci_rerun_from_labels(labels) -> tuple[str, int]:
    """``(short_head, reruns)`` from a bead's ``ci-rerun:<sha>:<n>`` label (#487), or
    ``("", 0)`` when there is none. A malformed count reads as 1: the label only exists
    once a rerun was spent, so it must never re-arm an allowance it cannot parse."""
    for label in labels or []:
        if not str(label).startswith(LABEL_CI_RERUN_PREFIX):
            continue
        head, _, num = str(label)[len(LABEL_CI_RERUN_PREFIX) :].partition(":")
        if head:
            return head, int(num) if num.isdigit() and int(num) > 0 else 1
    return "", 0


def replace_prefixed_label_args(labels, prefix: str, desired: str) -> list[str]:
    """`br update` args that REPLACE the single ``<prefix>…`` label with ``desired`` —
    the one correct spelling of the single-label-replaced pattern (`diff:`, `gens:`,
    `verified:`, `merged-verified:`), factored so a fifth site can't diverge (#338).

    `br` applies ``--remove-label`` AFTER ``--add-label`` within one update, so emitting
    BOTH for the SAME value nets to *removed*: a re-stamp of an UNCHANGED value silently
    dropped the label (a quiet-base re-verify lost its own persisted `merged-verified:`
    sha). So remove ONLY same-prefix labels that DIFFER from ``desired``, then add
    ``desired`` — an unchanged re-stamp emits just the idempotent ``--add-label`` with no
    self-cancelling remove, leaving exactly one copy; a changed value drops the stale
    label and lands the new one. Mirrors the ``set_review_substate`` / blocked-class
    remove-only-what-differs pattern. Verified against br 0.2.16."""
    args: list[str] = []
    for existing in labels or []:
        if str(existing).startswith(prefix) and existing != desired:
            args += ["--remove-label", existing]
    args += ["--add-label", desired]
    return args


def _terminal_stale_labels(labels) -> list[str]:
    """The LIVE-state labels a card must SHED when it reaches a terminal edge (#536):
    ``blocked``, the single ``blocked-class:<cls>`` class label (a class with no
    ``blocked`` flag is a stale class, not a live block — #401), and the open-review
    sub-states ``in-review`` / ``review-pending`` / ``changes-requested``. A done card
    that kept these read as a live block or an open review — operators were paged for
    cards whose PR had already merged (bd-g1d3 after #4184, bd-b93u after #4177), and
    a merged card still showed ``blocked: true`` (protoAgent bd-b4pr).

    DELIBERATELY leaves everything else: the ``cancelled`` tag, the ``review-clean``
    verdict, and audit labels (``verified:``, ``merged-verified:``, ``self-verified``,
    ``review-clean-sha:``, ``notified:``) are provenance, not live state.

    Returns the labels ACTUALLY present (in label order), so a caller that emits a
    ``--remove-label`` per entry writes nothing for an already-clean card and the
    enclosing update stays byte-for-byte its prior self — the remove-only-what-differs
    idiom ``replace_prefixed_label_args`` and the blocked-class sites already use."""
    stale = {LABEL_BLOCKED, LABEL_IN_REVIEW, LABEL_REVIEW_PENDING, LABEL_CHANGES_REQUESTED}
    return [
        s
        for s in (str(existing) for existing in labels or [])
        if s in stale or s.startswith(LABEL_BLOCKED_CLASS_PREFIX)
    ]


def _decompose_ac(text) -> list[dict]:
    """Split acceptance-criteria prose into requirement items (#113): each markdown
    bullet becomes one `{id, text, status: "open"}` item (a non-bullet line continues
    the item above it); prose with no bullets at all is a SINGLE item. Ids are stable
    positional `r1..rN` — the coder reports dispositions against them and the
    completion gate reads them back. Empty/blank prose → no items (no ledger)."""
    s = str(text or "").strip()
    if not s:
        return []
    texts: list[str] = []
    for line in s.splitlines():
        m = _AC_BULLET_RE.match(line)
        if m:
            if m.group(1).strip():
                texts.append(m.group(1).strip())
        elif texts and line.strip():
            texts[-1] += " " + line.strip()
    if not texts:
        texts = [" ".join(s.split())]
    return [{"id": f"r{i + 1}", "text": t, "status": "open"} for i, t in enumerate(texts)]


def _all_items_disposed(items) -> bool:
    """True only when EVERY requirement item is closed (`done` or `declined`) — the
    completion-gate predicate (#113): silence/`open` is not disposition, so one open
    item means the feature may not reach in_review. Vacuously True with no items
    (no ledger → nothing gates)."""
    return all(str(i.get("status", "")).strip().lower() in REQ_CLOSED_STATUSES for i in items or ())


def _all_items_declined(items) -> bool:
    """True only when the ledger is NON-EMPTY and EVERY item is `declined` (#715) — the
    all-declined publication-gate predicate, read beside ``_all_items_disposed``.

    An all-declined ledger PASSES ``_all_items_disposed`` (declined is a closed status)
    yet represents NOTHING built: a coder that declined every requirement and shipped no
    change must not open a ``Fixes #N`` PR that auto-merge would close with the source
    issue unaddressed (protoAgent#4953: six declines, one docs file, the PR still said
    `Fixes #4725`). The drive blocks such a card for the operator and the PR opener
    references rather than closes the issue.

    Vacuously FALSE with no items — the OPPOSITE of ``_all_items_disposed``'s vacuous
    True: with no ledger there is nothing to judge all-declined, so the gate is inert and
    an unledgered card publishes exactly as before. One `done` (or any non-declined
    status) makes it False — a partial delivery is a real delivery."""
    items = list(items or ())
    return bool(items) and all(str(i.get("status", "")).strip().lower() == "declined" for i in items)


def apply_requirement_dispositions(items, dispositions) -> list[dict]:
    """Merge one coder round's per-item dispositions into the requirement ledger.

    ``dispositions`` is what the loop parsed from the coder's ``## Requirements``
    section: dicts of `{id, status, decline_reason?}`. Only the CLOSED statuses are
    applied (`done`/`declined` — a coder can't re-open an item, and silence leaves an
    item untouched: silence is NOT disposition, #113). Unknown ids are ignored — the
    ledger's item set is fixed at decomposition, a reply can't invent rows. A decline
    keeps its reason (the first-class "won't do, and here's why" record); a `done`
    clears any stale one. Returns a NEW list; the inputs are never mutated."""
    out = [dict(i) for i in items or ()]
    by_id = {str(i.get("id", "")): i for i in out}
    for d in dispositions or ():
        item = by_id.get(str(d.get("id", "")).strip())
        if item is None:
            continue
        status = str(d.get("status", "")).strip().lower()
        if status not in REQ_CLOSED_STATUSES:
            continue
        item["status"] = status
        item.pop("reopened_from", None)  # re-disposed: the rejection's trace has done its job
        reason = str(d.get("decline_reason") or "").strip()
        if status == "declined":
            if reason:
                item["decline_reason"] = reason
        else:
            item.pop("decline_reason", None)
    return out


# The requirement-ledger disposition section (#113) — the `## Summary` pattern's
# sibling: the assignee reports one line per item id (`- r2: done`, `- r3: declined —
# <reason>`). Same last-occurrence discipline as the summary; the section ends at
# the next `## ` heading. Only the CLOSED statuses parse — silence (or an explicit
# `open`) is not a disposition, so an unreported item stays open on the ledger.
# Lives HERE, beside the ledger it feeds, because two edges read it: the loop's coder
# drive (re-exported there as `_parse_requirements_reply`) and record_delivery (#399),
# which the store owns and which must not reach up into the loop.
_REQ_HEADING_RE = re.compile(r"^##\s*Requirements\b", re.MULTILINE)
# A row is `<id>: done` or `<id>: declined — <reason>`, and nothing looser (#432 review).
# The status must be an EXACT token: the old `\b` after it read `done? not yet` and
# `done-ish, partially` as done, closing an item on a row that says it isn't. So `done` may
# be followed by a full stop, or by a real separator (`:`, an em/en dash, or a hyphen with
# space around it — never `done-ish`) and a NOTE: coders cite their evidence
# (`- r1: done — ChatMessageView renders it…`), and reading that as silence blocked a
# finished card after two fix rounds (bd-9wh1). A note that opens with a hedge (`— but…`,
# `— partially`, `— not yet`) is still no disposition. A full stop followed by whitespace
# is a separator too (`- r1: done. <explanation>`): on bd-xhirv every row took that form,
# each read as malformed, and the gate blocked a finished card after two fix rounds (#861).
# The hedge guard reads the text after the full stop the same way (`done. but not the e2e`
# stays open), and `done.but…` with no space is still malformed. Parenthetical notes
# (`done (note)` or `done(note)`) also count, with the same hedge guard inside the
# parentheses and non-blank note text required. `declined` needs a real separator
# and a non-empty reason: a decline is the "won't do, and here is why" record, and a bare
# one says nothing. An explicit `open` is well-formed but is not a disposition, so it, like
# any other status, leaves the item as it was.
_REQ_HEDGE = r"(?:but|except|partial(?:ly)?|not|mostly|almost|pending|blocked|todo|wip|tbd|in\s+progress)\b"
_REQ_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?`?(?P<id>[A-Za-z0-9][\w.-]*)`?\s*[:\-—–]\s*"
    r"(?:(?P<done>done)(?:(?:\s*[:—–]|\s+-|\.)\s+(?!" + _REQ_HEDGE + r")\S.*?"
    r"|\s*\(\s*(?!" + _REQ_HEDGE + r")[^\s)].*?\)|\.)?"
    r"|(?P<declined>declined)(?:\s*[:—–]|\s+-)\s*(?P<reason>\S.*?))\s*$",
    re.IGNORECASE,
)
# A fenced code block opener/closer (CommonMark: up to three spaces of indent, then three
# or more backticks or tildes).
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _without_fenced_blocks(text: str) -> str:
    """``text`` with every fenced code block dropped (#432 review). A deliverable that
    documents the ledger format — an ADR about the board, a how-to — quotes a sample
    `## Requirements` section inside a fence, and that sample is not the author's own
    disposition: parsed, it closed real items. A fence closes on the same character at
    least as long with nothing after it; an unclosed fence runs to the end, so everything
    below it is treated as quoted."""
    kept: list[str] = []
    fence = ""
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if not fence:
            if m:
                fence = m.group(1)
            else:
                kept.append(line)
        elif m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not line.strip().strip(fence[0]):
            fence = ""
    return "\n".join(kept)


def parse_requirement_dispositions(text: str) -> list[dict]:
    """Parse a reply's ``## Requirements`` section into disposition dicts
    (`{id, status, decline_reason?}`) for ``apply_requirement_dispositions``. Fenced
    code blocks are ignored first (a quoted example is not a disposition). Keeps
    the LAST such heading (a mid-narration mention must not shadow the real section,
    the #56 lesson), reads until the next heading, and skips any line that isn't a
    well-formed `<id>: done` / `<id>: declined — <reason>` row — a malformed row is
    silence, and silence is not disposition. No section → no dispositions."""
    text = _without_fenced_blocks(text or "")
    headings = list(_REQ_HEADING_RE.finditer(text))
    if not headings:
        return []
    out: list[dict] = []
    for line in text[headings[-1].end() :].splitlines():
        if line.strip().startswith("##"):
            break  # the next section — the ledger block ended
        m = _REQ_LINE_RE.match(line)
        if not m:
            continue
        if m.group("done"):
            out.append({"id": m.group("id"), "status": "done"})
        else:
            out.append({"id": m.group("id"), "status": "declined", "decline_reason": m.group("reason").strip()})
    return out


def unparsed_requirement_lines(text: str) -> list[str]:
    """The non-blank lines of a reply's LAST ``## Requirements`` section that are not a
    well-formed disposition row — the rows ``parse_requirement_dispositions`` skips as
    silence (#861), so a re-dispatch can tell the coder which lines it did not understand.
    Same rules as the parser: fenced blocks are dropped first, the last heading wins, and
    the section ends at the next ``##``. No section → ``[]``."""
    text = _without_fenced_blocks(text or "")
    headings = list(_REQ_HEADING_RE.finditer(text))
    if not headings:
        return []
    out: list[str] = []
    for line in text[headings[-1].end() :].splitlines():
        if line.strip().startswith("##"):
            break
        if line.strip() and not _REQ_LINE_RE.match(line):
            out.append(line.strip())
    return out


def open_requirement_ids(items) -> list[str]:
    """The ids of the ledger items still OPEN (not `done`/`declined`), in ledger order —
    the complement of ``_all_items_disposed``."""
    return [
        str(i.get("id", "")) for i in items or () if str(i.get("status", "")).strip().lower() not in REQ_CLOSED_STATUSES
    ]


def open_requirements_note(items) -> str:
    """``"2 requirement(s) still open: r2, r4"``, or "" when every item is closed — the
    line a task verifier is shown (#399). A NOTE, never a gate: the verifier decides."""
    ids = open_requirement_ids(items)
    return f"{len(ids)} requirement(s) still open: {', '.join(ids)}" if ids else ""


def reopen_requirements(items) -> list[dict]:
    """Every closed ledger item back to `open`, each keeping a trace of what it was — for a
    task sent back from review (#432 review). A rejection says the delivery did not do what
    it claimed, so the dispositions it made stand refuted; left closed, the next round's
    prompt, the verifier and the note all read "done" on work the verifier just said is
    not. The trace (``reopened_from``: `done`, or `declined — <reason>`) keeps the claim
    visible while the item is open again; the next disposition clears it. Every closed item,
    not just the last delivery's rows: in the task lane only a delivery closes an item and
    every rejection reopens them all, so anything closed at review time was closed in the
    round under review. Returns a NEW list; the input is never mutated."""
    out: list[dict] = []
    for i in items or ():
        item = dict(i)
        status = str(item.get("status", "")).strip().lower()
        if status in REQ_CLOSED_STATUSES:
            reason = str(item.pop("decline_reason", "") or "").strip()
            item["status"] = "open"
            item["reopened_from"] = f"{status} — {reason}" if reason else status
        out.append(item)
    return out


# How much of a task's deliverable a LISTING row carries (#399) — enough to recognise it,
# not enough to matter at poll rate. The full text is one single-card read away.
DELIVERABLE_PREVIEW_CHARS = 280


def _listing_task_signal(f: dict) -> None:
    """Swap a projected task row's full ``deliverable`` for the small signal a listing
    carries (#399), in place: ``delivered`` / ``delivered_by`` stay, and the body becomes
    ``deliverable_chars`` plus a whitespace-collapsed ``deliverable_preview``.

    The listing is polled every 10s (#312), and a delivered task's body runs to kilobytes
    — every task's, on every poll, for a view that shows none of them. But the row must
    never READ as undelivered either: an empty `deliverable` on a delivered card is what
    got #399 filed as data loss. So it says delivered, how much, and what it opens with;
    the full text stays on the single-card reads (``get_feature`` / ``GET
    /features/{fid}`` / board_get_feature). The key is DROPPED, not blanked — "" would be
    the same false "empty" all over again.

    The count and preview describe the CURRENT round, like ``delivered`` (#432 review): a
    task sent back from review still carries its rejected deliverable on the bead, but it
    is not delivered, so it lists 0 chars and an empty preview — with that earlier text as
    ``last_deliverable_preview``, so the operator can still see what was sent back."""
    body = str(f.pop("deliverable", "") or "")
    flat = " ".join(body.split())
    if len(flat) > DELIVERABLE_PREVIEW_CHARS:
        flat = flat[: DELIVERABLE_PREVIEW_CHARS - 1].rstrip() + "…"
    if f.get("delivered"):
        f["deliverable_chars"] = len(body)
        f["deliverable_preview"] = flat
        return
    f["deliverable_chars"] = 0
    f["deliverable_preview"] = ""
    if flat:
        f["last_deliverable_preview"] = flat


# difficulty → initial model tier (the escalation ladder's first rung, D10). Small AND
# medium cards start on `standard` (Sonnet handles both); only `large` opens on `reasoning`
# and `architectural` on `advanced`. This is only the STARTING rung — a card that fails at
# its tier still climbs standard→reasoning→advanced (see escalate/current_tier), so a hard
# medium card Sonnet can't land still reaches Opus. Overridable per board via the
# `difficulty_tiers` config key (threaded to BeadsBoard through store_kw, beside
# max_files_by_difficulty); a None/empty override keeps this default. See
# resolve_difficulty_tiers for the merge/validation.
DIFFICULTY_TIER = {"small": "standard", "medium": "standard", "large": "reasoning", "architectural": "advanced"}
TIER_LADDER = ["standard", "reasoning", "advanced"]


def resolve_difficulty_tiers(override: dict | None) -> dict:
    """Merge a per-board `difficulty_tiers` override onto the built-in DIFFICULTY_TIER map.

    An override may name only the keys it wants to change — a missing key falls back to the
    default tier for that difficulty, so the returned map always covers every difficulty.
    Every named difficulty must be a known one (a key of DIFFICULTY_TIER) and every tier a
    known rung (a member of TIER_LADDER, after legacy-alias canonicalization); anything else
    is rejected HERE, at store construction (config load), with a clear error naming the bad
    key/value — a silently-dropped typo would quietly send a whole difficulty to the wrong
    model. A None/empty override keeps the default unchanged. The result is a fresh dict so a
    caller's config can't mutate the policy under us."""
    merged = dict(DIFFICULTY_TIER)
    if not override:
        return merged
    if not isinstance(override, dict):
        raise BoardError(f"difficulty_tiers must be a mapping of difficulty→tier, got {type(override).__name__}")
    known_difficulties = ", ".join(sorted(DIFFICULTY_TIER))
    known_tiers = ", ".join(TIER_LADDER)
    for difficulty, tier in override.items():
        if difficulty not in DIFFICULTY_TIER:
            raise BoardError(f"difficulty_tiers: unknown difficulty {difficulty!r} (known: {known_difficulties})")
        canon = canonical_tier(str(tier))
        if canon not in TIER_LADDER:
            raise BoardError(f"difficulty_tiers[{difficulty!r}]: unknown tier {tier!r} (known: {known_tiers})")
        merged[difficulty] = canon
    return merged


# A plan-item `depends_on` entry that is a plain integer is a 0-based INDEX into the
# plan. STRICT — a single optional leading '-' only. The old `lstrip('-').isdigit()`
# guard also accepted multi-dash junk like '--5' (lstrip strips BOTH dashes → '5')
# and then crashed `int('--5')` with an uncaught ValueError, taking the whole batch
# down (#92). Gating int() on this pattern keeps a malformed ref from ever reaching
# int(); a still-numeric-looking miss is named as malformed for that item alone.
_PLAN_INDEX_RE = re.compile(r"-?\d+")


def _norm_plan_title(t) -> str:
    """Normalize a title for plan-internal dep matching (trim, lowercase, collapse
    internal whitespace) — the same normalization the tool-boundary dedup uses."""
    return " ".join(str(t or "").strip().lower().split())


def _plan_item_title(item) -> str:
    """The raw title of a plan item, or '' — safe on a non-dict item (used only to
    label a malformed item in the failure report)."""
    return str(item.get("title") or "") if isinstance(item, dict) else ""


def _plan_files(val) -> list[str]:
    """Normalize a plan item's `files` (a list of paths, or a comma/newline string)
    to a clean list — a bare string must NOT reach create_feature, which iterates it
    (char-by-char for a str)."""
    if isinstance(val, str):
        return [x.strip() for x in val.replace("\n", ",").split(",") if x.strip()]
    return [str(p).strip() for p in (val or ()) if str(p).strip()]


def _plan_deps(val) -> list:
    """Normalize a plan item's `depends_on` (a list, or a comma/newline string) to a
    clean list — integer entries (plan indices) are preserved as ints; strings are
    trimmed. (bool is dropped: it's an int subclass but never a valid index/id.)"""
    if isinstance(val, str):
        return [x.strip() for x in val.replace("\n", ",").split(",") if x.strip()]
    out: list = []
    for v in val or ():
        if isinstance(v, bool):
            continue
        out.append(v if isinstance(v, int) else str(v).strip())
    return [d for d in out if d != ""]


def _actor_comment(text: str, actor: str) -> str:
    """Append a single-line actor, preserving the work-location JSON tail.

    Callers pass per-turn provenance rather than changing the shared store's br actor.
    Store lifecycle helpers default to board-loop; tool calls explicitly pass unknown
    when the host cannot resolve their session.
    """
    body, marker, context = text.partition("\nwork-location context: ")
    return f"{body}\nactor: {' '.join(str(actor).split()) or 'unknown'}{marker}{context}"


class BoardError(Exception):
    """A rejected op (bad gate, unknown feature, `br` failure). Caller → 4xx / tool error."""


class TaskClaimOwnershipError(BoardError):
    """The task owner stayed unchanged but br rejected its ownership claim."""


class BoardNotFound(BoardError):
    """`br` resolved the command but the id does not exist (ISSUE_NOT_FOUND, exit 3).

    A SUBCLASS of BoardError so every existing `except BoardError` call site keeps its
    current behavior; readers that treat a vanished id as data rather than an error
    (``get_feature`` → None, and through it the sweep's orphaned-worktree reap) catch
    this narrower type instead of pattern-matching an error string."""


class BoardTimeout(BoardError):
    """A `br` subprocess did not answer within ``_BR_TIMEOUT_S`` and was stopped (#404).

    A BoardError, not the raw ``subprocess.TimeoutExpired`` it replaces. That one is no
    kind of BoardError, so it sailed past every ``except BoardError``: a single stalled read
    killed the whole loop tick, a tool call crashed instead of returning its error, and the
    traceback carried all ~350 ids of the show that stalled.

    But a stall is NOT a refusal, and handlers must not read it as one. `br` refused →
    nothing happened. `br` stalled → the outcome is UNKNOWN: a write may have committed
    before the stall, and the store is likely still wedged. So the handlers that turn a
    refusal into a decision re-raise this instead: a claim race, a cancel's undo, a
    create's dedup read, a pass that would otherwise try the next card against the same
    stalled store, and the HTTP guard, which maps it to 503."""


class AlreadyDelivered(BoardError):
    """``record_delivery`` refused a DIFFERENT deliverable for a task already in review
    (#403) — nothing was written, and the recorded one still stands for board_verify.

    A SUBCLASS of BoardError, so every caller that treats a refusal as a 4xx / tool error
    keeps doing so. The loop's task drives catch this narrower type: a self task's agent
    has its board tools live during the turn and may board_deliver in-turn, so a reply
    that lands after its own explicit delivery is an expected outcome, not a failure."""


# What a failed `br` call can raise out of `_run`: a BoardError, or — when the subprocess
# outlives its timeout — `subprocess.TimeoutExpired`, which is no kind of BoardError and so
# sails past every `except BoardError` (#404; #431 converts it to a BoardError inside
# `_run`, and this tuple stays correct either way). For the few places that must survive
# a failed call — a best-effort write, a drive task's tail — instead of dying on it.
BR_FAILURES = (BoardError, subprocess.TimeoutExpired)


def _stop_br_tree(proc: subprocess.Popen) -> None:
    """Stop a stalled `br` and everything it forked (#404): SIGTERM to its process group,
    ``_BR_TERM_GRACE_S`` to exit, then SIGKILL, then reap on a bound. br handles SIGTERM so
    a write is not cut off mid-frame, and the group catches a child a wrapper or shim forked
    (a direct-child kill left one running). Windows has no process groups; there the child
    alone is terminated, then killed."""
    group = getattr(os, "killpg", None)

    def _signal(sig) -> None:
        try:
            if group is not None:
                group(proc.pid, sig)
            elif sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()
        except (ProcessLookupError, OSError):
            pass  # already gone

    _signal(signal.SIGTERM)
    try:
        proc.wait(timeout=_BR_TERM_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    _signal(getattr(signal, "SIGKILL", signal.SIGTERM))  # the group too: a child may have ignored TERM
    try:
        proc.communicate(timeout=_BR_TERM_GRACE_S)  # reap, and close our ends of the pipes
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass


# `br` copies the WHOLE issues.jsonl into .br_history on every write (#686). On a busy board that
# was ~14-30 MB per write and 1.3-2.8 GB of snapshots within hours, the disk churn that slowed
# every `br` call. One snapshot an hour still leaves a recovery point; an operator who set the
# variable keeps their value.
_BR_HISTORY_MIN_INTERVAL_S = "3600"


def _br_env() -> dict:
    env = dict(os.environ)
    env.setdefault("BR_HISTORY_MIN_INTERVAL_SECS", _BR_HISTORY_MIN_INTERVAL_S)
    return env


def _run_br_process(cmd: list[str], *, cwd: str, args: tuple[str, ...]) -> subprocess.CompletedProcess:
    """Run ONE `br` process to completion, bounded by ``_BR_TIMEOUT_S`` (#404). No stdin
    (#423: the desktop server's stdin is a pipe that never closes) and its own session, so
    a stall stops the whole tree (``_stop_br_tree``) and raises ``BoardTimeout`` — never a
    raw ``TimeoutExpired``, whose message is the entire command line."""
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=_br_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=_BR_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _stop_br_tree(proc)
        raise BoardTimeout(
            f"`br {_brief_cmd(args)}` timed out after {_BR_TIMEOUT_S:g}s and was stopped — the board "
            "store did not answer (usually transient contention). If this was a write, it may or may "
            "not have landed: re-read the card (for a create, the board) before retrying it"
        ) from None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _brief_cmd(args: tuple[str, ...], limit: int = 120) -> str:
    """``br <args>`` shortened for a message — a batched `br show` names hundreds of ids,
    and the command is there to say WHICH call failed, not to list them all."""
    shown: list[str] = []
    used = 0
    for arg in args:
        if shown and used + 1 + len(arg) > limit:
            break
        used += len(arg) + (1 if shown else 0)
        shown.append(arg)
    rest = len(args) - len(shown)
    return " ".join(shown) + (f" … (+{rest} more)" if rest else "")


def _br_json_error(out) -> dict:
    """The structured error `br --json` writes to STDOUT on a non-zero exit.

    `br` splits its error reporting by mode: plain runs write ``Error: …`` to stderr,
    but under ``--json`` stderr is EMPTY and the failure is an error-shaped object on
    stdout. ``_run`` only ever read stderr, so every --json failure raised a BoardError
    whose message was the empty string — "`br show bd-x3d` failed: " with nothing after
    the colon, which is undiagnosable. Returns the ``error`` object (``code``/``message``
    /``hint``) or {} for a normal payload."""
    s = str(out or "").strip()
    if not s.startswith("{"):  # normal br JSON payloads are lists ('[') or empty
        return {}
    try:
        obj = json.loads(s)
    except ValueError:
        return {}
    err = obj.get("error") if isinstance(obj, dict) else None
    return err if isinstance(err, dict) else {}


def normalize_source_issue(raw) -> str:
    """Normalize a source-issue reference to the canonical ``owner/repo#N``.

    Accepts a full GitHub issue URL (``https://github.com/owner/repo/issues/123``)
    or the ``owner/repo#N`` shorthand (returned unchanged). Anything else raises a
    named BoardError so the caller rejects just this field/item — never storing a
    value the PR opener can't resolve to one exact issue."""
    s = str(raw or "").strip()
    m = _SOURCE_ISSUE_URL_RE.fullmatch(s)
    if m:
        return f"{m.group(1)}/{m.group(2)}#{m.group(3)}"
    if _SOURCE_ISSUE_SLUG_RE.fullmatch(s):
        return s
    raise BoardError(
        f"invalid source_issue {raw!r} — expected a GitHub issue URL "
        "(https://github.com/owner/repo/issues/N) or owner/repo#N"
    )


def normalize_external_ref(raw, *, edge: str) -> str:
    """Normalize + validate a value bound for ``--external-ref`` (the slot the
    projection surfaces as ``pr_url`` and the board renders as a live link).

    Trims, then requires a stripped absolute http(s) URL (``urlparse`` scheme in
    {http, https} + a host). Empty input returns "" (no ref recorded). Anything
    else raises a named BoardError at persistence, the first half of the two-sided
    gate (the view's ``safeHref`` is the render half), so a non-http(s) ref never
    lands where an href is minted from it. Callers with a legitimate non-link slot
    route around it — record_delivery sends scheme-less artifact paths to the
    `deliverable:` comment record instead of through this gate."""
    s = str(raw or "").strip()
    if not s:
        return ""
    parts = urlparse(s)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise BoardError(
            f"{edge} ref must be an absolute http(s) URL, got {s!r} — external refs "
            "render as board links, so only http/https may land on external_ref"
        )
    return s


def _feature_branches(repo: str, fid: str) -> list[str]:
    """The ``feat-<fid>`` branches (local, or on ``origin``) in ``repo``: a build's branch
    and its worktree's. ``[]`` when there are none, or ``repo`` is not a readable checkout
    (nothing can have been built there). A local ``git for-each-ref``, no network."""
    if not fid or not repo or not os.path.isdir(repo):
        return []
    refs = [f"refs/heads/feat-{fid}", f"refs/remotes/origin/feat-{fid}"]
    patterns = refs + [f"{r}-*" for r in refs]
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "for-each-ref", "--format=%(refname:short)", *patterns],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()] if proc.returncode == 0 else []


# How long ONE `git` call in the Ready gate's stacked-card check (#537) — the fetch of a
# dependency's open-PR branch, or a ref/path read — may run before it is abandoned. Short on
# purpose: the gate is interactive, and a stacked path that can't be confirmed in a few seconds
# simply stays a phantom — exactly the pre-#537 refusal — rather than holding the gate open on
# a slow network.
_DEP_FETCH_TIMEOUT_S = 10.0


def _run_git(repo: str, *args: str):
    """Run ``git -C <repo> <args>`` bounded, with no stdin, and return the completed process —
    or ``None`` on any failure (git missing, timeout, spawn error). NEVER raises (#537): a git
    call we can't complete counts as "not found", which leaves the phantom-path refusal in
    place. The caller still checks ``returncode`` for a clean non-zero exit."""
    if not repo or not os.path.isdir(repo):
        return None
    try:
        return subprocess.run(
            ["git", "-C", repo, *args],
            capture_output=True,
            text=True,
            timeout=_DEP_FETCH_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_ref_has_path(repo: str, ref: str, path: str) -> bool:
    """True iff ``path`` exists in ``ref`` of ``repo`` — ``git cat-file -e <ref>:<path>``, a
    purely LOCAL read (no network). Any failure — bad ref, missing path, not a checkout, git
    not installed, timeout — is False, NEVER an exception (#537): a path we cannot confirm is
    simply "not found", which leaves the existing phantom-path refusal in place."""
    if not ref or not path:
        return False
    proc = _run_git(repo, "cat-file", "-e", f"{ref}:{path}")
    return proc is not None and proc.returncode == 0


def _path_on_base(repo: str, base: str, path: str) -> bool:
    """True iff ``path`` exists on the card's base branch in ``repo`` (#702): in the working
    tree, in ``origin/<base>``, or in the local ``<base>`` branch.

    WHY THE REFS. A project's ``base_branch`` need not be the branch its checkout has checked
    out — a team checkout usually sits on ``main`` while an epic project targets
    ``epic/<name>``. The coder's worktree is cut from the base branch, so a file that exists
    there is real for the card even when the checkout's working tree lacks it. ``origin/<base>``
    is read as well as the local branch because the local one may be missing or behind.

    The three answers are OR-ed, so the working tree — a ``stat``, no subprocess — is asked
    first: a path on disk (the common case, and the only case for a ``repo`` that is not a git
    checkout) costs no git call. The ref reads are ``git cat-file -e``, LOCAL only: NO
    ``git fetch`` — the Ready gate must stay fast and offline-safe. ``./`` anchors the path at
    ``repo`` itself, so a project bound to a subdirectory of a checkout resolves the same path
    the working-tree check does. Never raises: a ref that can't be read is "not found"."""
    if os.path.exists(os.path.join(repo, path)):
        return True
    rel = posixpath.normpath(str(path).strip().replace(os.sep, "/"))
    if not base or not rel or rel == "." or rel.startswith(("/", "../")) or rel == "..":
        return False
    return any(_git_ref_has_path(repo, ref, f"./{rel}") for ref in (f"origin/{base}", base))


def _dep_branch_refs(repo: str, dep_id: str) -> list[str]:
    """The git refs under ``repo`` that hold dependency ``dep_id``'s build branch — the branch
    ``worktree.branch_name`` creates, ``feat/<dep_id>`` or ``feat/<dep_id>-<slug>``, as local
    heads and as ``origin`` remote-tracking refs. A LOCAL ``for-each-ref`` (no network); ``[]``
    when there is none or git can't be read. Anchored at a ``/`` boundary and a ``-`` so the
    patterns match ``feat/<dep_id>`` and ``feat/<dep_id>-<slug>`` but never bleed into a
    different card whose id merely starts the same (``feat/<dep_id>x``)."""
    if not dep_id:
        return []
    bases = [f"refs/heads/feat/{dep_id}", f"refs/remotes/origin/feat/{dep_id}"]
    patterns = bases + [f"{b}-*" for b in bases]
    proc = _run_git(repo, "for-each-ref", "--format=%(refname:short)", *patterns)
    if proc is None or proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _paths_on_dep_branch(repo: str, dep_id: str, paths: list[str], *, has_pr: bool) -> list[str]:
    """Which of ``paths`` exist on dependency ``dep_id``'s branch in ``repo`` (#537, stacked
    cards). Returns the subset found; ``[]`` on anything missing or any git error.

    WHICH REF, AND WHY. The build branch is ``feat/<dep_id>[-<slug>]`` (``worktree.branch_name``
    — slash, not the ``feat-<dep_id>`` hyphen the worktree DIRECTORY uses). An open PR reflects
    what has been PUSHED, so origin's copy of that branch — not whatever happens to be checked
    out locally — is the authoritative view of what the card will deliver once it merges. So
    when the dependency has an open PR (``has_pr``) we refresh origin with ONE bounded
    ``git fetch`` of a WILDCARD refspec (``refs/heads/feat/<dep_id>*`` → its remote-tracking
    ref): the ONLY network call, made once per dependency and never once per path, slug-agnostic
    so the exact branch name need not be known, and — being a wildcard — a no-op (exit 0) rather
    than fatal when the branch is absent. Then every matching local head AND the just-refreshed
    remote-tracking ref is read. When there is no open PR — or the fetch can't run (no remote,
    offline, git error) — NO fetch is done and only the branch refs already present locally are
    read. A dependency with neither an open PR nor any discoverable branch is skipped. Every git
    call is bounded and any failure counts as "not found"; this never raises."""
    if not dep_id or not repo or not os.path.isdir(repo):
        return []
    if has_pr:
        # ONE bounded fetch, wildcard refspec: refreshes origin's copy of feat/<dep_id>[-slug]
        # into its remote-tracking ref without needing the exact slug, and a wildcard that
        # matches nothing exits 0 (an exact refspec for a missing branch would be fatal).
        _run_git(repo, "fetch", "--quiet", "origin", f"refs/heads/feat/{dep_id}*:refs/remotes/origin/feat/{dep_id}*")
    refs = _dep_branch_refs(repo, dep_id)
    if not refs:
        return []
    found: list[str] = []
    for p in paths:
        clean = strip_new_marker(p)
        if any(_git_ref_has_path(repo, ref, clean) for ref in refs):
            found.append(p)
    return found


def normalize_project(raw) -> str:
    """Normalize + validate a project name for the `project:<name>` label (#90).

    Trims and requires alphanumeric/hyphen/underscore (see ``_PROJECT_NAME_RE``) so the
    name round-trips cleanly through beads' label validator. Empty input returns ""
    (no project stamped — the caller falls back to the board's default); a non-empty
    value with an illegal character raises a named BoardError BEFORE the bead is minted,
    so an invalid project can never leave an orphan bead behind a VALIDATION_FAILED."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if not _PROJECT_NAME_RE.fullmatch(s):
        raise BoardError(
            f"invalid project {raw!r} — a project name must be alphanumeric with hyphens/"
            "underscores (safe for a beads label); rename the project in project_board.projects."
        )
    return s


def validate_coder_timeout(raw) -> int | None:
    """Normalize a card's ``coder_timeout_s`` (#753): a positive number of seconds,
    rounded UP to whole seconds (the label stores digits only). ``None`` or a blank
    string means "not given" → ``None`` (an update leaves the field as it is). Zero, a
    negative, a non-numeric or a non-finite value raises a plain ``BoardError`` before
    any write, so a refused value never half-applies a create or an update."""
    if raw is None:
        return None
    if isinstance(raw, str):
        if not raw.strip():
            return None
        raw = raw.strip()
    if isinstance(raw, bool):
        raise BoardError("coder_timeout_s must be a positive number of seconds")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise BoardError(f"coder_timeout_s must be a positive number of seconds, got {raw!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise BoardError(f"coder_timeout_s must be a positive number of seconds, got {raw!r}")
    return int(math.ceil(value))


def coder_timeout_from_labels(labels) -> int | None:
    """The card's own coder timeout in seconds (#753) from its `coder-timeout:<n>` label,
    or ``None`` when it carries none (or only a malformed/zero one — never guess)."""
    for label in labels or []:
        label = str(label)
        if label.startswith(LABEL_CODER_TIMEOUT_PREFIX):
            num = label[len(LABEL_CODER_TIMEOUT_PREFIX) :]
            if num.isdigit() and int(num) > 0:
                return int(num)
    return None


def validate_priority(raw) -> int:
    """Normalize + validate a bead scheduling priority.

    beads priorities are integer ranks where 0 is highest. Validate before any
    write so create/update callers get the same named rejection and never leave a
    partial mutation behind.
    """
    if isinstance(raw, bool):
        raise BoardError(f"priority must be an integer from {PRIORITY_MIN} to {PRIORITY_MAX}")
    try:
        priority = int(raw)
    except (TypeError, ValueError):
        raise BoardError(f"priority must be an integer from {PRIORITY_MIN} to {PRIORITY_MAX}") from None
    if priority < PRIORITY_MIN or priority > PRIORITY_MAX:
        raise BoardError(f"priority {priority} is out of range; accepted range is {PRIORITY_MIN} to {PRIORITY_MAX}")
    return priority


def _render_notes(
    files,
    source_issue: str = "",
    requirements=(),
    waits_for=(),
    origin_session: str = "",
    *,
    waits_on_decisions=(),
    merge_hold_until=(),
    merge_hold_reason: str = "",
) -> str:
    """Serialize the bead `notes` field: one files_to_modify path per line, one
    `req: {…json…}` requirement-item line per ledger entry (#113), plus a trailing
    `source-issue: owner/repo#N` and `origin-session: <chat>` metadata line when set
    — the single shared home for all of them (labels can't carry `/`/`#`, see
    NOTES_SOURCE_PREFIX; the ledger rides the same structured-lines path to avoid a
    schema migration). Every caller that rewrites notes must carry the origin forward
    (see NOTES_ORIGIN_PREFIX): `br update --notes` replaces the WHOLE field."""
    lines = [str(p).strip() for p in files or () if str(p).strip()]
    for item in requirements or ():
        lines.append(f"{NOTES_REQ_PREFIX} {json.dumps(item, ensure_ascii=False, sort_keys=True)}")
    for spec in waits_for or ():
        if str(spec).strip():
            lines.append(f"{NOTES_WAITS_PREFIX} {str(spec).strip()}")
    for decision_id in waits_on_decisions or ():
        lines.append(f"{NOTES_DECISIONS_PREFIX} {decision_id}")
    if source_issue:
        lines.append(f"{NOTES_SOURCE_PREFIX} {source_issue}")
    if str(origin_session or "").strip():
        lines.append(f"{NOTES_ORIGIN_PREFIX} {str(origin_session).strip()}")
    until = [str(spec).strip() for spec in merge_hold_until or () if str(spec).strip()]
    for spec in until:
        lines.append(f"{NOTES_MERGE_HOLD_UNTIL_PREFIX} {spec}")
    if until and str(merge_hold_reason or "").strip():
        # JSON-quoted: a reason may carry newlines, and the notes field is line-structured.
        lines.append(f"{NOTES_MERGE_HOLD_REASON_PREFIX} {json.dumps(str(merge_hold_reason).strip())}")
    return "\n".join(lines)


def _split_notes(notes) -> tuple[list[str], str, list[dict]]:
    """Parse the bead `notes` field back into ``(files_to_modify, source_issue,
    requirements)`` — the inverse of ``_render_notes``. Any non-blank line that isn't
    a `req:` item line or the `source-issue:` metadata line is a file path; the FIRST
    metadata line wins (the field is single-valued — the replaced-label convention,
    kept). A malformed `req:` line is dropped, never mistaken for a file path (it
    would otherwise poison files_to_modify and the ready gate's path check, #110)."""
    files: list[str] = []
    src = ""
    reqs: list[dict] = []
    for line in str(notes or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith(NOTES_SOURCE_PREFIX):
            src = src or s[len(NOTES_SOURCE_PREFIX) :].strip()
            continue
        if s.startswith(NOTES_DECISIONS_PREFIX):
            continue  # decision metadata is never a file path
        if s.startswith(NOTES_WAITS_PREFIX):
            continue  # a publish gate, read by _waits_from_notes — never a file path
        if s.startswith(NOTES_ORIGIN_PREFIX):
            continue  # the originating chat, read by _origin_from_notes — never a file path
        if s.startswith((NOTES_MERGE_HOLD_UNTIL_PREFIX, NOTES_MERGE_HOLD_REASON_PREFIX)):
            continue  # a merge-hold condition, read by _merge_hold_from_notes — never a file path
        if s.startswith(NOTES_REQ_PREFIX):
            try:
                item = json.loads(s[len(NOTES_REQ_PREFIX) :].strip())
            except ValueError:
                continue
            if isinstance(item, dict) and str(item.get("id", "")).strip():
                reqs.append(item)
            continue
        files.append(s)
    return files, src, reqs


def _waits_from_notes(notes) -> list[str]:
    """The ``waits-for:`` publish-gate specs in the bead ``notes`` field, in order."""
    out: list[str] = []
    for line in str(notes or "").splitlines():
        s = line.strip()
        if s.startswith(NOTES_WAITS_PREFIX):
            spec = s[len(NOTES_WAITS_PREFIX) :].strip()
            if spec and spec not in out:
                out.append(spec)
    return out


def _normalize_decisions(raw) -> list[str]:
    """Decision IDs are opaque, single-line tokens; preserve order and drop duplicates."""
    if isinstance(raw, str):
        if raw.strip().lower() in ("none", "clear", "-"):
            return []
        raw = raw.split(",")
    ids = list(dict.fromkeys(str(item).strip() for item in raw or () if str(item).strip()))
    if any(any(c.isspace() for c in item) or "," in item for item in ids):
        raise BoardError("waits_on_decisions must be comma-separated decision ids without whitespace")
    return ids


def _decisions_from_notes(notes) -> list[str]:
    return list(
        dict.fromkeys(
            line.strip()[len(NOTES_DECISIONS_PREFIX) :].strip()
            for line in str(notes or "").splitlines()
            if line.strip().startswith(NOTES_DECISIONS_PREFIX) and line.strip()[len(NOTES_DECISIONS_PREFIX) :].strip()
        )
    )


def _decision_refusals(f: dict) -> list[dict]:
    """Read the host on every Ready check. Only an explicit answered state releases a wait."""
    ids = f.get("waits_on_decisions") or []
    if not ids:
        return []
    fix = (
        "Get the operator's answer, or remove the id with board_update_feature "
        f"(feature_id={f['id']!r}, waits_on_decisions=…; 'none' clears the list)."
    )
    try:
        from graph.decisions import DecisionStore  # host module, absent on older hosts

        decisions = DecisionStore()
    except Exception:  # noqa: BLE001 — an unavailable host must fail closed
        return [{"gate": "decisions", "message": f"Decision state could not be checked: {', '.join(ids)}.", "fix": fix}]
    refusals = []
    for decision_id in ids:
        try:
            record = decisions.get(decision_id)
            state = (
                "not found" if record is None else (record.get("state") if isinstance(record, dict) else record.state)
            )
            if not isinstance(state, str) or not state:
                raise ValueError("missing decision state")
            message = f"Decision {decision_id}: {state}."
        except Exception:  # noqa: BLE001 — never release a wait on a failed read
            state = None
            message = f"Decision {decision_id}: state could not be checked."
        if state != "answered":
            refusals.append({"gate": "decisions", "message": message, "fix": fix})
    return refusals


def _merge_hold_from_notes(notes) -> tuple[list[str], str]:
    """The stored merge-hold condition (#676): ``(until_specs, reason)`` from the bead
    ``notes`` field — specs in order (de-duplicated), the FIRST reason line wins."""
    until: list[str] = []
    reason = ""
    for line in str(notes or "").splitlines():
        s = line.strip()
        if s.startswith(NOTES_MERGE_HOLD_UNTIL_PREFIX):
            spec = s[len(NOTES_MERGE_HOLD_UNTIL_PREFIX) :].strip()
            if spec and spec not in until:
                until.append(spec)
        elif s.startswith(NOTES_MERGE_HOLD_REASON_PREFIX) and not reason:
            raw = s[len(NOTES_MERGE_HOLD_REASON_PREFIX) :].strip()
            try:
                val = json.loads(raw)
            except ValueError:
                val = raw
            reason = str(val if isinstance(val, str) else raw).strip()
    return until, reason


def _unmet_gate_text(result: dict) -> str:
    """``<spec> (<detail>)`` for one unmet gate result — the error when the check failed."""
    spec = str(result.get("spec") or "")
    why = str(result.get("error") or result.get("detail") or "").strip()
    return f"{spec} ({why})" if why and why != spec else spec


def _merge_hold_notes_kw(f: dict) -> dict:
    """The stored merge-hold condition of projection ``f`` as ``_render_notes`` kwargs —
    every notes rewriter carries it forward (`br update --notes` replaces the WHOLE field,
    so an unrelated edit must never silently drop a hold's release condition, #676)."""
    return {
        "merge_hold_until": list(f.get("merge_hold_until_specs") or ()),
        "merge_hold_reason": str(f.get("merge_hold_reason") or ""),
    }


def _origin_from_notes(notes) -> str:
    """The originating chat (`origin-session:` metadata line) in the bead ``notes`` field,
    or "" when unset — the inverse of the origin line ``_render_notes`` writes (ADR 0131
    P2b-3). The FIRST metadata line wins (single-valued, the `source-issue:` convention)."""
    for line in str(notes or "").splitlines():
        s = line.strip()
        if s.startswith(NOTES_ORIGIN_PREFIX):
            return s[len(NOTES_ORIGIN_PREFIX) :].strip()
    return ""


def _normalize_waits(raw) -> list[str]:
    """Validate + canonicalize ``waits_for`` (comma-separated text or a list) BEFORE
    anything is written — an unparseable spec refuses the write with a named error
    rather than sitting on a card as a gate that can never be met."""
    try:
        return publish_gates.normalize_specs(raw)
    except publish_gates.GateSpecError as exc:
        raise BoardError(str(exc)) from None


def _refuse_structured_paths(files) -> None:
    """A files_to_modify entry that starts with a notes METADATA prefix would round-trip as
    that metadata, not a path — a `waits-for:` one as a publish gate the author never
    wrote (#457 review). Refuse it by name."""
    for f in files or ():
        s = str(f).strip()
        for prefix in (
            NOTES_WAITS_PREFIX,
            NOTES_DECISIONS_PREFIX,
            NOTES_SOURCE_PREFIX,
            NOTES_REQ_PREFIX,
            NOTES_ORIGIN_PREFIX,
            NOTES_MERGE_HOLD_UNTIL_PREFIX,
            NOTES_MERGE_HOLD_REASON_PREFIX,
        ):
            if s.startswith(prefix):
                raise BoardError(
                    f"files_to_modify entry {s!r} starts with {prefix!r}, which the board reserves for card "
                    "metadata — it would not be read back as a path. Rename or drop it."
                )


def _parse_closed_at(raw) -> float | None:
    """A bead ``closed_at`` → epoch seconds, or None when absent/unparseable. The
    archive pass treats None as NOT archivable — a terminal feature with a missing or
    mangled timestamp stays visible rather than vanishing on a guess (fail visible:
    archival must never be trigger-happy, #115). Accepts the ISO-8601 forms `br`
    emits (``Z`` or an explicit offset; a naive stamp is taken as UTC) plus a bare
    epoch number."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _comment_text(raw) -> str:
    """Normalize one ``br show`` comment shape to text."""
    if isinstance(raw, dict):
        txt = raw.get("text") or raw.get("body") or raw.get("content") or raw.get("comment") or ""
    else:
        txt = str(raw or "")
    return str(txt or "").strip()


def _comment_author(raw) -> str:
    if not isinstance(raw, dict):
        return ""
    author = raw.get("author") or raw.get("user") or raw.get("created_by") or raw.get("actor") or ""
    if isinstance(author, dict):
        author = author.get("name") or author.get("login") or author.get("username") or author.get("id") or ""
    return str(author or "").strip()


def _comment_timestamp(raw) -> str:
    if not isinstance(raw, dict):
        return ""
    ts = (
        raw.get("created_at")
        or raw.get("created")
        or raw.get("timestamp")
        or raw.get("time")
        or raw.get("date")
        or raw.get("updated_at")
        or ""
    )
    return str(ts or "").strip()


def _normalize_comment_records(raw_comments) -> list[dict]:
    """A ``br show`` comments list → stable oldest-first audit records.

    ``br`` has shipped several comment shapes. Keep one normalizer for every board
    reader: text is always trimmed; available id/author/timestamp metadata rides
    along; and a stable ``position`` is assigned after ordering so comments with no
    upstream id still have an audit handle.
    """
    prepared = []
    for source_position, raw in enumerate(raw_comments or []):
        text = _comment_text(raw)
        if not text:
            continue
        rec = {"text": text}
        if isinstance(raw, dict):
            cid = raw.get("id") or raw.get("comment_id") or raw.get("uuid")
            if cid is not None and str(cid).strip():
                rec["id"] = str(cid).strip()
            author = _comment_author(raw)
            if author:
                rec["author"] = author
            timestamp = _comment_timestamp(raw)
            if timestamp:
                rec["timestamp"] = timestamp
        prepared.append((source_position, rec, _parse_closed_at(rec.get("timestamp"))))

    if prepared and all(ts is not None for _pos, _rec, ts in prepared):
        prepared.sort(key=lambda item: (item[2], item[0]))

    out: list[dict] = []
    for position, (_source_position, rec, _ts) in enumerate(prepared):
        rec = dict(rec)
        rec["position"] = position
        out.append(rec)
    return out


def _complete(coro):
    """Run an async worktree coroutine to completion from this synchronous module.

    The store is sync (it shells ``br``); the CI probe (``worktree.pr_ci_status``)
    is async. The tools and API handlers reach the store from plain threads, where
    ``asyncio.run`` is correct — but if a caller ever invokes us from INSIDE a
    running event loop's thread (where ``asyncio.run`` raises RuntimeError), hop to
    a private thread with its own loop instead of failing or deadlocking."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def default_db_path() -> str:
    """The INSTANCE board store — where `br` writes when no ``db_path`` is configured
    (D3, #260): ``<instance_paths().store("project_board")>/.beads/beads.db``, the same
    ADR 0065 instance seam ``br_fetch.data_dir`` rides (host-free fallback
    ``~/.protoagent/project_board``). ONE store per instance: with multiple projects
    and no db_path every project's cards land here, and the board never runs `br init`
    inside a project repo (the pre-D3 blank-db default, which fragmented the board
    across per-repo `.beads/` workspaces). An explicit ``db_path`` stays the operator
    override — ``get_store`` only falls back here when it's blank."""
    try:
        from infra.paths import instance_paths

        root = str(instance_paths().store("project_board"))
    except Exception:  # noqa: BLE001 — no protoAgent host (tests, standalone)
        root = os.path.join(os.path.expanduser("~"), ".protoagent", "project_board")
    return os.path.join(root, ".beads", "beads.db")


class BeadsBoard:
    """Wraps the `br` CLI. One process-wide instance (the loop, API, and tools share
    it). `br` auto-discovers `.beads/*.db`; pass ``db`` to pin a workspace
    (``get_store`` defaults a blank db to the instance store — ``default_db_path``)."""

    def __init__(
        self,
        db: str | None = None,
        actor: str = "agent",
        repo: str = ".",
        base_branch: str = "main",
        max_files_by_difficulty: dict | None = None,
        difficulty_tiers: dict | None = None,
        projects: dict | None = None,
        default_project: str = "",
    ):
        if not shutil.which(BR):
            raise BoardError(
                f"beads CLI {BR!r} not on PATH — install beads-rust (`cargo install beads_rust`), "
                "not the homebrew `bd`, or set BR_BIN"
            )
        self.db = db or None
        self.actor = actor
        self.repo = repo
        self.base_branch = base_branch
        self.ready_queue_unpullable: list[dict] = []  # unsupported rows from the last ready scan
        # Per-project resolution (#90): the board's `projects:` map (name → settings,
        # resolved by projects.resolve_projects) so a single instance can serve several
        # repos. Copied so a caller's dict can't mutate it under us. `default_project` is
        # the project a feature is stamped with when create_feature names none; absent a
        # wired map (the host-free default, and every pre-#90 caller) it's "", so the
        # store keeps its single-repo behavior — every feature resolves to `self.repo`.
        self.projects = dict(projects or {})
        # A wired map with a single entry has an obvious default even if none was named;
        # a multi-project map with no default leaves it "" (create_feature then requires
        # an explicit project, or stamps nothing).
        self.default_project = str(default_project or "").strip() or (
            next(iter(self.projects)) if len(self.projects) == 1 else ""
        )
        # Breadth-cap policy (#143): difficulty → max files_to_modify before the Ready gate
        # refuses. Threaded from the `max_files_by_difficulty` config key (store_kw); a None/
        # empty override falls back to the built-in default. Copied so a caller's dict can't
        # mutate the policy under us.
        self.max_files_by_difficulty = dict(max_files_by_difficulty or MAX_FILES_BY_DIFFICULTY)
        # Difficulty → initial model-tier map (#D10): the escalation ladder's first rung per
        # difficulty. Threaded from the `difficulty_tiers` config key (store_kw); an override
        # is merged onto the built-in DIFFICULTY_TIER and VALIDATED here, so a typo'd
        # difficulty or tier fails fast at load rather than silently mis-routing cards. A
        # None/empty override keeps the default map. LIVE: reconfigure_difficulty_tiers
        # replaces it in place on a config reload (bd-l8sqf) — the cache is keyed by beads
        # workspace, not tier policy, so a reload must mutate the shared object, not rebuild.
        self.difficulty_tiers = resolve_difficulty_tiers(difficulty_tiers)
        # Per-PROJECT difficulty→tier overrides (bd-l8sqf): a `projects.<name>.difficulty_tiers`
        # entry wins over the board-level map for that project's cards. Pre-resolved + validated
        # HERE (and on reconfigure_projects) so a per-project typo fails fast at load like the
        # board-level key, not at dispatch. Only projects that DECLARE an override get an entry.
        self._project_difficulty_tiers = self._resolve_project_difficulty_tiers(self.projects)
        self._workspace_ready = False  # lazily pinned on first _run (see _ensure_workspace)
        # Serialises hot-file creates through their chain's read-tail → add-edge (#458):
        # two racing creates must not both chain onto the same tail, or onto each other.
        # Reentrant: a hot-file create holds it from `br create` through the chain step,
        # which takes it again (see create_feature).
        self._chain_lock = threading.RLock()

    def _resolve_project_difficulty_tiers(self, projects: dict | None) -> dict:
        """Pre-resolve each project's own `difficulty_tiers` override into a full validated
        map (bd-l8sqf). A per-project override is merged onto the built-in default exactly like
        the board-level key, so a missing difficulty still falls back to the default and a typo
        fails fast at load — not at the dispatch of that project's first card. Only projects that
        DECLARE an override appear here; every other project reads the board-level map at
        dispatch time (see ``_difficulty_tiers``)."""
        resolved: dict[str, dict] = {}
        for name, entry in (projects or {}).items():
            if not isinstance(entry, dict):
                continue
            # The implicit single project IS the board (synthesized from the flat top-level keys —
            # see projects._synthesize_implicit_project), so its `difficulty_tiers` is a copy of the
            # BOARD-LEVEL map, not a per-project override. Pinning it here would shadow the live
            # board-level map and make a difficulty_tiers reload never reach default-project or
            # unlabeled cards (which resolve through this project). Skip it — `_difficulty_tiers`
            # then falls through to the live ``self.difficulty_tiers`` for those cards (bd-l8sqf).
            if entry.get(IMPLICIT_MARKER):
                continue
            override = entry.get("difficulty_tiers")
            # An absent OR empty-dict override inherits the live board-level map (bd-l8sqf): skip it
            # so `_difficulty_tiers` falls through to ``self.difficulty_tiers`` for this project's
            # cards and a board-level reload still reaches them. Pinning `{}` to the resolved default
            # here would freeze the project against future reloads, contrary to the docs' "inherits
            # the board-level map" wording. A non-dict (e.g. a list) is still validated below.
            if override is None or override == {}:
                continue
            try:
                resolved[name] = resolve_difficulty_tiers(override)
            except BoardError as exc:
                raise BoardError(f"project {name!r} difficulty_tiers: {exc}") from exc
        return resolved

    def reconfigure_projects(self, projects: dict | None, default_project: str = "") -> None:
        """Replace the live multi-project routing map without rebuilding the board.

        The board cache is keyed by its beads workspace, not by routing policy, so a
        config reload must update the shared object in place: loop, API, and tools all
        retain references to this instance. Existing in-flight drives have already
        resolved their repo/base; subsequent ready gates and dispatches use this map.
        A per-project `difficulty_tiers` override rides the project entry, so re-resolve
        the per-project tier map here too (bd-l8sqf) — the next dispatch's starting rung
        honors a project's edited override without a restart.
        """
        resolved = dict(projects or {})
        default = str(default_project or "").strip() or (next(iter(resolved)) if len(resolved) == 1 else "")
        # Resolve + VALIDATE the per-project tier overrides FIRST, before any shared attribute
        # is mutated (bd-l8sqf): a malformed projects[].difficulty_tiers raises here, so the board
        # keeps its last good routing map in full rather than half-applying a new `projects` over a
        # stale tier map. api.store() and drive.reload both resolve `projects` inside a guarded
        # region that falls back to the last good unit, so this raise is caught there too.
        project_tiers = self._resolve_project_difficulty_tiers(resolved)
        self.projects = resolved
        self.default_project = default
        self._project_difficulty_tiers = project_tiers

    def reconfigure_difficulty_tiers(self, override: dict | None) -> None:
        """Replace the live board-level difficulty→tier map without rebuilding the board.

        Same rationale as reconfigure_projects: the board cache is keyed by its beads
        workspace, not by tier policy, so a config reload must update the shared object in
        place (bd-l8sqf). The override is merged onto the built-in DIFFICULTY_TIER and
        VALIDATED exactly like construction, so a bad map raises here and the caller keeps
        the current one; the next dispatch's ``current_tier``/``initial_tier`` read the new
        map, so changing the mapping needs no plugin update and no restart. Per-project
        overrides are unaffected — they ride the projects map (reconfigure_projects)."""
        self.difficulty_tiers = resolve_difficulty_tiers(override)

    # ── workspace pin (ADR 0055 P0, #48; instance-default store D3, #260) ─────
    def _ensure_workspace(self) -> None:
        """Pin the board to ITS beads workspace so `br` can't walk UP the tree and
        silently adopt a parent/ancestor `.beads/` (the cross-repo bleed of #48).

        A set ``db`` is the pin itself — every op carries ``--db``, so cwd-discovery
        never runs. Production boards always have one: ``get_store`` defaults a blank
        ``db_path`` to the INSTANCE store (D3, #260 — ``default_db_path``), and on a
        fresh instance that store doesn't exist yet, so it's bootstrapped here (`br`
        refuses to run against an uninitialized --db). Only the DEFAULTED path is
        bootstrapped — it's the one whose layout this module owns; an operator's
        explicit db_path keeps the old hard-pin contract (nothing created on their
        behalf, `br`'s own "run br init first" names the remedy).

        A db-less board (direct construction — the real-br test tier) keeps the repo
        pin: `br` discovers `.beads/` by walking UP from cwd, and with `cwd=self.repo`
        it stops at the repo's own `.beads/` when one exists — but a repo with NONE
        escapes to whatever ancestor happens to have one, polluting a shared db with
        the wrong id prefix. So if the repo has no `.beads/`, run `br init` there to
        give it its own — after which cwd-discovery resolves locally and never walks
        up. Lazy + idempotent (runs once, guarded by `_workspace_ready`)."""
        if self._workspace_ready:
            return
        if self.db:
            if self.db == default_db_path() and not os.path.isfile(self.db):
                self._init_default_store()
            self._workspace_ready = True
            return
        repo = self.repo or "."
        if not os.path.isdir(os.path.join(repo, ".beads")):
            log.warning(
                "[project_board] repo %r has no .beads/ workspace — running `br init` to pin the "
                "board here (else `br` walks up and adopts a parent db, polluting it with the wrong "
                "id prefix; ADR 0055 isolation)",
                repo,
            )
            # NB: a direct subprocess, NOT self._run — that would recurse here, and we want
            # a precise error rather than the generic `br … failed` wrapper.
            proc = _run_br_process([BR, "init", "--actor", self.actor], cwd=repo, args=("init",))
            if proc.returncode != 0 and not os.path.isdir(os.path.join(repo, ".beads")):
                raise BoardError(
                    f"repo {repo!r} has no beads workspace and `br init` failed "
                    f"({proc.stderr.strip()[:200]}) — run `br init` there, or set project_board.db_path"
                )
        self._workspace_ready = True

    def _init_default_store(self) -> None:
        """`br init` the instance-default board store (D3, #260) — once, on a fresh
        instance's first op. Runs with cwd = the store ROOT (…/project_board), so the
        workspace lands at exactly the `.beads/beads.db` path every op's ``--db``
        names. It ALSO passes that ``--db``: a bare `br init` runs br's workspace
        discovery, which walks UP from the cwd, and an instance under ``$HOME`` finds
        ``~/.beads`` (a user's own beads db) — br then refuses ("ordinary commands
        never migrate an existing tracker database") and every board read fails after.
        `br init --db` also drops a `.beads/` in the cwd (verified against real br
        0.1.23 and 0.2.16), which is why the cwd must be the store root and never the
        project repo (the pollution D3 exists to remove). `--prefix bd` keeps ids in the documented `bd-…` shape (br's default
        prefix is the store dir's name). Raced inits (two per-project boards on one
        fresh instance) are fine: the loser's failure is ignored when the winner's db
        is present."""
        root = os.path.dirname(os.path.dirname(self.db))  # <root>/.beads/beads.db
        os.makedirs(root, exist_ok=True)
        log.info(
            "[project_board] initializing the instance board store at %r (no db_path configured; one "
            "board db per instance, D3)",
            root,
        )
        # NB: a direct subprocess, NOT self._run — that would recurse here (and carry
        # --db into an init that must key off cwd alone).
        proc = _run_br_process(
            [BR, "init", "--prefix", "bd", "--actor", self.actor, "--db", self.db], cwd=root, args=("init",)
        )
        if proc.returncode != 0 and not os.path.isfile(self.db):
            raise BoardError(
                f"instance board store {root!r} could not be initialized (`br init` failed: "
                f"{proc.stderr.strip()[:200]}) — run `br init` there, or set project_board.db_path"
            )

    # ── br invocation ─────────────────────────────────────────────────────────
    def _run(self, *args: str, want_json: bool = False, with_has_more: bool = False, actor: str = ""):
        """Shell one ``br`` command; THE blocking seam (subprocess + contention sleeps),
        so async callers must reach it via ``asyncio.to_thread`` (#258 — see
        ``_warn_blocking_on_event_loop``). With ``want_json`` returns the normalized
        payload; adding ``with_has_more`` returns ``(payload, has_more)`` instead, the
        truncation signal riding THIS call's return value — never instance state a
        concurrent caller could overwrite before it's read.

        ``actor`` overrides the ``--actor`` identity for THIS call only (default: the store
        actor). The task-claim path (#356) uses it to run ``--claim`` AS the dispatch
        target, so the atomic claim stamps that target as owner instead of the board actor
        — ``br`` REFUSES a duplicate ``--actor``, so a caller that needs a non-default actor
        must pass it here rather than in ``args``. Every other caller keeps ``self.actor``.

        A write that can change what a card projects as marks the agent's working-state
        snapshot stale (#401). Every board write in this process comes through here. The
        mark goes in a ``finally``, AFTER the call and whatever it did. A write that timed
        out or errored may still have landed; a spurious mark costs one refresh, while a
        missed one lets an outdated snapshot read as current. A stall (``BoardTimeout``)
        reaches the ``finally`` only once ``_run_br_process`` has stopped and reaped the
        `br` tree (#404), so nothing the write does can land after the mark. Never before
        the call either: a snapshot read between an early mark and the write would pair the
        new revision with the old rows."""
        try:
            return self._shell_br(*args, want_json=want_json, with_has_more=with_has_more, actor=actor)
        except FileNotFoundError as exc:
            missing = self.missing_repo_error()
            if missing is not None:
                raise missing from exc
            raise BoardError(f"could not run beads CLI {BR!r}: {exc}") from exc
        finally:
            if args and args[0] in _PROJECTION_WRITES:
                if args[0] == "create":
                    # Before the revision moves: a reader that sees the new revision must
                    # also see that the listing it has cached lacks a card (#820).
                    work_snapshot.note_card_created()
                work_snapshot.note_board_write()
            if args and args[0] not in _BR_READS:
                wait = _BR_WAIT.get()
                if wait is not None:
                    wait.wrote = True

    def missing_repo_error(self) -> BoardError | None:
        """The error every `br` call on this board fails with when its repo folder is gone
        (#803), or None while the folder exists. A read answered from the shared read
        cache runs no `br`, so it asks this first to keep naming the missing folder."""
        repo = self.repo or "."
        if os.path.isdir(repo):
            return None
        names = [name for name, entry in self.projects.items() if entry.get("repo") == repo]
        if not names:
            # The board's own (flat / default) repo: there is no project to remove.
            return BoardError(f"board repo folder {repo!r} is missing — restore the folder or fix project_board.repo")
        project = ", ".join(repr(name) for name in names)
        return BoardError(
            f"project {project}: repo folder {repo!r} is missing — remove the project or restore the folder"
        )

    def _shell_br(self, *args: str, want_json: bool = False, with_has_more: bool = False, actor: str = ""):
        """``_run``'s body: the ``br`` subprocess, its contention retries, and the
        payload normalization. Call ``_run``, never this."""
        _warn_blocking_on_event_loop(args[0] if args else "")
        self._ensure_workspace()  # pin to the repo's own .beads/ before any br op (#48)
        cmd = [BR, *args, "--actor", actor or self.actor]
        if self.db:
            cmd += ["--db", self.db]
        if want_json:
            cmd += ["--json"]
        # Run `br` IN the configured repo so its `.beads/*.db` auto-discovery resolves
        # to THIS board's workspace, not the server's process cwd (ADR 0055 P0). With a
        # per-team-agent `repo` (or an explicit `db`), the board is deterministically
        # pinned to its repo instead of polluting whatever dir the host launched from.
        # A transient DATABASE_ERROR (SQLite contention) is retried with a short backoff;
        # any other non-zero exit raises immediately. Contention surfaces TWO ways: a
        # non-zero exit with DATABASE_ERROR on stderr, OR (br 0.1.x) a ZERO exit that
        # wrote the error as structured JSON on stdout — the latter slips past a bare
        # returncode check, so it's sniffed post-parse too (#116). The retry count is
        # logged on final success so the operator can see contention was resolved.
        delay = _DB_RETRY_DELAY
        retries = 0
        for attempt in range(_DB_RETRY_ATTEMPTS):
            queued = time.monotonic()
            with _br_lock():  # single-flight per process — see _br_lock
                started = time.monotonic()
                # The wait for the lock is NOT `br` run time (#805): counted on its own,
                # before `br` starts, so a stall that raises below still reports it.
                _note_br_lock_wait(args, started - queued)
                # A stall raises BoardTimeout with the tree already stopped (#404).
                proc = _run_br_process(cmd, cwd=self.repo or ".", args=args)
                elapsed = time.monotonic() - started
            if elapsed >= _BR_SLOW_S:
                log.warning(
                    "[project_board] `br %s` took %.1fs (the timeout is %gs)",
                    _brief_cmd(args),
                    elapsed,
                    _BR_TIMEOUT_S,
                )
            err = proc.stderr.strip()
            # Contention surfaces THREE ways: DATABASE_ERROR on stderr with a non-zero exit;
            # (br 0.1.x) an error object on STDOUT with a ZERO exit (#116); and — the
            # common --json shape — an error object on STDOUT with a NON-zero exit and an
            # EMPTY stderr. The old `if returncode != 0: stderr-only` split missed the
            # third, so a transient WAL short-read raised straight through as a 400 /
            # a failed tick instead of taking the backoff built for it.
            contention = (err if _DB_CONTENTION_RE.search(err) else "") or _contention_in_json(proc.stdout)
            if proc.returncode == 0 and not contention:
                if retries:
                    log.info(
                        "[project_board] `br %s` cleared DB contention after %d retr%s",
                        args[0] if args else "",
                        retries,
                        "y" if retries == 1 else "ies",
                    )
                break
            if contention and attempt < _DB_RETRY_ATTEMPTS - 1:
                retries += 1
                log.warning(
                    "[project_board] `br %s` hit DB contention (attempt %d/%d) — backing off %.2fs: %s",
                    args[0] if args else "",
                    attempt + 1,
                    _DB_RETRY_ATTEMPTS,
                    delay,
                    contention[:120],
                )
                time.sleep(delay)
                delay *= 2
                continue
            # `br --json` reports failures as an error-shaped object on STDOUT with an
            # EMPTY stderr, so `err` alone yields "failed: " with no reason. Fall back to
            # the structured stdout error for both the message and the not-found verdict.
            jerr = _br_json_error(proc.stdout) if want_json else {}
            reason = err or contention or _format_br_error(jerr) or f"exit {proc.returncode}"
            if jerr.get("code") == "ISSUE_NOT_FOUND" or _NOT_FOUND_RE.search(err or ""):
                raise BoardNotFound(f"`br {' '.join(args)}` failed: {reason[:300]}")
            raise BoardError(f"`br {' '.join(args)}` failed: {reason[:300]}")
        if err and args and args[0] != "sync" and _EXPORT_FAIL_RE.search(err):
            self._handle_export_conflict()
        if not want_json:
            return proc.stdout.strip()
        # `br` prefixes some JSON with INFO log lines on stderr; stdout is clean JSON.
        out = proc.stdout.strip()
        try:
            parsed = json.loads(out) if out else None
        except json.JSONDecodeError as exc:
            raise BoardError(f"`br {args[0]}` returned non-JSON: {exc} :: {out[:200]}")
        # #138: br 0.2.x wraps list payloads in an envelope ({"issues":[…],"has_more":…})
        # where 0.1.x returned a bare list. Lift has_more off the envelope (None when the
        # shape is absent, so a truncation check guards on SHAPE, never a version sniff),
        # then normalize the payload to the list/dict every call site already consumes.
        # has_more travels in the RETURN value (#258): the old instance stash was shared
        # state a concurrent to_thread caller could clobber between a write and its read.
        has_more = parsed["has_more"] if isinstance(parsed, dict) and "has_more" in parsed else None
        payload = _issues_envelope(parsed)
        return (payload, has_more) if with_has_more else payload

    def _create(
        self,
        title: str,
        *,
        itype: str,
        parent: str = "",
        priority: int = 2,
        description: str = "",
        external_ref: str = "",
        labels=(),
    ) -> str:
        priority = validate_priority(priority)
        args = ["create", title, "--type", itype, "-p", str(priority), "--silent"]
        if parent:
            args += ["--parent", parent]
        if description:
            args += ["--description", description]
        if external_ref:
            args += ["--external-ref", external_ref]
        if labels:
            args += ["--labels", ",".join(labels)]
        fid = self._run(*args).strip()
        if not fid:
            raise BoardError(f"`br create` returned no id for {title!r}")
        return fid

    # ── hierarchy (D7: epic → milestone → feature) ────────────────────────────
    def create_epic(self, title: str, description: str = "") -> dict:
        return self.get_feature(self._create(title, itype="epic", description=description))

    def create_milestone(self, title: str, epic_id: str, description: str = "") -> dict:
        return self.get_feature(self._create(title, itype="milestone", parent=epic_id, description=description))

    def create_feature(
        self,
        title: str,
        *,
        spec: str = "",
        acceptance_criteria: str = "",
        design: str = "",
        files_to_modify=(),
        parent: str = "",
        priority: int = 2,
        difficulty: str = "",
        depends_on=(),
        foundation: bool = False,
        source_issue: str = "",
        project: str = "",
        issue_type: str = "feature",
        assignee: str = "",
        waits_for=(),
        chain_hot_files: bool = True,
        execute: bool = False,
        origin_session: str = "",
        coder_timeout_s=None,
        idempotency_key: str = "",
    ) -> dict:
        """Create a feature bead (starts in `backlog`). Provide a self-sufficient
        spec + acceptance_criteria + the explicit files to create/modify so it can
        pass the Ready gate (ProtoMaker's spec-quality discipline — vague tasks make
        a coder produce nothing). Mark `foundation=True` for a feature others build on
        (dependents gate on its merge, never its review). `source_issue` names the
        ORIGINATING GitHub issue (a full issue URL or `owner/repo#N`, stored
        normalized) so the PR opener can stamp `Fixes #N` on the feature's PR (#97).
        `project` names the entry in the board's `projects:` map this feature builds in
        (default = the board's `default_project`); it's stamped as a `project:<name>`
        label so the Ready gate validates the feature's paths against ITS repo (#90).
        `issue_type` mints the bead as a `feature` (the default) or a `task` (#217) — a
        task rides the SAME rails but ships a deliverable instead of a PR, so it needs no
        files_to_modify (see `_prepare_ready`); `assignee` pre-assigns the bead (else it
        starts unassigned and the puller claims it). `waits_for` names publish gates
        (gates.py grammar) that must ALL hold before the loop claims the card.
        `execute=True` adds the execution-task routing label. `origin_session` records the
        originating chat the create tool resolved from its turn (ADR 0131 P2b-3) — "" when
        the host has no resolver; it rides the bead `notes` (see NOTES_ORIGIN_PREFIX).
        `coder_timeout_s` (#753) gives this card its own coder time budget in seconds, used
        in place of the board-wide `coder_timeout_s`; a non-positive or non-numeric value
        is refused before the bead is minted.

        `idempotency_key` (#717) makes the create a create-or-get: a stable caller-chosen
        string naming the originating event or work intent. Under the board's idempotency
        lock, a card already carrying the key (in ANY state, cancelled and done included) is
        returned instead — the canonical one, see ``idempotency_canonical`` — flagged
        ``idempotent_existing=True``, and nothing is created. Otherwise the new card is minted
        with the key's `idem:<hash>` label in the same `br create`, so a retry after a timeout
        or a restart finds it. No key: exactly the old create."""
        self._require_pullable_type(issue_type)
        card_timeout = validate_coder_timeout(coder_timeout_s)
        idem = idempotency_label(idempotency_key)
        if not idem:
            return self._create_feature_chained(
                title,
                spec=spec,
                acceptance_criteria=acceptance_criteria,
                design=design,
                files_to_modify=files_to_modify,
                parent=parent,
                priority=priority,
                difficulty=difficulty,
                depends_on=depends_on,
                foundation=foundation,
                source_issue=source_issue,
                project=project,
                issue_type=issue_type,
                assignee=assignee,
                waits_for=waits_for,
                chain_hot_files=chain_hot_files,
                execute=execute,
                origin_session=origin_session,
                coder_timeout_s=card_timeout,
            )
        # The look-up and the create are one step under the idempotency lock: two turns
        # racing the same event both look before either creates otherwise (#717). Taken
        # BEFORE the chain lock, and nothing takes them in the other order.
        with self._idem_lock():
            canonical = self._idempotency_canonical_label(idem)
            if canonical:
                f = self.get_feature(canonical) or {"id": canonical, "board_state": "", "title": ""}
                f["idempotent_existing"] = True
                return f
            return self._create_feature_chained(
                title,
                spec=spec,
                acceptance_criteria=acceptance_criteria,
                design=design,
                files_to_modify=files_to_modify,
                parent=parent,
                priority=priority,
                difficulty=difficulty,
                depends_on=depends_on,
                foundation=foundation,
                source_issue=source_issue,
                project=project,
                issue_type=issue_type,
                assignee=assignee,
                waits_for=waits_for,
                chain_hot_files=chain_hot_files,
                execute=execute,
                origin_session=origin_session,
                coder_timeout_s=card_timeout,
                labels=(idem,),
            )

    def _idem_lock(self) -> threading.RLock:
        """The board's process-wide idempotency lock (#717): held across an idempotent
        create's look-up + create, and across a duplicate cancel's checks + cancel. Keyed by
        the board's workspace like ``_card_lock`` (a fresh store over the same DB gets the
        same lock); the key cannot collide with a card id."""
        return _card_lock_for((str(self.db or os.path.abspath(self.repo or ".")), "\0idempotency"))

    def idempotency_rows(self, label: str) -> list[dict]:
        """Every card (any state, archived too) carrying the `idem:` ``label``, oldest first
        (created_at, then id). One unbounded `br list` read — no per-row `br show`."""
        if not label:
            return []
        type_args: list[str] = []
        for itype in PULLABLE_ISSUE_TYPES:
            type_args += ["--type", itype]
        # br 0.1.x can return no matches when type and label filters are combined.
        # Keep the established all-state type query and match the durable label locally.
        rows, has_more = self._run(
            "list",
            *type_args,
            "--status",
            "open",
            "--status",
            "in_progress",
            "--status",
            "closed",
            "--status",
            "deferred",
            "--limit",
            "0",
            want_json=True,
            with_has_more=True,
        )
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get("id") for r in rows):
            raise BoardError("`br list` returned an invalid idempotency listing; expected a list of issues")
        if has_more:
            raise BoardError("`br list` returned a truncated idempotency listing; cannot safely resolve the key")
        rows = [r for r in rows if label in (r.get("labels") or [])]
        return sorted(rows, key=lambda r: (str(r.get("created_at") or ""), str(r["id"])))

    def idempotency_canonical(self, key: str) -> str:
        """The canonical card id for an idempotency key, or "" when no
        card carries it (#717). Canonical = the card the key first resolved to: the oldest by
        created_at, tie broken by id — so every caller, in any turn, gets the same answer."""
        return self._idempotency_canonical_label(idempotency_label(key))

    def _idempotency_canonical_label(self, label: str) -> str:
        rows = self.idempotency_rows(label)
        return str(rows[0]["id"]) if rows else ""

    def _create_feature_chained(self, title: str, *, labels=(), **kw) -> dict:
        project, files_to_modify = kw["project"], kw["files_to_modify"]
        issue_type, chain_hot_files = kw["issue_type"], kw["chain_hot_files"]
        # A card on a hot file is created AND chained under the chain lock (#458). Chaining
        # orders cards by `created_at`, but parallel creates commit to `br` out of that order:
        # a racing card could chain while an older one was still invisible (or created but
        # not yet chained), and both then hung off the same tail, unordered, so the Ready
        # gate's shared-file check refused one of them. Holding the lock from `br create`
        # to the last edge makes in-process creation order and chain order the same thing.
        # Only hot-file cards pay for it; every other create stays parallel.
        hot = chain_hot_files and issue_type != LABEL_TASK and self._names_hot_file(project, files_to_modify)
        with self._chain_lock if hot else contextlib.nullcontext():
            return self._create_feature(title, labels=labels, **kw)

    def _names_hot_file(self, project: str, files_to_modify) -> bool:
        """Whether a card for ``project`` naming ``files_to_modify`` touches a `hot_files`
        entry. A policy that cannot be read answers False here; the chain step logs it."""
        f = {"project": normalize_project(project or self.default_project)}
        try:
            return bool(self._hot_paths(f, [str(p).strip() for p in files_to_modify or ()]))
        except Exception:  # noqa: BLE001 — the create must not fail on the chain policy
            return False

    def _hot_paths(self, f: dict, files_to_modify) -> list[str]:
        """The ``files_to_modify`` entries of ``f`` that match its project's `hot_files`,
        `(new)` markers stripped, sorted."""
        hot = self.hot_files_for(f)
        return sorted(
            {
                strip_new_marker(p)
                for p in files_to_modify or []
                if str(p).strip() and any(path_matches_glob(p, g) for g in hot)
            }
        )

    def _create_feature(
        self,
        title: str,
        *,
        spec: str,
        acceptance_criteria: str,
        design: str,
        files_to_modify,
        parent: str,
        priority: int,
        difficulty: str,
        depends_on,
        foundation: bool,
        source_issue: str,
        project: str,
        issue_type: str,
        assignee: str,
        waits_for,
        chain_hot_files: bool,
        execute: bool = False,
        origin_session: str = "",
        coder_timeout_s: int | None = None,
        labels=(),
    ) -> dict:
        # Normalize BEFORE minting the bead: an invalid source_issue/project must reject
        # the whole create with a named error, never leave an orphan bead behind it.
        src = normalize_source_issue(source_issue) if str(source_issue or "").strip() else ""
        waits = _normalize_waits(waits_for)
        origin = str(origin_session or "").strip()
        _refuse_structured_paths(files_to_modify)
        proj = normalize_project(project or self.default_project)
        # `labels` (the #717 idempotency label) is passed only when set, so a `_create` double
        # without the kwarg keeps working.
        label_kw = {"labels": tuple(labels)} if labels else {}
        fid = self._create(title, itype=issue_type, parent=parent, priority=priority, description=spec, **label_kw)
        # Enrichment `br create` can't take (acceptance-criteria/design/notes/labels) — set
        # with a follow-up `br update`. Free-text VALUES ride in `--flag=value` form so a
        # value that STARTS WITH '-' (a markdown bullet in acceptance_criteria, e.g.
        # "- do X") can never be mis-parsed as a CLI option and blow up the update (#85);
        # labels never start with '-', so they stay in the plain `--add-label <v>` form the
        # rest of the code (and its tests) pin. `enriched` names the fields this update
        # carries so a failure can report exactly what still needs writing.
        upd = []
        enriched = []
        if acceptance_criteria:
            upd += [f"--acceptance-criteria={acceptance_criteria}"]
            enriched.append("acceptance_criteria")
        if design:
            upd += [f"--design={design}"]
            enriched.append("design")
        files = [str(p).strip() for p in files_to_modify or () if str(p).strip()]
        if files or src or waits or origin:
            # files_to_modify + the source-issue record SHARE the bead `notes` field
            # (one path per line, the metadata line last — see _render_notes): the
            # source can't be a label (its `/`/`#` fail beads' label validator, #101),
            # and neither can a publish gate (length + charset, see NOTES_WAITS_PREFIX),
            # and neither can the originating chat (see NOTES_ORIGIN_PREFIX).
            upd += [f"--notes={_render_notes(files, src, (), waits, origin)}"]
            if files:
                enriched.append("files_to_modify")
            if src:
                enriched.append("source_issue")
            if waits:
                enriched.append("waits_for")
            if origin:
                enriched.append("origin_session")
        diff = difficulty.strip().lower()
        if diff:
            # normalize first, then guard: a whitespace-only difficulty must NOT stamp a
            # malformed `diff:` label (an empty tier corrupts the escalation ladder).
            upd += ["--add-label", f"diff:{diff}"]
            enriched.append("difficulty")
        if execute:
            upd += ["--add-label", "execute"]
            enriched.append("execute")
        card_timeout = validate_coder_timeout(coder_timeout_s)
        if card_timeout is not None:
            upd += ["--add-label", f"{LABEL_CODER_TIMEOUT_PREFIX}{card_timeout}"]
            enriched.append("coder_timeout_s")
        if foundation:
            upd += ["--add-label", LABEL_FOUNDATION]
            enriched.append("foundation")
        if proj:
            # `project:<name>` (#90) — stamped only when a name resolves (the param, or
            # the board's default). Validated above, so it can't fail the label validator.
            upd += ["--add-label", f"{LABEL_PROJECT_PREFIX}{proj}"]
            enriched.append("project")
        if str(assignee or "").strip():
            # Pre-assign the bead (#217, tasks) — the separated `--assignee <name>` form the
            # claim path uses; an assignee never starts with '-', so no `=value` guarding.
            upd += ["--assignee", assignee.strip()]
            enriched.append("assignee")
        # Dependency edges are independent of the enrichment `br update` — wire them
        # FIRST so an enrichment failure can never silently drop them (QA panel on
        # #88: the early success-with-warning return below used to skip the dep loop,
        # losing edges with no repair path). A failed edge is tracked like a failed
        # field: named in the warning, repairable via board_update_feature(depends_on=…).
        failed_deps: list[str] = []
        for dep in depends_on or ():
            try:
                self.add_dependency(fid, dep)
            except BoardError:
                failed_deps.append(dep)
        if failed_deps:
            enriched.append(f"depends_on({','.join(failed_deps)})")
        if upd:
            try:
                self._run("update", fid, *upd)
            except BoardError as exc:
                # The create SUCCEEDED but enrichment didn't — NEVER re-raise here. Raising
                # would bury the id of a bead that already exists on the board, leaving an
                # orphan behind an error that hides it (the #85 trap). Return the feature (so
                # the caller HAS the id) flagged with the fields that still need writing, so
                # the model can finish the job in place with board_update_feature instead of
                # leaking an unreachable bead.
                log.warning(
                    "[project_board] feature %s created but enrichment failed (%s) — returning "
                    "success-with-warning (repair via board_update_feature); missing: %s",
                    fid,
                    exc,
                    ", ".join(enriched),
                )
                # get_feature should always resolve a just-created bead; the fallback keeps
                # the id + the tool's echo keys present even in the impossible None case.
                f = self.get_feature(fid) or {"id": fid, "board_state": "backlog", "title": title}
                f["enrichment_failed"] = True
                f["missing_fields"] = enriched
                f["warning"] = (
                    f"feature {fid} was created but enrichment failed ({exc}); its "
                    f"{', '.join(enriched)} still need writing — repair in place with "
                    f"board_update_feature(feature_id={fid!r}, …)."
                )
                return f
        # Hot shared files (#458): a card naming one of its project's `hot_files` is chained
        # behind the open card already holding that file, so N cards on one package.json
        # form a chain as they are created instead of each needing edges by hand.
        chained = []
        if chain_hot_files and files and issue_type != LABEL_TASK:
            landed = [d for d in depends_on or () if d not in failed_deps]
            chained = self._chain_hot_files(
                {"id": fid, "project": proj, "files_to_modify": files, "depends_on": landed}
            )
        if failed_deps:
            f = self.get_feature(fid) or {"id": fid, "board_state": "backlog", "title": title}
            f["enrichment_failed"] = True
            f["missing_fields"] = [f"depends_on({','.join(failed_deps)})"]
            f["warning"] = (
                f"feature {fid} was created but these dependency edges failed: "
                f"{', '.join(failed_deps)} — repair with board_update_feature(feature_id={fid!r}, "
                f"depends_on=...)."
            )
        else:
            f = self.get_feature(fid)
        if chained and f is not None:
            f["hot_file_chain"] = chained
        return f

    def _chain_hot_files(self, f: dict) -> list[dict]:
        """Chain a just-created card behind the open card holding each of its hot files (#458).

        ``f`` is the new card as written (id, project, files_to_modify, depends_on). For
        every files_to_modify entry that matches the project's `hot_files` globs, find the
        open cards of the same project that name that file and were created BEFORE this one,
        take the one at the END of their chain (no other holder depends on it; the latest
        created breaks a tie) and add ``fid depends_on <it>`` — unless the two are already
        ordered, in either direction. Each edge is noted on the card.

        Creates racing each other in this process are serialised by a per-board lock held
        from `br create` to the last edge (see create_feature), so "created before" is also
        "chained before", and two racing cards cannot each pick the other as its tail.
        Across processes that isn't enough: `br` refuses an edge that would
        close a cycle, and the edge is then reported with its ``error``. Returns
        ``[{depends_on, files[, error]}]``. Never raises: a failed edge is reported, and the
        Ready gate's shared-file check still stands behind it."""
        fid = f["id"]
        try:
            mine = self._hot_paths(f, f.get("files_to_modify"))
        except Exception:  # noqa: BLE001 — a bad policy must not fail a create that landed
            log.warning("[project_board] %s hot-file chaining could not read its policy (skipped)", fid, exc_info=True)
            return []
        if not mine:
            return []
        with self._chain_lock:
            return self._chain_hot_files_locked(f, mine)

    def _chain_hot_files_locked(self, f: dict, mine: list[str]) -> list[dict]:
        fid = f["id"]
        my_project = str(f.get("project") or "")
        try:
            rows = self.list_features()
        except Exception:  # noqa: BLE001 — chaining is a convenience; the gate still guards
            log.warning("[project_board] %s hot-file chaining could not read the board (skipped)", fid, exc_info=True)
            return []
        me = next((r for r in rows if r.get("id") == fid), {})
        born = str(me.get("created_at") or "")
        others = {
            r["id"]: r
            for r in rows
            if r.get("id")
            and r["id"] != fid
            and r.get("board_state") not in _TERMINAL_STATES
            and r.get("issue_type") != LABEL_TASK
            and str(r.get("project") or "") == my_project
        }
        nodes = set(others) | {fid}
        graph = {i: set(r.get("depends_on") or []) & nodes for i, r in others.items()}
        graph[fid] = set(f.get("depends_on") or []) & nodes

        def reach(start: str) -> set[str]:
            seen: set[str] = set()
            stack = list(graph.get(start, ()))
            while stack:
                n = stack.pop()
                if n not in seen:
                    seen.add(n)
                    stack.extend(graph.get(n, ()))
            return seen

        def earlier(i: str) -> bool:
            theirs = str(others[i].get("created_at") or "")
            return not born or not theirs or (theirs, i) < (born, fid)

        edges: dict[str, dict] = {}
        for path in mine:
            holders = [
                i
                for i, r in others.items()
                if earlier(i) and path in {strip_new_marker(p) for p in r.get("files_to_modify") or []}
            ]
            if not holders:
                continue
            tails = [h for h in holders if not any(h in reach(o) for o in holders if o != h)] or holders
            tail = max(tails, key=lambda i: (str(others[i].get("created_at") or ""), i))
            if tail in edges:
                edges[tail]["files"].append(path)
                continue
            if tail in reach(fid) or fid in reach(tail):
                continue
            edge = {"depends_on": tail, "files": [path]}
            try:
                self.add_dependency(fid, tail)
                graph[fid].add(tail)
            except BoardError as exc:
                edge["error"] = str(exc)
            edges[tail] = edge
        for e in edges.values():
            if "error" in e:
                log.warning("[project_board] %s hot-file chain onto %s failed: %s", fid, e["depends_on"], e["error"])
                continue
            self.comment(
                fid,
                f"hot-file chain: depends on {e['depends_on']} (both edit {', '.join(e['files'])}, a hot_files "
                "entry for this project) — added at create so the two build one after the other.",
            )
        return list(edges.values())

    def add_dependency(self, fid: str, depends_on: str) -> None:
        """`fid` is blocked until `depends_on` is **closed** (`blocks` edge). This is
        also how a *foundation* gate is expressed: dependents carry a blocks-edge on
        the foundation feature, so they only become `ready` once it merges → done."""
        self._run("dep", "add", fid, depends_on, "--type", "blocks")

    def remove_dependency(self, fid: str, depends_on: str) -> None:
        """Remove a `blocks` edge — the inverse of ``add_dependency``. After this call
        `fid` is no longer gated on `depends_on`.

        `add_dependency` needs `--type` to pick what kind of edge to CREATE
        (`blocks`/`parent-child`/`related`); `br dep remove` never needed one to
        identify which edge to tear down, and some `br` builds now refuse the flag
        outright (`error: unexpected argument '--type' found` — confirmed against a
        real `br 0.2.16` install; `dep remove`'s usage is bare `<ISSUE> <DEPENDS_ON>`).
        Try with `--type` first (older builds may still expect it) and retry once
        without it on that specific CLI-parse failure — this is a version-skew
        adaptation, not error-swallowing, so any other failure (e.g. the edge
        doesn't exist) still raises."""
        try:
            self._run("dep", "remove", fid, depends_on, "--type", "blocks")
        except BoardError as exc:
            if "--type" in str(exc) and "unexpected argument" in str(exc):
                self._run("dep", "remove", fid, depends_on)
            else:
                raise

    # ── batch create from a structured decomposition (#92) ─────────────────────
    @staticmethod
    def _validate_plan_item(item, index: int) -> str:
        """A plan item must be an object carrying a non-empty title. Anything else is
        malformed and fails ITSELF (all-or-report) — raise a named reason the caller
        records against this item while the rest of the batch proceeds."""
        if not isinstance(item, dict):
            raise BoardError(f"plan item {index} is not an object (got {type(item).__name__})")
        title = str(item.get("title") or "").strip()
        if not title:
            raise BoardError(f"plan item {index} has no title")
        return title

    @staticmethod
    def _resolve_plan_dep(dep, index_to_id: dict, title_to_id: dict) -> str:
        """Resolve one plan-item `depends_on` entry to a real feature id. A dep may be
        a 0-based plan-item INDEX (an int, or a plain numeric string), the TITLE of
        another plan item, or an existing board feature id (passed through untouched —
        add_dependency validates it). Raises BoardError with a named reason on anything
        unresolvable, so the CALLER fails just that item's edge in place (#92) instead
        of letting an uncaught error kill the whole batch."""
        # bool is an int subclass — reject before the int branch swallows True/False.
        if isinstance(dep, bool):
            raise BoardError(f"dependency {dep!r} is not a valid feature reference")
        if isinstance(dep, int):
            if dep in index_to_id:
                return index_to_id[dep]
            raise BoardError(f"plan-item index {dep} is out of range (or its item failed to create)")
        s = str(dep).strip()
        if not s:
            raise BoardError("empty dependency reference")
        # A plain integer STRING is a plan-item index. Gate int() on the STRICT
        # _PLAN_INDEX_RE (single optional leading '-') so multi-dash junk like '--5'
        # never reaches int() and blows up (#92 AC8).
        if _PLAN_INDEX_RE.fullmatch(s):
            idx = int(s)
            if idx in index_to_id:
                return index_to_id[idx]
            raise BoardError(f"plan-item index {idx} is out of range (or its item failed to create)")
        # '--5' passes the OLD loose `lstrip('-').isdigit()` guard but not the strict
        # one — name it as a malformed index for THIS item rather than passing it
        # downstream (where it would be mis-read as a `br` flag).
        if s.lstrip("-").isdigit():
            raise BoardError(
                f"dependency {dep!r} looks like a plan-item index but is malformed "
                "(only a single optional leading '-' is allowed)"
            )
        # otherwise: the title of another plan item, else an existing board feature id.
        key = _norm_plan_title(s)
        if key in title_to_id:
            return title_to_id[key]
        return s  # assume an existing board feature id; add_dependency validates it

    def create_from_plan(self, plan, mark_ready: bool = False) -> dict:
        """Batch-create a whole decomposition in ONE call — ``plan`` is a list of
        feature sections (each: title / spec / acceptance_criteria / files /
        difficulty / depends_on / foundation / source_issue). Reuses ``create_feature``'s validation,
        enrichment, and success-with-warning contract PER ITEM (#85): a malformed item
        fails ITSELF with a named reason and the rest proceed (all-or-report, never
        all-or-nothing). The single-create tool is unchanged.

        Dependency edges BETWEEN plan items are resolved AFTER every create — the ids
        aren't known up front, so a ``depends_on`` entry may reference another plan
        item by 0-based index (int or numeric string) or by title, or name an existing
        board feature id; an unresolvable/malformed ref fails that item's edge with a
        named reason (success-with-warning), never the batch. With ``mark_ready=True``
        only items that created CLEANLY (no enrichment/dep warning) are promoted."""
        if not isinstance(plan, (list, tuple)):
            raise BoardError("plan must be a list of feature sections")

        created: list[tuple[int, dict, dict]] = []  # (plan index, source item, feature)
        index_to_id: dict[int, str] = {}
        title_to_id: dict[str, str] = {}
        results: list[dict] = []

        # ── phase 1: validate + create each item (deps deferred to phase 2) ──────
        for i, item in enumerate(plan):
            try:
                title = self._validate_plan_item(item, i)
            except BoardError as exc:
                results.append({"index": i, "created": False, "title": _plan_item_title(item), "error": str(exc)})
                continue
            # 0 is beads' HIGHEST priority, so the old `item.get("priority", 2) or 2` silently
            # demoted a priority-0 item to the 2 default and reordered the loop's claim queue;
            # only a missing or null key falls back to 2. The RAW value is handed to
            # create_feature (no int() here) so validate_priority — reached inside the per-item
            # try below — rejects a non-int ("") or a bool as THIS item's named failure, never an
            # uncaught ValueError that aborts the whole batch and breaks all-or-report (#644).
            p = item.get("priority")
            priority = 2 if p is None else p
            try:
                f = self.create_feature(
                    title,
                    spec=str(item.get("spec") or ""),
                    acceptance_criteria=str(item.get("acceptance_criteria") or ""),
                    design=str(item.get("design") or ""),
                    files_to_modify=_plan_files(item.get("files", item.get("files_to_modify"))),
                    parent=str(item.get("parent") or ""),
                    priority=priority,
                    difficulty=str(item.get("difficulty") or ""),
                    depends_on=(),  # wired in phase 2, once every plan-item id is known
                    foundation=bool(item.get("foundation", False)),
                    source_issue=str(item.get("source_issue") or ""),
                    waits_for=item.get("waits_for") or (),
                    # The plan states its own order in phase 2; an automatic hot-file edge
                    # added now could contradict it (a cycle br would refuse), so a plan's
                    # shared files are left to the Ready gate's shared-file check (#458).
                    chain_hot_files=False,
                )
            except BoardError as exc:
                results.append({"index": i, "created": False, "title": title, "error": str(exc)})
                continue
            index_to_id[i] = f["id"]
            title_to_id[_norm_plan_title(title)] = f["id"]
            created.append((i, item, f))
            r = dict(f)
            r["index"] = i
            r["created"] = True
            results.append(r)

        # ── phase 2: wire inter-item dep edges now every id is resolvable ─────────
        result_by_id = {r["id"]: r for r in results if r.get("created")}
        for _i, item, f in created:
            failed: list[str] = []
            for dep in _plan_deps(item.get("depends_on")):
                try:
                    self.add_dependency(f["id"], self._resolve_plan_dep(dep, index_to_id, title_to_id))
                except BoardError as exc:
                    failed.append(f"{dep} ({exc})")
            if failed:
                r = result_by_id[f["id"]]
                r["enrichment_failed"] = True
                r["missing_fields"] = list(r.get("missing_fields") or []) + [f"depends_on({d})" for d in failed]
                prior = f"{r['warning']} " if r.get("warning") else ""
                r["warning"] = (
                    f"{prior}feature {f['id']} was created but these dependency edges failed: "
                    f"{'; '.join(failed)} — repair with "
                    f"board_update_feature(feature_id={f['id']!r}, depends_on=...)."
                )

        # ── phase 3: promote the cleanly-created items ATOMICALLY (#111) ──────────
        # A per-item `mark_ready` loop flips the `ready` label one bead at a time, so an
        # idle loop could claim the first promoted item before the rest land — priority
        # only ranks what is ALREADY ready. Instead: validate + prep every clean item
        # first (none of that adds the `ready` label), then flip the whole batch's label
        # in a SINGLE `br update`. The puller (a separate `br ready` process) sees either
        # the pre-state or the fully-promoted batch — never a partial one, so no item can
        # be claimed before every item in the batch is ready.
        if mark_ready:
            promote: list[dict] = []
            for _i, _item, f in created:
                r = result_by_id[f["id"]]
                if r.get("enrichment_failed"):
                    continue  # a warned item isn't clean → don't auto-promote it
                try:
                    self._prepare_ready(f["id"])  # gate + ledger, but NOT the `ready` label
                except BoardError as exc:
                    r["ready"] = False
                    r["ready_error"] = str(exc)
                    continue
                promote.append(r)
            if promote:
                # One `br update <id1> <id2> …` — every clean item crosses into `ready`
                # in a single write the puller can't interleave a claim into.
                self._run(
                    "update",
                    *[r["id"] for r in promote],
                    "--add-label",
                    LABEL_READY,
                    "--remove-label",
                    LABEL_DESIGNING,
                )
                for r in promote:
                    r["board_state"] = "ready"
                    r["ready"] = True

        n_created = len(created)
        return {
            "items": results,
            "created_ids": [f["id"] for _i, _item, f in created],
            "summary": {
                "requested": len(plan),
                "created": n_created,
                "failed": len(plan) - n_created,
                "ready": sum(1 for r in results if r.get("ready")),
                "warnings": sum(1 for r in results if r.get("enrichment_failed")),
            },
        }

    # ── partial update (the repair path) ──────────────────────────────────────
    # Under the card's lock (#454 review M3), which `claim` takes too: a re-home checks
    # the card's state and rewrites its project label, and a claim landing between the
    # two would leave a card building in one repo labelled for another.
    @_task_edge
    def update_feature(
        self,
        fid: str,
        *,
        title: str | None = None,
        spec: str | None = None,
        acceptance_criteria: str | None = None,
        design: str | None = None,
        files_to_modify=None,
        difficulty: str | None = None,
        depends_on: list[str] | None = None,
        foundation: bool | None = None,
        source_issue: str | None = None,
        priority: int | None = None,
        waits_for=None,
        waits_on_decisions=None,
        project: str | None = None,
        coder_timeout_s=None,
        audit_actor: str = "board-loop",
    ) -> dict:
        """Partially update an existing feature's fields (a board-level `br update`).
        Only the arguments you pass (non-``None``) are written; every other field is
        left untouched. This is the escape from the 'unrepairable bead' trap: a feature
        the Ready gate rejects for a missing `spec` / `acceptance_criteria` /
        `files_to_modify` can be fixed IN PLACE and re-marked ready, instead of being
        cancelled and recreated from scratch. ``title`` renames the feature (`br
        update --title`); a whitespace-only value collapses to empty → untouched (the
        difficulty convention — a bead can never carry a blank title). ``depends_on``
        ADDS blocking edges and ``foundation=True`` adds the foundation label
        (None/False = untouched) — the repair half of create's success-with-warning
        contract. ``source_issue`` (a full GitHub issue URL or ``owner/repo#N``)
        sets/replaces the originating-issue record the PR opener stamps as
        ``Fixes #N`` (#97). ``priority`` changes the scheduling rank in place
        when supplied; None leaves the current priority untouched. ``waits_for``
        REPLACES the card's publish gates (a list or comma-separated text; an empty list
        clears them); None leaves them untouched. ``waits_on_decisions`` likewise replaces
        decision IDs; "none" clears them. Only host records with state answered pass Ready.
        ``project`` RE-HOMES the card to another
        entry of the board's `projects:` map (#454) — only while nothing is bound to the old
        repo yet (see ``_rehome_refusal``); None or blank leaves it untouched.
        ``coder_timeout_s`` (#753) sets/replaces the card's own coder time budget in
        seconds; None or blank leaves it untouched, and a non-positive or non-numeric value
        is refused before anything is written."""
        card_timeout = validate_coder_timeout(coder_timeout_s)
        f = self._require(fid)
        rehome: tuple[str, str] | None = None
        if project is not None and str(project).strip():
            target = normalize_project(project)
            current = str(f.get("project") or "")
            if target != current:
                refusal = self._rehome_refusal(f, target, files_to_modify)
                if refusal:
                    raise BoardError(f"can't move feature {fid!r} to project {target!r}: {refusal}")
                rehome = (current, target)
        new_waits = _normalize_waits(waits_for) if waits_for is not None else None
        new_decisions = _normalize_decisions(waits_on_decisions) if waits_on_decisions is not None else None
        if files_to_modify is not None:
            _refuse_structured_paths(files_to_modify)
        args = ["update", fid]
        # Free-text VALUES ride in `--flag=value` form so a value STARTING WITH '-' (a
        # markdown bullet, a leading-dash path) can't be mis-parsed as a CLI option and
        # fail the update (#85) — the same hardening as create_feature's enrichment. Labels
        # never start with '-', so `--add/remove-label` stay in the plain form below.
        if title is not None and title.strip():
            args += [f"--title={title.strip()}"]
        if spec is not None:
            args += [f"--description={spec}"]
        if acceptance_criteria is not None:
            args += [f"--acceptance-criteria={acceptance_criteria}"]
        if design is not None:
            args += [f"--design={design}"]
        if priority is not None:
            args += ["-p", str(validate_priority(priority))]
        # The requirement ledger (#113) is decomposed from the ACs once, at mark_ready. An AC
        # edit used to leave the OLD items in place, so the coder was steered by criteria the
        # PM had removed (bd-83sh kept "PR body carries Fixes #3760" after the closing edge
        # moved to another card). Re-decompose when the ACs change and nothing has been
        # disposed yet; a ledger with recorded done/declined items is left alone — that
        # progress is not ours to wipe.
        new_ledger = None
        if acceptance_criteria is not None and f.get("requirements"):
            old_items = f.get("requirements") or []
            untouched = all(str(i.get("status", "open")).strip().lower() == "open" for i in old_items)
            if untouched and str(acceptance_criteria).strip() != str(f.get("acceptance_criteria") or "").strip():
                new_ledger = _decompose_ac(acceptance_criteria)
        # "none" / "clear" / "-" CLEARS the source issue (the `waits_for` convention): a
        # split whose closing edge moves to a later slice must be able to drop it here, or
        # two slices would both say "Fixes #N" and the first merge closes the issue early.
        clear_source = isinstance(source_issue, str) and source_issue.strip().lower() in ("none", "clear", "-")
        set_source = (source_issue is not None and str(source_issue).strip()) or clear_source
        if (
            files_to_modify is not None
            or set_source
            or new_waits is not None
            or new_ledger is not None
            or new_decisions is not None
        ):
            # files_to_modify + source_issue + the requirement ledger SHARE the bead
            # `notes` field (labels can't carry the source's `/`/`#`, #101; the
            # ledger rides the same structured lines, #113), and `br update --notes`
            # replaces the whole field — so rewrite it with every untouched part
            # carried forward from the current projection: a files-only update
            # must never drop the source-issue line or the ledger, nor any other
            # combination. An invalid source_issue raises the named error BEFORE
            # `br update` runs, so it never half-applies a mixed update;
            # whitespace-only = no-op (the difficulty convention).
            files = (
                [str(p).strip() for p in files_to_modify if str(p).strip()]
                if files_to_modify is not None
                else f.get("files_to_modify") or []
            )
            if clear_source:
                src = ""
            else:
                src = normalize_source_issue(source_issue) if set_source else str(f.get("source_issue") or "")
            waits = new_waits if new_waits is not None else list(f.get("waits_for") or [])
            ledger = new_ledger if new_ledger is not None else (f.get("requirements") or [])
            # `br update --notes` replaces the WHOLE field, so carry the originating chat
            # (ADR 0131 P2b-3) forward — a files/source/ledger edit must never drop it.
            notes = _render_notes(
                files,
                src,
                ledger,
                waits,
                f.get("origin_session") or "",
                waits_on_decisions=new_decisions if new_decisions is not None else f.get("waits_on_decisions") or (),
                **_merge_hold_notes_kw(f),
            )
            args += [f"--notes={notes}"]
        if difficulty is not None:
            # difficulty rides as a single `diff:` label — replace any stale one (the
            # same single-label-replaced pattern record_gens_spent uses for `gens:`).
            # Normalize first; a whitespace-only value collapses to empty → leave the
            # existing label untouched (clear nothing, add nothing) rather than stamping a
            # malformed `diff:` that would corrupt the escalation ladder's tier selection.
            diff = difficulty.strip().lower()
            if diff:
                args += replace_prefixed_label_args(f.get("labels"), "diff:", f"diff:{diff}")
        if card_timeout is not None:
            # The single `coder-timeout:` label, replaced (#753) — the `diff:` pattern.
            args += replace_prefixed_label_args(
                f.get("labels"), LABEL_CODER_TIMEOUT_PREFIX, f"{LABEL_CODER_TIMEOUT_PREFIX}{card_timeout}"
            )
        if foundation:
            # Complete the create-repair contract: a foundation flag dropped by a failed
            # create can be restored here (QA panel on #88, round 4 — same undeliverable-
            # promise class as depends_on). None/False = leave the label untouched.
            args += ["--add-label", LABEL_FOUNDATION]
        if rehome is not None:
            # The single `project:` label, replaced (#454) — the same label create stamps.
            args += replace_prefixed_label_args(f.get("labels"), LABEL_PROJECT_PREFIX, LABEL_PROJECT_PREFIX + rehome[1])
        changed = [
            name
            for name, written in (
                ("title", title is not None and bool(title.strip())),
                ("spec", spec is not None),
                ("acceptance_criteria", acceptance_criteria is not None),
                ("design", design is not None),
                ("priority", priority is not None),
                ("files_to_modify", files_to_modify is not None),
                ("source_issue", bool(set_source)),
                ("waits_for", new_waits is not None),
                ("waits_on_decisions", new_decisions is not None),
                ("difficulty", bool(difficulty and difficulty.strip())),
                ("coder_timeout_s", card_timeout is not None),
                ("foundation", bool(foundation)),
                ("project", rehome is not None),
            )
            if written
        ]
        if len(args) > 2:  # something to write beyond the bare `update <fid>`
            self._run(*args)
            note = "updated fields: " + ", ".join(changed)
            if rehome is not None:
                note += f"\nproject re-homed: {rehome[0] or '(none)'} → {rehome[1]}"

        if rehome is not None:
            # Re-read after the write (#454 review M3). The card lock keeps this store's own
            # claim out, but a claim can come from anywhere `br` is shared; if the card left
            # backlog/ready or gained an owner meanwhile, undo the label rather than leave a
            # build in the old repo labelled for the new one.
            after = self.get_feature(fid) or {}
            moved_on = after.get("board_state") not in ("backlog", "ready") or str(after.get("assignee") or "") != str(
                f.get("assignee") or ""
            )
            if moved_on:
                if rehome[0]:
                    undo = replace_prefixed_label_args(
                        after.get("labels"), LABEL_PROJECT_PREFIX, LABEL_PROJECT_PREFIX + rehome[0]
                    )
                else:
                    undo = ["--remove-label", LABEL_PROJECT_PREFIX + rehome[1]]
                self._run("update", fid, *undo)
                self.comment(fid, _actor_comment(note + "\nproject move rolled back", audit_actor))
                raise BoardError(
                    f"can't move feature {fid!r} to project {rehome[1]!r}: it was claimed while the move was "
                    f"being written (now {after.get('board_state')!r}), so its project was put back to "
                    f"{rehome[0] or '(none)'!r}; any other fields in this update were saved"
                )
        # Same partial-failure contract as create_feature (panel round 7): one bad id
        # must not abort the batch after earlier edges landed — apply what applies,
        # name what failed, and let the tool boundary surface it for another repair.
        failed_deps: list[str] = []
        for dep in depends_on or ():
            try:
                self.add_dependency(fid, dep)
            except BoardError:
                failed_deps.append(dep)
        if any(dep not in failed_deps for dep in depends_on or ()):
            changed.append("depends_on")
        if changed:
            note = "updated fields: " + ", ".join(changed)
            if rehome is not None:
                note += f"\nproject re-homed: {rehome[0] or '(none)'} → {rehome[1]}"
            try:
                self.comment(fid, _actor_comment(note, audit_actor))
            except BoardError:
                log.warning("[project_board] %s updated but the audit comment failed", fid, exc_info=True)
        f = self.get_feature(fid)
        if failed_deps and f is not None:
            f["enrichment_failed"] = True
            f["missing_fields"] = [f"depends_on({','.join(failed_deps)})"]
            f["warning"] = (
                f"feature {fid} was updated but these dependency edges failed: "
                f"{', '.join(failed_deps)} — repair with board_update_feature(feature_id={fid!r}, "
                f"depends_on=...)."
            )
        return f

    def _rehome_refusal(self, f: dict, target: str, files_to_modify=None) -> str:
        """Why ``f`` can't move to project ``target`` (#454), or ``""`` when it can.

        A card's project decides which repo its worktree, branch and PR live in. So a move
        is allowed only while nothing is bound to the OLD repo yet: the card is backlog or
        ready, has no PR, and has never been dispatched (no attempt, so no branch and no
        verified candidate). A ready card must also still pass the Ready gate's path check
        in the NEW repo, or it would sit ready with paths that don't exist there."""
        known = sorted(self.projects)
        if target not in self.projects:
            listed = ", ".join(repr(n) for n in known) or "(none)"
            return f"{target!r} is not a project on this board (known: {listed})"
        state = str(f.get("board_state") or "")
        if state not in ("backlog", "ready"):
            return (
                f"it is {state} — only a backlog or ready card can move, because a live or finished "
                "build is bound to its current project's repo"
            )
        if str(f.get("pr_url") or "").strip():
            return f"it already has a PR ({f['pr_url']}) in its current project's repo"
        if f.get("attempts") or str(f.get("verified_sha") or "").strip():
            return (
                "it has been dispatched before, so a branch may exist in its current project's repo — "
                "cancel it and create a new card in the target project instead"
            )
        # A crash can dispatch a card without recording the attempt (#454 review m2), so the
        # labels are not the whole story: its branch or worktree in the old repo is.
        leftover = _feature_branches(self._repo_for(f), str(f.get("id") or ""))
        if leftover:
            return (
                f"a branch for it already exists in its current project's repo ({', '.join(leftover[:3])}) — "
                "a build started there; cancel it and create a new card in the target project instead"
            )
        if state == "ready":
            files = (
                [str(p).strip() for p in files_to_modify if str(p).strip()]
                if files_to_modify is not None
                else list(f.get("files_to_modify") or [])
            )
            repo = str((self.projects.get(target) or {}).get("repo") or "").strip() or self.repo
            # #702: against the TARGET project's base branch, as the Ready gate does there.
            base = self._base_branch_for({**f, "project": target})
            phantom = [p for p in files if "(new)" not in p.lower() and not _path_on_base(repo, base, p)]
            # #537: a path absent from the target checkout may exist on a depends_on card's
            # open-PR branch there, same as the Ready gate — accept those so a stacked card
            # isn't blocked from rehoming. Gated on depends_on so the common no-dep move pays
            # no board read.
            if phantom and f.get("depends_on"):
                dep_rows = {r["id"]: r for r in self.list_features() if r.get("id")}
                phantom, _ = self._accept_stacked_paths(f, repo, phantom, dep_rows)
            if phantom:
                return (
                    f"it is ready, and these files_to_modify don't exist in {target!r} ({os.path.abspath(repo)}): "
                    f"{', '.join(phantom)} — fix files_to_modify in the same call, or mark them `(new)`"
                )
        return ""

    # ── the Ready gate (invariant #1) ─────────────────────────────────────────
    def _repo_for(self, f: dict) -> str:
        """The repo root a feature's files_to_modify are validated against (#90). When
        the feature carries a `project` known to this board's `projects:` map, that
        project's repo; otherwise the instance repo — so a board with no map (or a
        feature with no project) keeps its single-repo behavior. Guards the two ways an
        entry can lack a usable repo (absent, or set to a blank) by falling back."""
        name = str(f.get("project") or "").strip()
        entry = self.projects.get(name) if name else None
        return str((entry or {}).get("repo") or "").strip() or self.repo

    def _project_entry(self, f: dict) -> dict:
        """The `projects:` entry ``f`` belongs to (its `project` label, else the board's
        default project), or {} — the per-project policy the Ready gate reads."""
        name = str(f.get("project") or "").strip() or self.default_project
        entry = self.projects.get(name) if name else None
        return entry if isinstance(entry, dict) else {}

    def _base_branch_for(self, f: dict) -> str:
        """The base branch ``f``'s PR targets (#702) — the branch its worktree is cut from, so
        the one its files_to_modify must exist on. Resolved in the loop's order
        (``loop/core.py`` ``_base_branch_for``, ``api.py`` ``base_branch_for_feature``): the
        card's own project entry, else the ``base_branch`` stamped on the card, else the
        default project's, else the board's, else ``main``."""
        name = str(f.get("project") or "").strip()
        if name:
            base = str((self.projects.get(name) or {}).get("base_branch") or "").strip()
            if base:
                return base
        # A label naming no known project falls back to the default project's entry.
        entry = self._project_entry({"project": name if name in self.projects else ""})
        return (
            str(f.get("base_branch") or "").strip()
            or str(entry.get("base_branch") or "").strip()
            or str(self.base_branch or "").strip()
            or "main"
        )

    def breadth_exclude_for(self, f: dict) -> tuple[str, ...]:
        """The `breadth_exclude` globs for ``f``'s project (#455): the entry's own list,
        else the built-in ``DEFAULT_BREADTH_EXCLUDE``."""
        return parse_glob_list(self._project_entry(f).get("breadth_exclude"), DEFAULT_BREADTH_EXCLUDE)

    def hot_files_for(self, f: dict) -> tuple[str, ...]:
        """The `hot_files` globs for ``f``'s project (#458) — files nearly every card in
        that repo touches, which the board chains automatically at create. Empty by default."""
        return parse_glob_list(self._project_entry(f).get("hot_files"), ())

    def _accept_stacked_paths(
        self, f: dict, repo: str, phantom: list[str], dep_rows: dict
    ) -> tuple[list[str], list[dict]]:
        """Stacked-card relief for the phantom-path check (#537). A ``files_to_modify`` path
        missing from ``repo``'s base checkout may already exist on a ``depends_on`` card's
        OPEN-PR branch — e.g. bd-8ac depends on bd-0d4, and bd-0d4's open PR #56 creates the
        files bd-8ac edits. Such a path is real, not a typo, so accept it and advise which
        card's branch carries it instead of forcing the author to mislabel it ``(new)``.
        Returns ``(still_phantom, advisories)``.

        Only ``depends_on`` cards with an open ``pr_url`` or an existing ``feat/<id>`` branch
        are consulted. ``_paths_on_dep_branch`` makes at most ONE bounded fetch per dependency
        (never one per path) and a git failure counts as "not found" — the path stays phantom
        and nothing raises — so a stacked card that can't be confirmed gets the normal
        phantom-path refusal. See ``_paths_on_dep_branch`` for which ref is read and why.

        DECLARED OUTPUT (#702). A dependency that has not been built yet has no branch to
        read, but its own ``files_to_modify`` says what it will create. So a path still
        phantom after the branch read is accepted when an OPEN, unblocked dependency declares
        that same path ``(new)`` — the whole chain can be queued at once, and the dependent
        names the real path instead of mislabelling it ``(new)``. What a dependency's state
        grants:

        - ``cancelled``: NOTHING — neither its branch (which may outlive the card) nor its
          declarations. Its work will never land.
        - ``blocked``: its branch as above, but not its declarations — nothing says the
          declared file is still coming.
        - ``done``: its branch as above, but not its declarations — once merged the path must
          resolve on the base branch (``_path_on_base``).
        - any other state: its branch, then its ``(new)`` declarations.

        A dependency the listing does not carry (an archived terminal card) is read once by
        id, so an archived CANCELLED card grants nothing either. No fetch is added: the
        declaration check reads the board rows only."""
        remaining = list(phantom)
        advisories: list[dict] = []
        for dep in f.get("depends_on") or []:
            if not remaining:
                break
            dep = str(dep)
            row = dep_rows.get(dep)
            if row is None:
                # Absent from the listing: an archived terminal card, or an unknown id. Read
                # it by id so a cancelled dependency can't grant its leftover branch.
                try:
                    row = self.get_feature(dep)
                except BoardError:
                    row = None
            state = str((row or {}).get("board_state") or "")
            if state == "cancelled":
                continue
            has_pr = bool(row is not None and str(row.get("pr_url") or "").strip())
            on_branch = _paths_on_dep_branch(repo, dep, remaining, has_pr=has_pr)
            if on_branch:
                paths = ", ".join(strip_new_marker(p) for p in on_branch)
                advisories.append(
                    {
                        "gate": "phantom-paths",
                        "message": (
                            f"feature {f['id']!r}: {paths} {'is' if len(on_branch) == 1 else 'are'} not "
                            f"in the base checkout but exist on {dep!r}'s open branch — accepted "
                            f"(path from {dep}'s branch)."
                        ),
                        "fix": "",
                    }
                )
                remaining = [p for p in remaining if p not in on_branch]
            if not remaining or row is None or state in _TERMINAL_STATES or state == "blocked" or row.get("blocked"):
                continue
            declared = {
                strip_new_marker(p)
                for p in row.get("files_to_modify") or []
                if "(new)" in str(p).lower() and strip_new_marker(p)
            }
            will_exist = [p for p in remaining if strip_new_marker(p) in declared]
            if not will_exist:
                continue
            paths = ", ".join(strip_new_marker(p) for p in will_exist)
            advisories.append(
                {
                    "gate": "phantom-paths",
                    "message": (
                        f"feature {f['id']!r}: {paths} {'is' if len(will_exist) == 1 else 'are'} not "
                        f"in the base checkout but will be created by {dep!r}'s card "
                        "(declared (new)) — accepted."
                    ),
                    "fix": "",
                }
            )
            remaining = [p for p in remaining if p not in will_exist]
        return remaining, advisories

    def graph_summary(self, project: str, *, current: dict | None = None) -> dict | None:
        """Read-only graph advice, including archived terminal blockers.

        Overlay the just-read card rather than an older listing's copy.
        """
        rows = {r["id"]: r for r in self.list_features(include_archived=True)}
        if current is not None:
            rows[current["id"]] = current
        return _graph_summary(project, list(rows.values()))

    def _ready_findings(self, f: dict, rows: list[dict] | None = None) -> dict:
        """Every Ready-gate check from the card, board, and live host decisions, ALL
        of them, never stopping at the first (#455). Pure: it reads, it never writes.

        ``refusals`` are what ``mark_ready`` refuses on, each ``{gate, message, fix}``;
        ``advisories`` are worth knowing but refuse nothing (a depends_on edge onto a
        cancelled card). ``breadth`` shows the count the cap judged, and what
        ``breadth_exclude`` left out of it. ``unserialised`` lists every pair of open cards
        that share a file with no depends_on PATH between them (#458), and
        ``suggested_edges`` the fewest edges that serialise them: a chain per file, in
        creation order. ``rows`` is an already-read ``list_features()``; None reads it
        only when a check needs it.

        The lane check is NOT here: it depends on when you ask, not on the card, so
        ``_prepare_ready`` keeps it and ``ready_check`` reports the lane beside this."""
        fid = f["id"]
        files = [str(p) for p in f.get("files_to_modify") or [] if str(p).strip()]
        refusals: list[dict] = _decision_refusals(f)
        advisories: list[dict] = []
        out: dict = {
            "refusals": refusals,
            "advisories": advisories,
            "unserialised": [],
            "suggested_edges": [],
            "in_flight_pairs": [],
        }

        # REQUIRED fields. files_to_modify is a CODING-feature requirement: a task-type bead
        # (#217) ships a deliverable (a doc, a decision, an artifact ref), not repo edits, so
        # it goes Ready on spec + acceptance_criteria alone. It carries no files_to_modify
        # anyway, so the phantom-path / breadth / shared-file checks below (all keyed off
        # files_to_modify) are no-ops for it.
        missing = [k for k in ("spec", "acceptance_criteria") if not str(f.get(k, "")).strip()]
        if f.get("issue_type") != LABEL_TASK and not files:
            missing.append("files_to_modify")
        if missing:
            refusals.append(
                {
                    "gate": "required-fields",
                    "message": (
                        f"Ready gate: feature {fid!r} is missing {', '.join(missing)} — a feature is "
                        "Ready only with a spec, testable acceptance criteria, and the explicit files "
                        "to create/modify (a junior — or a coding agent — could pick it up and finish)."
                    ),
                    "fix": (
                        f"Fill the missing field(s) in place with board_update_feature(feature_id={fid!r}, "
                        "…) and mark it ready again — no need to cancel and recreate the bead."
                    ),
                }
            )

        # PHANTOM paths (#110): every files_to_modify path must resolve in the bound checkout
        # — a plausible-but-wrong file the card author guessed is invisible until a coder
        # burns a run chasing it. A `(new)` marker (case-insensitive, anywhere in the entry)
        # declares the file doesn't exist yet and bypasses the check. #90: the bound checkout
        # is THIS FEATURE's project repo, so a multi-repo board checks each card against its
        # own repo; a card with no project falls back to the instance repo.
        # #702: "resolves" means on the card's BASE BRANCH (origin's copy, or the local one) or
        # in the working tree — the checkout may have another branch checked out (a team
        # checkout on `main`, a project whose base is an epic branch), and the coder's
        # worktree is cut from the base, not from whatever is checked out here.
        repo = self._repo_for(f)
        base = self._base_branch_for(f)
        phantom = [p for p in files if "(new)" not in p.lower() and not _path_on_base(repo, base, p)]
        # STACKED cards (#537): a path missing from the base checkout may already exist on a
        # depends_on card's open-PR branch (bd-8ac depends on bd-0d4, whose open PR creates the
        # files bd-8ac edits). Before refusing, consult each depends_on card that has an open
        # pr_url or a feature branch and accept any such path, with an advisory naming the card.
        if phantom and f.get("depends_on"):
            if rows is None:
                rows = self.list_features()
            dep_rows = {r["id"]: r for r in rows if r.get("id")}
            phantom, stacked = self._accept_stacked_paths(f, repo, phantom, dep_rows)
            advisories.extend(stacked)
        if phantom:
            refusals.append(
                {
                    "gate": "phantom-paths",
                    "message": (
                        f"Ready gate: feature {fid!r} is missing files_to_modify paths that do not exist "
                        f"in the repo (bound root: {os.path.abspath(repo)!r}, {self._repo_source(f)}): "
                        f"{', '.join(phantom)} — correct the path, add a `(new)` marker, or fix the repo binding."
                    ),
                    "fix": (
                        "A file this card will CREATE carries the `(new)` marker after its path — e.g. "
                        f"`{strip_new_marker(phantom[0])} (new)` (a changeset is always new: "
                        "`.changeset/<slug>.md (new)`). Otherwise correct the path, or bind the card's "
                        f"project to the right checkout. board_update_feature(feature_id={fid!r}, "
                        "files_to_modify=…) replaces the whole list."
                    ),
                }
            )

        # BREADTH cap (#143): a card that names more files than its difficulty allows times
        # out before it lands — and a timeout teaches nothing (it burns the top tiers with
        # zero diff, the single worst failure mode). Refuse it so the author must SPLIT the
        # work. `architectural` carries no cap (absent from the dict), still subject to the
        # design gate below. Configurable via `max_files_by_difficulty`. Files nobody authors
        # — changesets, lockfiles, build output — are `breadth_exclude`d from the COUNT
        # (#455); they still reach the coder brief.
        diff = str(f.get("difficulty", "")).strip().lower()
        cap = self.max_files_by_difficulty.get(diff)
        counted, excluded = split_breadth(files, self.breadth_exclude_for(f))
        out["breadth"] = {"counted": len(counted), "excluded": excluded, "cap": cap, "difficulty": diff}
        if cap is not None and len(counted) > cap:
            n = len(counted)
            left_out = (
                f" ({len(excluded)} more — {', '.join(excluded)} — are excluded from the count by breadth_exclude)"
                if excluded
                else ""
            )
            refusals.append(
                {
                    "gate": "breadth",
                    "message": (
                        f"Breadth gate: feature {fid!r} is difficulty={diff!r} and names {n} "
                        f"files_to_modify{left_out}, over the cap of {cap} for a {diff} card — a card "
                        "this wide times out before it lands, and a timeout teaches nothing. SPLIT it "
                        "into cards each at or under the cap. Re-declaring it `large` raises the cap but "
                        "does not remove it (#378: a large card with a design still timed out twice), and "
                        "`large` additionally owes a design + ADR reference before it can go ready. Tune the "
                        "limit with the max_files_by_difficulty config key if this cap is wrong."
                    ),
                    "fix": (
                        f"Split it into cards of at most {cap} counted files each. If some of the "
                        f"{n} are generated or boilerplate nobody authors (build output, a lockfile, a "
                        "changeset), add their glob to the project's `breadth_exclude` instead."
                    ),
                }
            )

        # DESIGN gate (plan M6): a large/architectural feature is a decision, not just a task
        # — it may not go ready until its `design` field exists AND references the ADR that
        # records the decision. Small/medium features are untouched.
        if diff in DESIGN_GATED_DIFFICULTIES:
            design = str(f.get("design", "")).strip()
            if not design:
                refusals.append(
                    {
                        "gate": "design",
                        "message": (
                            f"Design gate: feature {fid!r} is difficulty={f.get('difficulty')!r} but has no "
                            "`design` — at this blast radius the decision must be designed first (run the "
                            "due-diligence workflow, record the decision as an ADR, and put the design + "
                            "ADR reference in the feature's design field)."
                        ),
                        "fix": f"board_update_feature(feature_id={fid!r}, design=…) citing the ADR (e.g. 'ADR 0077').",
                    }
                )
            elif not ADR_REF_RE.search(design):
                refusals.append(
                    {
                        "gate": "design",
                        "message": (
                            f"Design gate: feature {fid!r} is difficulty={f.get('difficulty')!r} and has a "
                            "design, but the design references no ADR — record the decision as an ADR and "
                            "cite it (e.g. 'ADR 0077') so the rationale outlives this feature."
                        ),
                        "fix": f"Add the ADR reference to the design: board_update_feature(feature_id={fid!r}, design=…).",
                    }
                )

        # SPEC-WIDTH advisory (#548): the breadth cap above judges a card by its file COUNT,
        # but a card can be conceptually wide while naming few files — ds-syt (protoContent#609)
        # had 4 files at medium and timed out twice at 1800s because its spec packed a
        # composition + two theme-safe portals + a focus handoff into one card. This reads the
        # width out of the SPEC itself. It is advisory, NEVER a refusal: prose heuristics are
        # too soft to block mark_ready on, so it only nudges the author toward a split. Three
        # independent signals (tunable via the SPEC_WIDTH_* constants beside MAX_FILES_BY_DIFFICULTY),
        # each reporting its measured value and threshold; the message names every one that tripped.
        # Task-type beads ship a deliverable, not an implementation, so the heuristic skips them
        # — like the file-keyed checks above. This runs BEFORE the early return below so a card
        # with no files_to_modify and no depends_on is still measured.
        if f.get("issue_type") != LABEL_TASK:
            spec = str(f.get("spec", "") or "")
            width_signals: list[str] = []
            if len(spec) > SPEC_WIDTH_MAX_CHARS:
                width_signals.append(f"spec is {len(spec)} chars (over {SPEC_WIDTH_MAX_CHARS})")
            n_criteria = len(_decompose_ac(f.get("acceptance_criteria", "")))
            if n_criteria > SPEC_WIDTH_MAX_CRITERIA:
                width_signals.append(f"{n_criteria} acceptance criteria (over {SPEC_WIDTH_MAX_CRITERIA})")
            lowered = spec.lower()
            n_joins = sum(lowered.count(j) for j in SPEC_WIDTH_JOINERS)
            if n_joins > SPEC_WIDTH_MAX_JOINS:
                width_signals.append(f"{n_joins} concern-joining phrases (over {SPEC_WIDTH_MAX_JOINS})")
            if width_signals:
                advisories.append(
                    {
                        "gate": "spec-width",
                        "message": (
                            f"feature {fid!r} looks wide: {'; '.join(width_signals)} — a conceptually "
                            "wide card times out before it lands even when it names few files, the same "
                            "failure the breadth cap guards against by file count."
                        ),
                        "fix": "consider splitting into cards that each deliver one concern",
                    }
                )

        if not files and not f.get("depends_on"):
            return out
        if rows is None:
            rows = self.list_features()
        by_id = {r["id"]: r for r in rows if r.get("id")}
        by_id[fid] = f  # the card as just read — fresher than the listing's copy

        # DEPENDENCY sanity (advisory): an edge onto a CANCELLED card released the moment it
        # was cancelled, without its work ever landing — almost always an edge the author
        # forgot to re-point when the card was split or retired.
        for dep in f.get("depends_on") or []:
            row = by_id.get(dep)
            if row is not None and row.get("board_state") == "cancelled":
                advisories.append(
                    {
                        "gate": "dependency",
                        "message": (
                            f"feature {fid!r} depends on {dep!r}, which is CANCELLED — that edge released "
                            "without its work landing, so it orders nothing."
                        ),
                        "fix": (
                            f"Re-point it onto the card(s) that replaced {dep!r}: "
                            f"board_update_feature(feature_id={fid!r}, depends_on=…)."
                        ),
                    }
                )

        # DEPENDENCY no-shared-file (#778, advisory): an edge between two OPEN cards that
        # modify no file in common is almost never a real build-on — a 12-card batch boarded
        # as one chain had four cards waiting on work they shared no file with, and every
        # create returned ready_check ok. The shared-file gate reports the opposite case (an
        # overlap with NO edge); this nudges the author to drop an edge the files don't force,
        # so independent cards can run in parallel. Advisory only — never a refusal, never
        # changes `ok`. Skipped when the blocker is terminal (the cancelled case keeps its own
        # advisory above) or either card names no files (a task), and silent when the files
        # overlap. `(new)` markers are stripped the same way the shared-file check normalises,
        # so `a.py (new)` and `a.py` count as the same file.
        if f.get("board_state") not in _TERMINAL_STATES:
            for dep in f.get("depends_on") or []:
                row = by_id.get(dep)
                if row is None or row.get("board_state") in _TERMINAL_STATES:
                    continue
                if not _files_are_disjoint(f, row):
                    continue
                advisories.append(
                    {
                        "gate": "dependency-no-shared-file",
                        "message": f"feature {fid!r} depends on {dep!r}, but they share no file in files_to_modify",
                        "fix": (
                            f"keep this edge only if {fid} builds on code {dep} adds, and say which on the "
                            f"card; otherwise remove it with board_remove_dependency(feature_id={fid!r}, "
                            f"depends_on={dep!r})."
                        ),
                    }
                )

        # SHARED-FILE overlap (#143, #458): two open cards naming the same file must be
        # SERIALISED — a depends_on PATH between them, in either direction, over the board's
        # open cards (the transitive closure: a chain A <- B <- C orders A and C too).
        # Otherwise the loop can claim one while the other sits unmerged and the second builds
        # on a base about to move under it. Terminal cards no longer contend for the file and
        # no longer hold an edge, so a path through one does not count. #197: paths only
        # collide INSIDE a project — every repo carries PROTO.md/CLAUDE.md, so a bare-path
        # comparison across projects would deadlock any two doc-touching cards.
        if not files:
            return out
        my_project = str(f.get("project") or "")
        open_ids = {i for i, r in by_id.items() if r.get("board_state") not in _TERMINAL_STATES or i == fid}
        graph = {i: {d for d in (by_id[i].get("depends_on") or []) if d in open_ids} for i in open_ids}
        closure: dict[str, set[str]] = {}

        def reach(start: str) -> set[str]:
            if start not in closure:
                seen: set[str] = set()
                stack = list(graph.get(start, ()))
                while stack:
                    n = stack.pop()
                    if n not in seen:
                        seen.add(n)
                        stack.extend(graph.get(n, ()))
                closure[start] = seen
            return closure[start]

        def serialised(a: str, b: str) -> bool:
            return b in reach(a) or a in reach(b)

        def files_of(row: dict) -> dict[str, str]:
            return {strip_new_marker(p): str(p) for p in row.get("files_to_modify") or [] if str(p).strip()}

        mine = files_of(f)
        holders: dict[str, list[str]] = {}  # file → every open same-project card naming it
        for i in open_ids:
            row = by_id[i]
            if str(row.get("project") or "") != my_project or row.get("issue_type") == LABEL_TASK:
                continue
            for path in files_of(row):
                if path in mine:
                    holders.setdefault(path, []).append(i)
        conflicts: dict[str, list[str]] = {}  # other card → the shared files (as this card names them)
        for path, ids in holders.items():
            for other in ids:
                if other != fid and not serialised(fid, other):
                    conflicts.setdefault(other, []).append(mine[path])
        if not conflicts:
            return out

        # Every unserialised pair on the contended files — this card's AND its neighbours',
        # reported at once so one round of edits clears them all.
        hot_paths = sorted({strip_new_marker(p) for ps in conflicts.values() for p in ps})
        group = sorted({i for p in hot_paths for i in holders[p]})
        pairs = []
        for p in hot_paths:
            ids = sorted(holders[p])
            for x in range(len(ids)):
                for y in range(x + 1, len(ids)):
                    if not serialised(ids[x], ids[y]):
                        pairs.append({"cards": [ids[x], ids[y]], "file": p})
        out["unserialised"] = pairs

        # The minimal fix: ONE order over the whole group — consistent with every existing
        # path (a card after everything it already depends on); among the cards free to go
        # next, the one FURTHEST ALONG first (in review, then building, then ready, then
        # backlog), creation order after that — then per file, chain its holders in that
        # order, adding only the edges not already implied. Every suggested edge points
        # backwards in one global order, so the suggestion can never close a cycle, and each
        # added edge is folded into the closure before the next pair is judged.
        #
        # Progress comes first because an edge is only safe on a card that hasn't started: a
        # card in progress or in review told to wait on a backlog card could never close
        # (`br close` refuses while a blocker is open) — stuck in review with its PR merged.
        # So no suggestion ever makes a card past `ready` the dependent. Two in-flight cards
        # on one file can't be ordered by an edge at all; they are reported instead.
        def in_flight(i: str) -> bool:
            row = by_id[i]
            return row.get("board_state") in ("in_progress", "in_review") or row.get("bead_status") == "in_progress"

        def placement(i: str) -> tuple[int, str, str]:
            state = by_id[i].get("board_state")
            progress = 0 if state == "in_review" else 1 if in_flight(i) else 2 if state == "ready" else 3
            return (progress, str(by_id[i].get("created_at") or ""), i)

        order: list[str] = []
        remaining = set(group)
        while remaining:
            free = [i for i in remaining if not (reach(i) & (remaining - {i}))]
            nxt = min(free or remaining, key=placement)
            order.append(nxt)
            remaining.discard(nxt)
        rank = {i: n for n, i in enumerate(order)}
        edges: dict[tuple[str, str], list[str]] = {}
        stuck: dict[tuple[str, str], list[str]] = {}  # two in-flight cards: no edge can order them
        for p in hot_paths:
            chain = sorted(holders[p], key=rank.__getitem__)
            after = [chain[0]]  # what the next card must be ordered after
            for cur in chain[1:]:
                for prev in after:
                    if serialised(prev, cur):
                        if (cur, prev) in edges:
                            edges[(cur, prev)].append(p)
                    elif in_flight(cur):
                        stuck.setdefault((prev, cur), []).append(p)
                    else:
                        edges.setdefault((cur, prev), []).append(p)
                        graph.setdefault(cur, set()).add(prev)
                        closure.clear()
                after = [cur] if all(serialised(x, cur) for x in after) else [*after, cur]
        out["in_flight_pairs"] = [{"cards": [a, b], "files": fs} for (a, b), fs in stuck.items()]
        out["suggested_edges"] = [{"feature_id": c, "depends_on": d, "files": fs} for (c, d), fs in edges.items()]

        detail = "; ".join(f"{oid} (shares {', '.join(ps)})" for oid, ps in sorted(conflicts.items()))
        others = [pr for pr in pairs if fid not in pr["cards"]]
        also = (
            " Also unserialised on the same files: "
            + "; ".join(f"{a} / {b} ({pr['file']})" for pr in others for a, b in [pr["cards"]])
            + "."
            if others
            else ""
        )
        chains = "; ".join(
            f"`{p}`: " + " <- ".join(sorted(holders[p], key=rank.__getitem__)) for p in hot_paths if len(holders[p]) > 1
        )
        adds = "; ".join(
            f"board_update_feature(feature_id={e['feature_id']!r}, depends_on={e['depends_on']!r})"
            for e in out["suggested_edges"]
        )
        if stuck:
            adds += (
                ". Already building together, so no edge can order them now — let one merge first "
                "(or block one): " + "; ".join(f"{a} / {b} ({', '.join(fs)})" for (a, b), fs in stuck.items())
            )
        refusals.append(
            {
                "gate": "shared-file",
                "message": (
                    f"Shared-file gate: feature {fid!r} names files_to_modify already claimed by "
                    f"non-terminal card(s) with no depends_on path between them: {detail}. Two cards "
                    "editing the same file without a dependency path build off a stale base and "
                    "collide — add a depends_on edge (board_update_feature(feature_id="
                    f"{fid!r}, depends_on=[…])) so one waits for the other to merge, or split the file "
                    f"work so they don't overlap.{also}"
                ),
                "fix": (
                    f"Chain them, furthest-along first — a path serialises every pair on it, so a chain of N "
                    f"cards needs N-1 edges, not one per pair: {chains}. Add: {adds}."
                ),
            }
        )
        return out

    def ready_check(self, fid: str) -> dict:
        """What ``mark_ready`` would say about ``fid`` right now, WITHOUT changing anything
        (#455): ``ok``, every refusal with its fix, the advisories, the breadth count, and
        any unserialised shared-file pairs with the edges that would serialise them. A card
        outside backlog/ready is reported too; ``note`` says it isn't promotable from there."""
        f = self._require(fid)
        res = self._ready_findings(f)
        res.update(id=fid, state=f["board_state"], ok=not res["refusals"])
        if f["board_state"] not in ("backlog", "ready"):
            res["note"] = f"{fid} is {f['board_state']!r}; mark_ready only promotes a backlog card."
        return res

    def _repo_source(self, f: dict) -> str:
        """Where ``_repo_for(f)`` took the root from, as the config key to change (#454).
        A multi-project board's root comes from ``project_board.projects.<name>.repo``;
        naming the flat ``project_board.repo`` there sent an operator to the wrong key —
        on a board where that flat key pointed at a DIFFERENT clone of the same repo."""
        from .projects import orphan_note, repo_config_key

        name = str(f.get("project") or "").strip()
        key = repo_config_key(name, self.projects) if name else "project_board.repo"
        if key == "project_board.repo" and name and name not in self.projects:
            return f"set via {key}, because {orphan_note(name, self.projects)}"
        return f"set via {key}"

    @staticmethod
    def _require_pullable_type(issue_type: str) -> None:
        if issue_type not in PULLABLE_ISSUE_TYPES:
            raise BoardError(
                f"issue_type {issue_type!r} is never claimed by the board; "
                f"use one of: {', '.join(PULLABLE_ISSUE_TYPES)}"
            )

    def _prepare_ready(self, fid: str) -> None:
        """Enforce the Ready gate and materialize the requirement ledger for ``fid``
        WITHOUT flipping the ``ready`` label — the prep half of ``mark_ready``, split
        out so a batch promotion can validate + prep every item first and then flip the
        whole batch's ``ready`` label in ONE ``br update`` (#111): the puller must never
        observe a partially-promoted batch (some items ready, some not). Raises
        BoardError if the gate rejects the feature — naming EVERY failed check at once
        (#455), so one round of fixes clears the card instead of one per refusal."""
        f = self._require(fid)
        self._require_pullable_type(f.get("issue_type", "feature"))
        if f["board_state"] not in ("backlog", "ready"):
            raise BoardError(f"can't mark ready from {f['board_state']!r}")
        refusals = self._ready_findings(f)["refusals"]
        if len(refusals) == 1:
            raise BoardError(f"{refusals[0]['message']} Fix: {refusals[0]['fix']}")
        if refusals:
            raise BoardError(
                f"Ready gate: feature {fid!r} fails {len(refusals)} checks (all listed, fix them in one pass):\n"
                + "\n".join(f"{n}. {r['message']} Fix: {r['fix']}" for n, r in enumerate(refusals, 1))
            )
        # Requirement ledger (#113): decompose the acceptance-criteria prose into
        # tracked items HERE — the same seam as the gates above (the PM authors prose;
        # the coder sees items). Only when the bead carries no ledger yet: a re-mark
        # (requeue → ready → mark_ready) must never wipe recorded dispositions back
        # to `open`. Stored in `notes` beside files_to_modify/source-issue.
        if not f.get("requirements"):
            items = _decompose_ac(f.get("acceptance_criteria", ""))
            if items:
                self._run(
                    "update",
                    fid,
                    "--notes="
                    + _render_notes(
                        f.get("files_to_modify"),
                        str(f.get("source_issue") or ""),
                        items,
                        f.get("waits_for") or (),
                        f.get("origin_session") or "",
                        waits_on_decisions=f.get("waits_on_decisions") or (),
                        **_merge_hold_notes_kw(f),
                    ),
                )

    # Label marking a card whose repeated timeouts already asked for a decomposition
    # (#378) — so the ask happens ONCE per card, never on every subsequent timeout.
    LABEL_DECOMPOSE_ASKED = "decompose-asked"

    def request_decomposition(self, fid: str, *, timeouts: int, learned: str = "") -> dict | None:
        """Ask the board's own agent to split an oversized card (#378).

        A repeated ``CoderTimeout`` is the one failure class that teaches the next attempt
        nothing: there is no diff and no CI output, so a retry receives a near-identical
        prompt and spends the clock the same way. Escalating the model tier does not help
        either — the card was never model-limited, it was too wide.

        Rather than decompose inline (the ``decompose`` subagent is a pure proposer driven
        by a skill, and an LLM call inside the drive loop can itself time out), file a
        TASK assigned to the board's own agent. The existing self-dispatch path (#311)
        picks it up once it is ``ready``, the agent decomposes with the board tools it
        already has, and the Ready gate enforces that the slices are actually well-formed —
        which is the part an unattended splitter gets wrong.

        The task is filed in ``backlog``, where the puller cannot see it, and the CALLER
        releases it with ``mark_ready``. That split is deliberate: the loop parks the card
        between the two, so the park can name the task and the agent — whose job ends in
        cancelling this card — can never find it still in flight.

        Its steps are ordered so each one passes the gates the next depends on: slices in
        backlog first (the card still claims its files, so a READY slice naming one is
        refused by the shared-file gate), dependents re-pointed onto the slices next
        (cancelling the card drops its edges, releasing every dependent at once), then the
        cancel, and only then the slices marked ready.

        Idempotent on the task itself, not only on the ``decompose-asked`` label: a label
        write lost after the create must not file a duplicate at the next park. Returns
        the task still open for this card — new, or filed earlier and not yet closed — or
        None when its split was already requested and has closed, or the card is itself a
        decomposition task (never recurse). Never raises: failing to ask must not change
        how the timeout itself is handled."""
        try:
            f = self.get_feature(fid)
            if not f or f.get("issue_type") == LABEL_TASK:
                return None
            labels = list(f.get("labels") or [])
            rows = self.list_features()
            filed = [
                t
                for t in rows
                if t.get("issue_type") == LABEL_TASK and str(t.get("title") or "").startswith(f"Decompose {fid} ")
            ]
            if filed:
                if self.LABEL_DECOMPOSE_ASKED not in labels:  # heal a label write the create outlived
                    self._run("update", fid, "--add-label", self.LABEL_DECOMPOSE_ASKED)
                return next((t for t in filed if t.get("board_state") not in _TERMINAL_STATES), None)
            if self.LABEL_DECOMPOSE_ASKED in labels:
                return None  # asked before; that task is archived or gone
            files = list(f.get("files_to_modify") or [])
            dependents = sorted(
                d["id"]
                for d in rows
                if fid in (d.get("depends_on") or []) and d.get("board_state") not in _TERMINAL_STATES
            )
            spec = (
                f"Card {fid} ({f.get('title') or 'untitled'}) has timed out {timeouts}x under the "
                f"coder and is too wide to build in one dispatch. The loop has PARKED it (blocked): "
                f"split it into slices and retire it.\n\n"
                f"A timeout is not a capability failure — it carries no diff and no CI output, so "
                f"retrying or escalating the tier spends the clock again on a card that was never "
                f"model-limited. It is a SIZE signal.\n\n"
                f"ORIGINAL SPEC\n{f.get('spec') or '(none)'}\n\n"
                f"ORIGINAL ACCEPTANCE CRITERIA\n{f.get('acceptance_criteria') or '(none)'}\n\n"
                f"ORIGINAL files_to_modify ({len(files)})\n"
                + ("\n".join(f"- {p}" for p in files) or "- (none)")
                + (
                    "\n\nWHAT THE FAILED ATTEMPT(S) LEARNED\n"
                    + learned[:4000]
                    + "\nPut the part the attempt was stuck on into its own slice."
                    if learned
                    else ""
                )
                + f"\n\nCARDS THAT DEPEND ON {fid}\n"
                + ("\n".join(f"- {d}" for d in dependents) or "- (none)")
                + "\n\nDO IT IN THIS ORDER — each step is what lets the next one pass the board's gates:\n\n"
                "1. Create the slices with `board_create_feature` and LEAVE THEM IN BACKLOG. "
                f"{fid} still claims its files until it is cancelled, so the shared-file gate "
                "refuses a slice marked ready while it names one of them.\n"
                "   - Each slice sits at or under the breadth cap for its difficulty, and is "
                "independently buildable and gate-passing on its own — not a fragment that only "
                "compiles once its siblings land.\n"
                "   - A file that does not exist YET is marked `(new)`, or the Ready gate refuses "
                "it as a phantom path.\n"
                "   - Slices editing the SAME file must be serialised by a depends_on PATH, in either "
                "direction: chain them (B depends on A, C on B) and every pair on the chain counts, "
                "A/C included. `board_create_feature` reports any pair still unserialised, with the "
                "edges to add.\n"
                "   - Order them so the first slice is independently useful and the rest gate behind it.\n"
                f"2. Re-point every card that depends on {fid} (listed above; check again, the list "
                "may have grown) onto the slice or slices that deliver what it needs: "
                "`board_update_feature(feature_id=<dependent>, depends_on=[<slice ids>])`. Cancelling "
                f"{fid} drops its edges, so a dependent you skip is released before anything it "
                "needs has landed.\n"
                f"3. Cancel {fid} with `board_cancel_feature`, naming the slice ids in the reason.\n"
                "4. Mark every slice ready with `board_mark_ready`. The first becomes buildable; the "
                "rest wait behind their depends_on edges."
            )
            criteria = (
                f"- {fid} is cancelled with a reason naming the slices that replace it.\n"
                f"- Every card that depended on {fid} now depends on the slice(s) it needs.\n"
                "- Every slice is `ready` (or dag_blocked behind a sibling), so no slice needs a "
                "second pass to become buildable.\n"
                "- Together the slices cover the original acceptance criteria, with nothing dropped.\n"
                "- No slice exceeds the breadth cap for its declared difficulty."
            )
            task = self.create_feature(
                title=f"Decompose {fid} — timed out {timeouts}x, too wide to build",
                spec=spec,
                acceptance_criteria=criteria,
                issue_type=LABEL_TASK,
                assignee="agent",
                priority=1,
                project=str(f.get("project") or ""),
                source_issue=str(f.get("source_issue") or ""),
            )
            self._run("update", fid, "--add-label", self.LABEL_DECOMPOSE_ASKED)
            self.comment(fid, f"decompose requested after {timeouts} timeouts → {(task or {}).get('id', '?')}")
            return task
        except Exception:  # noqa: BLE001 — the ask is best-effort; the park still happens
            log.warning("[project_board] %s decompose request failed (ignored)", fid, exc_info=True)
            return None

    def mark_ready(self, fid: str, *, audit_actor: str = "board-loop") -> dict:
        """Promote a single feature to `ready` (backlog → ready): enforce the gate,
        materialize the requirement ledger, then flip the `ready` label."""
        self._prepare_ready(fid)
        self._run("update", fid, "--add-label", LABEL_READY, "--remove-label", LABEL_DESIGNING)
        self.comment(fid, _actor_comment("marked ready", audit_actor))
        return self.get_feature(fid)

    def mark_designing(
        self, fid: str, note: str = "", *, waits_on_decisions=None, audit_actor: str = "board-loop"
    ) -> dict:
        """Park a pre-ready feature in the DESIGNING state (label) while its design/
        due-diligence is worked out — the optional waiting room in front of the M6
        design gate. Optional ``waits_on_decisions`` replaces the named decision waits;
        omitted leaves them untouched. `mark_ready` enforces their answered state."""
        f = self._require(fid)
        if f["board_state"] not in ("backlog", "ready"):
            raise BoardError(f"can't mark designing from {f['board_state']!r}")
        args = ["update", fid, "--add-label", LABEL_DESIGNING, "--remove-label", LABEL_READY]
        if waits_on_decisions is not None:
            ids = _normalize_decisions(waits_on_decisions)
            args.append(
                "--notes="
                + _render_notes(
                    f.get("files_to_modify"),
                    f.get("source_issue") or "",
                    f.get("requirements") or (),
                    f.get("waits_for") or (),
                    f.get("origin_session") or "",
                    waits_on_decisions=ids,
                    **_merge_hold_notes_kw(f),
                )
            )
        self._run(*args)
        self.comment(fid, _actor_comment(f"designing: {note}" if note else "designing", audit_actor))
        return self.get_feature(fid)

    # ── the puller (Ready → In Progress) ──────────────────────────────────────
    def claim_next_ready(self, assignee: str = "") -> dict | None:
        """Atomically pull the top-priority unblocked, board-`ready` **feature or
        task** (PULLABLE_ISSUE_TYPES, #217) → `in_progress`. Returns None if nothing
        is ready. (`br ready` is priority-ordered; we filter the type in Python to
        dodge the --type+--label quirk.)"""
        # `--limit 0` = unlimited: `br ready` defaults `--limit 20`, and we filter to
        # feature/task (+ non-blocked) in Python AFTER, so a capped queue could hide the
        # only claimable bead behind 20 epics/blocked rows (the exhaustiveness invariant).
        ready = self._run("ready", "--label", LABEL_READY, "--limit", "0", want_json=True) or []
        feats = [
            b
            for b in ready
            if b.get("issue_type") in PULLABLE_ISSUE_TYPES and LABEL_BLOCKED not in (b.get("labels") or [])
        ]
        if not feats:
            return None
        fid = feats[0]["id"]
        # --claim is atomic: assignee=actor + status=in_progress. Drop the `ready`
        # label so it projects as in_progress, not ready.
        self._run("update", fid, "--claim", "--remove-label", LABEL_READY)
        if assignee:
            self._run("update", fid, "--assignee", assignee)
        return self.get_feature(fid)

    @_task_edge  # serializes against a re-home of the same card (#454 review M3)
    def claim(self, fid: str, assignee: str = "") -> dict | None:
        """Atomically claim a SPECIFIC ready feature → `in_progress` (vs
        ``claim_next_ready``, which takes the top of the queue). The loop uses this to
        skip a candidate whose files overlap an in-flight build. Returns the feature,
        or None if it's no longer claimable (changed state, or lost the claim race)."""
        f = self.get_feature(fid)
        if f is None or f["board_state"] != "ready":
            return None
        try:
            self._run("update", fid, "--claim", "--remove-label", LABEL_READY)
        except BoardTimeout:
            # A stall is not a lost race (#404): the claim may even have landed, and the
            # store is likely wedged. Folding it into None read as `claim-race`, which the
            # scan counts toward the livelock bound — five stalled ticks terminal-blocked
            # a healthy card, with a log blaming an assignee.
            raise
        except BoardError as exc:
            # `br --claim` rejects an already-assigned bead. This was a SILENT skip (the
            # loop never claims + logs nothing — a nasty trap); log it so it's visible.
            log.info(
                "[project_board] %s not claimable (likely already assigned — "
                'clear with `br update %s --assignee ""`): %s',
                fid,
                fid,
                exc,
            )
            return None
        if assignee:
            self._run("update", fid, "--assignee", assignee)
        return self.get_feature(fid)

    def claim_task(self, fid: str, assignee: str = "", *, expected_assignee: str | None = None) -> dict | None:
        """Conditionally claim a ready task, preserving stored ownership.

        Legacy callers supply their candidate's owner as ``assignee``. Execution
        routing supplies the resolved destination there and the candidate's stored
        owner in ``expected_assignee`` (including empty for unassigned tasks).
        Check that snapshot before claiming AS its owner; only an unassigned task
        acquires the resolved destination as owner. Never adopt a newly read owner:
        it may represent a concurrent reassignment away from this dispatch.

        The write remains br's atomic ``--claim``, protecting against reassignment
        after the read too. As with the shared actor feature claim, br's ownership
        check cannot distinguish simultaneous claims by the same owner (#356).
        """
        f = self.get_feature(fid)
        if f is None or f["board_state"] != "ready":
            return None
        owner = str(f.get("assignee") or "").strip()
        if expected_assignee is not None and owner != expected_assignee.strip():
            log.info("[project_board] %s task owner changed before claim; leaving it for a fresh routing pass", fid)
            return None
        target = str(assignee or "").strip() or owner or self.actor
        if expected_assignee is not None:
            target = owner or target
        try:
            self._run("update", fid, "--claim", "--remove-label", LABEL_READY, actor=target)
        except BoardTimeout:
            raise  # a stall, not a lost race — see `claim` (#404)
        except BoardError as exc:
            if expected_assignee is not None and "already assigned" in str(exc).lower():
                current = self.get_feature(fid)
                if (
                    current
                    and current["board_state"] == "ready"
                    and str(current.get("assignee") or "").strip() == owner
                ):
                    raise TaskClaimOwnershipError(
                        f"Task {fid} cannot start: ownership claim rejected (owner={owner!r}, "
                        f"claim actor={target!r}, destination={assignee!r}). "
                        f"Inspect the stored owner and routing before retrying; preserve existing work. br: {exc}"
                    ) from exc
            log.info("[project_board] %s task claim rejected; inspect current ownership before retrying: %s", fid, exc)
            return None
        return self.get_feature(fid)

    # ── In Progress → In Review ───────────────────────────────────────────────
    def open_review(self, fid: str, *, pr_url: str = "") -> dict:
        """In Progress → In Review. ``pr_url`` is still REQUIRED for a coding feature
        (the review IS the PR — entering review without one would strand the merge
        reconciler), but optional for a task-type bead (#217), which enters review on
        a recorded deliverable instead of a PR."""
        f = self._require(fid)
        if f["board_state"] != "in_progress":
            raise BoardError(f"open_review expects in_progress, got {f['board_state']!r}")
        # Normalize FIRST: a whitespace-only pr_url strips to "" and must hit the
        # required-pr_url refusal below, not slip past it and enter review ref-less.
        pr_url = normalize_external_ref(pr_url, edge="open_review")
        if not pr_url and f.get("issue_type") != LABEL_TASK:
            raise BoardError(
                f"open_review requires a pr_url for issue_type {f.get('issue_type')!r} (only tasks may omit it)"
            )
        args = ["update", fid, "--add-label", LABEL_IN_REVIEW]
        if pr_url:
            args += ["--external-ref", pr_url]
        # The shutdown-resume record's window has closed: the work it pointed at is on a PR
        # (or superseded by one). Only labels actually present, so a card that never had
        # one writes exactly what it always did.
        for label in f.get("labels") or []:
            if str(label).startswith(LABEL_STRANDED_PREFIX):
                args += ["--remove-label", label]
        self._run(*args)
        return self.get_feature(fid)

    def record_pr_url(self, fid: str, pr_url: str) -> dict:
        """Record ``pr_url`` on the card (``external_ref``, projected as ``pr_url``) WITHOUT
        moving it (#398). For a build that pushed and opened its PR after the card was
        moved on under it — requeued, held, marked done. The move stands, but the card must
        still point at the work: a requeued card's next round resumes from ``pr_url``, and
        one with none rebuilds off base and force-pushes over the branch the PR is on."""
        ref = normalize_external_ref(pr_url, edge="record_pr_url")
        if ref:
            self._run("update", fid, "--external-ref", ref)
        return self.get_feature(fid)

    # Under the card's lock (#432's `_task_edge`): the attach is a read-validate-write across
    # several `br` calls, and a concurrent requeue of the same card must not land in between.
    @_task_edge
    def attach_pr(
        self,
        fid: str,
        pr_url: str,
        *,
        reason: str = "",
        by: str = "",
        review_pending: bool = False,
        replaces: str = "",
    ) -> tuple[dict, bool, str]:
        """Attach an externally opened PR to an in-flight coding card (#402). This is the
        board edge of ``loop.attach_external_pr``, which proves the PR is the card's own
        first. The card moves to in_review with ``pr_url`` on external_ref, which is exactly
        where ``open_review`` leaves one, so the ordinary reconcile drives it from here: CI,
        the review gate, rebase, merge → done. Returns ``(feature, already_attached,
        audit_warning)``.

        ONE ``br update``, so the card is never half-attached. It sets status in_progress
        plus the in-review label and the ref. It drops what no longer holds: ``ready``, the
        ``blocked`` flag and its class, and every verdict pinned to an earlier head: a review
        verdict and its sha pin, the reviewed-head stamp, and the ``merged-verified`` stamp.
        The board never gated or reviewed the attached head, so no stale stamp may let it
        merge. ``review_pending`` arms the review gate for this head (pass it when the gate is
        on). Otherwise a gated card would wait forever for a verdict nothing is producing.
        ``replaces`` names a prior PR the caller proved is closed, which the new one may take
        the place of (see ``attach_refusal``).

        A card found ALREADY in review on this PR got there by another path since the caller
        looked; the health sweep's recovery adopts the same PR. That still counts as an attach:
        the gate is armed if the card carries no review state yet, the audit line is written,
        and ``already_attached`` is True. The audit comment is written last and cannot undo the
        attach. If it fails, the attach stands and ``audit_warning`` says so."""
        f = self._require(fid)
        pr_url = normalize_external_ref(pr_url, edge="attach_pr")
        refusal = attach_refusal(f, pr_url, replaces=replaces)
        if refusal:
            raise BoardError(refusal)
        labels = f.get("labels") or []
        already = f["board_state"] == "in_review"  # this PR, adopted by another path meanwhile
        if already:
            review_state = (LABEL_REVIEW_PENDING, LABEL_CHANGES_REQUESTED, LABEL_REVIEW_CLEAN)
            if review_pending and not any(label in labels for label in review_state):
                self._run("update", fid, "--add-label", LABEL_REVIEW_PENDING)
        else:
            args = ["update", fid, "--status", "in_progress", "--add-label", LABEL_IN_REVIEW, "--external-ref", pr_url]
            if review_pending:
                args += ["--add-label", LABEL_REVIEW_PENDING]
            # Remove only labels that are present, and never one this update adds: `br` applies
            # --remove-label after --add-label, so emitting both for one value nets to removed.
            stale_prefixes = (
                LABEL_BLOCKED_CLASS_PREFIX,
                LABEL_REVIEW_CLEAN_SHA_PREFIX,
                LABEL_REVIEWED_HEAD_PREFIX,
                LABEL_MERGED_VERIFIED_PREFIX,
                LABEL_STRANDED_PREFIX,  # the card has its PR: the shutdown-resume record is spent
            )
            for label in labels:
                if (
                    label in (LABEL_READY, LABEL_BLOCKED, LABEL_CHANGES_REQUESTED, LABEL_REVIEW_CLEAN)
                    or str(label).startswith(stale_prefixes)
                    or (label == LABEL_REVIEW_PENDING and not review_pending)
                ):
                    args += ["--remove-label", label]
            self._run(*args)
        was = "already in review on it (adopted by the board meanwhile)" if already else f["board_state"]
        if f.get("blocked") and f.get("blocked_reason"):
            was += f" ({f['blocked_reason'][:200]})"
        note = f"attached PR: {pr_url} — by {str(by or '').strip() or self.actor}; was {was}"
        prior = str(f.get("pr_url") or "").strip()
        if prior and pr_key(prior) != pr_key(pr_url):
            note += f"; replaces closed PR {prior}"
        if str(reason or "").strip():
            note += f"; reason: {reason.strip()}"
        warning = ""
        try:
            self._run("comments", "add", fid, note)
        except Exception as exc:  # noqa: BLE001 — the attach has landed; a lost audit line must not un-say it
            warning = f"attached, but the audit comment could not be written: {exc}"
            log.warning("[project_board] %s: %s", fid, warning)
        return self.get_feature(fid), already, warning

    @_task_edge
    def record_delivery(self, fid: str, text: str = "", ref: str = "") -> dict:
        """Record a task-type bead's DELIVERABLE (#217) — the task sibling of the
        coder's open_pr → open_review edge. ``text`` rides a `deliverable:` comment
        (the projection's `deliverable` field reads the latest one back). An optional
        ``ref`` splits by SHAPE: an absolute http(s) URL lands on `external_ref` —
        the same slot a coding feature's pr_url occupies, so link consumers just
        work — while a scheme-less artifact path (`docs/adr/0099-task.md`) stays a
        first-class deliverable ref but rides the `deliverable:` comment record
        instead, so it is recorded without ever landing where the board mints an
        href. A link-shaped ref with any OTHER scheme is refused
        (normalize_external_ref). Moves in_progress → in_review via the same
        `in-review` label as open_review.

        TASK-ONLY: a coding feature taking this edge would enter review with no
        pr_url and strand the merge reconciler — the exact hole open_review's
        pr_url requirement plugs — so anything else is refused here too.

        REPLAY-SAFE (#403): a card already ``in_review`` takes a REPEAT of its delivery
        as a no-op — every field this call carries (the deliverable text, a link ref)
        already matches what is recorded, so it returns the card and writes nothing. A
        tool-call retry or a driver replay is not an error. A DIFFERENT deliverable for
        an in_review card raises :class:`AlreadyDelivered`, again writing nothing: the
        recorded one stands for board_verify, and replacing it goes through a rejection
        (board_verify approved=false) or a requeue first, so the trail never gains a
        second competing record with no verdict between them.

        The deliverable, its stamp and the transition are written STRICTLY (#399): a
        failed write raises, so the caller can retry. Any `## Requirements` dispositions
        the deliverable carries are applied to the ledger BEST-EFFORT and only AFTER the
        card is in review — a failed ledger write never costs the delivery, and open items
        never refuse it. An EMPTY delivery (no text, no ref) is refused.

        SERIALIZED per card (#432 review): the state check and every write run under the
        card's process-wide lock, so two deliveries racing on one card cannot both land."""
        f = self._require(fid)
        if f.get("issue_type") != LABEL_TASK:
            raise BoardError(
                f"record_delivery is task-only — issue_type {f.get('issue_type')!r} enters review via open_review(pr_url=...)"
            )
        if f["board_state"] not in ("in_progress", "in_review"):
            raise BoardError(f"record_delivery expects in_progress, got {f['board_state']!r}")
        # Classify the ref by shape BEFORE any write lands: link-shaped (a scheme, or
        # a protocol-relative //host) must pass the strict http(s) gate to reach
        # external_ref; a scheme-less artifact path folds into the deliverable record.
        # Stripped because that is how `_project` reads it back — the replay check below
        # compares against the read-back, so both sides must be in the same form.
        text = str(text or "").strip()
        # Read off the deliverable AS WRITTEN, before a path ref is folded onto its end
        # (where it would ride into the last row's decline reason).
        dispositions = parse_requirement_dispositions(text)
        ref = str(ref or "").strip()
        parts = urlparse(ref)
        if parts.scheme or parts.netloc:
            external_ref = normalize_external_ref(ref, edge="record_delivery")
        else:
            external_ref = ""
            if ref:
                text = f"{text} ({ref})" if text else ref
        if not text and not external_ref:
            # Nothing to verify (#432 review): an empty text (a blank reply, "   ") used to
            # move the card to review anyway, and the board then listed it as delivered.
            raise BoardError(
                f"record_delivery: nothing to deliver for {fid} — pass the deliverable as `text` (the "
                "work product itself), or a `ref` to where it lives; an empty delivery would send the "
                "task to review with nothing for the verifier to judge"
            )
        if f["board_state"] == "in_review":
            # Already delivered and awaiting its verdict. Requirement rows this call carries
            # still land (#432 review): the round under review is the one they describe, and
            # the common case is a self task's agent board_delivering its document in-turn
            # and then REPLYING with the `## Requirements` section the prompt asked for —
            # refusing the reply alone left the ledger open with no way to close it short of
            # a rejection. Never after the verdict: a done card is refused above.
            applied = self._apply_dispositions(fid, f, dispositions)
            if applied:
                log.info(
                    "[project_board] %s applied %d requirement row(s) from a delivery on the card already in review",
                    fid,
                    len(dispositions),
                )
            # A replay: nothing the call carries disagrees with the record. An empty field
            # brings nothing to compare, so it cannot conflict — the same rule as an
            # in_progress delivery, where an empty ref leaves external_ref alone.
            recorded = str(f.get("deliverable") or "")
            if (not text or text == recorded) and (not external_ref or external_ref == f.get("pr_url")):
                return self.get_feature(fid) if applied else f
            by = str(f.get("delivered_by") or "").strip()
            raise AlreadyDelivered(
                f"record_delivery: {fid} is already delivered{f' by {by}' if by else ''} and in review — "
                f"this delivery differs from the one on record ({len(recorded)} chars), so it was NOT "
                "recorded; the recorded one stands for board_verify"
                + (" (its `## Requirements` rows were applied to the ledger)" if applied else "")
                + ". To replace it, send the task back first (board_verify approved=false with "
                "feedback, or requeue it), then deliver again."
            )
        # These writes ARE the delivery, so they go through `_run` and RAISE, not through
        # the best-effort `comment()`: that helper swallows a failed write by contract (an
        # audit note must never break its edge), which here would still move the card to
        # in_review below — reporting a delivery whose deliverable was never written, and
        # refusing the retry because the card had already left in_progress (#399). Raising
        # leaves the card in_progress, so the same call can simply be made again.
        if text:
            comment = f"{LABEL_DELIVERABLE_PREFIX} {text}"
            if len(comment.encode()) > 20000:
                # Bundled files can exceed per-argument OS limits. Close before br reads on Windows.
                with tempfile.TemporaryDirectory() as folder:
                    path = os.path.join(folder, "delivery.txt")
                    with open(path, "w", encoding="utf-8") as stream:
                        stream.write(comment)
                    self._run("comments", "add", fid, "--file", path)
            else:
                self._run("comments", "add", fid, comment)
        # Actor provenance (#316): stamp WHO delivered, beside the deliverable record and
        # BEFORE the in_review move — the task's assignee at delivery time, falling back to
        # the store actor when unassigned. Captured now (not read off the bead later) so a
        # reassignment after delivery can't rewrite the deliverer; _project reads the latest
        # `delivered-by:` comment back into `delivered_by`, and record_verification's
        # self-verification check reads that — so it is part of the record, not a note.
        delivered_by = str(f.get("assignee") or "").strip() or self.actor
        self._run("comments", "add", fid, f"{DELIVERED_BY_PREFIX} {delivered_by}")
        args = ["update", fid, "--add-label", LABEL_IN_REVIEW]
        if external_ref:
            args += ["--external-ref", external_ref]
        self._run(*args)
        # The requirement ledger (#399): a deliverable carrying a `## Requirements`
        # section — the same `- r2: done` / `- r3: declined — why` rows a coder reports —
        # has its dispositions applied, whichever door it came through (the loop's
        # recorded reply, board_deliver, the API). Without this a task's ledger could
        # never close: every item stayed `open` through a delivery that addressed them.
        # LAST, and BEST-EFFORT, on purpose (#432 review): only once the card is in review
        # has a delivery happened for the rows to describe — written before the transition,
        # a failed stamp or label write left an in_progress card with a CLOSED ledger. And
        # the ledger is what a verifier checks the deliverable against, not the deliverable
        # itself, whose text still carries the rows — so a failed ledger write is logged
        # and never costs the delivery. Nothing gates on open items either: that is the
        # verifier's call, and board_verify says what is still open.
        self._apply_dispositions(fid, f, dispositions)
        return self.get_feature(fid)

    def set_review_substate(self, fid: str, label: str | None, note: str = "", head_sha: str = "") -> dict:
        """Swap the review-gate sub-state labels (``review-pending`` /
        ``changes-requested`` / ``review-clean``) — exactly one (or none) at a time. ``note`` (the
        findings block, a clean-review line) is recorded as a comment so the
        review history lives on the bead."""
        f = self._require(fid)
        args = ["update", fid]
        for known in (LABEL_REVIEW_PENDING, LABEL_CHANGES_REQUESTED, LABEL_REVIEW_CLEAN):
            if known != label:
                args += ["--remove-label", known]
        if label:
            args += ["--add-label", label]
        # A clean verdict pins the head it examined (#323). Any other substate drops the
        # pin: `review-pending` and `changes-requested` are not verdicts about a head, and
        # a stale pin left behind them would let a later clean-looking state inherit a sha
        # it never earned.
        if label == LABEL_REVIEW_CLEAN and head_sha:
            # SHORT sha, because beads caps a label at 50 characters. `review-clean-sha:`
            # is a 17-character prefix, so a full 40-char sha makes 57 and `br` REFUSES the
            # whole update — which is not a degraded pin, it is a failed write that blocks
            # the card. (`verified:` + a full sha is 49, one under the cap; that test warns
            # "a single character added to the prefix is the next #135" — this was it.)
            # `merged-verified:` already solved this the same way, with a 12-char sha.
            args += replace_prefixed_label_args(
                f.get("labels"),
                LABEL_REVIEW_CLEAN_SHA_PREFIX,
                f"{LABEL_REVIEW_CLEAN_SHA_PREFIX}{str(head_sha)[:SHORT_SHA_LEN]}",
            )
        else:
            # Not a head-pinning verdict: drop any stale pin, add nothing.
            args += [
                a
                for l in (f.get("labels") or [])
                if str(l).startswith(LABEL_REVIEW_CLEAN_SHA_PREFIX)
                for a in ("--remove-label", str(l))
            ]
        self._run(*args)
        if note:
            self.comment(fid, note)
        return self.get_feature(fid)

    def bounce_ci_fail(self, fid: str, reason: str = "") -> dict:
        """In Review → In Progress on CI failure (drop the in-review label). The
        feature parks in_progress for the operator to requeue (single-coder path)."""
        f = self._require(fid)
        if f["board_state"] != "in_review":
            raise BoardError(f"bounce expects in_review, got {f['board_state']!r}")
        self._run("update", fid, "--remove-label", LABEL_IN_REVIEW)
        if reason:
            self.comment(fid, f"CI failed: {reason}")
        return self.get_feature(fid)

    def record_review_bounce(
        self, fid: str, findings: str = "", *, head: str = "", review_gate_blocked: bool = False
    ) -> dict:
        """Record an adverse code-review bounce as a DISTINCT comment on the bead —
        the review sibling of ``bounce_ci_fail``'s ``CI failed:`` note, kept separate
        from the requeue so the review history survives on the bead even though the
        same open PR is reused. Expects ``in_review`` — the state an adverse review
        lands from; the caller then ``requeue``s onto the same PR (pr_url preserved).

        ``head`` (#473) is the PR head an EXTERNAL review failed: it is stamped as the
        single ``ext-review-bounced:<sha>`` label BEFORE the comment, so the reconcile
        never bounces the same head twice. The stamp is written first on purpose: a crash
        between the two leaves a stamped head with no comment (the next pass holds it for a
        human), never a bounce the next pass would repeat.

        ``review_gate_blocked`` (#701) lets an operator's decision land on a PR the review
        gate blocked: a ``blocked`` card is accepted too, but only one still carrying the
        in-review label and its PR. The caller owns the review-gate fingerprint check and
        clears the block AFTER this comment is written; every other state is refused."""
        f = self._require(fid)
        gate_blocked_pr = (
            review_gate_blocked
            and f["board_state"] == "blocked"
            and LABEL_IN_REVIEW in (f.get("labels") or [])
            and bool(str(f.get("pr_url") or "").strip())
        )
        if f["board_state"] != "in_review" and not gate_blocked_pr:
            raise BoardError(f"review bounce expects in_review, got {f['board_state']!r}")
        head = str(head or "").strip()[:SHORT_SHA_LEN]
        if head:
            want = f"{LABEL_EXTERNAL_REVIEW_BOUNCED_PREFIX}{head}"
            self._run(
                "update", fid, *replace_prefixed_label_args(f.get("labels"), LABEL_EXTERNAL_REVIEW_BOUNCED_PREFIX, want)
            )
        self.comment(fid, f"{REVIEW_BOUNCE_PREFIX}: {findings}" if findings else REVIEW_BOUNCE_PREFIX, strict=True)
        return self.get_feature(fid) if head else f

    def record_fix_feedback_delivery(self, fid: str, receipt: str) -> None:
        """Strict delivery write: failure leaves the pending brief retryable."""
        self._run("comments", "add", fid, receipt)

    def record_ci_fix_feedback(self, fid: str, ci_failure: str = "") -> dict:
        """Record concrete CI feedback for a bounced coding feature.

        This is the CI-specific sibling of ``record_review_bounce``. A CI failure first
        goes through ``bounce_ci_fail``, which intentionally removes ``in-review`` and
        parks the open-PR feature in ``in_progress``. Only that state is accepted here:
        the caller queues the failure for the next coder prompt, then ``requeue``s the
        same bead so the existing PR branch is fixed in place."""
        f = self._require(fid)
        text = str(ci_failure or "").strip()
        if not text:
            raise BoardError("CI fix feedback requires a named CI failure")
        if f["board_state"] != "in_progress":
            raise BoardError(f"CI fix expects in_progress after CI bounce, got {f['board_state']!r}")
        if f.get("issue_type") == LABEL_TASK:
            raise BoardError("CI fix expects a coding feature, got task")
        if not str(f.get("pr_url") or "").strip():
            raise BoardError("CI fix requires an open PR on the bounced feature")
        self.comment(fid, f"CI fix requested: {text}", strict=True)
        return f

    @_task_edge
    def requeue_swarm(self, fid: str) -> bool:
        """Release a transiently refused dispatch only while the swarm still owns the task."""
        f = self.get_feature(fid)
        if not f or f["board_state"] != "in_progress" or f["assignee"] != "swarm" or f.get("blocked"):
            return False
        self.requeue(fid)
        return True

    @_task_edge
    @after_transition
    def requeue(self, fid: str) -> dict:
        """Put a feature back to `ready` for re-dispatch (keeps its open PR via
        external_ref). The puller re-claims it and the loop re-dispatches — at the
        higher tier if it was just escalated; open_pr pushes to the existing PR.

        A TASK sent back from review — a verifier's rejection, or a requeue with findings —
        reopens its requirement ledger first (``reopen_requirements``, #432 review), under
        the card's task-edge lock so a delivery racing the send-back can't re-close it."""
        f = self._require(fid)
        if f.get("issue_type") == LABEL_TASK and f["board_state"] == "in_review":
            # STRICT, unlike a delivery's ledger write: the reopen is what the send-back
            # MEANS for the ledger, and a failed one raises while the card is still in
            # review, so the verdict can simply be given again.
            items = f.get("requirements") or []
            reopened = reopen_requirements(items)
            if reopened != items:
                self.set_requirements(fid, reopened)
        # Clear the assignee too — without it `br update --claim` on the re-pull
        # fails ("already assigned to <actor>") and the feature can't be re-dispatched.
        #
        # EXCEPT for a task (#217), where the assignee is not a claim marker but the
        # DISPATCH TARGET: the sister agent, or `agent`/`self` for first-party work. Clear
        # it and the requeued task is unassigned, so the next claim parks it "awaiting
        # unassigned delivery" and nothing ever drives it again. That made every REJECTED
        # task deliverable a dead card — `record_verification(approved=False)` requeues
        # through here — and it is how a live self-assigned audit task stranded itself the
        # first time an operator rejected its deliverable.
        args = ["update", fid, "--status", "open"]
        if f.get("issue_type") != LABEL_TASK:
            args += ["--assignee", ""]
        args += ["--add-label", LABEL_READY, "--remove-label", LABEL_IN_REVIEW]
        self._run(*args)
        return self.get_feature(fid)

    def block_from_review(self, fid: str, reason: str) -> dict:
        """Drop the in-review label and flag Blocked — used when the escalation ladder is
        exhausted on a CI or review failure.

        A block like any other (#401 review): it stamps its OWN class, ``terminal`` (only a
        human moves a card whose automated fixes are spent), replacing any class a
        previous block left. It records its reason as the card's latest ``blocked:``
        comment, which is what ``blocked_reason``, the retro and the boot-time preflight
        release all read as the CURRENT block. It used to add only the flag and an
        ``escalation exhausted:`` note. An older class could resurface under it (a
        ``transient`` made the sweep auto-heal a card that needs a human), and an older
        ``blocked:`` reason still read as current. A card once held by the preflight was
        then released at boot as an "orphaned preflight hold"."""
        f = self._require(fid)
        want = f"{LABEL_BLOCKED_CLASS_PREFIX}terminal"
        args = ["update", fid, "--remove-label", LABEL_IN_REVIEW, "--add-label", LABEL_BLOCKED, "--add-label", want]
        for prior in f.get("labels") or []:  # replace, never accumulate; never remove what we add
            if str(prior).startswith(LABEL_BLOCKED_CLASS_PREFIX) and prior != want:
                args += ["--remove-label", prior]
        self._run(*args)
        self.comment(fid, f"blocked: escalation exhausted: {reason}" if reason else "blocked: escalation exhausted")
        return self.get_feature(fid)

    def _strip_terminal_stale(self, fid: str, stale: list[str]) -> None:
        """Best-effort cleanup after a confirmed close; record_merge retries stale done cards."""
        if stale:
            try:
                self._run("update", fid, *[a for label in stale for a in ("--remove-label", label)])
            except BoardError:
                log.warning("[project_board] %s: could not strip stale terminal labels", fid, exc_info=True)

    def _close_then_strip_stale(self, fid: str, stale: list[str], *close_args: str) -> bool:
        """Retain live labels until close lands, so refreshes never see a review bounce.

        On timeout (#404), re-read before cleanup: open or unknown cards keep their
        labels and raise; confirmed closed cards can safely shed them.
        Return False only for a confirmed already-closed refusal, so callers do not
        duplicate audit comments for a close another pass already performed.
        """
        try:
            self._run("close", fid, *close_args)
        except BoardTimeout:
            try:
                now = self.get_feature(fid)
            except BoardError:
                raise BoardTimeout(
                    f"close {fid}: `br close` timed out and the card could not be re-read — it may "
                    "or may not be closed; check it before retrying"
                ) from None
            if (now or {}).get("bead_status") != "closed":
                raise
        except BoardError as exc:
            try:
                now = self.get_feature(fid)
            except BoardError:
                now = None
            if (now or {}).get("bead_status") != "closed" or "already closed" not in str(exc).lower():
                raise
            log.info("[project_board] %s: close already landed; card confirmed closed", fid)
            self._strip_terminal_stale(fid, stale)
            return False
        self._strip_terminal_stale(fid, stale)
        return True

    @staticmethod
    def _silent_task_done_gap(f: dict) -> list[str]:
        """The open requirement ids that make closing ``f`` to `done` a SILENT close (#880):
        a task (issue_type task) with an EMPTY deliverable and at least one OPEN requirement.
        [] for anything else — a coding feature, a task with a deliverable on record, or a
        task whose ledger is empty or fully disposed. Such a close records nothing about
        what ran, so every Done edge but an approved verification of a delivery must carry
        a reason the card keeps as a comment."""
        if f.get("issue_type") != LABEL_TASK or str(f.get("deliverable") or "").strip():
            return []
        return open_requirement_ids(f.get("requirements") or [])

    def _refuse_silent_task_done(self, f: dict, reason: str, edge: str) -> list[str]:
        """Raise BoardError when ``edge`` would close the task ``f`` to `done` silently
        (#880): empty deliverable, open requirements and no reason. Returns the open ids
        (so the caller knows an audit comment is REQUIRED before its close), [] when the
        guard does not apply."""
        open_ids = self._silent_task_done_gap(f)
        if open_ids and not str(reason or "").strip():
            raise BoardError(
                f"{edge} {f['id']}: refusing to close task with an empty deliverable and open "
                f"requirement(s) {', '.join(open_ids)} without a reason — record the work with "
                "board_deliver and board_verify, or give a reason saying why it is done"
            )
        return open_ids

    # ── the ONE Done edge for coding features (invariant #2) ──────────────────
    @after_transition
    @after_terminal
    def record_merge(self, *, pr_url: str) -> dict | None:
        """Close the feature whose PR merged — the ONLY path to `done` for a coding
        feature (task-type beads close via record_verification, #217). Idempotent;
        returns None if no feature carries that PR url (a webhook for another PR)."""
        f = self._find_by_external_ref(pr_url)
        if f is None:
            return None
        if f["board_state"] != "done":
            fid = f["id"]
            # #880: a merged PR IS the reason. A task with an empty deliverable and open
            # requirements gets it recorded as a comment BEFORE the close (strict: no
            # comment, no close), so the done card says what closed it. Read from the full
            # card: the external-ref list row may not carry the deliverable or ledger.
            silent_gap: list[str] = []
            if f.get("issue_type") == LABEL_TASK:
                try:
                    silent_gap = self._silent_task_done_gap(self.get_feature(fid) or f)
                except BoardError:
                    silent_gap = self._silent_task_done_gap(f)
            # #653: a merged PR supersedes any blocked reason — record that in the audit
            # trail. CAPTURE the reason now (the external-ref list row may omit comments,
            # and the strip below drops the `blocked` label get_feature reads it under), but
            # POST the comment only AFTER the close lands: a read failure here must not stop
            # the close, and a failed/rolled-back close must not leave a duplicate comment
            # for the next pass to repeat. A re-read failure falls back to the list row.
            blocked_note = ""
            if f.get("blocked") or f["board_state"] == "blocked":
                try:
                    full = self.get_feature(fid) or f
                except BoardError:
                    full = f
                reason = str(full.get("blocked_reason") or "").strip() or "no reason recorded"
                blocked_note = f"Merged PR {pr_url} supersedes prior blocked reason: {reason}"
            # Drop blocking edges before close, retaining live labels until it lands.
            stale = _terminal_stale_labels(f.get("labels"))
            for blocker_id in self._open_blockers(fid):
                try:
                    self.remove_dependency(fid, blocker_id)
                    log.info("[project_board] record_merge %s: dropped blocks edge from %s", fid, blocker_id)
                except BoardError:
                    log.warning(
                        "[project_board] record_merge %s: could not drop edge from %s (close may still fail)",
                        fid,
                        blocker_id,
                    )
            if silent_gap:
                self.comment(
                    fid,
                    f"done: merged: {pr_url} (empty deliverable; open requirement(s) {', '.join(silent_gap)})",
                    strict=True,
                )
            closed_here = self._close_then_strip_stale(fid, stale, "-r", f"merged: {pr_url}")
            if blocked_note and closed_here:
                # Best-effort (comment() swallows br errors) and only here, past a close
                # that landed — so the note is posted exactly once, on the pass that closes.
                self.comment(fid, blocked_note)
        else:
            self._strip_terminal_stale(f["id"], _terminal_stale_labels(f.get("labels")))
        return self.get_feature(f["id"])

    # ── the MANUAL Done edge (#228): shipped outside the board's PR lifecycle ──
    @after_transition
    @after_terminal
    def mark_done(self, fid: str, *, reason: str = "") -> dict:
        """Mark a feature `done` by hand — for work that shipped OUTSIDE the board's
        PR lifecycle (a change landed via another repo/tool, a feature completed
        off-board), where record_merge's pr_url→external_ref match never fires.

        record_merge is the ONLY automatic path to `done` and needs a matching
        `external_ref`; this is its manual sibling — a THIRD `br close` edge beside
        record_merge/record_verification (the cancel_feature precedent), deliberately
        narrow: it accepts only a feature already IN FLIGHT (in_progress / in_review /
        blocked) and refuses a backlog/ready card (nothing shipped to record) or an
        already-terminal one (done/cancelled — closing again is a no-op at best, a
        state-flip at worst).

        Transitions to `done` the SAME way record_merge does — drop open incoming
        `blocks` edges FIRST (`br close` refuses while blockers are unresolved), then
        `br close`, then shed stale live-state labels. The close also flips this feature's
        status to `closed`, so every dependent's incoming edge reads `closed` and they
        stop being dag_blocked (#145). The `reason` is recorded as a comment (the audit
        trail: WHY this was hand-closed — record_merge points at a PR, here the
        operator's reason is the only provenance) and echoed into the close reason.

        NO SILENT TASK CLOSE (#880): a task with an EMPTY deliverable and OPEN requirements
        is refused without a reason (the error names the open ids) — its proper Done edge is
        board_deliver + board_verify. With a reason, the comment is written STRICTLY before
        the close, so a failed comment leaves the card in its state instead of done with no
        trail. Coding features and tasks with a deliverable are unchanged."""
        f = self._require(fid)
        state = f["board_state"]
        if state not in _MANUAL_DONE_SOURCE_STATES:
            raise BoardError(
                f"mark_done accepts in_progress/in_review/blocked, got {state!r} "
                "(backlog/ready have nothing shipped; done/cancelled are already terminal)"
            )
        silent_gap = self._refuse_silent_task_done(f, reason, "mark_done")
        fid = f["id"]
        # Drop blocking edges before close, retaining live labels until it lands.
        stale = _terminal_stale_labels(f.get("labels"))
        for blocker_id in self._open_blockers(fid):
            try:
                self.remove_dependency(fid, blocker_id)
                log.info("[project_board] mark_done %s: dropped blocks edge from %s", fid, blocker_id)
            except BoardError:
                log.warning(
                    "[project_board] mark_done %s: could not drop edge from %s (close may still fail)",
                    fid,
                    blocker_id,
                )
        # Audit trail: record WHY this was hand-closed BEFORE the close (the close is the
        # terminal write, so the comment lands even if a later projection read hiccups).
        if reason:
            self.comment(fid, f"done: {reason}", strict=bool(silent_gap))
        self._close_then_strip_stale(fid, stale, "-r", f"done: {reason}" if reason else "done (manual)")
        return self.get_feature(fid)

    # ── the task Done edge (#217): verify, not merge ──────────────────────────
    @_task_edge
    @after_transition
    @after_terminal
    def record_verification(self, fid: str, approved: bool = True, feedback: str = "", by: str = "") -> dict:
        """The task-type Done edge (#217) — record_merge's verify sibling, and
        DELIBERATELY a second `br close` edge beside it (the cancel_feature
        precedent): a task has no PR to merge, so a verifier's approval is what
        closes it, with an auditable `verified: <by>` reason. ``by`` names the
        verifier (empty → the store actor). A rejection records the feedback as a
        comment (the re-dispatch prompt injects it, the adverse-review shape) and
        requeues the bead back to `ready`. Expects `in_review` — the state
        record_delivery/open_review left it in.

        IDEMPOTENT ON APPROVAL (#791), the way record_merge is: approving a task this edge
        already closed (`done`, with a `verified:` close reason) returns the card and writes
        nothing — no second close, label or comment. A double-click, a retry, or a second
        approval that waited on the card lock behind the first is the same decision, not
        an error. Everything else out of `in_review` is still refused: a REJECTION of a done
        card (nothing to requeue), and an approval of a card closed any other way (manual
        done, cancel) or not yet delivered.

        SELF-VERIFICATION (#316 S2): on approval, the verifier's identity is compared
        (casefolded + stripped) against the projected `delivered_by`. A MATCH flags the
        close with the `self-verified` label and appends `(self-verified)` to the reason
        — this slice FLAGS rather than refuses (refusal is out of scope); the reason still
        preserves the caller's displayed verifier text verbatim while the comparison
        normalizes identity. An unattributed delivery (no `delivered-by:` stamp and no
        assignee, so `delivered_by` projects empty) has the STORE ACTOR stand in as the
        deliverer, so the actor verifying its own unattributed delivery is flagged too.
        The rejection path is untouched — it never writes the label or an approval close.

        TASK-ONLY: a coding feature closed here would dodge record_merge — the ONE
        Done edge for code (invariant #2), with its idempotency, blocker cleanup,
        and `merged: <pr_url>` audit reason — so anything else is refused.

        A REJECTION (#432 review) writes the feedback STRICTLY — it is what the next round
        is driven by, as the task prompt's lead — and then requeues, which reopens the
        requirement items the rejected round closed. Serialized with the card's deliveries
        under its task-edge lock."""
        f = self._require(fid)
        if f.get("issue_type") != LABEL_TASK:
            raise BoardError(
                f"record_verification is task-only — issue_type {f.get('issue_type')!r} closes via record_merge"
            )
        if f["board_state"] != "in_review":
            if approved and f["board_state"] == "done" and str(f.get("verified_by") or "").strip():
                return f
            raise BoardError(f"record_verification expects in_review, got {f['board_state']!r}")
        if not approved:
            # Through `_run`, not the best-effort `comment()`: a feedback line that silently
            # failed to land would send the task back with nothing for the next round to
            # address. Raising leaves the card in review, so the verdict can be given again.
            if feedback:
                self._run("comments", "add", fid, f"{VERIFICATION_FAILED_PREFIX} {feedback}")
            return self.requeue(fid)
        by = by or self.actor
        # The deliverer of record: the projected `delivered_by` (a `delivered-by:` stamp,
        # else the legacy assignee fallback). Empty means an unattributed delivery — the
        # store actor stands in, so the actor closing its own unattributed task is flagged.
        deliverer = str(f.get("delivered_by") or "").strip() or self.actor
        reason = f"verified: {by}"
        if by.strip().casefold() == deliverer.casefold():
            self._run("update", fid, "--add-label", LABEL_SELF_VERIFIED)
            reason = f"{reason} (self-verified)"
        self._run("close", fid, "-r", reason)
        return self.get_feature(fid)

    # ── the second terminal edge: cancel (not merge) ──────────────────────────
    @after_transition
    @after_terminal
    def cancel_feature(
        self, fid: str, reason: str = "", *, duplicate_of: str = "", audit_actor: str = "board-loop"
    ) -> dict:
        """Cancel ``fid`` — see ``_cancel_feature``. ``duplicate_of`` (#717) names the card
        ``fid`` duplicates. Then the cancel is GUARDED, its checks and the cancel held under
        the board's idempotency lock so two opposing "cancel the duplicate" calls cannot both
        land: it is refused when ``fid`` is the canonical card of an idempotency key it
        shares with ``duplicate_of``, when ``duplicate_of`` is cancelled, or when
        ``duplicate_of`` is already recorded as a duplicate of ``fid``. A guarded cancel
        stamps `dup-of:<id>` and names the card in its audit reason. Without it: unchanged."""
        dup = str(duplicate_of or "").strip()
        if not dup:
            return self._cancel_feature(fid, reason, audit_actor=audit_actor)
        with self._idem_lock():
            self._refuse_duplicate_cancel(fid, dup)
            why = f"duplicate of {dup}: {reason}" if reason else f"duplicate of {dup}"
            return self._cancel_feature(fid, why, extra_labels=(dup_of_label(dup),), audit_actor=audit_actor)

    def _refuse_duplicate_cancel(self, fid: str, dup: str) -> None:
        """Raise BoardError when cancelling ``fid`` as a duplicate of ``dup`` could leave no
        live copy of the work (#717). Called under ``_idem_lock``."""
        if dup == fid:
            raise BoardError(f"cancel {fid}: duplicate_of names the card itself")
        target = self._require(fid)
        other = self.get_feature(dup)
        if other is None:
            raise BoardError(f"cancel {fid}: duplicate_of {dup!r} is not a card on this board")
        if other.get("board_state") == "cancelled":
            raise BoardError(
                f"cancel {fid} refused: duplicate_of {dup} is itself cancelled, so cancelling {fid} would "
                f"leave no live copy of the work"
            )
        if dup_of_label(fid) in (other.get("labels") or []):
            raise BoardError(
                f"cancel {fid} refused: {dup} is already recorded as a duplicate of {fid}; {fid} is the copy that stays"
            )
        mine = {str(l) for l in target.get("labels") or [] if str(l).startswith(LABEL_IDEM_PREFIX)}
        theirs = {str(l) for l in other.get("labels") or [] if str(l).startswith(LABEL_IDEM_PREFIX)}
        for label in sorted(mine & theirs):
            if self._idempotency_canonical_label(label) == fid:
                raise BoardError(
                    f"cancel {fid} refused: {fid} is the canonical card for the idempotency key it shares with "
                    f"{dup} (the card that key first resolved to); cancel {dup} with duplicate_of={fid} instead"
                )

    def _cancel_feature(self, fid: str, reason: str = "", *, extra_labels=(), audit_actor: str = "board-loop") -> dict:
        """Cancel a feature created in error (bad decomposition, duplicate, scope cut).

        Modeled DELIBERATELY as a second terminal edge so it doesn't break the
        one-Done-edge invariant: it tags the bead `cancelled` and closes it with an
        auditable reason (`br close -r`). The `cancelled` label makes the projection show
        a distinct `cancelled` state — NOT `done` — so the merge/CI reconcilers (which
        only touch `in_review`) and the loop-retro (which mines done/blocked) never
        mistake a cancel for shipped or regressed work. Audit-preserving (the bead + its
        history survive), vs a hard `br delete` tombstone. Clears the assignee so a
        revived id could be re-claimed. Idempotent-ish: re-cancelling a cancelled feature
        just re-closes it.

        TERMINAL-STATE CLEANUP (#325, #536): a cancel is a terminal edge, so the card can't
        stay a live blocker — the `blocked` label is dropped after the close
        (the same terminal-state invariant record_merge / mark_done enforce), together with
        the stale `blocked-class:*` class and the `in-review` / `review-pending` /
        `changes-requested` open-review labels (`_terminal_stale_labels`). board_state already
        reads a closed+cancelled bead as `cancelled`, but the projected `blocked` flag rides
        the LABEL, so a cancelled card that kept it would still count as blocked and float to
        the top of the sort. The `cancelled` tag + audit reason are preserved; only the stale
        live-state labels drop.

        ATOMIC-OR-CLEAN (#106): the tag/unassign write lands BEFORE `br close`, so a failing
        close (a reason `br` can't parse, contention outlasting the retries, …) would strand
        the feature as a claimable zombie — still OPEN, still `ready`-labelled, now also
        `cancelled` and unassigned. On any close failure we undo the tag
        + restore the prior assignee, then re-raise: the feature lands back
        in its exact pre-cancel state and the caller sees the error, never a silent
        half-cancel."""
        f = self._require(fid)
        prior_assignee = f.get("assignee", "")
        # Keep live-state and shutdown-resume labels intact until close succeeds.
        stale = _terminal_stale_labels(f.get("labels"))
        stale += [s for s in (str(l) for l in f.get("labels") or []) if s.startswith(LABEL_STRANDED_PREFIX)]
        tag = ["update", fid, "--add-label", LABEL_CANCELLED, "--assignee", ""]
        for label in extra_labels:
            tag += ["--add-label", label]
        self._run(*tag)
        # Drop open incoming `blocks` edges before closing (#145): `br close` refuses
        # when blockers are unresolved, but a cancel is a scope-cut — prerequisites
        # being unfinished is irrelevant. Log each dropped edge for the audit trail.
        blockers = self._open_blockers(fid)
        # …but first keep what those edges ORDERED (#466 review): with shared files
        # serialised by any depends_on PATH, a chain C → B → A orders A and C only through
        # B. Cancelling B releases its edges, and A and C — both already passed the Ready
        # gate — would build in parallel on the same file with nothing re-checking them.
        rewired = self._rewire_dependents(fid, blockers)
        dropped: list[str] = []
        for blocker_id in blockers:
            try:
                self.remove_dependency(fid, blocker_id)
                dropped.append(blocker_id)
                log.info("[project_board] cancel %s: dropped blocks edge from %s", fid, blocker_id)
            except BoardError:
                log.warning(
                    "[project_board] cancel %s: could not drop edge from %s (close may still fail)",
                    fid,
                    blocker_id,
                )
        undo = ["update", fid, "--remove-label", LABEL_CANCELLED]
        for label in extra_labels:
            undo += ["--remove-label", label]
        # Only rewrite the assignee if there was one — a bead that was already
        # unassigned needs no restore (and `--assignee ""` would be a redundant write).
        if prior_assignee:
            undo += ["--assignee", prior_assignee]
        try:
            self._run("close", fid, "-r", f"cancelled: {reason}" if reason else "cancelled")
        except BoardTimeout:
            # A stalled close has an UNKNOWN outcome (#404): it may have committed and then
            # hung. Undoing blind stripped `cancelled` from a bead that DID close, and a
            # closed bead without it reads as `done` — shipped work. Look before undoing: a
            # closed bead means the cancel landed, so it stands; an open one gets the undo.
            # If even the look fails, touch nothing and say so.
            try:
                now = self.get_feature(fid)
            except BoardError:
                raise BoardTimeout(
                    f"cancel {fid}: `br close` timed out and the card could not be re-read — it may or may "
                    "not be cancelled; check it before retrying"
                ) from None
            if (now or {}).get("bead_status") != "closed":
                self._run(*undo)
                raise
        except BoardError:
            self._run(*undo)
            raise
        self._strip_terminal_stale(fid, stale)
        self.comment(fid, _actor_comment(f"cancelled: {reason}" if reason else "cancelled", audit_actor))
        result = self.get_feature(fid) or {}
        if dropped:
            result["dropped_deps"] = dropped
        if rewired:
            result["rewired_deps"] = rewired
        return result

    def _rewire_dependents(self, fid: str, blockers) -> list[dict]:
        """Before ``fid`` is cancelled, give each OPEN card that depends on it a direct edge
        onto each of ``fid``'s open blockers, so every order that ran through ``fid`` holds
        without it (``D → fid → B`` becomes ``D → B``). A cycle is impossible: the path
        already existed. A dependent already building is left alone: an edge onto an open
        card would stop it from ever closing (`br close` refuses while a blocker is open). Each new edge is noted on the dependent. Best-effort: a failed edge
        is logged and reported, never raised — the cancel itself must still go through."""
        blockers = [b for b in blockers or () if b and b != fid]
        if not blockers:
            return []
        try:
            dependents = {
                r["id"]: set(r.get("depends_on") or [])
                for r in self.list_features()
                if r.get("id")
                and fid in (r.get("depends_on") or [])
                and r.get("board_state") not in (*_TERMINAL_STATES, "in_progress", "in_review")
                and r.get("bead_status") != "in_progress"
            }
        except Exception:  # noqa: BLE001 — best-effort: the cancel itself must still go through
            log.warning("[project_board] cancel %s: could not read its dependents to rewire them", fid, exc_info=True)
            return []
        out: list[dict] = []
        for dep in sorted(dependents):
            added = []
            for blocker in blockers:
                if blocker in dependents[dep] or blocker == dep:
                    continue
                try:
                    self.add_dependency(dep, blocker)
                    added.append(blocker)
                except BoardError as exc:
                    log.warning("[project_board] cancel %s: could not rewire %s onto %s: %s", fid, dep, blocker, exc)
                    out.append({"feature_id": dep, "depends_on": blocker, "error": str(exc)})
            if added:
                out.extend({"feature_id": dep, "depends_on": b} for b in added)
                self.comment(
                    dep,
                    f"depends on {', '.join(added)} directly now: {fid}, which it waited on and which waited on "
                    f"{'them' if len(added) > 1 else 'it'}, was cancelled — the order still holds without it.",
                )
        return out

    def delete_feature(self, fid: str, reason: str = "") -> dict:
        """Hard-delete a feature (a `br` tombstone) — the harder sibling of
        ``cancel_feature``. For a feature that should leave NO trace on the board (a pure
        mistake / duplicate), vs a cancel which keeps a visible, reopenable `cancelled`
        lane. Still goes THROUGH the board (not a raw `br` reach-around) so board ↔ JSONL
        stay in step; `br delete` tombstones in the JSONL (recoverable) rather than
        nuking history. Refuses (BoardError, via `br`'s non-zero exit) when the feature
        has dependents — deleting it would orphan them; cancel or re-point them first.
        Returns the deleted feature's last projection (the API echo)."""
        f = self._require(fid)
        self._run("delete", fid, "--reason", f"deleted: {reason}" if reason else "deleted")
        return f

    # ── archival (#115): age terminal features out of the live view — never delete ─
    def archive_stale(
        self,
        archive_after_days: float = ARCHIVE_AFTER_DAYS_DEFAULT,
        now: float | None = None,
        *,
        keep_done: int = 0,
    ) -> list[str]:
        """Label every terminal feature (``_TERMINAL_STATES``: done/cancelled) whose
        ``closed_at`` is older than ``archive_after_days`` with ``archived`` — the
        board's unbounded-growth valve (#115), run from the loop's periodic health
        sweep (no scheduler of its own). ARCHIVAL, NOT DELETION: only the label is
        written — the bead, its history, and the git-backed JSONL are untouched, and
        ``list_features(include_archived=True)`` still returns everything. A feature
        with no parseable ``closed_at`` is left alone (fail visible — never archive
        on a guess). Best-effort per feature; returns the ids archived this pass.

        ``keep_done`` (#793) adds a count cap after the age pass: when more than
        ``keep_done`` terminal features with a parseable ``closed_at`` are still live,
        the oldest of them (by ``closed_at``) are archived too, until only the newest
        ``keep_done`` remain. 0 (the default) or less means no cap — age only. A
        feature with no parseable ``closed_at`` is neither archived nor counted, since
        it cannot be placed in the order."""
        cutoff = (time.time() if now is None else now) - float(archive_after_days) * 86400.0
        due: list[str] = []
        # Terminal features inside the age window, as (closed_at, id).
        fresh: list[tuple[float, str]] = []
        # The default listing already excludes `archived`, so an archived bead never
        # takes a second (redundant) label write on every sweep.
        for f in self.list_features():
            if f["board_state"] not in _TERMINAL_STATES:
                continue
            ts = _parse_closed_at(f.get("closed_at"))
            if ts is None:
                continue
            if ts > cutoff:
                fresh.append((ts, f["id"]))
            else:
                due.append(f["id"])
        cap = max(0, int(keep_done or 0))
        if cap and len(fresh) > cap:
            # Every aged-out feature is older than every fresh one, so the oldest beyond
            # the cap are simply the oldest fresh ones. Oldest first; the id breaks a tie
            # so equal timestamps archive in a stable order.
            fresh.sort()
            due.extend(fid for _ts, fid in fresh[: len(fresh) - cap])
        archived: list[str] = []
        for fid in due:
            try:
                self._run("update", fid, "--add-label", LABEL_ARCHIVED)
                archived.append(fid)
            except BoardError:
                log.warning("[project_board] archive pass: labeling %s failed (skipped this sweep)", fid)
        return archived

    # ── the card export after a br upgrade ───────────────────────────────────────
    def _export_differences(self, db: str) -> int | None:
        return _export_differences_at(db)

    def _handle_export_conflict(self) -> bool:
        """br reported that its automatic export failed. Re-baseline the export when the
        JSONL and the db hold the same cards (the false alarm after a br upgrade); otherwise
        leave both alone and raise the operator hint. Rate-limited per db; never raises.
        Returns True when the export was re-baselined."""
        db = self._store_db_path()
        if not db:
            return False
        now = time.time()
        with _EXPORT_STATE_LOCK:
            st = _EXPORT_STATE.setdefault(db, {"checked_at": 0.0, "hint": "", "rechecked_at": 0.0})
            if now - st["checked_at"] < EXPORT_HEAL_RETRY_S:
                return False
            st["checked_at"] = now
        try:
            differing = self._export_differences(db)
            if differing == 0:
                self._run("sync", "--flush-only", "--force")
                log.info(
                    "[project_board] re-exported %s from the board database: br reported a sync "
                    "conflict, but the export and the database held the same cards (a br upgrade "
                    "reads the old export's timestamps differently)",
                    os.path.join(os.path.dirname(db), "issues.jsonl"),
                )
                with _EXPORT_STATE_LOCK:
                    st.update(hint="")
                return True
            if differing:
                hint = _export_conflict_copy(db, differing)
                with _EXPORT_STATE_LOCK:
                    first = not st["hint"]
                    st.update(hint=hint)
                if first:
                    log.warning("[project_board] %s", hint)
        except Exception:  # noqa: BLE001 — an export repair must never fail the write that triggered it
            log.warning("[project_board] could not check the card export after a br sync conflict", exc_info=True)
        return False

    # ── compaction: rebuild the store without long-archived cards (#872) ──────
    def _cold_archive_path(self) -> str:
        """``archive.jsonl`` beside the board db (the repo's ``.beads/`` if unresolved)."""
        db = self._store_db_path()
        return os.path.join(os.path.dirname(db) if db else os.path.join(self.repo or ".", ".beads"), PURGE_COLD_FILE)

    def _store_db_path(self) -> str | None:
        """The db file `br` uses for this board: the explicit ``db``, else the single
        ``*.db`` in the repo's ``.beads/`` (cwd discovery, see _ensure_workspace). None
        when that is ambiguous, so compaction never rebuilds a guessed file."""
        if self.db:
            return os.path.abspath(self.db if os.path.isabs(self.db) else os.path.join(self.repo or ".", self.db))
        beads = os.path.join(self.repo or ".", ".beads")
        try:
            dbs = [n for n in os.listdir(beads) if n.endswith(".db")]
        except OSError:
            return None
        return os.path.abspath(os.path.join(beads, dbs[0])) if len(dbs) == 1 else None

    @staticmethod
    def _compaction_plan(rows: list[dict], cutoff: float) -> tuple[set[str], set[str]]:
        """``(remove, keep)`` ids. Removable: closed, labeled ``archived``, closed before
        ``cutoff``, no ``idem:`` key (create-or-get finds cards by it). Kept: everything
        else, plus every card a kept card depends on, transitively, so no live edge points
        at a missing card. A removed card's own edges go with it."""
        by_id = {r["id"]: r for r in rows}
        remove: set[str] = set()
        for r in rows:
            labels = r.get("labels") or []
            if r.get("issue_type") not in PULLABLE_ISSUE_TYPES:
                continue  # feature/task cards only; epics, milestones and others stay
            if r.get("status") != "closed" or LABEL_ARCHIVED not in labels:
                continue
            if any(str(lbl).startswith(LABEL_IDEM_PREFIX) for lbl in labels):
                continue
            ts = _parse_closed_at(r.get("closed_at"))
            if ts is not None and ts <= cutoff:
                remove.add(r["id"])
        keep = set(by_id) - remove
        stack = list(keep)
        while stack:
            for dep in by_id[stack.pop()].get("dependencies") or []:
                dep_id = dep.get("depends_on_id") if isinstance(dep, dict) else None
                if dep_id in remove:
                    remove.discard(dep_id)
                    keep.add(dep_id)
                    stack.append(dep_id)
        return remove, keep

    def compact_store(
        self,
        purge_after_days: float = PURGE_AFTER_DAYS_DEFAULT,
        now: float | None = None,
        *,
        min_cards: int = COMPACT_MIN_CARDS,
        _retry: bool = True,
    ) -> list[str]:
        """Remove every archived card closed more than ``purge_after_days`` ago from the
        store by rebuilding it, and return the removed ids (oldest first); [] when off,
        below ``min_cards`` due, or on any failure (the live store is then untouched).

        Holds the process-wide `br` lock for the whole operation, so no `br` call in this
        process overlaps it. Steps: flush the db to issues.jsonl; plan from the jsonl; write
        the kept records to a staging ``.beads/`` beside the db; ``br init`` + ``br sync
        --import-only --rebuild`` there; require ``PRAGMA integrity_check`` = ok and the
        kept count; append every removed record, verbatim, to the cold archive; then swap
        the staged db and jsonl in by rename, with the whole live set (db, WAL, SHM,
        jsonl) moved aside first and restored as a unit if any step fails. A failed
        rebuild is not retried for COMPACT_RETRY_AFTER_S. Each cold-archive line is the
        card's raw issues.jsonl record. Removed cards leave ``include_archived`` and
        the retro; the cold archive is their only record."""
        if not purge_after_days or purge_after_days <= 0:
            return []
        failed_at = getattr(self, "_compact_failed_at", None)
        if failed_at is not None and time.time() - failed_at < COMPACT_RETRY_AFTER_S:
            return []  # a rebuild failed recently; don't repeat the staging work every sweep
        db = self._store_db_path()
        if not db or not os.path.exists(db):
            log.warning("[project_board] compaction skipped: can't resolve the board db file")
            return []
        beads = os.path.dirname(db)
        jsonl = os.path.join(beads, "issues.jsonl")
        cutoff = (time.time() if now is None else now) - float(purge_after_days) * 86400.0
        result = self._compact_locked(db, beads, jsonl, cutoff, min_cards)
        if result is _EXPORT_CONFLICT:
            # br refused the flush with a sync conflict. The re-baseline needs the br lock
            # the pass held, so it runs here, and the pass runs once more if it worked.
            if _retry and self._handle_export_conflict():
                return self.compact_store(purge_after_days, now, min_cards=min_cards, _retry=False)
            global _COMPACT_CONFLICT_LOGGED_AT
            if time.time() - _COMPACT_CONFLICT_LOGGED_AT >= EXPORT_HEAL_RETRY_S:
                _COMPACT_CONFLICT_LOGGED_AT = time.time()
                log.warning(
                    "[project_board] compaction skipped: br refused to export the cards (sync conflict); "
                    "it runs again once the export matches the database (see the store_export warning)"
                )
            return []
        return result

    def _compact_locked(self, db: str, beads: str, jsonl: str, cutoff: float, min_cards: int):
        """compact_store's body, all of it under the process `br` lock (no write can land
        between the flush and the swap). Returns the removed ids, [] on skip or failure, or
        ``_EXPORT_CONFLICT`` when br refused the flush with a sync conflict."""
        with _br_lock():
            flush = _run_br_process(
                [BR, "sync", "--flush-only", "--db", db, "--actor", self.actor], cwd=beads, args=("sync",)
            )
            if flush.returncode != 0 or not os.path.exists(jsonl):
                if _EXPORT_FAIL_RE.search((flush.stderr or "") + (flush.stdout or "")):
                    return _EXPORT_CONFLICT
                log.warning(
                    "[project_board] compaction skipped: `br sync --flush-only` failed: %s", (flush.stderr or "")[:200]
                )
                return []
            lines: list[str] = []
            rows: list[dict] = []
            with open(jsonl, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        lines.append(line.rstrip("\n"))
                        rows.append(json.loads(line))
            remove, keep = self._compaction_plan(rows, cutoff)
            if len(remove) < max(1, int(min_cards)):
                return []
            prefix = self._issue_prefix(db)
            if not prefix:
                log.warning("[project_board] compaction skipped: no issue_prefix in %s", db)
                return []
            stage = os.path.join(beads, f".compact-{os.getpid()}-{int(time.time())}")
            stage_beads = os.path.join(stage, ".beads")
            stage_db = os.path.join(stage_beads, os.path.basename(db))
            cold = os.path.join(beads, PURGE_COLD_FILE)
            cold_start = None
            aside: list[tuple[str, str]] = []
            try:
                os.makedirs(stage_beads)
                with open(os.path.join(stage_beads, "issues.jsonl"), "w", encoding="utf-8") as fh:
                    for row, line in zip(rows, lines):
                        if row["id"] in keep:
                            fh.write(line + "\n")
                for cmd in (
                    [BR, "init", "--prefix", prefix, "--db", stage_db, "--actor", self.actor],
                    [BR, "sync", "--import-only", "--rebuild", "--db", stage_db, "--actor", self.actor],
                ):
                    proc = _run_br_process(cmd, cwd=stage, args=(cmd[1],))
                    if proc.returncode != 0:
                        raise BoardError(f"`br {cmd[1]}` failed in the staging store: {(proc.stderr or '')[:200]}")
                self._verify_rebuilt(stage_db, len(keep))
                with open(cold, "a", encoding="utf-8") as fh:
                    cold_start = fh.tell()
                    for row, line in zip(rows, lines):
                        if row["id"] in remove:
                            fh.write(line + "\n")
                # Move the WHOLE live set aside (db, its WAL/SHM, the jsonl) before anything
                # new lands, so a failure part-way restores the old set as one unit and an
                # old WAL never sits beside a new db.
                for path in (db + "-wal", db + "-shm", db, jsonl):
                    if os.path.exists(path):
                        os.replace(path, path + ".compact-old")
                        aside.append((path + ".compact-old", path))
                os.replace(stage_db, db)
                os.replace(os.path.join(stage_beads, "issues.jsonl"), jsonl)
            except Exception:
                if aside:
                    # Drop whatever new file landed, then put every original back.
                    for _moved, original in aside:
                        with contextlib.suppress(OSError):
                            os.unlink(original)
                for moved, original in aside:
                    with contextlib.suppress(OSError):
                        os.replace(moved, original)
                self._compact_failed_at = time.time()
                if cold_start is not None:
                    with contextlib.suppress(OSError), open(cold, "r+b") as fh:
                        fh.truncate(cold_start)
                log.warning("[project_board] compaction failed; the live store is untouched", exc_info=True)
                return []
            finally:
                shutil.rmtree(stage, ignore_errors=True)
            for moved, _original in aside:
                with contextlib.suppress(OSError):
                    os.unlink(moved)
        self._compact_failed_at = None
        work_snapshot.mark_stale()
        with contextlib.suppress(Exception):
            from . import read_cache

            read_cache.note_shared_write()
        order = {r["id"]: (_parse_closed_at(r.get("closed_at")) or 0.0) for r in rows}
        return sorted(remove, key=lambda fid: (order[fid], fid))

    @staticmethod
    def _issue_prefix(db: str) -> str:
        import sqlite3

        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                row = con.execute("select value from config where key = 'issue_prefix'").fetchone()
            finally:
                con.close()
        except sqlite3.Error:
            return ""
        return str(row[0]) if row and row[0] else ""

    @staticmethod
    def _verify_rebuilt(db: str, expected: int) -> None:
        """The staged db must pass ``integrity_check`` and hold exactly the kept records,
        with its WAL checkpointed into the file so the rename carries everything."""
        import sqlite3

        con = sqlite3.connect(db)
        try:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            report = [str(r[0]) for r in con.execute("PRAGMA integrity_check(1000)").fetchall()]
            count = con.execute("select count(*) from issues").fetchone()[0]
        finally:
            con.close()
        # `br`'s engine leaves unused pages out of the freelist ("Page N: never used"):
        # wasted space, no data at risk, and br 0.1.x does it even in a brand-new db.
        # Anything else (a row out of order, a missing index entry) is corruption.
        lines = [ln for r in report for ln in r.splitlines() if ln.strip()]
        problems = [ln for ln in lines if ln != "ok" and ln != "*** in database main ***" and not _NEVER_USED.match(ln)]
        if not lines or problems:
            raise BoardError(f"rebuilt store failed integrity_check: {problems[:3] or report[:3]}")
        if count != expected:
            raise BoardError(f"rebuilt store holds {count} issue(s), expected {expected}")
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                if os.path.exists(db + suffix) and os.path.getsize(db + suffix) == 0:
                    os.unlink(db + suffix)

    def _work_location_hold_reason(self, fid: str, reason: str, feature: dict) -> str:
        try:
            return work_locations.hold_reason(reason, feature.get("work_locations") or {})
        except ValueError as exc:
            raise BoardError(f"{fid}: {exc}") from exc

    # ── Blocked flag (not a lane) ─────────────────────────────────────────────
    def flag_blocked(
        self, fid: str, reason: str, category: str = "", *, automatic: bool = False, audit_actor: str = "board-loop"
    ) -> dict:
        """Flag a feature blocked, recording WHY in two places: the human-readable
        ``blocked: <reason>`` comment, and — when the caller classified it — a single
        replaced ``blocked-class:<category>`` label the projection can read without a
        per-card ``br show``. That class is what lets the sweep auto-clear a block that
        is merely transient instead of leaving every failure to die identically.

        ``automatic`` is reserved for loop failure diagnostics: their hashes/branches
        describe failures, not a request to preserve unpushed work. Explicit holds
        (including loop-requested holds) retain location validation by default.
        Category alone never exempts a hold from validation."""
        f = self._require(fid)
        # Clear the assignee with the block: `br update --claim` rejects an already-
        # assigned bead, so a later reset-to-ready would be SILENTLY un-claimable (the
        # loop ticks forever, never claims, logs nothing). A blocked feature is terminal
        # until requeued, so dropping the assignee here is safe — and lets a requeue
        # (`--status open --add-label ready`) be re-claimed without a manual unassign.
        #
        # NOT for a task (#217/#333): there the assignee is the DISPATCH TARGET, not a
        # claim marker, so clearing it means an unblocked task can never be driven again
        # — it parks "awaiting unassigned delivery" forever. Same carve-out requeue owes.
        from .failures import classify

        args = ["update", fid, "--add-label", LABEL_BLOCKED]
        if f.get("issue_type") != LABEL_TASK:
            args += ["--assignee", ""]
        cls = str(category or "").strip() or classify(reason).category
        cls = cls.lower().replace("_", "-")
        # A TERMINAL block must say why (#414). Terminal means the sweep will never
        # auto-clear it, so the card is human-only recoverable — and with no reason there
        # is nothing to check, nothing to disprove, and no coder can clear it. Observed
        # live: three cards sat terminal with an empty reason, one of them for work that
        # had already shipped, and the same work was re-implemented from scratch because
        # the card's own explanation was unreachable.
        #
        # A TRANSIENT block stays lenient on purpose: the sweep clears it on its own, so a
        # missing reason costs a retry rather than a permanent park.
        if cls == AGENT_HOLD_CLASS and not str(reason or "").strip():
            raise BoardError(f"{fid}: an agent hold needs a reason — release it explicitly with board_unblock_feature")
        if cls == "terminal" and not str(reason or "").strip():
            raise BoardError(
                f"{fid}: a terminal block needs a reason — it is never auto-cleared, so "
                "without one no coder can act on it and the card parks forever. Say what is "
                "blocking it. (A block set by hand is always terminal: the sweep never lifts one.)"
            )
        want = f"{LABEL_BLOCKED_CLASS_PREFIX}{cls}" if cls else ""
        for prior in f.get("labels") or []:  # replace, never accumulate (the `gens:` pattern)
            # ONLY a prior class that differs. `br` applies --remove-label AFTER
            # --add-label, so emitting both for the SAME value nets to removed: a card
            # re-blocked for the same reason silently lost its class, read as
            # `unclassified` on the next sweep, and was escalated to a human instead of
            # taking the retry it had left. Verified against br 0.2.16.
            if prior.startswith(LABEL_BLOCKED_CLASS_PREFIX) and prior != want:
                args += ["--remove-label", prior]

        if cls:
            args += ["--add-label", f"{LABEL_BLOCKED_CLASS_PREFIX}{cls}"]
        # The REASON first, and not through the best-effort `comment()` (#404, #414). That
        # one swallows a failed write — a stall included — so the label landed while its
        # `blocked: <reason>` comment did not: a block with no reason, the exact state #414
        # forbids. Written first and allowed to raise, a failure leaves the card UNblocked
        # with the caller told, never blocked without saying why.
        if not automatic:
            reason = self._work_location_hold_reason(fid, reason, f)
        if reason:
            self._run("comments", "add", fid, _actor_comment(f"blocked: {reason}", audit_actor))
        self._run(*args)
        return self.get_feature(fid)

    @after_transition
    def clear_blocked(self, fid: str, *, audit_actor: str = "board-loop") -> dict:
        """Clear the ``blocked`` flag so a feature can be re-dispatched, and the block's
        CLASS with it, whatever the class.

        A class describes a block. Only the ``dispatch-infra`` one (#339) and the
        ``too-wide`` one (#378) used to be dropped. Every other class outlived its block
        and read back as ``blocked_class: terminal`` on a card that was ready, a state that
        does not exist; that was the false signal on bd-p8ft in #401. Nothing reads a class
        off an unblocked card. The self-heal sweep and its unblock-retry budget read only
        blocked cards, a re-block stamps its own class, and the retro mines comments, not
        labels. So the class goes, and the one this block carried is kept where history
        belongs: on this unblock's own audit comment.

        The card's escalation posture is left UNTOUCHED, and deliberately so (#339): the
        loop never climbs a tier on a pre-model failure (``store.escalate`` is not called
        on that path), so every ``tier:`` label present at a dispatch-infra block was
        earned BEFORE the incident by real model-capability work. Removing them would
        silently restart a card that had legitimately escalated on its lower
        difficulty-selected model and repeat the work that already failed there — the
        exact regression the first cut introduced. A card that never escalated carries no
        ``tier:`` label, so it still starts at its difficulty-selected tier on the next
        build; the ladder stays a model-capability record, and no block class adds to it.

        A card the loop PARKED as ``too-wide`` (#378) also gets its timeout count reset:
        unblocking one is a deliberate retry — after raising ``coder_timeout_s``, or
        narrowing the card by hand — and with the count still at the threshold its very
        next timeout would park it again at once. ONLY that class resets it: the blocked
        sweep's self-heal clears blocks too, and resetting there would stop a one-coder
        board's timeouts from ever adding up. (The loop's in-process copy of the count is
        dropped separately, by the unblock verbs: ``loop.forget_timeout_count``.)"""
        from .failures import TOO_WIDE_CLASS

        f = self._require(fid)
        labels = [str(label) for label in f.get("labels") or []]
        classes = [label for label in labels if label.startswith(LABEL_BLOCKED_CLASS_PREFIX)]
        args = ["update", fid, "--remove-label", LABEL_BLOCKED]
        for label in classes:
            args += ["--remove-label", label]
        if f"{LABEL_BLOCKED_CLASS_PREFIX}{TOO_WIDE_CLASS}" in classes:
            for label in labels:
                if label.startswith(f"{LABEL_BUDGET_PREFIX}timeout:"):
                    args += ["--remove-label", label]
        self._run(*args)
        note = "unblocked — cleared " + ", ".join(classes) if classes else "unblocked"
        self.comment(fid, _actor_comment(note, audit_actor))
        return self.get_feature(fid)

    # ── merge-hold: the operator's per-card auto-merge veto (#532) ─────────────
    def set_merge_hold(
        self, fid: str, reason: str, *, actor: str = "", until="", audit_actor: str = "board-loop"
    ) -> dict:
        """Place the operator's per-card merge veto (``LABEL_MERGE_HOLD``) so the
        auto-merge edge holds this card for a HUMAN even when every gate is green — a
        console layout change, a risky migration the operator wants to QA by hand.

        Valid in ANY non-terminal state (backlog / ready / in_progress / in_review /
        blocked) so a hold can be set BEFORE the card is ever dispatched; refuses a
        done/cancelled card (the merge edge is already behind it) and an unknown id
        (``_require`` → ``unknown feature``), altering NOTHING in either case. ``reason``
        is required — a veto with no stated reason is unauditable. IDEMPOTENT: a card
        already held returns ok with NO second audit comment.

        ``until`` (#676) is the hold's checkable release condition: comma-separated
        `waits_for` gate specs (``pr:``, ``release:``, ``npm:`` — gates.py's grammar),
        stored canonically as ``merge-hold-until:`` notes lines. A spec that does not parse
        refuses the call with the parse error and changes nothing. ``release_merge_hold``
        then refuses to lift the hold while any of them is unmet. Re-holding a held card
        that has (or is given) an ``until`` REPLACES its reason and ``until`` with one
        ``merge-hold updated:`` audit comment recording old → new; identical values stay a
        no-op. A re-hold with no ``until`` keeps the stored condition (#856) — only its
        reason can change; release the hold to drop the condition. A plain re-hold (no
        ``until`` before or after) is the no-op it always was.
        The update runs the fresh hold's work-location gate too (``_work_location_hold_reason``):
        a new reason citing an unrecorded SHA/branch is refused before any write.

        The merge edge itself is untouched: ``merge_posture`` / the loop's
        ``_auto_merge_blockers`` already read the label back as ``merge-hold (operator
        veto)`` — this is only the setter that was missing (nobody but a human running
        ``br label add`` could place one). ``actor`` names who set it for the audit
        trail, defaulting to the store actor."""
        reason = str(reason or "").strip()
        if not reason:
            raise BoardError(f"{fid}: a merge-hold needs a reason — say why this card must be merged by hand")
        # Parse BEFORE any read or write: a bad spec is refused by name, the card untouched.
        try:
            specs = publish_gates.normalize_specs(until)
        except publish_gates.GateSpecError as exc:
            raise BoardError(f"{fid}: merge-hold until: {exc}") from None
        f = self._require(fid)  # unknown id → BoardError; nothing changed
        state = f.get("board_state")
        if state in _TERMINAL_STATES:
            raise BoardError(
                f"{fid} is {state} — merge-hold vetoes the auto-merge edge, which a {state} card is already past"
            )
        who = str(actor or self.actor or "operator").strip() or "operator"
        stored_specs = list(f.get("merge_hold_until_specs") or [])
        if LABEL_MERGE_HOLD in (f.get("labels") or []):
            old_reason = str(f.get("merge_hold_reason") or "")
            if not specs:
                # No `until` on a re-hold KEEPS the stored condition (#856): a retry or a
                # reason edit must never silently strip it. Releasing clears it.
                specs = stored_specs
            if not specs and not stored_specs:
                return f  # a plain re-hold — idempotent, no duplicate comment (#532)
            if specs == stored_specs and reason == old_reason:
                return f  # identical condition — idempotent, no comment
            # The same git-evidence gate as a fresh hold: a reason citing a SHA/branch with no
            # recorded work location is refused BEFORE any write, and the audit snapshots
            # the resolved work-location context exactly as `merge-hold set:` does.
            reason_text = self._work_location_hold_reason(fid, reason, f)
            changes = []
            if reason != old_reason:
                changes.append(f"reason {old_reason or '(not recorded)'!r} → {reason!r}")
            if specs != stored_specs:
                changes.append(f"until {', '.join(stored_specs) or '(none)'} → {', '.join(specs) or '(none)'}")
            # The audit FIRST (allowed to raise): never a changed condition with no record.
            context = reason_text[len(reason) :] if reason_text.startswith(reason) else ""
            self._run(
                "comments",
                "add",
                fid,
                _actor_comment("merge-hold updated: " + "; ".join(changes) + context, audit_actor),
                actor=who,
            )
            self._run("update", fid, f"--notes={self._merge_hold_notes(f, specs, reason)}", actor=who)
            return self.get_feature(fid)
        reason_text = self._work_location_hold_reason(fid, reason, f)
        args = ["update", fid, "--add-label", LABEL_MERGE_HOLD]
        if specs or stored_specs or f.get("merge_hold_reason"):
            # Write the condition (or clear a stale one left under no label) in the SAME
            # update as the label, so a hold never goes live with someone else's `until`.
            args.append(f"--notes={self._merge_hold_notes(f, specs, reason)}")
        comment = f"merge-hold set: {reason_text}"
        if specs:
            comment += f" (until {', '.join(specs)})"
        # The REASON first (as flag_blocked does), and allowed to raise: a failed write
        # leaves the card UN-held with the caller told, never held with no audit trail.
        self._run("comments", "add", fid, _actor_comment(comment, audit_actor), actor=who)
        self._run(*args, actor=who)
        return self.get_feature(fid)

    @staticmethod
    def _merge_hold_notes(f: dict, specs, reason: str) -> str:
        """The bead ``notes`` of projection ``f`` with its merge-hold condition replaced
        by ``specs`` / ``reason`` (#676) — every other structured line carried forward."""
        return _render_notes(
            f.get("files_to_modify"),
            str(f.get("source_issue") or ""),
            f.get("requirements") or (),
            f.get("waits_for") or (),
            f.get("origin_session") or "",
            waits_on_decisions=f.get("waits_on_decisions") or (),
            merge_hold_until=list(specs or ()),
            merge_hold_reason=reason if specs else "",
        )

    def release_merge_hold(
        self, fid: str, *, actor: str = "", force: bool = False, token: str = "", audit_actor: str = "board-loop"
    ) -> dict:
        """Lift the operator's merge veto (``LABEL_MERGE_HOLD``) — the inverse of
        ``set_merge_hold`` (#532). Removes the label and records a ``merge-hold released``
        audit comment, so the auto-merge edge can resume for this card.

        A hold with an ``until`` condition (#676) is checked first: every spec is
        evaluated live (``gates.evaluate(force=True)``; a check that errors counts as
        unmet). Any unmet spec refuses the release with a BoardError naming each one, and
        the hold stays. ``force=True`` releases anyway, and the audit comment marks the
        override and lists the unmet specs. Releasing clears the stored condition.
        ``token`` is the npm token for an ``npm:`` spec on a private package.

        Refuses an unknown id (``_require``). IDEMPOTENT: a card that is NOT held returns
        ok with no comment. ``actor`` names who lifted it, defaulting to the store actor."""
        f = self._require(fid)  # unknown id → BoardError; nothing changed
        if LABEL_MERGE_HOLD not in (f.get("labels") or []):
            return f  # not held — idempotent, no comment
        who = str(actor or self.actor or "operator").strip() or "operator"
        specs = list(f.get("merge_hold_until_specs") or [])
        unmet: list[dict] = []
        if specs:

            def _resolve(cid):
                try:
                    return self.get_feature(cid)
                except Exception:  # noqa: BLE001 — an unreadable card is "not found", never a crash
                    return None

            results = publish_gates.evaluate(specs, token=token, force=True, resolve_card=_resolve)
            unmet = [r for r in results if not r.get("met")]
            if unmet and not force:
                raise BoardError(
                    f"{fid}: merge-hold is held until {', '.join(specs)} — still unmet: "
                    + "; ".join(_unmet_gate_text(r) for r in unmet)
                    + ". The hold stays; release it once the condition is met, or pass force=true to override."
                )
        args = ["update", fid, "--remove-label", LABEL_MERGE_HOLD]
        if specs or f.get("merge_hold_reason"):
            args.append(f"--notes={self._merge_hold_notes(f, (), '')}")
        # Drop the label FIRST: if the audit comment then fails the card is correctly
        # released (never a "released" note sitting over a label that is still present).
        self._run(*args, actor=who)
        if unmet:
            note = (
                "merge-hold released (override: force=true; unmet: "
                + "; ".join(_unmet_gate_text(r) for r in unmet)
                + ")"
            )
        elif specs:
            note = f"merge-hold released (until met: {', '.join(specs)})"
        else:
            note = "merge-hold released"
        self._run("comments", "add", fid, _actor_comment(note, audit_actor), actor=who)
        return self.get_feature(fid)

    def set_worktree_hold(self, fid: str, reason: str, *, actor: str = "", audit_actor: str = "board-loop") -> dict:
        """Hold a non-terminal card's worktree for manual branch edits (#754).

        Require an audit reason before adding the label. Repeated sets are no-ops;
        unknown and terminal cards are rejected without changing them.
        """
        reason = str(reason or "").strip()
        if not reason:
            raise BoardError(f"{fid}: a worktree-hold needs a reason — say why this worktree must be left alone")
        f = self._require(fid)
        state = f.get("board_state")
        if state in _TERMINAL_STATES:
            raise BoardError(f"{fid} is {state} — cannot place a worktree-hold on a terminal card")
        if LABEL_WORKTREE_HOLD in (f.get("labels") or []):
            return f
        who = str(actor or self.actor or "operator").strip() or "operator"
        # A failed audit write must never leave a hold with no recorded reason.
        self._run("comments", "add", fid, _actor_comment(f"worktree-hold set: {reason}", audit_actor), actor=who)
        self._run("update", fid, "--add-label", LABEL_WORKTREE_HOLD, actor=who)
        return self.get_feature(fid)

    def release_worktree_hold(self, fid: str, *, actor: str = "", audit_actor: str = "board-loop") -> dict:
        """Release a worktree hold with an audit comment; unheld cards are no-ops.

        Like release_merge_hold, unknown ids are rejected and terminal cards may
        be released. Actor attribution defaults to the store actor.
        """
        f = self._require(fid)
        if LABEL_WORKTREE_HOLD not in (f.get("labels") or []):
            return f
        who = str(actor or self.actor or "operator").strip() or "operator"
        # Remove first so a failed update cannot leave a misleading release note.
        self._run("update", fid, "--remove-label", LABEL_WORKTREE_HOLD, actor=who)
        self._run("comments", "add", fid, _actor_comment("worktree-hold released", audit_actor), actor=who)
        return self.get_feature(fid)

    # ── escalation ladder (D10) — mechanical; the *policy* (whether to climb at
    #    all) lives in the loop, which only escalates when distinct per-tier coders
    #    are configured. With a single coder these are simply never called, so a
    #    one-ACP-agent setup writes no tier/attempt labels (difficulty stays purely
    #    optional metadata). ───────────────────────────────────────────────────────
    def _difficulty_tiers(self, feature: dict | None = None) -> dict:
        """The resolved difficulty→tier map that applies to ``feature``.

        A `projects.<name>.difficulty_tiers` override wins over the board-level map for that
        project's cards (bd-l8sqf): when ``feature`` names a project that declared one, its
        pre-resolved map is returned; otherwise the board-level ``difficulty_tiers`` applies.
        Both are already merged onto the built-in DIFFICULTY_TIER, so the result always covers
        every difficulty. ``__init__`` always sets both attributes; the ``getattr`` fallbacks
        only matter for a board built via ``object.__new__`` (a test idiom that skips
        ``__init__``), which before these maps lived on the instance read the module global."""
        per_project = getattr(self, "_project_difficulty_tiers", None) or {}
        if feature is not None and per_project:
            name = str(feature.get("project") or "").strip() or getattr(self, "default_project", "")
            if name in per_project:
                return per_project[name]
        return getattr(self, "difficulty_tiers", None) or DIFFICULTY_TIER

    def initial_tier(self, fid: str) -> str:
        f = self._require(fid)
        return self._difficulty_tiers(f).get(f.get("difficulty", ""), "standard")

    def current_tier(self, fid: str) -> str:
        """The highest tier this feature has been tried at (from `tier:` labels),
        else its difficulty-derived initial tier."""
        f = self._require(fid)
        present = [canonical_tier(l.split(":", 1)[1]) for l in f.get("labels") or [] if l.startswith("tier:")]
        idxs = [TIER_LADDER.index(t) for t in present if t in TIER_LADDER]
        return TIER_LADDER[max(idxs)] if idxs else self._difficulty_tiers(f).get(f.get("difficulty", ""), "standard")

    def escalate(self, fid: str, reason: str) -> str | None:
        """Record the failed attempt at the current tier and advance to the next
        rung. Returns the new tier, or None if already at the top (caller blocks)."""
        cur = self.current_tier(fid)
        self.record_attempt(fid, tier=cur, outcome=reason)
        nxt = self.next_tier(cur)
        if nxt:
            self._run("update", fid, "--add-label", f"tier:{nxt}")
        return nxt

    def record_attempt(self, fid: str, *, tier: str, outcome: str) -> dict:
        """Log an attempt (tier + outcome) as labels — `attempt:N` counts the tries;
        the loop reads these to walk standard→reasoning→advanced and stop at the top."""
        f = self._require(fid)
        tier = canonical_tier(tier)
        n = len([a for a in f.get("attempts", [])]) + 1
        self._run("update", fid, "--add-label", f"attempt:{n}", "--add-label", f"tier:{tier}")
        self.comment(fid, f"attempt {n} (tier={tier}): {outcome}")
        return self.get_feature(fid)

    def next_tier(self, current: str) -> str | None:
        """The next rung up the ladder, or None at the top (→ caller blocks)."""
        try:
            i = TIER_LADDER.index(canonical_tier(current))
        except ValueError:
            return TIER_LADDER[0]
        return TIER_LADDER[i + 1] if i + 1 < len(TIER_LADDER) else None

    # ── coder.solve() cost accounting (ADR 0064 P2 board seam) ────────────────
    def record_gens_spent(self, fid: str, n: int) -> dict:
        """Accumulate `n` more generations `coder.solve()` spent on this feature onto
        its `gens:<total>` label — a single, replaced label so `portfolio_rollup` (the
        PM tier) can read the running cost without raw reads, per the ADR's cost-v1
        ethos. Called once per `solve()` run, win or lose (a failed search still spent
        gens). Best-effort in the sense that a `br` hiccup here must never fail the
        build the way a missing PR would — callers should treat it as fire-and-forget."""
        f = self._require(fid)
        total = int(f.get("gens_spent", 0)) + max(0, int(n))
        args = ["update", fid]
        args += replace_prefixed_label_args(f.get("labels"), LABEL_GENS_PREFIX, f"{LABEL_GENS_PREFIX}{total}")
        self._run(*args)
        return self.get_feature(fid)

    # ── verified-candidate salvage record (#91) ───────────────────────────────
    def record_verified_candidate(self, fid: str, *, branch: str, sha: str, worktree: str) -> dict:
        """Persist the verified candidate's identity — a single, replaced
        `verified:<sha>` label (the `gens:` pattern) plus a comment carrying the full
        {branch, sha, worktree} — written at coder_seam's verify boundary so a crash
        between verify and open_pr can salvage the already-test-passing build instead
        of rebuilding fresh. Fire-and-forget like record_gens_spent: a `br` hiccup
        here must never fail a build whose tests already passed."""
        f = self._require(fid)
        args = ["update", fid]
        args += replace_prefixed_label_args(f.get("labels"), LABEL_VERIFIED_PREFIX, f"{LABEL_VERIFIED_PREFIX}{sha}")
        self._run(*args)
        self.comment(fid, f"verified candidate: branch={branch} sha={sha} worktree={worktree}")
        return self.get_feature(fid)

    def record_branch_slug(self, fid: str, slug: str) -> dict:
        """Record the card's branch slug (#716) — the `slug:<slug>` label, written once.

        Idempotent, and never overwrites: a card that already carries a `slug:` label keeps
        it (whatever value is offered) and nothing is written, because the branch it names
        is the one its PR, worktree and pushed commits live on. A value that is not a valid
        slug (``[a-z0-9-]``, at most 40 chars) raises ``BoardError`` rather than landing a
        label no branch could be rebuilt from."""
        slug = str(slug or "")
        if len(slug) > _BRANCH_SLUG_MAX or not _BRANCH_SLUG_RE.match(slug):
            raise BoardError(f"not a branch slug: {slug!r}")
        f = self._require(fid)
        if any(str(l).startswith(LABEL_BRANCH_SLUG_PREFIX) for l in f.get("labels") or []):
            return f
        args = ["update", fid]
        args += replace_prefixed_label_args(
            f.get("labels"), LABEL_BRANCH_SLUG_PREFIX, f"{LABEL_BRANCH_SLUG_PREFIX}{slug}"
        )
        self._run(*args)
        return self.get_feature(fid)

    def clear_verified_candidate(self, fid: str) -> dict:
        """Drop the `verified:` salvage record — the crash window it covers has closed
        (the PR opened) or the record failed its recovery checks (worktree/sha drift),
        so it must not linger to confuse a later recovery. No-op without the label."""
        f = self._require(fid)
        stale = [l for l in f.get("labels") or [] if l.startswith(LABEL_VERIFIED_PREFIX)]
        if not stale:
            return f
        args = ["update", fid]
        for label in stale:
            args += ["--remove-label", label]
        self._run(*args)
        return self.get_feature(fid)

    # ── shutdown-resume record (stranded work a restart interrupted) ──────────
    def record_stranded_work(self, fid: str, *, ref: str, sha: str) -> dict:
        """Persist where a shutdown saved this card's mid-dispatch work — a single,
        replaced `stranded:<sha>` label plus a `stranded resume: ref=… sha=…` comment
        naming the branch (the `verified:` pattern). Boot recovery reads it to resume
        the card from that commit instead of rebuilding fresh. Best-effort for callers:
        a `br` hiccup here costs only the resume, never the saved work."""
        f = self._require(fid)
        args = ["update", fid]
        args += replace_prefixed_label_args(f.get("labels"), LABEL_STRANDED_PREFIX, f"{LABEL_STRANDED_PREFIX}{sha}")
        self._run(*args)
        self.comment(fid, f"{STRANDED_RESUME_PREFIX} ref={ref} sha={sha}")
        return self.get_feature(fid)

    def clear_stranded_work(self, fid: str) -> dict:
        """Drop the `stranded:` resume record — the card opened a PR, was cancelled, or
        the record failed recovery's checks (branch gone, moved or diverged). The
        `stranded/…` branch is left alone. No-op without the label."""
        f = self._require(fid)
        stale = [l for l in f.get("labels") or [] if str(l).startswith(LABEL_STRANDED_PREFIX)]
        if not stale:
            return f
        args = ["update", fid]
        for label in stale:
            args += ["--remove-label", label]
        self._run(*args)
        return self.get_feature(fid)

    # ── merged-state verify stamp (#131) ──────────────────────────────────────
    def record_merged_verified(self, fid: str, sha: str) -> dict:
        """Stamp the origin/<base> sha the in_review verdict was verified against
        (#131) — a single, replaced `merged-verified:<sha>` label (the `gens:`
        pattern), written by the merge-poll reconciler after the gate passed on
        the MERGED state (branch tip + that base commit). Fire-and-forget like
        record_gens_spent: a `br` hiccup here must never fail the reconcile (the
        next poll just re-verifies)."""
        f = self._require(fid)
        args = ["update", fid]
        args += replace_prefixed_label_args(
            f.get("labels"), LABEL_MERGED_VERIFIED_PREFIX, f"{LABEL_MERGED_VERIFIED_PREFIX}{sha}"
        )
        self._run(*args)
        return self.get_feature(fid)

    # ── CI rerun stamp (#487) ─────────────────────────────────────────────────
    def record_ci_rerun(self, fid: str, head: str = "", n: int = 1) -> dict:
        """Stamp the PR head whose failed CI jobs were rerun, and how many times (#487) —
        a single, replaced ``ci-rerun:<sha>:<n>`` label (the ``merged-verified:`` pattern),
        SHORT-abbreviated for beads' 50-char label cap. ``head=""`` CLEARS the stamp (the
        rerun came back green, or the head moved on). No-op when there is nothing to change,
        so a green poll never burns a ``br`` write."""
        f = self._require(fid)
        labels = f.get("labels") or []
        short = str(head or "").strip()[:SHORT_SHA_LEN]
        if short:
            args = replace_prefixed_label_args(
                labels, LABEL_CI_RERUN_PREFIX, f"{LABEL_CI_RERUN_PREFIX}{short}:{max(1, int(n))}"
            )
        else:
            args = [a for l in labels if str(l).startswith(LABEL_CI_RERUN_PREFIX) for a in ("--remove-label", str(l))]
        if not args:
            return f
        self._run("update", fid, *args)
        return self.get_feature(fid)

    # ── signed external result stamp (#767) ───────────────────────────────────
    def record_external_result(self, fid: str, kind: str, head: str = "") -> dict:
        """Stamp the PR head a signed ``/ci`` or ``/review`` result was applied at (#767)
        — a single, replaced ``ext-ci:<sha>`` / ``ext-rv:<sha>`` label. ``head=""`` CLEARS
        it (the result was stamped but then could not be applied). No-op when nothing
        changes."""
        prefix = LABEL_EXTERNAL_RESULT_PREFIX[kind]
        f = self._require(fid)
        labels = f.get("labels") or []
        short = str(head or "").strip()[:SHORT_SHA_LEN]
        if short:
            args = replace_prefixed_label_args(labels, prefix, f"{prefix}{short}")
        else:
            args = [a for l in labels if str(l).startswith(prefix) for a in ("--remove-label", str(l))]
        if not args:
            return f
        self._run("update", fid, *args)
        return self.get_feature(fid)

    # ── review-verdict head stamp (#328) ──────────────────────────────────────
    def record_reviewed_head(self, fid: str, sha: str) -> dict:
        """Stamp the PR head sha the active review verdict was rendered against (#328)
        — a single, replaced `reviewed-head:<sha>` label (the `merged-verified:`
        pattern). The merge-poll reconciler compares it against the live PR head to tell
        a stale `changes-requested` verdict (an external/human push moved the head out
        from under it) from a still-current one, and re-arms the review gate ONLY on a
        demonstrable mismatch. Passing ``sha=""`` CLEARS the stamp (a clean verdict pins
        no head; a missing stamp fails the reconcile CLOSED, so the rejection stands).
        Fire-and-forget like record_merged_verified: a `br` hiccup here must never fail
        the gate that landed the verdict — the next poll simply re-reads."""
        f = self._require(fid)
        args = ["update", fid]
        for stale in [l for l in f.get("labels") or [] if l.startswith(LABEL_REVIEWED_HEAD_PREFIX)]:
            args += ["--remove-label", stale]
        if sha:
            args += ["--add-label", f"{LABEL_REVIEWED_HEAD_PREFIX}{sha}"]
        self._run(*args)
        return self.get_feature(fid)

    def record_board_draft(self, fid: str, on: bool) -> dict:
        """Set or clear the `board-draft` label (#691): the loop opened this card's PR as a
        draft and will mark it ready when its own review gate is clean. Fire-and-forget at
        the call sites: a `br` hiccup leaves the PR a draft, which the merge edge already
        names as a blocker (`draft (run gh pr ready)`), never a silent merge."""
        f = self._require(fid)
        has = LABEL_BOARD_DRAFT in (f.get("labels") or [])
        if on and not has:
            self._run("update", fid, "--add-label", LABEL_BOARD_DRAFT)
        elif not on and has:
            self._run("update", fid, "--remove-label", LABEL_BOARD_DRAFT)
        return self.get_feature(fid)

    def record_gh_merge_hold(self, fid: str, on: bool) -> dict:
        """Set or clear the `gh-merge-hold` marker (bd-t266a): the board added the GitHub
        PR's `merge-hold` label, so it may remove it when the bead hold is released."""
        f = self._require(fid)
        has = LABEL_GH_MERGE_HOLD in (f.get("labels") or [])
        if on and not has:
            self._run("update", fid, "--add-label", LABEL_GH_MERGE_HOLD)
        elif not on and has:
            self._run("update", fid, "--remove-label", LABEL_GH_MERGE_HOLD)
        return self.get_feature(fid)

    # ── loop fix-budget persistence (#259) ────────────────────────────────────
    def record_budget(self, fid: str, kind: str, n: int) -> dict:
        """Persist one loop re-dispatch counter as the single, replaced
        `budget:<kind>:<n>` label (the `gens:` pattern) — the durable half of the
        loop's bounded fix budgets: a freshly constructed loop derives the count
        back from this label, so an exhausted budget still blocks after a process
        restart instead of silently re-arming. Fire-and-forget at the call sites,
        like record_gens_spent: a `br` hiccup here must never fail the edge that
        spent the budget (the in-memory cache still carries it for this process)."""
        f = self._require(fid)
        prefix = f"{LABEL_BUDGET_PREFIX}{kind}:"
        args = ["update", fid]
        args += replace_prefixed_label_args(f.get("labels"), prefix, f"{prefix}{max(0, int(n))}")
        self._run(*args)
        return self.get_feature(fid)

    def clear_budgets(self, fid: str, kinds=None) -> dict:
        """Drop persisted fix-budget labels — EVERY `budget:` label when ``kinds``
        is None (the merge/closed terminal edges: a requeued card starts with full
        budgets), or just the named kinds (a tier climb resets only its per-tier
        budgets; a gate-passed edge only the pre-PR ones). No-op without a matching
        label, so the routine reset edges never burn a `br` write per poll."""
        f = self._require(fid)
        prefixes = [LABEL_BUDGET_PREFIX] if kinds is None else [f"{LABEL_BUDGET_PREFIX}{k}:" for k in kinds]
        stale = [l for l in f.get("labels") or [] if any(l.startswith(p) for p in prefixes)]
        if not stale:
            return f
        args = ["update", fid]
        for label in stale:
            args += ["--remove-label", label]
        self._run(*args)
        return self.get_feature(fid)

    # ── operator-notification markers (#341) — the durable half of the blocked-lane

    def reset_merged_verify_budget(self, fid: str, *, actor: str = "") -> dict:
        """Operator reset of a feature's merged-state re-verify budget (ADR 0326, #326).

        Drops ONLY the persisted `budget:merged-verify:<n>` label (including the
        exhaustion sentinel) and records an audit comment, so an in_review card whose
        auto-merge edge is held by an exhausted merged-verify budget can re-verify the
        merged state on the next reconcile. Other budget kinds are untouched — this is
        the label half of the reset; the loop's in-process cache is invalidated
        separately (``loop.reset_merged_verify_budget``), because ``_budget_get`` lets
        that cache win over the labels (#259). Requires the feature to exist: an unknown
        id raises ``BoardError`` from ``_require`` (`unknown feature`) and NOTHING is
        altered (the reset can never silently touch a phantom bead). ``actor`` names who
        requested it for the audit trail, defaulting to the store actor."""
        f = self._require(fid)  # unknown id → BoardNotFound; nothing cleared
        had = budgets_from_labels(f.get("labels")).get("merged-verify")
        self.clear_budgets(fid, ["merged-verify"])
        who = str(actor or self.actor or "operator").strip() or "operator"
        was = "unset" if had is None else str(had)
        self.comment(
            fid,
            f"merged-verify budget reset by {who} (was {was}) — the auto-merge edge can re-verify the "
            "merged state on the next reconcile (ADR 0326, #326)",
        )
        return self.get_feature(fid)

    # ── requirement ledger write-back (#113) ──────────────────────────────────
    def set_requirements(self, fid: str, items) -> dict:
        """Write the requirement ledger back to the bead — the loop calls this after
        each coder round with the dispositions merged in (see
        ``apply_requirement_dispositions``), so the LEDGER on the bead — not the
        coder's reply text — is what the completion gate reads. `br update --notes`
        replaces the whole field, so the files/source halves are carried forward
        from the current projection (the update_feature contract)."""
        f = self._require(fid)
        self._run(
            "update",
            fid,
            "--notes="
            + _render_notes(
                f.get("files_to_modify"),
                str(f.get("source_issue") or ""),
                items,
                f.get("waits_for") or (),
                f.get("origin_session") or "",
                waits_on_decisions=f.get("waits_on_decisions") or (),
                **_merge_hold_notes_kw(f),
            ),
        )
        return self.get_feature(fid)

    # ── reads (the projection) ────────────────────────────────────────────────
    def record_work_location(self, fid: str, entry: dict) -> dict:
        """Append a caller report; paths confer no execution authority."""
        from . import work_locations as ledger

        try:
            fid = ledger.feature_id(fid)
            state = ledger.validate(entry)
            revision = ledger.record(state, self.actor)
        except (ValueError, TypeError) as exc:
            raise BoardError(str(exc)) from exc
        with self._card_lock(fid):
            current = self._require(fid)["work_locations"]
            if current["errors"]:
                raise BoardError("work-location history is malformed; repair the listed bead comments before recording")
            for old in current["entries"]:
                if old["id"] == state["id"]:
                    if old["path"] != state["path"]:
                        raise BoardError("location id already names another path; use a new id for a distinct location")
                    if {k: v for k, v in old.items() if k not in {"version", "by", "at"}} == state and old[
                        "by"
                    ] == self.actor:
                        return current
                elif state["path"] and old["path"] == state["path"]:
                    raise BoardError(f"path already recorded as {old['id']!r}; retry or update using that id")
            if len(current["history"]) >= ledger.MAX_REVISIONS:
                raise BoardError("work-location history limit reached; retain existing history and use another card")
            if len(current["entries"]) >= ledger.MAX_ENTRIES and not any(
                e["id"] == state["id"] for e in current["entries"]
            ):
                raise BoardError("work-location entry limit reached; use another card")
            # Unlike best-effort comment(), persistence failures must reach the caller.
            self._run("comments", "add", fid, ledger.PREFIX + json.dumps(revision))
            return self._require(fid)["work_locations"]

    def list_work_locations(self, fid: str) -> dict:
        from .work_locations import feature_id

        try:
            fid = feature_id(fid)
        except ValueError as exc:
            raise BoardError(str(exc)) from exc
        return self._require(fid)["work_locations"]

    def get_feature(self, fid: str) -> dict | None:
        """The feature row, or None when ``fid`` does not exist.

        A missing id is a NORMAL read outcome here (the sweep asks about worktrees whose
        feature was deleted), so the ISSUE_NOT_FOUND exit is caught and folded into the
        documented ``None`` — without it `br`'s exit 3 raised straight through this
        method's own ``dict | None`` contract and the sweep's ``f is None`` reap branch
        was unreachable, leaving orphaned worktrees to warn on every pass forever."""
        try:
            rows = self._run("show", fid, want_json=True)
        except BoardNotFound:
            return None
        if not rows:
            return None
        return self._project(rows[0] if isinstance(rows, list) else rows)

    def live_cards(self) -> list[dict]:
        """The rows the agent's working-state snapshot reads, from the lightest read that
        serves it (#401 review): ONE ``br list`` of the open and in-progress statuses.
        ``list_features`` also batches a ``br show`` of every id, closed history included,
        plus a ``br ready`` scan. That was the ~350-id call #404 caught stalling, and the
        snapshot needs none of it: id, title, state, labels, pr_url, issue_type and assignee
        all ride the list rows. ``dag_blocked`` is not computed here.

        ``br show`` is paid only for the rows whose hint reads what a list row lacks: a
        blocked card's reason (a comment), and the dependency edges of a blocked or backlog
        card, which say whether it is stranded with every dependency closed (#406). A
        backlog row that reports no dependencies (``dependency_count`` 0) is skipped. When
        such a card's dependencies are all closed they are fetched too, and a CANCELLED one
        is returned with the open cards. ``annotate_next_action`` tells a scope cut from a
        delivery by the cancelled cards in its listing, and a hint that took a cancelled
        dependency for a merged one would tell the agent to promote work whose premise was
        dropped. ``publish`` keeps only live states, so that row is never shown."""
        type_args: list[str] = []
        for itype in PULLABLE_ISSUE_TYPES:
            type_args += ["--type", itype]
        rows, has_more = self._run(
            "list",
            *type_args,
            "--status",
            "open",
            "--status",
            "in_progress",
            "--limit",
            "0",
            want_json=True,
            with_has_more=True,
        )
        rows = rows or []
        if has_more:
            raise BoardError(
                "`br list --limit 0` reported has_more=true — the open-card query was truncated, so the "
                "working-state snapshot would be incomplete (#114/#138)"
            )

        def wants_detail(row: dict) -> bool:
            if LABEL_BLOCKED in (row.get("labels") or []):
                return True
            # An absent count (a `br` that does not report one) is read as "may have some".
            return self.board_state(row) == "backlog" and row.get("dependency_count", 1) != 0

        detail = self._show_by_id([r["id"] for r in rows if r.get("id") and wants_detail(r)])
        for r in rows:
            shown = detail.get(r.get("id"))
            if shown is not None:
                r["dependencies"] = shown.get("dependencies")
                if LABEL_BLOCKED in (r.get("labels") or []):
                    r["comments"] = shown.get("comments")
        cards = [self._project(r) for r in rows]
        closed_deps = {
            dep
            for f in cards
            if f["board_state"] in ("backlog", "blocked") and f["depends_on"] and not f["open_depends_on"]
            for dep in f["depends_on"]
        } - {f["id"] for f in cards}
        for row in self._show_by_id(sorted(closed_deps)).values():
            dep = self._project(row)
            if dep["board_state"] == "cancelled":
                cards.append(dep)
        return cards

    def _show_by_id(self, ids: list[str]) -> dict[str, dict]:
        """``br show`` rows for ``ids``, keyed by id, in calls of at most ``_SHOW_BATCH`` ids
        (#404: no single read grows with the board). No ids, no call: `br show` with no
        arguments is an error."""
        shown: dict[str, dict] = {}
        for start in range(0, len(ids), _SHOW_BATCH):
            batch = self._run("show", *ids[start : start + _SHOW_BATCH], want_json=True) or []
            if isinstance(batch, dict):  # 0.1.x bare-dict single-bead path
                batch = [batch]
            shown.update((r["id"], r) for r in batch if isinstance(r, dict) and r.get("id"))
        return shown

    def list_features(self, state: str | None = None, include_archived: bool = False) -> list[dict]:
        """All feature rows for the board projection (every state, incl. the Done
        column); pass ``state`` to narrow the projection to one board state.

        INVARIANT: **a board query that reads as exhaustive must be exhaustive, or must
        document its cap.** `br list` defaults `--limit 50` (and `br ready` defaults 20),
        so this passes `--limit 0` (the documented unlimited sentinel) to make the query
        genuinely unbounded. Without it every consumer (PR reconcile, sweep/recover, the
        pending-review count, dedup, the ready scan, /features, board_list) would silently
        see only the first 50 rows — and worse, the cap applies IN `br` while the state
        filter runs afterward in Python, so `state="in_review"` would mean 'in_review among
        the first 50 rows br returned', not all of them.

        DOCUMENTED cap (#115): the default projection is the LIVE board — features
        labeled ``archived`` (terminal + past the archive window, see ``archive_stale``)
        are excluded unless ``include_archived=True``. The `br` query itself stays
        unbounded; the narrowing is this one visible, opt-out-able label filter. A
        consumer whose read must span history (``raw_features_with_comments`` →
        board_retro) passes the flag explicitly.
        """
        # All statuses — `br list` defaults to open/in_progress, but the board view
        # needs `closed` features too (that's the Done column). `--limit 0` = unlimited
        # (see the exhaustiveness invariant above): the 50-row default would truncate the
        # projection before the Python state filter ever ran.
        #
        # #217/#303: the projection must span EVERY pullable issue type, not just
        # `feature`. A `task` bead rides the same board rails (ready → claim → in_progress
        # → in_review), so a `--type feature`-only query dropped every task from the board
        # — invisible to board_list / GET /features, and it left the sweep's task
        # orphan-recovery and terminal-task archival branches structurally unreachable
        # (both enumerate list_features). Pass the SAME PULLABLE_ISSUE_TYPES the puller
        # admits (ready_queue), as REPEATABLE `--type feature --type task` args; structural
        # `epic`/`milestone` beads carry no such type and stay out of the projection.
        type_args: list[str] = []
        for itype in PULLABLE_ISSUE_TYPES:
            type_args += ["--type", itype]
        rows, has_more = self._run(
            "list",
            *type_args,
            "--status",
            "open",
            "--status",
            "in_progress",
            "--status",
            "closed",
            "--status",
            "deferred",
            "--limit",
            "0",
            want_json=True,
            with_has_more=True,
        )
        # Empty stdout/JSON null is not a successful empty board. Reject malformed
        # reads before the shared cache can replace a valid listing with [].
        if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get("id") for row in rows):
            raise BoardError("`br list` returned an invalid feature listing; expected a list of issues")
        # #138/#114: on br 0.2.x the envelope reports has_more — turn `--limit 0` = unbounded
        # from an ASSUMPTION into an assertion. A `--limit 0` page that still reports more rows
        # means the exhaustiveness invariant is broken and this projection would be silently
        # truncated (every consumer reads it as the whole board); fail loud instead of guessing.
        # Guarded on has_more SHAPE presence — None on 0.1.x, where `--limit 0` stays trusted —
        # not a version sniff. The signal rides THIS `_run`'s return value (#258), so no other
        # call — concurrent or the ready_queue() below — can overwrite it before this check.
        if has_more:
            raise BoardError(
                "`br list --limit 0` reported has_more=true — the unbounded feature query was "
                "truncated, so the board projection would be incomplete (#114/#138). Check the "
                "installed beads version's `--limit 0` semantics before trusting the board."
            )
        # Narrow to the rows this call RETURNS before paying for their detail (#404). The
        # archived flag and the board state both project from `status` + `labels`, which a
        # `br list` row already carries, so filtering here drops nothing a caller sees. It
        # is the difference between the loop's `state="in_review"` read showing the few
        # cards in review and showing all ~350 rows of a long Done history to keep three.
        if not include_archived:
            rows = [r for r in rows if LABEL_ARCHIVED not in (r.get("labels") or [])]
        if state:
            rows = [r for r in rows if self.board_state(r) == state]
        # `br list` omits the `dependencies` array AND the `comments` thread; `br show`
        # carries both. Batch the IDs so `_project` sees real edges — avoids N+1 subprocess
        # spawns on this continuously-polled endpoint (#144) — in calls of at most
        # `_SHOW_BATCH` ids, so no single read grows with the board (#404). Guard the
        # empty-rows case: `br show` with no arguments is an error.
        if rows:
            ids = [r["id"] for r in rows if r.get("id")]
            if ids:
                show_by_id: dict[str, dict] = {}
                for start in range(0, len(ids), _SHOW_BATCH):
                    batch = self._run("show", *ids[start : start + _SHOW_BATCH], want_json=True) or []
                    if isinstance(batch, dict):  # 0.1.x bare-dict single-bead path
                        batch = [batch]
                    show_by_id.update((r["id"], r) for r in batch if isinstance(r, dict) and r.get("id"))
                for r in rows:
                    rid = r.get("id")
                    if rid and rid in show_by_id and "dependencies" not in r:
                        r["dependencies"] = show_by_id[rid].get("dependencies")
                    # Carry the comment thread across for BLOCKED rows (#414). `_project`
                    # reads `blocked_reason` out of the latest `blocked:` comment, but
                    # `br list` omits comments — so the listing every operator and the
                    # loop reads reported an EMPTY reason for every blocked card while the
                    # reason itself sat one `br show` away. A terminal block with no
                    # visible reason is unfixable by design: there is no claim to check,
                    # so no coder can clear it and the card parks forever.
                    #
                    # TASK rows too (#399): whether a task is delivered, and by whom, is
                    # read out of its `deliverable:` / `delivered-by:` comments, so the
                    # listing showed EVERY delivered task with an empty deliverable (and
                    # the assignee as its deliverer). That is not cosmetic — a card whose
                    # whole work product is its deliverable read as "moved to review,
                    # content lost", and was filed as a data-loss bug while the text sat
                    # intact on the bead. The row gets a small signal, not the body — see
                    # `_listing_task_signal` below.
                    #
                    # Ordinary coding rows need only recovery records, not the full
                    # comment thread. Reuse the fetched batch without per-card reads.
                    labels = r.get("labels") or []
                    if rid and rid in show_by_id:
                        if LABEL_BLOCKED in labels or r.get("issue_type") == LABEL_TASK:
                            r["comments"] = show_by_id[rid].get("comments")
                        else:
                            locations = [
                                c
                                for c in show_by_id[rid].get("comments") or []
                                if _comment_text(c).startswith(work_locations.PREFIX)
                            ]
                            if locations:
                                r["comments"] = locations
        out = [self._project(r) for r in rows]
        for f in out:
            if f.get("issue_type") == LABEL_TASK:
                _listing_task_signal(f)
        # Cross-reference the puller's ready queue: a `ready` feature the puller won't
        # claim is dep-blocked even if the show batch missed its edges. Only when a
        # returned row IS ready — the loop's in_review / blocked / in_progress reads have
        # nothing to mark, and `br ready` is one more subprocess that can stall (#404).
        if any(f["board_state"] == "ready" for f in out):
            claimable = {f["id"] for f in self.ready_queue()}
            for f in out:
                if f["board_state"] == "ready" and f["id"] not in claimable:
                    f["dag_blocked"] = True
        # Blocked features float to the top (#201): a blocked card is the board's
        # loudest "needs attention" signal, so it must never drown mid-list among
        # routine work. in_progress ranks second (#223) — what a coder is actively
        # building shouldn't blend in among ready/in_review/backlog rows. Priority
        # (0 = highest) still ranks within each group, id as the stable tiebreak —
        # with nothing blocked or building the order is unchanged.
        out.sort(
            key=lambda f: (
                0 if f["blocked"] else (1 if f["board_state"] == "in_progress" else 2),
                f["priority"],
                f["id"],
            )
        )
        return out

    def annotate_ci_status(self, feats: list[dict]) -> list[dict]:
        """Join projected features with their PR's LIVE CI rollup, in place (#107).

        Every row gains ``ci_status`` — ``worktree.pr_ci_status``'s token
        (``passing|failing|pending|none``; only BLOCKING checks decide it, a red
        advisory bot never reads as failing) or ``""`` for a row that wasn't probed
        — and ``ci_summary``: the failing check NAMES. The log excerpt
        ``pr_ci_status`` appends after a blank line is dropped — a listing row is a
        triage signal, not a 3000-char build log (board_get_feature / the CI bounce
        carry the full detail).

        COST — the design decision: this is one ``gh`` network round-trip per
        probed feature, so the join is **opt-in** (board_list's ``with_ci`` /
        ``failing_only`` flags), not always-on and not TTL-cached.
          - Always-on would tax EVERY board_list — the PM's hottest read, mostly
            serving states where CI is irrelevant — with N network calls and
            GitHub rate-limit burn.
          - A TTL cache answers "is it red NOW" with stale data — the exact
            question the flag exists to answer (a fresh push flips red → pending →
            green well inside any useful TTL) — and adds mutable cross-call state
            to a store that is otherwise a pure projection over beads.
        Within an opted-in call the cost is still bounded: only NON-terminal
        features carrying a ``pr_url`` are probed (a done/cancelled PR is already
        merged or dead — its rollup is noise, and done rows are the unbounded
        class), and the probes run CONCURRENTLY in one event-loop hop, so
        wall-clock is the slowest single ``gh`` call, not the sum. Best-effort
        like ``pr_ci_status`` itself: a ``gh`` failure reads ``none``, never
        raises into the listing."""
        from . import worktree  # lazy, matching the other cross-module reaches

        for f in feats:
            f.setdefault("ci_status", "")
            f.setdefault("ci_summary", "")
        live = [f for f in feats if f.get("pr_url") and f.get("board_state") not in _TERMINAL_STATES]
        if not live:
            return feats

        async def _probe_all():
            return await asyncio.gather(*(worktree.pr_ci_status(f["pr_url"], cwd=self.repo or ".") for f in live))

        for f, (status, summary) in zip(live, _complete(_probe_all())):
            f["ci_status"] = status
            f["ci_summary"] = summary.split("\n\n", 1)[0]
        return feats

    def raw_features_with_comments(self, states: tuple[str, ...] = ("done", "blocked")) -> list[dict]:
        """Raw ``br`` dicts (WITH ``comments``) for features in the given board states
        — the loop-retro's data source. ``list_features`` projects comments away and
        ``br list`` omits them, so re-fetch each terminal feature via ``br show`` (which
        carries the full comment history — the attempt/outcome record the retro mines).
        Defaults to the terminal states (done + blocked = completed + failed work).

        THE TRAP (#115): this read EXPLICITLY opts into archived features
        (``include_archived=True``). The retro mines ALL completed work — inheriting
        list_features' default archive exclusion would silently turn every
        retrospective into 'the last archive_after_days days'."""
        ids = [f["id"] for f in self.list_features(include_archived=True) if f.get("board_state") in states]
        raw: list[dict] = []
        for fid in ids:
            rows = self._run("show", fid, want_json=True)
            if rows:
                raw.append(rows[0] if isinstance(rows, list) else rows)
        return raw

    def feature_comments(self, fid: str, *, records: bool = False, unknown_ok: bool = True) -> list:
        """The comment history for ONE feature, oldest-first — a per-feature read
        via ``br show`` (which carries the full comment thread; ``br list`` omits it,
        and ``raw_features_with_comments`` fetches by board STATE, not by id). Consumed
        by the coder-monitor read side (#226 S2), which filters for ``coder-monitor:``
        gen snapshots. By default returns the legacy ``list[str]`` text view and keeps
        unknown/commentless features as ``[]``; callers that need audit metadata can
        pass ``records=True`` and ``unknown_ok=False`` for a named unknown-feature
        error. Both shapes share the same comment normalizer."""
        try:
            rows = self._run("show", fid, want_json=True)
        except BoardNotFound:
            if unknown_ok:
                return []
            raise BoardError(f"unknown feature {fid!r}") from None
        if not rows:
            if unknown_ok:
                return []
            raise BoardError(f"unknown feature {fid!r}")
        bead = rows[0] if isinstance(rows, list) else rows
        normalized = _normalize_comment_records(bead.get("comments") or [])
        if records:
            return normalized
        return [c["text"] for c in normalized]

    def ready_queue(self, relaxed: bool = False) -> list[dict]:
        """Board-`ready`, dep-unblocked **features and task-type beads**
        (PULLABLE_ISSUE_TYPES, #217; priority order) — the puller's queue. `br ready` already excludes a feature with any OPEN `blocks` dep, so by
        default a dependent waits for its blockers to **close** (merge). With
        ``relaxed`` (``dep_gate: review``) also release a dep-blocked feature whose
        every still-open blocker is a NON-foundation feature already at ``in_review``
        — build on code that's in review, not merged. Foundation blockers always gate
        on merge."""
        # `--limit 0` = unlimited: `br ready` defaults `--limit 20`, but the puller's queue
        # must see EVERY ready feature (the exhaustiveness invariant) — a cap here would
        # drop ready work past row 20 from the scan and the relaxed-gate cross-reference.
        # Last-scan diagnostics for claim_decision (#775). Clear before reading so a
        # failed scan cannot retain evidence from an earlier tick.
        self.ready_queue_unpullable = []
        ready = self._run("ready", "--label", LABEL_READY, "--limit", "0", want_json=True) or []
        self.ready_queue_unpullable = [
            {"id": b["id"], "issue_type": b.get("issue_type")}
            for b in ready
            if b.get("id") and b.get("issue_type") not in (*PULLABLE_ISSUE_TYPES, "epic", "milestone")
        ]
        # Supported feature/task filter + priority order in one pass: keep `br ready`'s
        # own (priority-ordered) sequence, admitting only PULLABLE_ISSUE_TYPES with an id
        # (structural epic/milestone beads are never claimed). Iterate these ids — never
        # the show's row order below — so `br ready`'s priority order survives the batch.
        candidates = [b for b in ready if b.get("issue_type") in PULLABLE_ISSUE_TYPES and b.get("id")]
        ids = [b["id"] for b in candidates]
        rows_by_id = {b["id"]: b for b in candidates}
        # A ready row is directly projectable ONLY when it already carries the `labels`
        # field board_state() keys the `ready` state off. beads-rust ≤0.1.23 OMITS labels
        # from `br ready --json` rows, so projecting those directly makes board_state()
        # see no `ready` label → "backlog", and the puller's `board_state != "ready"`
        # guard self-rejects every candidate (the loop ticks forever but silently never
        # claims). Those rows need the `br show` re-fetch — which carries labels — so
        # board_state/blocked/diff/dag_blocked project correctly. A newer `br` (#324)
        # carries labels on the ready row ITSELF, so the re-fetch is redundant there:
        # project those rows straight from `br ready`. Re-fetch ONLY the label-less
        # (incomplete) rows, and still in ONE batched show (#257; the same batching as
        # list_features) — never the R+1 subprocess spawns a per-bead get_feature was.
        stale = [i for i in ids if "labels" not in rows_by_id[i]]
        projected: dict[str, dict] = {}
        if stale:
            try:
                batch = self._run("show", *stale, want_json=True) or []
            except BoardNotFound:
                batch = None
            if batch is None:
                # A candidate vanished between `br ready` and the show (the delete race
                # get_feature folds to None per-row). Never starve the whole queue over
                # one ghost: fall back to per-id fetches for the label-less set, which
                # skip exactly the missing bead(s) and keep the rest flowing. Rows that
                # already carry labels are unaffected — they never take this show.
                for i in stale:
                    f = self.get_feature(i)
                    if f is not None:
                        projected[i] = f
            else:
                if isinstance(batch, dict):  # 0.1.x bare-dict single-bead path
                    batch = [batch]
                show_by_id = {r["id"]: r for r in batch if isinstance(r, dict) and r.get("id")}
                for i in stale:
                    if i in show_by_id:
                        projected[i] = self._project(show_by_id[i])
        # Assemble in `br ready`'s priority order: a label-carrying row projects directly
        # (no redundant show), a label-less row from the re-fetch above (skipped when the
        # delete race dropped it).
        out: list[dict] = []
        for i in ids:
            if i in projected:
                out.append(projected[i])
            elif "labels" in rows_by_id[i]:
                out.append(self._project(rows_by_id[i]))
        if not relaxed:
            return out
        have = {f["id"] for f in out}
        by_id = {f["id"]: f for f in self.list_features()}
        for fid, f in by_id.items():
            if fid in have or f["board_state"] != "ready" or f["blocked"]:
                continue
            blockers = [by_id.get(d) for d in self._open_blockers(fid)]
            if blockers and all(
                b is not None and not b["foundation"] and b["board_state"] == "in_review" for b in blockers
            ):
                out.append(f)
        return out

    def _open_blockers(self, fid: str) -> list[str]:
        """The ids of `fid`'s still-open `blocks` dependencies (`br list` omits deps,
        so this needs `br show`). A closed blocker has merged → it no longer gates."""
        rows = self._run("show", fid, want_json=True)
        if not rows:
            return []
        bead = rows[0] if isinstance(rows, list) else rows
        return [
            d["id"]
            for d in (bead.get("dependencies") or [])
            if d.get("dependency_type") == "blocks" and d.get("status") != "closed"
        ]

    # ── helpers ───────────────────────────────────────────────────────────────
    def comment(self, fid: str, text: str, *, strict: bool = False) -> None:
        """Append a best-effort audit comment to a feature's bead.

        A `br` failure is swallowed (logged, not raised): the trail is
        best-effort and a comment write must never break the calling edge.
        Durable orchestration records opt into ``strict`` so write errors propagate.
        """
        try:
            self._run("comments", "add", fid, text)
        except BoardError:
            if strict:
                raise
            log.warning("[project_board] could not add comment to %s", fid)

    # Compatibility alias for the pre-#266 private name; retained for one
    # release so out-of-tree callers migrate to the public `comment()`.
    _comment = comment

    def _require(self, fid: str) -> dict:
        f = self.get_feature(fid)
        if f is None:
            raise BoardError(f"unknown feature {fid!r}")
        return f

    def _card_lock(self, fid: str) -> threading.RLock:
        """This card's task-edge lock (see ``_card_lock_for``), keyed by the store it lives
        in as well as its id, so two boards that mint the same id never share one."""
        return _card_lock_for((str(self.db or os.path.abspath(self.repo or ".")), fid))

    def _apply_dispositions(self, fid: str, f: dict, dispositions: list[dict]) -> bool:
        """Close the ledger items ``dispositions`` names — BEST-EFFORT: a failed write
        (any failed `br` call, a timeout included) is logged and returns False, never
        raises. True when the ledger CHANGED; rows it already reflects (a replay) write
        nothing."""
        items = f.get("requirements") or []
        if not dispositions or not items:
            return False
        merged = apply_requirement_dispositions(items, dispositions)
        if merged == items:
            return False
        try:
            self.set_requirements(fid, merged)
        except BR_FAILURES as exc:
            log.warning("[project_board] %s requirement dispositions not applied (delivery kept): %s", fid, exc)
            return False
        return True

    def _find_by_external_ref(self, ref: str) -> dict | None:
        # `--limit 0` = unlimited: this scans EVERY feature for the merged PR's url, so a
        # 50-row cap would let record_merge silently miss (never close) a feature past
        # row 50 — the same exhaustiveness invariant as list_features.
        rows = self._run("list", "--limit", "0", want_json=True) or []
        match = next((r for r in rows if r.get("external_ref") == ref), None)
        return self._project(match) if match else None

    @staticmethod
    def board_state(bead: dict) -> str:
        """Project a `br` bead (status + labels) onto a board state."""
        labels = set(bead.get("labels") or [])
        status = bead.get("status")
        if status == "closed":
            # A closed bead is `done` UNLESS it was cancelled (the second terminal edge):
            # a cancel keeps it closed + auditable but distinct from shipped work (#47).
            return "cancelled" if LABEL_CANCELLED in labels else "done"
        if LABEL_BLOCKED in labels:
            return "blocked"
        if status == "in_progress":
            return "in_review" if LABEL_IN_REVIEW in labels else "in_progress"
        if status == "deferred":
            return "backlog"
        return "ready" if LABEL_READY in labels else "backlog"

    def _project(self, bead: dict) -> dict:
        """A `br` bead → the board's feature view (stable shape for the loop/API)."""
        labels = bead.get("labels") or []
        diff = next((l.split(":", 1)[1] for l in labels if l.startswith("diff:")), "")
        # Which project (#90) this feature builds in, from the single `project:<name>`
        # label — "" when unstamped (a pre-#90 feature, or a board with no default),
        # in which case the Ready gate falls back to the instance repo.
        project = next((l[len(LABEL_PROJECT_PREFIX) :] for l in labels if l.startswith(LABEL_PROJECT_PREFIX)), "")
        attempts = sorted(
            int(l.split(":", 1)[1]) for l in labels if l.startswith("attempt:") and l.split(":", 1)[1].isdigit()
        )
        # coder.solve()'s cumulative generation cost (ADR 0064 P2), read from the
        # single replaced `gens:<total>` label — 0 for a feature the seam never touched.
        gens_spent = next(
            (
                int(l[len(LABEL_GENS_PREFIX) :])
                for l in labels
                if l.startswith(LABEL_GENS_PREFIX) and l[len(LABEL_GENS_PREFIX) :].isdigit()
            ),
            0,
        )
        # The crash-salvage record (#91): the sha of the last test-verified candidate,
        # from the single replaced `verified:<sha>` label — "" when none was recorded.
        verified_sha = next(
            (l[len(LABEL_VERIFIED_PREFIX) :] for l in labels if l.startswith(LABEL_VERIFIED_PREFIX)),
            "",
        )
        # The recorded branch slug (#716): None when the card has none yet (its branch is
        # still named from the current title), "" for the recorded bare `feat/<id>` shape.
        branch_slug = next(
            (str(l)[len(LABEL_BRANCH_SLUG_PREFIX) :] for l in labels if str(l).startswith(LABEL_BRANCH_SLUG_PREFIX)),
            None,
        )
        # The shutdown-resume record: the tip of the `stranded/…` branch a shutdown saved
        # this card's mid-dispatch work to, from the single replaced `stranded:<sha>` label
        # — "" when none. Its branch name is read from the comments below.
        stranded_sha = next(
            (l[len(LABEL_STRANDED_PREFIX) :] for l in labels if l.startswith(LABEL_STRANDED_PREFIX)),
            "",
        )
        stranded_ref = ""
        # WHY this card is blocked (the sweep's self-heal input): the classifier category
        # off the single `blocked-class:` label, "" when the block predates it or the
        # caller never classified. Hyphenated on the label, hyphenated here — callers
        # compare against `failures.Policy.category` with the same normalisation.
        # Reported ONLY while the card IS blocked (#401). A class left behind by a path
        # that lifted the flag without it (an unblock before clear_blocked dropped every
        # class, a merge) described no block at all, and read as `blocked: false,
        # blocked_class: terminal`.
        blocked_class = next(
            (l[len(LABEL_BLOCKED_CLASS_PREFIX) :] for l in labels if l.startswith(LABEL_BLOCKED_CLASS_PREFIX)),
            "",
        )
        if LABEL_BLOCKED not in labels:
            blocked_class = ""
        # A task-type bead's deliverable (#217): the LATEST `deliverable:` comment
        # (record_delivery's record — only `br show` carries comments, so a `br list`
        # row projects "") wins over a `deliverable:<ref>` label (the fallback for
        # externally-authored beads). "" for coding features / undelivered tasks.
        deliverable = next(
            (l[len(LABEL_DELIVERABLE_PREFIX) :].strip() for l in labels if l.startswith(LABEL_DELIVERABLE_PREFIX)),
            "",
        )
        # Who delivered the task (#316): the LATEST `delivered-by:` comment
        # (record_delivery's stamp), read in the SAME comment pass as the deliverable.
        # A task delivered before this stamp existed carries none, so seed the fallback
        # with the bead's `assignee` — the actor provenance a legacy bead does have.
        # ("delivered-by:" is not a prefix of "deliverable:" nor vice versa, so the two
        # scans never cross-match.)
        delivered_by = bead.get("assignee", "")
        blocked_reason = ""
        stamped = False
        # Why the task's latest delivery was sent back, if it was (#432 review): the
        # feedback from a rejection or a requeue-with-findings that comes AFTER the latest
        # `deliverable:` record. A newer delivery supersedes the verdict on the one before,
        # so it resets this — the next round is told about ITS predecessor only.
        rejection = ""
        for c in bead.get("comments") or []:
            txt = _comment_text(c)
            if txt.startswith(LABEL_DELIVERABLE_PREFIX):
                deliverable = txt[len(LABEL_DELIVERABLE_PREFIX) :].strip()
                rejection = ""
            elif stranded_sha and txt.startswith(STRANDED_RESUME_PREFIX):
                # The branch the CURRENT `stranded:<sha>` label points at: only a comment
                # naming that same sha counts, so an older save's branch is never paired
                # with a newer save's commit.
                fields = dict(part.split("=", 1) for part in txt[len(STRANDED_RESUME_PREFIX) :].split() if "=" in part)
                if fields.get("sha") == stranded_sha and fields.get("ref"):
                    stranded_ref = fields["ref"]
            elif txt.startswith(BLOCKED_REASON_PREFIX):
                # The LATEST `blocked: <reason>` comment — what the operator is told when
                # a block is escalated, so the notification names the actual failure
                # instead of "this card is blocked, go look".
                reason_text = txt[len(BLOCKED_REASON_PREFIX) :]
                # Provenance is metadata, not part of the failure classification or page.
                body, marker, tail = reason_text.rpartition("\nactor: ")
                if marker:
                    _, sep, rest = tail.partition("\n")
                    reason_text = body + (sep + rest if sep else "")
                blocked_reason = reason_text.strip()
            elif txt.startswith(DELIVERED_BY_PREFIX):
                delivered_by = txt[len(DELIVERED_BY_PREFIX) :].strip()
                stamped = True
            elif txt.startswith(VERIFICATION_FAILED_PREFIX) or txt.startswith(REVIEW_BOUNCE_PREFIX):
                prefix = (
                    VERIFICATION_FAILED_PREFIX if txt.startswith(VERIFICATION_FAILED_PREFIX) else REVIEW_BOUNCE_PREFIX
                )
                rejection = txt[len(prefix) :].lstrip(":").strip()
        # Who verified the task (#316 S3a): the `<by>` from the `verified: <by>` close
        # reason record_verification writes on approval (br exposes it as `close_reason`).
        # Strip the ` (self-verified)` suffix — that flag rides the label, projected as
        # `self_verified` below — so verified_by is the verifier identity alone. "" for
        # anything without a `verified:` reason: an open feature (no close reason), or a
        # merge/cancel/manual-done close whose reason names no verifier.
        close_reason = str(bead.get("close_reason") or "").strip()
        verified_by = ""
        if close_reason.startswith(VERIFIED_REASON_PREFIX):
            who = close_reason[len(VERIFIED_REASON_PREFIX) :]
            if who.endswith(SELF_VERIFIED_REASON_SUFFIX):
                who = who[: -len(SELF_VERIFIED_REASON_SUFFIX)]
            verified_by = who.strip()
        # The bead `notes` field carries files_to_modify (one path per line), the
        # requirement ledger (#113, one `req: {…}` line per item), AND the
        # originating-issue record (#97) as a `source-issue: owner/repo#N` metadata
        # line — split them apart so neither structured line ever leaks into the
        # file list. source_issue is "" when unset (the loop's PR opener then falls
        # back to scanning the feature text for an issue URL).
        files_to_modify, source_issue, requirements = _split_notes(bead.get("notes"))
        mh_until, mh_reason = _merge_hold_from_notes(bead.get("notes"))
        # `dag_blocked`: marked `ready` but a `blocks` dependency is still open, so
        # the puller won't claim it. Only `br show` carries dependencies (`br list`
        # doesn't); list_features patches this by cross-referencing the puller.
        state = self.board_state(bead)
        blocks_edges = [d for d in (bead.get("dependencies") or []) if d.get("dependency_type") == "blocks"]
        dag_blocked = state == "ready" and any(d.get("status") != "closed" for d in blocks_edges)
        # The `blocks` dependency ledger vs. its live subset. `br show` carries
        # dependencies (`br list` omits them, so BOTH are [] in a list projection —
        # read a single feature via get_feature for the real edges). `depends_on` is
        # EVERY blocking edge — the historical ledger, including already-merged
        # (closed) blockers; `open_depends_on` keeps only the edges whose blocker is
        # still open — the live "what is actually blocking me right now" signal.
        depends_on = [d["id"] for d in blocks_edges if d.get("id")]
        open_depends_on = [d["id"] for d in blocks_edges if d.get("id") and d.get("status") != "closed"]
        return {
            "id": bead.get("id"),
            "title": bead.get("title", ""),
            "board_state": state,
            "dag_blocked": dag_blocked,
            "bead_status": bead.get("status"),
            # when the bead closed (`br` exposes it) — the archive pass selects on it,
            # and the board view sorts the Done column most-recent-first by it (#115).
            "closed_at": bead.get("closed_at", ""),
            # creation order — the shared-file gate's suggested chain runs earliest first (#458).
            "created_at": bead.get("created_at", ""),
            # last change — the in-chat board cards order a capped listing by it (#522).
            "updated_at": bead.get("updated_at", ""),
            "spec": bead.get("description", ""),
            "acceptance_criteria": bead.get("acceptance_criteria", ""),
            "design": bead.get("design", ""),
            "work_locations": work_locations.project([_comment_text(c) for c in bead.get("comments") or []]),
            "files_to_modify": files_to_modify,
            "priority": bead.get("priority", 2),
            "issue_type": bead.get("issue_type", ""),
            "parent": bead.get("parent", ""),
            "pr_url": bead.get("external_ref", ""),
            "assignee": bead.get("assignee", ""),
            "blocked": LABEL_BLOCKED in labels,
            # The operator's per-card auto-merge veto (#532): the `merge-hold` label, read
            # here so the merge edge (merge_posture), the tool payload and the API all see
            # the same bool. The loop never sets or clears it — set_merge_hold does.
            "merge_hold": LABEL_MERGE_HOLD in labels,
            # A merge-hold's checkable release condition (#676): every `until` gate spec
            # with its CACHED verdict (gates.specs_status — no network), [] for a hold with
            # no `until` or a card not held. `merge_hold_until_specs` / `merge_hold_reason`
            # are the raw stored values (carried forward by every notes rewrite).
            "merge_hold_until": publish_gates.specs_status(mh_until) if LABEL_MERGE_HOLD in labels else [],
            "merge_hold_until_specs": mh_until,
            "merge_hold_reason": mh_reason,
            "worktree_hold": LABEL_WORKTREE_HOLD in labels,
            "cancelled": LABEL_CANCELLED in labels,
            # archived is VISIBILITY, not a state: the feature stays done/cancelled;
            # the label only drops it from the default list_features projection (#115).
            "archived": LABEL_ARCHIVED in labels,
            "foundation": LABEL_FOUNDATION in labels,
            "difficulty": diff,
            # The card's own coder time budget in seconds (#753), or None → the board-wide
            # `coder_timeout_s` applies.
            "coder_timeout_s": coder_timeout_from_labels(labels),
            "depends_on": depends_on,
            "open_depends_on": open_depends_on,
            "attempts": attempts,
            "gens_spent": gens_spent,
            # The persisted loop fix budgets (#259): {kind: count} from the replaced
            # `budget:<kind>:<n>` labels — {} for a feature the loop never bounced.
            "budgets": budgets_from_labels(labels),
            # Operator-notification markers (#341): the alert kinds already delivered to a
            "verified_sha": verified_sha,
            # The card's recorded branch slug (#716) — None until the loop first names its
            # branch; worktree.resolve_branch reads it so a rename never moves the branch.
            "branch_slug": branch_slug,
            # Where a shutdown saved this card's mid-dispatch work (only `br show` carries
            # the comment, so a `br list` row projects `stranded_ref` as "").
            "stranded_sha": stranded_sha,
            "stranded_ref": stranded_ref,
            "deliverable": deliverable,
            # Delivered IN THIS ROUND (#399, #432 review): a delivery is on record — a
            # deliverable, or the `delivered-by:` stamp every record_delivery writes (the
            # stamp alone covers a link-only delivery, which records no text) — AND the card
            # is in review or done. A task sent back from review keeps its old deliverable
            # on the bead (the single-card `deliverable` still shows it), but it is not
            # delivered: the round it is in has produced nothing yet.
            "delivered": (bool(deliverable) or stamped) and state in ("in_review", "done"),
            # Why the latest delivery was sent back (tasks only; "" otherwise) — the next
            # round's prompt leads with it (#432 review).
            "rejection_feedback": rejection if bead.get("issue_type") == LABEL_TASK else "",
            "blocked_class": blocked_class,
            "blocked_reason": blocked_reason if LABEL_BLOCKED in labels else "",
            "delivered_by": delivered_by,
            # Verification provenance (#316 S3a): who approved the task Done edge
            # (`verified_by`, from the close reason — "" when unverified) and whether the
            # deliverer verified their own work (`self_verified`, from the label).
            "verified_by": verified_by,
            "self_verified": LABEL_SELF_VERIFIED in labels,
            "source_issue": source_issue,
            "requirements": requirements,
            # Publish gates (`waits_for`, gates.py): external conditions the loop checks
            # before it claims the card. [] for an ungated card.
            "waits_for": _waits_from_notes(bead.get("notes")),
            "waits_on_decisions": _decisions_from_notes(bead.get("notes")),
            # The originating chat (ADR 0131 P2b-3): the chat the create tool bound the card
            # to — "" when the card predates the field or the host had no resolver. A block
            # page reads it to route the alert back to that chat (loop/drive._notify_operator).
            "origin_session": _origin_from_notes(bead.get("notes")),
            "project": project,
            "labels": labels,
            "repo": self.repo,
            "base_branch": self.base_branch,
        }


# ── in_review posture (#208) ─────────────────────────────────────────────────────
# The one sentence an in_review card owes the PM/operator: what moves it next. The
# cheap, board-side half of the loop's `_auto_merge_blockers` (labels + config, NO
# GitHub read) — shared so the tool rows, the /features payload, the console chip
# and the merge edge all decode the review sub-state labels the same way.
NEXT_ACTION_AWAITING_MERGE = "awaiting-merge (auto_merge off)"
NEXT_ACTION_AUTO_MERGE_PENDING = "auto-merge pending"
# Merged-verify exhaustion (ADR 0326, #326): an auto_merge card whose merged-state
# re-verify budget (#131) is spent while base keeps moving. The loop deliberately
# stops re-verifying once `merged_verify_max` is reached (the bounded-retry safety),
# so the `merged-verified:<sha>` stamp never refreshes and the auto-merge edge holds
# on a stale stamp FOREVER — but the only tell used to be a one-time WARNING in the
# loop log. The loop persists the fact as a one-time budget SENTINEL
# (`budget:merged-verify:<max+1>`, written by `_verify_merged_state` the first time
# base moves at the cap); this projection validates it against the LIVE cap so a card
# whose auto-merge is stuck reads a distinct, human-readable action instead of the
# `auto-merge pending` lie. Raising `merged_verify_max` (or resetting the budget) flips
# it back to `auto-merge pending` with no restart, mirroring how the loop re-arms.
NEXT_ACTION_MERGED_VERIFY_EXHAUSTED = "auto-merge held: merged-verify budget exhausted"
# #495: the merge edge read the PR as UNSTABLE / BLOCKED (a check pending or failing, a
# required review unmet) — recorded by the loop in merge_state_hold, projected here as
# `held: PR not clean on GitHub (UNSTABLE) — QA panel: in progress` in place of the
# `auto-merge pending` that hid it for hours.
NEXT_ACTION_MERGE_STATE_HOLD_PREFIX = "held: PR not clean on GitHub"
NEXT_ACTION_REVIEW_IN_PROGRESS = "review in progress"
NEXT_ACTION_CHANGES_REQUESTED = "changes requested"
NEXT_ACTION_AWAITING_VERDICT = "awaiting review verdict (no review-clean)"
NEXT_ACTION_MERGE_HOLD = "merge-hold (operator veto)"
# A merge-hold whose `until` condition (#676) is not yet met, by its cached verdicts.
NEXT_ACTION_MERGE_HOLD_UNTIL = "merge-hold until {specs} (unmet)"

NEXT_ACTION_BLOCKED = "blocked"
# The PR is a draft (#207): GitHub reports CLEAN for a draft whose checks pass, `gh pr
# merge` refuses it, and the loop never spends a merge attempt on one — the fix is one
# `gh pr ready`. Known only when a caller passes `is_draft` / the row carries `pr_draft`.
NEXT_ACTION_DRAFT = "draft (run `gh pr ready`)"
# board_list(with_ci=True) stamped a red rollup on the row: "merge #N" on a red PR is
# the wrong hint — the CI bounce / a fix is what moves it, not a merge.
NEXT_ACTION_CI_FAILING = "ci failing"
# #347: a coding card the review gate BOUNCED (changes-requested) is requeued out of
# in_review to be re-driven — so `merge_posture` (in_review-only) projects nothing and
# the card read `-` for the whole active fix round, exactly when the PM most needs to
# know a fix is in flight. Its own next_action makes that round explicit; the coder is
# re-driving off the findings on the bead. The `changes-requested` label rides the
# requeue (set_review_substate never dropped it) — it is cleared only when the re-review
# re-arms to `review-pending`, so this fires precisely while the fix round is live.
NEXT_ACTION_FIXING_REVIEW = "fixing review findings"
# #406: a card OUTSIDE the ready lane whose every dependency has closed. The loop claims
# only `ready` cards and re-evaluates only `ready` + `depends_on` (the dag gate), so a card
# left in backlog — or blocked there — to wait for its dependencies is never looked at
# again once they close: it is not a claim candidate, it is in no skip diagnostic, and it
# sat waiting on a `mark_ready` nobody knew was owed. These name the verb that moves it.
NEXT_ACTION_DEPS_CLEARED = "dependencies closed — promote"
NEXT_ACTION_BLOCKED_DEPS_CLEARED = "blocked — dependencies closed"

_PR_NUMBER_RE = re.compile(r"/pull/(\d+)(?:[/?#]|$)")


def pr_number(pr_url: str) -> str:
    """``"42"`` for ``https://github.com/o/r/pull/42`` (or ``""``)."""
    m = _PR_NUMBER_RE.search(str(pr_url or ""))
    return m.group(1) if m else ""


_PR_KEY_RE = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)(?:[/?#]|$)", re.IGNORECASE)


def pr_key(pr_url: str) -> tuple[str, str]:
    """``("owner/repo", "42")`` (the slug casefolded) for a GitHub PR url, or ``("", "")``.
    It is the identity two spellings of the same PR share: a trailing ``/files``, a
    ``#discussion`` anchor, or different casing is still the same PR."""
    m = _PR_KEY_RE.match(str(pr_url or "").strip())
    return (f"{m.group(1)}/{m.group(2)}".casefold(), m.group(3)) if m else ("", "")


def attach_refusal(feature: dict, pr_url: str, *, replaces: str = "") -> str:
    """Why ``feature`` cannot take ``pr_url`` as its PR (#402), or ``""`` when it can: the
    BOARD half of the attach edge's checks. Pure, with no I/O. The attach verb runs it
    before spending any ``gh`` call, and ``attach_pr`` runs it again on the fresh projection
    at write time.

    - Only a coding ``feature``: a task enters review with its deliverable, and an epic or a
      milestone never builds anything.
    - Only a card that passed the Ready gate, judged on its lane UNDERNEATH any block (see
      ``_ATTACH_SOURCE_LANES``).
    - A card that already tracks this PR: in review, the attach is a no-op; anywhere else
      the attach is refused. Re-attaching a blocked card's own PR would clear its block,
      which may be the review gate asking for a human, and re-arm the gate without one.
      Unblocking is a deliberate ``board_unblock_feature``. A card in a fix round on the
      PR is already being driven back to review by the loop.
    - One PR per card. A DIFFERENT PR takes the place of the card's own only when it is
      ``replaces``, the one the caller proved is closed. A PR under live review is never
      swapped out.
    - No open dependency."""
    fid = feature.get("id", "")
    itype = str(feature.get("issue_type") or "")
    if itype == LABEL_TASK:
        return f"{fid} is a task — a task enters review with its deliverable (board_deliver), not a PR"
    if itype != "feature":
        return f"{fid} is {'an ' + itype if itype else 'an untyped bead'}, not a coding feature — only a feature takes a PR"
    key = pr_key(pr_url)
    if not key[0]:
        return f"{pr_url!r} is not a GitHub pull request url (https://github.com/<owner>/<repo>/pull/<n>)"
    current = str(feature.get("pr_url") or "").strip()
    state = feature.get("board_state")
    if current and pr_key(current) == key:
        if state == "in_review":
            return ""
        if feature.get("blocked"):
            why = str(feature.get("blocked_reason") or "").strip() or "no reason recorded"
            return (
                f"{fid} already tracks {current} and is blocked ({why}) — attaching it again would lift that "
                f"block; unblocking is a deliberate decision: board_unblock_feature({fid})"
            )
        return (
            f"{fid} already tracks {current} and is {state} — the loop is driving it back to review on that PR, "
            "so there is nothing to attach"
        )
    if state == "in_review":
        if not current:
            return f"{fid} is in review with no PR recorded — repair the card before attaching one"
        return (
            f"{fid} is in review on {current} — the board will not swap the PR under a live review; close "
            "that PR (the reconcile then blocks the card) and attach the new one"
        )
    if current and pr_key(current) != pr_key(replaces):
        return (
            f"{fid} already carries PR {current} — the board tracks one PR per card, so another can take its "
            "place only once that one is closed"
        )
    labels = [label for label in feature.get("labels") or [] if label != LABEL_BLOCKED]
    lane = BeadsBoard.board_state({"status": feature.get("bead_status"), "labels": labels})
    if lane not in _ATTACH_SOURCE_LANES:
        return (
            f"{fid} is {lane}{' underneath its block' if feature.get('blocked') else ''} — attach_pr takes a card "
            "that passed the Ready gate (ready or in_progress, blocked or not); a backlog card has not (mark it "
            "ready first), and done and cancelled are terminal"
        )
    open_deps = list(feature.get("open_depends_on") or [])
    if open_deps:
        return (
            f"{fid} depends on open card(s) {', '.join(open_deps)} — attaching would put it into review, and "
            "possibly merge it, ahead of them; land those first or drop the dependency"
        )
    return ""


def knob_bool(cfg: dict, key: str, default: bool, *, strict: bool = True) -> bool:
    """A bool knob that also accepts the YAML/Settings string spellings — the console
    posts real booleans, but a hand-edited ``"false"`` must not read as on. THE one
    helper (the loop imports it; it used to have its own copy with drifting
    unknown-string semantics): ``strict`` raises ``ValueError`` on a spelling that is
    neither true nor false (the loop's constructor fails loudly, its ``reload`` keeps
    the current value); ``strict=False`` reads such a value as ``default`` — for a
    read path like ``annotate_next_action`` where a typo must not break a listing."""
    raw = (cfg or {}).get(key, default)
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
        if strict:
            raise ValueError(f"{key}={raw!r} is not a boolean")
        return default
    return bool(raw)


def merge_hold_next_action(feature: dict) -> str:
    """The next_action for a held card: ``merge-hold until <spec> (unmet)`` while any of
    its ``until`` specs reads unmet by its CACHED verdict (no network), else
    ``merge-hold (operator veto)`` (no ``until``, or every spec met)."""
    unmet = [str(r.get("spec") or "") for r in feature.get("merge_hold_until") or () if not r.get("met")]
    unmet = [u for u in unmet if u]
    if unmet:
        return NEXT_ACTION_MERGE_HOLD_UNTIL.format(specs=", ".join(unmet))
    return NEXT_ACTION_MERGE_HOLD


def merge_posture(
    feature: dict,
    *,
    auto_merge: bool,
    review_gate: bool,
    is_draft: bool | None = None,
    merged_verify_max: int = 0,
    head_sha: str = "",
    risk_config: dict | None = None,
) -> dict:
    """Decode an in_review feature's review/merge sub-state from its labels + the
    board's merge posture — pure, no GitHub read. ``is_draft`` (or a ``pr_draft``
    key on the row, when a join stamped one) says the PR is a GitHub draft — a fact
    this function never fetches itself. ``merged_verify_max`` is the board's live
    merged-state re-verify cap (#131); when it's positive and the feature's persisted
    ``merged-verify`` budget has passed it (the loop's one-time exhaustion sentinel,
    ADR 0326), an ``auto_merge`` card reads ``auto-merge held: merged-verify budget
    exhausted`` instead of ``auto-merge pending`` — the auto-merge edge is stuck on a
    stale ``merged-verified`` stamp the loop has stopped refreshing. Default 0 leaves
    the projection exactly as before (no exhaustion state).

    ``risk_config`` opts the listing into the last merge-edge risk evidence using
    the current project policy. The merge edge omits it so cached display evidence
    never prevents a fresh GitHub assessment.

    Returns ``{"blockers", "next_action", "awaiting_merge", "next_action_hint"}``:

    * ``blockers`` — the board-side reasons the loop's auto-merge edge would NOT merge
      right now (``state=…``, ``blocked``, ``merge-hold``, ``review in progress /
      changes requested``, ``no review-clean verdict``) — the exact phrases
      ``BoardLoop._auto_merge_blockers`` logs, which reuses this as its first half.
    * ``next_action`` — the operator-facing sentence for an in_review card, ``""``
      otherwise: ``awaiting-merge (auto_merge off)`` (reviewed + nothing board-side
      in the way + the loop will NOT merge — a human must, #208), ``auto-merge
      pending`` (the loop merges once GitHub reports CLEAN), ``review in progress``,
      ``changes requested``, ``awaiting review verdict (no review-clean)``,
      ``merge-hold (operator veto)`` (``merge-hold until <spec> (unmet)`` while the hold's
      ``until`` condition reads unmet, #676), ``blocked``, ``draft (run `gh pr ready`)`` (a
      known draft — ahead of the merge-posture cases, behind the review ones: the
      review gate still runs on a draft, the merge never does).
    * ``awaiting_merge`` — True only for the first case.
    * ``next_action_hint`` — for that case: which PR to merge, or where to turn
      auto_merge on.
    """
    labels = set(feature.get("labels") or [])
    state = feature.get("board_state")
    blockers: list[str] = []
    if state != "in_review":
        blockers.append(f"state={state}")
    if feature.get("blocked"):
        blockers.append("blocked")
    if LABEL_MERGE_HOLD in labels:
        blockers.append("merge-hold")
    if LABEL_REVIEW_PENDING in labels or LABEL_CHANGES_REQUESTED in labels:
        blockers.append("review in progress / changes requested")
    elif review_gate and LABEL_REVIEW_CLEAN not in labels:
        # The gate is on but never recorded a clean verdict for THIS head (an
        # inert gate, a pre-upgrade card, an operator unblock) — not reviewed.
        blockers.append("no review-clean verdict")
    elif review_gate and head_sha:
        # A clean verdict is only a verdict about the code it READ (#323). If the live
        # head has moved since, the PASS describes a head that no longer exists and must
        # not open the merge edge — the push that moved it is unreviewed by construction.
        # This replaces the check-then-write dance the first cuts attempted: a push can
        # always land after any check, but it can never make a pinned sha match a head it
        # is not. An UNPINNED clean verdict (written before this shipped) fails closed.
        pinned = next(
            (
                str(l)[len(LABEL_REVIEW_CLEAN_SHA_PREFIX) :]
                for l in labels
                if str(l).startswith(LABEL_REVIEW_CLEAN_SHA_PREFIX)
            ),
            "",
        )
        if not pinned:
            # GRANDFATHERED, deliberately. A verdict written before this shipped carries no
            # pin, and treating that as a blocker would strand every in-flight card on
            # rollout — a fleet-wide stall, which is a worse and far more likely outcome
            # than the race this closes. An unpinned verdict is exactly as trusted as it
            # was yesterday: no new risk, no regression. Every verdict written from now on
            # pins, so the exposure drains as cards cycle rather than in one migration.
            pass
        elif pinned != str(head_sha)[:SHORT_SHA_LEN]:
            # The pin is stored SHORT (label cap), so compare like for like — a caller
            # passing a full head sha must still match its own pin.
            blockers.append(f"review-clean verdict is for {pinned}, head is {str(head_sha)[:SHORT_SHA_LEN]}")

    out = {"blockers": blockers, "next_action": "", "awaiting_merge": False, "next_action_hint": ""}
    if state != "in_review":
        return out
    if feature.get("blocked"):
        out["next_action"] = NEXT_ACTION_BLOCKED
    elif LABEL_MERGE_HOLD in labels:
        out["next_action"] = merge_hold_next_action(feature)
    elif LABEL_REVIEW_PENDING in labels:
        out["next_action"] = NEXT_ACTION_REVIEW_IN_PROGRESS
    elif LABEL_CHANGES_REQUESTED in labels:
        out["next_action"] = NEXT_ACTION_CHANGES_REQUESTED
    elif review_gate and LABEL_REVIEW_CLEAN not in labels:
        out["next_action"] = NEXT_ACTION_AWAITING_VERDICT
    elif (is_draft if is_draft is not None else feature.get("pr_draft")) is True:
        out["next_action"] = NEXT_ACTION_DRAFT
    elif auto_merge:
        # ADR 0326: the merged-state re-verify budget is spent while base keeps moving,
        # so the loop has stopped refreshing the `merged-verified:<sha>` stamp and the
        # auto-merge edge can never clear its "stamp is stale" blocker. `budget >
        # merged_verify_max` is precisely the loop's one-time exhaustion sentinel
        # (`budget:merged-verify:<max+1>`) — a gate-run spend can only reach the cap, so
        # anything past it is the sentinel. Compared against the LIVE cap, so raising
        # `merged_verify_max` (or an operator budget reset) drops back to
        # `auto-merge pending` with no restart.
        if merged_verify_max and budgets_from_labels(feature.get("labels")).get("merged-verify", 0) > merged_verify_max:
            out["next_action"] = NEXT_ACTION_MERGED_VERIFY_EXHAUSTED
            out["next_action_hint"] = (
                f"merged-verify budget ({merged_verify_max}) is exhausted and base keeps moving — the loop will "
                f"NOT auto-merge until you reset it (board_reset_merged_verify_budget {feature.get('id', '')}), "
                "raise merged_verify_max in Settings ▸ Project Board, or the base stops moving"
            )
        else:
            out["next_action"] = NEXT_ACTION_AUTO_MERGE_PENDING
    else:
        n = pr_number(feature.get("pr_url", ""))
        out["next_action"] = NEXT_ACTION_AWAITING_MERGE
        out["awaiting_merge"] = True
        out["next_action_hint"] = (
            f"auto_merge is off — merge {'#' + n if n else 'the PR'} or turn it on in Settings ▸ Project Board"
        )
    if risk_config is not None and out["next_action"] == NEXT_ACTION_AUTO_MERGE_PENDING:
        enabled, paths = risk_hold.settings(risk_config, feature)
        reason = risk_hold.evidence(feature, paths) if enabled else ""
        if reason:
            out["blockers"].append(f"{risk_hold.ACTION} ({reason})")
            out["next_action"] = risk_hold.ACTION
            out["next_action_hint"] = f"Merge {feature.get('pr_url') or 'the PR'} by hand: {reason}"
    return out


# ── parked-task deliverable posture (#305) ───────────────────────────────────────
# A task-type bead (#217) ships a deliverable, not a coder PR. When its assignee is a
# human / unassigned (not a dispatchable ACP agent), the loop claims it to `in_progress`
# and leaves it there to await an OUT-OF-BAND delivery (`record_delivery` via the API /
# chat) — no drive is spawned, no slot held (loop._dispatch_task → "parked"). That
# parked card owed the PM nothing that said "this is waiting on a delivery" — the task
# sibling of the in_review `awaiting-merge` gap (#208). A task the loop IS actively
# driving (an ACP-agent assignee → a live drive) is WORKING, not awaiting, so the tell
# is `loop.live_drive(fid)`: the same process-stable registry the cancel verbs read.
# Pull-only — no host-inbox / ADR 0070 background-result push nudge.
NEXT_ACTION_AWAITING_DELIVERABLE = "awaiting deliverable"
# A DELIVERED task (in_review, no PR) awaiting its task-lane Done edge — record_verification
# (board_verify), NOT a coder-PR merge or a review-gate verdict. ADR 0078 makes task
# verification a SEPARATE Done edge from the coding review gate, so a task sitting in in_review
# reads this instead of merge_posture's coding wording (`awaiting review verdict (no
# review-clean)`) — the real transition that advances the card is a verifier's approval.
NEXT_ACTION_AWAITING_VERIFICATION = "awaiting verification"


def _live_merged_verify_max() -> int | None:
    """The running loop's ``merged_verify_max`` (#490), or None when no loop is running in
    this process (or it can't be reached). Lazily imported, like ``_live_drive_predicate``:
    ``loop`` imports ``store``."""
    try:
        from .loop import live_loop

        loop = live_loop()
    except Exception:  # noqa: BLE001 — a listing must not crash on the loop read
        return None
    value = getattr(loop, "merged_verify_max", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def merge_state_hold_posture(feature: dict) -> dict | None:
    """``{"next_action", "awaiting_merge", "next_action_hint"}`` for an ``auto-merge
    pending`` card whose PR the merge edge last read as UNSTABLE / BLOCKED (#495), else
    None. Process state the loop records (``merge_state_hold``), no GitHub call."""
    hold = merge_state_hold.hold_for(str(feature.get("id") or ""))
    if not hold:
        return None
    status, checks = hold["status"], hold["checks"]
    sentence = f"{NEXT_ACTION_MERGE_STATE_HOLD_PREFIX} ({status})"
    if checks:
        sentence += " — " + "; ".join(checks)
    meaning = (
        "a required check or review is not satisfied (unresolved review threads count)"
        if status == "BLOCKED"
        else "a check is pending or failing"
    )
    n = pr_number(feature.get("pr_url", ""))
    return {
        "next_action": sentence,
        "awaiting_merge": False,
        "next_action_hint": (
            f"GitHub reads {'#' + n if n else 'the PR'} as {status}: {meaning}. The loop merges only on CLEAN "
            "and re-checks every merge poll — clear what is outstanding on the PR (a failing check, an "
            "uncleared review panel, open review threads), or label the card merge-hold to hand it to a human"
        ),
    }


def _live_drive_predicate():
    """The default ``is_driven`` for ``annotate_next_action``: True when the loop holds a
    live drive for the fid. Lazily imported (``loop`` imports ``store``, so a top-level
    import would cycle) and fail-safe — a pull-only listing must never break, so if the
    loop module can't be reached an unknown drive state reads as parked (awaiting)."""
    try:
        from .loop import live_drive
    except Exception:  # noqa: BLE001 — a listing must not crash on the drive-registry read
        return lambda _fid: False
    return lambda fid: live_drive(fid) is not None


def task_posture(feature: dict, *, is_driven) -> dict:
    """The task-lane sibling of ``merge_posture`` (#305, #217). Returns the SAME
    ``{"next_action", "awaiting_merge", "next_action_hint"}`` shape for the two states a
    task-type bead owes the PM a next action in, all-empty otherwise:

    * ``in_review`` — a DELIVERED task awaiting its task-lane Done edge, ``record_verification``
      (``board_verify``). A task has no PR to merge and no review-gate verdict to await — ADR
      0078 makes task verification a SEPARATE Done edge from the coding review gate — so it reads
      ``awaiting verification`` (the real transition that advances it), NOT ``merge_posture``'s
      coding wording ``awaiting review verdict (no review-clean)``. A ``blocked`` in_review task
      keeps its own ``blocked`` posture (as ``merge_posture`` projects for a blocked coding card).
    * ``in_progress`` with no live drive — a card the loop claimed and left in_progress because
      its assignee is a human / unassigned (not a dispatchable ACP agent), so nothing moves it
      but a ``board_deliver``. It reads ``awaiting deliverable`` with a hint naming
      ``board_deliver(<id>, text=…)`` and the awaited assignee.

    Empty (no posture) for everything else:

    * a coding feature (``issue_type`` != ``task``) — its next action lives in ``merge_posture``
      / ``review_fix_posture``;
    * a task in any other state (``backlog`` / ``ready`` / ``done``);
    * a blocked in_progress task (its own blocked posture, not awaiting);
    * a task the loop is actively driving (``is_driven(fid)`` True — an ACP-agent assignee whose
      drive is live): it is working, not awaiting.

    ``is_driven`` is a fid→bool predicate (default: the loop's live-drive registry) so
    the signal is pull-only — no per-row network, no host-inbox / ADR 0070 push."""
    out = {"next_action": "", "awaiting_merge": False, "next_action_hint": ""}
    if feature.get("issue_type") != LABEL_TASK:
        return out
    state = feature.get("board_state")
    fid = feature.get("id", "")
    if state == "in_review":
        # A delivered task awaiting record_verification — its Done edge. A blocked one keeps the
        # `blocked` projection merge_posture would have given it (blocked wins); otherwise it is
        # `awaiting verification`, never the coding review-gate wording.
        if feature.get("blocked"):
            out["next_action"] = NEXT_ACTION_BLOCKED
            return out
        out["next_action"] = NEXT_ACTION_AWAITING_VERIFICATION
        out["next_action_hint"] = (
            f"verify the delivered work and close it with board_verify({fid}) "
            f"(or board_verify({fid}, approved=false, feedback=…) to requeue it)"
        )
        return out
    if state != "in_progress":
        return out
    if feature.get("blocked") or is_driven(fid):
        return out
    assignee = str(feature.get("assignee") or "").strip()
    out["next_action"] = NEXT_ACTION_AWAITING_DELIVERABLE
    out["next_action_hint"] = (
        f"awaiting {assignee or 'an out-of-band delivery'} — record it with board_deliver({fid}, text=…)"
    )
    return out


def review_fix_posture(feature: dict) -> dict:
    """The active-review-fix sibling of ``task_posture`` (#347). Returns the SAME
    ``{"next_action", "awaiting_merge", "next_action_hint"}`` shape, all-empty except for a
    CODING card the review gate bounced and requeued — ``ready`` / ``in_progress`` (the
    re-drive window), NOT blocked, carrying the ``changes-requested`` label that rode the
    requeue. It reads ``fixing review findings`` with a hint pointing at the bead's
    findings, so the PM sees a live fix round instead of ``-`` (``merge_posture`` covers
    ONLY in_review, and the card left in_review when it bounced).

    Empty (no posture) for everything else: an in_review card (``merge_posture``'s lane),
    a task-type bead (``task_posture``'s), a blocked card (its own posture wins), and any
    card without ``changes-requested`` (never bounced, or already re-armed to review-pending
    → back in_review). Labels + state only, no per-row network."""
    out = {"next_action": "", "awaiting_merge": False, "next_action_hint": ""}
    if feature.get("issue_type") == LABEL_TASK or feature.get("blocked"):
        return out
    if feature.get("board_state") not in ("ready", "in_progress"):
        return out
    if LABEL_CHANGES_REQUESTED not in set(feature.get("labels") or []):
        return out
    out["next_action"] = NEXT_ACTION_FIXING_REVIEW
    out["next_action_hint"] = (
        "the review gate requested changes — the coder is re-driving the fix; see the review findings on the bead"
    )
    return out


def blocked_before_ready(feature: dict) -> bool:
    """A card blocked while still in backlog — open, never promoted, no ``ready`` label
    (#406). The loop only ever blocks ready and in-flight cards, so a block here was set by
    a person or an agent. Nothing may move such a card on its own: the blocked sweep's
    self-heal requeues to ``ready``, which for a card that never passed the Ready gate means
    promoting it straight past it."""
    labels = feature.get("labels") or []
    return bool(feature.get("blocked")) and feature.get("bead_status") == "open" and LABEL_READY not in labels


def stranded_posture(feature: dict, *, cancelled: frozenset | set = frozenset()) -> dict:
    """The stranded-card sibling of ``review_fix_posture`` (#406): a card outside the
    ready lane whose recorded dependencies have ALL closed, so nothing on the board is
    left waiting except a verb only the PM or a human can run. Same ``{"next_action",
    "awaiting_merge", "next_action_hint"}`` shape; labels, state and the row's own
    ``depends_on`` / ``open_depends_on`` only, no per-row network.

    Two shapes, told apart because only one of them is safe to act on blind:

    * **backlog** → ``dependencies closed — promote``: never promoted, and every card it
      waited on has closed. Promotion is the next step, and the Ready gate still decides
      whether it is fit to build. A ``deferred`` or ``designing`` backlog card is excluded —
      it is parked on purpose, for something other than its dependencies
      (``board_mark_designing`` parks one, ``board_mark_ready`` unparks it).
    * **blocked in backlog** (``blocked_before_ready`` — set by hand, never by the loop) →
      ``blocked — dependencies closed``: every dependency closed, but the block is someone's
      decision with its own reason, and that reason may be unrelated. It is surfaced, and
      NEVER cleared on anyone's behalf.

    "Closed" is what beads' own dependency gate counts, merged OR cancelled. A dependency
    ``cancelled`` names (the ids of cancelled cards in the same listing) was a scope cut,
    not a delivery, so its hint asks to confirm the card still makes sense first; a
    dependency outside the listing reads as plainly closed.

    Empty for everything else, and for a card with no dependencies at all: without a
    recorded edge there is nothing to say has cleared. ``ready`` + ``depends_on`` is not
    here either — that one the dag gate already releases on its own."""
    out = {"next_action": "", "awaiting_merge": False, "next_action_hint": ""}
    deps = [str(d) for d in feature.get("depends_on") or [] if str(d)]
    if not deps or feature.get("open_depends_on"):
        return out
    fid = feature.get("id", "")
    labels = set(feature.get("labels") or [])
    dropped = [d for d in deps if d in cancelled]
    closed = (
        f"{', '.join(dropped)} {'was' if len(dropped) == 1 else 'were'} CANCELLED, not merged — confirm "
        "this card still makes sense before it moves"
        if dropped
        else f"every card it depends on has closed ({', '.join(deps)})"
    )
    state = feature.get("board_state")
    if state == "backlog":
        if feature.get("bead_status") == "deferred" or LABEL_DESIGNING in labels:
            return out
        out["next_action"] = NEXT_ACTION_DEPS_CLEARED
        out["next_action_hint"] = (
            f"{closed} — promote it with board_mark_ready({fid}), the Ready gate still applies; or, parked "
            f"on purpose, board_mark_designing({fid})"
        )
    elif state == "blocked" and blocked_before_ready(feature):
        out["next_action"] = NEXT_ACTION_BLOCKED_DEPS_CLEARED
        out["next_action_hint"] = (
            f"{closed}, but a block is never cleared for you — if they were why it was blocked, "
            f"board_unblock_feature({fid}) then board_mark_ready({fid})"
        )
    return out


# ── publish gates (`waits_for`) + release-freeze merge holds ──────────────────────
# A pre-claim card (backlog/ready) whose publish gates are not all met reads
# `waiting on publish: <what>` — from the gate CACHE the loop's ready sweep fills, never
# a network read here. An in_review card the auto-merge edge held because its repo is
# mid-release reads `held: release freeze (<evidence>)`.
NEXT_ACTION_RELEASE_FREEZE_PREFIX = "held: release freeze"


def publish_gate_posture(feature: dict) -> dict:
    """``{"next_action", "awaiting_merge", "next_action_hint"}`` for a card waiting on an
    unmet publish gate, else an empty next_action. Only a card the loop could still
    claim (backlog/ready, not blocked) is "waiting" — past the claim, gates no longer
    gate anything."""
    out = {"next_action": "", "awaiting_merge": False, "next_action_hint": ""}
    if not feature.get("waits_for") or feature.get("board_state") not in ("backlog", "ready") or feature.get("blocked"):
        return out
    sentence = publish_gates.unmet_sentence(publish_gates.card_status(feature))
    if not sentence:
        return out
    out["next_action"] = sentence
    out["next_action_hint"] = (
        "the loop re-checks each gate while the card is ready (an unmet gate about every "
        f"{int(publish_gates.UNMET_TTL_S)}s, a failed check with backoff) and claims it the moment all hold; "
        f"board_check_gates {feature.get('id', '')} checks now"
        + (" — a backlog card still needs board_mark_ready" if feature.get("board_state") == "backlog" else "")
    )
    return out


def review_coverage_hold_posture(feature: dict) -> dict | None:
    """``{"next_action", "awaiting_merge", "next_action_hint"}`` for an ``auto-merge
    pending`` card whose merge edge is holding on an INCOMPLETE external-panel pass at the
    PR head (``require_complete_review``), else None. Process state the loop records
    (``review_coverage_hold``), no GitHub call."""
    hold = review_coverage_hold.hold_for(str(feature.get("id") or ""))
    if not hold:
        return None
    n = pr_number(feature.get("pr_url", ""))
    asked = "a re-review was requested on the PR" if hold.get("summoned") else "a re-review request is pending"
    return {
        "next_action": review_coverage_hold.NEXT_ACTION,
        "awaiting_merge": False,
        "next_action_hint": (
            f"the QA panel's pass at {str(hold['head'])[:SHORT_SHA_LEN]} on {'#' + n if n else 'the PR'} was "
            f"incomplete ({'; '.join(hold['signals'])}) and this project sets require_complete_review — "
            f"{asked}; the loop merges once a complete pass clears the head, or a push re-reviews it"
        ),
    }


def read_review_queue(*, repo: str = "", pr: str = "") -> dict | None:
    """Optional sibling telemetry via the host listener; failures are always no data.

    Async callers must offload this bounded synchronous read to a worker.
    """
    try:
        from graph.sdk import config as host_config

        port = int(host_config().port)
        if not 0 < port < 65536:
            return None
        url = f"http://127.0.0.1:{port}/api/plugins/pr-reviewer/queue"
        if repo and pr:
            url += "?" + urlencode({"repo": repo, "pr": pr})
        with urlopen(url, timeout=0.5) as response:
            data = json.load(response)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 — optional telemetry, including older/missing plugins
        return None


def _review_queue_action(data: dict | None) -> str:
    if not isinstance(data, dict):
        return NEXT_ACTION_REVIEW_IN_PROGRESS
    state = data.get("state")
    if state == "queued":
        position = data.get("position")
        if type(position) is not int or position < 1:
            return NEXT_ACTION_REVIEW_IN_PROGRESS
        text = f"review queued behind {position - 1}"
    elif state == "running":
        text = "review running"
    else:
        return NEXT_ACTION_REVIEW_IN_PROGRESS
    eta = data.get("eta_verdict_s")
    if type(eta) in (int, float) and math.isfinite(eta) and eta >= 0:
        text += f" (ETA ~{math.ceil(eta / 60)} min)"
    return text


def annotate_next_action(feats: list[dict], cfg: dict, *, is_driven=None) -> list[dict]:
    """Stamp ``next_action`` / ``awaiting_merge`` / ``next_action_hint`` on every row
    that owes the PM a next action — a coding ``in_review`` card from the board's config
    (``auto_merge``, ``review_gate``, via ``merge_posture``) and a task-type bead via
    ``task_posture``: ``awaiting verification`` for a delivered ``in_review`` task (its
    record_verification Done edge, ADR 0078) and ``awaiting deliverable`` for a parked
    ``in_progress`` one (#305); and a backlog or backlog-blocked card whose every
    dependency has closed, via ``stranded_posture`` (#406). A task is routed to
    ``task_posture`` first, so the coding review-gate wording never lands on it. Labels +
    config plus best-effort local queue telemetry. Rows in any other state are left untouched (the
    payload shape for them is unchanged). Mutates and returns ``feats``.

    ``cfg`` is the board's LIVE config dict (the one ``register()`` hands the loop, the
    routers and the tools alike; ``BoardLoop.reload`` writes every changed live knob
    back into it), so a Settings save flips the posture without a restart.

    ``is_driven`` is a fid→bool predicate deciding whether a task is being actively
    driven (so it is working, NOT awaiting a deliverable); it defaults to the loop's
    live-drive registry and is injectable for tests.

    An ``auto_merge`` in_review card whose merged-state re-verify budget (#131) is spent
    while base keeps moving reads ``auto-merge held: merged-verify budget exhausted``
    (ADR 0326) — the loop's auto-merge edge is stuck on a stale ``merged-verified`` stamp
    it has stopped refreshing, with a hint naming the reset / raise-cap / wait remedies.
    Read from the live ``merged_verify_max`` cap in ``cfg`` (0/unlimited never exhausts).

    A row that ``annotate_ci_status`` stamped ``ci_status == "failing"`` is demoted:
    "merge #N" / "auto-merge pending" / the exhaustion hold on a red PR is the wrong hint
    — it reads ``ci failing``, ``awaiting_merge`` False, no hint. The review sub-states
    stand (a review in progress on a red PR is still a review in progress)."""
    auto_merge = knob_bool(cfg, "auto_merge", False, strict=False)
    review_gate = knob_bool(cfg, "review_gate", False, strict=False)
    # The board's LIVE merged-state re-verify cap (ADR 0326): read defensively — a
    # listing must never crash on a hand-edited value, so a non-int reads as 0 (no
    # exhaustion state), the same fail-open discipline as the bool knobs above.
    try:
        merged_verify_max = max(0, int(cfg.get("merged_verify_max", 5)))
    except (TypeError, ValueError):
        merged_verify_max = 0
    # #490: the running loop's cap wins. It is what actually wrote (and compares against)
    # the exhaustion sentinel; `merged_verify_max` is a restart knob, so a Settings save or
    # a re-registered route can hand this listing a config the loop is not running yet —
    # and a card the loop has parked read `auto-merge pending`.
    live = _live_merged_verify_max()
    if live is not None:
        merged_verify_max = live
    if is_driven is None:
        is_driven = _live_drive_predicate()
    # Which of this listing's cards were cancelled, so a stranded card can say its
    # dependency was a scope cut rather than a delivery (#406). A dependency outside the
    # listing (archived, or a state-filtered read) simply reads as closed.
    cancelled = frozenset(str(f.get("id")) for f in feats if f.get("board_state") == "cancelled")
    queue_cache = {}  # Per-poll PR cache, including unavailable results.
    for f in feats:
        # A task-type bead (#217) never merges a PR: its in_review Done edge is
        # record_verification and its parked in_progress state awaits a deliverable — both owned
        # by task_posture. Route it there FIRST so merge_posture's coding wording (`awaiting
        # review verdict (no review-clean)`) never lands on a task, while coding features keep
        # merge_posture's precedence unchanged (ADR 0078: task verification is a SEPARATE edge).
        if f.get("waits_for"):
            f["gates"] = publish_gates.card_status(f)  # cached verdicts, no network
        if f.get("issue_type") == LABEL_TASK:
            posture = task_posture(f, is_driven=is_driven)
            if not posture["next_action"]:
                posture = stranded_posture(f, cancelled=cancelled)  # #406: a task waits on dependencies too
            if not posture["next_action"]:
                posture = publish_gate_posture(f)
            if posture["next_action"]:
                f["next_action"] = posture["next_action"]
                f["awaiting_merge"] = posture["awaiting_merge"]
                f["next_action_hint"] = posture["next_action_hint"]
            continue
        posture = merge_posture(
            f, auto_merge=auto_merge, review_gate=review_gate, merged_verify_max=merged_verify_max, risk_config=cfg
        )
        if not posture["next_action"]:
            # #347: a coding card in an active review-fix round (bounced + requeued,
            # changes-requested riding the requeue) — re-driving a fix. Else #406: a card
            # outside the ready lane whose every dependency has closed.
            posture = review_fix_posture(f)
            if not posture["next_action"]:
                posture = stranded_posture(f, cancelled=cancelled)
            if not posture["next_action"]:
                posture = publish_gate_posture(f)
            if not posture["next_action"]:
                continue
        elif f.get("ci_status") == "failing" and posture["next_action"] in (
            NEXT_ACTION_AWAITING_MERGE,
            NEXT_ACTION_AUTO_MERGE_PENDING,
            NEXT_ACTION_MERGED_VERIFY_EXHAUSTED,
            NEXT_ACTION_DRAFT,
            risk_hold.ACTION,
        ):
            posture = {"next_action": NEXT_ACTION_CI_FAILING, "awaiting_merge": False, "next_action_hint": ""}
        elif posture["next_action"] == NEXT_ACTION_AUTO_MERGE_PENDING:
            # The loop's merge edge found the card's repo mid-release and held the merge
            # (release_freeze). Process state the loop records, read here without a call.
            hold = release_freeze.hold_for(str(f.get("id") or ""))
            if hold:
                posture = {
                    "next_action": f"{NEXT_ACTION_RELEASE_FREEZE_PREFIX} ({hold['evidence']})",
                    "awaiting_merge": False,
                    "next_action_hint": (
                        "the repo is preparing a release, and a merge now would restart the release's checks — "
                        "the loop re-checks every merge poll and merges once the freeze lifts "
                        "(release_freeze in the project entry configures or disables this)"
                    ),
                }
            else:
                posture = review_coverage_hold_posture(f) or merge_state_hold_posture(f) or posture
        if posture["next_action"] == NEXT_ACTION_REVIEW_IN_PROGRESS:
            # Process-local scheduling evidence, owned by the live loop (#478).
            from .loop import live_loop

            reason = getattr(live_loop(), "_review_not_running", {}).get(f.get("id"), "")
            if reason:
                posture = {**posture, "next_action": f"review not running: {reason}"}
            else:
                key = pr_key(f.get("pr_url"))
                if all(key):
                    if key not in queue_cache:
                        queue_cache[key] = read_review_queue(repo=key[0], pr=key[1])
                    posture = {**posture, "next_action": _review_queue_action(queue_cache[key])}
        f["next_action"] = posture["next_action"]
        f["awaiting_merge"] = posture["awaiting_merge"]
        f["next_action_hint"] = posture["next_action_hint"]
    # Add ownership after the lane-specific posture so dependency-release guidance survives.
    for f in feats:
        if f.get("blocked") and f.get("blocked_class") == AGENT_HOLD_CLASS:
            reason = str(f.get("blocked_reason") or "").strip() or "no reason recorded"
            prior = f.get("next_action_hint", "")
            hint = f"held by agent ({AGENT_HOLD_CLASS}): {reason}; release with board_unblock_feature({f['id']})"
            f["next_action_hint"] = f"{hint}. {prior}" if prior and not prior.startswith("held by agent (") else hint
            f["next_action"] = f.get("next_action") or "held by agent"
            f["awaiting_merge"] = False
    for f in feats:
        context = work_snapshot.recovery_context(f)
        if context:
            f["recovery_context"] = context
    return feats


def escalation_enabled(cfg: dict) -> bool:
    """Escalation is opt-in: a `coders` map (tier → delegate) with >1 distinct
    delegate. A single ACP coder ⇒ no ladder (one dispatch then Blocked; CI fail
    parks for the operator), so difficulty/tier stay irrelevant — shared by the
    loop (initial dispatch) and the API (`/ci`) so they apply the same policy."""
    coders = normalize_coder_tiers((cfg or {}).get("coders") or {})
    return len({str(v) for v in coders.values()}) > 1


# Board cache keyed by workspace (db, repo, base_branch). The loop, API, and tools
# that share a workspace still share one BeadsBoard, but a DIFFERENT db/repo gets
# its own — so a configured `db_path` actually pins the workspace and a config
# reload with a new db gets a fresh board. The old single global ignored its kwargs
# after the first call, collapsing every board onto whichever db the first caller
# happened to use — defeating db_path and any per-instance isolation (ADR 0055 P0).
# The db slot is always the RESOLVED path (a blank db_path resolves to the instance
# default before keying, D3 #260) — per-project boards then share the one db while
# keying their own repo/base_branch.
_BOARDS: dict[tuple[str, str, str], BeadsBoard] = {}


def get_store(db: str | None = None, **kw) -> BeadsBoard:
    """The shared board for a workspace. A blank ``db`` (no configured db_path)
    resolves to the instance-default store (D3, #260 — ``default_db_path``): every
    project's board then carries the SAME db — one store per instance, no `br init`
    in any project repo — while keying its own repo/base_branch so per-project reads
    (the Ready gate's path checks) run against their own checkout. An explicit db is
    the operator override and pins verbatim."""
    db = db or default_db_path()
    key = (db, kw.get("repo", "."), kw.get("base_branch", "main"))
    board = _BOARDS.get(key)
    if board is None:
        board = BeadsBoard(db, **kw)
        _BOARDS[key] = board
    return board


# Sentinel for reconfigure_cached_store: distinguishes "leave this knob alone" from an
# explicit `None`/`{}` that CLEARS it — a difficulty_tiers reload must not wipe the live
# project map (and vice versa), so an omitted knob is skipped rather than applied as None.
_RECONFIG_UNSET = object()


def reconfigure_cached_store(
    db: str | None = None,
    *,
    repo: str = ".",
    base_branch: str = "main",
    projects=_RECONFIG_UNSET,
    default_project: str = "",
    difficulty_tiers=_RECONFIG_UNSET,
) -> bool:
    """Apply project routing and/or the difficulty→tier map to an existing shared board.

    Reload must not call :func:`get_store`: constructing a board can probe/fetch
    ``br`` while the host is synchronously applying Settings. The loop only needs
    to refresh the object it has already used; a board first created after reload
    receives the new routing through its normal constructor kwargs. A blank ``db``
    resolves through the same instance default as :func:`get_store`, so a loop
    configured without db_path finds the board get_store built.

    Each knob is applied only when the caller passes it (bd-l8sqf): a projects reload and a
    `difficulty_tiers` reload fire independently, so a difficulty-tier change must not wipe
    the live project map, nor the reverse. An omitted knob is left exactly as it is.
    """
    board = _BOARDS.get((db or default_db_path(), repo, base_branch))
    if board is None:
        return False
    if projects is not _RECONFIG_UNSET:
        board.reconfigure_projects(projects, default_project)
    if difficulty_tiers is not _RECONFIG_UNSET:
        board.reconfigure_difficulty_tiers(difficulty_tiers)
    return True
