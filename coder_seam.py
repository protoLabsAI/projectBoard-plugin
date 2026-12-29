"""The P2 board seam (ADR 0064): dispatch a feature's build through the `coder`
plugin's execution-grounded ``solve()`` ladder instead of a single
``delegate_to(acp)`` shot — greedy → best-of-k → tree-search → fusion, gated on
the feature's acceptance tests actually PASSING in a real worktree, never an LLM
judge.

**Composes** `plugins.coder.solve` (a separate, git-URL-installed plugin — imported
lazily/best-effort so this repo carries no hard dependency on it and no import-time
coupling) with THIS repo's own worktree primitives. The coder plugin never sees a
board worktree; it only supplies the deterministic ladder (`solve()`, `Budget`,
`Verdict`). Each candidate the ladder tries gets its OWN throwaway worktree — the
"independent-parallel acp attempts" `coder`'s own generator module already flags as
"the P2 path" (`plugins/coder/generate.py`) — and the winning (test-passing)
candidate is PROMOTED to the feature's canonical worktree/branch so the rest of the
drive (fixups, the pre-PR local gate, `open_pr`, the CI bounce, tier escalation) is
UNCHANGED; every other candidate is reaped.

**Honest degrade** (ADR 0064's no-LLM-judge rule, applied at the board layer): the
dispatch decision (``should_use_solve``) requires ALL THREE — the `coder` plugin
importable (the host has it enabled), the feature's acceptance criteria present
(the Ready gate's oracle), and a configured, runnable acceptance-test command (the
actual executable verifier — `solve()` cannot run prose). Missing any of the three
⇒ the caller falls back to today's single ``delegate_to(acp)`` shot; never a silent
best-of-k/judge substitute.

**Deferred** (see the ADR + the PR that lands this): compiling EARS acceptance
criteria into a generated test file. The simplest-correct path used here instead:
the coder is already prompted (``loop._build_prompt``) to write tests satisfying
the acceptance criteria as part of its definition of done; this module's ``verify``
just RUNS whatever tests exist in a candidate's worktree via the configured command
and gates on its exit code — real execution, no fabricated grounding.

**Rung 4 — fusion (ADR 0064 P3).** Fusion (e.g. ``protolabs/fusion``) is a strong
*generator* but, per the ADR, it **can't tool-call** — unlike the ``acp`` coder
(a real edit/verify session in the worktree), it can only return a plain chat
completion. So its candidate generation is a DIFFERENT shape from the ACP rungs:
``_fusion_prompt`` hands it the task + the CURRENT content of the feature's
declared ``files_to_modify`` (read from the base repo — fusion has no tool access
to look these up itself) and asks for the complete, final content of every file it
creates or changes; ``_parse_fusion_files`` extracts ``{path: content}`` from the
reply; ``_WorktreeSolveAdapter.generate_fusion`` writes those files into a fresh
worktree (the same throwaway-per-candidate discipline as the ACP rungs) and hands
the path to the SAME ``verify()`` — real acceptance tests, same oracle, no separate
judge. Wholesale file replacement (not a unified diff) is deliberate: an LLM
completion reliably reproduces a full file; a hand-rolled patch with drifted
context lines is a common failure mode `git apply` doesn't forgive. Only reached
when a ``fusion_delegate`` is configured (an ``openai``-type Delegate, already
resolved by the caller) — absent that, ``solve()`` gets ``fusion_generate=None``
and stops at tree-search exactly as before (honest degrade, unchanged).

**Fusion + large files — honest-degrade, not silent truncation.** Whole-file
replacement only works when a real completion can (a) see the WHOLE current file
and (b) reproduce the WHOLE new one — and the tighter constraint is usually the
OUTPUT side: a delegate's own ``max_tokens`` (often ~1024 by default, ~4K chars)
can truncate the response well before a merely-medium file's size, and
``OpenAiAdapter.dispatch`` doesn't surface ``finish_reason`` to tell a caller that
happened. So this module never attempts a full-file rewrite it can't stand behind:
``fusion_viable_for_files`` gates on the feature's ACTUAL on-disk file sizes
(per-file and combined) BEFORE fusion is ever dispatched — callers (``loop.py``,
``api.py``) check it and treat "not viable" exactly like "no fusion_delegate
configured" (``fusion_delegate=None`` for that dispatch). As a defensive backstop
(in case a caller skips the gate — direct ``test_rung`` callers, say)
``generate_fusion`` ALSO refuses to write a candidate file back over a
significantly larger original — a shrunk "complete" rewrite is far more likely a
truncated one than an honest tiny file than a real edit, so that file is left
unwritten (verify() then judges the candidate on what's actually there) rather
than risking data loss.

**``test_rung`` (operator-only diagnostic).** Verifying a specific rung — fusion
especially, only otherwise reached after three cheaper rungs fail — shouldn't
require contriving a task hard enough to fail its way there. ``test_rung`` runs
ONE named rung once against a feature's real acceptance tests in a throwaway
worktree that's ALWAYS reaped, win or lose — never promoted, no PR. Exposed via
api.py's ``test-rung`` route with no ``@tool`` wrapper, so it's operator-only,
not something the board's own lead agent can reach for itself."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import os
import re
import shlex
import concurrent.futures
import contextlib
import contextvars
import fnmatch
import sys
import threading
import time
import types
import hashlib
from collections import OrderedDict, deque
from collections.abc import Iterable
from pathlib import Path
from typing import Callable

from . import config, worktree

log = logging.getLogger("protoagent.plugins.project_board")


# ── Live coder monitoring (#84) ────────────────────────────────────────────────
# A per-feature, per-gen in-memory ring buffer fed by the ACP client's
# progress/thought/tool callbacks during a dispatch, and read by the board view's
# monitor drawer over GET …/features/{fid}/progress. Purely in-process and
# best-effort: it NEVER affects a build (a tap that can't wire falls back to an
# untapped dispatch) and is BOUNDED — a rolling thought tail, a capped tool-
# lifecycle history, and a lid on how many features are retained — so a long-lived
# loop can't leak memory.

_THOUGHT_TAIL_MAX = 500  # rolling thought tail, in CHARS — never a per-word accumulation
_ANSWER_TAIL_MAX = 700  # rolling tail of the coder's streamed ANSWER text (its own narration)
_PLAN_ENTRIES_MAX = 40  # latest ACP plan (the coder's live todo list), entry-capped
_TOOL_INPUT_PREVIEW_MAX = 200  # first chars of a tool call's raw input (the command/pattern)
_RECENT_TOOLS_MAX = 200  # rolling tool-lifecycle history per gen (start/end events)
_MAX_FEATURES = 64  # features retained (LRU-evicted) so a long loop stays bounded

# Patchable clock so tests can assert a deterministic elapsed_s.
_monotonic = time.monotonic

# Tool-input keys that carry a file location. The forwarded ACP tool event carries
# the raw input but NOT the structured `locations`, so we mine path-ish keys.
_LOCATION_KEYS = ("path", "file", "file_path", "filePath", "abs_path", "absolute_path", "filename")


def _infer_tool_kind(name: str) -> str:
    """Best-effort tool KIND from its name (the forwarded event has no `kind`)."""
    n = (name or "").lower()
    if any(w in n for w in ("read", "cat", "open", "view")):
        return "read"
    if any(w in n for w in ("edit", "write", "apply", "patch", "create", "update", "replace")):
        return "edit"
    if any(w in n for w in ("bash", "shell", "run", "exec", "terminal")):
        return "execute"
    if any(w in n for w in ("search", "grep", "glob", "find", "list")):
        return "search"
    return ""


def _extract_locations(tool_input) -> list[str]:
    """Best-effort file locations from a tool call's raw input (a JSON string or a
    dict). Mines path-ish keys; never raises on an odd shape (returns [])."""
    data = tool_input
    if isinstance(tool_input, str):
        s = tool_input.strip()
        if not s:
            return []
        try:
            data = json.loads(s)
        except (ValueError, TypeError):
            return []
    if not isinstance(data, dict):
        return []
    locs: list[str] = []
    for k in _LOCATION_KEYS:
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            locs.append(v.strip())
    for k in ("paths", "files", "locations"):
        v = data.get(k)
        if isinstance(v, (list, tuple)):
            locs.extend(str(x) for x in v if isinstance(x, (str, int)))
    seen: set = set()
    out: list[str] = []
    for loc in locs:  # de-dup, preserve order, cap
        if loc not in seen:
            seen.add(loc)
            out.append(loc)
    return out[:8]


# ── Display hygiene for the drawer (camera-ready monitor) ────────────────────────
# The coder works in an absolute worktree path (`<repo>/.worktrees/feat-…`), and its
# tool inputs, titles and narration carry that path verbatim — so the drawer printed
# `/Users/<you>/…/.worktrees/feat-bd-x-…/tests/test_cli.py` on every row. The monitor
# shows paths RELATIVE to the gen's worktree (or the repo it was cut from), falls back
# to the basename for anything else absolute, and never prints the home directory.
# Applied at SNAPSHOT time, so the buffer keeps the raw data and the persisted
# `coder-monitor:` comment is as clean as the live view.

# A narration replay shorter than this is left alone (mirrors protoAgent's
# `_SEGMENT_REPLAY_FLOOR`, #3979): a two-word segment equal to the next chunk can be real.
_SEGMENT_REPLAY_FLOOR = 8

# Tool-input keys that say WHAT a call does in plain words, in preference order. The
# drawer shows the first one present instead of the raw JSON args.
_DETAIL_KEYS = ("description", "command", "cmd", "pattern", "query", "url", "prompt")


def _display_roots(root: str) -> list[str]:
    """The prefixes a path is made relative to, longest first: the worktree (as given
    and resolved, since macOS hands out both `/tmp/…` and `/private/tmp/…`) and the repo
    a `.worktrees/<name>` checkout was cut from (a coder that reads the main checkout
    by its absolute path still shows `tinytodo/cli.py`)."""
    roots: list[str] = []
    for r in (root, os.path.realpath(root) if root else ""):
        r = (r or "").rstrip("/")
        if not r or r in roots:
            continue
        roots.append(r)
        marker = "/.worktrees/"
        if marker in r:
            parent = r.split(marker, 1)[0]
            if parent and parent not in roots:
                roots.append(parent)
    return sorted(roots, key=len, reverse=True)


def _display_path(path, roots: list[str]) -> str:
    """One location as the drawer shows it: relative to the first root it sits under,
    else its basename when absolute (or home-relative), else unchanged."""
    s = str(path or "").strip()
    if not s:
        return s
    for r in roots:
        if s == r:
            return os.path.basename(r) or s
        if s.startswith(r + "/"):
            return s[len(r) + 1 :] or os.path.basename(r)
    if s.startswith(("/", "~")) or re.match(r"^[A-Za-z]:[\\/]", s):
        return os.path.basename(s.rstrip("/\\")) or s
    return s


# An absolute-path token running to the END of a string — what a clipped tool title
# leaves behind ("cd \"/Users/me/demo/tiny-to"): if it is a prefix of a root, it is the
# worktree path cut short and reads as "…".
_TRAILING_PATH_RE = re.compile(r"/[^\s\"'`]*$")
# A command's leading `cd <worktree> && ` — the coder already runs in the worktree, so on
# the drawer that prefix is noise in front of the actual command.
_LEADING_CD_RE = re.compile(r"^cd\s+(\"[^\"]*\"?|'[^']*'?|\S+)\s*(?:&&|;)\s*")


def _scrub_text(text, roots: list[str], *, command: bool = False) -> str:
    """Free text (a tool title, input preview, narration) with every root prefix
    stripped and the home directory shown as `~` — never `/Users/<name>/…`. With
    ``command`` (a tool's title/detail), a leading ``cd <worktree> &&`` is dropped too."""
    s = str(text or "")
    if not s:
        return s
    # The clipped tail first: a shorter root (the repo) would otherwise eat a prefix of
    # the cut-short worktree path and leave `.worktrees/` behind.
    m = _TRAILING_PATH_RE.search(s)
    tok = m.group(0).rstrip("/") if m else ""
    if len(tok) >= 8 and tok not in roots and any(r.startswith(tok) for r in roots):
        s = s[: m.start()] + "…"
    for r in roots:
        s = s.replace(r + "/", "").replace(r, os.path.basename(r) or r)
    if command:
        cd = _LEADING_CD_RE.match(s)
        if cd:
            target = cd.group(1).strip("\"'")
            if target in ("…", ".") or target.endswith("…") or any(target == os.path.basename(r) for r in roots):
                s = s[cd.end() :] or s
    home = os.path.expanduser("~").rstrip("/")
    if home and home != "/" and len(home) > 1:
        s = s.replace(home + "/", "~/").replace(home, "~")
    return s


def _tool_detail(tool_input) -> str:
    """A plain-words line for a tool call: its ``description`` (claude-agent-acp's Bash
    carries one), else the command / pattern / query, from the FULL input — the raw
    preview is a 200-char cut of JSON that rarely parses. ``""`` when nothing fits."""
    data = tool_input
    if isinstance(tool_input, str):
        s = tool_input.strip()
        if not s.startswith("{"):
            return ""
        try:
            data = json.loads(s)
        except (ValueError, TypeError):
            return ""
    if not isinstance(data, dict):
        return ""
    for k in _DETAIL_KEYS:
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            # Generous here: the worktree prefix it usually carries is stripped at
            # snapshot time, which then clips to the display cap.
            return " ".join(v.split())[: 4 * _TOOL_INPUT_PREVIEW_MAX]
    return ""


def _event_locations(event: dict) -> list[str]:
    """Structured ACP ``locations`` ({path, line}) when the host forwards them (protoAgent
    ≥ #3979), else the path-ish keys mined from the raw input."""
    raw = event.get("locations")
    if isinstance(raw, list) and raw:
        out: list[str] = []
        for loc in raw[:8]:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
                out.append(loc["path"].strip())
            elif isinstance(loc, str) and loc.strip():
                out.append(loc.strip())
        if out:
            return list(dict.fromkeys(out))
    return _extract_locations(event.get("input"))


class _GenBuffer:
    """One coder generation's live state (one ACP dispatch = one gen)."""

    __slots__ = (
        "gen",
        "tier",
        "run",
        "started",
        "ended",
        "last_event",
        "current_tool",
        "recent_tools",
        "thought_tail",
        "usage",
        "verify",
        "done",
        "answer_tail",
        "plan",
        "stop_reason",
        "root",
        "_paragraph",
        "_segment",
        "_segment_chunks",
    )

    def __init__(self, gen: int, tier: str = "", root: str = ""):
        self.gen = int(gen)
        self.tier = tier or ""
        # The worktree this gen's coder runs in — the drawer shows paths relative to it.
        self.root = str(root or "")
        # Work (a tool call or a plan update) happened since the last narration: the next
        # text chunk starts a new paragraph instead of gluing onto the previous sentence
        # ("…the feature.Let me check…") — the same rule protoAgent's delegation card and
        # ACP client apply (#3408, #3979).
        self._paragraph = False
        # The narration streamed since the last tool call, and how many chunks built it,
        # for the segment-replay guard: claude-agent-acp streams a text block as deltas and
        # then can re-send the WHOLE block as one more chunk (protoAgent #3979).
        self._segment = ""
        self._segment_chunks = 0
        # Dispatch epoch this gen belongs to (assigned by progress_begin). Scopes the
        # first-token check in dispatch_reached_model to the CURRENT dispatch so a
        # stale gen an earlier dispatch left in the buffer can't answer for it (#339).
        self.run = 0
        self.started = _monotonic()
        self.ended: float | None = None
        # Monotonic time of the last tool / thought / plan / answer event (#585). Seeds at
        # `started`, so a gen that produced nothing reads an idle gap equal to its whole
        # runtime. `snapshot()` exposes the gap (`idle_s`) — the silence the drive's
        # provider_stall branch keys on: a backend that stalls mid-build stops streaming
        # on every channel, so this clock stops advancing while the gen's elapsed keeps
        # climbing to the timeout.
        self.last_event = self.started
        self.current_tool: dict | None = None
        self.recent_tools: deque = deque(maxlen=_RECENT_TOOLS_MAX)
        self.thought_tail = ""
        self.answer_tail = ""
        self.plan: list | None = None
        self.usage: dict | None = None
        self.verify: dict | None = None
        self.done = False
        self.stop_reason: str | None = None

    def _mark_event(self) -> None:
        # A tool/thought/plan/answer event just arrived — the stream is alive. Advance
        # the idle clock (#585); the gap between it and the timeout is the stall signal.
        self.last_event = _monotonic()

    def add_thought(self, delta: str) -> None:
        # Coalesce into a ROLLING tail: append the delta, then keep only the last
        # _THOUGHT_TAIL_MAX chars. Never accumulates per-word chunks as a list.
        if not delta:
            return
        self._mark_event()
        self.thought_tail = (self.thought_tail + delta)[-_THOUGHT_TAIL_MAX:]

    def add_answer(self, delta: str) -> None:
        # Same rolling-tail discipline as thoughts: the coder's streamed answer text is
        # its own narration of what it's doing/finished — the drawer's best plain-words
        # signal — but unbounded accumulation is exactly what this buffer must never do.
        if not delta:
            return
        # The segment replay (#3979): exact whole-segment equality after >=2 chunks is the
        # adapter re-sending what it just streamed, never a model restating its paragraph
        # with no joiner. A host whose ACP client already drops it never reaches here.
        if self._segment_chunks >= 2 and len(delta) >= _SEGMENT_REPLAY_FLOOR and delta == self._segment:
            return
        self._mark_event()
        self._segment += delta
        self._segment_chunks += 1
        # Two narration runs with no work signal between can still arrive glued: the
        # coder's task-list calls become ACP plan updates the host may only hand over
        # at turn end. "…and implement.Now let me…" — a sentence end followed directly by
        # a capital, with no space, is never prose a model streams within one run.
        glued = bool(re.search(r"[.!?:]$", self.answer_tail) and re.match(r"[A-Z]", delta))
        if (self._paragraph or glued) and self.answer_tail and not self.answer_tail.endswith("\n"):
            delta = "\n\n" + delta.lstrip("\n")
        self._paragraph = False
        self.answer_tail = (self.answer_tail + delta)[-_ANSWER_TAIL_MAX:]

    def set_plan(self, entries) -> None:
        # Latest-wins: ACP `plan` updates carry the ENTIRE current plan each time
        # (the coder's live todo list), so replace — never append. Sanitized +
        # entry-capped so a runaway plan can't bloat the buffer.
        if not isinstance(entries, (list, tuple)):
            return
        self._mark_event()
        # A plan update is a work boundary like a tool call (narration after it is a new
        # paragraph); the replay guard's segment is deliberately NOT reset (#3979).
        self._paragraph = True
        plan = []
        for e in entries[:_PLAN_ENTRIES_MAX]:
            if isinstance(e, dict):
                plan.append(
                    {
                        "content": str(e.get("content") or "")[:200],
                        "status": str(e.get("status") or ""),
                        "priority": str(e.get("priority") or ""),
                    }
                )
        self.plan = plan

    def add_tool(self, event: dict) -> None:
        self._mark_event()
        phase = str(event.get("phase") or "")
        name = str(event.get("name") or "tool")
        kind = str(event.get("kind") or "") or _infer_tool_kind(name)
        tid = str(event.get("id") or name)
        if phase == "start":
            self._paragraph = True
            self._segment, self._segment_chunks = "", 0
            locs = _event_locations(event)
            # The raw input's head is the "what exactly is it running" line (the
            # command for execute, the pattern for search) — locations alone lose it.
            preview = str(event.get("input") or "")[:_TOOL_INPUT_PREVIEW_MAX]
            self.current_tool = {
                "id": tid,
                "name": name,
                "kind": kind,
                "locations": locs,
                "status": "running",
                "input_preview": preview,
                "detail": _tool_detail(event.get("input")),
            }
            self.recent_tools.append({"id": tid, "name": name, "kind": kind, "status": "start", "locations": locs})
        elif phase == "update":
            # A refinement of the OPEN call (#463, protoAgent#3691): claude-agent-acp opens
            # each tool with a placeholder title and empty args, then names it. Refresh the
            # live line and rename its start row in place — never a new row, and nothing for
            # a call that already ended or isn't the current one.
            cur = self.current_tool
            if not cur or cur.get("id") != tid or cur.get("status") != "running":
                # Not the live line — but claude-agent-acp opens parallel reads as a burst of
                # placeholder "Read File" calls and names each one after the next has
                # started. Name THAT call's own start row (matched by id), so the feed shows
                # "Read tests/helpers.py" with its file, not a placeholder; never a call
                # that already ended.
                ended = any(r.get("id") == tid and r.get("status") != "start" for r in self.recent_tools)
                if ended:
                    return
                for row in reversed(self.recent_tools):
                    if row.get("id") == tid and row.get("status") == "start":
                        locs = _event_locations(event) if (event.get("input") or event.get("locations")) else []
                        row.update(name=name, kind=kind, locations=locs or row.get("locations") or [])
                        break
                return
            old_name = cur.get("name")
            locs = (_event_locations(event) if (event.get("input") or event.get("locations")) else []) or (
                cur.get("locations") or []
            )
            cur.update(name=name, kind=kind, locations=locs)
            if event.get("input"):
                cur["input_preview"] = str(event.get("input"))[:_TOOL_INPUT_PREVIEW_MAX]
                cur["detail"] = _tool_detail(event.get("input")) or cur.get("detail") or ""
            for row in reversed(self.recent_tools):
                if row.get("status") == "start" and row.get("name") == old_name:
                    row.update(name=name, kind=kind, locations=locs)
                    break
        elif phase == "end":
            status = str(event.get("status") or "completed")
            if self.current_tool and self.current_tool.get("id") == tid:
                self.current_tool["status"] = status
                self.current_tool["output"] = str(event.get("output") or "")[:400]
                locs = self.current_tool.get("locations") or []
            else:
                # Not the live call: its files are on its own start row (by id).
                locs = next(
                    (
                        list(r.get("locations") or [])
                        for r in reversed(self.recent_tools)
                        if r.get("id") == tid and r.get("status") == "start"
                    ),
                    [],
                )
                self.current_tool = {"id": tid, "name": name, "kind": kind, "locations": locs, "status": status}
            self.recent_tools.append({"id": tid, "name": name, "kind": kind, "status": status, "locations": locs})

    def _clean_tool(self, row: dict | None, roots: list[str]) -> dict | None:
        if not row:
            return None
        out = dict(row)
        out["name"] = _scrub_text(out.get("name"), roots, command=True)
        out["locations"] = [_display_path(p, roots) for p in (out.get("locations") or [])]
        for k in ("input_preview", "detail", "output"):
            if out.get(k):
                out[k] = _scrub_text(out[k], roots, command=k == "detail")
        if out.get("detail"):
            out["detail"] = out["detail"][:_TOOL_INPUT_PREVIEW_MAX]
        # A clipped shell title that was all worktree path ("cd \"/Users/me/…/feat-x") says
        # nothing once scrubbed (`cd "…`): show the command itself instead.
        if re.fullmatch(r"cd\s+\S*…\S*", out["name"] or ""):
            out["name"] = out.get("detail") or "shell"
        # "Read /Users/me/…/.worktrees/feat-x/tests/hel" clipped by the host scrubs to
        # "Read …" — name the file from the call's own location instead.
        elif (out["name"] or "").endswith("…") and out["locations"]:
            out["name"] = out["name"][:-1].rstrip() + " " + out["locations"][0]
        return out

    def snapshot(self) -> dict:
        roots = _display_roots(self.root)
        return {
            "gen": self.gen,
            "tier": self.tier,
            "done": self.done,
            # A finished gen's clock FREEZES at progress_end — otherwise the drawer can't
            # tell a completed gen from a running one (panel finding on #89).
            "elapsed_s": round(max(0.0, (self.ended if self.ended is not None else _monotonic()) - self.started), 1),
            # Seconds the stream sat silent before the gen's clock stopped (#585): the gap
            # from the last tool/thought/plan/answer event to `ended` (or now, while live).
            # A fresh-build timeout whose idle_s is long is a stalled backend, not a
            # too-wide card — the drive retries it on the same tier (provider_stall).
            "idle_s": round(max(0.0, (self.ended if self.ended is not None else _monotonic()) - self.last_event), 1),
            "current_tool": self._clean_tool(self.current_tool, roots),
            "recent_tools": [self._clean_tool(r, roots) for r in self.recent_tools],
            "thought_tail": _scrub_text(self.thought_tail, roots),
            "answer_tail": _scrub_text(self.answer_tail, roots),
            "plan": list(self.plan) if self.plan else None,
            "usage": dict(self.usage) if self.usage else None,
            "verify": dict(self.verify) if self.verify else None,
            "stop_reason": self.stop_reason,
        }


# ── Reload-stable buffer slot (#178) ────────────────────────────────────────────
# `_progress` used to be a plain module global — so a plugin hot-reload (graph
# reload, `reload_plugins`) imported a FRESH module instance whose empty dict the
# newly-mounted API routes read, while the still-running dispatch loop (holding the
# OLD instance via its own import-time `from . import coder_seam`) kept streaming
# gens into the previous dict: the drawer answered "No live coder run" for a gen
# that was actively streaming. The buffer now lives on a process-stable holder — a
# synthetic (non-importable) entry in ``sys.modules``, which a plugin reload never
# replaces (it only re-imports the plugin's own package) — so every module instance
# in the process reads and writes the SAME dict. Adoption by SHARING, not copying:
# a copy would orphan the old loop's future writes all over again.
#
# Keyed by the loaded package name (the host mounts each plugin under its own
# synthetic package) so two boards in one host never share a buffer, while a reload
# of THIS plugin (same package name, fresh module object) finds its own slot. The
# prefix keeps the slot name from starting with the plugin package's own name, so a
# host that purges ``sys.modules`` by package prefix on reload can't purge it.
#
# Deliberately NOT filtered by board state on adoption (no "transfer only
# in_progress features"): this module has no store access, and the buffer is
# already bounded (_MAX_FEATURES LRU) and reset per fresh build (progress_new_run),
# so carried-over stale entries age out exactly as they always did.
_PROGRESS_SLOT_PREFIX = "project_board.coder_progress::"


def _progress_slot_name() -> str:
    pkg = __name__.rsplit(".", 1)[0] if "." in __name__ else __name__
    return _PROGRESS_SLOT_PREFIX + pkg


def _attach_progress() -> "tuple[OrderedDict[str, OrderedDict[int, _GenBuffer]], int, int]":
    """Attach to (or create) the process-stable live-monitor buffer. Returns
    ``(buffer, carried, live)``: the shared dict, how many features a PREVIOUS
    module instance left in it (0 on a fresh boot), and how many of those still
    have a running (not-done) gen. The carried gens hold the previous instance's
    ``_GenBuffer`` class — duck-typed everywhere they're read, never isinstance'd."""
    name = _progress_slot_name()
    holder = sys.modules.get(name)
    prev = getattr(holder, "progress", None)
    if isinstance(prev, OrderedDict):
        live = sum(1 for gens in prev.values() if any(not b.done for b in gens.values()))
        return prev, len(prev), live
    holder = types.ModuleType(name)
    holder.__doc__ = (
        "Process-stable holder for project_board's live coder-monitor buffer (#178) — "
        "a data slot that survives plugin reloads, not importable code."
    )
    holder.progress = OrderedDict()
    holder = sys.modules.setdefault(name, holder)  # atomic install — see store._br_lock
    # setdefault may hand back a holder ANOTHER caller installed first (ours is then
    # discarded) — report what that buffer actually carries, not the 0/0 our fresh one
    # would have. The counts feed the reload warning, so they have to be true.
    buf = holder.progress
    live = sum(1 for gens in buf.values() if any(not b.done for b in gens.values()))
    return buf, len(buf), live


# fid -> {gen -> _GenBuffer}. An OrderedDict so whole features LRU-evict cheaply.
# Attached to the process-stable slot above so it survives a plugin reload (#178).
_progress: "OrderedDict[str, OrderedDict[int, _GenBuffer]]"
_progress, _adopted_features, _adopted_live = _attach_progress()
if _adopted_features:
    # The splunk line for #178: a reload adopted the previous instance's buffer.
    log.warning(
        "[project_board] plugin reload: adopted the previous instance's coder-monitor "
        "buffer — %d feature(s) carried over (%d with a live gen)",
        _adopted_features,
        _adopted_live,
    )


def ensure_progress_attached() -> int:
    """``register()``'s mount-time hook (#178): make sure THIS module instance's
    ``_progress`` IS the process-stable shared buffer, and return how many features
    it currently carries. Import-time attachment normally already did this (the
    call is then a no-op); going through it at register() pins adoption to the
    plugin lifecycle — not the first progress poll after a reload — and repairs the
    one divergence left, the slot replaced from outside after this module was
    imported (adopt it: the slot is the single source of truth every instance must
    read AND write; keeping two live dicts is exactly the split this fix removes)."""
    global _progress
    buf, carried, live = _attach_progress()
    if buf is not _progress:
        log.warning(
            "[project_board] coder-monitor buffer slot changed after import — re-adopting "
            "(%d feature(s) carried over, %d with a live gen)",
            carried,
            live,
        )
        _progress = buf
    return len(buf)


def _gens_for(fid: str | None, *, create: bool = False):
    if not fid:
        return None
    gens = _progress.get(fid)
    if gens is None:
        if not create:
            return None
        gens = _progress[fid] = OrderedDict()
        while len(_progress) > _MAX_FEATURES:  # LRU-evict the oldest feature
            _progress.popitem(last=False)
    _progress.move_to_end(fid)
    return gens


def progress_new_run(fid: str | None) -> None:
    """Drop any prior gens for this feature — called at the start of a FRESH build
    so the drawer shows this run, not stale gens from an earlier dispatch."""
    if fid:
        _progress.pop(fid, None)


def progress_begin(fid: str | None, gen: int, tier: str = "", *, new_dispatch: bool = False, root: str = "") -> None:
    """Register (or reset) a generation's buffer. No-op when ``fid`` is falsy — the
    operator-only test-rung path passes None (it's a diagnostic, not a live run).

    Each gen is tagged with a ``run`` epoch so ``dispatch_reached_model`` can scope its
    first-token check to the CURRENT dispatch and ignore stale gens an earlier dispatch
    left in the ring buffer (#339). A DISPATCH opens exactly ONE epoch, and the CALLER —
    not this per-gen call — marks where that boundary is, so every candidate a fan-out
    registers lands on the SAME epoch:

      • ``new_dispatch=True`` opens a FRESH epoch (max existing run + 1) WITHOUT clearing
        the buffer — the keep-worktree fix round, which re-runs the build in place with
        NO ``progress_new_run`` so its prior solve/max-mode gens survive for the drawer.
        Only the FIRST gen of that dispatch carries the flag; any sibling it fans out to
        joins the epoch it just opened.
      • ``new_dispatch=False`` (the default) JOINS the current epoch — the sibling
        candidates a solve/max-mode fan-out registers (gens 1..N of ONE dispatch) and
        every later ladder rung of the same ``solve()``. A fresh build calls
        ``progress_new_run`` first, clearing the buffer, so its first gen starts at epoch
        0 and the whole run shares it — no matter how many rungs finish along the way.

    Inferring the boundary per-gen (bump on any re-registration) was the first cut's bug:
    a re-dispatch that fanned out to retained gen numbers bumped EACH sibling to its own
    epoch, so an earlier sibling's model activity was scoped out and a later pre-model
    failure misread as infra. The explicit flag keeps one dispatch on one epoch."""
    gens = _gens_for(fid, create=True)
    if gens is not None:
        g = int(gen)
        runs = [getattr(b, "run", 0) for b in gens.values()]
        maxrun = max(runs) if runs else -1
        # A new dispatch that did NOT clear the buffer opens the next epoch; everything
        # else joins the current one (epoch 0 on a freshly cleared / empty buffer).
        epoch = (maxrun + 1) if new_dispatch else max(maxrun, 0)
        buf = _GenBuffer(g, tier, root)
        buf.run = epoch
        gens[g] = buf


def _buf(fid: str | None, gen: int) -> "_GenBuffer | None":
    gens = _gens_for(fid)
    return gens.get(int(gen)) if gens is not None else None


def progress_thought(fid: str | None, gen: int, delta: str) -> None:
    b = _buf(fid, gen)
    if b is not None:
        b.add_thought(delta)


def progress_tool(fid: str | None, gen: int, event: dict) -> None:
    b = _buf(fid, gen)
    if b is not None:
        b.add_tool(event)


def progress_answer(fid: str | None, gen: int, delta: str) -> None:
    b = _buf(fid, gen)
    if b is not None:
        b.add_answer(delta)


def progress_plan(fid: str | None, gen: int, entries) -> None:
    b = _buf(fid, gen)
    if b is not None and entries is not None:
        b.set_plan(entries)


def progress_usage(fid: str | None, gen: int, usage: dict) -> None:
    b = _buf(fid, gen)
    if b is None or not usage:
        return
    try:
        b.usage = {"used": int(usage.get("used") or 0), "size": int(usage.get("size") or 0)}
    except (TypeError, ValueError, AttributeError):
        pass


def progress_verify(fid: str | None, gen: int, *, test_cmd: str, output: str, passed: bool) -> None:
    b = _buf(fid, gen)
    if b is not None:
        # #719: keep the verify STAGE trail (`progress_verify_stages`) the format stage wrote
        # before the oracle ran, so the drawer shows whether a candidate was repaired.
        stages = (b.verify or {}).get("stages")
        b.verify = {"test_cmd": test_cmd, "passed": bool(passed), "tail": (output or "")[-1500:]}
        if stages:
            b.verify["stages"] = stages


def progress_verify_stages(fid: str | None, gen: int, stages: str) -> None:
    """Record a candidate's verification STAGE trail (#719) — e.g. "format check failed →
    repaired by `ruff format .` (attempt 1/1) → format check passed → full verification
    ran" — live, while the stages run, so a same-worktree repair is visible in the drawer
    before the oracle's own verdict lands (``progress_verify`` keeps the trail)."""
    b = _buf(fid, gen)
    if b is not None and stages:
        b.verify = {**(b.verify or {}), "stages": str(stages)[:400]}


def progress_stop_reason(fid: str | None, gen: int, reason) -> None:
    """Record the ACP adapter's stop-reason / dead-end signal for a gen (#198) —
    the "why did the coder stop" that the retro and the empty-result classifier
    (loop) read after a dispatch that produced nothing. Falsy/unknown → no-op
    (the field stays None); capped so a pathological reason can't bloat the buffer."""
    b = _buf(fid, gen)
    if b is not None and reason:
        b.stop_reason = str(reason)[:200]


# The stop reason the dispatch stamps on a gen its watchdog killed. The loop's timeout
# note (#146) is mined from THAT gen — in a max-mode fan-out the last gen may be a
# sibling that failed fast on something else (#425 review).
TIMED_OUT_REASON = "timed out"


def _stamp_timeout(fid: str | None, gen: int, timeout) -> None:
    progress_stop_reason(fid, gen, f"{TIMED_OUT_REASON} after {timeout}s")


def _idle_probe(fid: str | None, gen: int):
    """Seconds since this gen's last stream event, for worktree.coder_bound's activity-aware
    budget; None (no live buffer) keeps the plain hard bound."""

    def idle_s():
        buf = _buf(fid, gen)
        return None if buf is None else max(0.0, _monotonic() - buf.last_event)

    return idle_s


def _timeout_message(fid: str | None, gen: int, timeout) -> str:
    # Keeps the "coder timed out after {timeout}s" prefix failures.py and the drive parse.
    buf = _buf(fid, gen)
    elapsed = _monotonic() - buf.started if buf is not None else 0.0
    extended = f" (extended to {elapsed:.0f}s while still active)" if timeout and elapsed > timeout + 1 else ""
    return f"coder timed out after {timeout}s{extended}"


# ── Persist finished gens to the bead (#226) ────────────────────────────────────
# The WRITE side of the coder-monitor history (#226): when a gen finishes, its live
# snapshot is serialized to a `coder-monitor: {…}` JSON bead comment so the drawer
# can replay a run the bounded in-memory buffer has since LRU-evicted (or lost to a
# plugin reload). Wired from register() — which owns store access — via
# set_store_factory; the factory stays None in a standalone test env, where the
# persist is simply skipped. Best-effort end to end: no factory, no store, or any
# failure is swallowed, because a monitoring write must NEVER break a build.

_COMMENT_PREFIX = "coder-monitor: "  # the JSON payload follows; the read side (#226 S2) splits on it
_store_factory: "Callable[[], object] | None" = None


def set_store_factory(fn: "Callable[[], object] | None") -> None:
    """Wire (or clear) the accessor register() hands us to reach the board store, so
    ``progress_end`` can persist a finished gen's snapshot as a bead comment (#226).
    Passing None — or never calling this at all (the standalone/test case) — leaves
    the persist a silent no-op."""
    global _store_factory
    _store_factory = fn


# A persisted gen is a SUMMARY, bounded however long the run was. The live buffer keeps up to
# _RECENT_TOOLS_MAX tool rows so the drawer can follow a run as it happens; persisting all of
# that made each finished gen a 10-38 KB bead comment. On protoEngineer (2026-11-07) 1,975 of
# them were 21 MB of a 30 MB issues.jsonl — which `br` re-exports, and snapshots into
# .br_history, on EVERY board write — so each `br update` took 10-34s under load and the
# board stalled behind its own monitoring history.
_PERSIST_TOOLS = 12  # the LAST tool rows a persisted gen keeps (recent_tools_total says how many ran)
_PERSIST_TAIL = 300  # chars of answer/thought tail kept
_PERSIST_PLAN = 20  # plan entries kept, each content clipped
_PERSIST_FIELD = 160  # any one string inside a kept row
_PERSIST_MAX_BYTES = 6144  # hard ceiling on the whole comment


def _clip_str(v, n: int = _PERSIST_FIELD):
    return v if not isinstance(v, str) or len(v) <= n else v[: n - 1] + "\u2026"


def _clip_row(row) -> dict:
    if not isinstance(row, dict):
        return row
    out = {}
    for k, v in row.items():
        if isinstance(v, list):
            out[k] = [_clip_str(x) for x in v[:3]]
        else:
            out[k] = _clip_str(v)
    return out


def _compact_snapshot(snap: dict) -> dict:
    """The persisted form of a finished gen's snapshot: scalars as-is, the last
    ``_PERSIST_TOOLS`` tool rows (with ``recent_tools_total``), short tails, a clipped plan,
    and a clipped current tool — then, if it is STILL over ``_PERSIST_MAX_BYTES``, tools and
    tails are dropped until it fits. Pure; never raises on an odd shape."""
    out = dict(snap)
    tools = list(snap.get("recent_tools") or [])
    out["recent_tools_total"] = len(tools)
    out["recent_tools"] = [_clip_row(r) for r in tools[-_PERSIST_TOOLS:]]
    if isinstance(snap.get("current_tool"), dict):
        out["current_tool"] = _clip_row(snap["current_tool"])
    for k in ("answer_tail", "thought_tail"):
        if isinstance(snap.get(k), str):
            out[k] = snap[k][-_PERSIST_TAIL:]
    if isinstance(snap.get("plan"), list):
        out["plan"] = [_clip_row(e) for e in snap["plan"][:_PERSIST_PLAN]]
    if isinstance(snap.get("verify"), dict):
        out["verify"] = {k: _clip_str(v, 400) for k, v in snap["verify"].items()}

    def size() -> int:
        return len((_COMMENT_PREFIX + json.dumps(out, default=str)).encode())

    while size() > _PERSIST_MAX_BYTES and out["recent_tools"]:
        out["recent_tools"] = out["recent_tools"][1:]
    for k in ("plan", "answer_tail", "thought_tail", "current_tool", "verify"):
        if size() <= _PERSIST_MAX_BYTES:
            break
        out.pop(k, None)
    return out


def _persist_gen_snapshot(fid: str | None, gen: int) -> None:
    """Best-effort: write the just-finished gen's ``snapshot()`` as a ``coder-monitor:``
    JSON bead comment (the #226 write side). Skips silently when there's no fid, no
    wired store factory (standalone test env), no store, or the write itself fails —
    a monitoring persist must NEVER break a build.

    ``progress_end`` is a SYNC hook and ``dispatch_coder_tapped``'s finally path calls
    it ON the event-loop thread — where a blocking ``store.comment`` (a `br` subprocess
    plus contention sleeps) stalls every coroutine and trips the #258 "blocking `br
    comments` on the event-loop thread" warning. So when a loop is running in this
    thread, the store write is submitted fire-and-forget to a worker via
    ``loop.run_in_executor`` — ``progress_end`` stays synchronous and returns at once,
    and the debug-level failure logging is preserved on the worker. With no running
    loop (synchronous callers, tests) the write runs INLINE exactly as before, which is
    the correct place to block (#258)."""
    if not fid or _store_factory is None:
        return
    b = _buf(fid, gen)
    if b is None:
        return

    def _write() -> None:
        try:
            store = _store_factory()
            if store is None:
                return
            payload = json.dumps(_compact_snapshot(b.snapshot()), default=str)
            store.comment(fid, _COMMENT_PREFIX + payload)
        except Exception:  # noqa: BLE001 — monitoring must never break a build
            log.debug("[project_board] persisting gen %s snapshot for %s failed", gen, fid, exc_info=True)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        _write()  # no loop (sync callers, tests) — block here, the right place to block
        return
    # A loop is running (progress_end fired from dispatch_coder_tapped's finally): hop
    # the blocking write off the loop thread so it neither stalls the tick nor trips the
    # #258 warning. Fire-and-forget — the future isn't awaited. If the loop is already
    # shutting down and can't accept the job, fall back to an inline write rather than
    # silently drop the snapshot.
    try:
        loop.run_in_executor(None, _write)
    except RuntimeError:  # loop closed/shutting down → block inline instead
        _write()


def progress_end(fid: str | None, gen: int) -> None:
    b = _buf(fid, gen)
    if b is not None and not b.done:  # idempotent — every dispatch exit path may call it
        b.done = True
        b.ended = _monotonic()
        # Snapshot AFTER freezing done+clock so the persisted record reflects the
        # finished state (done=True, frozen elapsed_s) — the read side (#226 S2) reads it back.
        _persist_gen_snapshot(fid, gen)


def progress_snapshot(fid: str) -> dict:
    """The board view's monitor payload for one feature — the per-gen live state,
    gens in order. Empty-but-valid (``{"gens": []}``) when the feature has no
    live/recent run in this process's memory."""
    gens = _progress.get(fid)
    if gens is not None:
        # A feature being actively polled must stay LRU-fresh — otherwise 64 concurrent
        # live features could evict the very one the drawer is watching (panel round 2).
        _progress.move_to_end(fid)
    if not gens:
        return {"gens": []}
    return {"gens": [gens[g].snapshot() for g in sorted(gens)]}


TIMEOUT_TAIL_CAP = 1000


def timed_out_gen(fid: str) -> dict:
    """The snapshot of the gen this feature's last timeout killed (#753): the latest gen
    the seam stamped ``TIMED_OUT_REASON``, else the latest gen (an unstamped buffer), else
    ``{}``. The same choice ``_timeout_escalation_context`` makes in the drive, so a max-mode
    sibling that failed fast never speaks for the candidate that ran out of time.
    Best-effort: an unreadable buffer reads as ``{}``."""
    try:
        gens = progress_snapshot(fid).get("gens") or []
    except Exception:  # noqa: BLE001 — a monitor read must never break the caller
        gens = []
    timed_out = [g for g in gens if str(g.get("stop_reason") or "").startswith(TIMED_OUT_REASON)]
    return (timed_out or gens or [{}])[-1]


def timeout_output_tail(fid: str, cap: int = TIMEOUT_TAIL_CAP) -> str:
    """What the timed-out gen was doing when it was killed (#753), for a block reason: its
    last tool, then the END of its answer/thought text — at most ``cap`` characters in
    all. Empty when the buffer has nothing for this feature."""
    gen = timed_out_gen(fid)
    parts: list[str] = []
    cur = gen.get("current_tool") or {}
    if not cur.get("name"):
        recent = gen.get("recent_tools") or []
        cur = recent[-1] if recent and isinstance(recent[-1], dict) else {}
    if cur.get("name"):
        locs = ", ".join(str(x) for x in (cur.get("locations") or []))
        status = cur.get("status") or ""
        parts.append(f"last tool: {cur['name']}" + (f" ({status})" if status else "") + (f" on {locs}" if locs else ""))
    body = []
    thought = str(gen.get("thought_tail") or "").strip()
    answer = str(gen.get("answer_tail") or "").strip()
    if thought:
        body.append(f"last reasoning: {thought}")
    if answer:
        body.append(f"last output: {answer}")  # last, so a trim keeps the newest text
    cap = max(0, int(cap))
    head = "\n".join(parts)[: cap // 4]  # the tool line never crowds out the output
    room = cap - len(head) - (1 if head and body else 0)
    text = "\n".join(body)
    if len(text) > room:
        text = ("…" + text[-(room - 1) :]) if room > 1 else ""
    return "\n".join(x for x in (head, text) if x)


def _used_tokens(usage) -> bool:
    """A usage record that shows tokens actually spent. ``{used: 0}`` is not one — an
    adapter can report it at turn end when no model ran (#422)."""
    try:
        return int((usage or {}).get("used") or 0) > 0
    except (TypeError, ValueError, AttributeError):
        return False


def dispatch_reached_model(fid: str) -> bool:
    """Did the CURRENT coder dispatch reach the model — produce first-token evidence
    only a model produces (a tool call, a thought, or non-zero token usage) — mined from
    the live-monitor ring buffer?

    Streamed answer text is deliberately NOT evidence (#422). An ACP adapter speaks on
    the same ``agent_message_chunk`` channel as its model, and can do so before the
    model is ever called: codex-acp announces ``Model metadata for `<model>` not
    found. Defaulting to fallback metadata…`` there, then fails the prompt. Counting
    that text read a failure seconds after session start as model work, so the #339
    guard stood aside and the card climbed a tier on a failure no stronger model can
    fix (bd-ojsd, 2026-08-31, on a board already running the guard — a refusal #421 now
    catches by its message, but any other pre-model failure after such chatter, an
    expired credential or a session that never answers, still rode this evidence). Who
    sent a text chunk can't be told apart here, so text alone is ambiguous, and
    ambiguity must block rather than climb — the same fail-safe as below. A coding turn
    that got anywhere leaves a tool call or a thought behind; one that produced nothing
    but text and then died is the ambiguous case, and it goes to triage.

    Usage is weaker than it looks, so it counts only when ``used > 0``. A FAILED dispatch
    records none: usage is read off a successful dispatch's result (or sampled in the
    legacy tap's tool callback, where the tool call already counts). And adapters differ
    on when they send it — claude-agent-acp 0.47.0 sends one at message start, on
    rate-limit events, and ``{used: 0}`` at turn end even when no model ran; proto 0.71.1
    sends none. So on a failure the evidence is, in practice, tool calls and thoughts.

    Scoped to the LATEST run epoch (``progress_begin``) so a stale gen an EARLIER
    dispatch left in this feature's buffer can NOT answer for the current one: a
    pre-model failure on a keep-worktree re-dispatch (which re-runs gen 1 without a
    ``progress_new_run``, leaving the prior solve/max-mode gens visible for the drawer)
    must read as "model not reached" even though those older gens still show activity.
    The unscoped scan misclassified exactly this as model-reachable and climbed the tier
    ladder instead of blocking for infra triage (#339).

    Fail SAFE: an unreadable or empty buffer returns ``False`` so an ambiguous dispatch
    failure blocks for triage rather than burning the escalation ladder — the OPPOSITE
    bias from the empty-result miner, which errs toward "had activity" to avoid a
    wasteful same-tier retry. This one gates model-capability escalation."""
    try:
        gens = _progress.get(fid)
        if not gens:
            return False
        current = max(getattr(b, "run", 0) for b in gens.values())
        for b in gens.values():
            if getattr(b, "run", 0) != current:
                continue  # a stale earlier-dispatch gen — not evidence for THIS dispatch
            # No `answer_tail` here: it holds adapter chatter as readily as a reply (#422).
            if b.recent_tools or b.current_tool or (b.thought_tail or "").strip() or _used_tokens(b.usage):
                return True
        return False
    except Exception:  # noqa: BLE001 — a monitor read must never break the drive
        return False


def _seam_accepts(fn, name: str) -> bool:
    """Does ``fn``'s signature NAME the keyword ``name``? ``False`` on anything unreadable."""
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _import_dispatch_tapped():
    """Best-effort handle on coding_agent's PUBLIC tapped-dispatch seam (C1): the host
    function that drives the pooled ACP client WITH progress callbacks wired in and
    owns the whole worktree-scoped session lifecycle (fresh-both forget, by-kind
    permission policy, cancellation kill, teardown) — so the board taps the live
    stream through ONE public name, reaching zero coding_agent internals. Returns the
    callable, or ``None`` when the host predates the seam (a standalone test env, an
    older host) — the ONE condition ``dispatch_coder_tapped`` degrades on."""
    try:
        from plugins.coding_agent import dispatch_tapped
    except Exception:  # noqa: BLE001 — host predates the public C1 seam → untapped fallback
        return None
    return dispatch_tapped


# ── the host's delegation ledger ─────────────────────────────────────────────────
# A board coder run is a delegation like any `delegate_to`, but the board reaches the
# adapter directly, around the host's one recording funnel — so the run was on no record:
# the org chart never lit the coder up and its history skipped every board run (Josh,
# 10-25: "codex is not lighting up when the projmanager uses it"). `sdk.delegation`
# (protoAgent #4512) is that funnel for a plugin; it is feature-detected, so a host
# predating it dispatches exactly as before, unrecorded.

#: fid → card title, so the ledger says what a run was FOR. Noted by the drive, which has
#: the feature in hand; bounded, since a long-lived loop sees every card it ever drove.
_CARD_TITLES: "OrderedDict[str, str]" = OrderedDict()
_CARD_TITLES_MAX = 512
#: The card the current drive is working, for a dispatch that isn't handed its fid (a
#: task's). A ContextVar: each drive is its own task, and the tasks it gathers inherit it.
_CURRENT_CARD: "contextvars.ContextVar[str]" = contextvars.ContextVar("project_board_card", default="")


def note_card(fid: str | None, title) -> None:
    """Remember the card this drive works, and its title, for the ledger rows its coder
    runs write."""
    if not fid:
        return
    _CURRENT_CARD.set(fid)
    _CARD_TITLES[fid] = str(title or "").strip()
    _CARD_TITLES.move_to_end(fid)
    while len(_CARD_TITLES) > _CARD_TITLES_MAX:
        _CARD_TITLES.popitem(last=False)


def _run_label(fid: str | None) -> str:
    fid = fid or _CURRENT_CARD.get()
    title = _CARD_TITLES.get(fid, "")
    return f"{fid}: {title}" if fid and title else (fid or "board run")


def card_run_id(fid: str | None) -> str:
    """The host ledger run one card's work is filed under: every coder run, review and
    review-gate workflow for the card, across all its drives (protoAgent #4726)."""
    fid = fid or _CURRENT_CARD.get()
    return f"board:{fid}" if fid else ""


def _host_seam(name: str):
    try:
        from graph import sdk

        return getattr(sdk, name, None)
    except Exception:  # noqa: BLE001 — host-free test env / a host predating the seam
        return None


@contextlib.contextmanager
def card_scope(fid: str | None):
    """Group the ledger edges opened inside the block under the card's run, so the card's
    coder runs and its reviews read back as one tree (``GET /api/runs/board:<fid>``) and not
    as unrelated roots. A no-op without a card or on a host without ``sdk.run_scope``."""
    run_id = card_run_id(fid)
    seam = _host_seam("run_scope") if run_id else None
    if seam is None:
        yield
        return
    with seam(run_id=run_id):
        yield


@contextlib.contextmanager
def _on_record(delegate, fid: str | None, *, what: str = ""):
    """Put one dispatch to ``delegate`` on the host's delegation ledger for its duration —
    live while it runs, one row on any exit, filed under the card's run. A no-op on a host
    without ``sdk.delegation``; a ledger failure never touches the dispatch (the host's
    funnel is best-effort)."""
    seam = _host_seam("delegation")
    if seam is None:
        yield None
        return
    with (
        card_scope(fid),
        seam(
            to_kind=str(getattr(delegate, "type", "") or "acp"),
            to_name=str(getattr(delegate, "name", "") or ""),
            to_instance=str(getattr(delegate, "url", "") or ""),
            what=what or _run_label(fid),
            origin="project_board",
        ) as edge,
    ):
        yield edge


def on_record(delegate, fid: str | None, *, what: str = ""):
    """Public name for :func:`_on_record`, for the loop's review dispatches."""
    return _on_record(delegate, fid, what=what)


async def dispatch_coder_tapped(
    coder,
    worktree_path: str,
    prompt: str,
    *,
    fid: str | None,
    gen: int,
    tier: str = "",
    timeout: float | None = None,
    env_passthrough: Iterable[str] = (),
    new_dispatch: bool = False,
    _dispatch_tapped=None,
) -> str:
    """``_dispatch_coder_tapped`` on the host's delegation ledger (``_on_record``): the
    coder lights up on the org chart while it works and the run lands in its history."""
    with _on_record(coder, fid):
        return await _dispatch_coder_tapped(
            coder,
            worktree_path,
            prompt,
            fid=fid,
            gen=gen,
            tier=tier,
            timeout=timeout,
            env_passthrough=env_passthrough,
            new_dispatch=new_dispatch,
            _dispatch_tapped=_dispatch_tapped,
        )


async def _dispatch_coder_tapped(
    coder,
    worktree_path: str,
    prompt: str,
    *,
    fid: str | None,
    gen: int,
    tier: str = "",
    timeout: float | None = None,
    env_passthrough: Iterable[str] = (),
    new_dispatch: bool = False,
    _dispatch_tapped=None,
) -> str:
    """Dispatch the ACP coder into ``worktree_path`` like ``worktree.dispatch_coder``
    — same fresh-both session discipline, same guaranteed subprocess teardown — but
    with the coder's thought/tool/answer/usage/plan/stop callbacks wired into this
    feature's live-monitoring buffer (#84).

    ``worktree.dispatch_coder`` goes through ``adapter.dispatch``, which does NOT
    forward the ACP callbacks. C1 published ``plugins.coding_agent.dispatch_tapped``
    — a PUBLIC seam that drives the pooled client with those callbacks and owns the
    session lifecycle end to end — so this taps the live stream WITHOUT reaching a
    single coding_agent internal (the private client / permission / spec / kill
    plumbing now lives behind that seam). When the public seam is ABSENT (a host
    predating C1) it degrades to the untapped ``worktree.dispatch_coder`` — the gen
    still records its start/tier/elapsed, just without the live stream. That absence
    is the ONLY fallback trigger: a real dispatch failure BELOW the seam is normalised
    to a ``WorktreeError``/``CoderTimeout`` and propagates, never silently swallowed
    into an untapped retry. A monitoring concern must NEVER break a build.

    ``new_dispatch`` opens a fresh model-reached epoch for this gen WITHOUT clearing the
    buffer (``progress_begin``): the keep-worktree fix round sets it so a stale gen an
    earlier dispatch left behind can't answer the ``dispatch_reached_model`` check for
    THIS one (#339). A from-scratch build clears the buffer via ``progress_new_run``
    first, so it leaves the flag off and starts at epoch 0.

    ``_dispatch_tapped`` is a test-injection seam (mirrors ``_solve``/
    ``_fusion_dispatch``); production callers never pass it — the real best-effort
    import happens in ``_import_dispatch_tapped``."""
    progress_begin(fid, gen, tier, new_dispatch=new_dispatch, root=worktree_path)
    tapped = _dispatch_tapped if _dispatch_tapped is not None else _import_dispatch_tapped()
    if tapped is None:
        # Public C1 seam absent. Do NOT jump to the untapped dispatch — that records a
        # gen with no tools/thoughts/plan, which IS the monitor being broken (observed
        # live the day F7 landed: every host on a released protoAgent lost the drawer).
        # Try the legacy private tap first; only a host where neither is reachable
        # degrades to untapped. Absence-only: NOT a broad except around a tapped path.
        return await _dispatch_coder_tapped_legacy(
            coder,
            worktree_path,
            prompt,
            fid=fid,
            gen=gen,
            timeout=timeout,
            env_passthrough=env_passthrough,
        )

    # Board policy on the scoped copy, applied BEFORE the generic public seam and
    # mirroring worktree.dispatch_coder: the worktree is the workdir, the BOARD owns
    # git (manage_git=False, so the seam's adapter never opens a second PR), and the
    # dispatch env is the sanitized allowlist (#86/#142).
    import dataclasses as _dc

    overrides: dict = {"workdir": worktree_path}
    if any(f.name == "manage_git" for f in _dc.fields(coder)):
        overrides["manage_git"] = False
    if any(f.name == "env" for f in _dc.fields(coder)):
        overrides["env"] = worktree.coder_python_env(worktree_path, config.sanitized_env(env_passthrough))
    scoped = _dc.replace(coder, **overrides)

    async def _thought_cb(delta):
        progress_thought(fid, gen, delta)

    async def _answer_cb(delta):
        progress_answer(fid, gen, delta)

    async def _tool_cb(event):
        from . import work_location_capture

        await work_location_capture.observe(event, worktree_path)
        progress_tool(fid, gen, event)

    async def _plan_cb(entries):
        progress_plan(fid, gen, entries)

    # Old adapter-path semantics preserved: no configured timeout = UNBOUNDED dispatch,
    # else hard-bound with worktree.coder_bound exactly as worktree.dispatch_coder does —
    # on timeout the seam coro is cancelled (its own finally reaps the subprocess) and
    # we raise CoderTimeout. The seam owns the client's own internal timeout bookkeeping.
    try:
        # C1's ACTUAL signature (plugins/coding_agent, `dispatch_tapped`): three
        # keyword-only STREAM callbacks — `on_tool` / `on_thought` / `on_text` — plus
        # `timeout`. It takes no usage/plan/stop-reason callbacks: those are wire
        # signals the seam snapshots off the client the moment the turn ends and
        # returns ON the result. F7 called it with the private client's kwarg names
        # (`tool_callback=…`) against a host where the seam did not exist yet, so the
        # mismatch could not surface until a release carried it — then EVERY dispatch
        # died on `dispatch_tapped() got an unexpected keyword argument`. The fake in
        # the test below now mirrors this signature exactly (no **kwargs) so a rename
        # on either side fails here instead of on a live board.
        stream_kw: dict = {"on_tool": _tool_cb, "on_thought": _thought_cb, "on_text": _answer_cb}
        # A LIVE plan (the coder's checklist while it works, not only once the turn ends)
        # needs a host whose seam takes `on_plan`. Passed only when the signature NAMES it:
        # an unknown keyword kills every dispatch (the F7 outage above), and a bare
        # **kwargs proves nothing about what the seam does with it.
        if _seam_accepts(tapped, "on_plan"):
            stream_kw["on_plan"] = _plan_cb
        # The seam's own bound is the ceiling; the board enforces the activity-aware budget.
        coro = tapped(scoped, prompt, timeout=worktree.coder_ceiling(timeout), **stream_kw)
        result = await worktree.coder_bound(coro, timeout, idle_s=_idle_probe(fid, gen))
    except asyncio.CancelledError:
        # Turn stopped (operator/watchdog): the public seam already dropped the pooled
        # client + SIGKILLed the tree on its way out — nothing for the board to clean up.
        raise
    except asyncio.TimeoutError:
        _stamp_timeout(fid, gen, timeout)
        raise worktree.CoderTimeout(_timeout_message(fid, gen, timeout))
    except Exception as exc:  # noqa: BLE001 — normalise every below-seam failure to the
        # adapter path's contract: nothing propagates raw; a dispatch failure surfaces as
        # WorktreeError (this is error normalisation, NOT a fallback — see the seam-absent
        # branch above for the only path that degrades to an untapped dispatch).
        raise worktree.WorktreeError(f"coder dispatch failed: {exc}")
    else:
        # Drain the returned TappedResult onto the gen BEFORE it closes, so the drawer
        # shows the same usage/plan/stop-reason the legacy tap sampled off the client.
        # Outside the `except` on purpose: a shape complaint below is the board's own
        # verdict, not a below-seam failure to re-wrap (it would double the prefix).
        progress_usage(fid, gen, getattr(result, "usage", None) or {})
        progress_plan(fid, gen, getattr(result, "plan", None))
        progress_stop_reason(fid, gen, getattr(result, "stop_reason", None) or getattr(result, "dead_end", None))
        reply = getattr(result, "reply", result)
        if not isinstance(reply, str):
            # Refuse loudly rather than hand a non-string up the board's reply path,
            # where it would end up in a PR body. Accepts BOTH known shapes (a
            # TappedResult, or a bare reply string from a seam that returns one).
            raise worktree.WorktreeError(
                f"coder dispatch failed: dispatch_tapped returned {type(result).__name__}, "
                "expected a TappedResult (or a reply string)"
            )
        return reply
    finally:
        progress_end(fid, gen)


# ── legacy private tap (pre-C1 hosts) ────────────────────────────────────────────
# The C1 seam (`plugins.coding_agent.dispatch_tapped`) is the preferred path and the
# only one that reaches no host internals — but it shipped in protoAgent AFTER the
# releases this plugin supports (`min_protoagent_version: 0.153.2`), so on every
# released host today it is absent. Degrading straight to the UNTAPPED dispatch there
# means the coder monitor records a gen with no tools, no thoughts and no plan — i.e.
# the drawer stops working, which is what happened on a live board the day F7 landed.
# So the ladder is THREE rungs, not two:
#
#   1. `dispatch_tapped`         — public, preferred, zero internals
#   2. this legacy tap           — the pre-F7 implementation, private internals, WARNS once
#   3. `worktree.dispatch_coder` — untapped; only when neither is reachable
#
# Rung 2 exists to be deleted: once a protoAgent release carrying C1 is the floor in
# `min_protoagent_version`, drop this function and its warning with it.
_LEGACY_TAP_WARNED = False


async def _dispatch_coder_tapped_legacy(
    coder,
    worktree_path: str,
    prompt: str,
    *,
    fid: str | None,
    gen: int,
    timeout: float | None = None,
    env_passthrough: Iterable[str] = (),
) -> str:
    """The pre-C1 tap: drive the pooled ``AcpClient`` directly with the progress
    callbacks wired in. Reaches ``coding_agent`` internals (``_client_for``,
    ``_make_permission``, ``_drop_client``, ``adapter._spec``) — which is why C1 exists
    — but it is what keeps the monitor alive on a host that predates the public seam.
    Same contract as the public path: every dispatch failure surfaces as
    ``WorktreeError``/``CoderTimeout``, the gen closes on every exit, and the
    worktree-scoped subprocess is always torn down. A host with neither the seam nor
    these internals falls through to the untapped dispatch inside this function."""
    global _LEGACY_TAP_WARNED
    if not _LEGACY_TAP_WARNED:
        _LEGACY_TAP_WARNED = True
        log.warning(
            "[project_board] this host predates coding_agent.dispatch_tapped (the C1 seam) — "
            "the coder monitor is running on the legacy private tap. It works; upgrade "
            "protoAgent to move onto the public seam."
        )
    try:
        import dataclasses as _dc

        from plugins.coding_agent import _client_for, _drop_client, _make_permission
        from plugins.coding_agent.acp_client import AcpError
        from plugins.delegates.adapters import ADAPTERS, DelegateError

        adapter = ADAPTERS["acp"]
        overrides: dict = {"workdir": worktree_path}
        if any(f.name == "manage_git" for f in _dc.fields(coder)):
            overrides["manage_git"] = False  # the BOARD owns git for scoped dispatches
        if any(f.name == "env" for f in _dc.fields(coder)):
            overrides["env"] = worktree.coder_python_env(worktree_path, config.sanitized_env(env_passthrough))
        scoped = _dc.replace(coder, **overrides)
        spec = adapter._spec(scoped)
    except Exception:  # noqa: BLE001 — host internals absent/changed → untapped fallback
        try:
            return await worktree.dispatch_coder(
                coder, worktree_path, prompt, timeout=timeout, env_passthrough=env_passthrough
            )
        except worktree.CoderTimeout:
            _stamp_timeout(fid, gen, timeout)
            raise
        finally:
            progress_end(fid, gen)  # the gen must close on EVERY exit path (panel: orphaned gens)

    # Fresh-both: forget any persisted session first (see worktree.dispatch_coder).
    try:
        await adapter.forget_session(scoped)
    except Exception:  # noqa: BLE001 — best-effort; a stale session must not block the build
        log.warning("[project_board] forget_session failed for %s", worktree_path, exc_info=True)

    try:
        client = _client_for(spec)
    except Exception as exc:  # noqa: BLE001 — adapter-layer parity: dispatch failures are WorktreeError
        progress_end(fid, gen)
        raise worktree.WorktreeError(f"coder dispatch failed: {exc}")
    try:
        client._permission = _make_permission(spec)  # the adapter's by-kind policy (ADR 0024)
    except Exception:  # noqa: BLE001 — tolerate a host that resolves permissions differently
        pass

    async def _thought_cb(delta):
        progress_thought(fid, gen, delta)

    async def _answer_cb(delta):
        progress_answer(fid, gen, delta)

    async def _tool_cb(event):
        from . import work_location_capture

        await work_location_capture.observe(event, worktree_path)
        progress_tool(fid, gen, event)
        # usage_update isn't forwarded as a callback — the client folds it into
        # last_usage as it goes, so sample it on each tool event to keep totals live.
        progress_usage(fid, gen, getattr(client, "last_usage", None) or {})
        # Same sampling pattern for the coder's live plan (ACP `plan` updates —
        # its own todo list). Hosts older than the last_plan parse just yield None.
        progress_plan(fid, gen, getattr(client, "last_plan", None))

    # Old adapter-path semantics: no configured timeout = UNBOUNDED dispatch. The host
    # client requires a number (it logs int(timeout)), so "unbounded" rides a 24h
    # sentinel instead of the 600s floor the first tap draft imposed (panel round 2).
    prompt_timeout = worktree.coder_ceiling(timeout) or getattr(scoped, "timeout_s", None) or 86400.0
    timed_out = False
    try:
        coro = client.prompt(
            prompt,
            tool_callback=_tool_cb,
            thought_callback=_thought_cb,
            text_callback=_answer_cb,
            timeout=prompt_timeout,
        )
        reply = await worktree.coder_bound(coro, timeout, idle_s=_idle_probe(fid, gen))
        progress_usage(fid, gen, getattr(client, "last_usage", None) or {})
        return reply
    except asyncio.CancelledError:
        # Turn stopped (operator/watchdog) — drop the pooled client + SIGKILL the tree
        # NOW (mirrors AcpAdapter._prompt) so the subprocess can't keep running detached.
        try:
            _drop_client(spec)
            client.kill_now()
        except Exception:  # noqa: BLE001 — mid-cancellation cleanup is best-effort
            pass
        raise
    except asyncio.TimeoutError:
        timed_out = True
        raise worktree.CoderTimeout(_timeout_message(fid, gen, timeout))
    except (AcpError, DelegateError) as exc:
        raise worktree.WorktreeError(f"coder dispatch failed: {exc}")
    except Exception as exc:  # noqa: BLE001 — restore the adapter path's contract: nothing
        # below the seam propagates raw; every dispatch failure surfaces as WorktreeError
        # (panel on #89: the client-direct tap had narrowed AcpError-only).
        raise worktree.WorktreeError(f"coder dispatch failed: {exc}")
    finally:
        # Stash whatever stop-reason / dead-end signal the ACP client reports (#198)
        # — sampled on EVERY exit so an empty reply still records WHY the coder
        # stopped. Best-effort getattr: a host without the attribute yields None.
        if timed_out:
            _stamp_timeout(fid, gen, timeout)  # the pooled client's last reason is not THIS turn's
        else:
            progress_stop_reason(
                fid, gen, getattr(client, "last_stop_reason", None) or getattr(client, "last_dead_end", None)
            )
        progress_end(fid, gen)
        try:
            await adapter.teardown(scoped)  # #1 lifecycle rule: reap the worktree-scoped subprocess
        except Exception:  # noqa: BLE001 — never let teardown mask the result/error
            log.warning("[project_board] coder teardown failed for %s", worktree_path, exc_info=True)


class SwarmUnavailable(Exception):
    """The coordinator released this claim and can accept it on another tick."""


class SwarmTask:
    """Local task executor. Never sent to the ACP or A2A adapter registry."""

    type = "swarm"

    async def dispatch(self, fid: str, prompt: str, review: str, timeout: float | None) -> str:
        from graph import sdk

        resolve = getattr(sdk, "service", None)
        execute = resolve("swarms.execute") if resolve else None
        if execute is None:
            raise worktree.WorktreeError("Enable Swarms on the board agent, then requeue the task.")
        try:
            # The board attaches the worker files itself. Duplicating their Markdown
            # in the reviewer JSON risks a second, different copy and malformed JSON.
            instructions = (
                "When files are present, summarize them briefly. The board includes their full contents. "
                "Do not reproduce the files in summary. Escape newlines and quotes in the JSON string.\n" + review
            )
            call = execute(prompt, owner=f"project_board:{fid}", review_instructions=instructions)
            result = await worktree.coder_bound(call, timeout)
        except TimeoutError as exc:
            raise worktree.CoderTimeout("Swarm exceeded the task timeout") from exc
        if not result["ok"]:
            if result.get("retryable"):
                raise SwarmUnavailable(result["error"])
            raise worktree.WorktreeError(f"Swarm {result.get('id', fid)}: {result['error']}")
        # Put the receipt first so the board's final Requirements section stays last.
        receipt = f"Swarm {result['id']} (revision {result['revision']})"
        if result["files"]:
            contents = result.get("file_contents", {})
            if set(contents) != set(result["files"]):
                raise worktree.WorktreeError("Swarm delivery is missing file contents. Update Swarms.")
            # A single JSON line keeps file text out of the board's Markdown ledger parser.
            receipt += "\nFiles (JSON)\n" + json.dumps(contents)
        return f"{receipt}\n\n{result['summary']}"


async def dispatch_task(
    delegate,
    prompt: str,
    *,
    timeout: float | None = None,
    cwd: str | None = None,
    env_passthrough: Iterable[str] = (),
) -> str:
    """Dispatch a task-type bead's spec to its assignee sister-agent delegate and
    return the reply — the deliverable a task ships instead of a diff.

    The assignee is a sister agent of EITHER type: an ``acp`` coder delegate (a real
    ACP session) or an ``a2a`` sister agent — the SAME transport review dispatch
    already reaches over ``ADAPTERS["a2a"]``. The adapter is selected by the
    delegate's own ``type`` (#304); a delegate that carries no type defaults to
    ``acp`` (the pre-#304 behaviour). Both dispatch over their native transport and
    the reply is handed straight to ``record_delivery`` by the loop.

    ``cwd`` (#654) is the scratch working directory the ACP assignee runs in — a
    worktree of the card's project, or a bare temp dir, cut by ``_drive_task`` before
    dispatch. When given AND the assignee is an ACP coder, its session is scoped to that
    directory EXACTLY as ``worktree.dispatch_coder`` scopes a coder to a worktree: a
    per-dispatch copy with ``cwd`` as the workdir (the registry delegate is untouched),
    board-owned git (``manage_git=False``, so the ACP side never commits or opens a PR on
    top of the task's reply deliverable), the sanitized env honoring the operator's
    ``env_passthrough`` allowlist, and a ``session/forget`` so a
    stale session can't answer against a freshly cut tree. The scoped copy owns its own
    pooled client (the adapter caches on workdir), reaped in the ``finally`` like every
    other exit. A2A ignores ``cwd`` — its agent runs in its own context — and ``cwd=None``
    is today's behaviour EXACTLY: the delegate runs unscoped and its reply IS the
    deliverable. Same teardown discipline (reap on every exit — the ``finally``) and the
    same error normalisation as ``dispatch_coder`` — a ``DelegateError`` surfaces as
    ``WorktreeError`` and a timeout as ``CoderTimeout`` — so the loop's coder-failure
    classifier blocks a task-dispatch failure of either type with the identical code.

    Fire-and-forget only (#304): the reply is awaited inline, bounded by ``timeout``
    (``coder_timeout_s``, 30 minutes by default). There is no correlation-id /
    long-running task state or ingress route — leaving a task unassigned and using
    ``POST /features/{id}/deliver`` remains the separate long-running workaround."""
    import dataclasses as _dc

    from plugins.delegates.adapters import ADAPTERS, DelegateError

    # Select the adapter by the delegate's own type (acp | a2a). ``or ADAPTERS["acp"]``
    # short-circuits when the type resolves an adapter, so a typeless double (or an
    # unknown type) degrades to the acp path without ever touching a missing "acp" slot.
    kind = str(getattr(delegate, "type", "") or "acp")
    adapter = ADAPTERS.get(kind) or ADAPTERS["acp"]
    # #654: scope an ACP session to its scratch workdir the same way dispatch_coder does —
    # a per-dispatch copy, the registry delegate untouched. A2A and a no-cwd call keep the
    # original delegate, so today's behaviour is byte-identical where ``cwd`` is absent.
    target = delegate
    if cwd and kind == "acp":
        overrides: dict = {"workdir": cwd}
        if any(f.name == "manage_git" for f in _dc.fields(delegate)):
            overrides["manage_git"] = False
        if any(f.name == "env" for f in _dc.fields(delegate)):
            overrides["env"] = worktree.coder_python_env(cwd, config.sanitized_env(env_passthrough))
        target = _dc.replace(delegate, **overrides)
        # Fresh-both like dispatch_coder: the scratch tree is cut fresh per dispatch, so a
        # stale resumed session must not answer against a tree that no longer holds its
        # memory. Best-effort — a stale session must not block the task.
        try:
            await adapter.forget_session(target)
        except Exception:  # noqa: BLE001 — best-effort; a stale session must not block the task
            log.warning("[project_board] forget_session failed for task scratch %s", cwd, exc_info=True)
    try:
        with _on_record(delegate, None):
            coro = adapter.dispatch(target, prompt, timeout=timeout)
            return await worktree.coder_bound(coro, timeout)
    except asyncio.TimeoutError:
        raise worktree.CoderTimeout(f"task delegate timed out after {timeout}s")
    except DelegateError as exc:
        raise worktree.WorktreeError(f"coder dispatch failed: {exc}")
    finally:
        try:
            await adapter.teardown(target)
        except Exception:  # noqa: BLE001 — never let teardown mask the result/error
            log.warning("[project_board] task delegate teardown failed", exc_info=True)


# ── first-party self-dispatch through the host agent (#311) ──────────────────────
# A task assigned to the board's OWN agent (its configured coder name, or the reserved
# ``self``/``agent`` aliases) is NOT shelled out to a sister-agent delegate — it is
# first-party work the host does itself through ``graph.plugins.host.HOST``'s ``invoke``
# seam. Both the seam AND its optional ``tool_fence`` parameter are feature-detected: a
# host predating either (an older host, or the standalone test env with no ``graph``
# package) degrades to the caller's existing parked behaviour, and a host whose
# ``invoke`` predates ``tool_fence`` is called without it. Self work is intentionally
# UNFENCED — trusted first-party work — so ``tool_fence`` stays ``None`` where supported.


def _import_host(_host=None):
    """Best-effort handle on the host's ``graph.plugins.host.HOST`` object — the seam the
    board drives its OWN agent through for a self-assigned task (#311). Returns it, or
    ``None`` when the host predates the seam (an older host, or the standalone test env
    with no ``graph`` package). ``_host`` is a test-injection seam (mirrors the import
    guards elsewhere in this module); production callers never pass it."""
    if _host is not None:
        return _host
    try:
        from graph.plugins.host import HOST
    except Exception:  # noqa: BLE001 — host-free test env / a host predating the seam
        return None
    return HOST


def resolve_self_invoke(_host=None):
    """Resolve the host's ``invoke`` callable for a self-dispatch, or ``None`` when the
    host exposes no such seam (an older host, or the host-free test env). Feature-detects
    BOTH the host object AND a callable ``invoke`` on it — the loop parks the self task
    when this returns ``None`` (#311, r2), exactly the existing park a human/unassigned
    task gets. ``_host`` is the same test-injection seam ``_import_host`` documents."""
    invoke = getattr(_import_host(_host), "invoke", None)
    return invoke if callable(invoke) else None


# ── the host-invocation slot ──────────────────────────────────────────────────────
# The drain below holds the loop's one-in-flight guard across a TIMEOUT. It cannot hold
# it across an external CANCEL (operator stop / shutdown): CancelledError unwinds this
# coroutine, the drive's done-callback clears `_self_inflight`, and the worker thread
# keeps executing on the host — so a later self task could invoke it concurrently. And
# draining on cancel is not an option: shutdown must not block on a runaway host call.
#
# So the cancel case is covered by a flag the WORKER owns. Acquire and release both live
# inside the thread wrapper, in one frame: if the thread never starts, neither happens,
# so the flag can never leak and strand every future self task. The gap between
# submitting the thread and it entering is covered by `_self_inflight`, which the loop
# sets synchronously before the drive begins. Process-stable slot (#178) so a plugin
# reload mid-invocation cannot forget a live call.
_HOST_SLOT_PREFIX = "project_board.host_invoke::"


def _host_slot():
    name = _HOST_SLOT_PREFIX + (__name__.rsplit(".", 1)[0] if "." in __name__ else __name__)
    holder = sys.modules.get(name)
    if holder is None:
        holder = types.ModuleType(name)
        holder.__doc__ = "Process-stable holder for project_board's host-invoke slot — data, not code."
        holder.busy = 0
        holder.lock = threading.Lock()
        # OUR OWN executor, not the loop's shared default, for one reason: a
        # `concurrent.futures.Future` we submitted ourselves answers the question no
        # `asyncio.to_thread` can — `cancel()` returns True ONLY if the work had not
        # started and now never will. That is the proof needed to release the slot on
        # the cancel path without ever releasing one a live worker still owns.
        # max_workers=1 also makes two simultaneous host invocations structurally
        # impossible rather than merely guarded.
        holder.executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="pb-host-invoke")
        holder = sys.modules.setdefault(name, holder)  # atomic install — see store._br_lock
    return holder


def _host_slot_release() -> None:
    holder = _host_slot()
    with holder.lock:
        holder.busy = max(0, holder.busy - 1)


def host_invoke_busy() -> bool:
    """True while a synchronous ``dispatch_self`` worker is STILL EXECUTING on the host —
    including one whose awaiter was cancelled out from under it. The loop consults this
    alongside ``_self_inflight`` so a cancelled self task cannot be followed by a second
    invoke while the first is still running."""
    holder = _host_slot()
    with holder.lock:
        return holder.busy > 0


async def dispatch_self(invoke, prompt: str, session_id: str, *, timeout: float | None = None) -> str:
    """Dispatch a self-assigned task through the host's OWN agent via ``invoke`` and
    return the reply — the first-party sibling of ``dispatch_task``. ``invoke`` is the
    ``HOST.invoke`` callable the caller already resolved with ``resolve_self_invoke``;
    this drives it with a stable per-card ``session_id``.

    The optional ``tool_fence`` parameter is feature-detected with ``inspect.signature``
    rather than ASSUMED on the host's signature (#311): a host whose ``invoke`` accepts it
    is called with ``tool_fence=None`` (self work is intentionally UNFENCED first-party
    work); an older ``invoke`` without the parameter is called without it. A coroutine
    ``invoke`` is awaited directly (and genuinely cancelled on timeout); a synchronous
    ``invoke`` is offloaded to a worker thread (``asyncio.to_thread``) so it never stalls
    the event loop. Bounded by ``timeout`` (``coder_timeout_s``) and its failures normalised
    EXACTLY like ``dispatch_task`` — a timeout to ``CoderTimeout`` and anything else to
    ``WorktreeError`` — so the loop's coder-failure classifier blocks a self-dispatch failure
    via the identical code path (#311, r5).

    A synchronous ``invoke`` runs on a worker thread that CANNOT be cancelled: a plain
    ``wait_for(to_thread(...))`` cancels only the *await* on timeout, leaving the thread
    still executing on the host after this call returns and the loop's done-callback clears
    the one-in-flight guard — a second self task could then invoke the host CONCURRENTLY,
    defeating that guard (the #311 review finding). So on a synchronous timeout the worker is
    DRAINED to true completion before the timeout is surfaced: the caller stays parked on this
    await (guard held, slot held) until the host's own call actually returns, so no concurrent
    invoke can start. The cost — a runaway synchronous host pins the drive until its thread
    finishes — is the honest price of an uncancellable call, and strictly safer than two live
    invokes racing on one host.

    The drain covers a TIMEOUT. An external CANCEL (operator stop / shutdown) it cannot
    cover — CancelledError unwinds this coroutine and the drive's done-callback frees the
    guard while the worker runs on — and draining there would block shutdown on the very
    runaway call the operator is trying to stop. That case is covered instead by the
    busy slot (``host_invoke_busy``), which the loop consults alongside its own guard.

    The slot is raised on THIS thread before the work is submitted — not inside the
    worker — because a cancel landing in the submission window would otherwise find the
    slot still clear while a worker was already queued to run. It is lowered by the
    worker when the call returns, or by the cancel path but ONLY when
    ``Future.cancel()`` proves the work never started and never will. Those are the two
    exhaustive cases, which is why the work is submitted to a private single-worker
    executor rather than through ``asyncio.to_thread``: the shared default executor
    hands back no future that can answer that question."""
    kwargs = {}
    try:
        if "tool_fence" in inspect.signature(invoke).parameters:
            kwargs["tool_fence"] = None
    except (TypeError, ValueError):  # a C/builtin callable with no introspectable signature
        pass
    holder = _host_slot()
    work = None  # the submitted synchronous call, so the cancel handler can interrogate it
    try:
        if inspect.iscoroutinefunction(invoke):
            # A coroutine invoke IS cancellable — coder_bound cancels it cleanly on timeout.
            coro = invoke(prompt, session_id, **kwargs)
            reply = await worktree.coder_bound(coro, timeout)
        else:
            # The worker thread is uncancellable — never abandon it past the timeout (see the
            # docstring). The bound waits on a SHIELD, so its timeout cancels only the shield,
            # never the thread; on timeout we drain the still-running thread before raising
            # CoderTimeout. The bound counts time asleep, like the others (#472).
            def _invoke_releasing_the_slot():
                try:
                    return invoke(prompt, session_id, **kwargs)
                finally:
                    _host_slot_release()

            with holder.lock:  # raised BEFORE submission — a cancel in the submission
                holder.busy += 1  # window must never find the slot clear
            work = holder.executor.submit(_invoke_releasing_the_slot)
            thread = asyncio.ensure_future(asyncio.wrap_future(work))
            if timeout:
                with contextlib.suppress(TimeoutError):
                    await worktree.coder_bound(asyncio.shield(thread), timeout)
                if not thread.done():
                    try:
                        await thread  # drain the uncancellable worker — never leak it past the guard
                    except Exception:  # noqa: BLE001 — the drained result/error is moot; the timeout wins
                        pass
                    raise worktree.CoderTimeout(f"host self-invoke timed out after {timeout}s")
                reply = thread.result()
            else:
                reply = await thread
    except asyncio.CancelledError:
        # Operator stop / shutdown. `cancel()` is True only when the work had not started
        # and now never will — then its `finally` will never run and the slot is ours to
        # lower. False means a worker is live and still owns it; releasing here would let
        # the next self task race a call that is still on the host.
        if work is not None and work.cancel():
            _host_slot_release()
        raise
    except asyncio.TimeoutError:
        raise worktree.CoderTimeout(f"host self-invoke timed out after {timeout}s")
    except (worktree.WorktreeError, worktree.CoderTimeout):
        raise  # already normalised — never double-wrap
    except Exception as exc:  # noqa: BLE001 — normalise like dispatch_task: everything → WorktreeError
        raise worktree.WorktreeError(f"coder dispatch failed: {exc}")
    return str(reply or "")


def resolve_delegate(name: str, expect_type: str):
    """Look up a live delegate by name from the delegates registry. Returns the
    Delegate or None (not configured / wrong type / plugin disabled). Shared by
    ``loop.py`` (coder/reviewer/fusion resolution in the real dispatch path) and
    ``api.py`` (the operator-only test-rung route) — one lookup, not two copies."""
    try:
        from plugins.delegates.registry import DelegateRegistry
        from plugins.delegates.store import merged_delegates

        d = DelegateRegistry(merged_delegates()).get(name)
    except Exception:  # noqa: BLE001 — delegates plugin may be disabled
        return None
    if d is None or d.type != expect_type:
        return None
    return d


def delegate_resolver(expect_type: str):
    """ONE roster read → a ``name -> Delegate | None`` lookup. ``resolve_delegate``
    re-parses the delegates YAML (+ secrets overlay) per call, which is fine for the
    dispatch path's single lookup but not for the setup preflight resolving several
    coder names every tick / every ``/status`` poll. A disabled delegates plugin (or
    any roster failure) yields a resolver that answers None for every name."""
    try:
        from plugins.delegates.registry import DelegateRegistry
        from plugins.delegates.store import merged_delegates

        registry = DelegateRegistry(merged_delegates())
    except Exception:  # noqa: BLE001 — delegates plugin may be disabled
        return lambda _name: None

    def _get(name: str):
        try:
            d = registry.get(name)
        except Exception:  # noqa: BLE001
            return None
        if d is None or getattr(d, "type", None) != expect_type:
            return None
        return d

    return _get


# ``### path/to/file.py`` header, then a fenced block (any/no language hint) holding
# that file's COMPLETE new content. Deliberately simple/strict: a fusion completion
# that doesn't follow the format parses to no files, which just fails verify() like
# any other empty candidate — never a silent partial/mangled write.
_FUSION_FILE_RE = re.compile(r"^###\s+(\S.+?)\s*$\n```[^\n]*\n(.*?)```", re.MULTILINE | re.DOTALL)

# Defaults for `fusion_viable_for_files` — deliberately conservative. The binding
# constraint is usually the OUTPUT side (a delegate's own `max_tokens`, often
# ~1024 ⇒ ~4K chars, silently truncating a reply the adapter doesn't even expose
# `finish_reason` for), not this repo's own read logic — these caps exist so
# fusion is refused for a feature's files BEFORE a doomed rewrite is attempted,
# not tuned to "how much can Python read." Configurable per-board — see loop.py's
# `coder_solve_fusion_max_file_chars` / `_max_total_chars`.
FUSION_MAX_FILE_CHARS_DEFAULT = 8_000
FUSION_MAX_TOTAL_CHARS_DEFAULT = 16_000

# How many `.g<n>` indices one candidate tries when the branch at an index is checked out
# in another live worktree (#475) before it fails — that one candidate, with the reason.
_CANDIDATE_INDEX_TRIES = 5

# A candidate's `.g<n>` worktree can vanish between the moment `_new_candidate_worktree`
# creates it and the moment this candidate is finally DISPATCHED into it (bd-gzl4). With
# `max_concurrent_sessions` serializing k ACP sessions, that gap is minutes, and in it a
# LATER index's `create_worktree` cleanup (`git worktree prune` #225 + `_clear_for`'s
# force-remove / #405 stranded-save) or a sibling's setup can remove — or never finish
# creating — the tree. The tapped dispatch then raises `WorktreeError("coder dispatch
# failed: workdir does not exist: …")`. These substrings identify that filesystem/worktree
# class of failure, which is RECOVERABLE by recreating the tree once, and distinguish it
# from a provider/rate-limit dispatch failure — the latter must still propagate so the
# drive's provider rotation / timeout handling fire instead of being silently swallowed.
# Deliberately WORKTREE-specific: a bare "does not exist" would also match a provider
# refusal like "model X does not exist", which must stay a propagating capability/provider
# failure (the drive rotates providers on it) — swallowing it as a recreate-and-retry would
# both waste a worktree op and hide a real config error.
_WORKTREE_MISSING_MARKERS = (
    "workdir does not exist",
    "worktree does not exist",
    "is not a working tree",
)


def _is_worktree_missing(exc: BaseException) -> bool:
    """Does this dispatch failure mean the candidate's worktree is GONE (not a provider
    refusal)? Scoped narrowly on purpose — see ``_WORKTREE_MISSING_MARKERS``."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _WORKTREE_MISSING_MARKERS)


# A short operator-visible tail of a candidate's verify output, logged per FAILED candidate
# (bd-gzl4: the reasons candidates 1 and 2 failed verify were invisible in agent.log — only
# the prompt-feedback accumulator and the live-board monitor saw them).
_VERIFY_LOG_TAIL_CHARS = 600

# Defense-in-depth for `generate_fusion`'s write guard: a returned file under this
# fraction of the ORIGINAL file's size is treated as a likely-truncated rewrite,
# not a legitimately smaller edit, and is refused. Only applies above a minimum
# original size (`_SHRINK_GUARD_MIN_ORIGINAL_CHARS`) — a real small edit to a
# small file (e.g. a 40-char file trimmed to 10) shouldn't trip a "big shrink"
# heuristic meant to catch multi-KB truncation.
_SHRINK_GUARD_RATIO = 0.5
_SHRINK_GUARD_MIN_ORIGINAL_CHARS = 500


def fusion_viable_for_files(
    repo: str,
    files_to_modify: list[str],
    *,
    max_file_chars: int = FUSION_MAX_FILE_CHARS_DEFAULT,
    max_total_chars: int = FUSION_MAX_TOTAL_CHARS_DEFAULT,
) -> tuple[bool, str]:
    """Gate fusion on the feature's files BEFORE ever dispatching to it — whole-file
    replacement only works when a real completion can see the whole current file
    and reproduce the whole new one. Checks actual on-disk size (``os.path.getsize``,
    never reads the file into memory just to measure it). Returns ``(True, "")`` when
    every file is small enough (or doesn't exist yet — nothing to be too large),
    else ``(False, reason)``. Callers treat ``False`` exactly like "no
    fusion_delegate configured": honest degrade, not a silent truncated attempt."""
    import os

    total = 0
    for rel in files_to_modify:
        p = Path(repo) / rel
        try:
            size = os.path.getsize(p)
        except OSError:
            continue  # doesn't exist yet — nothing to be too large
        if size > max_file_chars:
            return False, f"{rel} is {size} chars, over the {max_file_chars}-char per-file cap for a full rewrite"
        total += size
    if total > max_total_chars:
        return False, f"files_to_modify total {total} chars, over the {max_total_chars}-char combined cap"
    return True, ""


def _parse_fusion_files(reply: str) -> dict[str, str]:
    """Extract ``{relative path: full file content}`` from a fusion completion. No
    match ⇒ empty dict — the caller writes nothing, and the untouched worktree just
    fails ``verify()`` like any other candidate that didn't address the task."""
    return {path.strip(): content for path, content in _FUSION_FILE_RE.findall(reply or "")}


def _fusion_prompt(
    task: str,
    *,
    feedback: str | None,
    repo: str,
    files_to_modify: list[str],
    max_file_chars: int = FUSION_MAX_FILE_CHARS_DEFAULT,
) -> str:
    """Build fusion's prompt. Fusion can't read the repo itself (no tool-calling), so
    this hands it the CURRENT content of every file the feature declares — read from
    the base repo, best-effort (a listed-but-not-yet-created file is noted as new).

    Callers are expected to have already checked ``fusion_viable_for_files`` (the
    real gate) so a genuinely oversized file should never reach here — this
    truncation is a DEFENSIVE backstop only (e.g. a direct ``test_rung`` call that
    skipped the gate), and unlike the gate it's never silent: a truncated file is
    marked as such so fusion knows not to claim a full-file replacement for it."""
    file_blocks = []
    for rel in files_to_modify:
        p = Path(repo) / rel
        try:
            raw = p.read_text(errors="replace")
        except OSError:
            file_blocks.append(f"### {rel} (does not exist yet — you are creating it)")
            continue
        if len(raw) > max_file_chars:
            text = raw[:max_file_chars]
            file_blocks.append(
                f"### {rel} (current content — TRUNCATED at {max_file_chars} chars, "
                f"real file is {len(raw)} chars — do NOT return this as a complete "
                "replacement; skip this file instead)\n```\n"
                f"{text}\n```"
            )
        else:
            file_blocks.append(f"### {rel} (current content)\n```\n{raw}\n```")
    files_section = (
        "\n\n".join(file_blocks) if file_blocks else "(no existing files listed — create what the task needs)"
    )
    parts = [
        "Implement the task below. You have NO tool access — you cannot read or run "
        "anything else, so work only from what's given here.",
        "",
        "## Task",
        task.strip(),
        "",
        "## Current file contents",
        files_section,
        "",
        "## Your reply format — REQUIRED, exactly this shape per file",
        "For every file you create or change, return its COMPLETE, FINAL content "
        "(never a partial diff or `...` elisions) as:",
        "### relative/path/to/file.py",
        "```",
        "<the file's entire new content>",
        "```",
        "Only include files you're actually creating or changing. No prose outside the file blocks.",
    ]
    if feedback:
        parts += [
            "",
            "## Your previous attempt FAILED the acceptance tests — fix exactly this",
            feedback.strip(),
        ]
    return "\n".join(parts)


# Exit statuses a shell gives a command it could not find (#3585): POSIX `sh` 127, and
# cmd.exe's 9009. A gate that exits so never ran at all, which is a config/environment fault.
_GATE_NOT_FOUND_EXITS = frozenset({127, 9009})
# The missing name, as `sh`/`bash`/`zsh`/`dash` report it:
#   /bin/sh: /x/.venv/bin/python: No such file or directory
#   sh: 1: tsc: not found            zsh: command not found: pnpm
_MISSING_CMD_RE = re.compile(
    r"(?m)^\S*sh: (?:line \d+: |\d+: )?(?:command not found: (?P<a>\S+)|(?P<b>[^:\n]+): "
    r"(?:command )?not found|(?P<c>[^:\n]+): No such file or directory)"
)


def _missing_gate_command_hint(project: str, cmd: str, output: str) -> str:
    """One line naming the gate command that could not be found, and the fix (#3585).

    A preflight that exits 127 did not run the gate, so its tail (``/bin/sh: …: No such
    file or directory``) reads like a broken repo when the fault is the configured
    command. The classic case: ``local_gate_cmd`` pins an absolute interpreter such as
    ``<checkout>/.venv/bin/python``, and that venv was removed or never created. Kept
    short: the hold stamps only the LAST line of the reason on the card."""
    m = _MISSING_CMD_RE.search(output or "")
    missing = next((g for g in (m.groups() if m else ()) if g), "")
    if not missing:
        try:
            missing = shlex.split(cmd or "")[0]
        except (ValueError, IndexError):
            missing = ""
    missing = missing.strip() or "its command"
    where = "absolute path, now missing" if os.path.isabs(missing) else "not on PATH"
    if len(missing) > 60:  # keep the tail: `…/.venv/bin/python` says more than the root does
        missing = "…" + missing[-59:]
    return f"gate command not found: {missing} ({where}) — fix project {project[:30]!r}'s local_gate_cmd"


def _oracle_command_missing(returncode: int | None, output: str) -> bool:
    """Did the acceptance oracle fail because the shell could not FIND its command
    (#542), as opposed to running it through to a genuine test failure? Only the former
    stops solve as an infrastructure fault; the latter is an ordinary candidate failure
    the generation/tier ladder must stay free to repair.

    Decides the way preflight does (loop/preflight.py): the exit code is the authority.
      * exit 0 — the command ran and the tests passed; NEVER an infrastructure failure,
        even when an earlier optional step left a stale ``command not found`` line in the
        merged output.
      * exit 127 (POSIX ``sh``) / 9009 (``cmd.exe``) — the shell found nothing to run.
      * any OTHER nonzero exit — only when the shell's ``<cmd>: not found`` diagnostic is
        the TAIL of the output (the last non-empty line), i.e. what actually ended the
        run. This catches a wrapper that swallows 127 into its own exit while still
        printing the diagnostic last.

    The diagnostic is matched ONLY against the tail, never the whole merged log. An
    earlier OPTIONAL step with a working ``|| true`` fallback can leave a stale
    ``command not found`` line and then let the real oracle run and FAIL its tests
    (exit 1) — that trailing test report is an ordinary failure, so the stale line must
    not be read as a missing oracle and abort the search. Requiring the diagnostic at the
    tail is what keeps a recovered optional command from aborting a real candidate search
    (the regression an adversarial review caught in slice 1)."""
    if returncode == 0:
        return False
    if returncode in _GATE_NOT_FOUND_EXITS:
        return True
    tail = next((ln for ln in reversed((output or "").splitlines()) if ln.strip()), "")
    return _MISSING_CMD_RE.search(tail) is not None


def _candidate_refusal(reply: str) -> str:
    """The candidate's ``BLOCKED-ON-<WORD>:`` refusal from its final reply, or ``""`` —
    the drive's own #667 parser, imported lazily (``loop`` imports this module)."""
    if not (reply or "").strip():
        return ""
    from .loop._common import _coder_refusal

    return _coder_refusal(reply)


class SolveExhausted(worktree.WorktreeError):
    """``coder.solve()`` spent its whole generation budget against this feature's
    acceptance tests and no candidate passed. A CAPABILITY failure for the CURRENT
    model tier — real diffs existed, they just failed the tests, so this is NOT
    "no diff" — but the loop treats it exactly like ``NoChangesError``/
    ``CoderTimeout``: escalate a configured tier ladder, or block. Never opens a PR
    on an unverified best-partial (ADR 0064's honest-degrade contract)."""


class SolveRefused(SolveExhausted):
    """EVERY candidate ``coder.solve()`` judged ended with a deliberate
    ``BLOCKED-ON-<WORD>:`` refusal and left no diff, AND at least one of them was dispatched
    after a sibling's refusal was in its prompt — so the claim was cross-checked and upheld.
    The spec itself is in question, not a model's capability: the drive blocks the card for
    the project manager under the ``design`` class (no tier climb, no retry), quoting
    ``refusal``. Refusals nobody cross-checked (the first concurrent best-of-k round, or
    ``k``/``budget`` = 1) stay an ordinary :class:`SolveExhausted`, so the capability ladder
    still climbs. On the live board every single-candidate refusal observed before this
    existed was refuted by a sibling that built the same spec (bd-nfd6g.16, bd-bqyfs,
    bd-buhc.1/.2), so blocking on an unchecked one would have been wrong every time."""

    def __init__(self, message: str, *, refusal: str = ""):
        super().__init__(message)
        self.refusal = refusal


class OracleMissingCommand(worktree.WorktreeError):
    """The oracle could not run: stop solve and preserve its candidate for repair."""

    def __init__(self, *, test_cmd: str, returncode: int, output: str, candidate_wt: str):
        super().__init__(
            f"acceptance oracle infrastructure failure: command `{test_cmd}` "
            f"(exit {returncode}) could not run: {output}"
        )
        self.test_cmd = test_cmd
        self.returncode = returncode
        self.output = output
        self.candidate_wt = candidate_wt
        self.kept: tuple[str, str] | None = None


class OracleTimeout(SolveExhausted):
    """The acceptance ORACLE, not the candidates, is the problem (#459): several candidates
    in a row hit ``coder_solve_test_timeout_s`` running the same test command. A timeout
    says nothing about the code, so another candidate or a stronger tier would only time out
    again. bd-7aun spent 15 generations this way on a 12-minute gate with a 300 s budget.
    The loop blocks the card at once under ``oracle-timeout``, which is not self-healing,
    and doesn't climb a tier. ``test_cmd`` and ``timeout`` name what timed out."""

    def __init__(self, message: str, *, test_cmd: str = "", timeout: float = 0.0):
        super().__init__(message)
        self.test_cmd = test_cmd
        self.timeout = timeout
        # #538: the ONE candidate worktree ``dispatch()`` KEPT (did not reap) so
        # ``feature_worktrees``/``board_salvage_feature`` can publish the build the oracle
        # never finished judging — ``(worktree_path, branch)``, or ``None`` when no candidate
        # survived to keep. A timeout is not a verdict on the code (bd-b4pr: a green dependency
        # bump), so unlike every other ``SolveExhausted`` this one does NOT reap everything.
        # The drive reads this to name EXACTLY the tree it kept, never a stale ``feat-<fid>``
        # tree an earlier run left on disk.
        self.kept: tuple[str, str] | None = None


# ── path-scoped acceptance oracles (#459) ─────────────────────────────────────────────
# `coder_solve_test_paths` maps path globs to test commands, so a candidate is judged by
# the tests that cover the files it touched: `apps/web/**` → vitest + tsc, not the Python
# suite. Globs are fnmatch-style against the repo-relative path. `*` also crosses `/`, so
# `apps/web/*` and `apps/web/**` mean the same thing. For each changed file the FIRST
# matching entry wins. The distinct commands that were picked then run in map order, one
# after another, and the candidate passes only if every one of them passes.
#
# Two command values are special:
#   * `gate`: the project's resolved `local_gate_cmd`.
#   * `""` (or `skip`): no test for those files. A docs-only candidate runs nothing and passes.
# A changed file that no entry matches falls back to the ordinary oracle
# (`coder_solve_test_cmd`, else the gate). So a map only has to name the paths it wants to
# treat differently.
ORACLE_GATE = "gate"
_ORACLE_SKIP = ("", "skip")


def parse_test_paths(raw, *, gate_cmd: str = "") -> list[tuple[str, str]]:
    """Normalise a ``coder_solve_test_paths`` value into ordered ``(glob, command)`` pairs.

    Takes a mapping (YAML keeps its order), a list of one-key mappings, or a list of
    ``[glob, command]`` pairs. ``gate`` resolves to ``gate_cmd``. A ``gate`` entry with no
    gate configured is dropped (logged), because it has nothing to run. A skip entry is kept
    as ``""``. Anything malformed is ignored, and an unusable value gives ``[]`` (no map)."""
    pairs: list[tuple[object, object]] = []
    if isinstance(raw, dict):
        pairs = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                pairs.extend(item.items())
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                pairs.append((item[0], item[1]))
    out: list[tuple[str, str]] = []
    for glob, cmd in pairs:
        g = str(glob or "").strip()
        c = str(cmd if cmd is not None else "").strip()
        if not g:
            continue
        if c.lower() in _ORACLE_SKIP:
            c = ""
        elif c == ORACLE_GATE:
            if not gate_cmd:
                log.warning(
                    "[project_board] coder_solve_test_paths: %r maps to `gate` but no local_gate_cmd is set — ignored",
                    g,
                )
                continue
            c = gate_cmd
        out.append((g, c))
    return out


def select_oracle(test_paths: list[tuple[str, str]], changed: list[str] | None, fallback: str) -> tuple[list[str], str]:
    """The commands a candidate's changes need, and a one-line note saying why.

    ``changed`` is None when git couldn't list the files, and then the ``fallback`` oracle
    runs. An EMPTY change list also runs the fallback: a candidate that changed nothing has
    no files to pick commands by, and it should be judged like any other candidate, not
    waved through. Otherwise each file picks the first matching entry. An unmatched file
    adds the fallback, and a skip entry adds nothing. Commands keep map order and are
    de-duplicated. The result can be ``[]`` only when every changed file hit a skip entry."""
    if not changed:
        why = "changed files unknown" if changed is None else "no changed files"
        return ([fallback] if fallback else []), f"{why} → the default oracle"
    picked: dict[int, str] = {}
    unmatched: list[str] = []
    for path in changed:
        for i, (glob, cmd) in enumerate(test_paths):
            if fnmatch.fnmatchcase(path, glob):
                picked.setdefault(i, cmd)
                break
        else:
            unmatched.append(path)
    cmds: list[str] = []
    for i in sorted(picked):
        c = picked[i]
        if c and c not in cmds:
            cmds.append(c)
    if unmatched and fallback and fallback not in cmds:
        cmds.append(fallback)
    matched = ", ".join(test_paths[i][0] for i in sorted(picked)) or "none"
    note = f"{len(changed)} changed file(s); matched {matched}"
    if unmatched:
        note += f"; {len(unmatched)} unmatched → {'the default oracle' if fallback else 'no oracle'}"
    return cmds, note


def fill_changed_tests(cmd: str, changed: list[str] | None, exists: Callable[[str], bool]) -> str | None:
    """Fill an oracle's test arguments, or skip it when no existing changed tests are known.

    ``exists`` resolves repo-relative paths in the candidate tree; injecting it keeps
    selection independent of the filesystem. Commands without the token are unchanged.
    """
    if "{changed_tests}" not in cmd:
        return cmd
    if changed is None:
        return None
    tests = sorted(
        path
        for path in changed
        if (
            fnmatch.fnmatchcase(os.path.basename(path), "test_*.py")
            or fnmatch.fnmatchcase(os.path.basename(path), "*_test.py")
        )
        and exists(path)
    )
    if not tests:
        return None
    return cmd.replace("{changed_tests}", " ".join(shlex.quote(path) for path in tests))


class _ComposedOracle(str):
    """Shell script retaining each oracle's output and status for classification."""

    def __new__(cls, script: str, cmds: list[str], marker: str):
        obj = super().__new__(cls, script)
        obj.commands = tuple(cmds)
        obj.marker = marker
        return obj

    def results(self, output: str):
        for i, cmd in enumerate(self.commands):
            match = re.search(
                rf"{self.marker}:{i}:start\n(.*?)\n{self.marker}:{i}:exit:(\d+)",
                output,
                re.DOTALL,
            )
            if match:
                yield cmd, int(match[2]), match[1].strip()


def compose_oracle(cmds: list[str]) -> str:
    """One shell command that runs ``cmds`` in order, each in its own subshell, so a
    ``cd`` in one can't leak into the next. Every command runs even after an earlier one
    fails, so the output shows all the failures. The exit status is non-zero if ANY
    command failed, and it is 127 if ANY command could not be FOUND (exit 127/9009):
    a later component's output can push that command's diagnostic off the tail, so
    the composed exit code has to carry it for ``_oracle_command_missing`` (#542).
    Component output/status boundaries also preserve wrapped missing-command failures
    for classification before later output can obscure their diagnostic.
    A single command is returned as it is. The whole sequence runs under ONE
    ``coder_solve_test_timeout_s``, so the budget must cover every command a
    candidate can pick together."""
    if len(cmds) == 1:
        return cmds[0]
    # The script is also the timeout-breaker key: identical selections must
    # retain their identity across candidates while keeping output boundaries distinct.
    marker = "__oracle_" + hashlib.sha256(json.dumps(cmds).encode()).hexdigest()
    lines = ["__oracle_rc=0"]
    for i, c in enumerate(cmds):
        lines.append(f"echo {shlex.quote('== oracle: ' + c)}")
        lines.append(f"printf '%s\\n' {marker}:{i}:start")
        lines.append("__c=0")
        lines.append(
            f'( {c}\n) || {{ __c=$?; if [ "$__c" = 127 ] || [ "$__c" = 9009 ]; then __oracle_rc=127; '
            'elif [ "$__oracle_rc" = 0 ]; then __oracle_rc=1; fi; }'
        )
        lines.append(f'printf "\\n%s:%s\\n" {marker}:{i}:exit "$__c"')
    lines.append("exit $__oracle_rc")
    return _ComposedOracle("\n".join(lines), cmds, marker)


def _import_solve():
    """Best-effort import of the `coder` plugin's solve library. Returns the module,
    or ``None`` — `coder` is a separate, git-URL-installed plugin (ADR 0064), not a
    dependency of this one, and it ships DISABLED by default, so absent/disabled is
    the expected common case (not an error worth logging)."""
    try:
        return importlib.import_module("plugins.coder.solve")
    except Exception:  # noqa: BLE001 — coder plugin absent/disabled → honest degrade
        return None


def should_use_solve(feature: dict, *, test_cmd: str, _solve_mod=None) -> bool:
    """The P2 dispatch decision (ADR 0064): use `coder.solve()` only when ALL of —
    the `coder` plugin is importable, the feature carries acceptance criteria (the
    Ready gate's oracle), and a runnable acceptance-test command is configured (the
    actual verifier `solve()` gates on — prose acceptance criteria alone isn't
    executable). Missing any ⇒ False, the honest degrade to a single delegate_to(acp)
    shot. ``_solve_mod`` is a test-injection seam; production callers never pass it —
    the real best-effort import happens here."""
    mod = _solve_mod if _solve_mod is not None else _import_solve()
    if mod is None:
        return False
    # A card with an OPEN PR is on a FIX ROUND, and the ladder is the wrong tool for one.
    # `solve()` generates K candidate implementations, each in a fresh worktree off base,
    # and picks a winner — the right shape for greenfield work and exactly wrong for
    # "address these review findings on the branch you already pushed". The candidates
    # cannot see that branch, so the coder must re-derive the whole change before it can
    # touch the finding: observed on a +661/-7 card that burned three 30-minute rounds at
    # the top tier and produced ZERO commits, because a rebuild does not fit in the
    # dispatch timeout. Worse than slow — a regenerated implementation is a DIFFERENT
    # one, so the verdict that requested the change no longer describes the code.
    #
    # A fix round therefore takes the single-dispatch path, which resumes the PR branch.
    if str(feature.get("pr_url") or "").strip():
        return False
    if not str(feature.get("acceptance_criteria") or "").strip():
        return False
    if not str(test_cmd or "").strip():
        return False
    return True


def _augment_prompt(task: str, feedback: str | None) -> str:
    """Fold the ladder's failing-test feedback into the next candidate's prompt.
    Every candidate gets a FRESH worktree off base (see ``_WorktreeSolveAdapter`` —
    the same "fresh-both" discipline ``worktree.dispatch_coder`` already documents
    for re-dispatches), so the coder is told explicitly there is no prior diff to
    build on in THIS worktree — only the failure to fix."""
    if not feedback:
        return task
    return (
        f"{task}\n\n"
        "## Your previous attempt FAILED the acceptance tests — fix exactly this\n"
        "This is a fresh worktree (no prior diff here); re-implement with the failure "
        f"below in mind:\n{feedback.strip()}\n"
    )


# #146 circuit breaker — a failure SIGNATURE for cross-candidate dedup. The intent
# is to tell "K DIFFERENT failures" (real search, keep going) apart from "K copies of
# the SAME failure" (a spec smell — the assertion is unsatisfiable, not the model's
# fault), so the signature is the pair the spec names: the failing pytest node id
# (``FAILED tests/…::test_name``) plus the ``AssertionError:`` line. The FAILED node
# id is anchored to a line start (pytest's short-summary form); the AssertionError
# line is matched anywhere so BOTH the inline short-summary form (``FAILED … -
# AssertionError: …``) and the ``E   AssertionError: …`` traceback form are caught.
# The verdict text an oracle timeout produces, which the #459 breaker keys on.
_ORACLE_TIMEOUT_PREFIX = "acceptance tests timed out after"
_FAILED_TEST_RE = re.compile(r"^FAILED\s+(\S+::\S+)", re.MULTILINE)
_ASSERTION_LINE_RE = re.compile(r"AssertionError:[^\n]*")

# #538: each candidate's LAST verify outcome, recorded by `verify()` keyed by its worktree,
# so an oracle-timeout salvage keeps the right tree. A timeout is not a verdict on the code
# (bd-b4pr: a green dependency bump), but a non-timeout FAILURE is — so `_pick_salvage_
# candidate` must never keep a definitively-failed sibling over the possibly-green timed-out
# candidate the salvage exists to publish.
_VERDICT_PASS = "pass"
_VERDICT_TIMEOUT = "timeout"
_VERDICT_FAIL = "fail"
# Salvage preference among candidates still on disk, lowest first: a PASSing build (rare on
# this path — a sibling that passed while another timed out) beats the TIMED-OUT (unjudged,
# often green) build, which beats one the oracle never judged at all; a FAILED build is never
# a salvage target and is excluded outright.
_SALVAGE_RANK = {_VERDICT_PASS: 0, _VERDICT_TIMEOUT: 1}
_SALVAGE_RANK_UNVERIFIED = 2


def _failure_signature(output: str) -> str | None:
    """Extract a stable failure signature from a candidate's verify output — the
    failing test's node id and the ``AssertionError:`` line — so identical failures
    across candidates collapse to the same key. Returns ``None`` when NEITHER pattern
    is present (nothing to dedup on — a non-assertion error, an empty output), which
    can never trip the circuit breaker; only a recognizable, repeatable assertion
    signature counts."""
    text = output or ""
    test_m = _FAILED_TEST_RE.search(text)
    assert_m = _ASSERTION_LINE_RE.search(text)
    if test_m is None and assert_m is None:
        return None
    test = test_m.group(1) if test_m else ""
    assertion = assert_m.group(0).strip() if assert_m else ""
    return f"{test} :: {assertion}".strip()


# #719: how many times the trusted formatter may repair ONE candidate before its format
# stage fails. Bounded on purpose — a formatter that hasn't converged in a few runs is not
# going to, and the repair must never become an open-ended loop.
FORMAT_REPAIR_ATTEMPTS_DEFAULT = 1
FORMAT_REPAIR_ATTEMPTS_MAX = 3


def clamp_format_repair_attempts(value) -> int:
    """``coder_solve_format_repair_attempts`` as a bounded int: 0 turns the repair off,
    anything unparsable is the default, anything above the cap is the cap (#719)."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return FORMAT_REPAIR_ATTEMPTS_DEFAULT
    return max(0, min(FORMAT_REPAIR_ATTEMPTS_MAX, n))


class _WorktreeSolveAdapter:
    """Adapts `coder.solve()`'s ``generate``/``verify`` contract onto board
    worktrees. `solve()` treats a candidate as an opaque string; here that string is
    a candidate's WORKTREE PATH, not code text — the coder edits files, it doesn't
    return a source string. Each ``generate()`` call creates a fresh throwaway
    worktree, dispatches the ACP coder into it, and hands the path back; ``verify()``
    then runs the acceptance-test command in that same worktree and reports real
    pass/fail. Tracks every candidate worktree it creates so the caller can promote
    the winner and reap the losers."""

    # #146: when this many candidates fail on the IDENTICAL assertion signature, the
    # problem is the spec (an unsatisfiable assertion), not model capability — keep
    # searching and we just burn the rest of the budget re-failing the same way. At
    # the threshold, `verify()` raises SolveExhausted early, naming the repeated
    # assertion, and the loop's existing SolveExhausted handler blocks the feature
    # with that quoted — the correct outcome for a spec smell.
    CIRCUIT_BREAKER_THRESHOLD = 3
    # #459: the same breaker for a TIMED-OUT oracle, with a lower threshold. A timeout
    # carries no assertion for the next candidate to learn from, and each one costs the
    # whole `test_timeout`. Timing out on the same command in two SEPARATE rounds (runs that
    # did not overlap) is enough to say it can't finish in its budget. Concurrent best-of-k
    # timeouts count as one round, because they may only be contending for the machine.
    TIMEOUT_BREAKER_THRESHOLD = 2

    def __init__(
        self,
        *,
        repo: str,
        base: str,
        root: str,
        fid: str,
        coder,
        dispatch_timeout: float | None,
        test_cmd: str,
        test_timeout: float,
        verdict_cls,
        test_paths: list[tuple[str, str]] | None = None,
        fusion_delegate=None,
        files_to_modify: list[str] | None = None,
        fusion_max_file_chars: int = FUSION_MAX_FILE_CHARS_DEFAULT,
        env_passthrough: Iterable[str] = (),
        progress_fid: str | None = None,
        progress_tier: str = "",
        max_concurrent_sessions: int = 0,
        setup_cmd: str = "",
        setup_timeout: float = 600.0,
        format_check_cmd: str = "",
        format_fix_cmd: str = "",
        format_repair_attempts: int = FORMAT_REPAIR_ATTEMPTS_DEFAULT,
        _fusion_dispatch=None,
    ):
        self.repo = repo
        # #719: the explicit FORMAT verify stage. `format_check_cmd` runs before the oracle;
        # when it fails, the trusted `format_fix_cmd` repairs THIS candidate in its own
        # worktree (bounded by `format_repair_attempts`) and the full oracle then runs. Both
        # commands are operator config — nothing is inferred from the oracle's shell text.
        # Either one blank (the default) = no stage, the oracle alone judges, as before.
        self.format_check_cmd = (format_check_cmd or "").strip()
        self.format_fix_cmd = (format_fix_cmd or "").strip()
        self.format_repair_attempts = clamp_format_repair_attempts(format_repair_attempts)
        # Repair runs spent, across every candidate — accounted separately from
        # `generations`: a repair edits an existing candidate, it never generates one.
        self.format_repairs = 0
        self._stages_by_wt: dict[str, str] = {}  # candidate worktree → its verify stage trail
        # A candidate tree's own dependency install (the project's `setup_cmd`); empty =
        # borrow the checkout's, as `create_worktree` links them.
        self.setup_cmd = (setup_cmd or "").strip()
        self._worktree_setup_reasons: dict[str, str] = {}
        self.setup_timeout = setup_timeout
        self.base = base
        self.root = root
        self.fid = fid
        self.coder = coder
        # Live-monitoring (#84): the REAL board feature id the drawer polls (which is
        # NOT self.fid for the test-rung diagnostic — that appends ".test") and the
        # current tier, so each candidate gen surfaces under the right feature. None
        # ⇒ don't record (the operator-only test-rung path — no live board run).
        self.progress_fid = progress_fid
        self.progress_tier = progress_tier
        self._gen_by_wt: dict[str, int] = {}  # candidate worktree → its gen (for verify recording)
        self.dispatch_timeout = dispatch_timeout
        self.test_cmd = test_cmd
        self.test_timeout = test_timeout
        # #459: path-scoped oracles, as `(glob, command)` pairs (see `select_oracle`). Empty
        # means every candidate runs `test_cmd`. Otherwise each candidate runs the commands
        # its changed files pick, and `_oracle_by_wt` remembers what ran for the feedback.
        self.test_paths = list(test_paths or [])
        self._oracle_by_wt: dict[str, str] = {}
        # #459: the timeout breaker's count of separate ROUNDS per timed-out command, the
        # end time of the latest timed-out run per command (runs overlapping it are the same
        # round), and each candidate's verify (start, end) in monotonic time.
        self._timeouts: dict[str, int] = {}
        self._timeout_round_end: dict[str, float] = {}
        self._verify_span: dict[str, tuple[float, float]] = {}
        # #538: candidate worktree → its LAST verify outcome (`_VERDICT_PASS`/`_TIMEOUT`/
        # `_FAIL`). An oracle-timeout salvage reads this (`_pick_salvage_candidate`) so it
        # keeps the possibly-green TIMED-OUT build and never a sibling that FAILED outright.
        self._verdict_by_wt: dict[str, str] = {}
        # bd-gzl4: candidate worktree → why it could not be DISPATCHED (its tree went missing
        # and could not be recreated). An INFRASTRUCTURE failure of ONE candidate, never a
        # verdict on its code — `verify()` fails it without running the oracle (its tree is
        # empty/fresh and could otherwise PASS off base and promote a non-solution), and it
        # never feeds the circuit breakers or sibling feedback. Scoped to the one candidate so
        # a vanished `.g<n>` can no longer sink the whole ladder, reap its completed siblings,
        # or escalate the tier.
        self._infra_failed: dict[str, str] = {}
        self.verdict_cls = verdict_cls  # `plugins.coder.solve.Verdict` — passed in, never imported here
        # The gate's env_passthrough whitelist (#86), threaded from the loop so the
        # acceptance-test (verify) subprocess sees the SAME allowlist environment the
        # gate/preflight/format subprocesses do (F8a/F8b) — the host's
        # PROTOAGENT_*/A2A_*/AGENT_NAME must never leak into a candidate's tests, and
        # nothing outside the baseline reaches them unless a deployment names it here.
        self.env_passthrough = tuple(env_passthrough)
        self.fusion_delegate = fusion_delegate  # a resolved `openai`-type Delegate, or None
        self.files_to_modify = files_to_modify or []
        self.fusion_max_file_chars = fusion_max_file_chars
        # Concurrency cap: `max_concurrent_sessions` limits how many ACP dispatches this
        # solve run holds open simultaneously. 0 (default) = unlimited within the k budget.
        # The best-of-k rung dispatches `k` candidates concurrently via asyncio.gather;
        # peak sessions per drive = coder_solve_k (or fusion_k for the fusion rung).
        # Across multiple concurrent drives (max_concurrent > 1), peak is max_concurrent ×
        # coder_solve_k. Set max_concurrent_sessions=1 to serialize candidates within a
        # drive — useful when the host can support only one ACP process at a time.
        self._session_sem: asyncio.Semaphore | None = (
            asyncio.Semaphore(max(1, max_concurrent_sessions)) if max_concurrent_sessions > 0 else None
        )
        # Test-injection seam (mirrors `_solve`/`_budget_cls`/`_verdict_cls` on
        # `dispatch()`): production never passes this — the real lazy
        # `ADAPTERS["openai"].dispatch` import happens in `generate_fusion` below.
        self._fusion_dispatch = _fusion_dispatch
        self.candidates: list[tuple[str, str]] = []  # (worktree_path, branch)
        # `git worktree add` against the SAME repo must not run concurrently (best-
        # of-k dispatches `generate()` via asyncio.gather) — serialize just that
        # step; the slow part (the coder dispatch) still runs in parallel.
        self._wt_lock = asyncio.Lock()
        self._n = 0
        # `.g<n>` indices skipped because another live worktree held that branch (#475):
        # never generations, so never counted as spend.
        self._skipped = 0
        # worktree_path -> the coder's own final reply (its clean PR summary, per
        # `loop._build_prompt`'s "your FINAL message becomes the PR description"
        # contract) — captured so `dispatch()` can use the WINNING candidate's real
        # summary as the PR body instead of an internal rung/gens diagnostic string.
        # Also what `_verify_goal`'s NO_TEST_NEEDED escape hatch reads. Fusion has no
        # such reply (a plain completion, not a summary) — absent for fusion wins.
        self._replies: dict[str, str] = {}
        # #146: a FAILING sibling candidate's verify output, accumulated across this
        # tier's best-of-k so a later candidate's generate() can learn from what
        # already failed. solve() only threads `feedback` into a rung's SEQUENTIAL
        # retries; PARALLEL best-of-k candidates (dispatched via asyncio.gather) each
        # arrive with feedback=None, so without this every candidate re-attacks the
        # task blind to the exact assertion its siblings already tripped. Each entry
        # is one prior candidate's labeled verify tail; generate() folds the whole
        # accumulated list BELOW the ladder's own feedback via `_augment_prompt`.
        self._completed_failures: list[str] = []
        # worktree_path -> the candidate's deliberate `BLOCKED-ON-<WORD>:` refusal, for a
        # candidate that failed verify (no diff) after refusing. Turns its sibling feedback
        # into "check this claim" rather than "no changes vs base", and lets dispatch() tell an
        # all-refused ladder (SolveRefused → design block) from an ordinary exhaustion.
        self._refusals: dict[str, str] = {}
        # Candidates dispatched while at least one sibling refusal was already recorded — their
        # prompt carried "check this claim or refute it". A unanimous refusal only becomes a
        # design block when one of these upheld it (#721 review: the first concurrent round
        # and k=1/budget=1 never cross-check, so they keep the ordinary exhaustion path).
        self._cross_checked: set[str] = set()
        # #146 circuit breaker: signature (failing test node id + AssertionError line)
        # → how many candidates have failed on exactly it. When any single count hits
        # CIRCUIT_BREAKER_THRESHOLD, `verify()` short-circuits the whole ladder with
        # SolveExhausted rather than spend the rest of the budget re-failing identically.
        self._failure_signatures: dict[str, int] = {}

    def unanimous_refusal(self) -> str:
        """The refusal to quote when EVERY judged candidate refused (``""`` otherwise).
        Infra failures (never dispatched) are not judgements and don't count either way;
        an all-infra or empty ladder is not a refusal."""
        judged = [wt for wt in self._verdict_by_wt if wt not in self._infra_failed]
        if not judged or any(wt not in self._refusals for wt in judged):
            return ""
        if not any(wt in self._cross_checked for wt in judged):
            return ""  # nobody checked the claim — let the capability ladder decide
        refusals = [self._refusals[wt] for wt in judged]
        distinct = list(dict.fromkeys(refusals))
        return distinct[0] if len(distinct) == 1 else " | ".join(distinct)[:1500]

    @property
    def generations(self) -> int:
        """Generations attempted so far: the indices used, minus those skipped (#475)."""
        return self._n - self._skipped

    async def _new_candidate_worktree(self) -> tuple[str, str]:
        async with self._wt_lock:
            # A `.g<n>` whose branch another live worktree has checked out (#475) is not
            # this candidate's to take: skip to the next free index instead of failing it.
            for attempt in range(_CANDIDATE_INDEX_TRIES):
                self._n += 1
                cid = f"{self.fid}.g{self._n}"
                try:
                    wt, branch = await worktree.create_worktree(self.repo, self.base, cid, self.root)
                    break
                except worktree.BranchCheckedOutError as exc:
                    self._skipped += 1
                    if attempt + 1 == _CANDIDATE_INDEX_TRIES:
                        raise
                    log.warning("[project_board] %s: skipping candidate index — %s", cid, exc)
        self.candidates.append((wt, branch))
        # Outside the lock: only `worktree add` must serialize; best-of-k siblings install
        # in parallel. Best-effort, like the drive's own trees.
        await self._run_setup(wt, cid)
        return wt, branch

    async def _run_setup(self, wt: str, cid: str) -> None:
        """Run `setup_cmd` in a freshly (re)created candidate worktree, best-effort: a setup
        hiccup must never sink the ladder, so a crash or a non-empty reason is logged and
        swallowed. ONE copy shared by `_new_candidate_worktree` and `_recreate_candidate_worktree`
        so the sanitized env, timeout and error handling stay identical for original AND
        recreated trees — a later change to any of them can't silently skip recreated candidates
        (round-1 review nit)."""
        self._worktree_setup_reasons.pop(wt, None)
        if not self.setup_cmd:
            note = worktree.missing_js_dependencies(wt)
            if note:
                log.warning("[project_board] %s: %s", cid, note)
            return
        try:
            reason = await worktree.prepare_worktree(
                wt,
                self.setup_cmd,
                env=config.sanitized_env(self.env_passthrough, mode="allowlist"),
                timeout=self.setup_timeout,
            )
        except Exception as exc:  # noqa: BLE001 — a setup hiccup must never sink the ladder
            reason = f"setup_cmd could not run: {exc}"
        self._worktree_setup_reasons[wt] = reason
        if reason:
            log.warning("[project_board] %s: worktree setup failed, proceeding without it — %s", cid, reason)

    def _compose_feedback(self, feedback: str | None) -> str | None:
        """Fold this tier's accumulated sibling failures (#146) below the ladder's
        own retry ``feedback``. Kept as ONE feedback string so ``_augment_prompt``
        stays the single place that shapes the failure section of the prompt. The
        two blocks are clearly separated so the coder can tell the ladder's own
        prior-attempt failure apart from other candidates' failures at this tier."""
        if not self._completed_failures:
            return feedback
        prior = (
            "## Prior candidate failures at this tier (sibling best-of-k attempts)\n"
            "Earlier candidates solving THIS SAME task already failed verify with the "
            "errors below — a different attempt from yours, not your own prior try. "
            "Do not repeat their mistakes:\n\n" + "\n\n".join(self._completed_failures)
        )
        own = (feedback or "").strip()
        return f"{own}\n\n{prior}" if own else prior

    async def generate(self, task: str, *, feedback: str | None = None) -> str:
        wt, branch = await self._new_candidate_worktree()
        gen = self._n
        self._gen_by_wt[wt] = gen
        if self._refusals:
            self._cross_checked.add(wt)  # this prompt carries a sibling's refusal to check
        reply = await self._dispatch_candidate(wt, branch, _augment_prompt(task, self._compose_feedback(feedback)), gen)
        if (reply or "").strip():
            self._replies[wt] = reply
        return wt

    async def _dispatch_once(self, wt: str, prompt: str, gen: int) -> str:
        """One tapped ACP dispatch into ``wt`` (#84), serialized on ``_session_sem`` when
        ``max_concurrent_sessions`` is set — worktree creation already happened and is
        unaffected (it serializes independently on ``_wt_lock``). Degrades to the untapped
        ``worktree.dispatch_coder`` only when the tap can't wire, exactly as before."""
        prompt = worktree.append_worktree_environment(
            prompt,
            worktree.worktree_environment(
                wt,
                setup_cmd=self.setup_cmd,
                reason=self._worktree_setup_reasons.get(wt, ""),
            ),
        )
        if self._session_sem is not None:
            async with self._session_sem:
                return await dispatch_coder_tapped(
                    self.coder,
                    wt,
                    prompt,
                    fid=self.progress_fid,
                    gen=gen,
                    tier=self.progress_tier,
                    timeout=self.dispatch_timeout,
                    env_passthrough=self.env_passthrough,
                )
        return await dispatch_coder_tapped(
            self.coder,
            wt,
            prompt,
            fid=self.progress_fid,
            gen=gen,
            tier=self.progress_tier,
            timeout=self.dispatch_timeout,
            env_passthrough=self.env_passthrough,
        )

    async def _dispatch_candidate(self, wt: str, branch: str, prompt: str, gen: int) -> str:
        """Dispatch the coder into this candidate's worktree, surviving a tree that went
        MISSING between create and dispatch (bd-gzl4).

        When the dispatch raises a ``WorktreeError`` that names a missing workdir
        (``_is_worktree_missing`` — the exact ``coder dispatch failed: workdir does not
        exist: …`` seen on bd-gzl4), recreate the tree ONCE at the same index and retry. If
        it STILL can't dispatch, fail ONLY this candidate: record it in ``_infra_failed``
        (``verify()`` fails it without running tests) and return no reply. The vanished tree
        never propagates out of ``solve()`` to reap the completed siblings or escalate a tier.

        Scoped narrowly on purpose. Every OTHER dispatch failure — a ``CoderTimeout`` (the
        tree exists; the coder ran long), a provider rate-limit/outage, any non-worktree
        error — propagates UNCHANGED, so the drive's timeout breaker, provider rotation, and
        capability classification keep working exactly as before. Detection is by the error
        MESSAGE, not ``tree_exists``: a timed-out coder's tree is still on disk, so an
        on-disk probe would both misread a timeout and need every mocked tier to stub it."""
        recreated = False
        while True:
            try:
                return await self._dispatch_once(wt, prompt, gen)
            except worktree.CoderTimeout:
                raise  # a real attempt that ran long — the tree exists; never a missing-tree miss
            except worktree.WorktreeError as exc:
                if not _is_worktree_missing(exc):
                    raise  # a provider/rate-limit/other dispatch failure — propagate as before
                if not recreated:
                    recreated = True
                    log.warning(
                        "[project_board] %s candidate %s worktree missing at dispatch — "
                        "recreating once and retrying (bd-gzl4): %s",
                        self.fid,
                        os.path.basename(wt),
                        exc,
                    )
                    try:
                        await self._recreate_candidate_worktree(wt, branch)
                    except Exception as rexc:  # noqa: BLE001 — a failed recreate is still ONE candidate's infra miss
                        # The one-time recreate ITSELF failed. `create_worktree` can raise
                        # BranchCheckedOutError (#475), StrandedWorkError (#405) or a bare
                        # WorktreeError("worktree add failed: …") (worktree.py), and a setup
                        # crash would surface here too. That is STILL an infrastructure failure
                        # of ONE candidate, never a verdict on anyone's code — it must NOT escape
                        # generate()/solve(), or dispatch()'s `except Exception` reaps EVERY
                        # finished sibling (including would-pass ones) and escalates the tier:
                        # the exact bd-gzl4 regression this guard exists to stop. So we treat a
                        # failed recreate identically to a still-missing tree — fail only THIS
                        # candidate (verify() short-circuits it) and return no reply.
                        self._infra_failed[wt] = f"worktree missing and could not be recreated: {rexc}"
                        log.warning(
                            "[project_board] %s candidate %s worktree missing AND the one-time recreate "
                            "failed — failing THIS candidate only; its siblings are untouched and the tier "
                            "does not escalate (bd-gzl4): %s",
                            self.fid,
                            os.path.basename(wt),
                            rexc,
                        )
                        return ""
                    continue
                # Already spent the one recreate and the tree is still unusable: this is an
                # infrastructure failure of ONE candidate, not a verdict on anyone's code.
                self._infra_failed[wt] = str(exc)
                log.warning(
                    "[project_board] %s candidate %s could not be dispatched (worktree missing after one "
                    "recreate) — failing THIS candidate only; its siblings are untouched and the tier does "
                    "not escalate (bd-gzl4): %s",
                    self.fid,
                    os.path.basename(wt),
                    exc,
                )
                return ""

    async def _recreate_candidate_worktree(self, wt: str, branch: str) -> None:
        """Recreate a candidate's worktree at the SAME index after it went missing (bd-gzl4).
        ``create_worktree`` is idempotent for this index — it recreates the tree and branch
        off base, returning the same ``feat-<fid>.g<n>`` path — so the candidate's identity
        in ``candidates``/``_gen_by_wt``/``_replies`` is unchanged. Serialized on ``_wt_lock``
        like the original create: concurrent ``git worktree add`` against one repo corrupts
        its admin dir (#225). Best-effort setup, matching ``_new_candidate_worktree``."""
        cid = branch[len("feat/") :] if branch.startswith("feat/") else os.path.basename(wt)
        async with self._wt_lock:
            await worktree.create_worktree(self.repo, self.base, cid, self.root)
        await self._run_setup(wt, cid)

    async def generate_fusion(self, task: str, *, feedback: str | None = None) -> str:
        """Rung 4 (ADR 0064 P3): fusion can't tool-call, so instead of dispatching an
        ACP session into the worktree, get a plain completion and write its files into
        one. Same candidate bookkeeping (``candidates``/``_wt_lock``) as ``generate``,
        so promote/reap treats a fusion winner identically to an ACP one."""
        if self._fusion_dispatch is not None:
            openai_dispatch = self._fusion_dispatch
        else:
            from plugins.delegates.adapters import ADAPTERS

            openai_dispatch = ADAPTERS["openai"].dispatch

        prompt = _fusion_prompt(
            task,
            feedback=feedback,
            repo=self.repo,
            files_to_modify=self.files_to_modify,
            max_file_chars=self.fusion_max_file_chars,
        )
        reply = await openai_dispatch(self.fusion_delegate, prompt, timeout=self.dispatch_timeout)
        files = _parse_fusion_files(reply)
        wt, _branch = await self._new_candidate_worktree()
        self._gen_by_wt[wt] = self._n
        # Fusion can't tool-call (a plain completion, not an ACP session), so there's
        # no live tool/thought stream — still register the gen (#84) with a synthetic
        # marker so the drawer shows a fusion candidate and its verify outcome.
        progress_begin(self.progress_fid, self._n, self.progress_tier)
        progress_tool(
            self.progress_fid, self._n, {"phase": "start", "id": "fusion", "name": "fusion completion", "kind": "edit"}
        )
        # The whole fallible body rides one try/finally so the gen closes on EVERY
        # exit path — the same totality dispatch_coder_tapped guarantees (panel round 2).
        _fusion_ok = False
        try:
            wt_root = Path(wt).resolve()
            written = 0
            for rel, content in files.items():
                # `rel` comes from a model completion — an absolute path or a `../` climb
                # would otherwise write outside the worktree (Path.__truediv__ with an
                # absolute right-hand side even discards the left side entirely). Resolve
                # and require containment; skip (don't crash the candidate) on a miss.
                dest = (wt_root / rel).resolve()
                if wt_root not in dest.parents and dest != wt_root:
                    log.warning(
                        "[project_board] %s fusion tried to write outside its worktree: %r — skipped", self.fid, rel
                    )
                    continue
                # Fusion has no tool access — it can only ever act on the files we showed
                # it. A path outside the feature's declared set means it hallucinated a
                # file (or the parser mis-split the reply); writing it would silently
                # touch unrelated code with no test coverage backing the change.
                if self.files_to_modify and rel not in self.files_to_modify:
                    log.warning(
                        "[project_board] %s fusion tried to write an undeclared path: %r — skipped", self.fid, rel
                    )
                    continue
                # Fusion returns whole-file replacements with no diff to sanity-check.
                # A reply that's drastically smaller than the file it claims to replace
                # is far more likely a truncated completion (see FUSION_MAX_FILE_CHARS_DEFAULT
                # and the delegate's own max_tokens ceiling) than an intentional big
                # deletion — refuse it rather than risk silent data loss.
                if dest.exists():
                    try:
                        original_size = dest.stat().st_size
                    except OSError:
                        original_size = 0
                    if (
                        original_size > _SHRINK_GUARD_MIN_ORIGINAL_CHARS
                        and len(content) < original_size * _SHRINK_GUARD_RATIO
                    ):
                        log.warning(
                            "[project_board] %s fusion's rewrite of %r (%d chars) is suspiciously smaller than "
                            "the original (%d chars) — refusing, likely truncated",
                            self.fid,
                            rel,
                            len(content),
                            original_size,
                        )
                        continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content)
                written += 1
            if not written:
                log.warning(
                    "[project_board] %s fusion reply parsed to 0 writable files — candidate is unchanged base", self.fid
                )
            _fusion_ok = True
            return wt
        finally:
            # The tool card must CLOSE on failure too — otherwise the drawer shows a
            # perpetually-running "fusion completion" on a gen that is already done
            # (panel round 3). Status derives from whether the body completed.
            progress_tool(
                self.progress_fid,
                self._n,
                {
                    "phase": "end",
                    "id": "fusion",
                    "name": "fusion completion",
                    "status": "completed" if _fusion_ok else "failed",
                },
            )
            progress_end(self.progress_fid, self._n)

    async def verify(self, candidate_wt: str):
        # bd-gzl4: a candidate whose worktree went missing and could not be recreated was
        # never dispatched — there is nothing to judge. FAIL it without running the oracle
        # (its tree is empty/fresh and could otherwise PASS off base and be promoted as a
        # non-solution), record the FAIL verdict so salvage (#538) never keeps it, surface
        # it to the live monitor and agent.log, and return BEFORE the circuit breakers /
        # sibling feedback below — those are about code/oracle, never an infra miss.
        infra_reason = self._infra_failed.get(candidate_wt)
        if infra_reason is not None:
            output = f"candidate not dispatched: {infra_reason}"
            verdict = self.verdict_cls(passed=False, total=0, failed=0, output=output)
            self._verdict_by_wt[candidate_wt] = _VERDICT_FAIL
            gen = self._gen_by_wt.get(candidate_wt)
            if gen is not None and self.progress_fid:
                progress_verify(
                    self.progress_fid,
                    gen,
                    test_cmd="(not dispatched — worktree missing)",
                    output=output,
                    passed=False,
                )
            log.warning(
                "[project_board] %s candidate %s FAILED verify — not dispatched (%s)",
                self.fid,
                f"g{gen}" if gen is not None else os.path.basename(candidate_wt),
                infra_reason,
            )
            return verdict
        verdict = await self._run_acceptance_tests(candidate_wt)
        # #538: classify THIS candidate's outcome before any breaker raise below, so an
        # oracle-timeout salvage keeps the possibly-green TIMED-OUT build, not a sibling
        # that FAILED outright. Recorded even for the candidate that trips the timeout
        # breaker — `_run_acceptance_tests` has already returned its (timed-out) verdict.
        _out = getattr(verdict, "output", "") or ""
        if bool(getattr(verdict, "passed", False)):
            self._verdict_by_wt[candidate_wt] = _VERDICT_PASS
        elif _out.startswith(_ORACLE_TIMEOUT_PREFIX):
            self._verdict_by_wt[candidate_wt] = _VERDICT_TIMEOUT
        else:
            self._verdict_by_wt[candidate_wt] = _VERDICT_FAIL
        # Record the per-gen verify outcome (#84) for the live monitor — which test
        # command ran + a tail of its output — keyed by the candidate's worktree →
        # its gen. Best-effort; a no-op off a live board run (progress_fid None).
        gen = self._gen_by_wt.get(candidate_wt)
        if gen is not None and self.progress_fid:
            progress_verify(
                self.progress_fid,
                gen,
                test_cmd=self._oracle_by_wt.get(candidate_wt, self.test_cmd),
                output=getattr(verdict, "output", "") or "",
                passed=bool(getattr(verdict, "passed", False)),
            )
        # #146: a candidate that FAILED verify feeds its output forward to the sibling
        # best-of-k candidates still to run at this tier (see `_completed_failures`).
        # Independent of progress_fid — this is the solve feedback path, not the live
        # monitor. Tail-capped at 1500 chars, matching progress_verify's own cap.
        if not bool(getattr(verdict, "passed", False)):
            output = getattr(verdict, "output", "") or ""
            tail = output[-1500:]
            label = f"candidate {gen}" if gen is not None else "a prior candidate"
            ran = self._oracle_by_wt.get(candidate_wt, self.test_cmd)
            refusal = _candidate_refusal(self._replies.get(candidate_wt, ""))
            if refusal:
                # A refusal means "I changed nothing because the spec can't be built". A
                # candidate that left a diff and then failed its tests failed like any other,
                # whatever its reply says — keep its real output (#721 review). An unreadable
                # tree (None) is not proof of "no diff" either.
                changed = await worktree.changed_paths(candidate_wt, self.base)
                if changed != []:
                    refusal = ""
            if refusal:
                # A deliberate stop is a CLAIM about the spec, not a test failure: pass the
                # reasoning on (the verify tail would only say "no changes") and ask the
                # sibling to test it before agreeing.
                self._refusals[candidate_wt] = refusal
                self._completed_failures.append(
                    f"### {label} stopped and declared the task unbuildable as written:\n{refusal}\n"
                    "Treat this as a claim to check, not a fact — sibling refusals like it have "
                    "usually been wrong. Look for an existing API or code path that makes the task "
                    "buildable and build it. Only if you confirm the claim, end with your own "
                    "`BLOCKED-ON-SPEC:` line saying what you checked."
                )
            else:
                self._completed_failures.append(f"### {label} failed `{ran}`:\n{tail}".rstrip())
            # bd-gzl4: surface WHY a candidate failed verify where an operator reading
            # agent.log can see it — the prompt-feedback accumulator above and the live
            # monitor (progress_verify) were the only other records, neither of which
            # reaches agent.log. A short tail, so the log stays readable across k candidates.
            log.warning(
                "[project_board] %s %s FAILED verify (`%s`):\n%s",
                self.fid,
                f"g{gen}" if gen is not None else os.path.basename(candidate_wt),
                ran,
                output.strip()[-_VERIFY_LOG_TAIL_CHARS:],
            )
            # #459: the same breaker for an oracle that TIMES OUT. The #146 signature
            # below never matches a timeout (there is no assertion), so a gate slower than
            # `coder_solve_test_timeout_s` used to fail every candidate the same way until
            # the whole budget was spent. Then it was blocked as `transient`, and the sweep
            # unblocked it to spend the budget again. `OracleTimeout` stops the ladder, and
            # the loop blocks the card for a human without climbing a tier.
            #
            # It counts ROUNDS, not candidates (#467 review). Best-of-k verifies its k
            # candidates concurrently, so k copies of a heavy gate compete for the machine and
            # can all time out where one alone would finish. Timeouts whose runs overlapped
            # count as ONE, so the breaker needs the oracle to time out again in a later,
            # separate run (a rung with fewer concurrent candidates) before it blocks the card.
            if output.startswith(_ORACLE_TIMEOUT_PREFIX):
                start, end = self._verify_span.get(candidate_wt, (0.0, 0.0))
                last_end = self._timeout_round_end.get(ran)
                if last_end is None or start >= last_end:
                    self._timeouts[ran] = self._timeouts.get(ran, 0) + 1
                self._timeout_round_end[ran] = max(end, last_end or 0.0)
                n = self._timeouts[ran]
                if n >= self.TIMEOUT_BREAKER_THRESHOLD:
                    raise OracleTimeout(
                        f"acceptance oracle cannot finish: it ran out the "
                        f"{self.test_timeout:.0f}s coder_solve_test_timeout_s on `{ran}` in {n} separate rounds "
                        "of candidates — an oracle/spec "
                        "problem, not the code. Set a faster coder_solve_test_cmd, map the changed paths "
                        "in coder_solve_test_paths, or raise coder_solve_test_timeout_s, then unblock the card.",
                        test_cmd=ran,
                        timeout=self.test_timeout,
                    )
            # #146 circuit breaker: when K candidates fail on the IDENTICAL assertion
            # signature, the spec is unsatisfiable — not a model-capability failure — so
            # continuing to search only re-fails the same way and burns the budget. At
            # the threshold, raise SolveExhausted early, naming the repeated assertion:
            # solve() has no try/except around verify(), so this propagates straight out
            # to dispatch()'s handler (which reaps every candidate and re-raises), and
            # the loop treats SolveExhausted as a capability failure and blocks the
            # feature with the message quoted — the right call for a spec smell.
            sig = _failure_signature(output)
            if sig is not None:
                count = self._failure_signatures[sig] = self._failure_signatures.get(sig, 0) + 1
                if count >= self.CIRCUIT_BREAKER_THRESHOLD:
                    raise SolveExhausted(
                        f"circuit breaker tripped: {count} candidates failed on the IDENTICAL "
                        f"assertion — a spec problem, not model capability. Repeated failure: {sig}"
                    )
        return verdict

    async def _oracle_for(self, candidate_wt: str) -> tuple[str, str]:
        """The command this candidate is judged by, and a note on how it was picked
        (#459). Changed files select mapped commands and fill ``{changed_tests}``
        arguments (#729). Several commands run in sequence; ``""`` means all skipped."""
        if not self.test_paths and "{changed_tests}" not in self.test_cmd:
            return self.test_cmd, ""
        changed = await worktree.changed_paths(candidate_wt, self.base)
        cmds, note = select_oracle(self.test_paths, changed, self.test_cmd)
        filled = []
        for cmd in cmds:
            command = fill_changed_tests(cmd, changed, lambda path: os.path.isfile(os.path.join(candidate_wt, path)))
            if command is None:
                why = "changed files unknown" if changed is None else "no changed test files"
                note += f"; {why} → test run skipped"
            else:
                filled.append(command)
        return (compose_oracle(filled) if filled else ""), note

    @property
    def format_stage_enabled(self) -> bool:
        return bool(self.format_check_cmd and self.format_fix_cmd and self.format_repair_attempts > 0)

    def _record_stages(self, candidate_wt: str, trail: str) -> None:
        self._stages_by_wt[candidate_wt] = trail
        gen = self._gen_by_wt.get(candidate_wt)
        if gen is not None and self.progress_fid:
            progress_verify_stages(self.progress_fid, gen, trail)

    async def _run_stage_cmd(self, cmd: str, candidate_wt: str) -> tuple[int | None, str]:
        """Run one verify-stage command (#719) in the candidate's tree with the same
        allowlist env and ``test_timeout`` cap as the oracle. ``(None, why)`` when it timed
        out or could not launch — the caller never reads that as a pass."""
        try:
            proc = await worktree.spawn_shell(
                cmd,
                cwd=candidate_wt,
                env=config.sanitized_env(self.env_passthrough, mode="allowlist"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as exc:
            return None, f"could not launch: {exc}"
        try:
            out, _ = await worktree.communicate_or_kill(proc, timeout=self.test_timeout)
        except asyncio.TimeoutError:
            return None, f"timed out after {self.test_timeout:.0f}s"
        return proc.returncode, (out or b"").decode("utf-8", "replace").strip()

    @staticmethod
    def _snapshot(candidate_wt: str, paths: list[str]) -> dict[str, tuple[str, bytes | str] | None]:
        """The candidate's own changed files as they stand, so a rejected or nonconverging
        repair puts back exactly what the coder wrote (#719)."""
        snap: dict[str, tuple[str, bytes | str] | None] = {}
        for rel in paths:
            full = os.path.join(candidate_wt, rel)
            if os.path.islink(full):
                snap[rel] = ("link", os.readlink(full))
            elif os.path.isfile(full):
                snap[rel] = ("file", Path(full).read_bytes())
            else:
                snap[rel] = None  # the candidate deleted it
        return snap

    async def _restore(self, candidate_wt: str, snap: dict, expected: set[str]) -> None:
        """Undo a repair (#719): put the candidate's own files back from ``snap`` and revert
        any file the formatter touched OUTSIDE the candidate's change (``expected``) to the
        candidate's HEAD — or delete it when HEAD never had it."""
        after = await worktree.changed_paths(candidate_wt, self.base) or []
        for rel in after:
            if rel in expected:
                continue
            rc, _out, _err = await worktree._git(candidate_wt, "checkout", "HEAD", "--", rel)
            if rc != 0:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(candidate_wt, rel))
        for rel, entry in snap.items():
            full = os.path.join(candidate_wt, rel)
            with contextlib.suppress(OSError):
                if os.path.islink(full) or (entry is None and os.path.exists(full)):
                    os.remove(full)
                if entry is None:
                    continue
                os.makedirs(os.path.dirname(full) or candidate_wt, exist_ok=True)
                kind, data = entry
                if kind == "link":
                    os.symlink(data, full)
                else:
                    Path(full).write_bytes(data)

    def _format_failed(self, candidate_wt: str, trail: str, reason: str, check_output: str):
        """A FAILED format stage (#719) is the candidate's verdict: the stage is required
        once configured, so the behavioral tests are reported NOT RUN, never passed."""
        self._oracle_by_wt[candidate_wt] = self.format_check_cmd
        self._record_stages(candidate_wt, f"{trail} → behavioral tests not run")
        log.warning(
            "[project_board] %s %s: format stage failed — %s",
            self.fid,
            os.path.basename(candidate_wt),
            reason,
        )
        # The summary goes LAST (and the check output is bounded before it): every consumer
        # keeps a tail — 4000 chars here, 1500 for the live monitor and sibling feedback — so
        # a long check listing must never push "tests not run" out of what gets reported.
        summary = f"format stage failed: {reason}\nbehavioral tests: not run (the required format stage failed first)"
        output = f"--- `{self.format_check_cmd}` ---\n{(check_output or '')[-1000:]}\n{summary}"
        return self.verdict_cls(
            passed=False,
            total=1,
            failed=1,
            failing=[f"{self.format_check_cmd!r} (format stage)"],
            output=output[-4000:],
        )

    async def _format_stage(self, candidate_wt: str):
        """The explicit format stage (#719). Returns ``None`` when the full oracle should run
        next (the check passed, a bounded same-worktree repair made it pass, or the stage
        could not classify the candidate), else the FAILED verdict.

        bd-j5qr2: a gate chaining ``ruff check && ruff format --check && pytest`` failed g1 on
        formatting alone, pytest never ran, and solve() spent g2 and g3 (40+ minutes) on fresh
        implementations. Here a format-only failure is repaired IN PLACE by the operator's own
        trusted formatter and never spends a generation. The stage is classified by which
        configured command failed — never by parsing the oracle's shell string or output.
        Guards, each leaving the candidate exactly as the coder wrote it:

        * the formatter may only touch files the candidate already changed — anything else is
          reverted and the stage fails;
        * a formatter that errors, times out, or doesn't converge in ``format_repair_attempts``
          runs fails the stage;
        * a missing formatter/check tool is an infrastructure fault (``OracleMissingCommand``),
          like a missing oracle (#542): the candidate is kept, no generation is spent."""
        wt, name = candidate_wt, os.path.basename(candidate_wt)
        check, fix = self.format_check_cmd, self.format_fix_cmd
        rc, out = await self._run_stage_cmd(check, wt)
        if rc is None:
            # Unclassified — not a pass: the oracle still has to judge it in full.
            self._record_stages(wt, f"format check {out} → not classified → full verification ran")
            return None
        if _oracle_command_missing(rc, out):
            raise OracleMissingCommand(test_cmd=check, returncode=rc, output=out, candidate_wt=wt)
        if rc == 0:
            self._record_stages(wt, "format check passed → full verification ran")
            return None
        before = await worktree.changed_paths(wt, self.base)
        if before is None:
            # Can't fence the formatter to the candidate's files, so don't run it at all.
            return self._format_failed(
                wt, "format check failed", "git could not list the candidate's changes, so no repair was tried", out
            )
        expected = set(before)
        snap = self._snapshot(wt, before)
        trail = "format check failed"
        for attempt in range(1, self.format_repair_attempts + 1):
            self.format_repairs += 1
            trail = f"format check failed → repairing with `{fix}` (attempt {attempt}/{self.format_repair_attempts})"
            self._record_stages(wt, trail)
            log.info("[project_board] %s %s: format-only failure — %s", self.fid, name, trail)
            frc, fout = await self._run_stage_cmd(fix, wt)
            if frc is not None and _oracle_command_missing(frc, fout):
                await self._restore(wt, snap, expected)
                raise OracleMissingCommand(test_cmd=fix, returncode=frc, output=fout, candidate_wt=wt)
            if frc != 0:
                await self._restore(wt, snap, expected)
                why = fout if frc is None else f"exited {frc}"
                return self._format_failed(
                    wt, f"{trail} → formatter {why}", f"formatter `{fix}` {why}; candidate restored\n{fout}", out
                )
            after = await worktree.changed_paths(wt, self.base)
            unexpected = sorted(set(after) - expected) if after is not None else None
            if unexpected is None or unexpected:
                await self._restore(wt, snap, expected)
                touched = "files git could not list" if unexpected is None else ", ".join(unexpected[:10])
                return self._format_failed(
                    wt,
                    f"{trail} → rejected",
                    f"formatter `{fix}` changed files outside the candidate's change ({touched}); "
                    "repair reverted, candidate restored",
                    out,
                )
            rc, out = await self._run_stage_cmd(check, wt)
            if rc == 0:
                self._record_stages(wt, f"{trail} → format check passed → full verification ran")
                log.info("[project_board] %s %s: format repaired in place; running full verification", self.fid, name)
                return None
            if rc is not None and _oracle_command_missing(rc, out):
                await self._restore(wt, snap, expected)
                raise OracleMissingCommand(test_cmd=check, returncode=rc, output=out, candidate_wt=wt)
        await self._restore(wt, snap, expected)
        return self._format_failed(
            wt,
            f"{trail} → still failing",
            f"format check still fails after {self.format_repair_attempts} repair attempt(s) with `{fix}` "
            "(not converging); candidate restored",
            out,
        )

    async def _run_acceptance_tests(self, candidate_wt: str):
        Verdict = self.verdict_cls
        cmd, note = await self._oracle_for(candidate_wt)
        if note:
            log.info("[project_board] %s oracle for %s: %s", self.fid, os.path.basename(candidate_wt), note)
        if not cmd:
            # Explicit skip entries and empty changed-test selections both pass loudly.
            reason = (
                note if "test run skipped" in note else "every changed file is mapped to skip in coder_solve_test_paths"
            )
            self._oracle_by_wt[candidate_wt] = (
                f"(no oracle: {note})"
                if "test run skipped" in note
                else "(no oracle: every changed file is mapped to skip)"
            )
            log.warning(
                "[project_board] %s: candidate %s PASSED WITHOUT TESTS — %s (%s)",
                self.fid,
                os.path.basename(candidate_wt),
                reason,
                note,
            )
            return Verdict(
                passed=True,
                total=0,
                failed=0,
                output=f"passed without tests: {reason} — {note}",
            )
        self._oracle_by_wt[candidate_wt] = cmd
        if self.format_stage_enabled:
            failed = await self._format_stage(candidate_wt)  # #719
            if failed is not None:
                return failed
        started = time.monotonic()
        try:
            proc = await worktree.spawn_shell(
                cmd,
                cwd=candidate_wt,
                # #86: with NO env= the child inherits os.environ verbatim (the host's
                # PROTOAGENT_*/A2A_*/AGENT_NAME), which burned 15 solve gens on an
                # unwinnable test. F8b: this child runs a repo-defined command over
                # coder-written code — exactly the posture of the loop's own gate/
                # format/preflight children (F8a) — so it gets the narrow allowlist
                # baseline plus ``env_passthrough``, not os.environ minus the host block.
                env=config.sanitized_env(self.env_passthrough, mode="allowlist"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as exc:
            return Verdict(passed=False, total=1, failed=1, output=f"could not launch acceptance tests: {exc}")
        try:
            # The whole tree dies on a timeout (#423). This used to kill only the shell and
            # then `await proc.wait()` — which on Python >= 3.11 waits for the orphaned
            # test runner to close its pipe, so a hung `pnpm install` froze the drive.
            out, _ = await worktree.communicate_or_kill(proc, timeout=self.test_timeout)
            self._verify_span[candidate_wt] = (started, time.monotonic())
        except asyncio.TimeoutError:
            self._verify_span[candidate_wt] = (started, time.monotonic())
            # Unlike the pre-PR local gate (which fails OPEN on a timeout — a broken
            # gate must never block otherwise-good work), THIS is the ladder's own
            # search oracle: a candidate we couldn't confirm passed must never be
            # silently treated as passing, or we'd be faking grounding.
            return Verdict(
                passed=False,
                total=1,
                failed=1,
                output=f"{_ORACLE_TIMEOUT_PREFIX} {self.test_timeout:.0f}s",
            )
        text = (out or b"").decode("utf-8", "replace").strip()
        ok = proc.returncode == 0
        # Classify each path-scoped oracle independently, including successful ones:
        # a recovered diagnostic in a passing component must not inherit another's
        # failure status, and later output must not hide a wrapped missing command.
        results = cmd.results(text) if isinstance(cmd, _ComposedOracle) else [(cmd, proc.returncode, text)]
        for component, returncode, output in results:
            if _oracle_command_missing(returncode, output):
                raise OracleMissingCommand(
                    test_cmd=component, returncode=returncode, output=output, candidate_wt=candidate_wt
                )
        if isinstance(cmd, _ComposedOracle):
            text = re.sub(rf"(?m)^{cmd.marker}:\d+:(?:start|exit:\d+)\n?", "", text).strip()
        return Verdict(
            passed=ok,
            total=1,
            failed=0 if ok else 1,
            failing=[] if ok else [f"{cmd!r} (exit {proc.returncode})"],
            output=text[-4000:],
        )


RecordGens = Callable[[int], None]
# The verify-boundary salvage record (#91): called with (branch, sha, worktree) once a
# candidate has PASSED its acceptance tests and been promoted — the loop persists it on
# the bead (store.record_verified_candidate) so a crash between here and open_pr can
# resume the verified build instead of rebuilding fresh.
RecordVerified = Callable[[str, str, str], None]


def _record_gens_best_effort(record_gens: RecordGens, fid: str, n: int) -> None:
    """Call ``record_gens(n)`` and swallow any exception it raises.

    ``store.record_gens_spent`` documents itself as fire-and-forget ("a br hiccup
    here must never fail the build the way a missing PR would") — a transient `br`
    failure (lock contention, a flaky CLI invocation, a race with a concurrent
    label write) must never propagate out of ``dispatch()``. Left unguarded, it
    would surface as an unrelated ``BoardError`` past every capability-failure
    handler in the caller's loop, discarding an already-verified (or already-
    reaped) candidate purely because of a bookkeeping label write."""
    try:
        record_gens(n)
    except Exception:  # noqa: BLE001 — fire-and-forget cost accounting, never fails the build
        log.warning("[project_board] %s record_gens(%d) failed (ignored — fire-and-forget)", fid, n, exc_info=True)


async def dispatch(
    *,
    task: str,
    coder,
    repo: str,
    base: str,
    root: str,
    fid: str,
    dispatch_timeout: float | None,
    test_cmd: str,
    test_timeout: float,
    budget: int,
    k: int,
    tree_depth: int,
    test_paths: list[tuple[str, str]] | None = None,
    record_gens: RecordGens | None = None,
    fusion_delegate=None,
    fusion_k: int = 2,
    files_to_modify: list[str] | None = None,
    fusion_max_file_chars: int = FUSION_MAX_FILE_CHARS_DEFAULT,
    env_passthrough: Iterable[str] = (),
    tier: str = "",
    record_verified: RecordVerified | None = None,
    commit_message: str = "",
    title: str = "",
    max_concurrent_sessions: int = 0,
    setup_cmd: str = "",
    setup_timeout: float = 600.0,
    format_check_cmd: str = "",
    format_fix_cmd: str = "",
    format_repair_attempts: int = FORMAT_REPAIR_ATTEMPTS_DEFAULT,
    _solve=None,
    _budget_cls=None,
    _verdict_cls=None,
    _fusion_dispatch=None,
) -> tuple[str, str, str]:
    """Run the execution-grounded ladder for one feature build.

    Returns ``(worktree, branch, result_text)`` on a passing candidate — the SAME
    3-tuple shape ``_dispatch_max_mode`` returns, so the caller's downstream drive
    (fixups, local gate, ``open_pr``) is unchanged. ``result_text`` is the WINNING
    candidate's own reply (its clean PR summary) when the ladder reached it via an
    ACP rung; only a fusion win (no natural-language reply, just file content) falls
    back to an internal rung/gens diagnostic string. Raises :class:`SolveExhausted`
    (a capability failure) when the budget is spent with no passing candidate, after
    reaping every candidate worktree it created.

    ``record_gens`` (if given) is called with ``result.gens_spent`` exactly once,
    win or lose — the cost accounting (ADR 0064) must survive a failed search too.
    ``record_verified`` (if given) is called once with the promoted winner's
    ``(branch, sha, worktree)`` at the verify boundary — the crash-salvage record
    (#91), persisted by the loop so a crash between here and ``open_pr`` resumes the
    verified build instead of rebuilding fresh. ``commit_message`` names the commit
    that gives the verified tree its sha (the loop passes the PR title, so the
    shipped commit message is unchanged from what ``open_pr`` would have written).
    ``title`` is the resolved branch identity supplied by the loop: the recorded
    slug when available, otherwise the feature title. It picks the promoted canonical
    branch/dir tail (via ``worktree.branch_name``), matching recovery and reaping
    through ``worktree.branch_title_for(feature)`` even after a card rename.
    Absent (candidate worktrees never slug), the canonical stays the bare
    ``feat-<id>``.
    ``_solve``/``_budget_cls``/``_verdict_cls`` are test-injection seams for
    ``solve()``/``Budget``/``Verdict``; production callers never pass them (the real
    import happens here, deferred so this module carries no hard dependency on the
    `coder` plugin).

    ``fusion_delegate`` (a resolved ``openai``-type Delegate, or ``None``) gates rung
    4 (ADR 0064 P3) — the caller resolves it (mirroring how ``coder`` itself is
    resolved), so this module never does delegate lookup. ``None`` (unconfigured) ⇒
    ``solve()`` gets ``fusion_generate=None`` and stops at tree-search, unchanged from
    before this rung existed. ``files_to_modify`` feeds fusion's prompt (it can't read
    the repo itself, unlike the ACP rungs) — the same list the feature's Ready gate
    already required.

    ``test_paths`` (#459) is the project's parsed ``coder_solve_test_paths``: when given, each
    candidate is judged by the commands its changed files pick (``select_oracle``), with
    ``test_cmd`` as the default for unmatched files. An oracle that times out on two
    candidates raises :class:`OracleTimeout` rather than spending the rest of the budget.

    ``format_check_cmd``/``format_fix_cmd``/``format_repair_attempts`` (#719) are the
    project's ``coder_solve_format_*`` settings: an explicit format stage run before the
    oracle, whose format-only failure is repaired in the candidate's own worktree by the
    trusted formatter (bounded, never a generation) before the FULL oracle runs. Either
    command blank ⇒ no stage. ``adapter.format_repairs`` counts the repair runs.

    ``env_passthrough`` (#86) is the loop's env whitelist, threaded through to the
    adapter so the acceptance-test (verify) subprocess strips the same host
    identity/credential block (``PROTOAGENT_*``/``A2A_*``/``AGENT_NAME``) the gate and
    preflight already strip — with no ``env=`` the verify child would inherit the host's
    whole environment and could pass/fail on the HOST's identity, not the candidate's.

    **Concurrency note.** ``max_concurrent`` is feature-level: up to that many drives run
    simultaneously, each invoking ``dispatch()`` once. Within a single drive the
    best-of-k rung of ``solve()`` dispatches ``k`` ACP sessions concurrently
    (``asyncio.gather``), so peak ACP processes = ``max_concurrent × coder_solve_k``.
    ``max_concurrent_sessions`` (default 0 = unlimited within the k budget) caps the
    concurrent ACP dispatches within THIS call — set to 1 to run k candidates
    serially when the host cannot sustain that many parallel processes.

    **``solve()`` itself can raise.** The ladder (`coder`'s own ``solve.py``) has no
    try/except around ``generate``/``verify`` — it assumes a candidate attempt never
    errors, only that it might fail its tests. A REAL dispatch can still raise
    (``CoderTimeout`` on one best-of-k candidate, a worktree op erroring) and that
    propagates straight out of ``solve()`` uncaught. Every worktree ``generate()``
    already created for THIS run is tracked in ``adapter.candidates`` (appended right
    after ``create_worktree`` returns, before the dispatch that might fail) but would
    otherwise leak forever: it's untracked in the loop's ``_inflight`` map until this
    function returns, and invisible to the health sweep (a `.gN` candidate id isn't a
    real board feature, so the sweep's own ``get_feature`` lookup raises and the sweep
    skips it rather than reaping). So any exception here reaps every candidate seen so
    far, surfaces the attempted cost, and re-raises the ORIGINAL exception unchanged —
    the loop's existing capability-failure handling (retry/escalate/block) still
    applies to whatever it actually was."""
    if _solve is not None:
        solve, Budget, Verdict = _solve, _budget_cls, _verdict_cls
    else:
        from plugins.coder.solve import Budget, Verdict, solve

    adapter = _WorktreeSolveAdapter(
        repo=repo,
        base=base,
        root=root,
        fid=fid,
        coder=coder,
        dispatch_timeout=dispatch_timeout,
        test_cmd=test_cmd,
        test_timeout=test_timeout,
        verdict_cls=Verdict,
        test_paths=test_paths,
        fusion_delegate=fusion_delegate,
        files_to_modify=files_to_modify,
        fusion_max_file_chars=fusion_max_file_chars,
        env_passthrough=env_passthrough,
        progress_fid=fid,
        progress_tier=tier,
        max_concurrent_sessions=max_concurrent_sessions,
        setup_cmd=setup_cmd,
        setup_timeout=setup_timeout,
        format_check_cmd=format_check_cmd,
        format_fix_cmd=format_fix_cmd,
        format_repair_attempts=format_repair_attempts,
        _fusion_dispatch=_fusion_dispatch,
    )
    try:
        result = await solve(
            task,
            generate=adapter.generate,
            verify=adapter.verify,
            budget=Budget(budget),
            k=k,
            tree_depth=tree_depth,
            fusion_generate=adapter.generate_fusion if fusion_delegate is not None else None,
            fusion_k=fusion_k,
        )
    except Exception as exc:
        # #538/#542: an oracle timeout or missing command is not a verdict on the code.
        # The build the oracle never finished judging is often green (bd-b4pr: a dependency bump whose own build and
        # tests passed). So, ALONE among the exceptions here, keep ONE candidate (and its
        # branch) on disk so `feature_worktrees`/`board_salvage_feature` can find and publish
        # it, and reap only the rest. Record that tree on the exception so the drive names
        # EXACTLY it — never a stale `feat-<fid>` an earlier run left behind. Every other
        # failure (SolveExhausted, CoderTimeout, a worktree op erroring) still reaps every
        # candidate, unchanged: a capability failure never leaves an unverified tree around.
        keep: tuple[str, str] | None = None
        if isinstance(exc, OracleTimeout):
            keep = await _pick_salvage_candidate(adapter, base)
            exc.kept = keep
        elif isinstance(exc, OracleMissingCommand):
            keep = next((candidate for candidate in adapter.candidates if candidate[0] == exc.candidate_wt), None)
            exc.kept = keep
        for wt, branch in adapter.candidates:
            if keep is not None and wt == keep[0]:
                continue  # #538: the salvageable candidate stays
            await worktree.remove_worktree(repo, wt, branch)
        # The kept candidate still has its branch checked out, so `_sweep_candidate_branches`
        # (which never touches a branch a live worktree holds) leaves that branch alone while
        # reaping the reaped losers' leftover branches as before.
        await _sweep_candidate_branches(repo, fid)
        if record_gens is not None and adapter.generations:
            # `solve()` never got to return a `gens_spent` count — the attempted
            # generation count is the honest stand-in (a failed dispatch still spent
            # the gen; ADR 0064's cost accounting doesn't get to look the other way).
            # Best-effort per store.record_gens_spent's own contract ("a br hiccup
            # here must never fail the build"): the worktrees above are ALREADY
            # reaped and the original exception below is what the loop must see —
            # a transient `br` failure recording the spend must never mask it.
            _record_gens_best_effort(record_gens, fid, adapter.generations)
        reaped = len(adapter.candidates) - (1 if keep is not None else 0)
        log.warning(
            "[project_board] %s coder.solve raised mid-ladder (%d candidate(s) reaped%s): %s",
            fid,
            reaped,
            f", kept {keep[0]} for salvage" if keep is not None else "",
            exc,
        )
        raise
    if record_gens is not None:
        # Same fire-and-forget contract as above: a bookkeeping failure here must
        # never discard a candidate that ALREADY exists on disk (test-verified or
        # not) — the promote/reap logic below still has to run either way.
        _record_gens_best_effort(record_gens, fid, result.gens_spent)

    if not result.passed or not result.solution:
        for wt, branch in adapter.candidates:
            await worktree.remove_worktree(repo, wt, branch)
        await _sweep_candidate_branches(repo, fid)
        refusal = adapter.unanimous_refusal()
        if refusal:
            log.warning(
                "[project_board] %s coder.solve: every candidate refused (gens=%d/%d) — %s",
                fid,
                result.gens_spent,
                budget,
                refusal,
            )
            raise SolveRefused(
                f"coder.solve: all {result.gens_spent} generation(s) refused the spec: {refusal}",
                refusal=refusal,
            )
        detail = result.verdict.feedback() if result.verdict else ""
        log.info(
            "[project_board] %s coder.solve exhausted (rung=%s, gens=%d/%d, format repairs=%d) — no candidate passed",
            fid,
            result.rung,
            result.gens_spent,
            budget,
            adapter.format_repairs,
        )
        raise SolveExhausted(
            f"coder.solve exhausted after {result.gens_spent} generation(s) (rung={result.rung}): "
            f"{detail or result.note}"
        )

    win_wt = result.solution
    win_branch = next(b for wt, b in adapter.candidates if wt == win_wt)
    canon_wt, canon_branch = await worktree.promote_worktree(repo, win_wt, win_branch, fid, root, title=title)
    # The verify boundary's crash-salvage record (#91): the candidate PASSED its
    # acceptance tests but open_pr is still ahead (fixups + the pre-PR gate can take
    # minutes) — a crash in that window used to throw the whole verified build away.
    # Commit the verified tree so its content has a real sha, then persist
    # {branch, sha, worktree} via `record_verified` (the loop writes it on the bead)
    # so recovery can resume at promote→fixups→gate→open_pr instead of re-solving.
    # Best-effort: a bookkeeping failure must never fail a build that already passed.
    if record_verified is not None:
        try:
            await worktree.commit_worktree(canon_wt, commit_message or f"feat: {fid} (verified candidate)")
            rc, head, _err = await worktree._git(canon_wt, "rev-parse", "HEAD")
            sha = (head or "").strip()
            if rc == 0 and sha:
                record_verified(canon_branch, sha, canon_wt)
        except Exception:  # noqa: BLE001 — fire-and-forget salvage bookkeeping
            log.warning("[project_board] %s could not record the verified candidate (ignored)", fid, exc_info=True)
    for wt, branch in adapter.candidates:
        if wt != win_wt:
            await worktree.remove_worktree(repo, wt, branch)
    log.info(
        "[project_board] %s coder.solve verified by acceptance tests (rung=%s, gens=%d/%d, format repairs=%d)",
        fid,
        result.rung,
        result.gens_spent,
        budget,
        adapter.format_repairs,
    )
    # The winning candidate's own reply (its clean PR summary, per the "your FINAL
    # message becomes the PR description" contract every coder dispatch is given) is
    # the real result — `loop.py` uses this verbatim as the PR body, and `_verify_goal`
    # reads it for the NO_TEST_NEEDED escape hatch. Only fusion (a plain completion,
    # no such reply) or an unexpectedly-empty one falls back to the diagnostic string.
    result_text = (
        adapter._replies.get(win_wt) or f"[coder.solve rung={result.rung} gens={result.gens_spent}] {result.note}"
    )
    return canon_wt, canon_branch, result_text


async def _pick_salvage_candidate(adapter: "_WorktreeSolveAdapter", base: str) -> tuple[str, str] | None:
    """#538: among an oracle-timed-out run's candidate worktrees, pick the ONE to KEEP so
    ``board_salvage_feature`` can publish the (often green) build the oracle never finished
    judging. Rank by each candidate's recorded verify outcome (``adapter._verdict_by_wt``),
    NOT by generation order: a sibling that FAILED its tests outright is a real verdict on the
    code — keeping it would let the salvage publish a known-bad build — so it is EXCLUDED, and
    the timed-out (unjudged, often green) candidate the salvage exists to preserve is kept
    instead. Preference, best first: PASSED (a sibling that passed while another timed out) >
    TIMED-OUT > never-judged (verify was cancelled mid-run, or git made the outcome
    unreadable); ties break toward the LAST such candidate (generated latest, with the most
    sibling feedback behind it). A candidate must still hold work vs ``base`` to be keepable
    — salvage can publish nothing from an empty tree — and an unreadable tree counts as work
    (fails toward keeping it). Returns ``(worktree, branch)``, or ``None`` when no keepable
    candidate survives on disk, so the caller reaps everything exactly as every other failure
    does."""
    best: tuple[str, str] | None = None
    best_rank = _SALVAGE_RANK_UNVERIFIED + 1  # worse than any keepable candidate
    for wt, branch in adapter.candidates:
        if not worktree.tree_exists(wt):
            continue
        if adapter._verdict_by_wt.get(wt) == _VERDICT_FAIL:
            continue  # a definitively-failed build is a real verdict — never salvage it
        try:
            has_work = bool(await worktree.unpublished_work(wt, branch=branch, base=base))
        except Exception:  # noqa: BLE001 — an unreadable tree still counts as keepable work
            has_work = True
        if not has_work:
            continue
        rank = _SALVAGE_RANK.get(adapter._verdict_by_wt.get(wt), _SALVAGE_RANK_UNVERIFIED)
        if rank <= best_rank:  # <= so a later candidate of equal rank (the latest) wins
            best, best_rank = (wt, branch), rank
    return best


async def _sweep_candidate_branches(repo: str, fid: str) -> None:
    """After a failed ladder, drop the card's candidate branches that no worktree holds any
    more (#475) — a candidate whose ``create_worktree`` failed never reached
    ``adapter.candidates``, so the per-tree cleanup above cannot see its branch. Saved first
    if it holds anything unique (``worktree.reap_candidate_branches``). Best-effort: the
    ORIGINAL failure is what the loop must see."""
    try:
        await worktree.reap_candidate_branches(repo, fid, test_rung=False)
    except Exception:  # noqa: BLE001 — cleanup must never mask the ladder's own failure
        log.warning("[project_board] %s: sweeping leftover candidate branches failed (ignored)", fid, exc_info=True)


async def test_rung(
    *,
    rung: str,
    task: str,
    coder,
    repo: str,
    base: str,
    root: str,
    fid: str,
    dispatch_timeout: float | None,
    test_cmd: str,
    test_timeout: float,
    budget: int = 10,
    k: int = 3,
    tree_depth: int = 2,
    fusion_delegate=None,
    fusion_k: int = 2,
    files_to_modify: list[str] | None = None,
    fusion_max_file_chars: int = FUSION_MAX_FILE_CHARS_DEFAULT,
    env_passthrough: Iterable[str] = (),
    setup_cmd: str = "",
    setup_timeout: float = 600.0,
    _solve=None,
    _budget_cls=None,
    _verdict_cls=None,
    _fusion_dispatch=None,
) -> dict:
    """Operator-only diagnostic (ADR 0064): run exactly ONE named rung of
    ``coder.solve()`` against a feature's REAL acceptance tests, in a throwaway
    worktree that is ALWAYS reaped afterward — never promoted, no PR opened, no
    board state touched. For verifying a rung actually works (especially fusion,
    only otherwise reached after three cheaper rungs fail) without contriving a
    task hard enough to fail its way there.

    Deliberately separate from ``dispatch()``: that function's contract (promote
    the winner, raise ``SolveExhausted`` on exhaustion) is shaped for the board's
    real per-feature build — mixing test semantics into it would risk the real
    dispatch path. This is exposed to operators only via api.py's ``test-rung``
    route, which carries NO ``@tool`` wrapper — the board's own lead agent has no
    way to call this itself (see api.py's docstring for the same boundary the
    plugin already draws around ``/features/{id}/cancel`` etc.)."""
    if _solve is not None:
        solve, Budget, Verdict = _solve, _budget_cls, _verdict_cls
    else:
        from plugins.coder.solve import Budget, Verdict, solve

    adapter = _WorktreeSolveAdapter(
        repo=repo,
        base=base,
        root=root,
        fid=f"{fid}.test",
        coder=coder,
        dispatch_timeout=dispatch_timeout,
        test_cmd=test_cmd,
        test_timeout=test_timeout,
        verdict_cls=Verdict,
        fusion_delegate=fusion_delegate,
        files_to_modify=files_to_modify,
        fusion_max_file_chars=fusion_max_file_chars,
        env_passthrough=env_passthrough,
        setup_cmd=setup_cmd,
        setup_timeout=setup_timeout,
        _fusion_dispatch=_fusion_dispatch,
    )
    try:
        result = await solve(
            task,
            generate=adapter.generate,
            verify=adapter.verify,
            budget=Budget(budget),
            k=k,
            tree_depth=tree_depth,
            fusion_generate=adapter.generate_fusion if fusion_delegate is not None else None,
            fusion_k=fusion_k,
            force_rung=rung,
        )
    finally:
        # ALWAYS reap — pass or fail, this is a diagnostic run, never a real build.
        for wt, branch in adapter.candidates:
            await worktree.remove_worktree(repo, wt, branch)
    return {
        "rung": result.rung,
        "passed": result.passed,
        "gens_spent": result.gens_spent,
        "candidates_tried": result.candidates_tried,
        "note": result.note,
        "verdict_output": result.verdict.output if result.verdict else "",
    }
