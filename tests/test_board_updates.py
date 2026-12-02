"""board_update_feature + Ready-gate messaging + input hygiene (#79).

Three behaviours that together fix the 'unrepairable bead' trap:
  1. ``BeadsBoard.update_feature`` / the ``board_update_feature`` tool partially update a
     feature's fields, so a bead that misses a Ready-gate field can be repaired in place
     and then pass ``board_mark_ready`` — no cancel-and-recreate.
  2. the Ready gate's rejection names the missing fields AND points at the update tool.
  3. ``board_create_feature`` peels one symmetric layer of literal wrapping double quotes
     off its string args before storage.

Store-level flows use the ``make_board`` fixture (a fake ``br``); the tool-level flows
patch ``project_board.store.get_store`` exactly as test_board_create_feature_dedup does.
"""

from __future__ import annotations

import json

import pytest

import project_board as pb
from project_board.store import BoardError


class _StatefulBr:
    """A fake ``_run`` backed by one mutable feature dict: an ``update`` carrying
    ``--description`` / ``--acceptance-criteria`` / ``--design`` / ``--notes`` /
    ``--add-label`` writes through to the dict, so a store method's effect is observable
    via ``get_feature`` (which each test points at the same dict). Every call is recorded
    so the emitted ``br`` args can be asserted."""

    _FIELD_FLAGS = {
        "--title": "title",
        "--description": "spec",
        "--acceptance-criteria": "acceptance_criteria",
        "--design": "design",
    }

    def __init__(self, state):
        self.state = state
        self.calls = []

    def __call__(self, *args, want_json=False, with_has_more=False):
        self.calls.append(args)
        if args and args[0] == "update":
            i = 2
            while i < len(args):
                tok = args[i]
                # Fields arrive either as plain `--flag value` (labels) or the leading-dash-
                # safe `--flag=value` form the value fields now use (#85). Normalize both.
                if tok.startswith("--") and "=" in tok:
                    flag, _, val = tok.partition("=")
                    step = 1
                elif tok in self._FIELD_FLAGS or tok in ("--notes", "--add-label"):
                    flag = tok
                    val = args[i + 1] if i + 1 < len(args) else ""
                    step = 2
                else:
                    i += 1
                    continue
                if flag in self._FIELD_FLAGS:
                    self.state[self._FIELD_FLAGS[flag]] = val
                elif flag == "--notes":
                    self.state["files_to_modify"] = [p.strip() for p in val.splitlines() if p.strip()]
                elif flag == "--add-label":
                    self.state.setdefault("labels", []).append(val)
                i += step
        return ([], None) if with_has_more else ([] if want_json else "")

    def cmds(self, name):
        return [a for a in self.calls if a and a[0] == name]


class _RecordingStore:
    """Records the kwargs board_create_feature hands ``create_feature`` (``list_features``
    stays empty, so the dedup guard never fires), letting the stored, post-hygiene values
    be asserted."""

    def __init__(self):
        self.created = None

    def list_features(self, state=None):
        return []

    def create_feature(self, title, **kw):
        self.created = {"title": title, **kw}
        return {"id": "bd-1", "title": title, "board_state": "backlog"}


class _UpdateRecordingStore:
    """Records the kwargs board_update_feature hands ``update_feature``, so the exact
    (post-hygiene) ``difficulty`` value the tool forwards to the store can be asserted."""

    def __init__(self):
        self.updated = None

    def update_feature(self, fid, **kw):
        self.updated = {"fid": fid, **kw}
        return {"id": fid, "title": "T", "board_state": "backlog"}


def _get_tool(name, cfg=None):
    tools = {t.name: t for t in pb._board_tools(cfg or {})}
    return tools[name]


# ── input hygiene: strip one symmetric layer of literal wrapping double quotes ──────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('"Fix the thing"', "Fix the thing"),
        ('""double""', '"double"'),
        ("no quotes", "no quotes"),
        ('"lopsided', '"lopsided'),
        ('lopsided"', 'lopsided"'),
        ('""', ""),
        ('"', '"'),
        ("", ""),
        ('a"b"c', 'a"b"c'),
    ],
)
def test_strip_wrapping_quotes_peels_exactly_one_symmetric_layer(raw, expected):
    assert pb._strip_wrapping_quotes(raw) == expected


def test_board_create_feature_strips_wrapping_quotes_before_storage(monkeypatch):
    fake = _RecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    create = _get_tool("board_create_feature")

    args = {
        "title": '"Add search bar"',
        "spec": '"lets a user search"',
        "acceptance_criteria": '"WHEN a query is typed THE SYSTEM SHALL filter"',
        "files_to_modify": '"src/search.py"',
        "design": '"a debounced input"',
    }
    out = json.loads(create.invoke(args))

    # the tool echoes the STORED (de-quoted) title, and every field lands unwrapped.
    assert out["title"] == "Add search bar"
    assert fake.created["title"] == "Add search bar"
    assert fake.created["spec"] == "lets a user search"
    assert fake.created["acceptance_criteria"] == "WHEN a query is typed THE SYSTEM SHALL filter"
    assert fake.created["design"] == "a debounced input"
    # de-quoted THEN split, so the wrapping quotes never reach the stored path.
    assert fake.created["files_to_modify"] == ["src/search.py"]


# ── the Ready gate names the missing fields AND points at the repair tool ───────────


def test_ready_gate_message_names_missing_fields_and_suggests_update_tool(make_board, monkeypatch):
    b = make_board(lambda *a, **k: None)
    feature = {
        "id": "bd-1",
        "board_state": "backlog",
        "spec": "",
        "acceptance_criteria": "",
        "files_to_modify": [],
    }
    monkeypatch.setattr(b, "get_feature", lambda fid: feature)

    with pytest.raises(BoardError) as exc:
        b.mark_ready("bd-1")

    msg = str(exc.value)
    assert "spec" in msg
    assert "acceptance_criteria" in msg
    assert "files_to_modify" in msg
    assert "board_update_feature" in msg


# ── update_feature: the store-level partial write ───────────────────────────────────


def test_update_feature_writes_only_the_passed_fields(make_board, monkeypatch):
    state = {"id": "bd-1", "board_state": "backlog", "labels": []}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1", acceptance_criteria="AC", files_to_modify=["x.py", "y.py"])

    (call,) = br.cmds("update")
    # value fields ride in the leading-dash-safe `--flag=value` form (#85)
    assert call == ("update", "bd-1", "--acceptance-criteria=AC", "--notes=x.py\ny.py")


def test_update_feature_replaces_a_stale_difficulty_label(make_board, monkeypatch):
    state = {"id": "bd-1", "board_state": "backlog", "labels": ["diff:small", "ready"]}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1", difficulty="Large")

    (call,) = br.cmds("update")
    assert call == ("update", "bd-1", "--remove-label", "diff:small", "--add-label", "diff:large")


def test_update_feature_with_nothing_to_change_makes_no_update_call(make_board, monkeypatch):
    state = {"id": "bd-1", "board_state": "backlog", "labels": []}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1")

    assert br.cmds("update") == []


# ── title: rename in place, same partial-update contract as every other field ───────


def test_update_feature_title_round_trips_and_leaves_other_fields_untouched(make_board, monkeypatch):
    state = {
        "id": "bd-1",
        "title": "Old title",
        "board_state": "backlog",
        "spec": "do the thing",
        "acceptance_criteria": "AC",
        "labels": ["diff:small"],
    }
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    f = b.update_feature("bd-1", title="New title")

    # value fields ride in the leading-dash-safe `--flag=value` form (#85)
    (call,) = br.cmds("update")
    assert call == ("update", "bd-1", "--title=New title")
    # round-trip: the rename landed and is readable back off the projection …
    assert f["title"] == "New title"
    assert state["title"] == "New title"
    # … and every other field survived untouched.
    assert state["spec"] == "do the thing"
    assert state["acceptance_criteria"] == "AC"
    assert state["labels"] == ["diff:small"]


def test_update_feature_trims_the_title_before_writing(make_board, monkeypatch):
    state = {"id": "bd-1", "title": "Old", "board_state": "backlog", "labels": []}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1", title="  New title  ")

    (call,) = br.cmds("update")
    assert call == ("update", "bd-1", "--title=New title")


def test_update_feature_with_whitespace_only_title_is_a_noop(make_board, monkeypatch):
    state = {"id": "bd-1", "title": "Old title", "board_state": "backlog", "labels": []}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1", title="   ")

    # whitespace collapses to empty → no update call at all; the old title survives.
    assert br.cmds("update") == []
    assert state["title"] == "Old title"


def test_update_feature_without_a_title_leaves_it_untouched(make_board, monkeypatch):
    state = {"id": "bd-1", "title": "Old title", "board_state": "backlog", "labels": []}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1", spec="new spec")

    (call,) = br.cmds("update")
    assert not any(a.startswith("--title") for a in call)
    assert state["title"] == "Old title"


def test_board_update_feature_tool_forwards_a_dequoted_title(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "title": '"New title"'})

    # wrapping quotes are peeled before the store sees the value (create-tool hygiene).
    assert fake.updated["title"] == "New title"


def test_board_update_feature_tool_treats_empty_and_whitespace_title_as_none(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "spec": "s"})
    assert fake.updated["title"] is None  # omitted → untouched

    update.invoke({"feature_id": "bd-1", "title": "   "})
    assert fake.updated["title"] is None  # whitespace-only → untouched, never "set it"


# ── whitespace-only difficulty must never stamp a malformed `diff:` label (#79/#80) ──


def test_create_feature_trims_and_lowercases_the_difficulty_label(make_board, monkeypatch):
    state = {"id": "bd-1", "board_state": "backlog", "labels": []}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "_create", lambda *a, **k: "bd-1")
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.create_feature("T", difficulty=" Fast ")

    (call,) = br.cmds("update")
    assert call == ("update", "bd-1", "--add-label", "diff:fast")


def test_create_feature_with_whitespace_only_difficulty_adds_no_diff_label(make_board, monkeypatch):
    state = {"id": "bd-1", "board_state": "backlog", "labels": []}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "_create", lambda *a, **k: "bd-1")
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    # a foundation label rides alongside, so the update call still fires — proving it's
    # ONLY the malformed `diff:` label that's suppressed, not the whole update.
    b.create_feature("T", difficulty="   ", foundation=True)

    (call,) = br.cmds("update")
    added = [call[i + 1] for i, a in enumerate(call) if a == "--add-label"]
    assert added == ["foundation"]
    assert not any(l.startswith("diff:") for l in added)


def test_update_feature_trims_and_lowercases_the_difficulty_label(make_board, monkeypatch):
    state = {"id": "bd-1", "board_state": "backlog", "labels": ["diff:small", "ready"]}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1", difficulty=" Fast ")

    (call,) = br.cmds("update")
    assert call == ("update", "bd-1", "--remove-label", "diff:small", "--add-label", "diff:fast")


def test_update_feature_with_whitespace_only_difficulty_clears_nothing_and_adds_nothing(make_board, monkeypatch):
    state = {"id": "bd-1", "board_state": "backlog", "labels": ["diff:small", "ready"]}
    br = _StatefulBr(state)
    b = make_board(br)
    monkeypatch.setattr(b, "get_feature", lambda fid: state)

    b.update_feature("bd-1", difficulty="   ")

    # whitespace normalizes to empty → no update call at all; the stale diff:small survives.
    assert br.cmds("update") == []
    assert state["labels"] == ["diff:small", "ready"]


# ── the tool coerces a whitespace-only difficulty to None before the store sees it ──


def test_board_update_feature_tool_treats_whitespace_difficulty_as_none(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "difficulty": "   "})

    # None, never "   " — a truthy blank would reach the store as a "set difficulty" signal.
    assert fake.updated["difficulty"] is None


def test_board_update_feature_tool_forwards_a_real_difficulty(monkeypatch):
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")

    update.invoke({"feature_id": "bd-1", "difficulty": " Fast "})

    assert fake.updated["difficulty"] == "Fast"


# ── the whole flow: repair a rejected bead via the tools, then it goes ready ─────────


def test_update_tool_fills_a_missing_field_so_mark_ready_then_passes(make_board, monkeypatch):
    state = {
        "id": "bd-1",
        "title": "Repairable feature",
        "board_state": "backlog",
        "spec": "do the thing",
        "acceptance_criteria": "",
        "files_to_modify": ["a.py (new)"],  # (new) bypasses the path-existence gate (#110)
        "labels": [],
    }
    br = _StatefulBr(state)
    board = make_board(br)
    monkeypatch.setattr(board, "get_feature", lambda fid: state)
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: board)

    update = _get_tool("board_update_feature")
    mark_ready = _get_tool("board_mark_ready")

    # underspecced → the Ready gate refuses (the tool returns an "Error: …" string that
    # names the missing field and points at the repair tool).
    rejected = mark_ready.invoke({"feature_id": "bd-1"})
    assert "acceptance_criteria" in rejected
    assert "board_update_feature" in rejected

    # fill the missing field in place with the update tool …
    update.invoke({"feature_id": "bd-1", "acceptance_criteria": "WHEN x THE SYSTEM SHALL y"})
    assert state["acceptance_criteria"] == "WHEN x THE SYSTEM SHALL y"

    # … and now the SAME feature clears the gate (JSON echo, not an Error string).
    out = json.loads(mark_ready.invoke({"feature_id": "bd-1"}))
    assert out["id"] == "bd-1"
    assert ("update", "bd-1", "--add-label", "ready", "--remove-label", "designing") in br.calls


class _WarningStore:
    """create_feature returns the success-with-warning shape (post-#88 store contract)."""

    def list_features(self, state=None):
        return []

    def create_feature(self, title, **kw):
        return {
            "id": "bd-w1",
            "title": title,
            "board_state": "backlog",
            "enrichment_failed": True,
            "missing_fields": ["acceptance_criteria", "depends_on(bd-0)"],
            "warning": "feature bd-w1 was created but enrichment failed — repair with board_update_feature.",
        }


def test_create_tool_surfaces_the_success_with_warning_through_the_boundary(monkeypatch):
    """QA panel on PR #88 (cross-file): the tool must NOT strip enrichment_failed /
    missing_fields / warning — a clean-looking success would hide the repair contract
    from the agent and board_update_feature would never be invoked."""
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: _WarningStore())
    create = _get_tool("board_create_feature")

    out = json.loads(create.invoke({"title": "T", "spec": "s"}))

    assert out["id"] == "bd-w1"
    assert out["enrichment_failed"] is True
    assert out["missing_fields"] == ["acceptance_criteria", "depends_on(bd-0)"]
    assert "board_update_feature" in out["warning"]


def test_update_feature_restores_a_dropped_foundation_flag(make_board, monkeypatch):
    """Round-4 contract completion (#88): a foundation flag lost to a failed create is
    repairable — update_feature(foundation=True) adds the label; None/False touch nothing."""
    br = _StatefulBr({"id": "bd-1", "labels": []})
    b = make_board(br)
    monkeypatch.setattr(b, "_require", lambda fid: {"id": fid, "labels": []})
    monkeypatch.setattr(b, "get_feature", lambda fid: {"id": fid, "labels": []})
    b.update_feature("bd-1", foundation=True)
    update = next(c for c in br.calls if c and c[0] == "update")
    assert "--add-label" in update and pb.store.LABEL_FOUNDATION in update
    br.calls.clear()
    b.update_feature("bd-1", spec="s")  # no foundation arg → label untouched
    update = next(c for c in br.calls if c and c[0] == "update")
    assert pb.store.LABEL_FOUNDATION not in update


def test_update_tool_splits_newline_separated_deps(monkeypatch):
    """Round-6 pin: depends_on accepts newline separators (the round-3 normalization
    the panel requested) — both forms land as individual edges."""
    fake = _UpdateRecordingStore()
    monkeypatch.setattr("project_board.store.get_store", lambda **_kw: fake)
    update = _get_tool("board_update_feature")
    update.invoke({"feature_id": "bd-1", "depends_on": "bd-7\nbd-8, bd-9"})
    assert fake.updated["depends_on"] == ["bd-7", "bd-8", "bd-9"]


def test_update_feature_applies_good_deps_and_names_the_failed_one(make_board, monkeypatch):
    """Round-7 pin: a bad dep id in a batch must not abort the rest — good edges land,
    the failure is named in the same success-with-warning contract create uses."""
    br = _StatefulBr({"id": "bd-1", "labels": []})
    b = make_board(br)
    monkeypatch.setattr(b, "_require", lambda fid: {"id": fid, "labels": []})
    monkeypatch.setattr(b, "get_feature", lambda fid: {"id": fid, "board_state": "backlog", "title": "T", "labels": []})
    real_add = b.add_dependency

    def flaky_add(fid, dep):
        if dep == "bd-bad":
            raise BoardError("no such issue")
        return real_add(fid, dep)

    monkeypatch.setattr(b, "add_dependency", flaky_add)
    f = b.update_feature("bd-1", depends_on=["bd-7", "bd-bad", "bd-8"])
    dep_calls = [c for c in br.calls if c and c[0] == "dep"]
    assert {c[3] for c in dep_calls} == {"bd-7", "bd-8"}  # good edges landed
    assert f["enrichment_failed"] is True
    assert any("depends_on(bd-bad)" in m for m in f["missing_fields"])


# ── #196: record_merge on a blocked card clears the flag + drops open edges ─────


def test_record_merge_clears_blocked_and_drops_open_edges_before_close(make_board, monkeypatch):
    """A merged PR is ground truth: record_merge on a blocked card removes the blocked
    label after closing and drops open incoming blocks edges before closing (the #145
    class — `br close` refuses while they remain), so the card lands in `done`."""
    br = _StatefulBr({})
    board = make_board(br)
    feature = {
        "id": "bd-blk",
        "board_state": "blocked",
        "labels": ["blocked"],
        "assignee": "",
    }
    monkeypatch.setattr(board, "_find_by_external_ref", lambda ref: feature)
    monkeypatch.setattr(board, "get_feature", lambda fid: {**feature, "board_state": "done"})
    monkeypatch.setattr(board, "_open_blockers", lambda fid: ["bd-dep"])
    dropped = []
    monkeypatch.setattr(board, "remove_dependency", lambda fid, bid: dropped.append((fid, bid)))

    out = board.record_merge(pr_url="https://example/pr/9")

    assert out["board_state"] == "done"
    assert ("update", "bd-blk", "--remove-label", "blocked") in br.calls
    assert dropped == [("bd-blk", "bd-dep")]
    assert ("close", "bd-blk", "-r", "merged: https://example/pr/9") in br.calls
    # Labels stay until after close; blocker edges were dropped before closing.
    assert br.calls.index(("update", "bd-blk", "--remove-label", "blocked")) > br.calls.index(
        ("close", "bd-blk", "-r", "merged: https://example/pr/9")
    )


# --- #414: a block a reader can act on --------------------------------------------------


def test_a_terminal_block_needs_a_reason(make_board, monkeypatch):
    """Terminal means the sweep never auto-clears it, so the card is human-only
    recoverable — and with no reason there is nothing to check, nothing to disprove, and
    no coder can clear it. Observed live: three cards parked terminal with an empty
    reason, one for work that had already shipped, and the same work was re-implemented
    from scratch because the card's own explanation was unreachable."""
    br = _StatefulBr({})
    board = make_board(br)
    monkeypatch.setattr(board, "_require", lambda fid: {"id": fid, "labels": [], "issue_type": "feature"})

    with pytest.raises(BoardError, match="terminal block needs a reason"):
        board.flag_blocked("bd-x", "", category="terminal")

    # Nothing was written — the card is not left half-blocked by the refusal.
    assert not [c for c in br.calls if c[0] == "update"]


@pytest.mark.parametrize("automatic", [False, True])
def test_a_transient_block_stays_lenient_without_a_reason(make_board, monkeypatch, automatic):
    """Deliberately asymmetric: the sweep clears a transient block on its own, so a
    missing reason costs a retry rather than a permanent park."""
    br = _StatefulBr({})
    board = make_board(br)
    monkeypatch.setattr(board, "_require", lambda fid: {"id": fid, "labels": [], "issue_type": "feature"})
    monkeypatch.setattr(board, "get_feature", lambda fid: {"id": fid})

    board.flag_blocked("bd-x", "", category="transient", automatic=automatic)

    assert [c for c in br.calls if c[0] == "update"]
    assert not [c for c in br.calls if c[:2] == ("comments", "add")]


def test_a_terminal_block_with_a_reason_is_recorded(make_board, monkeypatch):
    br = _StatefulBr({})
    board = make_board(br)
    monkeypatch.setattr(board, "_require", lambda fid: {"id": fid, "labels": [], "issue_type": "feature"})
    monkeypatch.setattr(board, "get_feature", lambda fid: {"id": fid})

    board.flag_blocked("bd-x", "the gate command does not exist on this repo", category="terminal")

    # The reason is written straight through `br` — never the best-effort `comment()`,
    # which swallows a failed write — and BEFORE the label (#404): a block is never
    # recorded without its reason.
    calls = [c[0] for c in br.calls]
    assert (
        "comments",
        "add",
        "bd-x",
        "blocked: the gate command does not exist on this repo\nactor: board-loop",
    ) in br.calls
    assert calls.index("comments") < calls.index("update")
