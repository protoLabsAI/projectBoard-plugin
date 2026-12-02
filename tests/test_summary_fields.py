"""Optional structured PR summary fields do not change PR creation."""

import pytest

from project_board.loop import BoardLoop
from project_board.loop._common import _pr_body, summary_fields


def test_summary_fields_parses_all_labels():
    assert summary_fields(
        "## Summary\n"
        "Intent: Make review easier.\n"
        "Door: two-way\n"
        "Cleanup: later — when the old client retires\n"
        "Manual verification: Checked output: all four lines appear.\n"
    ) == {
        "intent": "Make review easier.",
        "door": "two-way",
        "cleanup": "later — when the old client retires",
        "manual_verification": "Checked output: all four lines appear.",
    }


@pytest.mark.parametrize("door", ["one-way", "two-way"])
def test_summary_fields_normalises_case_and_whitespace(door):
    assert summary_fields(
        f"  INTENT : Keep Value Case  \r\n  dOoR: {door.upper()}  \r\nCLEANUP: none\nMANUAL VERIFICATION: Read the diff"
    ) == {
        "intent": "Keep Value Case",
        "door": door,
        "cleanup": "none",
        "manual_verification": "Read the diff",
    }


def test_summary_fields_last_occurrence_wins():
    assert summary_fields(
        "Intent: old\nDoor: one-way\nCleanup: none\nManual verification: old\n"
        "INTENT: new\nDOOR: TWO-WAY\nCLEANUP: done — removed unused code\n"
        "MANUAL VERIFICATION: new"
    ) == {
        "intent": "new",
        "door": "two-way",
        "cleanup": "done — removed unused code",
        "manual_verification": "new",
    }


@pytest.mark.parametrize("value", ["", "unknown", "one way", "two-way because it is reversible"])
def test_summary_fields_invalid_door_clears_previous_value(value):
    assert summary_fields(f"Door: one-way\nDoor: {value}") == {}


def test_summary_fields_empty_values_clear_previous_values():
    assert (
        summary_fields(
            "Intent: old\nCleanup: none\nManual verification: old\nIntent: \nCleanup:\nManual verification:  "
        )
        == {}
    )


@pytest.mark.parametrize("text", ["", "## Summary\n\n- Added the helper.", "Unknown: ignored"])
def test_summary_fields_missing(text):
    assert summary_fields(text) == {}


def test_summary_without_fields_keeps_existing_pr_body_and_control_marker_rules():
    summary = "## Summary\n\n- Added the helper."
    result = f"## Requirements\n- r1: done\n{summary}\nNO_TEST_NEEDED: existing coverage\n"
    assert summary_fields(summary) == {}
    assert _pr_body(result, {}) == summary


def test_built_prompt_requests_summary_fields_in_order():
    prompt = BoardLoop({})._build_prompt({"id": "summary-test", "title": "Structured summary"})
    instructions = prompt.split("**Your FINAL message becomes the PR description, verbatim.**", 1)[1]
    assert "`## Summary`" in instructions
    labels = ["Intent:", "Door:", "Cleanup:", "Manual verification:"]
    positions = [instructions.index(label) for label in labels]
    assert positions == sorted(positions)
    for phrase in (
        "data or schema migrations",
        "deleted or renamed persisted fields",
        "removed public APIs or config keys",
        "changes to auth, secrets or billing",
        "Everything else is two-way",
        "later — <condition under which the leftover code can be deleted>",
        "beyond the automated tests",
    ):
        assert phrase in instructions
