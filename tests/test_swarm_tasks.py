"""A local swarm is one ordinary board task, including verification and retry."""

import asyncio
import json
import shutil

import pytest

from project_board import store
from project_board.loop import BoardLoop

pytestmark = pytest.mark.skipif(not shutil.which(store.BR), reason="real br required")


@pytest.fixture
def board_task(tmp_path, monkeypatch):
    board = store.BeadsBoard(repo=str(tmp_path), actor="test")
    loop = BoardLoop({"coder": "proto", "repo": str(tmp_path)})
    monkeypatch.setattr(loop, "_store", lambda: board)
    monkeypatch.setattr(loop, "_resolve_delegate", lambda *args: None)
    card = board.create_feature(
        "Write a guide",
        spec="Two sections",
        acceptance_criteria="Include setup",
        issue_type="task",
        assignee="swarm",
    )
    return board, loop, board.mark_ready(card["id"])


async def drive(board, loop, card):
    assert await loop._dispatch_task(board, card) == "swarm"
    await asyncio.gather(*loop._drives)
    return board.get_feature(card["id"])


async def test_one_reviewable_delivery_and_rejection_round(board_task, monkeypatch):
    board, loop, card = board_task

    contents = {"guide.md": "é" * 23000 + "\n## Requirements\n- r1: declined (example)"}

    async def execute(prompt, *, owner, review_instructions):
        assert owner == "project_board:" + card["id"]
        assert "## Requirements" not in prompt and "## Requirements" in review_instructions
        version = "Revised guide" if "Add examples" in prompt else "Guide"
        return dict(
            ok=True,
            id="sw-123",
            revision=2,
            summary=version + "\n\n## Requirements\n- r1: done",
            files=["guide.md"],
            file_contents=contents,
        )

    monkeypatch.setattr("graph.sdk.service", {"swarms.execute": execute}.get, raising=False)
    first = await drive(board, loop, card)
    assert first["board_state"] == "in_review"
    assert "sw-123" in first["deliverable"] and "guide.md" in first["deliverable"]
    assert json.loads(first["deliverable"].splitlines()[2]) == contents
    assert first["requirements"][0]["status"] == "done"
    retry = board.record_verification(card["id"], approved=False, feedback="Add examples")
    revised = await drive(board, loop, retry)
    assert "Revised guide" in revised["deliverable"]
    assert board.record_verification(card["id"], by="reviewer")["board_state"] == "done"


@pytest.mark.parametrize("mode", ["disabled", "failed", "execution"])
async def test_unsuitable_or_failed_dispatch_never_delivers(board_task, monkeypatch, mode):
    board, loop, card = board_task
    if mode == "execution":
        board._run("update", card["id"], "--add-label", "execute")

    async def execute(prompt, *, owner, review_instructions):
        if mode == "execution":
            pytest.fail("Shell tasks must never reach text workers")
        return dict(ok=False, error="Review failed", id="sw-123")

    monkeypatch.setattr("graph.sdk.service", lambda name: None if mode == "disabled" else execute, raising=False)
    result = await drive(board, loop, card)
    assert result["blocked"] and not result["deliverable"]


async def test_recovery_preserves_swarm_assignment_and_honors_named_delegate(board_task, monkeypatch):
    board, loop, card = board_task
    fid = card["id"]
    assert await asyncio.to_thread(board.claim_task, fid, expected_assignee="swarm")
    await loop._reconcile_orphan(fid)
    recovered = await asyncio.to_thread(board.get_feature, fid)
    assert (recovered["board_state"], recovered["assignee"]) == ("ready", "swarm")
    peer = object()
    monkeypatch.setattr(loop, "_resolve_delegate", lambda name, kind: peer if kind == "a2a" else None)
    assert loop._resolve_task_delegate("swarm") is peer


async def test_swarm_timeout_uses_the_coder_timeout_contract(monkeypatch):
    from project_board import coder_seam, worktree

    async def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr("graph.sdk.service", {"swarms.execute": timeout}.get, raising=False)
    with pytest.raises(worktree.CoderTimeout, match="Swarm"):
        await coder_seam.SwarmTask().dispatch("task", "draft", "review", 1)


async def test_interruption_releases_only_a_live_swarm_claim(board_task, monkeypatch):
    board, loop, card = board_task

    async def execute(*args, **kwargs):
        return dict(ok=False, retryable=True, error="at capacity")

    monkeypatch.setattr("graph.sdk.service", {"swarms.execute": execute}.get, raising=False)
    result = await drive(board, loop, card)
    assert (result["board_state"], result["assignee"]) == ("ready", "swarm")
    assert not result["blocked"] and not result["deliverable"]
    assert not await asyncio.to_thread(board.requeue_swarm, card["id"])
