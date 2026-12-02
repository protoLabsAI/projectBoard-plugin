"""Real-`gh` / real-GitHub integration tier for the 12 read-dominant ``worktree.py``
GitHub seams (#361, slice 2).

Every seam here shells the ACTUAL ``gh`` against a real OPEN PR in this repository — no
``_gh`` stub, no mocked API. Unlike ``test_worktree.py`` (which fakes ``_gh``/``_git`` to pin
the error-path branching) this tier validates what real GitHub actually returns for the
plugin's payloads: the class a mock is structurally blind to and that shipped #354 (a PAT
that cannot ``POST /check-runs``, green through every mock, publishing to nothing for a day).
A mock proves the call SHAPE; only the real API proves the configured credential holds the
permission and the provider behaves as assumed.

Posture mirrors the real-`br` tier (``test_integration.py``): local runs SKIP when GitHub
credentials are unavailable (``@requires_gh``); CI sets ``PB_REQUIRE_GH=1`` so an absent or
unusable credential — or an unresolvable fixture PR — FAILS via the guard test below rather
than silently skipping the whole tier. The CI job carries NO ``if:`` bypass: the READ seams run
on every event (fork PRs included) because a readable token + a resolvable OPEN PR is all they
need. The fixture PR + credential are resolved once by the ``gh_fixture`` fixture
(tests/conftest.py); the PR URL rides ``PB_GH_FIXTURE_PR``, which CI sets (see
.github/workflows/ci.yml) to the maintained ``PB_GH_FIXTURE_PR`` repo variable when a maintainer
pins a dedicated, permanently-open fixture PR, and otherwise to the PR under test (itself a real
open PR while its checks run). A PR URL is a public identifier, never a secret.

The two WRITES additionally need a write-capable token, so they gate on ``@requires_gh_write``
(``PB_GH_ALLOW_WRITES``): CI sets it on the write-capable paths (same-repo PR / push / dispatch)
and leaves it empty on fork PRs, whose GITHUB_TOKEN is forced read-only. On a fork PR the write
seams therefore SKIP with a documented reason — a structural credential limit, not the #354
silent skip — while every read seam still runs; the writes are covered by every same-repo PR and
every push, the paths the loop actually opens PRs from.

The 12 seams covered: ``repo_slug``, ``pr_state``, ``pr_head_sha``, ``pr_url_for_branch``,
``pr_merge_info``, ``pr_diff``, ``pr_ci_status``, ``post_review_status``,
``read_review_status``, ``_find_marked_comment``, ``post_or_update_pr_comment``, ``merge_pr`` —
and, since #473, ``pr_review_state`` (the external QA panel's verdict read); since #495,
``pr_unresolved_threads`` (the PR's unresolved review threads, a ``gh api graphql`` read);
since #716, ``pr_head_branch`` (the durable branch identity for legacy cards).
Reads use the pinned fixture. The only writes are (1) EXACTLY ONE commit status per run, keyed
on a STABLE disposable ``(context, sha)`` — GitHub records each POST as a new immutable entry
(the combined-status rollup, which the review gate reads, reports only the latest per context),
so the tier posts once and never re-posts to "prove idempotency", keeping the fixture head well
clear of GitHub's 1000-per-(sha, context) cap — and (2) ONE marked PR comment, updated in place
on a re-post via its hidden marker so a reconcile/retry never stacks a duplicate (r4).
``merge_pr`` is exercised with a DELIBERATELY wrong ``expected_head`` so GitHub refuses it
atomically: the seam runs for real (on every path, under a token that cannot merge), its
``--match-head-commit`` head-pin is proven, and the permanently-open fixture is never merged (r5).
"""

from __future__ import annotations

from datetime import datetime

import asyncio
import uuid
import os
import re

import pytest

from conftest import gh_tier_ready
from project_board import worktree

# The two deliberate writes target DISPOSABLE, STABLE identifiers — distinct from the
# production ``REVIEW_STATUS_CONTEXT`` / ``REVIEW_COMMENT_MARKER`` so the tier never disturbs a
# real review-gate signal on the fixture PR. Both are idempotent by construction: the commit
# status is keyed by ``(context, sha)`` (a re-post supersedes), the comment by its hidden marker
# (a re-post updates in place). One of each per PR head — no unbounded noise (r4).
TEST_STATUS_CONTEXT = "project-board/requires_gh-tier"
TEST_COMMENT_MARKER = "<!-- project-board:requires_gh-tier -->"

_HEX40 = re.compile(r"[0-9a-f]{40}")

_TIER_READY, _TIER_REASON = gh_tier_ready()
requires_gh = pytest.mark.skipif(
    not _TIER_READY,
    reason=_TIER_REASON or "real `gh` / real-GitHub tier prerequisites present (CI sets PB_REQUIRE_GH=1 to enforce)",
)

# The READ seams run on EVERY CI path (fork PRs included) — a readable token + a resolvable OPEN PR
# is all they need. The two idempotent WRITES additionally need a WRITE-capable token, which
# GITHUB_TOKEN is on same-repo PRs / pushes / dispatch but is FORCED read-only on fork PRs. So the
# write seams gate on PB_GH_ALLOW_WRITES, which CI sets only on the write-capable paths (see
# .github/workflows/ci.yml). On a fork PR the write seams SKIP with a documented reason — a
# structural credential limit, not the #354 silent skip — while the read seams still run under
# PB_REQUIRE_GH; they are covered by every same-repo PR + every push, the paths the loop opens PRs
# from. Locally set PB_GH_ALLOW_WRITES=1 (with a write-capable `gh` login) to exercise the writes.
_WRITES_ALLOWED = bool(os.environ.get("PB_GH_ALLOW_WRITES"))
if not _TIER_READY:
    _WRITE_REASON = _TIER_REASON
elif not _WRITES_ALLOWED:
    _WRITE_REASON = (
        "PB_GH_ALLOW_WRITES is not set — the two idempotent writes need a write-capable token "
        "(present on same-repo PRs / pushes / dispatch, but the fork-PR GITHUB_TOKEN is read-only); "
        "the read seams above still run and are enforced by PB_REQUIRE_GH"
    )
else:
    _WRITE_REASON = ""
requires_gh_write = pytest.mark.skipif(not (_TIER_READY and _WRITES_ALLOWED), reason=_WRITE_REASON or "writes enabled")


def _different_sha(sha: str) -> str:
    """A valid-format 40-hex sha guaranteed NOT to equal ``sha`` — a head the gate never
    examined, for the fail-safe head-identity checks (r5). Flips the first nibble."""
    return ("0" if sha[:1] != "0" else "1") + sha[1:]


# #800: GitHub's combined-status endpoint (``GET /repos/{slug}/commits/{sha}/status``) is read from
# replicas that lag the status POST for a moment. Measured against real GitHub (20 runs of the
# round-trip test, each on a commit with no earlier status): 3 read ``absent`` straight after a
# successful post — and the lag is NOT one-way: a read can be PRESENT and the very next one ABSENT
# again (10 rapid reads after each of 15 posts: 4 commits flapped, the last ABSENT 2.4 s after the
# post, none from 2.8 s on). So the wait below needs the status to STAY readable for a few reads
# in a row, not just to show up once. The budget is fixed: at most ``_STATUS_WAIT_TRIES`` reads,
# ``_STATUS_WAIT_DELAY_S`` apart (~10 s).
_STATUS_WAIT_TRIES = 10
_STATUS_WAIT_DELAY_S = 1.0
_STATUS_WAIT_SETTLE_READS = 3


async def _wait_for_review_status(
    slug: str,
    head: str,
    *,
    cwd: str,
    tries: int = _STATUS_WAIT_TRIES,
    delay: float = _STATUS_WAIT_DELAY_S,
    settle: int = _STATUS_WAIT_SETTLE_READS,
) -> tuple[str, dict | None]:
    """Wait (bounded) for a just-posted ``TEST_STATUS_CONTEXT`` status to be readable on ``head``.

    Polls ``worktree.read_review_status_result`` and returns as soon as ``settle`` reads in a row
    are ``STATUS_READ_PRESENT`` (``settle=1``: the first PRESENT read). Any other outcome — ABSENT
    or UNREADABLE — restarts that count and is never treated as the status having arrived. After
    ``tries`` reads it gives up and returns the last read as it is, so the caller's own assertions
    still fail on a status that never showed. This only WAITS: it asserts nothing and proves
    nothing — the round-trip test's assertions run after it, unchanged."""
    result: tuple[str, dict | None] = (worktree.STATUS_READ_ABSENT, None)
    in_a_row = 0
    for attempt in range(tries):
        if attempt:
            await asyncio.sleep(delay)
        result = await worktree.read_review_status_result(slug, head, context=TEST_STATUS_CONTEXT, cwd=cwd)
        in_a_row = in_a_row + 1 if result[0] == worktree.STATUS_READ_PRESENT else 0
        if in_a_row >= settle:
            break
    return result


def test_gh_tier_cannot_silently_skip_in_ci():
    """The skip guard (mirrors ``test_integration_tier_cannot_silently_skip_in_ci``, #136):
    deliberately NOT under ``@requires_gh``. When CI declares GitHub must be present
    (``PB_REQUIRE_GH=1``, set on the real-GitHub job), an absent/unusable credential or an
    unresolvable fixture PR FAILS here instead of silently skipping the whole tier — the way
    #354 (a PAT that cannot ``POST /check-runs``) shipped green through every mock. Without the
    env var (a local checkout with no gh auth) this is an always-green no-op, and the
    ``@requires_gh`` skips still apply to the real seam tests below."""
    if os.environ.get("PB_REQUIRE_GH"):
        ready, reason = gh_tier_ready()
        assert ready, (
            f"PB_REQUIRE_GH is set but the real-GitHub tier is not runnable: {reason}. The tier "
            f"would have silently skipped; fix the CI credential/fixture wiring (GH_TOKEN + "
            f"PB_GH_FIXTURE_PR — the maintained repo variable, or the PR under test) before "
            f"trusting this run."
        )


# ── repo_slug ────────────────────────────────────────────────────────────────────────


@requires_gh
async def test_repo_slug_resolves_the_checkout_repo(gh_fixture):
    """``repo_slug`` (``gh repo view --json nameWithOwner``) resolves the checkout's default
    GitHub repo to a well-formed ``owner/name`` — the read that #354 proved a mock cannot
    validate (it needs a real, authenticated `gh` against a real repo). Non-empty + exactly one
    ``/`` is the capability proof; the write tests below pin the exact fixture slug."""
    slug = await worktree.repo_slug(cwd=gh_fixture.repo_dir)
    assert slug and slug.count("/") == 1, f"repo_slug returned a non-slug: {slug!r}"


# ── pr_state ───────────────────────────────────────────────────────────────────────────


@requires_gh
async def test_pr_state_is_open_for_the_pinned_fixture(gh_fixture):
    """``pr_state`` reads ``OPEN`` for the permanently-open fixture — the exact signal the PR
    reconcile drives the board's Done/closed edges off. Matches the fixture's own authoritative
    read, so the seam and raw `gh` agree."""
    assert await worktree.pr_state(gh_fixture.url, cwd=gh_fixture.repo_dir) == "OPEN"


# ── pr_head_sha ─────────────────────────────────────────────────────────────────────────


@requires_gh
async def test_pr_head_sha_is_the_immutable_40_hex_head(gh_fixture):
    """``pr_head_sha`` (``headRefOid``) returns the PR's current 40-hex head — the immutable
    identity the review-gate reconcile (#328) pins a verdict to. It must equal the fixture's
    authoritative head (r5: head-bound reads agree on one head)."""
    head = await worktree.pr_head_sha(gh_fixture.url, cwd=gh_fixture.repo_dir)
    assert _HEX40.fullmatch(head), f"not a 40-hex sha: {head!r}"
    assert head == gh_fixture.head_sha


@requires_gh
async def test_pr_head_branch_matches_the_fixture_head(gh_fixture, monkeypatch):
    """Legacy cards recover their branch from the real PR's headRefName (#716)."""
    from conftest import REAL_SEAMS

    monkeypatch.setattr(worktree, "pr_head_branch", REAL_SEAMS["worktree.pr_head_branch"])
    head = await worktree.pr_head_branch(gh_fixture.url, cwd=gh_fixture.repo_dir)
    assert head == gh_fixture.head_branch


# ── pr_url_for_branch ───────────────────────────────────────────────────────────────────


@requires_gh
async def test_pr_url_for_branch_finds_the_fixture_pr(gh_fixture):
    """``pr_url_for_branch`` (crash recovery's "does this branch already have a PR?" read) maps
    the fixture's head branch back to the fixture PR url."""
    url = await worktree.pr_url_for_branch(gh_fixture.head_branch, cwd=gh_fixture.repo_dir)
    assert url.endswith(f"/pull/{gh_fixture.number}"), f"{url!r} is not the fixture PR"


# ── pr_merge_info ───────────────────────────────────────────────────────────────────────


@requires_gh
async def test_pr_merge_info_reports_a_well_typed_shape(gh_fixture):
    """``pr_merge_info`` reads ``{mergeStateStatus, isDraft}`` off ONE ``gh pr view`` — the
    merge-relevant facts the auto-merge/rebase edges consume. Against real GitHub it must parse
    to exactly those keys with the documented types (``mergeStateStatus`` a str, ``isDraft`` a
    ``bool`` or ``None``).

    It does NOT assert non-draft: the fixture contract (``gh_fixture``) requires the PR to be
    OPEN, not ready — a maintainer-pinned fixture or the PR-under-test may legitimately be an
    OPEN draft, so ``isDraft=True`` is a VALID value the seam must report faithfully, not one to
    reject. This test pins the shape/types the edges rely on; whether the fixture is a draft is
    the fixture's business, not this seam's."""
    info = await worktree.pr_merge_info(gh_fixture.url, cwd=gh_fixture.repo_dir)
    assert set(info) == {"mergeStateStatus", "isDraft"}
    assert isinstance(info["mergeStateStatus"], str)
    assert isinstance(info["isDraft"], bool) or info["isDraft"] is None


# ── pr_diff ─────────────────────────────────────────────────────────────────────────────


@requires_gh
async def test_pr_diff_returns_a_truncatable_unified_diff(gh_fixture):
    """``pr_diff`` returns the PR's unified diff (the prior attempt's work carried into an
    escalated re-dispatch) and truncates to ``max_chars`` with a marker. A real open PR has a
    non-empty diff; a tight cap really truncates."""
    full = await worktree.pr_diff(gh_fixture.url, cwd=gh_fixture.repo_dir)
    assert isinstance(full, str) and full, "expected a non-empty diff for the fixture PR"
    assert "diff --git" in full
    small = await worktree.pr_diff(gh_fixture.url, cwd=gh_fixture.repo_dir, max_chars=80)
    if len(full) > 80:
        assert small.endswith("…(diff truncated)")
        assert len(small) <= 80 + len("\n…(diff truncated)")


# ── pr_ci_status ────────────────────────────────────────────────────────────────────────


@requires_gh
async def test_pr_ci_status_reports_a_known_rollup(gh_fixture):
    """``pr_ci_status`` normalizes the real ``statusCheckRollup`` to one of
    ``passing/failing/pending/none`` plus a string summary — the closed-loop verify signal.
    The state varies with the fixture's live checks, so pin the CONTRACT (a known token, a
    string summary), not a particular colour."""
    status, summary = await worktree.pr_ci_status(gh_fixture.url, cwd=gh_fixture.repo_dir)
    assert status in {"passing", "failing", "pending", "none"}
    assert isinstance(summary, str)


# ── pr_review_state (#473: the external QA panel's verdict read) ─────────────────────────


@requires_gh
async def test_pr_review_state_reads_head_reviews_and_rollup_in_one_call(gh_fixture, monkeypatch):
    """``pr_review_state`` asks real GitHub for ``headRefOid,reviews,statusCheckRollup`` in one
    ``gh pr view`` — the payload the external-review reconcile judges (#473). A mock would accept
    any field name; this proves `gh` accepts these three, that the head is the fixture's live
    head, and that the shapes ``external_review.evaluate`` walks are what GitHub returns. The
    fixture has no QA-panel FAIL to find, so the verdict is pinned by CONTRACT (it evaluates,
    pinned to the live head), not by colour."""
    from conftest import REAL_SEAMS
    from project_board import external_review

    monkeypatch.setattr(worktree, "pr_review_state", REAL_SEAMS["worktree.pr_review_state"])
    view = await worktree.pr_review_state(gh_fixture.url, cwd=gh_fixture.repo_dir)
    assert isinstance(view, dict), "gh pr view --json headRefOid,reviews,statusCheckRollup must parse"
    assert view["headRefOid"] == gh_fixture.head_sha
    assert view["state"] == "OPEN"  # the reconcile's state edge rides this same read
    assert isinstance(view.get("reviews"), list)
    assert isinstance(view.get("statusCheckRollup"), list)
    for r in view["reviews"]:
        assert isinstance(r.get("author"), dict) and "login" in r["author"], r
        assert "body" in r and "submittedAt" in r, r
    for c in view["statusCheckRollup"]:
        assert c.get("__typename") in {"CheckRun", "StatusContext"}, c
    verdict = external_review.evaluate(view, external_review.Config())
    assert verdict is not None and verdict.head == gh_fixture.head_sha


@requires_gh
async def test_pr_review_state_is_none_for_a_pr_that_does_not_exist(gh_fixture, monkeypatch):
    """An unreadable PR is ``None`` — never a raise, never a verdict (fail open to today's flow)."""
    from conftest import REAL_SEAMS

    monkeypatch.setattr(worktree, "pr_review_state", REAL_SEAMS["worktree.pr_review_state"])
    missing = f"https://github.com/{gh_fixture.slug}/pull/999999999"
    assert await worktree.pr_review_state(missing, cwd=gh_fixture.repo_dir) is None


# ── pr_unresolved_threads (#495: the PR's unresolved review threads) ─────────────────────


@requires_gh
async def test_pr_unresolved_threads_reads_a_bounded_well_typed_list(gh_fixture, monkeypatch):
    """``pr_unresolved_threads`` asks real GitHub (``gh api graphql``) for the PR's unresolved
    review threads (#495) and returns a bounded ``[{author, path, line, body}, …]``. A mock
    accepts any GraphQL; this proves real `gh` accepts the query and that the shape
    ``external_review.blocking_threads`` walks is what GitHub returns. The fixture has no
    guaranteed open thread, so the CONTRACT is pinned — a list (never ``None`` for a readable PR)
    of well-typed dicts, bounded by ``first`` — not a particular thread."""
    from conftest import REAL_SEAMS

    monkeypatch.setattr(worktree, "pr_unresolved_threads", REAL_SEAMS["worktree.pr_unresolved_threads"])
    threads = await worktree.pr_unresolved_threads(gh_fixture.url, cwd=gh_fixture.repo_dir, first=5)
    assert isinstance(threads, list), "a readable PR must return a list, never None"
    assert len(threads) <= 5
    for t in threads:
        assert set(t) == {"author", "path", "line", "body", "commit", "isOutdated"}, t
        assert isinstance(t["author"], str) and isinstance(t["path"], str) and isinstance(t["body"], str)


@requires_gh
async def test_pr_unresolved_threads_is_none_for_a_pr_that_does_not_exist(gh_fixture, monkeypatch):
    """An unreadable PR is ``None`` — never ``[]`` (a timeout/GraphQL error must not look like "no
    threads" and let a merge through) and never a raise (the #495 fail-safe)."""
    from conftest import REAL_SEAMS

    monkeypatch.setattr(worktree, "pr_unresolved_threads", REAL_SEAMS["worktree.pr_unresolved_threads"])
    missing = f"https://github.com/{gh_fixture.slug}/pull/999999999"
    assert await worktree.pr_unresolved_threads(missing, cwd=gh_fixture.repo_dir) is None


# ── post_review_status + read_review_status (the commit-status write + its readback) ────


@requires_gh_write
async def test_post_and_read_review_status_round_trip_on_the_pinned_head(gh_fixture):
    """The #354 PAT-compatible verdict path, end-to-end against real GitHub: ``post_review_status``
    creates a COMMIT STATUS pinned to the fixture head (``POST /repos/{slug}/statuses/{sha}``) —
    the endpoint a user/PAT token CAN write, unlike #347's App-only check run — and
    ``read_review_status`` reads it back off the head-scoped combined-status endpoint. This is the
    exact capability #354 proved a mock cannot validate.

    WRITES TO A PER-RUN SHA (review r5). GitHub records every status POST as a NEW immutable
    entry and caps a ``(sha, context)`` pair at 1,000. The first cut wrote once per run to the
    permanently-open fixture's STABLE head and argued that one post per run "converges on one
    signal" — but the entries still accrue, so a stable head is a slow time bomb that fails
    confusingly, years later, on a test nobody has touched. Writing to the commit UNDER TEST
    removes the accumulation entirely rather than rationing it: that sha is different on every
    run by construction, so the cap can never be approached.

    Head-safe (r5/#328): the readback is scoped by the commit in its URL, so the verdict recorded
    for the fixture head is NEVER attributed to a DIFFERENT head — a wrong (but well-formed) sha
    reads back ``None`` even though the same context IS present on the true head. An EMPTY head
    posts nothing (no verdict against a head the gate never examined) and reads back ``None`` —
    without shelling gh."""
    # Write to the PER-RUN sha, never the pinned fixture head (#361 S2 review): GitHub
    # records every status POST as a NEW immutable entry and caps a (sha, context) pair at
    # 1,000, so even one write per CI run walks a stable head toward that cap and fails —
    # confusingly, and years from now. The commit under test differs every run, so this
    # write cannot accumulate. The READ-only tests still pin the stable fixture head.
    slug, cwd = gh_fixture.slug, gh_fixture.repo_dir
    head = gh_fixture.probe_sha
    if not head:
        pytest.skip("no probe sha (not in CI and `git rev-parse HEAD` failed)")

    ok = await worktree.post_review_status(
        slug,
        head,
        state="success",
        description="requires_gh tier probe (stable disposable context)",
        target_url=gh_fixture.url,
        context=TEST_STATUS_CONTEXT,
        cwd=cwd,
    )
    assert ok is True

    # #800: GitHub can serve the commit WITHOUT the new status for a moment after the POST (and
    # flap back to it once or twice). Wait, bounded, for the status to be readable — the result is
    # deliberately not asserted here: every assertion below is the same as before the wait, so a
    # status that never shows (or an unreadable read) still fails them with the same message.
    await _wait_for_review_status(slug, head, cwd=cwd)

    read = await worktree.read_review_status(slug, head, context=TEST_STATUS_CONTEXT, cwd=cwd)
    assert read == {"state": "success", "head_sha": head, "passed": True}

    # #512: the tri-state seam the back-compat wrapper delegates to — PRESENT on the true head,
    # carrying the same verdict dict, now tagged with its outcome. This is the function the #323
    # strictest-verdict veto reads so it can tell a PROVEN-ABSENT gate status apart from an
    # UNREADABLE one; covering it here keeps that seam REAL, not just transitively exercised.
    assert await worktree.read_review_status_result(slug, head, context=TEST_STATUS_CONTEXT, cwd=cwd) == (
        worktree.STATUS_READ_PRESENT,
        {"state": "success", "head_sha": head, "passed": True},
    )

    # Head-identity (r5), reusing the single write above: the verdict is present on the TRUE head,
    # yet a DIFFERENT well-formed head reads back None — the status is scoped by the commit in its
    # URL (no status at that sha, or the commit doesn't exist → gh errors) and is never attributed
    # to a moved head. No extra POST, so nothing else accumulates on the fixture. Tri-state: that
    # same read is never PRESENT for the wrong head — either ABSENT (no status) or UNREADABLE (the
    # sha doesn't exist → gh errors), never a verdict wrongly attributed to a moved head.
    wrong = _different_sha(head)
    assert await worktree.read_review_status(slug, wrong, context=TEST_STATUS_CONTEXT, cwd=cwd) is None
    wrong_outcome, wrong_status = await worktree.read_review_status_result(
        slug, wrong, context=TEST_STATUS_CONTEXT, cwd=cwd
    )
    assert wrong_status is None and wrong_outcome in (worktree.STATUS_READ_ABSENT, worktree.STATUS_READ_UNREADABLE)

    # Head-safe skips: an unknown head neither posts nor reads a verdict (no gh shelled).
    assert (
        await worktree.post_review_status(
            slug, "", state="success", description="x", context=TEST_STATUS_CONTEXT, cwd=cwd
        )
        is False
    )
    assert await worktree.read_review_status(slug, "", context=TEST_STATUS_CONTEXT, cwd=cwd) is None


# ── the bounded wait the round-trip uses (#800) — host-free: no `gh`, no real sleep ─────


def _scripted_status_reads(monkeypatch, outcomes):
    """Replace ``worktree.read_review_status_result`` with a script of outcomes (the last one
    repeats) and ``asyncio.sleep`` with a recorder. Returns ``(reads, sleeps)``: the arguments of
    every read and the delay of every sleep the helper asked for."""
    reads: list[tuple] = []
    sleeps: list[float] = []
    present = {"state": "success", "head_sha": "a" * 40, "passed": True}

    async def _read(slug, head, *, context, cwd):
        outcome = outcomes[min(len(reads), len(outcomes) - 1)]
        reads.append((slug, head, context, cwd))
        return (outcome, dict(present) if outcome == worktree.STATUS_READ_PRESENT else None)

    async def _sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(worktree, "read_review_status_result", _read)
    monkeypatch.setattr(asyncio, "sleep", _sleep)
    return reads, sleeps


async def test_status_wait_returns_present_once_an_absent_read_turns_present(monkeypatch):
    """ABSENT, then PRESENT: the helper returns the PRESENT read. It reads the test's own
    disposable context on the head it was given, sleeps only BETWEEN reads, and stops the moment
    the status has been PRESENT for the settle count (3 in a row by default) — 4 reads, 3 sleeps,
    not the whole budget."""
    reads, sleeps = _scripted_status_reads(monkeypatch, [worktree.STATUS_READ_ABSENT, worktree.STATUS_READ_PRESENT])
    head = "a" * 40

    outcome, status = await _wait_for_review_status("owner/repo", head, cwd="/repo")

    assert outcome == worktree.STATUS_READ_PRESENT
    assert status == {"state": "success", "head_sha": head, "passed": True}
    assert reads == [("owner/repo", head, TEST_STATUS_CONTEXT, "/repo")] * 4
    assert sleeps == [_STATUS_WAIT_DELAY_S] * 3


async def test_status_wait_with_settle_one_stops_at_the_first_present_read(monkeypatch):
    """``settle=1`` is the plain poll: it stops as soon as one read is PRESENT, and a status that
    is PRESENT on the first read costs no sleep at all."""
    reads, sleeps = _scripted_status_reads(monkeypatch, [worktree.STATUS_READ_ABSENT, worktree.STATUS_READ_PRESENT])
    assert (await _wait_for_review_status("owner/repo", "a" * 40, cwd="/repo", settle=1))[0] == (
        worktree.STATUS_READ_PRESENT
    )
    assert len(reads) == 2 and sleeps == [_STATUS_WAIT_DELAY_S]

    reads, sleeps = _scripted_status_reads(monkeypatch, [worktree.STATUS_READ_PRESENT])
    assert (await _wait_for_review_status("owner/repo", "a" * 40, cwd="/repo", settle=1))[0] == (
        worktree.STATUS_READ_PRESENT
    )
    assert len(reads) == 1 and sleeps == []


async def test_status_wait_restarts_the_settle_count_when_a_present_read_flaps_back(monkeypatch):
    """The lag measured on real GitHub is not one-way: PRESENT, then ABSENT again. A flap back
    restarts the count, so the helper keeps waiting until the status has STAYED readable."""
    p, a = worktree.STATUS_READ_PRESENT, worktree.STATUS_READ_ABSENT
    reads, sleeps = _scripted_status_reads(monkeypatch, [p, p, a, p, p, p])

    outcome, _status = await _wait_for_review_status("owner/repo", "a" * 40, cwd="/repo")

    assert outcome == worktree.STATUS_READ_PRESENT
    assert len(reads) == 6 and len(sleeps) == 5


@pytest.mark.parametrize("stuck", [worktree.STATUS_READ_ABSENT, worktree.STATUS_READ_UNREADABLE])
async def test_status_wait_gives_up_after_its_budget_and_reports_the_last_read(monkeypatch, stuck):
    """A status that never shows — ABSENT on every read, or UNREADABLE on every read — is NOT
    waited on forever and is NOT turned into a pass: after the fixed budget the helper returns
    that last outcome with no status, so the round-trip's own assertions fail on it. No real
    sleep: the delays are only recorded."""
    reads, sleeps = _scripted_status_reads(monkeypatch, [stuck])

    assert await _wait_for_review_status("owner/repo", "a" * 40, cwd="/repo") == (stuck, None)
    assert len(reads) == _STATUS_WAIT_TRIES == 10
    assert sleeps == [_STATUS_WAIT_DELAY_S] * (_STATUS_WAIT_TRIES - 1)


async def test_status_wait_does_not_count_an_unreadable_read_towards_present(monkeypatch):
    """UNREADABLE is never the status "arriving": PRESENT, UNREADABLE, PRESENT … never reaches
    three in a row, so the helper runs out its budget instead of returning early."""
    p, u = worktree.STATUS_READ_PRESENT, worktree.STATUS_READ_UNREADABLE
    reads, _sleeps = _scripted_status_reads(monkeypatch, [p, u] * 5)

    assert await _wait_for_review_status("owner/repo", "a" * 40, cwd="/repo") == (u, None)
    assert len(reads) == _STATUS_WAIT_TRIES


# ── _find_marked_comment + post_or_update_pr_comment (the marked-comment write) ─────────


@requires_gh
async def test_find_marked_comment_absent_marker_returns_empty(gh_fixture):
    """``_find_marked_comment`` returns ``("", "")`` when no comment carries the marker — the
    signal that tells ``post_or_update_pr_comment`` to CREATE rather than PATCH. Proven against a
    real (``--paginate``-d) comment list with a marker that cannot exist on the fixture PR."""
    unique_marker = "<!-- project-board:requires_gh-absent-probe -->"
    found_id, found_body = await worktree._find_marked_comment(
        gh_fixture.slug, gh_fixture.number, unique_marker, cwd=gh_fixture.repo_dir
    )
    assert (found_id, found_body) == ("", "")


@requires_gh
async def test_marked_comment_creation_time_distinguishes_absent_from_unreadable(gh_fixture):
    """An absent summon permits posting; an unreadable PR must hold recovery."""
    marker = "<!-- project-board:requires_gh-absent-probe -->"
    assert await worktree.marked_pr_comment_created_at(gh_fixture.url, marker, cwd=gh_fixture.repo_dir) == ""
    missing = f"https://github.com/{gh_fixture.slug}/pull/999999999"
    assert await worktree.marked_pr_comment_created_at(missing, marker, cwd=gh_fixture.repo_dir) is None


@requires_gh_write
async def test_post_or_update_pr_comment_is_idempotent_and_marked(gh_fixture):
    """``post_or_update_pr_comment`` posts — or idempotently UPDATES in place — a single
    board-authored PR comment identified by a hidden marker (#354). Against real GitHub the
    marked comment is found via ``_find_marked_comment`` and, on a re-post of the SAME body, is a
    no-op that never stacks a duplicate (r4: bounded to one comment per marker). An unparseable
    url posts nothing (False), so a bad url is never a side effect."""
    body = "requires_gh tier probe — idempotent marked comment (safe to leave; updated in place)."
    ok = await worktree.post_or_update_pr_comment(
        gh_fixture.url, body, marker=TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir
    )
    assert ok is True

    cid, cbody = await worktree._find_marked_comment(
        gh_fixture.slug, gh_fixture.number, TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir
    )
    assert cid, "the marked comment was not found after posting"
    assert TEST_COMMENT_MARKER in cbody and body in cbody

    created_at = await worktree.marked_pr_comment_created_at(
        gh_fixture.url, TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir
    )
    assert created_at, "the durable summon timestamp must be readable after posting"
    assert datetime.fromisoformat(created_at.replace("Z", "+00:00")).tzinfo is not None

    # Re-post identical: idempotent no-op (byte-identical body → no PATCH), same comment id.
    ok_again = await worktree.post_or_update_pr_comment(
        gh_fixture.url, body, marker=TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir
    )
    assert ok_again is True
    cid_again, _ = await worktree._find_marked_comment(
        gh_fixture.slug, gh_fixture.number, TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir
    )
    assert cid_again == cid, "a re-post created a duplicate comment instead of updating in place"

    # Updating the body must retain creation time: an edit is not a new summon.
    assert (
        await worktree.post_or_update_pr_comment(
            gh_fixture.url, body + " Updated.", marker=TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir
        )
        is True
    )
    assert (
        await worktree.marked_pr_comment_created_at(gh_fixture.url, TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir)
        == created_at
    )

    # An unparseable url posts nothing.
    assert (
        await worktree.post_or_update_pr_comment(
            "not-a-pr-url", body, marker=TEST_COMMENT_MARKER, cwd=gh_fixture.repo_dir
        )
        is False
    )


# ── merge_pr (exercised safely: a wrong expected_head forces an atomic refusal) ─────────


@requires_gh
async def test_merge_pr_refuses_a_head_that_moved_and_never_merges_the_fixture(gh_fixture):
    """``merge_pr`` shelled for real, WITHOUT merging the permanently-open fixture (r5). Passing a
    deliberately wrong ``expected_head`` makes ``gh pr merge --match-head-commit`` refuse the merge
    atomically (GitHub's ``expectedHeadOid`` mismatch) — the race-free half of the review gate's
    last-moment head pin (#323/#347): a merge must never land against a head the gate did not
    verify. It returns ``(False, detail)`` and the fixture stays OPEN. (The CI job also runs this
    with a ``contents: read`` token that cannot merge at all — belt-and-suspenders.)"""
    wrong = _different_sha(gh_fixture.head_sha)
    ok, detail = await worktree.merge_pr(gh_fixture.url, expected_head=wrong, cwd=gh_fixture.repo_dir)
    assert ok is False
    assert isinstance(detail, str) and detail
    # The fixture was NOT merged by the attempt above.
    assert await worktree.pr_state(gh_fixture.url, cwd=gh_fixture.repo_dir) == "OPEN"


# Capture before conftest's unit-tier autouse fixture replaces this read.
_REAL_HOLD_FACTS = worktree.pr_hold_facts


@requires_gh
async def test_pr_hold_facts_matches_real_github(gh_fixture, monkeypatch):
    from conftest import _gh_setup_json

    monkeypatch.setattr(worktree, "pr_hold_facts", _REAL_HOLD_FACTS)
    raw = _gh_setup_json("pr", "view", gh_fixture.url, "--json", "labels,autoMergeRequest", cwd=gh_fixture.repo_dir)
    assert await worktree.pr_hold_facts(gh_fixture.url, cwd=gh_fixture.repo_dir) == {
        "labels": [label["name"] for label in raw["labels"]],
        "auto_merge": raw["autoMergeRequest"] is not None,
    }


@requires_gh_write
async def test_gh_write_label_round_trip(gh_fixture, monkeypatch):
    """Exercise real label writes without changing the PR's actual merge hold."""
    monkeypatch.setattr(worktree, "pr_hold_facts", _REAL_HOLD_FACTS)
    label = f"pb-seam-test-{uuid.uuid4().hex}"
    cwd = gh_fixture.repo_dir
    try:
        ok, detail = await worktree.add_pr_label(gh_fixture.url, label, cwd=cwd)
        assert ok, detail
        facts = await worktree.pr_hold_facts(gh_fixture.url, cwd=cwd)
        assert facts is not None and label in facts["labels"]
        ok, detail = await worktree.remove_pr_label(gh_fixture.url, label, cwd=cwd)
        assert ok, detail
        facts = await worktree.pr_hold_facts(gh_fixture.url, cwd=cwd)
        assert facts is not None and label not in facts["labels"]
    finally:
        # Deleting the unique repo label also detaches it if an assertion failed.
        ok, detail = await worktree._gh_write("label", "delete", label, "--yes", cwd=cwd)
        assert ok, detail


@requires_gh
async def test_pr_risk_facts_matches_real_github(gh_fixture):
    """Validate GraphQL risk evidence against independent PR and REST file reads."""
    from conftest import _gh_setup_json

    raw = _gh_setup_json("pr", "view", gh_fixture.url, "--json", "body,changedFiles", cwd=gh_fixture.repo_dir)
    facts = await worktree.pr_risk_facts(gh_fixture.url, cwd=gh_fixture.repo_dir)
    if raw["changedFiles"] > 100:
        assert facts is None, "Incomplete file connections must require human inspection"
        return
    files = _gh_setup_json(
        "api",
        f"repos/{gh_fixture.slug}/pulls/{gh_fixture.number}/files?per_page=100",
        "--jq",
        "{files: .}",
        cwd=gh_fixture.repo_dir,
    )["files"]
    change_types = {
        "added": "ADDED",
        "modified": "MODIFIED",
        "removed": "DELETED",
        "renamed": "RENAMED",
        "copied": "COPIED",
        "changed": "CHANGED",
        "unchanged": "UNCHANGED",
    }
    assert facts is not None, "The real GraphQL body/file query must succeed"
    assert facts["body"] == raw["body"]
    assert len(facts["files"]) == raw["changedFiles"] == len(files)
    assert {file["path"]: file["changeType"] for file in facts["files"]} == {
        file["filename"]: change_types[file["status"]] for file in files
    }
