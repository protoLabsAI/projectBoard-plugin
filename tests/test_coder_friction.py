"""Coders report what made the card hard; the loop files it as friction.

The friction ledger heard about loop failures (``host_friction``) but never asked the coder
what slowed it down on a card that SUCCEEDED. The coder prompt now asks for an optional
``## Friction`` section (up to 3 bullets, or ``none``); after a drive opens or updates its
PR, the loop files each bullet in the host ledger, keyed per card and bullet so a retried
drive does not file it twice. The section never blocks a PR and never reaches its body.
"""

from __future__ import annotations

import sys

import pytest

from project_board import host_friction
from project_board.loop import BoardLoop
from project_board.loop._common import _pr_body, friction_lines

from test_loop import FEATURE, _drive_with

PR = "https://example/pr/42"

REPLY = (
    "I looked around first.\n"
    "## Friction\n"
    "- tests/test_loop.py takes 4 minutes to run for one drive test\n"
    "- docs/loop.md describes the old open_pr signature\n"
    "## Requirements\n"
    "- r1: done\n"
    "## Summary\n\n"
    "- Wired the helper\n"
)


class _Ledger:
    """A stand-in for ``graph.sdk.record_friction``: records each call."""

    def __init__(self):
        self.rows = []

    def __call__(self, kind, summary, detail="", severity="minor", *, source):
        self.rows.append({"kind": kind, "summary": summary, "detail": detail, "severity": severity, "source": source})
        return "abcd1234"


@pytest.fixture
def ledger(monkeypatch):
    led = _Ledger()
    monkeypatch.setattr(sys.modules["graph.sdk"], "record_friction", led, raising=False)
    host_friction.reset()
    yield led
    host_friction.reset()


# ── the prompt ───────────────────────────────────────────────────────────────────


def test_built_prompt_asks_for_the_optional_friction_section():
    prompt = BoardLoop({})._build_prompt({"id": "fr-1", "title": "Friction"})
    start = prompt.index("- Optionally, add a `## Friction` section")
    ask = prompt[start : prompt.index("\n- ", start + 1)]
    for phrase in (
        "before `## Requirements` and `## Summary`",
        "up to 3 bullets",
        "slower or harder",
        "a flaky or slow test",
        "a missing script",
        "misleading docs",
        "context you loaded but did not need",
        "Write `none` if nothing",
    ):
        assert phrase in ask, phrase
    # Asked for before the PR-description rule that names the final `## Summary`.
    assert prompt.index("`## Friction`") < prompt.index("**Your FINAL message becomes the PR description")


# ── friction_lines ───────────────────────────────────────────────────────────────


def test_friction_lines_returns_the_bullets():
    assert friction_lines(REPLY) == [
        "tests/test_loop.py takes 4 minutes to run for one drive test",
        "docs/loop.md describes the old open_pr signature",
    ]


def test_friction_lines_keeps_at_most_three_and_trims_each():
    long = "x" * 500
    text = "## Friction\n* one\n+ two\n- " + long + "\n- four\n"
    lines = friction_lines(text)
    assert len(lines) == 3
    assert lines[:2] == ["one", "two"]
    assert len(lines[2]) == 300 and lines[2].startswith("xxx")


@pytest.mark.parametrize(
    "text",
    [
        "",
        None,
        "## Summary\n\n- did it\n",  # no section
        "## Friction\nnone\n## Summary\n- did it\n",
        "## Friction\n- none\n## Summary\n",
        "## Friction\n`None`.\n",
        "## Friction\nThe tests were slow and the docs were stale.\n## Summary\n- x\n",  # prose
        "## Friction\n\n## Summary\n- bullets after the section are not friction\n",
    ],
)
def test_friction_lines_is_empty_for_none_missing_or_prose(text):
    assert friction_lines(text) == []


def test_friction_lines_stops_at_the_next_heading():
    text = "## Friction\n- slow gate\n### Notes\n- not friction\n"
    assert friction_lines(text) == ["slow gate"]


def test_the_pr_body_never_carries_the_friction_section():
    body = _pr_body(REPLY, FEATURE)
    assert body == "## Summary\n\n- Wired the helper"
    assert "Friction" not in body


# ── the drive ────────────────────────────────────────────────────────────────────


def _recorder():
    bodies = []

    async def _open_pr(wt, branch, *, base, title, body, promote_draft=True):
        bodies.append(body)
        return PR

    return bodies, _open_pr


async def test_a_successful_drive_files_one_record_per_bullet(monkeypatch, ledger):
    bodies, open_pr = _recorder()

    async def _dispatch(c, wt, prompt, *, timeout=None, env_passthrough=()):
        return REPLY

    _loop, store = await _drive_with(monkeypatch, open_pr=open_pr, dispatch=_dispatch)
    assert ("open_review", "bd-1", PR) in store.calls
    assert bodies == ["## Summary\n\n- Wired the helper"]
    assert len(ledger.rows) == 2
    for row, bullet in zip(ledger.rows, friction_lines(REPLY)):
        assert row["source"] == "project_board"
        assert row["summary"].startswith("coder friction: ")
        assert "bd-1" in row["detail"] and PR in row["detail"]
        assert bullet in row["detail"]

    # A second identical drive (a retry of the same card) files nothing new: same keys.
    await _drive_with(monkeypatch, open_pr=open_pr, dispatch=_dispatch)
    assert len(ledger.rows) == 2


async def test_the_record_key_is_per_card_and_bullet(monkeypatch, ledger):
    calls = []

    def _record(summary, detail="", *, severity="minor", key=""):
        calls.append((summary, detail, key))
        return True

    monkeypatch.setattr(host_friction, "record", _record)
    _bodies, open_pr = _recorder()

    async def _dispatch(c, wt, prompt, *, timeout=None, env_passthrough=()):
        return REPLY

    await _drive_with(monkeypatch, open_pr=open_pr, dispatch=_dispatch)
    assert [k for _s, _d, k in calls] == [f"coder-friction|bd-1|{b}" for b in friction_lines(REPLY)]


async def test_a_reply_without_friction_opens_the_pr_exactly_as_before(monkeypatch, ledger):
    bodies, open_pr = _recorder()

    async def _dispatch(c, wt, prompt, *, timeout=None, env_passthrough=()):
        return "I first looked at loop.py.\n## Summary\n\n- Wired the helper\n"

    _loop, store = await _drive_with(monkeypatch, open_pr=open_pr, dispatch=_dispatch)
    assert ("open_review", "bd-1", PR) in store.calls
    assert bodies == ["## Summary\n\n- Wired the helper"]
    assert ledger.rows == []


async def test_a_malformed_friction_section_never_blocks_the_pr(monkeypatch, ledger):
    bodies, open_pr = _recorder()

    async def _dispatch(c, wt, prompt, *, timeout=None, env_passthrough=()):
        return "## Friction\nit was all fine i guess\n## Summary\n\n- Wired the helper\n"

    _loop, store = await _drive_with(monkeypatch, open_pr=open_pr, dispatch=_dispatch)
    assert ("open_review", "bd-1", PR) in store.calls
    assert bodies == ["## Summary\n\n- Wired the helper"]
    assert ledger.rows == []


async def test_a_ledger_that_raises_never_fails_the_drive(monkeypatch, ledger):
    def _boom(*_a, **_k):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(host_friction, "record", _boom)
    _bodies, open_pr = _recorder()

    async def _dispatch(c, wt, prompt, *, timeout=None, env_passthrough=()):
        return REPLY

    _loop, store = await _drive_with(monkeypatch, open_pr=open_pr, dispatch=_dispatch)
    assert ("open_review", "bd-1", PR) in store.calls
