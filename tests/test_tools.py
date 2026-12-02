"""source_issue and priority wiring through the agent tools (#97/#389).

``board_create_feature`` / ``board_update_feature`` gain an optional ``source_issue``
param — the ORIGINATING GitHub issue (a full issue URL or ``owner/repo#N``) the
loop's PR opener stamps as ``Fixes #N``. The tools forward it (quote-stripped) to
the store, which normalizes and stores it on the bead; an invalid value surfaces as
the store's named error through the tool's ``Error: …`` boundary. ``board_update_feature``
also forwards an explicitly supplied priority, including 0, while omission stays a no-op.

Tool-level flows patch ``project_board.store.get_store`` exactly as
test_board_create_feature_dedup does; the store's own normalize/store/project logic
is pinned in test_store.py.
"""

from __future__ import annotations

import json

import project_board as pb


class _RecordingStore:
    """Records the kwargs board_create_feature hands ``create_feature`` (``list_features``
    stays empty, so the dedup guard never fires)."""

    def __init__(self):
        self.created = None

    def list_features(self, state=None):
        return []

    def create_feature(self, title, **kw):
        self.created = {"title": title, **kw}
        return {"id": "bd-1", "title": title, "board_state": "backlog"}


class _UpdateRecordingStore:
    """Records the kwargs board_update_feature hands ``update_feature``."""

    def __init__(self):
        self.updated = None

    def update_feature(self, fid, **kw):
        self.updated = {"fid": fid, **kw}
        return {"id": fid, "title": "T", "board_state": "backlog"}


def _get_tool(name, cfg=None):
    tools = {t.name: t for t in pb._board_tools(cfg or {})}
    return tools[name]


# ── board_create_feature forwards source_issue to the store ─────────────────────────


def test_create_tool_forwards_source_issue(monkeypatch):
    fake = _RecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    create = _get_tool("board_create_feature")

    out = json.loads(create.invoke({"title": "T", "spec": "s", "source_issue": "acme/widgets#8"}))

    assert out["id"] == "bd-1"
    assert fake.created["source_issue"] == "acme/widgets#8"


def test_create_tool_strips_wrapping_quotes_off_source_issue(monkeypatch):
    fake = _RecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    create = _get_tool("board_create_feature")

    create.invoke({"title": "T", "spec": "s", "source_issue": '"https://github.com/acme/widgets/issues/8"'})

    assert fake.created["source_issue"] == "https://github.com/acme/widgets/issues/8"


def test_create_tool_defaults_source_issue_to_empty(monkeypatch):
    fake = _RecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    create = _get_tool("board_create_feature")

    create.invoke({"title": "T", "spec": "s"})

    assert fake.created["source_issue"] == ""  # unset — the store writes no source-issue line


# ── board_update_feature forwards source_issue to the store ─────────────────────────


def test_update_tool_forwards_source_issue(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "source_issue": "https://github.com/acme/widgets/issues/9"})

    assert fake.updated["source_issue"] == "https://github.com/acme/widgets/issues/9"


def test_update_tool_treats_absent_or_whitespace_source_issue_as_none(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "spec": "s"})
    assert fake.updated["source_issue"] is None  # absent → don't touch the field

    update.invoke({"feature_id": "bd-1", "source_issue": "   "})
    assert fake.updated["source_issue"] is None  # blank, never a "set it" signal


def test_update_tool_forwards_priority_zero(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "priority": 0})

    assert fake.updated["priority"] == 0


def test_update_tool_omitted_priority_is_none(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "spec": "s"})

    assert "priority" not in fake.updated


# ── the store's named rejection surfaces through the tool boundary ──────────────────


def _stateful_board(make_board, monkeypatch, labels=()):
    """A REAL BeadsBoard (fake `br`) so the store's normalize/reject path runs end to
    end under the tool — the invalid-format error must reach the agent by name."""
    state = {"id": "bd-1", "title": "T", "board_state": "backlog", "labels": list(labels)}
    calls = []

    def run_impl(*args, want_json=False, with_has_more=False):
        calls.append(args)
        if args and args[0] == "create":
            return "bd-1"
        if args and args[0] == "show":
            return [dict(state, status="open")]
        return ([], None) if with_has_more else ([] if want_json else "")

    b = make_board(run_impl)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: b)
    return b, calls


def test_create_tool_surfaces_the_named_invalid_source_issue_error(make_board, monkeypatch):
    _b, calls = _stateful_board(make_board, monkeypatch)
    create = _get_tool("board_create_feature")

    out = create.invoke({"title": "T", "spec": "s", "source_issue": "not-an-issue"})

    assert out.startswith("Error:") and "invalid source_issue" in out
    assert not any(c and c[0] == "create" for c in calls)  # rejected before minting a bead


def test_update_tool_surfaces_the_named_invalid_source_issue_error(make_board, monkeypatch):
    _b, calls = _stateful_board(make_board, monkeypatch)
    update = _get_tool("board_update_feature")

    out = update.invoke({"feature_id": "bd-1", "source_issue": "123"})  # bare number: no repo

    assert out.startswith("Error:") and "invalid source_issue" in out
    assert not any(c and c[0] == "update" for c in calls)  # nothing written


def test_update_tool_surfaces_invalid_priority_range_and_writes_nothing(make_board, monkeypatch):
    _b, calls = _stateful_board(make_board, monkeypatch)
    update = _get_tool("board_update_feature")

    out = update.invoke({"feature_id": "bd-1", "title": "Renamed", "priority": 5})

    assert out.startswith("Error:") and "accepted range is 0 to 4" in out
    assert not any(c and c[0] == "update" for c in calls)


def test_create_tool_lands_the_normalized_source_note_end_to_end(make_board, monkeypatch):
    """Tool → store → bead: a full issue URL goes in, the single `source-issue:
    owner/repo#N` notes line comes out on the `br update` — the value
    _source_issue() reads back. Never a label: beads' label validator rejects the
    `/` and `#` the slug needs (#101)."""
    _b, calls = _stateful_board(make_board, monkeypatch)
    create = _get_tool("board_create_feature")

    out = json.loads(create.invoke({"title": "T", "spec": "s", "source_issue": "https://github.com/o/r/issues/12"}))

    assert out["id"] == "bd-1"
    update = next(c for c in calls if c and c[0] == "update")
    assert "--notes=source-issue: o/r#12" in update
    assert "--add-label" not in update


# ── board_get_feature: the read half of a read-modify-write (bd-171) ─────────────


class _RoundTripStore:
    """``update_feature`` writes fields onto an in-memory feature; ``get_feature``
    reads them back — so a board_update_feature → board_get_feature round-trip proves
    the read tool surfaces exactly what the write tool stored."""

    def __init__(self):
        self.f = {
            "id": "bd-1",
            "title": "T",
            "spec": "",
            "acceptance_criteria": "",
            "design": "",
            "board_state": "backlog",
            "labels": [],
            "pr_url": "",
            "difficulty": "",
            "files_to_modify": [],
            "foundation": False,
            "priority": 2,
            "source_issue": "",
            "depends_on": [],
            "open_depends_on": [],
        }

    def update_feature(
        self,
        fid,
        *,
        title=None,
        spec=None,
        acceptance_criteria=None,
        design=None,
        files_to_modify=None,
        difficulty=None,
        depends_on=None,
        foundation=None,
        source_issue=None,
        priority=None,
        audit_actor="board-loop",
    ):
        if title is not None:
            self.f["title"] = title
        if spec is not None:
            self.f["spec"] = spec
        if acceptance_criteria is not None:
            self.f["acceptance_criteria"] = acceptance_criteria
        if design is not None:
            self.f["design"] = design
        if files_to_modify is not None:
            self.f["files_to_modify"] = files_to_modify
        if difficulty is not None:
            self.f["difficulty"] = difficulty
        if priority is not None:
            self.f["priority"] = priority
        return {"id": fid, "title": self.f["title"], "board_state": self.f["board_state"]}

    def get_feature(self, fid):
        return dict(self.f) if fid == self.f["id"] else None


def test_get_feature_round_trips_values_written_by_update(monkeypatch):
    fake = _RoundTripStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")
    get = _get_tool("board_get_feature")

    update.invoke(
        {
            "feature_id": "bd-1",
            "title": "Renamed feature",
            "spec": "the new spec",
            "acceptance_criteria": "WHEN x THE SYSTEM SHALL y",
            "files_to_modify": "a.py, b.py",
            "difficulty": "medium",
        }
    )
    out = json.loads(get.invoke({"feature_id": "bd-1"}))

    assert out["title"] == "Renamed feature"
    assert out["spec"] == "the new spec"
    assert out["acceptance_criteria"] == "WHEN x THE SYSTEM SHALL y"
    assert out["files_to_modify"] == ["a.py", "b.py"]  # tool split → stored → read back
    assert out["difficulty"] == "medium"
    assert out["state"] == "backlog"  # board_state surfaced as `state`


def test_get_feature_surfaces_both_dependency_views(monkeypatch):
    """AC (bd-171 review-fix): a feature with one closed + one open blocker returns
    BOTH in `depends_on` (the ledger) but only the open one in `open_depends_on`."""

    class _S:
        def get_feature(self, fid):
            if fid != "bd-1":
                return None
            return {
                "id": "bd-1",
                "title": "T",
                "spec": "s",
                "acceptance_criteria": "ac",
                "design": "",
                "board_state": "ready",
                "labels": ["ready"],
                "pr_url": "",
                "difficulty": "",
                "files_to_modify": [],
                "foundation": False,
                "priority": 2,
                "source_issue": "",
                "depends_on": ["bd-a", "bd-b"],  # every blocking edge (the ledger)
                "open_depends_on": ["bd-b"],  # only the still-open blocker
            }

    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: _S())
    out = json.loads(_get_tool("board_get_feature").invoke({"feature_id": "bd-1"}))
    assert out["depends_on"] == ["bd-a", "bd-b"]
    assert out["open_depends_on"] == ["bd-b"]


def test_get_feature_end_to_end_through_the_projection(make_board, monkeypatch):
    """board_get_feature → store.get_feature → _project: the closed/open blocker split
    is computed by the REAL projection off a `br show` bead, not hand-fed by a fake."""
    bead = {
        "id": "bd-1",
        "title": "T",
        "status": "open",
        "labels": ["ready", "diff:medium"],
        "description": "the spec",
        "acceptance_criteria": "WHEN x THE SYSTEM SHALL y",
        "external_ref": "https://example/pr/1",
        "dependencies": [
            {"id": "bd-a", "dependency_type": "blocks", "status": "closed"},
            {"id": "bd-b", "dependency_type": "blocks", "status": "open"},
        ],
    }

    def run_impl(*args, want_json=False):
        if args and args[0] == "show":
            return [bead]
        return [] if want_json else ""

    b = make_board(run_impl)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: b)
    out = json.loads(_get_tool("board_get_feature").invoke({"feature_id": "bd-1"}))

    assert out["spec"] == "the spec"
    assert out["state"] == "ready"
    assert out["pr_url"] == "https://example/pr/1"
    assert out["difficulty"] == "medium"
    assert out["depends_on"] == ["bd-a", "bd-b"]  # ledger
    assert out["open_depends_on"] == ["bd-b"]  # live subset


def test_get_feature_unknown_id_surfaces_a_named_error(monkeypatch):
    class _S:
        def get_feature(self, fid):
            return None

    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: _S())
    out = _get_tool("board_get_feature").invoke({"feature_id": "nope"})
    assert out.startswith("Error:") and "unknown feature" in out


# ── board_comments: bounded read-only comment history (#396) ───────────────────────


class _CommentStore:
    def __init__(self, comments=(), error=""):
        self.comments = list(comments)
        self.error = error
        self.calls = []

    def feature_comments(self, fid, *, records=False, unknown_ok=True):
        self.calls.append((fid, records, unknown_ok))
        if self.error:
            raise pb.store.BoardError(self.error)
        return list(self.comments)


def test_board_comments_is_registered_and_reads_comment_records(monkeypatch):
    fake = _CommentStore([{"position": 0, "text": "first"}])
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = json.loads(_get_tool("board_comments").invoke({"feature_id": "bd-1"}))

    assert out["feature_id"] == "bd-1"
    assert out["comments"] == [{"position": 0, "text": "first"}]
    assert fake.calls == [("bd-1", True, False)]


def test_board_comments_normalizes_upstream_shapes_and_orders_oldest_first(make_board, monkeypatch):
    bead = {
        "id": "bd-1",
        "status": "open",
        "comments": [
            {"id": 2, "body": "  second  ", "author": {"login": "bob"}, "created_at": "2026-01-02T00:00:00Z"},
            {"comment_id": "c1", "text": "first", "created_by": "alice", "timestamp": "2026-01-01T00:00:00Z"},
            {"uuid": "c3", "content": "third", "user": {"name": "Cara"}, "time": "2026-01-03T00:00:00Z"},
            {"text": "   "},
        ],
    }
    b = make_board(lambda *args, want_json=False: [bead] if args and args[0] == "show" else [])
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: b)

    out = json.loads(_get_tool("board_comments").invoke({"feature_id": "bd-1", "page_size": 10}))

    assert [c["text"] for c in out["comments"]] == ["first", "second", "third"]
    assert [c["position"] for c in out["comments"]] == [0, 1, 2]
    assert out["comments"][0] == {
        "id": "c1",
        "author": "alice",
        "timestamp": "2026-01-01T00:00:00Z",
        "text": "first",
        "position": 0,
    }
    assert out["comments"][1]["id"] == "2"
    assert out["comments"][1]["author"] == "bob"
    assert out["comments"][2]["author"] == "Cara"


def test_board_comments_assigns_stable_positions_when_metadata_is_absent(make_board, monkeypatch):
    bead = {
        "id": "bd-1",
        "status": "open",
        "comments": ["  one  ", {"comment": "two"}, {"body": ""}, {"body": "three"}],
    }
    b = make_board(lambda *args, want_json=False: [bead] if args and args[0] == "show" else [])
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: b)

    out = json.loads(_get_tool("board_comments").invoke({"feature_id": "bd-1"}))

    assert out["comments"] == [
        {"text": "one", "position": 0},
        {"text": "two", "position": 1},
        {"text": "three", "position": 2},
    ]


def test_board_comments_paginates_with_explicit_continuation(monkeypatch):
    fake = _CommentStore(
        [
            {"position": 0, "text": "one"},
            {"position": 1, "text": "two"},
            {"position": 2, "text": "three"},
        ]
    )
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = json.loads(_get_tool("board_comments").invoke({"feature_id": "bd-1", "page_size": 2, "offset": 1}))

    assert out["offset"] == 1
    assert out["page_size"] == 2
    assert out["count"] == 2
    assert out["total"] == 3
    assert out["has_more"] is False
    assert out["next_offset"] is None
    assert [c["text"] for c in out["comments"]] == ["two", "three"]


def test_board_comments_continuation_signals_more_pages(monkeypatch):
    fake = _CommentStore(
        [
            {"position": 0, "text": "one"},
            {"position": 1, "text": "two"},
            {"position": 2, "text": "three"},
        ]
    )
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)

    out = json.loads(_get_tool("board_comments").invoke({"feature_id": "bd-1", "page_size": 2, "offset": 0}))

    assert out["has_more"] is True
    assert out["next_offset"] == 2
    assert [c["text"] for c in out["comments"]] == ["one", "two"]


def test_board_comments_known_feature_with_no_comments_returns_empty_page(monkeypatch):
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: _CommentStore([]))

    out = json.loads(_get_tool("board_comments").invoke({"feature_id": "bd-empty"}))

    assert out == {
        "feature_id": "bd-empty",
        "offset": 0,
        "page_size": 50,
        "count": 0,
        "total": 0,
        "has_more": False,
        "next_offset": None,
        "comments": [],
    }


def test_board_comments_unknown_feature_surfaces_named_error(monkeypatch):
    monkeypatch.setattr(
        "project_board.store.get_store",
        lambda **_kw: _CommentStore(error="unknown feature 'bd-missing'"),
    )

    out = _get_tool("board_comments").invoke({"feature_id": "bd-missing"})

    assert out.startswith("Error:") and "unknown feature 'bd-missing'" in out


def test_board_comments_reconstructs_audit_from_multiple_pages(monkeypatch):
    fake = _CommentStore([{"position": i, "text": f"comment {i}"} for i in range(5)])
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    tool = _get_tool("board_comments")

    offset = 0
    reconstructed = []
    while True:
        page = json.loads(tool.invoke({"feature_id": "bd-1", "page_size": 2, "offset": offset}))
        reconstructed.extend(c["text"] for c in page["comments"])
        if not page["has_more"]:
            break
        offset = page["next_offset"]

    assert reconstructed == ["comment 0", "comment 1", "comment 2", "comment 3", "comment 4"]


def test_board_comments_rejects_unbounded_or_invalid_page_requests(monkeypatch):
    fake = _CommentStore([{"position": 0, "text": "one"}])
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    tool = _get_tool("board_comments")

    assert tool.invoke({"feature_id": "bd-1", "page_size": 0}).startswith("Error: page_size")
    assert tool.invoke({"feature_id": "bd-1", "page_size": 101}).startswith("Error: page_size")
    assert tool.invoke({"feature_id": "bd-1", "offset": -1}).startswith("Error: offset")
    assert fake.calls == []
