"""Session provenance is best-effort, per call, and shares the existing audit."""

import json
import sys
import types

import pytest

import project_board as pb


CASES = [
    ("board_update_feature", {"spec": "private spec body"}, "updated fields: spec"),
    ("board_mark_ready", {}, "marked ready"),
    ("board_mark_designing", {"note": "waiting for decision"}, "designing: waiting for decision"),
    ("board_mark_designing", {}, "designing"),
    ("board_block_feature", {"reason": "waiting for decision", "owner": "agent"}, "blocked: waiting for decision"),
    ("board_unblock_feature", {}, "unblocked"),
    ("board_cancel_feature", {"reason": "duplicate"}, "cancelled: duplicate"),
    ("board_hold_merge", {"reason": "operator review"}, "merge-hold set: operator review"),
    ("board_release_merge_hold", {}, "merge-hold released"),
    ("board_hold_worktree", {"reason": "manual repair"}, "worktree-hold set: manual repair"),
    ("board_release_worktree_hold", {}, "worktree-hold released"),
]


@pytest.fixture
def wired(make_board, monkeypatch):
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return [] if kwargs.get("want_json") else ""

    board = make_board(run)
    feature = {"id": "bd-1", "title": "Card", "board_state": "backlog", "labels": [], "files_to_modify": []}
    monkeypatch.setattr(board, "get_feature", lambda fid: dict(feature) if fid == "bd-1" else None)
    monkeypatch.setattr(board, "_prepare_ready", lambda fid: board._require(fid))
    monkeypatch.setattr(pb, "_ready_dry_run", lambda *args: {})
    monkeypatch.setattr("project_board.store.get_store", lambda **kwargs: board)
    return board, feature, calls


def resolver(monkeypatch, mode):
    package = types.ModuleType("tools")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "tools", package)
    if mode == "absent":
        monkeypatch.setitem(sys.modules, "tools.session", None)
        return
    session = types.ModuleType("tools.session")

    def resolve(state):
        if mode == "error":
            raise RuntimeError("resolver unavailable")
        return "chat-a" if state and state.get("session_id") == "job:X" else ""

    if mode != "older":
        session._origin_session_from = resolve
    monkeypatch.setitem(sys.modules, "tools.session", session)


@pytest.mark.parametrize("name,args,note", CASES)
@pytest.mark.parametrize("mode", ["resolved", "absent", "error", "older", "no-state"])
def test_tools_record_one_attributed_comment(wired, monkeypatch, name, args, note, mode):
    _, feature, calls = wired
    resolver(monkeypatch, mode)
    if name == "board_release_merge_hold":
        feature["labels"] = ["merge-hold"]
    elif name == "board_release_worktree_hold":
        feature["labels"] = ["worktree-hold"]
    tool = {t.name: t for t in pb._board_tools({})}[name]
    payload = {"feature_id": "bd-1", **args}
    if mode != "no-state":
        payload["state"] = {"session_id": "job:X"}
    out = tool.invoke(payload)
    assert json.loads(out)["id"] == "bd-1"
    comments = [call[3] for call in calls if call[:2] == ("comments", "add")]
    actor = "session chat-a" if mode == "resolved" else "unknown"
    assert comments == [f"{note}\nactor: {actor}"]
    assert "private spec body" not in comments[0]


@pytest.mark.parametrize(
    "method,args,kwargs",
    [
        ("update_feature", (), {"spec": "new"}),
        ("mark_ready", (), {}),
        ("mark_designing", (), {}),
        ("flag_blocked", ("automatic failure",), {"automatic": True}),
        ("clear_blocked", (), {}),
        ("cancel_feature", (), {}),
        ("set_merge_hold", ("review",), {}),
        ("release_merge_hold", (), {}),
    ],
)
def test_store_helpers_default_to_board_loop(wired, method, args, kwargs):
    board, feature, calls = wired
    if method == "release_merge_hold":
        feature["labels"] = ["merge-hold"]
    getattr(board, method)("bd-1", *args, **kwargs)
    comments = [call[3] for call in calls if call[:2] == ("comments", "add")]
    assert len(comments) == 1
    assert comments[0].splitlines()[-1] == "actor: board-loop"


def test_noop_update_and_hold_release_do_not_comment(wired):
    board, _, calls = wired
    board.update_feature("bd-1", title=" ", difficulty=" ", foundation=False)
    board.release_merge_hold("bd-1")
    assert not [call for call in calls if call[:2] == ("comments", "add")]


def test_missing_card_writes_nothing(wired):
    board, _, calls = wired
    from project_board.store import BoardError

    with pytest.raises(BoardError, match="unknown feature"):
        board.update_feature("missing", spec="new")
    assert calls == []


def test_actor_does_not_leak_to_the_next_store_call(wired, monkeypatch):
    board, _, calls = wired
    resolver(monkeypatch, "resolved")
    tool = {t.name: t for t in pb._board_tools({})}["board_mark_designing"]
    tool.invoke({"feature_id": "bd-1", "state": {"session_id": "job:X"}})
    board.mark_designing("bd-1")
    comments = [call[3] for call in calls if call[:2] == ("comments", "add")]
    assert comments == ["designing\nactor: session chat-a", "designing\nactor: board-loop"]


def test_projection_keeps_actor_out_of_block_reason(wired):
    board, _, _ = wired
    from project_board.store import _actor_comment

    reason = "first line\nsecond line\nwork-location context: []"
    comment = _actor_comment("blocked: " + reason, "session chat-a")
    feature = board._project({"id": "bd-1", "status": "open", "labels": ["blocked"], "comments": [{"text": comment}]})
    assert feature["blocked_reason"] == reason
    assert json.loads(comment.split("work-location context: ")[1]) == []


def test_partial_dependency_update_audits_only_successful_fields(wired, monkeypatch):
    board, _, calls = wired
    from project_board.store import BoardError

    def add(fid, dep):
        if dep == "missing":
            raise BoardError("missing dependency")

    monkeypatch.setattr(board, "add_dependency", add)
    result = board.update_feature("bd-1", spec="hidden", depends_on=["ok", "missing"])
    assert result["enrichment_failed"]
    assert result["missing_fields"] == ["depends_on(missing)"]
    comments = [call[3] for call in calls if call[:2] == ("comments", "add")]
    assert comments == ["updated fields: spec, depends_on\nactor: board-loop"]
