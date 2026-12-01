"""No-commit fix diagnostics retain both delivered findings and the coder's judgment."""

import pytest

from project_board.loop import BoardLoop
from project_board.loop._common import _coder_no_change_reason

from test_host_friction import ledger as ledger
from test_loop import FEATURE, _EscalatingStore
from test_refusal_reason_667 import FID, PR_URL, _run_no_commit_drive


async def test_review_findings_and_reply_survive_ledger_bounds(monkeypatch, ledger):
    original = BoardLoop._build_prompt
    findings = "Review: repair the stale cache. " + "finding " * 150

    def build(self, feature, **kwargs):
        self._ci_feedback[FID] = findings
        prompt = original(self, feature, **kwargs)
        # The ledger must use what was delivered, not later mutable feedback.
        self._ci_feedback[FID] = "later feedback"
        return prompt

    monkeypatch.setattr(BoardLoop, "_build_prompt", build)
    store = _EscalatingStore(tiers=[])
    _, prompts = await _run_no_commit_drive(
        monkeypatch, store=store, pr_url=PR_URL, reply="prose " * 400 + "UNIQUE FINAL REASON"
    )
    assert findings in prompts[0]
    row = ledger.rows[0]
    assert "Review: repair the stale cache." in row["detail"]
    assert "UNIQUE FINAL REASON" in row["detail"]
    assert "later feedback" not in row["detail"]
    assert len(row["detail"]) <= 600


async def test_empty_ci_feedback_is_visible_in_friction_and_block(monkeypatch, ledger):
    store = _EscalatingStore(tiers=[])
    await _run_no_commit_drive(monkeypatch, store=store, pr_url=PR_URL, reply="Nothing changed.")
    assert "no findings or CI failure in the prompt" in ledger.rows[0]["detail"]
    blocked = [c for c in store.calls if c[0] == "flag_blocked"]
    assert "fix round dispatched without findings or CI failure" in blocked[0][2]


@pytest.mark.parametrize("comment_fails", [False, True])
async def test_no_change_judgment_is_minor_and_comment_is_best_effort(monkeypatch, ledger, comment_fails):
    store = _EscalatingStore(tiers=[])
    comments = []

    def comment(fid, text):
        comments.append(text)
        if comment_fails:
            raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "comment", comment)
    _, prompts = await _run_no_commit_drive(
        monkeypatch,
        store=store,
        pr_url=PR_URL,
        reply="Checked the implementation.\nNO-CHANGE-NEEDED: findings already addressed in abc123",
    )
    assert any("findings already addressed in abc123" in c for c in comments)
    assert ledger.rows[0]["summary"] == "fix round: coder judged no change needed"
    assert ledger.rows[0]["severity"] == "minor"
    assert len(prompts) == 1
    assert any(c[0] == "flag_blocked" for c in store.calls)  # same routing as before


@pytest.mark.parametrize("has_pr", [False, True])
def test_prompt_marker_and_carried_feedback_capture(has_pr, monkeypatch):
    monkeypatch.setattr("project_board.loop.get_store", lambda **kw: _EscalatingStore(tiers=[]))
    loop = BoardLoop({})
    feature = {**FEATURE, "pr_url": PR_URL if has_pr else ""}
    capture = ["stale snapshot"]
    prompt = loop._build_prompt(feature, carried_feedback="Carried CI failure", findings_capture=capture)
    assert ("NO-CHANGE-NEEDED:" in prompt) == has_pr
    assert capture == ["Carried CI failure"]
    loop._build_prompt(feature, findings_capture=capture)
    assert capture == [""]


@pytest.mark.parametrize("reply", ["ordinary prose", "quoted NO-CHANGE-NEEDED: reason", "NO-CHANGE-NEEDED:\n"])
def test_no_change_requires_a_marker_line_with_a_reason(reply):
    assert _coder_no_change_reason(reply) == ""


def test_no_change_reason_is_bounded():
    assert _coder_no_change_reason("preamble\n  NO-CHANGE-NEEDED: " + "x" * 2000) == "x" * 1500


async def test_external_bounce_keeps_its_operator_marker_first_but_friction_shows_empty_findings(monkeypatch, ledger):
    """#653's external-bounce block reason must still LEAD with its operator marker (the
    unblock audit and drawer key off it); the empty-findings evidence goes to friction."""
    from project_board import coder_seam
    from project_board.loop._common import EXTERNAL_FINDING_DECLINED_REASON

    from test_external_nocommit_653 import DECLINE, STAMP, _fix_round_feature, _run_fix_round
    from project_board.store import LABEL_IN_REVIEW

    async def _dispatch(c, wt, prompt, *, timeout=None, env_passthrough=()):
        coder_seam.progress_tool("bd-1", 1, {"phase": "start", "name": "Read", "id": "t1", "input": {}})
        return DECLINE

    async def _open_pr(*_a, **_kw):
        raise AssertionError("no PR push on a declined round")

    store = _EscalatingStore(tiers=["smart", "top"])
    await _run_fix_round(
        monkeypatch,
        feature=_fix_round_feature(labels=[LABEL_IN_REVIEW, STAMP, "blocked"]),
        dispatch=_dispatch,
        open_pr=_open_pr,
        store=store,
    )
    blocked = [c for c in store.calls if c[0] == "flag_blocked"]
    assert blocked[0][2].startswith(EXTERNAL_FINDING_DECLINED_REASON)
    assert "no findings or CI failure in the prompt" in ledger.rows[0]["detail"]
    assert "made no commit" in ledger.rows[0]["detail"]
