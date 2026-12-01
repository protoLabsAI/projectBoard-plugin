"""Board lifecycle tools (#112): cancel / requeue / block / unblock.

The PM agent could create and promote work but had no verb to redirect, block, unblock,
or retire it — even though the store methods (``cancel_feature`` / ``requeue`` /
``flag_blocked`` / ``clear_blocked``) and their HTTP routes already existed. These tests
pin the four new tool wrappers: each de-quotes its free-text ``reason``, calls through to
its store method, and returns the ``{id, state}`` JSON echo (or an ``Error: …`` string on
a bad id).

The store path is exercised with the shared ``make_board`` fixture (a fake ``br``): a
recording ``_run`` captures the exact args each store method emits, and ``get_feature`` is
patched to supply the projection the method reads back — the same tool-level wiring
``test_board_updates.py`` uses.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import project_board as pb


class _RecordingBr:
    """A fake ``_run`` that records every call and returns an inert value, so the exact
    ``br`` args a store method emits can be asserted. The feature projection is supplied
    separately via a patched ``get_feature`` (these lifecycle methods don't read state out
    of ``_run``; they act, then re-read)."""

    def __init__(self):
        self.calls = []

    def __call__(self, *args, want_json=False):
        self.calls.append(args)
        return [] if want_json else ""

    def cmds(self, name):
        return [a for a in self.calls if a and a[0] == name]


def _get_tool(name, cfg=None):
    tools = {t.name: t for t in pb._board_tools(cfg or {})}
    return tools[name]


def _wire(make_board, monkeypatch, state):
    """Build a board whose ``_run`` records calls and whose ``get_feature`` returns
    ``state``, and point ``get_store`` at it so the tool wrappers call through."""
    br = _RecordingBr()
    board = make_board(br)
    monkeypatch.setattr(board, "get_feature", lambda fid: state)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)
    return board, br


# ── registration: all four verbs are exposed as agent tools ─────────────────────────


def test_lifecycle_tools_are_registered():
    names = {t.name for t in pb._board_tools({})}
    assert {
        "board_cancel_feature",
        "board_mark_done",
        "board_requeue_feature",
        "board_requeue_ci_fix",
        "board_block_feature",
        "board_unblock_feature",
        "board_hold_worktree",
        "board_release_worktree_hold",
    } <= names


# ── board_cancel_feature → store.cancel_feature ─────────────────────────────────────


def test_board_cancel_feature_tags_cancelled_and_closes_with_reason(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "cancelled"})

    out = json.loads(_get_tool("board_cancel_feature").invoke({"feature_id": "bd-1", "reason": "duplicate"}))

    # #211: the reply also says what the cancel did beyond the board edge — no PR to
    # close, no drive in flight here.
    assert out == {"id": "bd-1", "state": "cancelled", "pr_closed": False, "pr_detail": "", "drive_cancelled": False}
    (update,) = br.cmds("update")
    assert update == ("update", "bd-1", "--add-label", "cancelled", "--assignee", "")
    (close,) = br.cmds("close")
    assert close == ("close", "bd-1", "-r", "cancelled: duplicate")


def test_board_cancel_feature_without_reason_closes_bare(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "cancelled"})

    _get_tool("board_cancel_feature").invoke({"feature_id": "bd-1"})

    (close,) = br.cmds("close")
    assert close == ("close", "bd-1", "-r", "cancelled")


def test_board_cancel_feature_strips_wrapping_quotes_from_reason(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "cancelled"})

    _get_tool("board_cancel_feature").invoke({"feature_id": "bd-1", "reason": '"bad decomposition"'})

    # the wrapping quotes are peeled before the reason reaches the audit trail.
    (close,) = br.cmds("close")
    assert close == ("close", "bd-1", "-r", "cancelled: bad decomposition")


# ── board_mark_done → store.mark_done (the manual Done edge, #228) ──────────────────


def test_board_mark_done_closes_the_feature_with_a_done_reason(make_board, monkeypatch):
    """The wrapper calls through to store.mark_done: the bead is closed with an auditable
    `done: <reason>` and the projection reads `done` (get_feature returns the in-flight
    source first — what mark_done validates — then the closed projection it echoes back)."""
    br = _RecordingBr()
    board = make_board(br)
    calls = {"n": 0}

    def _gf(fid):
        calls["n"] += 1
        return {"id": fid, "board_state": "in_progress" if calls["n"] == 1 else "done", "labels": []}

    monkeypatch.setattr(board, "get_feature", _gf)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = json.loads(_get_tool("board_mark_done").invoke({"feature_id": "bd-1", "reason": "shipped off-board"}))

    assert out == {"id": "bd-1", "state": "done"}
    (close,) = br.cmds("close")
    assert close == ("close", "bd-1", "-r", "done: shipped off-board")


def test_board_mark_done_strips_wrapping_quotes_from_reason(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "in_review", "labels": []})

    _get_tool("board_mark_done").invoke({"feature_id": "bd-1", "reason": '"shipped off-board"'})

    # the wrapping quotes are peeled before the reason reaches the audit trail.
    (close,) = br.cmds("close")
    assert close == ("close", "bd-1", "-r", "done: shipped off-board")


# ── board_requeue_feature → store.requeue ───────────────────────────────────────────


def test_board_requeue_feature_returns_to_ready_and_drops_in_review(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "ready"})

    out = json.loads(_get_tool("board_requeue_feature").invoke({"feature_id": "bd-1"}))

    assert out == {"id": "bd-1", "state": "ready"}
    (update,) = br.cmds("update")
    # back to ready + in-review dropped + assignee cleared, so the puller can re-claim it.
    assert update == (
        "update",
        "bd-1",
        "--status",
        "open",
        "--assignee",
        "",
        "--add-label",
        "ready",
        "--remove-label",
        "in-review",
    )


def test_board_requeue_feature_bare_path_carries_no_findings(make_board, monkeypatch):
    """The empty-findings path stays a PLAIN re-dispatch: no review-bounce comment, and
    nothing queued for the loop's next dispatch prompt — only the requeue update fires
    (the coder re-runs against the ORIGINAL prompt). Asserts the EFFECT, not just the
    return: the feedback bridge must be untouched so a bare retry can't masquerade as a
    fix round."""
    import project_board.loop as loop_mod

    loop_mod._PENDING_FEEDBACK.clear()  # isolate the cross-instance bridge (test_api convention)
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "ready"})

    out = json.loads(_get_tool("board_requeue_feature").invoke({"feature_id": "bd-1"}))

    assert out == {"id": "bd-1", "state": "ready"}
    assert loop_mod._PENDING_FEEDBACK == {}  # nothing queued on the bare path
    assert br.cmds("comments") == []  # no review-bounce comment recorded
    (update,) = br.cmds("update")  # only the requeue write fired
    assert update[:2] == ("update", "bd-1")


def test_board_requeue_feature_with_findings_carries_them_to_next_dispatch(make_board, monkeypatch):
    """WITH findings the tool runs the fix round — mirrors POST /features/{fid}/review:
    record_review_bounce → queue_review_feedback → requeue. Asserts the EFFECT that the
    review flagged as missing before: the findings are queued on the loop's feedback
    bridge so the NEXT dispatch prompt LEADS with them (not silently dropped)."""
    import project_board.loop as loop_mod

    loop_mod._PENDING_FEEDBACK.clear()
    # record_review_bounce enforces in_review — the state an adverse review lands from.
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "in_review"})

    _get_tool("board_requeue_feature").invoke(
        {"feature_id": "bd-1", "findings": "the retry loop never terminates on a 500"}
    )

    # EFFECT 1: queue_review_feedback populated the bridge for this fid (the whole point
    # of #112 — without it the coder re-runs blind and reproduces the rejected output).
    assert "bd-1" in loop_mod._PENDING_FEEDBACK
    assert "the retry loop never terminates on a 500" in loop_mod._PENDING_FEEDBACK["bd-1"]
    # EFFECT 2: a DISTINCT review-bounce comment is recorded on the bead.
    (comment,) = br.cmds("comments")
    assert comment == (
        "comments",
        "add",
        "bd-1",
        "review requested changes: the retry loop never terminates on a 500",
    )
    # EFFECT 3: the feature is requeued onto the same open PR (ready + in-review dropped).
    (update,) = br.cmds("update")
    assert update == (
        "update",
        "bd-1",
        "--status",
        "open",
        "--assignee",
        "",
        "--add-label",
        "ready",
        "--remove-label",
        "in-review",
    )


def test_board_requeue_feature_strips_wrapping_quotes_from_findings(make_board, monkeypatch):
    import project_board.loop as loop_mod

    loop_mod._PENDING_FEEDBACK.clear()
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "in_review"})

    _get_tool("board_requeue_feature").invoke({"feature_id": "bd-1", "findings": '"missing a null guard"'})

    # the wrapping quotes are peeled before the findings reach the bead comment + bridge.
    (comment,) = br.cmds("comments")
    assert comment == ("comments", "add", "bd-1", "review requested changes: missing a null guard")
    assert "missing a null guard" in loop_mod._PENDING_FEEDBACK["bd-1"]


def test_board_requeue_feature_with_findings_from_non_in_review_is_an_error(make_board, monkeypatch):
    """record_review_bounce enforces in_review; the tool must surface that as an Error
    string (not blow up the turn) and queue NOTHING — a fix round can't start from a
    state an adverse review never lands in."""
    import project_board.loop as loop_mod

    loop_mod._PENDING_FEEDBACK.clear()
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "in_progress"})

    out = _get_tool("board_requeue_feature").invoke({"feature_id": "bd-1", "findings": "x"})

    assert out.startswith("Error: ")
    assert loop_mod._PENDING_FEEDBACK == {}  # bounce rejected before anything was queued
    assert br.cmds("update") == []  # and nothing was requeued


# ── board_block_feature → store.flag_blocked ────────────────────────────────────────


def test_board_block_feature_flags_blocked_and_comments_reason(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "blocked"})

    out = json.loads(
        _get_tool("board_block_feature").invoke(
            {"feature_id": "bd-1", "reason": "waiting on bd-0", "owner": "operator"}
        )
    )

    assert out == {"id": "bd-1", "state": "blocked"}
    (update,) = br.cmds("update")
    assert "--add-label" in update and "blocked" in update
    assert "--assignee" in update and "" in update  # a coding feature is unassigned with the block
    # the failure class rides alongside so the sweep can tell a self-healing block from
    # one that needs a human — "waiting on bd-0" matches nothing, so it is terminal.
    assert "blocked-class:terminal" in update
    # the reason rides through as an auditable comment on the bead.
    (comment,) = br.cmds("comments")
    assert comment == ("comments", "add", "bd-1", "blocked: waiting on bd-0\nactor: unknown")


def test_board_block_feature_strips_wrapping_quotes_from_reason(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "blocked"})

    _get_tool("board_block_feature").invoke({"feature_id": "bd-1", "reason": '"waiting on bd-0"', "owner": "operator"})

    (comment,) = br.cmds("comments")
    assert comment == ("comments", "add", "bd-1", "blocked: waiting on bd-0\nactor: unknown")


# ── board_unblock_feature → store.clear_blocked ─────────────────────────────────────


def test_board_unblock_feature_removes_the_blocked_label(make_board, monkeypatch):
    _, br = _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "ready"})

    out = json.loads(_get_tool("board_unblock_feature").invoke({"feature_id": "bd-1"}))

    # The card was not an in_review PR, so the #512 review side effects are a no-op.
    assert out == {"id": "bd-1", "state": "ready", "review": {"review": "n/a"}}
    (update,) = br.cmds("update")
    assert update[:2] == ("update", "bd-1")
    assert "--remove-label" in update and "blocked" in update


# ── the shared error path: a bad id surfaces as an Error string, not an exception ───


@pytest.mark.parametrize(
    "name,args",
    [
        ("board_cancel_feature", {"feature_id": "bd-x"}),
        ("board_mark_done", {"feature_id": "bd-x"}),
        ("board_requeue_feature", {"feature_id": "bd-x"}),
        ("board_block_feature", {"feature_id": "bd-x", "reason": "r", "owner": "operator"}),
        ("board_unblock_feature", {"feature_id": "bd-x"}),
    ],
)
def test_lifecycle_tools_return_error_string_for_unknown_feature(make_board, monkeypatch, name, args):
    # get_feature → None makes the store's `_require(fid)` raise BoardError; the tool must
    # catch it and hand back an "Error: …" string rather than blowing up the agent turn.
    br = _RecordingBr()
    board = make_board(br)
    monkeypatch.setattr(board, "get_feature", lambda fid: None)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = _get_tool(name).invoke(args)

    assert out.startswith("Error: unknown feature")
    assert br.cmds("update") == []  # nothing was written for a non-existent feature


# ── depends_on-aware dedup: a card built on an in-flight (in_review + open PR) feature ──
#
# Title matching can't see this ("work based on work that hasn't landed"): the new card
# has a legitimately different title, so it slips past the title guard and stacks a second
# card subordinate to an in-flight PR. _open_duplicate now also inspects the new card's
# depends_on and steers the author to board_requeue_feature (the fix-round verb, #112).


def test_open_duplicate_flags_depends_on_in_review_with_open_pr():
    features = [{"id": "bd-1", "title": "Base", "board_state": "in_review", "pr_url": "https://github.com/o/r/pull/9"}]
    dup = pb._open_duplicate(features, "A brand new title", ["bd-1"])
    assert dup is not None
    assert dup["id"] == "bd-1"
    assert dup["_dup_reason"] == "depends_on_in_review"  # tagged so the caller picks the requeue message


def test_open_duplicate_ignores_depends_on_in_review_without_a_pr():
    # in_review but no open PR → not the "based on in-flight work" pattern; let it through.
    features = [{"id": "bd-1", "title": "Base", "board_state": "in_review", "pr_url": ""}]
    assert pb._open_duplicate(features, "A brand new title", ["bd-1"]) is None


def test_open_duplicate_ignores_depends_on_not_in_review():
    # an open blocker in any other state (here in_progress) is a normal dependency, not a dup.
    features = [{"id": "bd-1", "title": "Base", "board_state": "in_progress", "pr_url": "https://gh/pr/9"}]
    assert pb._open_duplicate(features, "A brand new title", ["bd-1"]) is None


def test_open_duplicate_title_match_still_wins_and_is_untagged():
    # backward-compat: a plain same-title dup returns the raw feature with no _dup_reason,
    # even when depends_on is also supplied.
    features = [{"id": "bd-1", "title": "Same title", "board_state": "backlog"}]
    dup = pb._open_duplicate(features, "same   title", ["bd-2"])
    assert dup["id"] == "bd-1"
    assert "_dup_reason" not in dup


class _BoardWithDeps:
    """A store whose ``list_features`` returns a fixed board projection and whose
    ``create_feature`` records what it stacked — enough to exercise
    board_create_feature's depends_on dedup decision without a real br CLI."""

    def __init__(self, board):
        self._board = board
        self.created: list[dict] = []

    def list_features(self, state=None):
        return list(self._board)

    def create_feature(self, title, **kw):
        f = {"id": f"bd-new{len(self.created) + 1}", "title": title, "board_state": "backlog", **kw}
        self.created.append(f)
        return f


def test_board_create_feature_depends_on_in_review_pr_steers_to_requeue(monkeypatch):
    board = [{"id": "bd-1", "title": "Foundation", "board_state": "in_review", "pr_url": "https://gh/acme/pull/7"}]
    fake = _BoardWithDeps(board)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = _get_tool("board_create_feature").invoke(
        {"title": "Fix a bug in the foundation", "spec": "s", "depends_on": "bd-1"}
    )

    assert "Skipped" in out
    assert "bd-1" in out  # names the in-flight blocker
    assert "board_requeue_feature" in out and "findings=" in out  # the correct verb
    assert fake.created == []  # the subordinate card was NOT stacked


def test_board_create_feature_depends_on_in_review_force_stacks_anyway(monkeypatch):
    board = [{"id": "bd-1", "title": "Foundation", "board_state": "in_review", "pr_url": "https://gh/acme/pull/7"}]
    fake = _BoardWithDeps(board)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = _get_tool("board_create_feature").invoke(
        {"title": "Fix a bug in the foundation", "depends_on": "bd-1", "force": True}
    )

    assert json.loads(out)["id"] == "bd-new1"  # force bypasses the guard
    assert len(fake.created) == 1


def test_board_create_feature_depends_on_in_review_without_pr_is_allowed(monkeypatch):
    # in_review but no open PR yet → the guard doesn't fire; the card is created normally.
    board = [{"id": "bd-1", "title": "Foundation", "board_state": "in_review", "pr_url": ""}]
    fake = _BoardWithDeps(board)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = _get_tool("board_create_feature").invoke({"title": "New downstream work", "depends_on": "bd-1"})

    assert json.loads(out)["id"] == "bd-new1"
    assert len(fake.created) == 1


def test_board_create_feature_depends_on_open_but_not_in_review_is_allowed(monkeypatch):
    # a normal open dependency (backlog) is legitimate — depends_on dedup only fires on
    # the in_review-with-open-PR pattern.
    board = [{"id": "bd-1", "title": "Foundation", "board_state": "backlog", "pr_url": ""}]
    fake = _BoardWithDeps(board)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = _get_tool("board_create_feature").invoke({"title": "New downstream work", "depends_on": "bd-1"})

    assert json.loads(out)["id"] == "bd-new1"
    assert len(fake.created) == 1


# ── no tool may raise BoardError through the graph ──────────────────────────────
# An escaped BoardError propagates through the LangChain tool layer and FAILS the
# whole turn — every tool call the model already completed in it is discarded
# (observed live 2026-08-21: two turns died this way on an unbound board, one after
# 21 successful research calls). The board's failure mode must be an `Error: …`
# tool RESULT the model can adapt to. This sweep pins the contract for EVERY
# registered tool so the next unguarded one cannot ship.

_MINIMAL_ARGS = {
    "board_review_spec": {"feature_id": "bd-1"},
    "board_watch": {"feature_id": "bd-1"},
    "board_create_epic": {"title": "t"},
    "board_create_feature": {"title": "t"},
    "board_create_task": {"title": "t"},
    "board_update_feature": {"feature_id": "bd-1", "title": "t"},
    "board_remove_dependency": {"feature_id": "bd-1", "depends_on": "bd-2"},
    "board_get_feature": {"feature_id": "bd-1"},
    "board_feature_progress": {"feature_id": "bd-1"},
    "board_comments": {"feature_id": "bd-1"},
    "board_record_work_location": {
        "feature_id": "bd-1",
        "entry": {"id": "evidence", "path": "/evidence", "purpose": "findings"},
    },
    "board_list_work_locations": {"feature_id": "bd-1"},
    "board_mark_ready": {"feature_id": "bd-1"},
    "board_check_ready": {"feature_id": "bd-1"},
    "board_mark_designing": {"feature_id": "bd-1"},
    "board_cancel_feature": {"feature_id": "bd-1"},
    "board_mark_done": {"feature_id": "bd-1"},
    "board_deliver": {"feature_id": "bd-1"},
    "board_verify": {"feature_id": "bd-1"},
    "board_requeue_feature": {"feature_id": "bd-1"},
    "board_requeue_ci_fix": {"feature_id": "bd-1", "ci_failure": "ci failed"},
    "board_block_feature": {"feature_id": "bd-1", "reason": "r", "owner": "operator"},
    "board_unblock_feature": {"feature_id": "bd-1"},
    "board_hold_merge": {"feature_id": "bd-1", "reason": "r"},
    "board_release_merge_hold": {"feature_id": "bd-1"},
    "board_hold_worktree": {"feature_id": "bd-1", "reason": "r"},
    "board_release_worktree_hold": {"feature_id": "bd-1"},
    "board_reset_merged_verify_budget": {"feature_id": "bd-1"},
    "board_list": {},
    "board_retro": {},
    "board_check_gates": {},
    "board_attach_pr": {"feature_id": "bd-1", "pr_url": "https://github.com/o/r/pull/1"},
    "board_remove_project": {"name": "x"},
}

# Tools that never read the beads store: they answer with their own record (board_dispatch's
# decision record; board_salvage_feature's, whose store reads happen inside the running loop)
# or their own refusal (board_register_project works the host config seam). They are held to
# the NEVER-RAISE half of the contract.
_NO_STORE_ARGS = {
    "board_routing_get": {},
    "board_routing_set": {"exclusive": []},
    "board_concurrency_get": {},
    "board_concurrency_set": {"max_concurrent": 2, "reason": "r"},
    "board_dispatch": {},
    "board_projects": {},  # a config read, no store
    "board_card_form": {"title_hint": "Add undo"},  # a config read + a component, no store
    "board_salvage_feature": {"feature_id": "bd-1"},
    "board_show_cards": {"ids": ["bd-1"]},
    "board_register_project": {"name": "x", "repo": "/nope"},
}


class _UnusableStore:
    """Every store access raises the unbound-board BoardError — the exact failure a
    fresh desktop member hits before `project_board.repo` is bound."""

    def __getattr__(self, name):
        def _raise(*a, **k):
            raise pb.store.BoardError("repo '.' has no beads workspace and `br init` failed — set project_board.repo")

        return _raise


def test_every_tool_returns_boarderror_as_result_never_raises(monkeypatch):
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: _UnusableStore())
    tools = pb._board_tools({})
    missing = set(_MINIMAL_ARGS) - {t.name for t in tools}
    assert not missing, f"sweep args reference unknown tools: {missing}"

    for t in tools:
        # Async tools too. Skipping them is how board_attach_pr shipped a path (a gh timeout on
        # the replacement read) that raised into the agent turn instead of answering Error.
        call = (lambda args, t=t: asyncio.run(t.ainvoke(args))) if t.coroutine is not None else t.invoke
        if t.name in _NO_STORE_ARGS:
            out = call(_NO_STORE_ARGS[t.name])
            assert isinstance(out, str), f"{t.name} must answer with a string result, got {type(out).__name__}"
            continue
        assert t.name in _MINIMAL_ARGS, (
            f"new tool {t.name!r} has no minimal-args entry — add one so the no-raise contract covers it"
        )
        out = call(_MINIMAL_ARGS[t.name])
        assert isinstance(out, str) and out.startswith("Error:"), (
            f"{t.name} must return the BoardError as an `Error: …` result, got: {out!r:.120}"
        )


# ── #211: a cancel closes the card's open PR + stops its in-flight drive ────────────


def test_board_cancel_feature_closes_an_open_pr_best_effort(make_board, monkeypatch):
    """Cancel during the CI/review bounce: the card has a pr_url — close it with a
    comment pointing at the card. A gh failure is logged, never an Error reply."""
    from project_board import worktree

    closed = []
    monkeypatch.setattr(
        worktree,
        "close_pr_sync",
        lambda url, *, comment, cwd=".", timeout=60: closed.append((url, comment)) or (True, ""),
    )
    _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "cancelled", "pr_url": "https://x/pr/4"})
    out = json.loads(_get_tool("board_cancel_feature").invoke({"feature_id": "bd-1", "reason": "scope cut"}))
    assert out["pr_closed"] is True and out["drive_cancelled"] is False
    assert closed == [("https://x/pr/4", "cancelled by operator — see card bd-1")]

    monkeypatch.setattr(worktree, "close_pr_sync", lambda *a, **k: (False, "gh: not found"))
    _wire(make_board, monkeypatch, {"id": "bd-2", "board_state": "cancelled", "pr_url": "https://x/pr/5"})
    out = json.loads(_get_tool("board_cancel_feature").invoke({"feature_id": "bd-2"}))
    assert out["state"] == "cancelled" and out["pr_closed"] is False  # cancel landed; close didn't — said so


def test_board_cancel_feature_closes_the_pr_under_the_features_project_repo(make_board, monkeypatch):
    """#262: a cancel on a project-B card runs its `gh` PR close in B's checkout —
    resolved from the card's `project:<name>` label through the shared route/tool
    resolver (api.repo_for_feature, the loop's `_repo_for` order), not the
    board-default repo the tool's store_kw carries."""
    from project_board import worktree

    closed = []
    monkeypatch.setattr(
        worktree,
        "close_pr_sync",
        lambda url, *, comment, cwd=".", timeout=60: closed.append((url, cwd)) or (True, ""),
    )
    _wire(
        make_board,
        monkeypatch,
        {"id": "bd-1", "board_state": "cancelled", "pr_url": "https://x/pr/4", "project": "beta"},
    )
    cfg = {
        "repo": "/default",
        "projects": {"alpha": {"repo": "/alpha"}, "beta": {"repo": "/beta"}},
        "default_project": "alpha",
    }
    out = json.loads(_get_tool("board_cancel_feature", cfg).invoke({"feature_id": "bd-1", "reason": "scope cut"}))
    assert out["pr_closed"] is True
    assert closed == [("https://x/pr/4", "/beta")]


def test_board_cancel_feature_unlabeled_card_closes_under_the_default_project_repo(make_board, monkeypatch):
    """Back-compat: a pre-#90 card (no project label) keeps closing its PR under the
    default project's repo — the resolver changes nothing for single-repo boards."""
    from project_board import worktree

    closed = []
    monkeypatch.setattr(
        worktree,
        "close_pr_sync",
        lambda url, *, comment, cwd=".", timeout=60: closed.append(cwd) or (True, ""),
    )
    _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "cancelled", "pr_url": "https://x/pr/4"})
    cfg = {
        "repo": "/default",
        "projects": {"alpha": {"repo": "/alpha"}, "beta": {"repo": "/beta"}},
        "default_project": "alpha",
    }
    json.loads(_get_tool("board_cancel_feature", cfg).invoke({"feature_id": "bd-1"}))
    assert closed == ["/alpha"]


# ── task tools (#217): board_create_task / board_deliver / board_verify ──────────────
#
# A task-type bead rides the same rails as a coding feature (ready → claim → in_progress →
# in_review) but ships a DELIVERABLE instead of a PR: board_create_task mints it, board_deliver
# is its open_pr→open_review edge, board_verify its Done edge. These pin the three tool
# wrappers — registration, the happy paths, the same dedup as board_create_feature, and the
# task-only/wrong-state refusals surfacing as `Error: …` strings.


def test_task_tools_are_registered():
    names = {t.name for t in pb._board_tools({})}
    assert {"board_create_task", "board_deliver", "board_verify"} <= names


# ── board_create_task → store.create_feature(issue_type="task") ─────────────────────


def test_board_create_task_mints_a_task_bead_without_files(monkeypatch):
    """A task is minted with issue_type=task and carries NO files_to_modify (a task
    doesn't touch repo files) — the reply echoes {id, title}."""
    fake = _BoardWithDeps([])
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = json.loads(
        _get_tool("board_create_task").invoke(
            {"title": "Write the triage doc", "spec": "s", "acceptance_criteria": "a", "assignee": "quinn"}
        )
    )

    assert out["id"] == "bd-new1" and out["title"] == "Write the triage doc"
    (created,) = fake.created  # exactly one bead stacked
    assert created["issue_type"] == "task"  # minted as a task, not a feature
    assert created["assignee"] == "quinn"  # pre-assigned
    assert "files_to_modify" not in created  # a task never carries files_to_modify


def test_board_create_task_refuses_a_duplicate_title(monkeypatch):
    """Same dedup as board_create_feature: a same-title OPEN card is refused (title
    match is normalized — trim/lowercase/collapse-whitespace) and nothing is stacked."""
    board = [{"id": "bd-1", "title": "Write the triage doc", "board_state": "backlog"}]
    fake = _BoardWithDeps(board)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = _get_tool("board_create_task").invoke({"title": "write   the   triage doc", "spec": "s"})

    assert "Skipped" in out and "bd-1" in out
    assert fake.created == []  # the duplicate was NOT stacked


def test_board_create_task_force_bypasses_dedup(monkeypatch):
    board = [{"id": "bd-1", "title": "Write the triage doc", "board_state": "backlog"}]
    fake = _BoardWithDeps(board)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = json.loads(_get_tool("board_create_task").invoke({"title": "Write the triage doc", "force": True}))

    assert out["id"] == "bd-new1"  # force bypasses the guard
    assert fake.created[0]["issue_type"] == "task"


# ── board_deliver → store.record_delivery ; board_verify → store.record_verification ──


class _TaskEdgeStore:
    """A store stub exposing just the task edges the deliver/verify wrappers call, so the
    tool wiring (strip quotes → call through positionally → {id, state} echo) is tested
    without the real br store. Set ``error`` to make the edge raise the task-only/wrong-state
    BoardError the wrapper must surface as an `Error: …` string."""

    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.calls = []

    def _edge(self, name, fid, *rest):
        self.calls.append((name, fid, *rest))
        if self.error:
            raise pb.store.BoardError(self.error)
        return self.reply

    def record_delivery(self, fid, text="", ref=""):
        return self._edge("record_delivery", fid, text, ref)

    def record_verification(self, fid, approved=True, feedback="", by=""):
        # `by` (#316 S3c) rides at a fixed 4th slot so a call that omits it (the empty
        # tool default) records "" here — the same shape the store sees before resolving
        # it to its own actor. The verifier-identity tests below assert this slot.
        return self._edge("record_verification", fid, approved, feedback, by)


def test_board_deliver_records_delivery_and_returns_in_review(monkeypatch):
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "in_review"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = json.loads(
        _get_tool("board_deliver").invoke(
            {"feature_id": "bd-t", "text": "triage report at docs/triage.md", "ref": "docs/triage.md"}
        )
    )

    assert out == {"id": "bd-t", "state": "in_review"}
    assert board.calls == [("record_delivery", "bd-t", "triage report at docs/triage.md", "docs/triage.md")]


def test_board_deliver_strips_wrapping_quotes(monkeypatch):
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "in_review"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    _get_tool("board_deliver").invoke({"feature_id": "bd-t", "text": '"the deliverable"', "ref": '"docs/x.md"'})

    # the wrapping quotes are peeled before text/ref reach the store.
    assert board.calls == [("record_delivery", "bd-t", "the deliverable", "docs/x.md")]


def test_board_deliver_surfaces_a_task_only_or_wrong_state_error(monkeypatch):
    board = _TaskEdgeStore(error="record_delivery is task-only — issue_type 'feature' enters review via open_review")
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = _get_tool("board_deliver").invoke({"feature_id": "bd-1", "text": "x"})

    assert out.startswith("Error: ") and "task-only" in out


def test_board_verify_approved_closes_the_task_done(monkeypatch):
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "done"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = json.loads(_get_tool("board_verify").invoke({"feature_id": "bd-t", "approved": True}))

    assert out == {"id": "bd-t", "state": "done"}
    # omitting `by` forwards the empty tool default (the store resolves it to its actor).
    assert board.calls == [("record_verification", "bd-t", True, "", "")]


def test_board_verify_rejected_requeues_to_ready_with_feedback(monkeypatch):
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "ready"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = json.loads(
        _get_tool("board_verify").invoke(
            {"feature_id": "bd-t", "approved": False, "feedback": '"misses the Q3 numbers"'}
        )
    )

    assert out == {"id": "bd-t", "state": "ready"}
    # approved flag threads through, and the wrapping quotes are peeled off the feedback;
    # `by` rides its empty default here (this rejection path omits it).
    assert board.calls == [("record_verification", "bd-t", False, "misses the Q3 numbers", "")]


def test_board_verify_surfaces_a_task_only_or_wrong_state_error(monkeypatch):
    board = _TaskEdgeStore(error="record_verification is task-only — issue_type 'feature' closes via record_merge")
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = _get_tool("board_verify").invoke({"feature_id": "bd-1", "approved": True})

    assert out.startswith("Error: ") and "task-only" in out


# ── #316 S3c: board_verify forwards the verifier identity `by` to record_verification ──
#
# The store's Done edge (bd-hksj) already accepts `by` and writes it into the `verified:
# <by>` close reason (flagging, never blocking, a self-approval). These pin the TOOL seam:
# an explicit `by` forwards UNCHANGED, and an omitted `by` forwards the empty tool default
# so the store — not the tool — resolves it to its actor (it must NOT substitute the HTTP
# API's `operator` default, which is a deliberately different caller).


def test_board_verify_forwards_explicit_by_to_record_verification(monkeypatch):
    """An explicit verifier identity threads through the tool to the store's Done edge,
    unchanged — the store writes it into the `verified: <by>` close reason."""
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "done"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = json.loads(_get_tool("board_verify").invoke({"feature_id": "bd-t", "approved": True, "by": "quinn"}))

    assert out == {"id": "bd-t", "state": "done"}
    # `by` arrives at the store verbatim (4th slot), not dropped and not rewritten.
    assert board.calls == [("record_verification", "bd-t", True, "", "quinn")]


def test_board_verify_omitting_by_forwards_the_empty_store_actor_default(monkeypatch):
    """Omitting `by` forwards the empty TOOL default so the STORE resolves it to its own
    actor (this tool IS the agent). It must NOT substitute the HTTP API's `operator`
    default — the tool never invents a verifier the caller didn't name."""
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "done"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    json.loads(_get_tool("board_verify").invoke({"feature_id": "bd-t", "approved": True}))

    (call,) = board.calls
    assert call == ("record_verification", "bd-t", True, "", "")  # empty tool default, not "operator"


def test_board_verify_does_not_strip_wrapping_quotes_from_by(monkeypatch):
    """`by` forwards UNCHANGED — unlike `feedback`, it is NOT de-quoted. This pins the
    deliberate asymmetry: the store compares identity casefolded but preserves the caller's
    text, so the tool must hand the value through verbatim."""
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "done"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    _get_tool("board_verify").invoke({"feature_id": "bd-t", "approved": True, "by": '"quinn"'})

    # feedback would be peeled; `by` is not — it reaches the store with its quotes intact.
    assert board.calls == [("record_verification", "bd-t", True, "", '"quinn"')]


def test_board_verify_forwards_by_on_the_rejection_path_too(monkeypatch):
    """`by` threads through regardless of the verdict — a rejection still carries the
    verifier identity to the store (which records the feedback comment and requeues)."""
    board = _TaskEdgeStore(reply={"id": "bd-t", "board_state": "ready"})
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    out = json.loads(
        _get_tool("board_verify").invoke(
            {"feature_id": "bd-t", "approved": False, "feedback": "misses the Q3 numbers", "by": "quinn"}
        )
    )

    assert out == {"id": "bd-t", "state": "ready"}
    assert board.calls == [("record_verification", "bd-t", False, "misses the Q3 numbers", "quinn")]


# ── board_remove_dependency → store.remove_dependency (the inverse of update(depends_on=…)) ──


def _wire_deps(make_board, monkeypatch, *, depends_on, known):
    """Wire a board where bd-1 carries `depends_on` blocking edges (all open), every id in
    `known` is a real card, and anything else is unknown. remove_dependency / comment go
    through the recording `_run`; a get_feature re-read reflects the `dep remove` calls
    recorded so far, so the post-change `open_depends_on` drops what was torn down."""
    br = _RecordingBr()
    board = make_board(br)

    def _gf(fid):
        if fid == "bd-1":
            gone = {c[3] for c in br.calls if c[:3] == ("dep", "remove", "bd-1")}
            live = [d for d in depends_on if d not in gone]
            return {"id": "bd-1", "board_state": "ready", "depends_on": live, "open_depends_on": live}
        if fid in known:
            return {"id": fid, "board_state": "ready"}
        return None

    monkeypatch.setattr(board, "get_feature", _gf)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)
    return board, br


def test_board_remove_dependency_is_registered():
    assert "board_remove_dependency" in {t.name for t in pb._board_tools({})}


def test_board_remove_dependency_removes_an_existing_edge(make_board, monkeypatch):
    """r1: an existing edge calls store.remove_dependency(fid, blocker), lists it under
    `removed`, and the post-change `open_depends_on` no longer carries it."""
    _, br = _wire_deps(make_board, monkeypatch, depends_on=["bd-2", "bd-3"], known={"bd-2", "bd-3"})

    out = json.loads(_get_tool("board_remove_dependency").invoke({"feature_id": "bd-1", "depends_on": "bd-2"}))

    assert out == {"id": "bd-1", "removed": ["bd-2"], "not_found": [], "open_depends_on": ["bd-3"]}
    # the tear-down went through store.remove_dependency → `br dep remove … --type blocks`.
    assert ("dep", "remove", "bd-1", "bd-2", "--type", "blocks") in br.calls


def test_board_remove_dependency_drops_several_and_reports_a_missing_edge(make_board, monkeypatch):
    """r2: "a,b" removes both; a named id that is a real card but NOT an edge on bd-1 goes
    to `not_found` ("no such edge") while the real edges are still removed."""
    _, br = _wire_deps(make_board, monkeypatch, depends_on=["bd-2", "bd-3"], known={"bd-2", "bd-3", "bd-9"})

    out = json.loads(
        _get_tool("board_remove_dependency").invoke({"feature_id": "bd-1", "depends_on": "bd-2, bd-9, bd-3"})
    )

    assert out["removed"] == ["bd-2", "bd-3"]
    assert out["not_found"] == ["bd-9"]
    assert out["open_depends_on"] == []
    removes = {c for c in br.calls if c[:3] == ("dep", "remove", "bd-1")}
    assert ("dep", "remove", "bd-1", "bd-2", "--type", "blocks") in removes
    assert ("dep", "remove", "bd-1", "bd-3", "--type", "blocks") in removes
    # the non-edge was never torn down.
    assert not any(c[3] == "bd-9" for c in br.calls if c[:3] == ("dep", "remove", "bd-1"))


def test_board_remove_dependency_unknown_feature_errors_and_removes_nothing(make_board, monkeypatch):
    """r3: an unknown feature id returns an Error string and nothing is torn down."""
    _, br = _wire_deps(make_board, monkeypatch, depends_on=["bd-2"], known={"bd-2"})

    out = _get_tool("board_remove_dependency").invoke({"feature_id": "bd-404", "depends_on": "bd-2"})

    assert out == "Error: unknown feature 'bd-404'"
    assert not any(c[:2] == ("dep", "remove") for c in br.calls)


def test_board_remove_dependency_unknown_blocker_errors_before_removing_anything(make_board, monkeypatch):
    """r3: every named blocker is validated BEFORE any removal — an unknown blocker id aborts
    the whole call (all-or-nothing) so a real edge named alongside it is not half-removed."""
    _, br = _wire_deps(make_board, monkeypatch, depends_on=["bd-2", "bd-3"], known={"bd-2", "bd-3"})

    out = _get_tool("board_remove_dependency").invoke({"feature_id": "bd-1", "depends_on": "bd-2, bd-77"})

    assert out == "Error: unknown feature 'bd-77'"
    assert not any(c[:2] == ("dep", "remove") for c in br.calls)


def test_board_remove_dependency_records_an_audit_comment(make_board, monkeypatch):
    """r4: a single audit comment names the removed edges."""
    _, br = _wire_deps(make_board, monkeypatch, depends_on=["bd-2", "bd-3"], known={"bd-2", "bd-3"})

    _get_tool("board_remove_dependency").invoke({"feature_id": "bd-1", "depends_on": "bd-2, bd-3"})

    (comment,) = [c for c in br.calls if c[:2] == ("comments", "add")]
    assert comment == ("comments", "add", "bd-1", "removed dependency edges: bd-2, bd-3")


def test_board_remove_dependency_writes_no_comment_when_nothing_removed(make_board, monkeypatch):
    """A call that removes nothing (only `not_found`) writes no audit comment — the trail
    records tear-downs, not no-ops."""
    _, br = _wire_deps(make_board, monkeypatch, depends_on=["bd-2"], known={"bd-2", "bd-9"})

    out = json.loads(_get_tool("board_remove_dependency").invoke({"feature_id": "bd-1", "depends_on": "bd-9"}))

    assert out["removed"] == [] and out["not_found"] == ["bd-9"]
    assert not any(c[:2] == ("comments", "add") for c in br.calls)


def test_board_remove_dependency_strips_wrapping_quotes(make_board, monkeypatch):
    """Inputs are de-quoted like the sibling tools, so a quoted id still resolves."""
    _, br = _wire_deps(make_board, monkeypatch, depends_on=["bd-2"], known={"bd-2"})

    out = json.loads(_get_tool("board_remove_dependency").invoke({"feature_id": '"bd-1"', "depends_on": '"bd-2"'}))

    assert out["removed"] == ["bd-2"]
    assert ("dep", "remove", "bd-1", "bd-2", "--type", "blocks") in br.calls


# ── #769: board_feature_progress reads the live coder monitor without the bearer ────


@pytest.fixture
def _clean_progress():
    from project_board import coder_seam

    coder_seam._progress.clear()
    yield coder_seam
    coder_seam._progress.clear()


def test_board_feature_progress_is_registered_beside_get_feature():
    names = [t.name for t in pb._board_tools({})]
    assert "board_feature_progress" in names
    assert names.index("board_feature_progress") == names.index("board_get_feature") + 1


def test_board_feature_progress_reports_the_latest_live_gen(make_board, monkeypatch, _clean_progress):
    """r1/r4: a live gen in the ring buffer comes back as live=true with its stage and last
    activity — read in-process, no HTTP route (so no operator bearer)."""
    seam = _clean_progress
    _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "in_progress", "assignee": "coder-claude"})
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no network")))
    seam.progress_begin("bd-1", 1, "standard")
    seam.progress_end("bd-1", 1)
    seam.progress_begin("bd-1", 2, "reasoning")
    seam.progress_thought("bd-1", 2, "thinking " * 200)
    seam.progress_tool("bd-1", 2, {"phase": "start", "id": "t1", "name": "Read tests/test_x.py"})
    seam.progress_tool("bd-1", 2, {"phase": "end", "id": "t1", "name": "Read tests/test_x.py"})
    seam.progress_tool("bd-1", 2, {"phase": "start", "id": "t2", "name": "Run pytest", "kind": "execute"})

    out = json.loads(_get_tool("board_feature_progress").invoke({"feature_id": "bd-1"}))

    assert out["live"] is True
    assert out["id"] == "bd-1" and out["state"] == "in_progress"
    assert out["assignee"] == "coder-claude"
    assert out["gens"] == 2
    assert out["gen"] == 2 and out["tier"] == "reasoning"
    assert isinstance(out["elapsed_s"], (int, float)) and out["done"] is False
    assert out["current_tool"]["name"] == "Run pytest" and out["current_tool"]["status"] == "running"
    assert out["latest_activity"].startswith("Run pytest") and out["latest_activity_source"] == "tool"
    assert isinstance(out["idle_s"], (int, float)) and isinstance(out["last_activity_at"], (int, float))
    # Capped: the whole buffer (recent_tools, the 500-char thought tail) is not dumped.
    assert "recent_tools" not in out and "thought_tail" not in out
    assert all(len(v) <= 240 for v in out.values() if isinstance(v, str))


def test_board_feature_progress_falls_back_to_the_narration_line(make_board, monkeypatch, _clean_progress):
    seam = _clean_progress
    _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "in_progress"})
    seam.progress_begin("bd-1", 1, "standard")
    seam.progress_thought("bd-1", 1, "Looking at the store.\nNow writing the test")

    out = json.loads(_get_tool("board_feature_progress").invoke({"feature_id": "bd-1"}))

    assert out["live"] is True and out["current_tool"] is None
    assert out["latest_activity"].endswith("Now writing the test")
    assert out["latest_activity_source"] == "narration"
    assert "assignee" not in out


def test_board_feature_progress_with_no_drive_is_not_an_error(make_board, monkeypatch, _clean_progress):
    """r2: a known card with nothing in memory answers live=false with a clear message."""
    _wire(make_board, monkeypatch, {"id": "bd-1", "board_state": "ready"})

    raw = _get_tool("board_feature_progress").invoke({"feature_id": "bd-1"})

    assert not raw.startswith("Error")
    assert json.loads(raw) == {
        "id": "bd-1",
        "state": "ready",
        "live": False,
        "message": "no live drive for this card in this process",
    }


def test_board_feature_progress_unknown_id_and_unusable_store(make_board, monkeypatch, _clean_progress):
    """r3: an unknown id reads like board_get_feature's; a BoardError is an `Error: …` result."""
    _wire(make_board, monkeypatch, None)
    out = _get_tool("board_feature_progress").invoke({"feature_id": "bd-nope"})
    assert out.startswith("Error: unknown feature")

    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: _UnusableStore())
    out = _get_tool("board_feature_progress").invoke({"feature_id": "bd-1"})
    assert out.startswith("Error:") and "beads workspace" in out


@pytest.fixture
def worktree_hold_board(make_board, monkeypatch):
    from project_board.tests.test_worktree_hold_store_754 import FakeBr

    fake = FakeBr(status="in_progress", labels=["in-review", "merge-hold"])
    board = make_board(fake)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)
    return fake


def test_worktree_hold_tools_round_trip(worktree_hold_board):
    fake = worktree_hold_board
    assert json.loads(_get_tool("board_get_feature").invoke({"feature_id": "bd-1"}))["worktree_hold"] is False
    out = _get_tool("board_hold_worktree").invoke({"feature_id": "bd-1", "reason": '"squashing by hand"'})
    assert json.loads(out) == {"id": "bd-1", "state": "in_review", "worktree_hold": True}
    detail = json.loads(_get_tool("board_get_feature").invoke({"feature_id": "bd-1"}))
    assert detail["worktree_hold"] is True
    assert detail["merge_hold"] is True
    assert fake.bead["comments"] == ["worktree-hold set: squashing by hand\nactor: unknown"]
    for _ in range(2):
        out = _get_tool("board_release_worktree_hold").invoke({"feature_id": "bd-1"})
        assert json.loads(out) == {"id": "bd-1", "state": "in_review", "worktree_hold": False}
    detail = json.loads(_get_tool("board_get_feature").invoke({"feature_id": "bd-1"}))
    assert detail["worktree_hold"] is False
    assert detail["merge_hold"] is True
    assert fake.bead["comments"] == [
        "worktree-hold set: squashing by hand\nactor: unknown",
        "worktree-hold released\nactor: unknown",
    ]


@pytest.mark.parametrize(
    "tool, fid, reason, status, error",
    [
        ("board_hold_worktree", "bd-1", "", "in_progress", "needs a reason"),
        ("board_hold_worktree", "bd-1", '"  "', "in_progress", "needs a reason"),
        ("board_hold_worktree", "bd-1", "manual reset", "closed", "terminal card"),
        ("board_hold_worktree", "missing", "manual reset", "in_progress", "unknown"),
        ("board_release_worktree_hold", "missing", None, "in_progress", "unknown"),
    ],
)
def test_worktree_hold_tool_errors_change_nothing(worktree_hold_board, tool, fid, reason, status, error):
    from copy import deepcopy

    fake = worktree_hold_board
    fake.bead["status"] = status
    before = deepcopy(fake.bead)
    args = {"feature_id": fid}
    if reason is not None:
        args["reason"] = reason
    out = _get_tool(tool).invoke(args)
    assert out.startswith("Error:") and error in out
    assert fake.bead == before
    assert fake.writes == []
