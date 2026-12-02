"""#880 (last slice): a task cannot close to `done` silently.

A cancelled execute task later read `done` with an empty deliverable, an open requirement
and no comments — nothing on the board said what ran or why it closed. A task with an EMPTY
deliverable and OPEN requirements now reaches `done` only through board_deliver +
board_verify, or with a reason that is written to the card as a comment before the close.

Real `br` for every state assertion (the test_task_delivery_review_432 pattern); the fake-`br`
tests pin the record_merge comment order and the tool/API surfacing.
"""

from __future__ import annotations

import shutil

import pytest

from project_board import store as store_mod
from project_board.store import BeadsBoard, BoardError

requires_br = pytest.mark.skipif(
    shutil.which(store_mod.BR) is None,
    reason="real `br` (beads) CLI not on PATH — see tests/test_integration.py (CI sets PB_REQUIRE_BR=1)",
)

CRITERIA = "- the decision names the chosen option\n- the decision names a rejected option"


@pytest.fixture
def board(tmp_path):
    return BeadsBoard(repo=str(tmp_path), actor="test")


def _in_progress_task(board, assignee="alice"):
    t = board.create_feature(
        "Decide", spec="Record the decision.", acceptance_criteria=CRITERIA, issue_type="task", assignee=assignee
    )
    board.mark_ready(t["id"])
    assert board.claim_task(t["id"], assignee=assignee)["board_state"] == "in_progress"
    return t["id"]


def _in_progress_feature(board):
    f = board.create_feature(
        "Build it", spec="Do the thing.", acceptance_criteria=CRITERIA, files_to_modify=["app.py (new)"]
    )
    board.mark_ready(f["id"])
    assert board.claim(f["id"])["board_state"] == "in_progress"
    return f["id"]


# ── 1. refused without a reason; the task stays put ──────────────────────────────────


@requires_br
@pytest.mark.parametrize("reason", ["", "   "])
def test_mark_done_refuses_a_silent_task_close(board, reason):
    fid = _in_progress_task(board)
    before = board.get_feature(fid)
    assert not before["deliverable"] and before["requirements"]
    with pytest.raises(BoardError) as exc:
        board.mark_done(fid, reason=reason)
    msg = str(exc.value)
    assert "empty deliverable" in msg
    assert "r1" in msg and "r2" in msg
    after = board.get_feature(fid)
    assert after["board_state"] == "in_progress"
    assert not any("done" in c for c in board.feature_comments(fid))


# ── 2. a reason closes it and lands as a comment ────────────────────────────────────


@requires_br
def test_mark_done_with_a_reason_closes_the_task_and_comments_the_reason(board):
    fid = _in_progress_task(board)
    out = board.mark_done(fid, reason="superseded by bd-xyz; nothing left to run")
    assert out["board_state"] == "done"
    comments = board.feature_comments(fid)
    assert any("superseded by bd-xyz; nothing left to run" in c for c in comments)


def test_mark_done_reason_comment_is_strict_for_a_silent_task(make_board, monkeypatch):
    """A failed audit comment must leave the card open, not done with no trail."""
    calls = []

    def run(*args, want_json=False):
        calls.append(args)
        if args[0] == "comments":
            raise BoardError("br comments add failed")
        return []

    b = make_board(run)
    monkeypatch.setattr(
        b,
        "get_feature",
        lambda fid: {
            "id": fid,
            "board_state": "in_progress",
            "issue_type": "task",
            "deliverable": "",
            "requirements": [{"id": "r1", "text": "x", "status": "open"}],
            "labels": [],
        },
    )
    with pytest.raises(BoardError):
        b.mark_done("bd-1", reason="why")
    assert not any(c[0] == "close" for c in calls)


# ── 3. deliver + verify is unchanged ───────────────────────────────────────────────


@requires_br
def test_deliver_then_verify_still_reaches_done(board):
    fid = _in_progress_task(board)
    board.record_delivery(fid, text="The decision doc.")
    out = board.record_verification(fid, approved=True, by="reviewer")
    assert out["board_state"] == "done"


@requires_br
def test_mark_done_on_a_task_with_a_deliverable_needs_no_reason(board):
    fid = _in_progress_task(board)
    board.record_delivery(fid, text="The decision doc.")
    assert board.mark_done(fid)["board_state"] == "done"


# ── 4. non-task features are unchanged ─────────────────────────────────────────────


@requires_br
def test_mark_done_on_a_feature_without_a_reason_still_works(board):
    fid = _in_progress_feature(board)
    assert board.mark_done(fid)["board_state"] == "done"


# ── record_merge: the PR url is the reason, commented before the close ──────────────


def test_record_merge_comments_before_closing_a_silent_task(make_board, monkeypatch):
    calls = []

    def run(*args, want_json=False):
        calls.append(args)
        return []

    b = make_board(run)
    row = {"id": "bd-1", "board_state": "in_review", "issue_type": "task", "labels": []}
    full = {**row, "deliverable": "", "requirements": [{"id": "r1", "text": "x", "status": "open"}]}
    monkeypatch.setattr(b, "_find_by_external_ref", lambda ref: row)
    monkeypatch.setattr(b, "get_feature", lambda fid: full)
    b.record_merge(pr_url="https://github.com/o/r/pull/9")
    kinds = [c[0] for c in calls]
    assert "comments" in kinds and "close" in kinds
    assert kinds.index("comments") < kinds.index("close")
    comment = next(c for c in calls if c[0] == "comments")
    assert "https://github.com/o/r/pull/9" in comment[-1] and "r1" in comment[-1]


# ── the tool and the API surface the refusal as-is ─────────────────────────────────

_SILENT_TASK = {
    "id": "bd-1",
    "board_state": "in_progress",
    "issue_type": "task",
    "deliverable": "",
    "requirements": [{"id": "r1", "text": "x", "status": "open"}],
    "labels": [],
}


def _silent_board(make_board, monkeypatch):
    calls = []

    def run(*args, want_json=False):
        calls.append(args)
        return [] if want_json else ""

    b = make_board(run)
    monkeypatch.setattr(b, "get_feature", lambda fid: dict(_SILENT_TASK, id=fid))
    return b, calls


def test_board_mark_done_tool_surfaces_the_refusal(make_board, monkeypatch):
    import project_board as pb

    b, calls = _silent_board(make_board, monkeypatch)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: b)
    tool = {t.name: t for t in pb._board_tools({})}["board_mark_done"]
    out = tool.invoke({"feature_id": "bd-1"})
    with pytest.raises(BoardError) as exc:
        b.mark_done("bd-1")
    assert out == f"Error: {exc.value}"
    assert "empty deliverable" in out and "r1" in out
    assert not any(c[0] in ("close", "comments") for c in calls)


def test_done_route_surfaces_the_refusal_as_400(make_board, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from project_board import api

    b, calls = _silent_board(make_board, monkeypatch)
    monkeypatch.setattr(api, "get_store", lambda **_kw: b)
    app = FastAPI()
    app.include_router(api.build_data_router({}), prefix="/api/plugins/project_board")
    r = TestClient(app).post("/api/plugins/project_board/features/bd-1/done", json={})
    with pytest.raises(BoardError) as exc:
        b.mark_done("bd-1")
    assert r.status_code == 400 and r.json()["detail"] == str(exc.value)
    assert not any(c[0] == "close" for c in calls)
