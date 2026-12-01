"""#880 slice 1: a board coder's working directory refuses a push to the base branch.

An execute task whose spec said "commit on main, push main" pushed straight to the
project's ``main`` with no PR. The board now guards every tree it hands a coder — a card
worktree and the execute-task scratch worktree (#654) alike — with a per-worktree
``pre-push`` hook that refuses any push whose destination is ``refs/heads/<base>``.

Real git throughout: a bare origin, a clone, and the board's own ``create_worktree`` /
``open_pr`` publish path. No ``_git`` stub.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
from pathlib import Path

import pytest

from project_board import worktree
from project_board.loop import BoardLoop


def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], check=check, capture_output=True, text=True)


def _identity(repo: str) -> None:
    _git("-C", repo, "config", "user.email", "board-test@localhost")
    _git("-C", repo, "config", "user.name", "Board Test")
    _git("-C", repo, "config", "commit.gpgsign", "false")


def _origin(tmp_path: Path, base: str) -> tuple[str, str]:
    """A bare origin whose default branch is ``base``, and a clone of it."""
    origin = str(tmp_path / "origin.git")
    seed = str(tmp_path / "seed")
    clone = str(tmp_path / "clone")
    _git("init", "--bare", origin)
    _git("init", "-b", base, seed)
    _identity(seed)
    Path(seed, "README.md").write_text("base\n")
    _git("-C", seed, "add", "-A")
    _git("-C", seed, "commit", "-m", "base commit")
    _git("-C", seed, "remote", "add", "origin", origin)
    _git("-C", seed, "push", "-u", "origin", base)
    _git("-C", origin, "symbolic-ref", "HEAD", f"refs/heads/{base}")
    _git("clone", origin, clone)
    _identity(clone)
    return origin, clone


def _remote_sha(origin: str, ref: str) -> str:
    return _git("-C", origin, "rev-parse", "--verify", "--quiet", ref, check=False).stdout.strip()


def _commit(tree: str, name: str = "change.txt") -> None:
    _identity(tree)
    Path(tree, name).write_text("coder change\n")
    _git("-C", tree, "add", "-A")
    _git("-C", tree, "commit", "-m", "coder change")


def _assert_base_push_refused(tree: str, origin: str, base: str) -> None:
    before = _remote_sha(origin, f"refs/heads/{base}")
    assert before
    for refspec in (f"HEAD:{base}", f"HEAD:refs/heads/{base}", f"+HEAD:{base}"):
        res = _git("-C", tree, "push", "origin", refspec, check=False)
        assert res.returncode != 0, refspec
        assert f"base branch '{base}'" in res.stderr, res.stderr
        assert "PR" in res.stderr or "pull request" in res.stderr
        assert _remote_sha(origin, f"refs/heads/{base}") == before
    # `git push origin <base>` from a local <base> branch — the "commit on main, push main" shape.
    # The local <base> is checked out in the main clone, so move its ref directly (and put
    # it back after) rather than `branch -f`, which git refuses for a checked-out branch.
    local_before = _git("-C", tree, "rev-parse", f"refs/heads/{base}").stdout.strip()
    _git("-C", tree, "update-ref", f"refs/heads/{base}", "HEAD")
    try:
        res = _git("-C", tree, "push", "origin", base, check=False)
    finally:
        _git("-C", tree, "update-ref", f"refs/heads/{base}", local_before)
    assert res.returncode != 0
    assert f"base branch '{base}'" in res.stderr
    assert _remote_sha(origin, f"refs/heads/{base}") == before
    # A delete of the base is an update to it, too.
    res = _git("-C", tree, "push", "origin", f":{base}", check=False)
    assert res.returncode != 0
    assert _remote_sha(origin, f"refs/heads/{base}") == before


@pytest.mark.parametrize("base", ["main", "develop"])
async def test_card_worktree_refuses_a_push_to_the_base_branch(tmp_path, base):
    origin, clone = _origin(tmp_path, base)
    wt, _branch = await worktree.create_worktree(clone, base, "bd-880")
    _commit(wt)
    _assert_base_push_refused(wt, origin, base)


async def test_a_develop_base_guards_develop_not_main(tmp_path):
    """The guard reads the project's base branch, not a hard-coded ``main``."""
    origin, clone = _origin(tmp_path, "develop")
    wt, _branch = await worktree.create_worktree(clone, "develop", "bd-880")
    _commit(wt)
    res = _git("-C", wt, "push", "origin", "HEAD:main", check=False)
    assert res.returncode == 0, res.stderr  # `main` is just another branch in this project
    _assert_base_push_refused(wt, origin, "develop")


async def test_feature_branch_push_and_board_publish_still_work(tmp_path, monkeypatch):
    origin, clone = _origin(tmp_path, "main")
    wt, branch = await worktree.create_worktree(clone, "main", "bd-880")
    _commit(wt)
    # The coder pushing its own feature branch is fine.
    res = _git("-C", wt, "push", "origin", f"HEAD:{branch}", check=False)
    assert res.returncode == 0, res.stderr
    assert _remote_sha(origin, f"refs/heads/{branch}") == _git("-C", wt, "rev-parse", "HEAD").stdout.strip()

    # The board's own publish path (`open_pr` → `git push -u … origin <branch>`) still lands
    # the branch; only the `gh` half is faked — no GitHub in a hermetic test.
    _commit(wt, "second.txt")

    async def fake_gh(*args, cwd, timeout=60):
        if args[:2] == ("pr", "list"):
            return 0, "[]", ""
        if args[:2] == ("pr", "create"):
            return 0, "https://github.com/o/r/pull/880\n", ""
        return 0, "", ""

    monkeypatch.setattr(worktree, "_gh", fake_gh)
    try:
        await worktree.open_pr(wt, branch, base="main", title="t", body="b")
    except worktree.WorktreeError:
        pass  # a PR-side failure past the push is not what this test is about
    assert _remote_sha(origin, f"refs/heads/{branch}") == _git("-C", wt, "rev-parse", "HEAD").stdout.strip()
    assert _remote_sha(origin, "refs/heads/main") == _git("-C", clone, "rev-parse", "origin/main").stdout.strip()


async def test_guard_is_per_tree_and_keeps_the_repos_own_hooks(tmp_path):
    """The operator's main checkout is not guarded, and the repo's own hooks still run in
    the coder's tree — including a ``core.hooksPath`` (husky) a ``setup_cmd`` sets after the
    tree was cut, once the board re-syncs (``_prepare_tree`` → ``sync_base_push_guard``)."""
    origin, clone = _origin(tmp_path, "main")
    wt, branch = await worktree.create_worktree(clone, "main", "bd-880")
    board_hooks = Path(_git("-C", wt, "config", "--worktree", "core.hooksPath").stdout.strip())
    # A repo with no hooks gets no shims: git spawns nothing extra per commit / ref update.
    assert sorted(p.name for p in board_hooks.iterdir()) == ["orig-hooks.sh", "pre-push"]
    hooks = Path(tmp_path, "repo-hooks")
    hooks.mkdir()
    marker = Path(tmp_path, "pre-commit-ran")
    pre_push_seen = Path(tmp_path, "pre-push-stdin")
    (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    (hooks / "pre-push").write_text(f"#!/bin/sh\ncat > '{pre_push_seen}'\n")
    for h in hooks.iterdir():
        h.chmod(0o755)
    _git("-C", clone, "config", "core.hooksPath", str(hooks))  # a husky-style install, post-cut
    await worktree.sync_base_push_guard(wt)
    assert (board_hooks / "pre-commit").exists() and not (board_hooks / "post-commit").exists()

    _commit(wt)
    assert marker.exists()  # the repo's pre-commit ran through the board's shim
    assert _git("-C", wt, "push", "origin", f"HEAD:{branch}", check=False).returncode == 0
    assert f"refs/heads/{branch}" in pre_push_seen.read_text()  # the repo's pre-push got the refs

    # The main checkout keeps its plain hooks: no board guard there.
    _commit(clone, "main-only.txt")
    assert _git("-C", clone, "push", "origin", "main", check=False).returncode == 0


async def test_reinstalling_on_a_kept_tree_is_idempotent(tmp_path):
    origin, clone = _origin(tmp_path, "main")
    wt, _branch = await worktree.create_worktree(clone, "main", "bd-880")
    first = await worktree.install_base_push_guard(wt, "main")
    second = await worktree.install_base_push_guard(wt, "main")
    assert first == second and first is not None
    _commit(wt)
    _assert_base_push_refused(wt, origin, "main")


async def test_execute_task_workdir_gets_the_same_guard(tmp_path):
    """#654's execute-task scratch worktree is cut through ``_task_workdir`` with the card's
    project base — it must refuse a push to that base exactly like a card worktree."""
    origin, clone = _origin(tmp_path, "develop")

    @dataclasses.dataclass
    class _ACPDelegate:
        type: str = "acp"
        name: str = "acp-agent"
        workdir: str = ""

    loop = BoardLoop({"coder": "proto"})
    feature = {"id": "bd-880t", "title": "ship it", "issue_type": "task", "repo": clone, "base_branch": "develop"}
    cwd, tmp_dir = await loop._task_workdir(feature, _ACPDelegate())
    assert tmp_dir is None and cwd and os.path.isdir(cwd)
    assert os.path.dirname(cwd) == os.path.join(clone, ".worktrees")  # a real worktree, not a temp dir
    _commit(cwd)
    _assert_base_push_refused(cwd, origin, "develop")


async def test_hooks_in_the_repos_hooks_dir_before_the_cut_still_run(tmp_path):
    """A plain ``.git/hooks`` hook present when the tree is cut runs in the coder's tree with
    no extra sync, and a guarded push still refuses the base before it."""
    origin, clone = _origin(tmp_path, "main")
    marker = Path(tmp_path, "commit-msg-ran")
    hook = Path(clone, ".git", "hooks", "commit-msg")
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    wt, _branch = await worktree.create_worktree(clone, "main", "bd-880")
    _commit(wt)
    assert marker.exists()
    _assert_base_push_refused(wt, origin, "main")


async def test_sync_is_a_no_op_on_an_unguarded_tree(tmp_path):
    _origin_path, clone = _origin(tmp_path, "main")
    await worktree.sync_base_push_guard(clone)  # the main checkout: never guarded
    await worktree.sync_base_push_guard(str(tmp_path / "missing"))
    assert _git("-C", clone, "config", "core.hooksPath", check=False).stdout.strip() == ""
