"""Operator cancellation must acknowledge teardown, not merely schedule it."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import sys
import time
from types import ModuleType

import pytest

from project_board import loop, worktree
from project_board.loop import _common


@dataclass
class Coder:
    workdir: str = ""


@pytest.fixture
def adapter(monkeypatch):
    class FakeAdapter:
        def __init__(self):
            self.started = asyncio.Event()
            self.cleaning = asyncio.Event()
            self.release = asyncio.Event()
            self.exited = False
            self.fail = False

        async def forget_session(self, scoped):
            pass

        async def dispatch(self, scoped, prompt, **kwargs):
            self.started.set()
            await asyncio.Event().wait()

        async def teardown(self, scoped):
            self.cleaning.set()
            await self.release.wait()
            if self.fail:
                raise RuntimeError("fake process could not be reaped")
            self.exited = True

    fake = FakeAdapter()
    mod = ModuleType("plugins.delegates.adapters")
    mod.ADAPTERS = {"acp": fake}
    mod.DelegateError = type("DelegateError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "plugins.delegates.adapters", mod)
    return fake


@pytest.fixture
async def drive(adapter):
    task = asyncio.create_task(worktree.dispatch_coder(Coder(), "/fake", "work"))
    loop._register_drive("bd-stop-880", task)
    await adapter.started.wait()
    yield task
    adapter.release.set()
    if not task.done() and not task.cancelling():
        task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    loop._unregister_drive("bd-stop-880", task)


async def test_cancel_waits_for_coder_exit(adapter, drive):
    reply = asyncio.create_task(asyncio.to_thread(loop.cancel_side_effects, "bd-stop-880"))
    await asyncio.wait_for(adapter.cleaning.wait(), 1)
    assert not reply.done()
    assert not adapter.exited
    adapter.release.set()
    result = await asyncio.wait_for(reply, 1)
    assert drive.done() and adapter.exited
    assert result == {"pr_closed": False, "pr_detail": "", "drive_cancelled": True}


async def test_cancel_timeout_does_not_claim_stop(monkeypatch, adapter, drive):
    monkeypatch.setattr(_common, "DRIVE_CANCEL_TIMEOUT", 0.05)
    start = time.monotonic()
    result = await asyncio.to_thread(loop.cancel_side_effects, "bd-stop-880")
    assert time.monotonic() - start < 0.5
    assert not drive.done() and not adapter.exited
    assert result["drive_cancelled"] is False
    assert result["drive_stopped"] is False
    assert "0.05s" in result["drive_detail"]
    # A retry must wait for the same cleanup, not cancel the teardown await.
    retry = asyncio.create_task(asyncio.to_thread(loop.cancel_side_effects, "bd-stop-880"))
    await asyncio.sleep(0.01)
    adapter.release.set()
    assert (await retry)["drive_cancelled"] is True
    assert adapter.exited


def test_cancel_without_live_drive_is_unchanged():
    assert loop.cancel_side_effects("bd-no-drive-880") == {
        "pr_closed": False,
        "pr_detail": "",
        "drive_cancelled": False,
    }


async def test_cancel_from_drive_event_loop_reports_failure(adapter, drive):
    result = loop.cancel_side_effects("bd-stop-880")
    assert result["drive_cancelled"] is False
    assert result["drive_stopped"] is False
    assert "worker thread" in result["drive_detail"]
    assert not drive.cancelling()


async def test_teardown_failure_is_not_a_confirmed_stop(adapter, drive):
    adapter.fail = True
    adapter.release.set()
    result = await asyncio.to_thread(loop.cancel_side_effects, "bd-stop-880")
    assert drive.done()
    assert result["drive_cancelled"] is False
    assert result["drive_stopped"] is False
    assert "teardown failed" in result["drive_detail"]


def test_closed_drive_loop_reports_failure(monkeypatch):
    class ClosedTask:
        def get_loop(self):
            return self

        def call_soon_threadsafe(self, callback):
            raise RuntimeError("Event loop is closed")

    monkeypatch.setattr(loop, "live_drive", lambda fid: ClosedTask())
    result = loop.cancel_side_effects("bd-stop-880")
    assert result["drive_cancelled"] is False
    assert result["drive_stopped"] is False
    assert "unavailable" in result["drive_detail"]
