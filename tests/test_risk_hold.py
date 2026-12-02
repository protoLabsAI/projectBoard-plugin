"""Risk policy only closes the merge edge, with live project-specific configuration."""

import json
from unittest.mock import AsyncMock

import pytest

from project_board import risk_hold, worktree
from project_board.loop import BoardLoop
from project_board.store import annotate_next_action, merge_posture

PR = "https://github.com/o/r/pull/42"


@pytest.fixture(autouse=True)
def clean_holds():
    risk_hold._holds.clear()
    yield
    risk_hold._holds.clear()


def card(**kwargs):
    return dict(id="risk-1", board_state="in_review", labels=["review-clean"], pr_url=PR, **kwargs)


class Store:
    def get_feature(self, fid):
        return card()

    def comment(self, *args):
        pass


@pytest.fixture
def github(monkeypatch):
    monkeypatch.setattr(worktree, "pr_merge_info", AsyncMock(return_value={"mergeStateStatus": "CLEAN"}))
    facts = AsyncMock(return_value={"body": "Door: two-way", "files": []})
    monkeypatch.setattr(worktree, "pr_risk_facts", facts)
    monkeypatch.setattr(BoardLoop, "_release_freeze_evidence", AsyncMock(return_value=""))
    return facts


@pytest.mark.parametrize(
    "body,files,reason",
    [
        ("## Summary\nDoor: one-way", [], "Door: one-way"),
        ("Door: two-way", [{"path": "auth/login.py", "changeType": "MODIFIED"}], "auth/login.py"),
        ("", [{"path": "src/auth/login.py", "changeType": "ADDED"}], "src/auth/login.py"),
        ("", [{"path": "secret.txt", "changeType": "MODIFIED"}], "secret.txt"),
        ("", [{"path": "src/billing.py", "changeType": "MODIFIED"}], "src/billing.py"),
        ("", [{"path": "migrations/001.sql", "changeType": "ADDED"}], "migrations/001.sql"),
        ("", [{"path": "db_migration.py", "changeType": "ADDED"}], "db_migration.py"),
        ("", [{"path": "docs/old.md", "changeType": "DELETED"}], "deleted file"),
    ],
)
async def test_risky_pr_is_held_and_actionable(github, monkeypatch, body, files, reason):
    github.return_value = {"body": body, "files": files}
    cfg = {"auto_merge": True, "risk_hold": True}
    loop = BoardLoop(cfg)
    merge = AsyncMock()
    monkeypatch.setattr(worktree, "merge_pr", merge)
    assert not await loop._maybe_auto_merge(Store(), "risk-1", PR, "/repo")
    merge.assert_not_called()
    github.assert_awaited_once_with(PR, cwd="/repo")
    row = annotate_next_action([card()], cfg)[0]
    assert row["next_action"] == risk_hold.ACTION
    assert PR in row["next_action_hint"] and reason in row["next_action_hint"]
    assert merge_posture(card(), auto_merge=True, review_gate=False, risk_config=cfg)["blockers"]
    done = dict(card(), board_state="done")
    assert merge_posture(done, auto_merge=True, review_gate=False, risk_config=cfg)["next_action"] == ""


async def test_off_preserves_merge_and_safe_two_way_merges(github, monkeypatch):
    merge = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr(worktree, "merge_pr", merge)
    for enabled in (False, True):
        cfg = {"auto_merge": True, "risk_hold": enabled}
        assert await BoardLoop(cfg)._maybe_auto_merge(Store(), "risk-1", PR, "/repo")
        assert annotate_next_action([card()], cfg)[0]["next_action"] == "auto-merge pending"
    assert merge.await_count == 2
    assert github.await_count == 1


@pytest.mark.parametrize("blocker", ["merge-hold", "review-pending", "draft", "ci", "freeze", "budget"])
async def test_cheaper_blockers_skip_risk_read(github, monkeypatch, blocker):
    loop = BoardLoop({"auto_merge": True, "risk_hold": True})
    feature = card()
    if blocker in ("merge-hold", "review-pending"):
        feature["labels"].append(blocker)
    elif blocker == "draft":
        monkeypatch.setattr(worktree, "pr_merge_info", AsyncMock(return_value={"isDraft": True}))
    elif blocker == "ci":
        monkeypatch.setattr(worktree, "pr_merge_info", AsyncMock(return_value={"mergeStateStatus": "UNSTABLE"}))
    elif blocker == "freeze":
        monkeypatch.setattr(loop, "_release_freeze_evidence", AsyncMock(return_value="release"))
    else:
        monkeypatch.setattr(loop, "_budget_get", AsyncMock(return_value=999))
    assert await loop._auto_merge_blockers(Store(), feature, PR, "/repo")
    github.assert_not_called()


async def test_project_replaces_paths_and_overrides_enabled(github):
    cfg = {
        "auto_merge": True,
        "risk_hold": True,
        "projects": {
            "custom": {"repo": "/repo", "risk_paths": ["special/**"]},
            "off": {"repo": "/other", "risk_hold": False},
        },
    }
    loop = BoardLoop(cfg)
    github.return_value = {"body": "", "files": [{"path": "auth/login.py", "changeType": "MODIFIED"}]}
    assert await loop._auto_merge_blockers(Store(), card(project="custom"), PR, "/repo") == []
    github.return_value["files"][0]["path"] = "special/file"
    assert await loop._auto_merge_blockers(Store(), card(project="custom"), PR, "/repo")
    assert annotate_next_action([card(project="custom")], cfg)[0]["next_action"] == risk_hold.ACTION
    github.reset_mock()
    assert await loop._auto_merge_blockers(Store(), card(project="off"), PR, "/other") == []
    github.assert_not_called()


async def test_live_flat_policy_and_stale_evidence(github):
    cfg = {"auto_merge": True, "risk_hold": True, "risk_paths": ["auth/**"]}
    loop = BoardLoop(cfg)
    github.return_value = {"body": "", "files": [{"path": "auth/a", "changeType": "MODIFIED"}]}
    assert await loop._auto_merge_blockers(Store(), card(), PR, "/repo")
    replacement = dict(card(), pr_url=PR + "0")
    assert annotate_next_action([replacement], cfg)[0]["next_action"] == "auto-merge pending"
    loop.reload({"risk_paths": []})
    assert await loop._auto_merge_blockers(Store(), card(), PR, "/repo") == []
    loop.reload({"risk_paths": ["auth/**"]})
    assert await loop._auto_merge_blockers(Store(), card(), PR, "/repo")
    loop.reload({"risk_hold": False})
    assert annotate_next_action([card()], cfg)[0]["next_action"] == "auto-merge pending"
    assert await loop._auto_merge_blockers(Store(), card(), PR, "/repo") == []


async def test_failed_read_holds_and_fresh_read_clears(github):
    cfg = {"auto_merge": True, "risk_hold": True}
    loop = BoardLoop(cfg)
    github.return_value = None
    assert "unavailable" in (await loop._auto_merge_blockers(Store(), card(), PR, "/repo"))[0]
    github.return_value = {"body": "Door: two-way", "files": []}
    assert await loop._auto_merge_blockers(Store(), card(), PR, "/repo") == []
    assert annotate_next_action([card()], cfg)[0]["next_action"] == "auto-merge pending"


@pytest.mark.parametrize("bad", [None, "truncated", "errors", "missing", "invalid"])
async def test_single_gh_read_validates_complete_evidence(monkeypatch, bad):
    pr = {
        "body": "Door: one-way",
        "files": {"nodes": [{"path": "old", "changeType": "DELETED"}], "pageInfo": {"hasNextPage": False}},
    }
    data = {"data": {"repository": {"pullRequest": pr}}}
    if bad == "truncated":
        pr["files"]["pageInfo"]["hasNextPage"] = True
    elif bad == "errors":
        data["errors"] = [{"message": "failed"}]
    elif bad == "missing":
        data = {"data": {"repository": None}}
    read = AsyncMock(return_value=(0, "invalid json" if bad == "invalid" else json.dumps(data), ""))
    monkeypatch.setattr(worktree, "_gh", read)
    result = await worktree.pr_risk_facts(PR, cwd="/repo")
    read.assert_awaited_once()
    assert (result is None) == (bad is not None)
    args = read.call_args.args
    assert args[:2] == ("api", "graphql")
    assert "body files" in args[3] and "changeType" in args[3]


def test_malformed_reload_keeps_policy():
    loop = BoardLoop({"risk_hold": True, "risk_paths": []})
    assert loop.reload({"risk_hold": "typo", "risk_paths": "auth/**"}) == {}
    assert risk_hold.settings(loop.cfg, {}) == (True, ())


async def test_project_reload_changes_effective_policy(github):
    loop = BoardLoop({"auto_merge": True, "risk_hold": False, "projects": {"p": {"repo": "/repo"}}})
    loop.reload({"projects": {"p": {"repo": "/repo", "risk_hold": True, "risk_paths": []}}})
    github.return_value = {"body": "Door: one-way", "files": []}
    assert await loop._auto_merge_blockers(Store(), card(project="p"), PR, "/repo")
    assert annotate_next_action([card(project="p")], loop.cfg)[0]["next_action"] == risk_hold.ACTION


async def test_deleted_card_never_fetches_risk(github):
    class Missing:
        def get_feature(self, fid):
            return None

    assert not await BoardLoop({"auto_merge": True, "risk_hold": True})._maybe_auto_merge(
        Missing(), "risk-1", PR, "/repo"
    )
    github.assert_not_called()


async def test_timeout_and_malformed_file_fail_closed(monkeypatch):
    monkeypatch.setattr(worktree, "_gh", AsyncMock(side_effect=OSError("offline")))
    assert await worktree.pr_risk_facts(PR) is None
    data = {
        "data": {
            "repository": {
                "pullRequest": {"body": "", "files": {"nodes": [{"path": "x"}], "pageInfo": {"hasNextPage": False}}}
            }
        }
    }
    monkeypatch.setattr(worktree, "_gh", AsyncMock(return_value=(0, json.dumps(data), "")))
    assert await worktree.pr_risk_facts(PR) is None


def test_empty_paths_only_disables_path_matching():
    assert risk_hold.reason("Door: one-way", [], ()) == "Door: one-way"
    assert risk_hold.reason("", [{"path": "docs/old", "changeType": "DELETED"}], ())
    assert risk_hold.reason("", [{"path": "auth/a", "changeType": "MODIFIED"}], ()) == ""
