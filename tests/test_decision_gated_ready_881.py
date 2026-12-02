"""Named decisions gate Ready using live host records, never spec prose (#881)."""

import copy
import json
import sys
import types

import pytest

import project_board as pb
from project_board import store as store_mod


@pytest.fixture
def card(make_board, monkeypatch):
    bead = {
        "id": "bd-1",
        "title": "Implement approval",
        "status": "open",
        "issue_type": "feature",
        "description": "Implement the selected option",
        "acceptance_criteria": "The option works",
        "notes": "a.py (new)",
        "labels": [],
    }
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if args[0] == "update":
            i = 2
            while i < len(args):
                arg = args[i]
                if arg.startswith("--") and "=" in arg:
                    key, value = arg[2:].split("=", 1)
                    bead[key.replace("-", "_")] = value
                elif arg in ("--add-label", "--remove-label"):
                    label = args[i + 1]
                    if arg == "--add-label" and label not in bead["labels"]:
                        bead["labels"].append(label)
                    elif arg == "--remove-label" and label in bead["labels"]:
                        bead["labels"].remove(label)
                    i += 1
                i += 1
        return [] if kwargs.get("want_json") else ""

    board = make_board(run)
    monkeypatch.setattr(board, "get_feature", lambda fid: board._project(bead))
    monkeypatch.setattr(board, "list_features", lambda **kw: [])
    monkeypatch.setattr(store_mod, "get_store", lambda **kw: board)
    tools = {tool.name: tool for tool in pb._board_tools({})}

    def invoke(name, **kw):
        return tools[name].invoke({"feature_id": "bd-1", **kw})

    return board, bead, calls, invoke


@pytest.fixture
def host(monkeypatch):
    records = {}
    module = types.ModuleType("graph.decisions")

    class DecisionStore:
        def get(self, decision_id):
            record = records.get(decision_id)
            if isinstance(record, Exception):
                raise record
            return record

    module.DecisionStore = DecisionStore
    monkeypatch.setitem(sys.modules, "graph.decisions", module)
    return records


def test_pending_spec_claim_dry_run_and_live_answer(card, host):
    board, bead, calls, invoke = card
    host["dec-1"] = {"state": "pending"}
    invoke("board_mark_designing", waits_on_decisions="dec-1, dec-1", note="Need approval")
    assert "designing" in bead["labels"]
    assert "waits-on-decision: dec-1" in bead["notes"]
    shown = json.loads(invoke("board_get_feature"))
    assert shown["waits_on_decisions"] == ["dec-1"]
    assert shown["files_to_modify"] == ["a.py (new)"]
    invoke("board_update_feature", spec="Operator approved option 2B")
    before, calls_before = copy.deepcopy(bead), list(calls)
    check = json.loads(invoke("board_check_ready"))
    assert not check["ok"]
    assert bead == before and calls == calls_before
    error = invoke("board_mark_ready")
    assert error.startswith("Error:")
    assert "dec-1: pending" in error
    assert check["refusals"][0]["message"] in error
    assert "operator's answer" in error and "board_update_feature" in error
    assert bead == before
    host["dec-1"] = types.SimpleNamespace(state="answered")
    assert json.loads(invoke("board_mark_ready"))["state"] == "ready"
    assert board.get_feature("bd-1")["waits_on_decisions"] == ["dec-1"]
    assert "designing" not in bead["labels"]


def test_all_unanswered_states_and_clear(card, host):
    board, bead, _, invoke = card
    states = ["pending", "cancelled", "expired", "withdrawn", "not found"]
    ids = [f"dec-{i}" for i in range(len(states))]
    host.update({key: {"state": state} for key, state in zip(ids, states) if state != "not found"})
    invoke("board_update_feature", waits_on_decisions=", ".join(ids))
    error = invoke("board_mark_ready")
    for key, state in zip(ids, states):
        assert f"{key}: {state}" in error
    assert "ready" not in bead["labels"]
    invoke("board_update_feature", waits_on_decisions="none")
    assert board.get_feature("bd-1")["waits_on_decisions"] == []
    assert json.loads(invoke("board_mark_ready"))["state"] == "ready"


@pytest.mark.parametrize("failure", ["import", "constructor", "get", "malformed"])
def test_host_failure_is_closed_but_unbound_cards_unaffected(card, host, monkeypatch, failure):
    _, bead, _, invoke = card
    if failure == "import":
        monkeypatch.setitem(sys.modules, "graph.decisions", None)
    elif failure == "constructor":

        def broken():
            raise RuntimeError("unavailable")

        monkeypatch.setattr(sys.modules["graph.decisions"], "DecisionStore", broken)
    else:
        host["dec-1"] = RuntimeError("unavailable") if failure == "get" else {}
    invoke("board_mark_designing", waits_on_decisions="dec-1")
    error = invoke("board_mark_ready")
    assert error.startswith("Error:") and "state could not be checked" in error
    assert "dec-1" in error and "ready" not in bead["labels"]
    invoke("board_update_feature", waits_on_decisions="none")
    assert json.loads(invoke("board_mark_ready"))["state"] == "ready"


def test_notes_rewriters_preserve_waits(card, host):
    board, bead, _, invoke = card
    invoke("board_mark_designing", waits_on_decisions="dec-1")
    invoke("board_mark_designing", note="Still designing")
    invoke("board_update_feature", files_to_modify="b.py (new)", source_issue="acme/widgets#881")
    board.set_requirements("bd-1", [{"id": "r1", "text": "works", "status": "open"}])
    bead["notes"] = board._merge_hold_notes(board.get_feature("bd-1"), ["pr:acme/widgets#1"], "wait")
    projected = board.get_feature("bd-1")
    assert projected["waits_on_decisions"] == ["dec-1"]
    assert projected["files_to_modify"] == ["b.py (new)"]
    assert projected["source_issue"] == "acme/widgets#881"
    assert "not found" in invoke("board_mark_ready")


def test_invalid_ids_do_not_partially_park(card):
    _, bead, _, invoke = card
    before = copy.deepcopy(bead)
    assert invoke("board_mark_designing", waits_on_decisions="dec-1\nsource-issue: fake").startswith("Error:")
    assert bead == before


def test_decision_metadata_cannot_be_injected_as_a_file(card):
    board, bead, _, _ = card
    before = copy.deepcopy(bead)
    with pytest.raises(store_mod.BoardError, match="reserves for card metadata"):
        board.update_feature("bd-1", files_to_modify=["waits-on-decision: dec-1"])
    assert bead == before
