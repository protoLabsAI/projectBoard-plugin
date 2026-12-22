"""Per-feature isolation + the scoped coder dispatch (direction D4).

The worktree is the confinement boundary (no container now — it is the *only*
sandbox). Each feature gets a disposable ``git worktree`` on a fresh branch off
``base``; the coder is dispatched with its ``workdir`` overridden to that worktree
via ``dataclasses.replace`` (the registry's static ``Delegate.workdir`` is only a
default). The coder's ACP subprocess is reaped in a ``finally`` regardless of
outcome — the #1 lifecycle rule.

``open_pr`` runs inside the worktree: commit-if-dirty → empty-diff guard
(``NoChangesError``, which the loop escalates) → push → ``gh pr create`` (reusing
an existing PR on a re-dispatch). The CI signal arrives out-of-band via the board
API (``/features/{id}/ci``); this module only builds + opens the PR.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable
from contextvars import ContextVar

from . import config
from .projects import parse_github_remote

log = logging.getLogger("protoagent.plugins.project_board")


class WorktreeError(Exception):
    """A git worktree / dispatch / PR failure. The loop turns it into Blocked."""


class GhTimeout(WorktreeError):
    """GitHub CLI did not answer within its deadline; not a git worktree failure."""


# Task-local evidence preserves reader return contracts with concurrent cards.
_gh_read_timeouts: ContextVar[list[GhTimeout] | None] = ContextVar("gh_read_timeouts", default=None)


@contextlib.contextmanager
def capture_gh_timeouts():
    """Collect read timeout causes; nested decision scopes also feed the enclosing pass."""
    parent = _gh_read_timeouts.get()
    evidence: list[GhTimeout] = []
    token = _gh_read_timeouts.set(evidence)
    try:
        yield evidence
    finally:
        _gh_read_timeouts.reset(token)
        if parent is not None:
            parent.extend(evidence)


async def _gh_read(read) -> tuple[int, str, str]:
    """Best-effort read: retain timeout cause separately from the failed-read result."""
    try:
        return await read
    except GhTimeout as exc:
        evidence = _gh_read_timeouts.get()
        if evidence is not None:
            evidence.append(exc)
        return 1, "", str(exc)


class NoChangesError(WorktreeError):
    """The coder produced no commits/diff vs base — a *capability* failure (the
    coder didn't deliver), which the loop escalates up the tier ladder rather than
    treating as an infra error to block on."""


class CoderTimeout(WorktreeError):
    """The coder ran past its time budget (``coder_timeout_s``) and was killed — a
    *capability* failure (didn't deliver in the budget). The loop escalates it when a
    ladder exists, else Blocks; it is NOT transient-retried (re-running the same coder
    on the same prompt would likely hang again)."""


# A coder still streaming at its budget is extended in slices of this size, up to
# CODER_CEILING_FACTOR × the budget; one silent for CODER_IDLE_GRACE_S is not (it matches
# the default ``provider_stall_idle_s``, so a stall killed late still reads as a stall).
CODER_EXTEND_SLICE_S = 300.0
CODER_CEILING_FACTOR = 2.0
CODER_IDLE_GRACE_S = 600.0


def coder_ceiling(timeout):
    """The hard cap an activity-extended dispatch may run to (falsy = unbounded)."""
    return timeout * CODER_CEILING_FACTOR if timeout else timeout


async def coder_bound(aw, timeout, *, idle_s=None):
    """Await a coder dispatch under its ``coder_timeout_s`` bound, counting time asleep (#472).

    ``asyncio.wait_for`` runs on ``time.monotonic()``, which on macOS stops while the machine
    sleeps, so a 1800s bound set during a DarkWake held for hours of real time. The host's
    ``infra.clock.wait_for`` keeps the deadline on a clock that counts sleep; otherwise it
    behaves like ``asyncio.wait_for`` (cancels ``aw`` and raises ``TimeoutError``). A falsy
    ``timeout`` is unbounded, as before. The host import is lazy like every other host import
    here; there is no fallback, since ``min_protoagent_version`` (0.185.0) guarantees it.

    ``idle_s`` (seconds since the coder's last stream event, or None when unknown) makes the
    budget activity-aware: a coder still working when ``timeout`` runs out is given another
    slice at a time, up to ``coder_ceiling(timeout)``, instead of being killed mid-edit. Six
    such kills in a day had their last event 0–42s before the timeout."""
    if not timeout:
        return await aw
    from infra.clock import wait_for

    if idle_s is None:
        return await wait_for(aw, timeout)
    task = asyncio.ensure_future(aw)
    ceiling, spent, budget = coder_ceiling(timeout), 0.0, timeout
    try:
        while True:
            try:
                # Shielded: a slice running out must not cancel the coder we may extend.
                return await wait_for(asyncio.shield(task), budget)
            except asyncio.TimeoutError:
                spent += budget
                idle = idle_s()
                if spent >= ceiling or idle is None or idle >= CODER_IDLE_GRACE_S:
                    raise
                budget = min(CODER_EXTEND_SLICE_S, ceiling - spent)
                log.info(
                    "[project_board] coder still active at %.0fs (idle %.0fs) — extending %.0fs", spent, idle, budget
                )
    except BaseException:
        task.cancel()
        with contextlib.suppress(BaseException):
            await task
        raise


class WorktreeMissing(WorktreeError):
    """The worktree a drive was building in is gone — reaped or deleted under it (#461).

    Not a verdict of any kind: a pre-PR gate whose cwd does not exist never ran, so it
    must not read as a pass (the old "failed to run — treating as pass" opened a PR from
    nothing), and a keep-worktree re-dispatch into it can only fail below the seam. The
    drive fails with this, clearly, and publishes nothing."""

    def __init__(self, path: str, during: str = ""):
        self.path = path
        super().__init__(
            f"worktree missing: {path} no longer exists"
            + (f" ({during})" if during else "")
            + " — it was removed under the drive; nothing was published"
        )


@dataclasses.dataclass(frozen=True)
class StrandedTree:
    """One worktree holding work that exists nowhere else (#405): where it is, the branch
    it was built on, and what is in it (``unpublished_work``'s summary)."""

    path: str
    branch: str
    summary: str


@dataclasses.dataclass(frozen=True)
class PreservedTree:
    """A stranded tree whose work was saved before the tree was cleared (#405) — the
    receipt ``preserve_worktree`` and the removal edges hand back.

    Saved one of two ways: onto a ``stranded/…`` branch (``ref``/``commit`` set), or — a
    husk git can no longer read, whose work cannot be committed — by MOVING the directory
    aside, bytes intact (``moved_to`` set). ``removed`` says whether the tree then really
    left its path; ``why`` says why not."""

    path: str  # where the tree was
    branch: str  # the branch it was built on
    ref: str  # the preservation branch: stranded/<tree dir>/<UTC stamp>; "" when moved aside
    commit: str  # its tip
    summary: str  # what the tree held (``unpublished_work``)
    diffstat: str  # `git diff --shortstat` of the uncommitted part; "" when it was only commits
    moved_to: str = ""  # a husk's new home, when it was moved aside instead of committed
    removed: bool = False  # the tree left its path after the save
    why: str = ""  # …and if not, why not


class StrandedWorkError(WorktreeError):
    """A worktree the board was about to replace or reap holds work that exists nowhere
    else, and it could not be cleared safely — saving it FAILED, or it was saved but the
    tree would not come off its path (#405). The tree was kept. Carries the ``trees`` and
    the ``repo`` they live in; each tree's ``summary`` says exactly which it was.

    The only stranded tree that stops anything: one whose work is safe on a ``stranded/…``
    branch (or, a husk, moved aside) and whose path is free again lets the build go on.
    Not a failure of the build either (it never started), so nothing retries, escalates or
    reaps on it — the loop blocks the card under its own ``stranded-work`` class. The
    message becomes that block's reason, the one place the recovery is written down, so it
    names every path, what is in it, what went wrong, and both ways out. The discard works
    on a husk too: ``git worktree remove`` refuses one, ``rm`` + ``prune`` do not."""

    def __init__(self, repo: str, trees: Iterable[StrandedTree]):
        self.repo = repo
        self.trees = list(trees)
        where = "; ".join(f"{t.path} ({t.branch}): {t.summary}" for t in self.trees)
        one = self.trees[0] if len(self.trees) == 1 else None
        path, branch = (one.path, one.branch) if one else ("<path>", "<branch>")
        super().__init__(
            f"{len(self.trees)} worktree(s) hold work that exists nowhere else and could not be cleared "
            f"safely, so the board kept them and will not build over them — {where}. Recover it (switch "
            f"the tree to a branch of your own and commit, or open a PR from it) or discard it (`chmod -R "
            f"u+w {path} && rm -rf {path} && git -C {repo} worktree prune && git -C {repo} branch -D "
            f"{branch}`{'' if one else ' for each'}), then unblock the card."
        )


class _Husk(WorktreeError):
    """``preserve_worktree`` met a tree git can no longer read (its admin entry is gone —
    a removal interrupted half-way): nothing can be committed from it."""


class BranchCheckedOutError(WorktreeError):
    """``create_worktree`` was asked for a branch that another LIVE worktree has checked
    out (#475). That tree is somebody's — a concurrent drive, an operator's checkout — so
    the board neither resets the branch nor touches the tree. A ``coder.solve`` candidate
    moves on to the next free ``.g<n>`` index instead; any other caller gets this reason."""

    def __init__(self, branch: str, holder: str):
        self.branch = branch
        self.holder = holder
        super().__init__(
            f"branch {branch} is checked out in another worktree ({holder}); the board will not "
            f"reset it or touch that tree"
        )


async def _git(repo: str, *args: str, timeout: float = 60, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    """Run a git command in ``repo``; return (rc, stdout, stderr). ``env`` ADDS to the
    inherited environment — the one use is a private ``GIT_INDEX_FILE``."""
    proc = await spawn_exec(
        "git",
        "-C",
        repo,
        *args,
        # No stdin, own process group (#423): `git commit` runs the repo's hooks, and a
        # hook is a shell tree (husky → pnpm → lint-staged) that must neither read the
        # server's stdin nor outlive a kill — a cancel mid-spawn included.
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **env} if env else None,
    )
    try:
        # communicate_or_kill: ANY exit but a normal one kills and reaps the tree. #211: a
        # task cancel (the operator's cancel verb) while the child runs must not let a
        # `git push` finish and land the branch on the remote; a read error must not leave
        # a hook's children running either.
        out, err = await communicate_or_kill(proc, timeout=timeout)
    except asyncio.TimeoutError:
        raise WorktreeError(f"git {' '.join(args)} timed out after {timeout}s") from None
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


# ── repo-command children: the gate, the acceptance tests, the fixups (#423) ──────────
# A repo-defined shell command (`pnpm install && pnpm run ci`, `make check`) is a TREE,
# not a process: the shell forks the package manager, which forks the test runner. Three
# things went wrong when these were spawned as a bare `create_subprocess_shell`:
#
# * They inherited the SERVER's stdin. In the desktop app that is one never-closing pipe
#   shared by every sidecar, so anything in the tree that reads stdin blocks forever —
#   and could swallow bytes meant for the server. `stdin=DEVNULL` gives it EOF instead.
# * A timeout killed only `/bin/sh`. Its children were orphaned, kept running, and kept
#   our stdout pipe open; ~15 hung `pnpm install`s piled up across two boards.
# * On Python >= 3.11 `await proc.wait()` does not return until every pipe closes, so
#   after that shell-only kill it waited on the orphan — a drive went silent for 8h.
#
# So every such child leads its OWN session (one process group we can kill whole), and
# every timeout or cancel SIGKILLs the group and reaps it on a bound — the host's own
# contract for trees it owns (protoAgent ADR 0098, `infra.proc.group_kwargs`), and what the
# registry's gate smoke already did. The price, the same one the host pays for its shell
# tool and ACP delegates: a member stopped by a signal to its process group no longer takes
# a running gate with it — the drive's cancel path does that, if shutdown reaches it.
# POSIX only: on Windows `killpg` does not exist and this degrades to killing the shell.
_REAP_TIMEOUT_S = 10.0


async def spawn_shell(cmd: str, *, cwd: str, env: dict | None = None, stdout=None, stderr=None):
    """``create_subprocess_shell`` for a repo command: no stdin, its own process group.

    ``stdout``/``stderr`` pass straight through (``PIPE`` / ``STDOUT`` / ``DEVNULL``).
    Pair it with :func:`communicate_or_kill` (or :func:`kill_tree` + :func:`reap`) so a
    timeout or cancel takes the whole tree down, not just the shell.

    A cancel that lands WHILE the spawn is in flight kills the tree too. The process
    exists as soon as ``Popen`` returns, but ``create_subprocess_shell`` keeps awaiting
    its pipe hookup after that; cancelled there, asyncio's own cleanup SIGKILLs only the
    shell and then waits for the pipes to close. If the shell had already forked (any
    ``a && b``, or a loaded box where it got that far first), the child kept the
    stdout pipe, so the cancel blocked for the child's whole run and left it orphaned.
    A Max-Mode sibling cancel lands here whenever the failing tree raises before the
    others finish spawning (a reaped tree fails at launch, so it usually does). So the spawn runs shielded, and a cancel waits for it to
    finish (milliseconds: local pipes), kills the group, and reaps it, then re-raises."""
    return await _spawn_killable(
        asyncio.create_subprocess_shell(
            cmd,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
    )


async def spawn_exec(program: str, *args: str, cwd=None, env: dict | None = None, stdout=None, stderr=None):
    """``create_subprocess_exec`` with :func:`spawn_shell`'s guarantees: no stdin, its own
    process group, and a cancel that lands mid-spawn kills and reaps the group. ``git``
    runs hooks and spawns ``ssh``; ``gh`` runs auth helpers and extensions, so an exec'd
    program is a tree too."""
    return await _spawn_killable(
        asyncio.create_subprocess_exec(
            program,
            *args,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
    )


async def _spawn_killable(spawn_coro):
    """Await an asyncio subprocess spawn whose child leads its own group; if the await is
    cancelled, let the spawn finish, then kill the group and reap it before re-raising
    (see :func:`spawn_shell` for why asyncio's own cleanup there is not enough)."""
    spawn = asyncio.ensure_future(spawn_coro)
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        await asyncio.wait({spawn}, timeout=_REAP_TIMEOUT_S)
        if spawn.done() and not spawn.cancelled() and spawn.exception() is None:
            proc = spawn.result()
            kill_tree(proc)
            await asyncio.shield(reap(proc))
        else:
            spawn.cancel()
        raise


def kill_tree(proc) -> None:
    """SIGKILL ``proc``'s whole process group — the shell AND everything it forked.

    ``spawn_shell`` makes the shell a session leader, so its pgid is its pid. Falls back
    to killing the shell alone when the group is already gone or ``killpg`` is missing."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        return
    except (AttributeError, OSError):
        pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


async def reap(proc, *, timeout: float | None = None) -> None:
    """Wait for a killed tree to exit — on a bound (``_REAP_TIMEOUT_S`` by default). A
    descendant that left the group (daemonised itself into its own session) survives the
    group kill and can hold our pipe open; after the bound it is abandoned rather than
    allowed to hang the caller."""
    bound = _REAP_TIMEOUT_S if timeout is None else timeout
    try:
        await asyncio.wait_for(proc.wait(), timeout=bound)
    except asyncio.TimeoutError:
        pid = getattr(proc, "pid", "?")
        log.warning(
            "[project_board] killed child pid %s: its pipe is still held (a descendant escaped the "
            "process group) after %ss — abandoning it",
            pid,
            bound,
        )


async def communicate_or_kill(proc, *, timeout: float | None) -> tuple[bytes | None, bytes | None]:
    """``proc.communicate()`` on a hard ``timeout``. On ANY exit but a normal return — a
    timeout, a cancel (a caller's own ``wait_for`` expiring included), a read or decode
    error, an ``OSError`` from a pipe — kill the whole tree and reap it before re-raising,
    so no caller can leave a gate running behind it. A cancel used to leave the tree
    running untouched — every drive cancel and shutdown mid-gate leaked one — and any
    other error still did until every exit shared this one cleanup path."""
    try:
        return await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException as exc:
        await _kill_and_reap(proc, exc)
        raise


async def _kill_and_reap(proc, exc: BaseException) -> None:
    """The one cleanup for a spawned tree whose read did not finish normally: SIGKILL the
    group, then reap it on a bound, shielded so a second cancel cannot cut the reap short.
    A coroutine being closed (``GeneratorExit``) must not await, so it only kills."""
    kill_tree(proc)
    if isinstance(exc, GeneratorExit):
        return
    await asyncio.shield(reap(proc))


# Paths the coder writes as its OWN session scratch — the ACP/`proto` coder's private
# state (`.proto/`: session notes + memory) and editor caches (`.cursor`) — into the
# per-feature worktree (its cwd). They must never ride into the feature PR: they make the
# reviewer-facing diff noisy and leak the agent's internal session notes into the target
# repo's history (#49). ``stage_all`` excludes them so a plain ``add -A`` skips them.
CODER_SCRATCH = (".proto", ".cursor")


async def stage_all(worktree: str, *, index_file: str = "") -> tuple[int, str, str]:
    """``git add -A`` over the worktree, MINUS what the board itself put there: the coder's
    scratch (``CODER_SCRATCH``) and the ``node_modules`` links ``create_worktree`` makes.

    The single staging seam — shared by the commit path, the verify/judge diff probes and
    stranded-work preservation — so all of them see the same intended-only file set.
    The scratch is dropped from the INDEX after the add (``reset HEAD -- <scratch>``), never
    named in the add itself, so it depends on no target-repo ``.gitignore`` entry and cannot
    trip ``add``'s refusal of an ignored pathspec, whatever the repo ignores (#465).

    The links need their own lookup. A ``node_modules/`` ignore pattern — the trailing-
    slash spelling most Node repos use — matches only a real directory, so the board's
    SYMLINK is not ignored and ``add -A`` committed it into the PR (#405). Only an
    untracked, un-ignored ``node_modules`` that is a symlink is excluded; a repo that
    really tracks one is untouched.

    ``index_file`` stages into that index instead of the tree's own (``GIT_INDEX_FILE``) —
    preservation's private index, which must never touch the tree's."""
    env = {"GIT_INDEX_FILE": index_file} if index_file else None
    kw = {"env": env} if env else {}
    # The scratch is NEVER named in the `add` (#465). Any pathspec — an exclude included —
    # that matches a path git considers ignored makes `add` print "The following paths are
    # ignored" and exit 1, and whether `.proto` counts as ignored can't be asked up front:
    # with `.proto/` ignored (a global or info/exclude entry) but a file under it tracked,
    # `check-ignore .proto` answers "not ignored" while `add` still refuses the exclude. The
    # #446 probe trusted that answer, so every stranded-work save kept failing there and
    # the card blocked for a human (bd-fgtf). So stage everything `add -A` takes, then put
    # the scratch paths back the way HEAD has them: a tracked scratch file keeps its
    # committed version, an untracked one leaves the index. `reset` never refuses a path
    # for being ignored.
    #
    # The node_modules links are still excluded in the add: `ls-files --others
    # --exclude-standard` lists only paths that are NOT ignored, so naming them is safe.
    excludes: list[str] = []
    rc, out, _err = await _git(
        worktree, "ls-files", "-z", "--others", "--exclude-standard", "--", ":(glob)**/node_modules", **kw
    )
    if rc == 0:
        excludes += [f":(exclude,literal){p}" for p in out.split("\0") if p and _is_board_link(worktree, p)]
    added = await _git(worktree, "add", "-A", "--", ".", *excludes, **kw)
    if added[0] != 0:
        return added
    rc, out, err = await _git(worktree, "reset", "-q", "HEAD", "--", *CODER_SCRATCH, **kw)
    if rc != 0:  # no HEAD to restore from (an unborn branch): nothing is tracked, just drop them
        rc, out, err = await _git(
            worktree, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *CODER_SCRATCH, **kw
        )
    return (rc, out, err) if rc != 0 else added


def _is_board_link(tree: str, entry: str) -> bool:
    """Is this untracked path (a ``status`` or ``ls-files`` entry) one of the
    ``node_modules`` links ``link_node_modules`` made? A ``node_modules/`` ignore pattern — the trailing-slash
    spelling most Node repos use — matches only a real directory, so git reports the
    board's own symlink as untracked in exactly those repos."""
    rel = entry.rstrip("/")
    return os.path.basename(rel) == "node_modules" and os.path.islink(os.path.join(tree, rel))


# `-c core.hooksPath=/dev/null`: a save runs with the repo's hooks OFF. `update-ref` fires
# `reference-transaction`, and a policy hook that rejects it would otherwise make a tree
# impossible to save — a failure our own machinery caused (#405).
_NO_HOOKS = ("-c", "core.hooksPath=/dev/null")


async def _tree_status(path: str) -> tuple[list[str], list[str], str]:
    """The tree's uncommitted changes, as ``(changes, nested, unreadable)``: ``"XY path"``
    entries minus the board's own droppings (``CODER_SCRATCH``, the ``node_modules`` links),
    the nested git repositories among them, and — when git cannot read the tree at all —
    why, with the lists empty.

    ``-z`` so a path with spaces reaches the nested-repo check unquoted. A nested
    repository is a directory holding its own ``.git``: git reports an untracked one as a
    single ``dir/`` entry and never looks inside, and a branch could only record it as a
    pointer — its files and history would not come along."""
    excludes = [f":(exclude){p}" for p in CODER_SCRATCH]
    try:
        # --no-optional-locks: a probe must never take the index lock out from under a
        # tree something may still be writing to (a hung drive's coder, bd-ezs7).
        rc, out, err = await _git(
            path, "--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".", *excludes
        )
    except WorktreeError as exc:
        return [], [], f"unreadable ({exc})"
    if rc != 0:
        return [], [], f"unreadable (git status failed: {(err or out).strip()[:160]})"
    changes: list[str] = []
    nested: list[str] = []
    items = iter(out.split("\0"))
    for item in items:
        if len(item) < 4:
            continue
        xy, entry = item[:2], item[3:]
        if xy[0] in "RC":
            next(items, None)  # a rename/copy's source path rides the next field
        if xy == "??" and _is_board_link(path, entry):
            continue
        changes.append(f"{xy.strip()} {entry}")
        rel = entry.rstrip("/")
        if os.path.exists(os.path.join(path, rel, ".git")):
            nested.append(rel)
    return changes, nested, ""


async def _unique_commits(where: str, branch: str = "", base: str = "", *, head: bool = True) -> int:
    """How many commits the tree's ``HEAD`` (unless ``head=False``) and its ``branch`` hold
    that exist nowhere else — no other branch, tag or remote-tracking ref has them, and
    their content is not already published. Raises ``WorktreeError`` when git cannot say.

    ``HEAD`` AND the branch: a detached HEAD can carry commits its branch never saw, and a
    branch a detached HEAD moved off can carry commits HEAD never saw; ``branch -D`` and a
    forced removal drop both. Every branch counts, candidate or canonical: the verified
    candidate is committed onto the canonical branch before ``open_pr`` pushes it, and a
    restart in that window used to throw the commit away.

    "Already published" keeps the board's own history from reading as stranded work. A
    rebase force-pushes rewritten commits, so the local branch's originals are on no ref;
    a squash-merge lands the content under a new commit and the branch gets deleted. Both
    leave commits git calls unique whose CONTENT is safe, so each is checked by content: if
    merging them into ``origin/<branch>``, ``origin/<base>`` or ``origin/HEAD`` would
    change nothing, they are published (``git merge-tree --write-tree``, in memory)."""
    starts = ["HEAD"] if head else []
    if branch and (await _git(where, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"))[0] == 0:
        starts.append(f"refs/heads/{branch}")
    if not starts:
        return 0
    negate = ["--not", *([f"--exclude={branch}"] if branch else []), "--branches", "--remotes", "--tags"]
    rc, out, err = await _git(where, "rev-list", *starts, *negate)
    if rc != 0:
        raise WorktreeError(f"cannot list its commits: {(err or out).strip()[:160]}")
    unique = out.split()
    if not unique:
        return 0
    upstreams = [f"refs/remotes/origin/{b}" for b in (branch, base) if b] + ["refs/remotes/origin/HEAD"]
    for upstream in dict.fromkeys(upstreams):
        rc, up_tree, _err = await _git(where, "rev-parse", "--verify", "--quiet", f"{upstream}^{{tree}}")
        if rc != 0:
            continue
        for start in starts:
            rc, merged, _err = await _git(where, "merge-tree", "--write-tree", upstream, start)
            if rc != 0 or merged.split("\n", 1)[0].strip() != up_tree.strip():
                break
        else:
            return 0
    return len(unique)


async def recovery_edit_state(path: str) -> tuple:
    """Snapshot coder output without staging or completing the prepared merge."""
    excludes = [f":(exclude){p}" for p in CODER_SCRATCH]
    head = await _git_required(path, "rev-parse", "HEAD")
    diff = await _git_required(path, "diff", "--binary", "HEAD", "--", ".", *excludes)
    names = await _git_required(path, "ls-files", "--others", "--exclude-standard", "-z", "--", ".", *excludes)
    untracked = []
    for name in names.split("\0"):
        if name and not _is_board_link(path, name):
            untracked.append((name, await _conflict_output(path, name)))
    return head, diff, untracked


async def fix_round_unchanged(path: str, start_sha: str) -> str:
    """The head a FIX ROUND ended on when it changed nothing (#476), else ``""``.

    ``start_sha`` is the commit the round STARTED on: the drive reads it right after
    ``create_worktree(resume=True)`` checked the tree out from ``origin/<branch>``. It is
    recorded then, not re-read from the live remote-tracking ref now, because a coder that
    pushed its fix itself moves ``origin/<branch>`` to its own HEAD, and comparing against
    the live ref would call a real fix "no commit" (#477 review).

    The round changed nothing when HEAD is still ``start_sha`` AND nothing is left
    uncommitted (bar the board's own droppings — ``_tree_status``). Handing such a round to
    ``open_pr`` pushes nothing, and the review gate then re-reviews and the reconcile
    re-gates the very head the bounce was about, as if it were new work (bd-524n).

    Any doubt answers ``""`` (no judgement, today's path): no start sha, an unreadable tree,
    or uncommitted work. Logs the head before → after."""
    start_sha = str(start_sha or "").strip()
    if not start_sha:
        return ""
    try:
        rc, after, _e = await _git(path, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    except (WorktreeError, OSError):  # a timeout, or a tree that is not there
        return ""
    after = after.strip()
    if rc != 0 or not after:
        return ""
    log.info("[project_board] fix round in %s: head %s → %s", path, start_sha[:12], after[:12])
    if after != start_sha:
        return ""
    changes, _nested, unreadable = await _tree_status(path)
    if changes or unreadable:
        return ""
    return after


async def unpublished_work(path: str, *, branch: str = "", base: str = "") -> str:
    """What removing the worktree at ``path`` — and deleting ``branch`` with it — would
    destroy, as a short summary; ``""`` when nothing would be lost (#405).

    Counts every uncommitted change git can see — modified, staged, deleted, untracked —
    minus the board's own droppings (the coder's session scratch, ``CODER_SCRATCH``, the
    exclusion ``stage_all`` applies, so "clean" means "nothing a PR would carry"; and the
    ``node_modules`` links ``create_worktree`` makes). Names any nested git repository,
    which no branch can hold. And counts the commits ``HEAD`` and ``branch`` hold that
    exist nowhere else (``_unique_commits``); ``base``, when the caller knows it, sharpens
    the published check.

    ``""`` when ``path`` is not a worktree root (no ``.git`` in it): trees live inside the
    main checkout, so git would answer for THAT repo instead. Fails toward keeping the
    tree: on a real worktree, a git that errors or times out reports it as unreadable,
    which every caller treats as work."""
    if not os.path.exists(os.path.join(path, ".git")):
        return ""
    changes, nested, unreadable = await _tree_status(path)
    if unreadable:
        return unreadable
    parts = []
    if changes:
        more = f", … ({len(changes) - 5} more)" if len(changes) > 5 else ""
        parts.append(f"{len(changes)} uncommitted file(s): {', '.join(changes[:5])}{more}")
    if nested:
        parts.append(f"a nested git repository at {', '.join(nested[:3])}")
    try:
        n = await _unique_commits(path, branch, base)
    except WorktreeError as exc:
        return "; ".join([*parts, f"unreadable ({exc})"])
    if n:
        parts.append(f"{n} commit(s) that no other branch, tag or remote holds")
    return "; ".join(parts)


# Where a stranded tree's work goes before the tree is removed (#405): one NEW branch per
# tree and moment, `stranded/<tree dir>/<UTC stamp>`. Outside the board's `feat/` namespace,
# so no reap, rebuild or `branch -D` of the board's ever reaches it.
STRANDED_REF_PREFIX = "stranded/"
_REF_TRIES = 20  # names tried before a save may fail on naming — never, in practice
# How a save commit `preserve_worktree` wrote is told from a coder's own (its subject and
# author): resuming from one puts its content back as UNCOMMITTED changes on its parent.
_STRANDED_SUBJECT = "stranded work from "
_STRANDED_AUTHOR = "project-board"


def _stamp() -> str:
    """The UTC stamp, to the millisecond, a preservation branch is named with. A seam so a
    test can pin it and force the collision a save must survive."""
    now = time.time()
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z"


async def _create_stranded_ref(where: str, name: str, commit: str) -> str:
    """Create ``stranded/<name>/<stamp>`` at ``commit`` and return it — a NEW branch, never
    an overwrite: ``update-ref`` with an empty old value refuses a name that exists, and a
    taken name is retried with a ``-2``, ``-3``… suffix rather than failing the save. The
    tree dir in the name keeps two trees apart, the millisecond stamp two moments; the
    suffix covers what is left, so a save can never fail on a collision of our own making.
    Hooks off (``_NO_HOOKS``). Raises ``WorktreeError`` on any other refusal."""
    first = f"refs/heads/{STRANDED_REF_PREFIX}{name}/{_stamp()}"
    for n in range(_REF_TRIES):
        ref = first if n == 0 else f"{first}-{n + 1}"
        rc, out, err = await _git(where, *_NO_HOOKS, "update-ref", ref, commit, "")
        if rc == 0:
            return ref[len("refs/heads/") :]
        if (await _git(where, "rev-parse", "--verify", "--quiet", ref))[0] != 0:
            raise WorktreeError(f"creating {ref} failed: {(err or out).strip()[:200]}")
    raise WorktreeError(f"every name tried for the branch of {name} was taken")


async def preserve_worktree(repo: str, path: str, branch: str, *, summary: str = "") -> PreservedTree:
    """Save everything the tree at ``path`` holds that exists nowhere else onto a NEW branch,
    ``stranded/<tree dir>/<UTC stamp>``, without touching the tree, its index or its branch —
    and prove it landed (#405). Raises ``WorktreeError`` on any failure — ``_Husk`` when git
    cannot read the tree at all — and the caller must then keep the tree, or at most move
    it aside: work that could not be saved is never destroyed.

    The commit is the tree's HEAD plus its working state, staged through ``stage_all`` into
    a PRIVATE index (``GIT_INDEX_FILE``, seeded from a copy of the tree's own for its stat
    cache). So it carries exactly what a PR would — tracked and untracked changes, no coder
    scratch, no board ``node_modules`` link — and the tree's index is never written. When
    the branch holds commits a detached HEAD does not, its tip becomes a second parent, so
    both histories survive. ``commit-tree`` rather than ``commit``, and every step with the
    repo's hooks OFF (``_NO_HOOKS`` — ``update-ref`` would otherwise fire
    ``reference-transaction``); ``--no-gpg-sign`` so no signing prompt can hang it; the
    identity pinned so a repo with none configured can still save. A tree whose only unique
    work is commits gets the branch at its HEAD, with no new commit.

    A nested git repository refuses the save: a branch would hold only a pointer to it,
    and removing the tree would take its files and history.

    The ref is read back and its tree compared with the one just written: that proof, not
    an exit code, is what lets a caller remove the tree."""
    rc, head, err = await _git(path, "rev-parse", "--verify", "HEAD")
    if rc != 0:
        raise _Husk(f"preserving {path}: git cannot read the tree ({(err or head).strip()[:160]})")
    head = head.strip()
    _changes, nested, unreadable = await _tree_status(path)
    if unreadable:
        raise _Husk(f"preserving {path}: git cannot read the tree ({unreadable})")
    if nested:
        raise WorktreeError(
            f"preserving {path}: it holds a nested git repository at {', '.join(nested[:3])} — a branch "
            "can record that only as a pointer, not its files or history, so the tree is kept as it is"
        )
    parents = [head]
    if branch:
        rc, tip, _err = await _git(path, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        tip = tip.strip()
        if rc == 0 and tip and tip != head and (await _git(path, "merge-base", "--is-ancestor", tip, head))[0] != 0:
            parents.append(tip)
    scratch = tempfile.mkdtemp(prefix="pb-stranded-")
    try:
        index = os.path.join(scratch, "index")
        env = {"GIT_INDEX_FILE": index}
        own = _checked(await _git(path, "rev-parse", "--git-path", "index"), path, "locating the index")
        own = own if os.path.isabs(own) else os.path.join(path, own)
        if os.path.exists(own):
            shutil.copyfile(own, index)
        else:
            _checked(await _git(path, "read-tree", "HEAD", env=env), path, "seeding a private index")
        _checked(await stage_all(path, index_file=index), path, "staging")
        tree = _checked(await _git(path, "write-tree", env=env), path, "writing the tree")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    commit, diffstat = head, ""
    head_tree = _checked(await _git(path, "rev-parse", "--verify", f"{head}^{{tree}}"), path, "reading HEAD's tree")
    if tree != head_tree or len(parents) > 1:
        message = (
            f"{_STRANDED_SUBJECT}{path} ({branch or 'no branch'})\n\n"
            f"Saved by project-board before the tree was removed (#405). It held: {summary or 'unknown'}"
        )
        commit = _checked(
            await _git(
                path,
                *_NO_HOOKS,
                "-c",
                "user.name=project-board",
                "-c",
                "user.email=project-board@localhost",
                "commit-tree",
                "--no-gpg-sign",
                *[arg for parent in parents for arg in ("-p", parent)],
                "-m",
                message,
                tree,
            ),
            path,
            "committing",
        )
        diffstat = _checked(await _git(path, "diff", "--shortstat", head, commit), path, "measuring the diff")
    try:
        ref = await _create_stranded_ref(path, os.path.basename(os.path.normpath(path)), commit)
    except WorktreeError as exc:
        raise WorktreeError(f"preserving {path}: {exc}") from exc
    if _checked(await _git(path, "rev-parse", "--verify", f"refs/heads/{ref}^{{tree}}"), path, "reading back") != tree:
        raise WorktreeError(f"preserving {path}: {ref} does not hold the tree's state")
    return PreservedTree(os.path.abspath(path), branch, ref, commit, summary, diffstat)


def _checked(result: tuple[int, str, str], path: str, step: str) -> str:
    """A ``_git`` result's stripped stdout — or, on a non-zero exit, the ``WorktreeError``
    that makes ``preserve_worktree``'s caller keep the tree."""
    rc, out, err = result
    if rc != 0:
        raise WorktreeError(f"preserving {path}: {step} failed: {(err or out).strip()[:200]}")
    return out.strip()


def preserved_note(repo: str, preserved: Iterable[PreservedTree], *, base: str = "") -> str:
    """The card comment for trees whose work was saved (#405): each branch — or, for a
    husk, the place it was moved — what it holds, whether the tree really left its path,
    and how to look at the work or take it back. ``base`` (the card's base branch) makes the
    inspect/salvage commands exact; without it they fall back to the preserved commit."""
    trees = list(preserved)
    lines = [f"stranded work preserved: {len(trees)} worktree(s) held changes that existed nowhere else."]
    for t in trees:
        if t.moved_to:
            where = f"git could no longer read it, so the directory was moved, as it was, to {t.moved_to}" + (
                f", and its branch's commits saved on {t.ref}" if t.ref else ""
            )
        else:
            where = f"saved on {t.ref} ({t.diffstat or 'commits only'})" + (
                ", and the tree removed" if t.removed else f" — but the tree could NOT be removed: {t.why}"
            )
        lines.append(f"- {t.path} ({t.branch}): {where}. It held {t.summary}")
    refs = [t.ref for t in trees if t.ref]
    if refs:
        ref = refs[0] if len(refs) == 1 else "<branch>"
        if base:
            lines.append(f"Inspect: git -C {repo} diff origin/{base}...{ref}")
            lines.append(
                f"Salvage: git -C {repo} cherry-pick origin/{base}..{ref} — or push {ref} and open a PR from it."
            )
        else:
            lines.append(f"Inspect: git -C {repo} show --stat {ref}")
            lines.append(f"Salvage: cherry-pick its commits onto your branch, or push {ref} and open a PR from it.")
        lines.append(f"Delete it once it is no longer needed: git -C {repo} branch -D {ref}")
    return "\n".join(lines)


def slugify(title: str, max_len: int = 40) -> str:
    """A filesystem/branch-safe slug of a feature title (#227): lowercased, every run of
    non-alphanumerics collapsed to a single hyphen, leading/trailing hyphens stripped,
    truncated to ``max_len`` chars (then a hyphen the cut left dangling is stripped).
    Returns ``""`` for a title that is empty or all-punctuation — the branch/dir helpers
    fall back to the bare ``feat-<fid>`` shape in that case."""
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    if len(s) > max_len:
        s = s[:max_len].rstrip("-")
    return s


def branch_name(fid: str, title: str = "", *, slug: str | None = None) -> str:
    """The git branch for a feature build: ``feat/<fid>-<slug>`` (#227), or the bare
    ``feat/<fid>`` when the title slugs to nothing. The ``<fid>`` is the machine key at
    the front — every recovery/parsing path keys off it; the ``-<slug>`` is human sugar
    for reviewers reading a branch list. A recorded ``slug`` (#716) wins over the title."""
    slug = slugify(title) if slug is None else slug
    return f"feat/{fid}-{slug}" if slug else f"feat/{fid}"


def worktree_dir(fid: str, title: str = "", *, slug: str | None = None) -> str:
    """The per-feature worktree directory basename — ``feat-<fid>-<slug>`` (#227), or the
    bare ``feat-<fid>`` when the title slugs to nothing. Mirrors ``branch_name`` (``/`` →
    ``-``) so a worktree dir and its branch share the same ``<fid>-<slug>`` tail."""
    slug = slugify(title) if slug is None else slug
    return f"feat-{fid}-{slug}" if slug else f"feat-{fid}"


def is_branch_slug(slug) -> bool:
    """Is ``slug`` a value ``slugify`` could have produced — ``[a-z0-9-]`` with no leading,
    trailing or doubled hyphen, at most 40 chars, or ``""``? Exactly the values for which
    ``slugify(slug) == slug``, so a recorded slug can stand in wherever a title is slugged."""
    return isinstance(slug, str) and slugify(slug) == slug


def slug_from_head(fid: str, head: str) -> str | None:
    """The slug of a PR head branch named ``feat/<fid>-<slug>`` (or the bare ``feat/<fid>``
    → ``""``) — ``None`` for a head that is not this card's canonical shape."""
    head = (head or "").strip()
    if head == f"feat/{fid}":
        return ""
    prefix = f"feat/{fid}-"
    if head.startswith(prefix) and is_branch_slug(head[len(prefix) :]) and head[len(prefix) :]:
        return head[len(prefix) :]
    return None


def branch_title_for(feature: dict) -> str:
    """The title to slug onto ``feature``'s branch/dir tail, with no ``gh`` call (#716):
    its recorded ``branch_slug`` when that is a valid slug (a slug slugs to itself, so
    ``branch_name(fid, branch_title_for(f))`` names the recorded branch), else its current
    title. The sync sibling of ``resolve_branch`` for paths that run often or have no
    checkout to read a PR from; a legacy card (no recorded slug) gets today's title-derived
    name, so a caller that can see the PR head should also accept ``slug_from_head``."""
    recorded = feature.get("branch_slug")
    if is_branch_slug(recorded):
        return recorded
    return str(feature.get("title") or "")


@dataclasses.dataclass(frozen=True)
class BranchIdentity:
    """Which branch (and worktree dir) a card builds on (#716), and where that came from.

    ``slug`` slugs to itself, so it can be passed anywhere a ``title`` is slugged onto the
    branch/dir tail and names the same branch. ``source`` is ``"recorded"`` (the card's
    `slug:` label), ``"pr"`` (a legacy card's PR head — record it), ``"title"`` (a card
    whose branch was never named — record it) or ``"fallback"`` (a legacy card whose PR
    head could not be read: today's title-derived name, and nothing is recorded)."""

    branch: str
    worktree_dir: str
    slug: str
    source: str

    @property
    def should_record(self) -> bool:
        return self.source in ("pr", "title")


async def pr_head_branch(pr_url: str, *, cwd: str = ".") -> str:
    """The PR's head branch name (``headRefName``) — ``""`` when gh fails, times out or is
    missing. Never raises: the branch resolver falls back to the title on ``""``."""
    if not pr_url:
        return ""
    try:
        rc, out, _err = await _gh_read(
            _gh("pr", "view", pr_url, "--json", "headRefName", "--jq", ".headRefName", cwd=cwd)
        )
    except (WorktreeError, OSError):
        return ""
    return out.strip() if rc == 0 else ""


async def resolve_branch(feature: dict, *, cwd: str = ".") -> BranchIdentity:
    """THE branch a card builds and fixes on (#716): its recorded slug when it has one,
    else the name its current title gives — so a rename never moves an existing branch.

    A legacy card (a PR but no recorded slug) takes its slug from the PR's head branch
    (``feat/<fid>-<slug>``); when that read fails or names some other shape it falls back
    to the title-derived name with ``source="fallback"``, so the caller records nothing
    and a later round can still read the PR. Never raises and never blocks a dispatch."""
    fid = str(feature.get("id") or "")
    title = str(feature.get("title") or "")
    recorded = feature.get("branch_slug")
    if is_branch_slug(recorded):
        slug, source = recorded, "recorded"
    elif feature.get("pr_url"):
        head = await pr_head_branch(str(feature.get("pr_url") or ""), cwd=cwd)
        from_head = slug_from_head(fid, head)
        if from_head is not None:
            slug, source = from_head, "pr"
        else:
            log.warning(
                "[project_board] %s: could not read its PR's head branch (%r) — naming the branch from its title",
                fid,
                head,
            )
            slug, source = slugify(title), "fallback"
    else:
        slug, source = slugify(title), "title"
    return BranchIdentity(branch_name(fid, slug=slug), worktree_dir(fid, slug=slug), slug, source)


async def base_checkout_dirt(repo: str, base: str = "") -> str:
    """Why ``repo``'s MAIN checkout is not a faithful stand-in for the base branch — ''
    when it is one.

    The gate preflight smoke-runs a project's gate with ``cwd=<repo>`` on the premise
    that coders only ever touch worktrees, so the main checkout still sits at base. That
    premise is about the CODERS; it says nothing about the operator, who edits that same
    checkout by hand. When it doesn't hold, the preflight's verdict is about the
    operator's uncommitted work rather than about the base every worktree branches from
    — which can silently freeze a whole project (a local edit that reddens the gate) or
    silently clear a genuinely broken one.

    Reports two kinds of dirt, cheaply (two plumbing calls, no fetch, no network):
    uncommitted tracked changes, and a HEAD that isn't on ``base``. Untracked files are
    NOT dirt — build output and scratch dirs live in every working checkout and don't
    change what the gate compiles. A git failure returns '' (unknown → not dirt): this
    check may only ever downgrade a verdict to indeterminate, never invent one."""
    try:
        rc, out, _err = await _git(repo, "status", "--porcelain", "--untracked-files=no")
        if rc != 0:
            return ""
        reasons = []
        if out.strip():
            # porcelain v1 is "XY PATH" — slice the 2 status columns off each line as it
            # comes. NOT off a pre-stripped block: that eats the first line's leading
            # space and takes a character of the filename with it (" M store.py" then
            # reads as "tore.py").
            files = [ln[2:].strip() for ln in out.splitlines() if ln[2:].strip()][:5]
            reasons.append(f"uncommitted changes to {', '.join(files)}")
        if base:
            rc_b, head, _e = await _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
            if rc_b == 0 and head.strip() and head.strip() != base:
                reasons.append(f"HEAD is on {head.strip()!r}, not the base branch {base!r}")
        return "; ".join(reasons)
    except Exception:  # noqa: BLE001 — an unavailable git must not manufacture dirt
        return ""


async def checkout_head_sha(repo: str) -> str:
    """The commit ``repo``'s main checkout has checked out (``git rev-parse HEAD``), or ''
    when git can't say (no repo, no commits, git missing). Local only: no fetch, no network.

    The gate preflight keys its cached verdict on this (#456). The preflight runs the gate
    in this checkout, so its verdict describes this commit. A new commit invalidates it, and
    re-running the gate on the same commit only repeats the answer. '' means "unknown", and
    the caller keeps its old once-per-run behaviour."""
    try:
        rc, out, _err = await _git(repo, "rev-parse", "HEAD")
    except Exception:  # noqa: BLE001 — an unavailable git is "unknown", never an error
        return ""
    return out.strip() if rc == 0 else ""


async def checkout_branch(repo: str) -> str:
    """The branch ``repo``'s main checkout has checked out (``git rev-parse --abbrev-ref
    HEAD``) — ``"main"``, a feature branch, or ``"HEAD"`` when the HEAD is detached; ``""``
    only when git cannot say (no repo, no commits, git missing). Local only: no fetch, no
    network. The off-base recovery sweep reads this to tell an off-base checkout from one on
    its base branch, and to name the branch it was left on. Never raises."""
    try:
        rc, out, _err = await _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    except Exception:  # noqa: BLE001 — an unavailable git is "unknown", never an error
        return ""
    return out.strip() if rc == 0 else ""


async def changed_paths(tree: str, base: str = "") -> list[str] | None:
    """The repo-relative paths a worktree changes against the point it forked from
    ``base``: commits made since then, uncommitted edits to tracked files, and new untracked
    files. The board's own leftovers are dropped: the coder scratch (``CODER_SCRATCH``) and
    the ``node_modules`` links. Returns ``None`` when git can't say.

    ``coder.solve()``'s path-scoped oracle (#459) uses this to pick which test command a
    candidate needs. The fork point is ``merge-base HEAD origin/<base>``, falling back to the
    local ``<base>`` and then to ``HEAD``. So a candidate that commits its work and one that
    leaves it uncommitted both report the same files. With no ``base`` the fork point is
    the merge-base with the remote's default branch (``origin/HEAD``), then with the
    branch's upstream (#467 review).

    A rename or a deletion lists BOTH sides (#467 review). `git mv src/core.py docs/core.md`
    changes what `src/**` tests cover, and diff's rename detection would report only the
    new name. So ``--no-renames`` is used: the move is listed as a deleted ``src/core.py``
    plus a new ``docs/core.md``."""
    try:
        fork = ""
        refs = (f"origin/{base}", base) if base else ("origin/HEAD", "@{upstream}")
        for ref in refs:
            rc, out, _err = await _git(tree, "merge-base", "HEAD", ref)
            if rc == 0 and out.strip():
                fork = out.strip()
                break
        rc, out, _err = await _git(tree, "diff", "--name-only", "--no-renames", "-z", fork or "HEAD", "--")
        if rc != 0:
            return None
        rc_u, untracked, _err = await _git(tree, "ls-files", "--others", "--exclude-standard", "-z")
        if rc_u != 0:
            return None
    except WorktreeError:
        return None
    paths: list[str] = []
    for entry in [*out.split("\0"), *untracked.split("\0")]:
        rel = entry.strip()
        if not rel or rel in paths or _is_board_link(tree, rel):
            continue
        if any(rel == s or rel.startswith(s + "/") for s in CODER_SCRATCH):
            continue
        paths.append(rel)
    return paths


async def origin_github_slug(repo: str) -> str:
    """The ``owner/repo`` the checkout's ``origin`` remote points at on GitHub, or ``""``
    (no origin, not GitHub, git unavailable). A LOCAL read (``git remote get-url``) — no
    network and no credential, unlike ``repo_slug``, which asks ``gh`` for the repo a PR
    would target. Registering a board project as a managed project (#452) records this
    as the registry entry's ``github``. Never raises."""
    try:
        rc, out, _err = await _git(repo, "remote", "get-url", "origin", timeout=15)
    except Exception:  # noqa: BLE001 — an unknown remote is "", never an error
        return ""
    return parse_github_remote(out) if rc == 0 else ""


async def refresh_base_checkout(repo: str, base: str) -> dict:
    """Bring ``repo``'s MAIN checkout up to ``origin/<base>`` when that is safe (#452).

    Worktrees are cut from ``origin/<base>``, but the checkout the agent READS (and the
    one registered as a managed project) stayed at whatever HEAD it was cloned at: an
    agent read a v0.7.1 tree an hour after v0.9.0 shipped. So this fetches the base and,
    ONLY when the checkout is clean and on the base branch, fast-forwards it
    (``merge --ff-only``). It never resets, rebases, stashes or switches branches: a
    checkout with uncommitted edits, on another branch, or with local commits the remote
    lacks is left exactly as it is and reported ``stale`` with the reason.

    Returns ``{"state", "behind", "detail"}``. ``state`` is ``current`` (already at
    ``origin/<base>``), ``fast_forwarded`` (moved; ``behind`` is how far), ``stale`` (behind
    or diverged and NOT moved; ``detail`` says why) or ``unknown`` (the fetch or a read
    failed; ``detail`` says which). Never raises."""
    base = str(base or "").strip() or "main"
    try:
        rc, _out, err = await _git(repo, "fetch", "--quiet", "origin", base, timeout=90)
        if rc != 0:
            return {"state": "unknown", "behind": 0, "detail": f"git fetch origin {base} failed: {err.strip()[:200]}"}
        remote = f"origin/{base}"
        rc_b, behind_out, err_b = await _git(repo, "rev-list", "--count", f"HEAD..{remote}")
        rc_a, ahead_out, _e = await _git(repo, "rev-list", "--count", f"{remote}..HEAD")
        if rc_b != 0 or rc_a != 0:
            return {
                "state": "unknown",
                "behind": 0,
                "detail": f"could not compare HEAD with {remote}: {err_b.strip()[:200]}",
            }
        behind, ahead = int(behind_out.strip() or 0), int(ahead_out.strip() or 0)
        if behind == 0:
            return {"state": "current", "behind": 0, "detail": ""}
        dirt = await base_checkout_dirt(repo, base)
        if dirt:
            return {
                "state": "stale",
                "behind": behind,
                "detail": f"{behind} commit(s) behind {remote}, not fast-forwarded: {dirt}",
            }
        if ahead:
            return {
                "state": "stale",
                "behind": behind,
                "detail": f"{behind} commit(s) behind {remote} and {ahead} ahead (diverged) — not fast-forwarded",
            }
        # --no-overwrite-ignore (#452 review M1): an IGNORED local file that upstream starts
        # tracking (an operator's secret.env vs a committed template) would otherwise be
        # silently replaced. With it git refuses, and the checkout reads `stale`.
        rc_m, _o, err_m = await _git(repo, "merge", "--ff-only", "--no-overwrite-ignore", "--quiet", remote)
        if rc_m != 0:
            return {
                "state": "stale",
                "behind": behind,
                "detail": f"{behind} commit(s) behind {remote}; fast-forward refused: {err_m.strip()[:200]}",
            }
        log.info("[project_board] base checkout %s fast-forwarded %d commit(s) to %s", repo, behind, remote)
        return {"state": "fast_forwarded", "behind": behind, "detail": ""}
    except Exception as exc:  # noqa: BLE001 — a refresh problem is reported, never raised into the sweep
        return {"state": "unknown", "behind": 0, "detail": f"base refresh failed: {exc}"}


async def off_base_checkout(repo: str, base: str) -> dict:
    """The facts the off-base recovery sweep needs about ``repo``'s MAIN checkout — whether
    it sits on ``base``, and if not, whether it can be switched back safely (bd-z4jw6).

    ``refresh_base_checkout`` fast-forwards a checkout ONLY while it is on its base branch, so
    one left on another branch (an operator's release branch after a release ship) is never
    moved and its project's cards sit unclaimed. This reports what a recovery pass must know
    before it may act:

    ``{"branch", "off_base", "dirty", "unpushed", "error"}`` —
      * ``branch`` — the current branch (``checkout_branch``), ``"HEAD"`` when detached; ``""``
        only when git could not say.
      * ``off_base`` — ``True`` when HEAD is not on ``base``, ``False`` when it is, ``None`` on
        an error.
      * ``dirty`` — ``True`` when the tree has uncommitted TRACKED changes. Untracked files
        never count (build output and scratch dirs live in every working checkout), the same
        rule as :func:`base_checkout_dirt`.
      * ``unpushed`` — how many commits the current branch holds that ``origin/<base>`` and
        the branch's own upstream lack (0 when everything is published; :func:`_unique_commits`).
      * ``error`` — non-empty when ANY check git needs for the decision failed. The caller
        must then do NOTHING (never switch, never page): this may only ever downgrade to
        uncertain, never invent a verdict.

    Local git only — it reads remote-tracking refs already on disk, it never fetches. Never
    raises."""
    base = str(base or "").strip() or "main"
    branch = await checkout_branch(repo)
    if not branch:
        return {"branch": "", "off_base": None, "dirty": False, "unpushed": 0, "error": "git could not read HEAD"}
    if branch == base:
        return {"branch": branch, "off_base": False, "dirty": False, "unpushed": 0, "error": ""}
    # Off base. Read tracked-only dirt with a raw status so a git FAILURE (rc != 0) is told
    # apart from a clean tree — base_checkout_dirt() collapses both to "", which a switch
    # must never read as "clean".
    try:
        rc, out, err = await _git(repo, "status", "--porcelain", "--untracked-files=no")
    except WorktreeError as exc:
        return {"branch": branch, "off_base": True, "dirty": False, "unpushed": 0, "error": f"git status failed: {exc}"}
    if rc != 0:
        return {
            "branch": branch,
            "off_base": True,
            "dirty": False,
            "unpushed": 0,
            "error": f"git status failed: {(err or out).strip()[:160]}",
        }
    dirty = bool(out.strip())
    try:
        # A detached HEAD is not a branch head, so it has no ref name to exclude.
        unpushed = await _unique_commits(repo, branch=branch if branch != "HEAD" else "", base=base)
    except WorktreeError as exc:
        return {
            "branch": branch,
            "off_base": True,
            "dirty": dirty,
            "unpushed": 0,
            "error": f"cannot tell if its commits are pushed: {exc}",
        }
    return {"branch": branch, "off_base": True, "dirty": dirty, "unpushed": unpushed, "error": ""}


async def origin_branch_exists(repo: str, branch: str) -> bool:
    """Check live origin, never a stale tracking ref; failed reads remain uncertain."""
    ref = f"refs/heads/{branch}"
    rc, out, err = await _git(repo, "ls-remote", "--heads", "origin", ref, timeout=60)
    if rc:
        raise WorktreeError(f"git ls-remote failed: {(err or out).strip()[:200]}")
    return any(line.split()[1:] == [ref] for line in out.splitlines())


async def switch_base_checkout(repo: str, base: str) -> dict:
    """Switch ``repo``'s MAIN checkout back onto its ``base`` branch with ``git switch
    <base>`` (bd-z4jw6). The off-base recovery sweep calls this ONLY after it has confirmed
    the checkout is board-owned, has no uncommitted tracked changes, and holds no commits a
    remote lacks — so the switch loses nothing.

    It never stashes, resets, force-switches or deletes a branch: a plain ``git switch``
    refuses rather than overwrite local work, and the branch it leaves keeps every commit it
    had. Sits next to :func:`refresh_base_checkout`, which fast-forwards the checkout once it
    is back on base.

    Returns ``{"state", "detail"}``: ``switched`` (now on ``base``), or ``unknown`` (git
    refused or could not run — ``detail`` says why, and the checkout is left exactly as it
    was). Never raises."""
    base = str(base or "").strip() or "main"
    try:
        rc, out, err = await _git(repo, "switch", base)
    except WorktreeError as exc:
        return {"state": "unknown", "detail": f"git switch {base} failed: {exc}"}
    if rc != 0:
        return {"state": "unknown", "detail": f"git switch {base} refused: {(err or out).strip()[:200]}"}
    log.info("[project_board] base checkout %s switched back to %s", repo, base)
    return {"state": "switched", "detail": ""}


async def prune_stale_worktrees(repo: str) -> str:
    """``git worktree prune -v`` in ``repo`` — drop stale ``.git/worktrees/*`` admin
    entries whose working tree is gone (a branch merged + its tree deleted, or a tree
    created outside the loop and later removed by hand). Verbose so the pruned entries
    are surfaced; when it cleans anything, it is logged at WARNING (#225): a corrupt
    worktree admin dir is exactly what makes git refuse a fresh ``worktree add`` with
    'fatal: not a git repository'. Best-effort — a non-zero prune is ignored (the
    subsequent ``worktree add`` reports the real error). Returns the stripped output."""
    _rc, out, _err = await _git(repo, "worktree", "prune", "-v")
    out = out.strip()
    if out:
        log.warning("[project_board] pruned stale worktree(s) in %s:\n%s", repo, out)
    return out


async def create_worktree(
    repo: str,
    base: str,
    fid: str,
    root: str = ".worktrees",
    title: str = "",
    *,
    resume: bool = False,
    integrate: bool = False,
) -> tuple[str, str]:
    """``git worktree add <root>/feat-<id>[-<slug>] -b feat/<id>[-<slug>] <base>``.

    Returns (absolute worktree path, branch). The branch is fresh off ``base`` so
    the blast radius is one throwaway tree. Cleans a stale worktree/branch of the
    same name first (idempotent re-run after a crashed feature) — after saving any work
    that tree holds that exists nowhere else to a ``stranded/…`` branch
    (``preserve_worktree``), or raising ``StrandedWorkError`` and leaving it untouched when
    saving fails (#405). A leftover directory with no ``.git`` (a husk) is moved aside, and
    a leftover BRANCH of the same name is recreated, after its unique commits are saved —
    never terminal; only a branch another live worktree has checked out is refused, with
    ``BranchCheckedOutError`` (#475).

    ``resume`` (a FIX ROUND on a card that already has an open PR) starts from
    ``origin/<branch>`` instead — the PR head — when that ref resolves. Without it the
    coder is handed a clean tree off base while the prompt tells it to "fix every finding
    in the existing branch": the prompt and the filesystem disagree, and the coder must
    re-implement the whole change before it can address a one-line finding. On a large
    card that does not fit in the dispatch timeout at all (three 30-minute rounds, zero
    commits, observed live). A missing remote branch falls back to ``base`` — a card
    whose branch was deleted still builds rather than failing the dispatch.

    Preventively runs ``git worktree prune`` before the add (#225): stale
    ``.git/worktrees/*`` entries left behind outside the loop — branches merged and
    their trees deleted by hand — corrupt the worktree state enough that git refuses a
    fresh ``worktree add`` with 'fatal: not a git repository' (observed for the
    release-tools checkout). If the add still fails with a git error, prune again and
    retry it ONCE before blocking.

    ``title`` (#227) is slugged onto the canonical branch/dir tail for readability;
    throwaway candidate worktrees (``.g<n>``/``.c<k>``) pass none, keeping the bare
    ``feat-<cid>`` shape the candidate-suffix stripping relies on."""
    branch = branch_name(fid, title)
    rel = os.path.join(root, worktree_dir(fid, title))
    path = os.path.join(repo, rel)
    if (
        resume
        and os.path.exists(os.path.join(path, ".git"))
        and (await _operation_present(path, "rebase-merge") or await _operation_present(path, "rebase-apply"))
    ):
        raise IntegrationRequired(f"Interrupted rebase preserved in {path}; complete it before recovery")
    if (
        resume
        and os.path.exists(os.path.join(path, ".git"))
        and (await _operation_present(path, "MERGE_HEAD") or await _unpublished_recovery(path, branch))
    ):
        # A recovery may hold an unfinished merge OR an unpublished resolution commit.
        # Keep both across a restart; neither can be reconstructed from the remote head.
        current = await _git_required(path, "branch", "--show-current")
        if current != branch:
            raise WorktreeError(f"Interrupted integration belongs to {current}, not {branch}")
        await _git_required(path, "fetch", "origin")
        # The kept tree is handed over index and working files included, so another card's
        # changes left in it would reach the coder — and `prepare_integration`'s "Preserve
        # retained edits" commit would put them in this card's PR (#854). Move them aside
        # first; the card's own recovery work and the board's merge stay.
        await clear_foreign_changes(repo, path, branch, base)
        if await _operation_present(path, "MERGE_HEAD") or await _unpublished_recovery(path, branch):
            await install_base_push_guard(path, base)  # #880: a kept tree is guarded too
            if integrate:
                await prepare_integration(path, branch, base)
            return path, branch
        # Only foreign changes kept the tree: nothing of the card's own is left in it, so
        # rebuild from the PR head below like any other fix round.
        log.info("[project_board] %s: kept tree held only foreign changes — rebuilding from %s", fid, branch)
    # Preventive: drop stale worktree admin entries before touching anything (#225).
    await prune_stale_worktrees(repo)
    # The cleanup below is `remove --force` + `branch -D`. On a tree whose coder died
    # before promotion, that is the only copy of the work — bd-ezs7's finished 170 lines
    # survived only because a hung drive kept the card from re-dispatching (#405). So a
    # tree holding work is saved to a `stranded/…` branch first, or refused if that fails.
    # (The drive sets such trees aside itself, with a card comment, before it asks for a
    # fresh tree; this is the backstop for every other caller.)
    await _clear_for(repo, path, branch, base, "replacing")
    # Best-effort cleanup of a prior run's leftovers — on the same bound as
    # `remove_worktree`, and never raising: a timeout here must not skip the checks below.
    try:
        await _git(repo, "worktree", "remove", "--force", rel, timeout=300)
    except WorktreeError as exc:
        log.warning("[project_board] removing the old %s failed: %s", rel, exc)
    # Branch off the LATEST remote base. Two-branch repos put features on `dev`,
    # which the local clone may not even have as a branch; and even when it does, a
    # stale local ref would build off old code. Fetch best-effort, then start from
    # origin/<base> if it resolves, else the local <base> (the no-remote case). The
    # PR base stays the plain `<base>` in open_pr — worktree-base and PR-base are decoupled.
    await _git(repo, "fetch", "origin", base)
    start = f"origin/{base}"
    if resume:
        # Best-effort: fetch the feature branch and start from it when it exists, so the
        # coder opens its own prior work instead of a clean base.
        if integrate:
            exists = await _fetch_feature(repo, branch)
        else:
            await _git(repo, "fetch", "origin", branch)
            rc, _out, _err = await _git(repo, "rev-parse", "--verify", "--quiet", f"origin/{branch}")
            exists = rc == 0
        if exists:
            start = f"origin/{branch}"
            log.info("[project_board] %s resuming existing branch %s for a fix round", fid, branch)
        else:
            log.info(
                "[project_board] %s asked to resume %s but no remote branch exists — building off %s",
                fid,
                branch,
                base,
            )
    rc_chk, _o, _e = await _git(repo, "rev-parse", "--verify", "--quiet", start)
    if rc_chk != 0:
        start = base
    # Right before the add, after the fetches: a leftover BRANCH of the same name (#475) —
    # a prior attempt's, whose tree is gone — is recreated, never terminal. Its commits
    # that exist nowhere else are saved to a `stranded/…` branch first, then `worktree add
    # -B` resets it onto the fresh start. The one branch never reset is one another live
    # worktree has checked out.
    holder = (await _checked_out_branches(repo)).get(branch, "")
    if holder:
        if os.path.realpath(holder) == os.path.realpath(path):
            raise WorktreeError(f"worktree {rel} ({branch}) is still checked out and could not be removed")
        raise BranchCheckedOutError(branch, holder)
    saved = await _save_branch(repo, branch, os.path.basename(os.path.normpath(path)), base)
    if saved:
        log.warning(
            "[project_board] leftover branch %s held commits that existed nowhere else — saved them to %s "
            "before recreating it (#475)",
            branch,
            saved,
        )
    # `-B`, not `-b`: `worktree add` creates the branch BEFORE it checks the path, so a
    # failed add leaves the branch behind — and with `-b` the retry below then failed on
    # that branch alone ("a branch named … already exists"), hiding the real error (#475).
    rc, _out, err = await _git(repo, "worktree", "add", rel, "-B", branch, start)
    if rc != 0:
        # A git error here (classically 'fatal: not a git repository' out of a corrupt
        # worktree admin dir, #225) — prune the stale references and retry the add ONCE.
        # A single retry, not a loop: if the tree still won't create, the loop blocks.
        log.warning(
            "[project_board] worktree add failed for %s (%s) — pruning stale worktrees and retrying once",
            rel,
            err.strip()[:200],
        )
        await prune_stale_worktrees(repo)
        rc, _out, err = await _git(repo, "worktree", "add", rel, "-B", branch, start)
        if rc != 0:
            # Don't leave the branch the failed add created for the next attempt to trip on
            # (#475): it was just made at `start`, so it holds nothing of its own — unless
            # something else has it checked out, or it somehow does, and then it stays.
            try:
                if not (await _checked_out_branches(repo)).get(branch) and not await _unique_commits(
                    repo, branch, base, head=False
                ):
                    await _git(repo, "branch", "-D", branch)
            except WorktreeError as exc:
                log.warning("[project_board] could not drop %s after the failed add: %s", branch, exc)
            raise WorktreeError(f"worktree add failed: {err.strip()[:300]}")
    abspath = os.path.abspath(path)
    # A fresh worktree is a bare checkout with NO node_modules, so an npm/pnpm pre-PR gate
    # (or the coder running the build) can't resolve deps. Symlink the main repo's
    # node_modules in (best-effort, no-op for non-node repos) rather than a slow/offline
    # per-worktree install.
    await asyncio.to_thread(link_node_modules, repo, abspath)
    if resume:
        # A fresh checkout is clean; this proves it before the coder runs (#854) — any path
        # the card cannot account for is saved to `stranded/…` and cleared, never shipped.
        await clear_foreign_changes(repo, abspath, branch, base)
    # Before anyone runs in the tree: the coder (card or execute task, #654) must never
    # update the project's base branch on the remote — every change reaches it by PR (#880).
    await install_base_push_guard(abspath, base)
    if integrate:
        await prepare_integration(abspath, branch, base)
    return abspath, branch


# ── #880: a board coder's tree refuses a push to the project's base branch ────────────
# An execute task whose spec said "commit on main, push main" did exactly that, straight
# past review. The board now installs, per tree, a `pre-push` hook that refuses any push
# whose destination is `refs/heads/<base>` (on any remote; an update or a delete alike).
#
# Per tree, not per repo: the hook dir is set with `git config --worktree core.hooksPath`
# (which needs `extensions.worktreeConfig`), so the operator's main checkout and other
# trees keep their own hooks. That override would also hide the repo's own hooks (husky's
# `core.hooksPath=.husky/_`, `.git/hooks`), so for every hook the repo HAS, the board's dir
# holds a shim that resolves the repo's hooks path at run time (every config scope but this
# worktree's) and execs the repo's hook. A hook the repo lacks gets no shim — git spawns
# nothing for it, as before. The set is re-synced after the tree's `setup_cmd` (a husky
# install lands then) and before the board's own commit (`sync_base_push_guard`).
#
# The board's own `-c core.hooksPath=/dev/null` saves are a command-line override for the
# board's commands only; the coder's pushes read the tree's config. `git push --no-verify`
# skips any pre-push hook — a deliberate bypass, not a casual one, and the PR review still
# sees the base move.
BASE_PUSH_GUARD_DIR = "board-hooks"

# Client-side hooks a coder's tree can fire, other than `pre-push` (the guard's own).
_SHIMMED_HOOKS = (
    "applypatch-msg",
    "pre-applypatch",
    "post-applypatch",
    "pre-commit",
    "pre-merge-commit",
    "prepare-commit-msg",
    "commit-msg",
    "post-commit",
    "pre-rebase",
    "post-checkout",
    "post-merge",
    "post-rewrite",
    "pre-auto-gc",
    "reference-transaction",
    "post-index-change",
    "sendemail-validate",
)

# Sourced by every shim: `$orig` is the hooks dir the repo would use without the board's
# per-worktree override — the last `core.hooksPath` from any scope but `worktree`, else
# `<common-dir>/hooks`. Empty when it resolves to the board's own dir (no self-recursion).
_ORIG_HOOKS_SH = """\
# board base-branch push guard (#880): the repo's own hooks dir, minus the board's override.
orig=$(git config --type=path --show-scope --get-all core.hooksPath 2>/dev/null \\
  | awk -F '\\t' '$1 != "worktree" { sub(/^[^\\t]*\\t/, ""); v = $0 } END { print v }')
if [ -z "$orig" ]; then
  orig="$(git rev-parse --git-common-dir 2>/dev/null)/hooks"
fi
case "$orig" in
  "$board_hooks"|"$board_hooks/") orig="" ;;
esac
"""


def _hook_shim(name: str, hooks_dir: str) -> str:
    return (
        "#!/bin/sh\n"
        f"# board base-branch push guard (#880): runs the repo's own `{name}` hook.\n"
        f"board_hooks={shlex.quote(hooks_dir)}\n"
        '. "$board_hooks/orig-hooks.sh"\n'
        f'if [ -n "$orig" ] && [ -x "$orig/{name}" ]; then exec "$orig/{name}" "$@"; fi\n'
        "exit 0\n"
    )


def _pre_push_guard(base: str, hooks_dir: str) -> str:
    return (
        "#!/bin/sh\n"
        "# board base-branch push guard (#880): a board coder never updates the base branch.\n"
        f"base={shlex.quote(base)}\n"
        f"board_hooks={shlex.quote(hooks_dir)}\n"
        "input=$(cat)\n"
        "refused=0\n"
        "while read -r _lref _lsha rref _rsha; do\n"
        '  if [ "$rref" = "refs/heads/$base" ]; then refused=1; fi\n'
        "done <<EOF\n"
        "$input\n"
        "EOF\n"
        'if [ "$refused" = 1 ]; then\n'
        "  {\n"
        "    echo \"board: refusing to push to the base branch '$base' (refs/heads/$base) on $1.\"\n"
        "    echo \"board: changes reach '$base' only through a pull request — push your feature branch\"\n"
        '    echo "board: and open a PR instead (the board publishes and opens it for a card)."\n'
        "  } >&2\n"
        "  exit 1\n"
        "fi\n"
        '. "$board_hooks/orig-hooks.sh"\n'
        'if [ -n "$orig" ] && [ -x "$orig/pre-push" ]; then\n'
        '  if [ -n "$input" ]; then printf \'%s\\n\' "$input" | "$orig/pre-push" "$@"; else "$orig/pre-push" "$@" </dev/null; fi\n'
        "  exit $?\n"
        "fi\n"
        "exit 0\n"
    )


def _write_hook(path: str, body: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, 0o755)


def _tree_gitdir(tree: str) -> str:
    """``tree``'s own git admin dir, read off disk (no ``git`` spawn): a linked worktree's
    ``.git`` FILE names it (``gitdir: …``); a main checkout's ``.git`` IS it. ``""`` when
    there is none."""
    dot = os.path.join(tree, ".git")
    if os.path.isdir(dot):
        return os.path.abspath(dot)
    try:
        with open(dot, encoding="utf-8") as fh:
            first = fh.readline().strip()
    except OSError:
        return ""
    if not first.startswith("gitdir:"):
        return ""
    gitdir = os.path.abspath(os.path.join(tree, first[len("gitdir:") :].strip()))
    return gitdir if os.path.isdir(gitdir) else ""


async def _repo_hooks_dir(tree: str, board_hooks: str) -> str:
    """The hooks dir ``tree`` uses without the board's per-worktree override — the Python
    twin of ``orig-hooks.sh`` (last non-``worktree`` ``core.hooksPath``, else
    ``<common-dir>/hooks``), resolved against the tree. ``""`` when it is the board's own."""
    rc, out, _err = await _git(tree, "config", "--type=path", "--show-scope", "--get-all", "core.hooksPath")
    value = ""
    if rc == 0:
        for line in out.splitlines():
            scope, _sep, val = line.partition("\t")
            if scope != "worktree":
                value = val
    if not value:
        rc, out, _err = await _git(tree, "rev-parse", "--git-common-dir")
        if rc != 0 or not out.strip():
            return ""
        value = os.path.join(out.strip(), "hooks")
    path = os.path.abspath(os.path.join(tree, value))
    return "" if path == os.path.abspath(board_hooks) else path


async def _sync_hook_shims(tree: str, hooks_dir: str) -> None:
    """One shim per hook the repo has now; a stale shim for a hook it no longer has goes."""
    orig = await _repo_hooks_dir(tree, hooks_dir)
    _write_hook(os.path.join(hooks_dir, "orig-hooks.sh"), _ORIG_HOOKS_SH)
    for name in _SHIMMED_HOOKS:
        shim = os.path.join(hooks_dir, name)
        if orig and os.access(os.path.join(orig, name), os.X_OK):
            _write_hook(shim, _hook_shim(name, hooks_dir))
        elif os.path.lexists(shim):
            os.remove(shim)


async def install_base_push_guard(tree: str, base: str) -> str | None:
    """Make ``tree`` (a board coder's worktree) refuse any ``git push`` that would update
    ``base`` on a remote (#880). Idempotent — a kept tree re-handed to a fix round is
    re-guarded, with the current ``base``. Returns the hooks dir, or ``None`` when the tree
    has no git admin dir on disk to hold one (nothing a coder could push from).

    A tree that IS a checkout but cannot be guarded raises ``WorktreeError``: handing a
    coder an unguarded tree is the failure this exists to prevent."""
    gitdir = _tree_gitdir(tree)
    if not gitdir:
        log.warning("[project_board] %s has no git dir on disk — no base-branch push guard installed", tree)
        return None
    hooks_dir = os.path.join(gitdir, BASE_PUSH_GUARD_DIR)
    try:
        os.makedirs(hooks_dir, exist_ok=True)
        await _sync_hook_shims(tree, hooks_dir)
        _write_hook(os.path.join(hooks_dir, "pre-push"), _pre_push_guard(base, hooks_dir))
    except OSError as exc:
        raise WorktreeError(f"could not install the base-branch push guard in {tree}: {exc}") from exc
    for args in (
        ("config", "extensions.worktreeConfig", "true"),
        ("config", "--worktree", "core.hooksPath", hooks_dir),
    ):
        rc, _o, err = await _git(tree, *args)
        if rc != 0:
            raise WorktreeError(
                f"could not install the base-branch push guard in {tree}: git {' '.join(args)}: {err.strip()[:300]}"
            )
    return hooks_dir


async def sync_base_push_guard(tree: str) -> None:
    """Re-sync a guarded tree's hook shims with the repo's hooks as they are NOW — after a
    ``setup_cmd`` that installed husky, before the board commits. A no-op on a tree the
    board never guarded; best-effort (a failure is logged — the guard itself, ``pre-push``,
    is untouched by it)."""
    gitdir = _tree_gitdir(tree)
    hooks_dir = os.path.join(gitdir, BASE_PUSH_GUARD_DIR) if gitdir else ""
    if not hooks_dir or not os.path.isfile(os.path.join(hooks_dir, "pre-push")):
        return
    try:
        await _sync_hook_shims(tree, hooks_dir)
    except (OSError, WorktreeError) as exc:
        log.warning("[project_board] %s: could not re-sync the repo's hooks behind the push guard: %s", tree, exc)


def link_node_modules(repo: str, worktree: str) -> int:
    """Symlink every ``node_modules`` dir in the main repo into the worktree at the same
    relative path (handles monorepos — root + each workspace package). The worktree shares
    the repo's installed deps, so npm/pnpm gates + builds resolve without a per-worktree
    install. Best-effort: a non-node repo (no node_modules) is a no-op; symlink failures are
    skipped. Build output (dist/, etc.) still lands in the worktree — only the deps are
    shared. Returns the number linked."""
    linked = 0
    try:
        for root, dirs, _files in os.walk(repo):
            if "node_modules" in dirs:
                rel = os.path.relpath(os.path.join(root, "node_modules"), repo)
                src = os.path.join(repo, rel)
                dst = os.path.join(worktree, rel)
                try:
                    if not os.path.lexists(dst):
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        os.symlink(src, dst)
                        linked += 1
                except OSError:
                    pass
            # Don't descend into node_modules / git internals / sibling worktrees.
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", ".worktrees")]
    except OSError:
        pass
    return linked


# ── a fresh worktree's own dependencies (a project's `setup_cmd`) ─────────────────────
# `link_node_modules` hands a new tree whatever the repo CHECKOUT last installed. That is
# cheap, and wrong when the checkout lags the base every worktree branches from (a board's
# checkout can sit weeks behind `origin/<base>`) — or has nothing installed at all, which
# left coders with no dependency source on disk: they searched `/` for it, and walking every
# app's data made macOS prompt the operator in the agent's name. A project that names a
# `setup_cmd` (`npm ci --prefer-offline`, `pnpm install --frozen-lockfile`, `uv sync`) gets
# its own install instead, from the worktree's own lockfile.
_SETUP_OUTPUT_CHARS = 600

# Promotion fallback only: fresh worktrees retain their existing opt-in setup policy.
DEFAULT_SETUP_CMD = """set -e
if [ -f uv.lock ]; then
    uv sync --frozen --quiet --python 3.12
    if [ -f requirements-dev.txt ]; then
        uv pip install --python .venv/bin/python -r requirements-dev.txt
    fi
elif [ -f requirements-dev.txt ]; then
    uv venv --python 3.12 .venv
    uv pip install --python .venv/bin/python -r requirements-dev.txt
fi
if [ -f pnpm-lock.yaml ]; then
    pnpm install --frozen-lockfile
elif [ -f package-lock.json ]; then
    npm ci --no-audit --no-fund --prefer-offline
fi"""


def _unlink_board_links(worktree: str) -> int:
    """Remove the ``node_modules`` SYMLINKS ``link_node_modules`` put in ``worktree``, so an
    install writes into this tree — never through the link into the checkout every other
    tree shares. Only links: a real directory is the tree's own and is left alone."""
    removed = 0
    for root, dirs, _files in os.walk(worktree):
        if "node_modules" in dirs:
            path = os.path.join(root, "node_modules")
            if os.path.islink(path):
                try:
                    os.unlink(path)
                    removed += 1
                except OSError:
                    pass
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git")]
    return removed


class EnvironmentPreparationError(WorktreeError):
    """A moved tree is not ready for validation; never a coder repair request."""


def _environment_marker(wt: str) -> str | None:
    # Per-worktree admin storage survives moves and is never staged.
    gitfile = os.path.join(wt, ".git")
    if not os.path.isfile(gitfile):
        return None
    with open(gitfile) as stream:
        target = stream.read().strip().removeprefix("gitdir: ")
    return os.path.join(os.path.abspath(os.path.join(wt, target)), "board-environment-pending")


def _stable_shared_dependencies(wt: str, rel: str) -> bool:
    """Absolute links outside the moved tree keep working without reinstallation."""
    path = os.path.join(wt, rel)
    return (
        os.path.basename(path) == "node_modules"
        and os.path.islink(path)
        and os.path.isabs(os.readlink(path))
        and os.path.isdir(path)
        and os.path.commonpath((os.path.realpath(wt), os.path.realpath(path))) != os.path.realpath(wt)
    )


# Files and directories only a package manager's install writes at the top of `node_modules`.
_NODE_MANAGER_ENTRIES = frozenset(
    {".modules.yaml", ".pnpm", ".package-lock.json", ".yarn-state.yml", ".yarn-integrity", ".bin"}
)
_stray_node_modules_logged: set[str] = set()


def _stray_node_modules(wt: str, rel: str) -> bool:
    """A real ``node_modules`` directory no package manager manages (#785): a tool's cache
    drop (``node_modules/.cache/…``) in a directory that is not a package root. No install
    put it there, so ``setup_cmd`` cannot be asked to recreate it. Stray means all of: a
    real directory (a link is path-dependent and still needs recovery), no package-manager
    state inside it, no ``package.json`` beside it, and nothing in it but hidden entries.
    Anything unreadable, empty or holding a package stays an environment."""
    path = os.path.join(wt, rel)
    if os.path.basename(path) != "node_modules" or os.path.islink(path) or not os.path.isdir(path):
        return False
    if os.path.lexists(os.path.join(os.path.dirname(path), "package.json")):
        return False
    try:
        entries = os.listdir(path)
    except OSError:
        return False
    if not entries or any(name in _NODE_MANAGER_ENTRIES or not name.startswith(".") for name in entries):
        return False
    key = os.path.abspath(path)
    if key not in _stray_node_modules_logged:
        _stray_node_modules_logged.add(key)
        log.info("[project_board] ignoring stray node_modules %s: no package manager manages it (#785)", key)
    return True


def _installed_environments(wt: str) -> list[str]:
    found = []
    for root, dirs, files in os.walk(wt, followlinks=False):
        if "pyvenv.cfg" in files:
            found.append(os.path.relpath(root, wt))
            dirs[:] = []
            continue
        if "node_modules" in dirs or "node_modules" in files:
            rel = os.path.relpath(os.path.join(root, "node_modules"), wt)
            if not _stable_shared_dependencies(wt, rel) and not _stray_node_modules(wt, rel):
                found.append(rel)
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")]
    return found


async def restore_worktree_environment(wt: str, cmd: str, *, env: dict | None, timeout: float) -> None:
    """Complete promotion using configured setup or the built-in lockfile default.

    Quarantine installed trees in git admin storage, never rewrite launchers.
    Failures/cancellation restore the originals and retain the pending marker.
    Feature files, commits and dependency locks remain in the working tree.
    """
    marker = _environment_marker(wt)
    if not marker or not os.path.exists(marker):
        return
    archives = []
    restored = False
    try:
        with open(marker) as stream:
            required = json.load(stream)["environments"]
        # Also accept pending markers written before shared links were excluded.
        required = [rel for rel in required if not _stable_shared_dependencies(wt, rel)]
        # Nor may a marker naming a stray cache directory block: no install recreates it (#785).
        required = [rel for rel in required if not _stray_node_modules(wt, rel)]
        installed = await asyncio.to_thread(_installed_environments, wt)
        if (installed or required) and not (cmd or "").strip():
            cmd = DEFAULT_SETUP_CMD
        for rel in installed:
            if rel == ".":
                raise EnvironmentPreparationError("the worktree root itself is a virtual environment")
            rc, tracked, err = await _git(wt, "ls-files", "--", rel)
            if rc or tracked.strip():
                raise EnvironmentPreparationError(f"cannot quarantine {rel}: tracked files or unreadable index {err}")
        # Check every guard before moving any environment out of the worktree.
        for rel in installed:
            path = os.path.join(wt, rel)
            archive = tempfile.mkdtemp(prefix="board-old-environment-", dir=os.path.dirname(marker))
            original = os.path.join(archive, os.path.basename(path))
            # Track copy completion separately from source removal: rmtree can
            # fail after deleting some files, making the archive the only full copy.
            try:
                os.rename(path, original)
            except OSError:
                # Keep shutil.move's copy fallback when rename is unavailable
                # (notably when git admin storage is on another filesystem).
                try:
                    if os.path.islink(path):
                        os.symlink(os.readlink(path), original)
                    elif os.path.isdir(path):
                        shutil.copytree(path, original, symlinks=True)
                    else:
                        shutil.copy2(path, original)
                except OSError:
                    # Copying has not touched the source, so discard only the
                    # incomplete archive and roll back any earlier environments.
                    shutil.rmtree(archive)
                    raise
                archives.append((path, archive))
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
                continue
            archives.append((path, archive))
        reason, output_tail = await _prepare_worktree(wt, cmd, env=env, timeout=timeout)
        missing = [rel for rel in required if not os.path.isdir(os.path.join(wt, rel))]
        if missing:
            setup_failed = bool(reason)
            reason = (reason + "; " if reason else "") + f"setup_cmd did not recreate environments: {missing}"
            if not setup_failed and output_tail:
                reason += f": {output_tail}"
        if reason:
            raise EnvironmentPreparationError(reason)
        restored = True
    except (OSError, ValueError, KeyError, WorktreeError) as exc:
        raise EnvironmentPreparationError(
            f"environment preparation failed for {wt}: {exc}; command: {cmd!r}. Feature work is preserved; "
            "repair setup_cmd and retry environment preparation before validation."
        ) from exc
    finally:
        # Synchronous rollback also runs during cancellation, after prepare_worktree
        # has killed/reaped setup. Never leave an old tree stranded by a failed install.
        for path, archive in reversed(archives):
            original = os.path.join(archive, os.path.basename(path))
            if not restored and os.path.lexists(original):
                if os.path.islink(path) or os.path.isfile(path):
                    os.unlink(path)
                elif os.path.exists(path):
                    shutil.rmtree(path)
                shutil.move(original, path)
            shutil.rmtree(archive)
    os.unlink(marker)


def missing_js_dependencies(worktree: str, cmd: str = "") -> str:
    """Diagnose only; fresh-tree installs remain opt-in. No tree (``None``/``""``) → ``""``."""
    if not worktree:
        return ""
    try:
        if (cmd or "").strip() or os.path.isdir(os.path.join(worktree, "node_modules")):
            return ""
        for lock, install in (
            ("pnpm-lock.yaml", "pnpm install --frozen-lockfile"),
            ("package-lock.json", "npm ci --no-audit --no-fund --prefer-offline"),
        ):
            if os.path.isfile(os.path.join(worktree, lock)):
                return f"{lock} exists but node_modules is missing; run `{install}` in {worktree}."
    except (OSError, TypeError, ValueError):  # a diagnostic must never raise into the build
        pass
    return ""


async def check_worktree_import(worktree: str, *, env: dict | None) -> str:
    """Probe one detected package with the tree's interpreter, bounded and best-effort."""
    package = ""
    try:
        root = os.path.realpath(worktree)
        interpreter = os.path.join(root, ".venv", "bin", "python")
        if not os.path.isfile(interpreter):
            return ""
        for base in (os.path.join(root, "src"), root):
            if not os.path.isdir(base):
                continue
            packages = sorted(
                name
                for name in os.listdir(base)
                if name.isidentifier()
                and name not in {"tests", "test", "docs"}
                and os.path.isfile(os.path.join(base, name, "__init__.py"))
            )
            if packages:
                package = packages[0]
                break
        if not package:
            return ""
        code = f"import importlib, json; print(json.dumps(importlib.import_module({package!r}).__file__))"
        proc = await spawn_shell(
            f"{shlex.quote(interpreter)} -c {shlex.quote(code)}",
            cwd=root,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await communicate_or_kill(proc, timeout=5)
        if proc.returncode:
            return f"Import check for `{package}` in {root} failed: {(err or b'').decode(errors='replace')[-600:]}"
        resolved = json.loads(out.decode().strip().splitlines()[-1])
        if not resolved or os.path.commonpath([root, os.path.realpath(resolved)]) != root:
            reason = f"`{package}` imports from {resolved}, not the worktree {root}"
            if base == os.path.join(root, "src"):
                reason += f"; run tests with `PYTHONPATH={shlex.quote(base)}`."
            return reason
    except Exception as exc:  # noqa: BLE001 — diagnostics must not stop a build
        return f"Import check for `{package}` in {worktree} could not complete: {exc}"
    return ""


def append_worktree_environment(prompt: str, block: str) -> str:
    """Enrich an early gate-only block once the dispatch tree is known."""
    heading = "\n## Worktree environment\n"
    if block and heading in prompt:
        return prompt.replace(heading, block, 1)
    return prompt + block


def coder_python_env(worktree: str, env: dict) -> dict:
    """Prefer project Python and this tree's sources; discovery is best-effort."""
    original = dict(env)
    try:
        root = os.path.abspath(worktree)
        venv = os.path.join(root, ".venv")
        if not os.path.isfile(os.path.join(venv, "bin", "python")):
            common = subprocess.run(
                ["git", "rev-parse", "--git-common-dir"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            ).stdout.strip()
            if not common:
                return original
            common = os.path.abspath(os.path.join(root, common))
            venv = os.path.join(os.path.dirname(common), ".venv")
            if not os.path.isfile(os.path.join(venv, "bin", "python")):
                return original
        source = root
        src = os.path.join(root, "src")
        if os.path.isdir(src):
            with os.scandir(src) as entries:
                if any(os.path.isfile(os.path.join(entry.path, "__init__.py")) for entry in entries):
                    source = src
        result = dict(original)
        result["VIRTUAL_ENV"] = venv
        for key, prefix in (("PATH", os.path.join(venv, "bin")), ("PYTHONPATH", source)):
            result[key] = prefix + (os.pathsep + original[key] if original.get(key) else "")
        return result
    except Exception:  # noqa: BLE001 — environment discovery must never block dispatch
        return original


def worktree_environment(worktree: str = "", *, setup_cmd: str = "", gate_cmd: str = "", reason: str = "") -> str:
    """Fresh environment facts plus the most recent setup result."""
    notes = []
    if worktree:
        python_env = coder_python_env(worktree, {})
        if python_env.get("VIRTUAL_ENV"):
            interpreter = os.path.join(python_env["VIRTUAL_ENV"], "bin", "python")
            notes.append(
                f"Interpreter: `{interpreter}`; `python`/`pytest` on PATH now use this project environment; run tests with `python -m pytest …`."
            )
        missing = missing_js_dependencies(worktree, setup_cmd)
        if missing:
            notes.append(missing)
    if gate_cmd:
        notes.append(f"Project test command (local_gate_cmd): `{gate_cmd}`.")
    if reason:
        notes.append(reason)
    return "\n## Worktree environment\n" + "\n".join(notes) + "\n" if notes else ""


async def prepare_worktree(worktree: str, cmd: str, *, env: dict | None, timeout: float) -> str:
    """Install a fresh or relocated worktree's dependencies with the project's ``setup_cmd``.

    Returns '' on success (or when there is no command), else a one-line reason. A failed
    or hung install never raises: the coder can still work, and its brief tells it to
    install what it needs. A CANCEL still propagates, after the tree is killed. The child
    contract is the gate's (#423): its own process group, no stdin, and the WHOLE tree
    killed and reaped on a timeout — the hung-install pile-up (#424) cannot recur here."""
    reason, _output_tail = await _prepare_worktree(worktree, cmd, env=env, timeout=timeout)
    if not reason and (cmd or "").strip():
        reason = await check_worktree_import(worktree, env=env)
    return reason


async def _prepare_worktree(worktree: str, cmd: str, *, env: dict | None, timeout: float) -> tuple[str, str]:
    """Return the setup failure reason and combined output tail, including on success."""
    cmd = (cmd or "").strip()
    if not cmd:
        return "", ""
    await asyncio.to_thread(_unlink_board_links, worktree)
    try:
        proc = await spawn_shell(
            cmd, cwd=worktree, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _err = await communicate_or_kill(proc, timeout=timeout)
    except asyncio.TimeoutError:
        return f"setup_cmd timed out after {timeout:g}s (its process tree was killed)", ""
    except OSError as exc:
        return f"setup_cmd could not start: {exc}", ""
    tail = (out or b"").decode(errors="replace").strip()[-_SETUP_OUTPUT_CHARS:]
    if proc.returncode:
        return f"setup_cmd exited {proc.returncode}" + (f": {tail}" if tail else ""), tail
    return "", tail


async def remove_worktree(repo: str, worktree: str, branch: str = "") -> bool:
    """Tear down the worktree (and its branch, once merged the branch is junk).

    Returns True if the worktree directory is gone after the call, False otherwise.
    Best-effort — teardown must not raise into the loop's success path.

    When ``git worktree remove`` fails because the git metadata is already gone
    (stderr contains "is not a working tree"), the directory may still be on disk.
    In that case: prune stale admin entries, then remove the directory via
    ``shutil.rmtree``, and return True only if the directory is now absent. The same for
    a removal of OUR OWN that hit its timeout after git took the ``.git`` link (#475). On
    either fallback the branch's unique commits are saved to ``stranded/…`` before
    ``branch -D`` — git never vouched for that tree.
    Any other failure reason (dirty tree, locked, permissions) returns False
    without touching the directory."""
    interrupted = False
    try:
        # A large tree takes a while to delete; killed at `_git`'s default 60s, git left
        # it half-removed — no `.git`, some files — which is how a husk is born (#475).
        rc, _out, err = await _git(repo, "worktree", "remove", "--force", worktree, timeout=300)
    except WorktreeError as exc:  # timed out — teardown must not raise into the loop
        rc, err, interrupted = 1, str(exc), True
    removed = rc == 0
    fallback = False
    if not removed:
        # "is not a working tree": git's metadata is gone. Or OUR OWN removal just hit its
        # timeout and git had already taken the `.git` link (#475) — finish what we started
        # rather than leave the next husk. A husk some EARLIER removal left is not ours to
        # delete here: `discard_worktree` / `_clear_for` save and move it aside. Any other
        # refusal (dirty, locked) leaves the directory alone.
        husk = interrupted and os.path.isdir(worktree) and not os.path.lexists(os.path.join(worktree, ".git"))
        if "is not a working tree" in err or husk:
            fallback = True
            await _git(repo, "worktree", "prune")
            try:
                shutil.rmtree(worktree)
            except OSError:
                pass
            removed = not os.path.exists(worktree)
        else:
            log.warning("[project_board] worktree remove %s failed: %s", worktree, err.strip()[:200])
    if branch:
        if fallback:
            # git never vouched for this tree, so nothing proved its branch's commits safe:
            # keep them on a `stranded/…` branch before the delete (#405, #475).
            try:
                await _save_branch(repo, branch, os.path.basename(os.path.normpath(worktree)))
            except WorktreeError as exc:
                log.warning("[project_board] kept branch %s: saving its commits failed (%s)", branch, exc)
                return removed
        await _git(repo, "branch", "-D", branch)
    return removed


async def _checked_out_branches(repo: str) -> dict[str, str]:
    """``{branch: worktree path}`` for every branch a worktree of ``repo`` has checked out
    (``git worktree list --porcelain``) — the main checkout included. A branch in here is
    in use and is never reset or deleted by the board (#475). Empty when git cannot say."""
    rc, out, _err = await _git(repo, "worktree", "list", "--porcelain")
    if rc != 0:
        return {}
    held: dict[str, str] = {}
    path = ""
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :]
        elif line.startswith("branch refs/heads/"):
            held[line[len("branch refs/heads/") :]] = path
        elif line == "detached":
            # Mid-rebase, the porcelain shows a detached HEAD, yet git still counts the
            # branch being rebased as in use there — and refuses to delete or reset it.
            rebasing = _rebasing_branch(path)
            if rebasing:
                held.setdefault(rebasing, path)
    return held


def _rebasing_branch(tree: str) -> str:
    """The branch a rebase in progress in the worktree at ``tree`` is rewriting, or ``""``."""
    gitdir = os.path.join(tree, ".git")
    if os.path.isfile(gitdir):
        try:
            with open(gitdir) as fh:
                gitdir = fh.read().split("gitdir:", 1)[1].strip()
        except (OSError, IndexError):
            return ""
        gitdir = gitdir if os.path.isabs(gitdir) else os.path.join(tree, gitdir)
    for state in ("rebase-merge", "rebase-apply"):
        try:
            with open(os.path.join(gitdir, state, "head-name")) as fh:
                name = fh.read().strip()
        except OSError:
            continue
        if name.startswith("refs/heads/"):
            return name[len("refs/heads/") :]
    return ""


async def reap_candidate_branches(repo: str, fid: str, *, base: str = "", test_rung: bool = True) -> list[str]:
    """Delete the leftover CANDIDATE branches (``feat/<fid>.g<n>`` / ``.c<n>`` / ``.test``…)
    of card ``fid`` that no worktree has checked out — the ones whose tree is already gone
    (#475). The tree-by-tree reap only finds a branch through its directory, so a candidate
    whose tree went first (a failed ``worktree add``, a removal interrupted half-way, a tree
    deleted by hand) kept its branch forever, and the next attempt at that index blocked the
    card on it. A branch holding commits that exist nowhere else is saved to a
    ``stranded/…`` branch first (#405); one that could not be saved is kept. A branch some
    worktree has checked out is live and never touched. ``test_rung=False`` leaves the
    test-rung diagnostic's own branches alone. Best-effort; returns the branches deleted."""
    rc, out, _err = await _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/feat/")
    if rc != 0:
        return []
    held = await _checked_out_branches(repo)
    deleted: list[str] = []
    for branch in out.split():
        wt_id = branch[len("feat/") :]
        if not wt_id.startswith(f"{fid}.") or parent_feature_id(wt_id) != fid or branch in held:
            continue
        if not test_rung and _is_test_rung(wt_id, fid):
            continue
        try:
            saved = await _save_branch(repo, branch, f"feat-{wt_id}", base)
        except WorktreeError as exc:
            log.warning("[project_board] kept leftover branch %s: saving its commits failed (%s)", branch, exc)
            continue
        if (await _git(repo, "branch", "-D", branch))[0] == 0:
            deleted.append(branch)
            if saved:
                log.warning("[project_board] leftover branch %s held work — saved it to %s (#475)", branch, saved)
        elif saved:
            # The branch stays (git refused the delete), so the copy is not needed: a
            # stranded/… branch must mean "this was taken off its branch", nothing else.
            await _git(repo, "update-ref", "-d", f"refs/heads/{saved}", f"refs/heads/{branch}")
    if deleted:
        log.info("[project_board] %s: deleted leftover candidate branch(es) %s", fid, ", ".join(deleted))
    return deleted


def _is_test_rung(wt_id: str, fid: str) -> bool:
    """Is ``feat-<wt_id>`` a test-rung tree (``<fid>.test`` / ``<fid>.test.g<n>``) — the
    operator-only diagnostic's, which owns and reaps its own and may be LIVE while the card
    builds? A card's own sweep must never take it (#405)."""
    return bool(re.search(r"\.test(?:\.|$)", wt_id[len(fid) :]))


def feature_tree_for_path(repo: str, worktrees_root: str, fid: str, path: str) -> str | None:
    """Containing feature tree, including missing trees, for a recorded location.

    Use the same canonical, slugged and candidate naming as the reap. Looking at
    the tree root (not the recorded file) distinguishes a removed tree from a kept
    candidate whose recorded output file is missing.
    """
    base = os.path.abspath(os.path.join(repo, worktrees_root))
    relative = os.path.relpath(os.path.abspath(path), base)
    name = relative.split(os.sep)[0]
    if (
        name == f"feat-{fid}"
        or name.startswith(f"feat-{fid}-")
        or (name.startswith(f"feat-{fid}.") and parent_feature_id(name[len("feat-") :]) == fid)
    ):
        return os.path.join(base, name)
    return None


def _feature_tree_names(base: str, fid: str, *, test_rung: bool = True) -> tuple[list[str], list[str]]:
    """The on-disk worktree dirs under ``base`` that feature ``fid`` owns BY SCAN, as
    ``(slugged canonical names, candidate names)``, sorted. The bare ``feat-<fid>`` is
    not scanned for — its name is computable, and ``reap_feature_worktree`` attempts it
    whether or not it exists.

    Slugged canonical: ``feat-<fid>-<slug>`` (#227), a hyphen tail. Candidate:
    ``feat-<fid>.<suffix>`` whose suffixes strip back to ``fid`` (the stacked
    ``.test.g2`` shape included; ``feat-<fid>x`` prefix-collisions and non-candidate dots
    like ``.gx`` excluded). A candidate uses a ``.`` separator, so neither scan can
    mistake one kind for the other. Branches mirror the names (``feat-`` → ``feat/``).
    ``test_rung=False`` leaves out the test-rung diagnostic's trees."""
    try:
        names = sorted(n for n in os.listdir(base) if os.path.isdir(os.path.join(base, n)))
    except OSError:
        return [], []
    slugged = [n for n in names if n.startswith(f"feat-{fid}-")]
    candidates = [
        n
        for n in names
        if n.startswith(f"feat-{fid}.")
        and parent_feature_id(n[len("feat-") :]) == fid
        and (test_rung or not _is_test_rung(n[len("feat-") :], fid))
    ]
    return slugged, candidates


# One lock per tree path (and event loop): the removal edges can reach the same tree at
# once — an operator cancel's route reaps it while the cancelled drive clears it — and a
# save must never run while another edge deletes the files it is reading (#405). Keyed by
# loop too: an uncontended asyncio.Lock never binds to one, a contended one does.
#
# Reentrant for the task holding it: an operator salvage holds its trees for its whole
# publish (#427), and the promotion it runs clears the same path under the same lock.
class _TreeLock:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._depth = 0

    async def acquire(self) -> None:
        me = asyncio.current_task()
        if self._owner is me and me is not None:
            self._depth += 1
            return
        await self._lock.acquire()
        self._owner, self._depth = me, 1

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


_TREE_LOCKS: dict[tuple[int, str], _TreeLock] = {}


@contextlib.asynccontextmanager
async def _tree_lock(path: str):
    lock = _TREE_LOCKS.setdefault((id(asyncio.get_running_loop()), os.path.abspath(path)), _TreeLock())
    await lock.acquire()
    try:
        yield
    finally:
        lock.release()


@contextlib.asynccontextmanager
async def hold_trees(*paths: str):
    """Hold the trees at ``paths`` against every edge that would save-and-remove them
    (the reap, a cancel, a fresh build's set-aside) until the block exits — for an
    operator salvage (#427), which works in a tree for minutes: a cancel that lands during
    its gate must wait for it rather than take the tree out from under it. Taken in a
    fixed order, so two holders can never deadlock."""
    async with contextlib.AsyncExitStack() as stack:
        for path in sorted({os.path.abspath(p) for p in paths}):
            await stack.enter_async_context(_tree_lock(path))
        yield


def _is_locked(path: str) -> bool:
    """Is the tree at ``path`` locked (``git worktree lock``)? That lock is the operator's
    say-so, and no fallback may delete such a tree."""
    try:
        with open(os.path.join(path, ".git")) as fh:
            gitdir = fh.read().split("gitdir:", 1)[1].strip()
    except (OSError, IndexError):
        return False
    gitdir = gitdir if os.path.isabs(gitdir) else os.path.join(path, gitdir)
    return os.path.exists(os.path.join(gitdir, "locked"))


def _delete_tree(path: str) -> None:
    """Delete a tree whose work is already safe, whatever git thinks of it: directories are
    made writable first (a read-only one stops both ``git worktree remove`` and
    ``rmtree``). ``os.walk`` never follows a link, so the ``node_modules`` link — the MAIN
    checkout's deps — is unlinked, never recursed into or chmodded."""
    for root, _dirs, _files in os.walk(path):
        try:
            os.chmod(root, stat.S_IRWXU)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


async def _remove_saved(repo: str, path: str, branch: str) -> tuple[bool, str]:
    """Remove a tree whose work is ALREADY saved: ``remove_worktree`` first; if git refuses
    (a read-only directory, a removal interrupted half-way) the directory is deleted outright
    and ``remove_worktree`` run again to prune its admin entry and drop its branch — the work
    is on its branch, so nothing is lost. Never a LOCKED tree. Returns ``(removed, why_not)``."""
    if await remove_worktree(repo, path, branch) or not os.path.exists(path):
        return True, ""
    if _is_locked(path):
        return False, "it is locked (git worktree lock); unlock it or remove it by hand"
    _delete_tree(path)
    await remove_worktree(repo, path, branch)
    if os.path.exists(path):
        return False, "the directory could not be deleted"
    return True, ""


async def _move_aside(repo: str, path: str) -> str:
    """Move a husk — a tree git can no longer read — out of the board's way, bytes intact,
    to ``<worktrees root>/.stranded/<dir>-<stamp>``, and prune its dangling admin entry.
    Returns the new path; raises ``OSError`` if the move fails."""
    dest_dir = os.path.join(os.path.dirname(os.path.abspath(path)), ".stranded")
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, f"{os.path.basename(os.path.normpath(path))}-{_stamp()}")
    os.rename(path, dest)
    await prune_stale_worktrees(repo)
    return dest


async def _save_branch(repo: str, branch: str, name: str, base: str = "") -> str:
    """Keep the commits ``branch`` holds that exist nowhere else — a husk's, or a branch
    whose tree was deleted by hand — on a ``stranded/<name>/…`` branch before anything runs
    ``branch -D`` on it. ``""`` when it holds none (or does not exist)."""
    if not branch or not await _unique_commits(repo, branch, base, head=False):
        return ""
    return await _create_stranded_ref(repo, name, f"refs/heads/{branch}")


async def _save(
    repo: str, path: str, branch: str, summary: str, why: str, base: str = ""
) -> PreservedTree | StrandedTree:
    """``preserve_worktree``, logged: the receipt on success. A husk git cannot read is
    moved aside instead — its bytes intact, its branch's commits saved — and the receipt
    says so (a husk must never block a card forever, nor be deleted unsaved). Any other
    failure returns the ``StrandedTree`` (reason included) that the caller must keep."""
    try:
        saved = await preserve_worktree(repo, path, branch, summary=summary)
    except _Husk as exc:
        name = os.path.basename(os.path.normpath(path))
        try:
            moved = await _move_aside(repo, path)
            ref = await _save_branch(repo, branch, name, base)
        except (OSError, WorktreeError) as err:
            return StrandedTree(os.path.abspath(path), branch, f"{summary} — {exc}, and moving it aside failed: {err}")
        log.warning(
            "[project_board] %s: git cannot read it (%s) — moved it aside to %s%s before %s it (#405)",
            path,
            exc,
            moved,
            f", its branch's commits saved on {ref}" if ref else "",
            why,
        )
        return PreservedTree(os.path.abspath(path), branch, ref, "", summary, "", moved_to=moved, removed=True)
    except WorktreeError as exc:
        return StrandedTree(os.path.abspath(path), branch, f"{summary} — saving it to a branch failed: {exc}")
    log.warning(
        "[project_board] %s held work that existed nowhere else (%s) — saved it to %s before %s it (#405)",
        path,
        summary,
        saved.ref,
        why,
    )
    return saved


def _is_husk_dir(path: str) -> bool:
    """A directory on a tree's path with no ``.git`` at all — a removal interrupted half-way
    (#475). ``unpublished_work`` answers "" for one (git would speak for the enclosing
    checkout), so every edge must catch it BEFORE asking."""
    return os.path.isdir(path) and not os.path.lexists(os.path.join(path, ".git"))


async def _clear_husk(repo: str, path: str, branch: str, base: str, why: str) -> PreservedTree | None:
    """Clear a no-``.git`` husk off its path without losing anything (#475): save the
    commits its branch holds that exist nowhere else to ``stranded/…``, then move the
    leftover files aside, bytes intact (an empty directory is simply removed). Moving it
    prunes its admin entry, so the branch is free to delete or recreate afterwards.

    Such a husk used to sit on its path forever: ``worktree remove`` refuses it, so every
    ``worktree add`` created the branch, died on "already exists", and its one retry
    reported only "a branch named … already exists" (bd-fgtf, blocked terminal 5 times).
    Returns the receipt, or ``None`` when there was nothing to keep (an empty directory
    and no unique commits). Raises ``WorktreeError`` when the save or the move fails — the
    husk is then kept."""
    ref = await _save_branch(repo, branch, os.path.basename(os.path.normpath(path)), base)
    moved = ""
    try:
        if os.listdir(path):
            moved = await _move_aside(repo, path)
        else:
            os.rmdir(path)
            await prune_stale_worktrees(repo)
    except OSError as exc:
        raise WorktreeError(f"{path} is a leftover directory with no .git, and clearing it failed: {exc}")
    log.warning(
        "[project_board] %s was a husk (no .git — a removal interrupted half-way); %s%s before %s it (#475)",
        path,
        f"moved it aside to {moved}" if moved else "it was empty and is removed",
        f", its branch's commits saved on {ref}" if ref else "",
        why,
    )
    if not (moved or ref):
        return None
    return PreservedTree(
        os.path.abspath(path), branch, ref, "", "a husk with no .git", "", moved_to=moved, removed=True
    )


async def discard_worktree(
    repo: str, path: str, branch: str = "", *, base: str = "", why: str = "removing"
) -> tuple[bool, PreservedTree | StrandedTree | None]:
    """Remove the tree at ``path`` — after saving any work in it that exists nowhere else
    (#405). The one save-then-remove every edge that ends a tree goes through: the reap,
    a fresh build's set-aside, a drive's terminal block or cancel, shutdown.

    Returns ``(removed, record)``: ``record`` is ``None`` for a clean tree (removed exactly
    as ``remove_worktree`` always did), a ``PreservedTree`` for one whose work was saved
    (``removed`` false, with ``why``, if the tree still would not come off its path), or a
    ``StrandedTree`` for one whose work could NOT be saved — kept, exactly as it is.

    Serialized per path (``_tree_lock``) and re-checked inside the lock: two edges racing to
    the same tree get one save, one removal, and a no-op."""
    async with _tree_lock(path):
        if _is_husk_dir(path):
            # Before `unpublished_work`, which would call it clean (#475).
            try:
                record = await _clear_husk(repo, path, branch, base, why)
            except WorktreeError as exc:
                return False, StrandedTree(os.path.abspath(path), branch, f"a husk with no .git — {exc}")
            await remove_worktree(repo, path, branch)  # path is free: prune + drop the (saved) branch
            return True, record
        stranded = await unpublished_work(path, branch=branch, base=base)
        if not stranded:
            return bool(await remove_worktree(repo, path, branch)), None
        record = await _save(repo, path, branch, stranded, why, base)
        if isinstance(record, StrandedTree):
            return False, record  # not saved: kept exactly as it is
        if record.moved_to:
            return True, record  # a husk, moved aside: its path is already free
        removed, why_not = await _remove_saved(repo, path, branch)
        return removed, dataclasses.replace(record, removed=removed, why=why_not)


class StrandedResumeError(WorktreeError):
    """A recorded ``stranded/…`` branch cannot be resumed from — it is gone, moved,
    unreadable or no longer shares history with the card's base. The message is the reason
    the caller logs before it rebuilds fresh; nothing was changed on disk."""


async def _stranded_save_parent(repo: str, commit: str) -> str:
    """The commit a save commit was made ON — the tree's HEAD when it was saved — or ``""``
    when ``commit`` is not one ``preserve_worktree`` wrote (a tree whose only unique work
    was commits is saved at its own HEAD, with no commit of the board's on top)."""
    rc, out, _err = await _git(repo, "log", "-1", "--format=%an%n%s", commit)
    author, _sep, subject = out.strip().partition("\n")
    if rc != 0 or author != _STRANDED_AUTHOR or not subject.startswith(_STRANDED_SUBJECT):
        return ""
    rc, parent, _err = await _git(repo, "rev-parse", "--verify", "--quiet", f"{commit}^1^{{commit}}")
    return parent.strip() if rc == 0 else ""


async def resume_stranded_worktree(
    repo: str, base: str, fid: str, root: str = ".worktrees", title: str = "", *, ref: str, sha: str
) -> tuple[str, str]:
    """Recreate the card's canonical worktree holding the work a shutdown saved on the
    ``stranded/…`` branch ``ref`` (tip ``sha``), so a coder can continue it instead of
    rebuilding. Returns ``(path, branch)``.

    The tree comes back as it was when it was saved: the branch on the commit the dead
    coder's tree had checked out, and the saved changes UNCOMMITTED in the working files —
    the board's own save commit never enters the card's history. Nothing here publishes
    anything; the drive that picks the tree up still runs every gate.

    Raises ``StrandedResumeError`` — before touching the disk — when the branch is missing
    or unreadable, no longer points at ``sha``, or shares no history with the card's base
    branch (the base was rewritten under it: resuming would carry a foreign history into
    the card's PR). A failure after the tree was created removes it again."""
    if not ref or not sha:
        raise StrandedResumeError("no stranded branch is recorded with the commit")
    rc, tip, err = await _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{ref}^{{commit}}")
    if rc != 0 or not tip.strip():
        raise StrandedResumeError(f"{ref} is missing or unreadable{(': ' + err.strip()[:120]) if err.strip() else ''}")
    if tip.strip() != sha:
        raise StrandedResumeError(f"{ref} moved ({tip.strip()[:12]} ≠ recorded {sha[:12]})")
    await _git(repo, "fetch", "origin", base)  # best-effort, as `create_worktree` does
    base_ref = ""
    for candidate in (f"origin/{base}", base):
        if (await _git(repo, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"))[0] == 0:
            base_ref = candidate
            break
    if not base_ref:
        raise StrandedResumeError(f"base branch {base} is unreadable")
    rc, fork, _err = await _git(repo, "merge-base", sha, base_ref)
    if rc != 0 or not fork.strip():
        raise StrandedResumeError(f"{ref} has diverged: it shares no history with {base_ref}")
    head = await _stranded_save_parent(repo, sha) or sha
    path, branch = await create_worktree(repo, base, fid, root, title=title)
    try:
        # The branch onto the saved state, then — for a save commit — back onto its parent
        # with the index: the saved changes stay in the files, uncommitted, as they were.
        for args in (("reset", "--hard", "--quiet", sha), *((("reset", "--quiet", head),) if head != sha else ())):
            rc, out, err = await _git(path, *args)
            if rc != 0:
                raise StrandedResumeError(f"restoring {ref}: git {args[0]} failed: {(err or out).strip()[:200]}")
    except WorktreeError as exc:
        await remove_worktree(repo, path, branch)  # nothing unique in it: the work is still on `ref`
        if isinstance(exc, StrandedResumeError):
            raise
        raise StrandedResumeError(f"restoring {ref}: {exc}") from exc
    return path, branch


async def stranded_resume_tree(repo: str, root: str, fid: str, title: str, sha: str) -> tuple[str, str] | None:
    """The card's canonical worktree, as ``(path, branch)``, when it is the one
    ``resume_stranded_worktree`` recreated from the commit ``sha`` — on the card's branch,
    at that commit or (a save commit) its parent. ``None`` for anything else: no tree, another
    branch, another commit, or a tree git cannot read. Never raises — any doubt is a fresh
    build, which saves whatever the tree holds first."""
    if not sha:
        return None
    branch = branch_name(fid, title)
    path = os.path.abspath(os.path.join(repo, root, worktree_dir(fid, title)))
    if not os.path.lexists(os.path.join(path, ".git")):
        return None
    try:
        rc, current, _err = await _git(path, "branch", "--show-current")
        if rc != 0 or current.strip() != branch:
            return None
        rc, head, _err = await _git(path, "rev-parse", "--verify", "HEAD")
        if rc != 0 or head.strip() not in {sha, await _stranded_save_parent(path, sha) or sha}:
            return None
    except WorktreeError:
        return None
    return path, branch


async def _clear_for(repo: str, path: str, branch: str, base: str, why: str) -> None:
    """Before ``create_worktree`` / ``promote_worktree`` force-clear the tree at ``path``:
    save whatever it holds that exists nowhere else, and take the tree off its path (#405).
    A branch whose tree is already gone gets its unique commits saved before the caller's
    ``branch -D``. Raises ``StrandedWorkError`` — the tree left as it is — when there was
    work that could not be saved, or a saved tree that would not come off its path."""
    async with _tree_lock(path):
        name = os.path.basename(os.path.normpath(path))
        if not os.path.exists(path):
            # A branch some other worktree holds is not deleted by the caller (git refuses),
            # so it needs no copy (#475).
            if branch and branch not in await _checked_out_branches(repo):
                await _save_branch(repo, branch, name, base)
            return
        if _is_husk_dir(path):
            await _clear_husk(repo, path, branch, base, why)
            return
        stranded = await unpublished_work(path, branch=branch, base=base)
        if not stranded:
            return
        record = await _save(repo, path, branch, stranded, why, base)
        if isinstance(record, StrandedTree):
            raise StrandedWorkError(repo, [record])
        if record.moved_to:
            return
        removed, why_not = await _remove_saved(repo, path, branch)
        if not removed:
            raise StrandedWorkError(
                repo,
                [StrandedTree(record.path, branch, f"its work is safe on {record.ref}, but the tree {why_not}")],
            )


async def _reap_saving(repo: str, path: str, branch: str, kept: list[StrandedTree]) -> bool:
    """``discard_worktree`` for the by-id reap: a tree that could not be saved — or was saved
    but would not come off its path — is recorded in ``kept`` and reported not-removed."""
    removed, record = await discard_worktree(repo, path, branch, why="reaping")
    if isinstance(record, StrandedTree):
        kept.append(record)
    elif record is not None and not record.removed:
        kept.append(StrandedTree(record.path, branch, f"its work is safe on {record.ref}, but the tree {record.why}"))
    return removed


# (path, summary) pairs already reported by ``_warn_kept`` in this process. The health
# sweep re-offers a kept tree every pass; the operator needs to hear about it once, and
# again only if what is in it changes.
_KEPT_WARNED: set[tuple[str, str]] = set()


def _warn_kept(fid: str, kept: list[StrandedTree]) -> None:
    for t in kept:
        if (t.path, t.summary) in _KEPT_WARNED:
            log.debug("[project_board] %s: still keeping %s", fid, t.path)
            continue
        _KEPT_WARNED.add((t.path, t.summary))
        log.warning(
            "[project_board] %s: KEPT %s (%s) — it holds work that exists nowhere else and could not be "
            "cleared safely: %s. The board will not reap it; recover or discard it by hand (#405)",
            fid,
            t.path,
            t.branch,
            t.summary,
        )


async def reap_feature_worktree(repo: str, worktrees_root: str, fid: str) -> bool:
    """Remove the worktree(s) + branch(es) a feature owns, by its id — the one place
    that knows the ``feat-<id>`` / ``feat/<id>`` naming. Shared by the merge webhook,
    the merge poll (both reap once a feature reaches ``done``), the cancel path, and the
    health sweep.

    Reaps the canonical ``feat-<id>`` tree first, then sweeps any leftover CANDIDATE
    trees (``feat-<id>.g<n>`` / ``.c<n>`` / ``.test``…, the ``_CANDIDATE_SUFFIX_RE``
    shapes): a feature cancelled mid-first-generation has no canonical worktree yet —
    only candidates — and a canonical-only reap would silently no-op, stranding the
    tree + branch on disk (#175). Each candidate's branch follows the same
    ``feat/<id>.<suffix>`` naming it was created with. Best-effort throughout (an
    already-gone candidate is simply skipped). Returns True if the canonical
    directory is gone after the call.

    The canonical tree may carry a human ``-<slug>`` tail (#227) — ``feat-<id>-<slug>``,
    whose slug isn't recomputable from ``fid`` alone here. The bare ``feat-<id>`` name is
    always ATTEMPTED (an idempotent no-op when only candidates or a slugged tree exist),
    then any on-disk ``feat-<id>-*`` slugged variant is discovered by scan and removed
    with its matching ``feat/<id>-<slug>`` branch.

    Every caller is cleaning up after a run that is already over, and a coder that died
    before promotion leaves its only copy of the work exactly here — so every tree goes
    through ``discard_worktree``: work that exists nowhere else is saved first, and a tree
    whose work could not be saved is KEPT, logged by path once, never destroyed (#405). A
    drive discarding the trees it just built itself — rejected candidates — removes them by
    path with ``remove_worktree``, never through here."""
    base = os.path.join(repo, worktrees_root)
    canonical = os.path.join(base, f"feat-{fid}")
    kept: list[StrandedTree] = []
    had_canonical = os.path.isdir(canonical)
    removed = await _reap_saving(repo, canonical, f"feat/{fid}", kept)
    cleaned: list[str] = [f"feat-{fid}"] if (removed and had_canonical) else []
    slugged, candidates = _feature_tree_names(base, fid)
    for name in slugged:
        if await _reap_saving(repo, os.path.join(base, name), "feat/" + name[len("feat-") :], kept):
            cleaned.append(name)
        else:
            removed = False
    reaped: list[str] = []
    for name in candidates:
        if await _reap_saving(repo, os.path.join(base, name), "feat/" + name[len("feat-") :], kept):
            reaped.append(name)
    if cleaned or reaped:
        log.info("[project_board] reaped worktrees for %s: %s", fid, ", ".join(cleaned + reaped))
    if kept:
        _warn_kept(fid, kept)
    # …and the candidate branches whose trees were already gone, which no scan above can
    # find (#475). A kept tree's branch is still checked out there, so it stays.
    try:
        await reap_candidate_branches(repo, fid)
    except WorktreeError as exc:
        log.warning("[project_board] %s: sweeping leftover candidate branches failed: %s", fid, exc)
    return removed


async def own_worktree(repo: str, path: str) -> bool:
    """Is ``path`` a worktree of ``repo`` in its own right — the root of a checkout that
    ``repo`` has registered? Every git command run IN a tree must first prove this: a leftover
    directory with no ``.git`` of its own sits inside the main checkout, so git quietly
    answers for THAT — an operator salvage (#427) once read the main checkout's commits as
    the tree's "changes" and committed the card's title onto the operator's own branch."""
    if not os.path.exists(os.path.join(path, ".git")):
        return False
    rc, top, _err = await _git(path, "rev-parse", "--show-toplevel")
    if rc != 0 or os.path.realpath(top.strip()) != os.path.realpath(path):
        return False
    rc, out, _err = await _git(repo, "worktree", "list", "--porcelain")
    return rc == 0 and any(
        line.startswith("worktree ") and os.path.realpath(line[len("worktree ") :]) == os.path.realpath(path)
        for line in out.splitlines()
    )


async def commits_ahead(path: str, base: str) -> int:
    """How many commits the tree at ``path`` has that ``origin/<base>`` does not — the
    local ``<base>`` when there is no remote ref — i.e. what a PR from it would carry
    besides uncommitted work. 0 when neither ref resolves (nothing to measure against), and
    0 for a directory that is not a checkout of its own: git would count the ENCLOSING
    repo's commits instead (see ``own_worktree``)."""
    if not os.path.exists(os.path.join(path, ".git")):
        return 0
    rc, top, _err = await _git(path, "rev-parse", "--show-toplevel")
    if rc != 0 or os.path.realpath(top.strip()) != os.path.realpath(path):
        return 0
    for ref in (f"origin/{base}", base):
        rc, out, _err = await _git(path, "rev-list", "--count", f"{ref}..HEAD")
        if rc == 0:
            return int(out.strip()) if out.strip().isdigit() else 0
    return 0


def feature_worktrees(repo: str, worktrees_root: str, fid: str) -> list[tuple[str, str]]:
    """``(path, branch)`` for every worktree the CARD ``fid`` owns on disk — its canonical
    ``feat-<id>[-<slug>]`` first, then every candidate ``feat-<id>.<suffix>`` — by the
    naming ``reap_feature_worktree`` sweeps, minus the test-rung diagnostic's trees (it
    owns and reaps its own). A directory listing; no git."""
    base = os.path.join(repo, worktrees_root)
    slugged, candidates = _feature_tree_names(base, fid, test_rung=False)
    bare = [f"feat-{fid}"] if os.path.isdir(os.path.join(base, f"feat-{fid}")) else []
    return [
        (os.path.abspath(os.path.join(base, n)), "feat/" + n[len("feat-") :]) for n in [*bare, *slugged, *candidates]
    ]


async def stranded_worktrees(repo: str, worktrees_root: str, fid: str, *, base: str = "") -> list[StrandedTree]:
    """Every tree the card ``fid`` owns (``feature_worktrees``) that holds work existing
    nowhere else (#405). Empty when removing them loses nothing."""
    trees: list[StrandedTree] = []
    for path, branch in feature_worktrees(repo, worktrees_root, fid):
        stranded = await unpublished_work(path, branch=branch, base=base)
        if stranded:
            trees.append(StrandedTree(path, branch, stranded))
    return trees


async def set_aside_stranded_worktrees(
    repo: str, worktrees_root: str, fid: str, *, base: str = ""
) -> tuple[list[PreservedTree], list[StrandedTree]]:
    """Clear the ground for a fresh build of ``fid`` without losing a line (#405): every
    stranded tree the card owns goes through ``discard_worktree`` — saved, then removed.
    Returns ``(saved, blocking)``: every save's receipt (``removed`` true or not), and the
    trees the build cannot get past — work that could not be saved, or saved work whose
    tree would not come off its path — each left exactly where it is.

    Every tree, not just the one this build will reuse: a stale ``.g2`` would otherwise
    surface mid-ladder, after the greedy rung was already spent. Removing each saved tree
    here, rather than leaving it to the next ``create_worktree``, keeps a tree this build
    never recreates from being saved a second time by a later reap."""
    saved: list[PreservedTree] = []
    blocking: list[StrandedTree] = []
    for tree in await stranded_worktrees(repo, worktrees_root, fid, base=base):
        _removed, record = await discard_worktree(repo, tree.path, tree.branch, base=base, why="rebuilding over")
        if isinstance(record, StrandedTree):
            blocking.append(record)
        elif record is not None:
            saved.append(record)
            if not record.removed:
                blocking.append(
                    StrandedTree(
                        record.path, tree.branch, f"its work is safe on {record.ref}, but the tree {record.why}"
                    )
                )
    return saved, blocking


def _relocate_venv(path: str, old_path: str) -> None:
    """Repair paths owned by a moved venv, without touching shared symlink targets."""
    venv = os.path.join(path, ".venv")
    if os.path.islink(venv):
        return
    bindir = os.path.join(venv, "bin")
    if not os.path.isdir(bindir) or os.path.islink(bindir):
        return
    old = os.path.join(os.path.abspath(old_path), ".venv").encode()
    new = os.path.join(os.path.abspath(path), ".venv").encode()
    for name in os.listdir(bindir):
        filename = os.path.join(bindir, name)
        if os.path.islink(filename) or not os.path.isfile(filename):
            continue
        with open(filename, "rb") as stream:
            data = stream.read()
        # Console launchers (including distlib's shell wrapper) and activation
        # scripts embed absolute paths; binaries and unrelated files stay intact.
        if b"\0" not in data and old in data:
            with open(filename, "wb") as stream:
                stream.write(data.replace(old, new))


async def promote_worktree(
    repo: str, src_wt: str, src_branch: str, fid: str, root: str = ".worktrees", title: str = ""
) -> tuple[str, str]:
    """Promote a Max-Mode candidate worktree to the canonical ``feat-<id>[-<slug>]`` /
    ``feat/<id>[-<slug>]`` name (#21, #227). The N candidates build in throwaway
    ``feat-<id>.c<k>`` worktrees; the winner has to take over the canonical name so the
    rest of the lifecycle — the CI-fail bounce, crash recovery
    (``pr_url_for_branch(branch_name(<id>, title))``), and reaping
    (``reap_feature_worktree(<id>)``) — all of which key off the canonical names — works
    unchanged. ``title`` (#227) picks the same ``-<slug>`` tail ``create_worktree`` /
    ``branch_name`` would, so the promoted canonical matches what the loop recomputes.

    Moves the worktree dir and renames its branch IN PLACE, so the coder's still-
    uncommitted changes ride along (verified: ``git worktree move`` + ``branch -m``
    preserve the dirty tree). Idempotently clears a stale canonical worktree/branch
    first so ``move`` has a free destination — after saving any work that canonical tree
    holds to a ``stranded/…`` branch, or raising ``StrandedWorkError`` before anything
    moves if that fails (#405). A winner already at the canonical path is a no-op; pending environment
    preparation still requires restore_worktree_environment before validation.
    Returns (canonical_path, canonical_branch)."""
    canon_branch = branch_name(fid, title)
    canon_rel = os.path.join(root, worktree_dir(fid, title))
    canon_path = os.path.join(repo, canon_rel)
    if os.path.abspath(src_wt) == os.path.abspath(canon_path):
        marker = _environment_marker(src_wt)
        if marker and os.path.exists(marker):
            # A crash can land between move and branch rename. Finish that half too.
            rc, current, err = await _git(src_wt, "branch", "--show-current")
            if rc:
                raise WorktreeError(f"promoted branch read failed: {err.strip()[:200]}")
            if current.strip() != canon_branch:
                rc, _o, err = await _git(src_wt, "branch", "-m", canon_branch)
                if rc:
                    raise WorktreeError(f"branch rename failed: {err.strip()[:200]}")
        return os.path.abspath(canon_path), canon_branch
    # A canonical tree an earlier drive left mid-build is the same stranded work a dead
    # candidate is (#405): save it before the forced clear — and before the winner moves.
    await _clear_for(repo, canon_path, canon_branch, "", "replacing")
    # Free the destination: drop any stale canonical worktree/branch leftover.
    await _git(repo, "worktree", "remove", "--force", canon_rel)
    await _git(repo, "branch", "-D", canon_branch)
    # Persist before moving: cancellation cannot certify a relocated environment.
    marker = _environment_marker(src_wt)
    if marker and not os.path.exists(marker):
        with open(marker, "w") as stream:
            json.dump({"source": os.path.abspath(src_wt), "environments": _installed_environments(src_wt)}, stream)
    rc, _o, err = await _git(repo, "worktree", "move", os.path.abspath(src_wt), os.path.abspath(canon_path))
    if rc != 0:
        raise WorktreeError(f"worktree move failed: {err.strip()[:200]}")
    rc, _o, err = await _git(canon_path, "branch", "-m", src_branch, canon_branch)
    if rc != 0:
        raise WorktreeError(f"branch rename failed: {err.strip()[:200]}")
    await asyncio.to_thread(_relocate_venv, canon_path, src_wt)
    return os.path.abspath(canon_path), canon_branch


# Candidate-worktree id suffixes: `.g<n>` (coder.solve candidates), `.c<n>` (Max-Mode
# candidates), `.test` (the operator-only test-rung diagnostic — whose own candidates
# stack as `.test.g<n>`). A real feature id never contains a dot, so stripping these is
# unambiguous.
_CANDIDATE_SUFFIX_RE = re.compile(r"\.(?:g\d+|c\d+|test)$")


def parent_feature_id(wt_id: str) -> str:
    """The feature id that OWNS a `feat-<wt_id>` worktree — `wt_id` itself for a
    canonical worktree, the `.gN`/`.cN`/`.test` suffixes stripped (repeatedly, for the
    stacked `bd-1.test.g2` shape) for a candidate one. The health sweep resolves board
    state through this so a leftover candidate worktree is reaped by its PARENT
    feature's state instead of warning every sweep on a non-feature id (#91)."""
    out = wt_id
    while True:
        stripped = _CANDIDATE_SUFFIX_RE.sub("", out)
        if stripped == out:
            return out
        out = stripped


# The feature id at the FRONT of a `feat-<id>[-<slug>]` worktree dir (#227): a bead id
# `<prefix>-<hash>` plus any `.<sub>`/`.g<n>`/`.c<n>`/`.test` dot-segments (sub-feature +
# candidate suffixes), stopping at the human slug's leading `-`. ANY prefix, not only `bd-`
# (#461): a board's prefix is whatever its beads store was initialised with (`ds-` on the
# designSystem board), and a `bd-`-only pattern left every other board's slugged dir
# unparsed. The id then read as the whole `ds-vvi-<slug>` remainder, the store had no such
# card, and the health sweep reaped the tree as an orphan every pass — live drives
# included. The prefix is one `[A-Za-z0-9_]` run (beads' shape), the hash never holds a
# bare `-`, and the slug never holds a `.`, so the boundary is unambiguous for that shape.
# A prefix that itself contains a `-` is NOT recoverable from the name alone; the sweep
# treats such a dir as unknown and keeps it (see `wt_id_is_exact`).
# `parent_feature_id` then strips the candidate suffixes off what this keeps.
_FID_PREFIX_RE = re.compile(r"^([A-Za-z0-9_]+-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*)")


def _wt_id_from_dirname(name: str) -> str:
    """The slug-free worktree id (``<fid>`` or ``<fid>.<candidate-suffix>``) from a
    ``feat-<id>[-<slug>]`` dir name (#227) — the fid is the machine key at the front, the
    ``-<slug>`` a human suffix that recovery/parsing must ignore. Any ``<prefix>-<hash>``
    bead id (#461). Falls back to the whole post-``feat-`` remainder for an id of no such
    shape, preserving the pre-slug behavior."""
    tail = name[len("feat-") :]
    m = _FID_PREFIX_RE.match(tail)
    return m.group(1) if m else tail


def wt_id_is_exact(repo: str, worktrees_root: str, wt_id: str) -> bool:
    """Is there a worktree dir named exactly ``feat-<wt_id>`` — no slug tail stripped to
    get the id? Only then does "the store has no card ``<parent id>``" prove the tree is an
    orphan. A SLUGGED dir's id was parsed out of its name, and a parse that went wrong (a
    prefix shape the pattern cannot split, #461) reads a live card as a missing one: the
    sweep keeps such a tree instead of reaping on a guess."""
    return os.path.isdir(os.path.join(repo, worktrees_root, f"feat-{wt_id}"))


def list_feature_worktrees(repo: str, worktrees_root: str) -> list[str]:
    """The feature ids that currently have a ``feat-<id>[-<slug>]`` worktree dir under
    ``<repo>/<worktrees_root>`` — for the health sweep's orphan check. The human slug tail
    (#227) is stripped back to the machine ``<id>`` so the sweep resolves board state by
    fid, not by the slugged dir name. Sync (a quick dir listing); returns ``[]`` if the
    dir is absent."""
    base = os.path.join(repo, worktrees_root)
    try:
        names = os.listdir(base)
    except OSError:
        return []
    return [_wt_id_from_dirname(n) for n in names if n.startswith("feat-") and os.path.isdir(os.path.join(base, n))]


def tree_exists(path: str) -> bool:
    """Is the worktree at ``path`` still on disk? The drive asks before it re-dispatches a
    coder into a KEPT tree (#461). A seam, not a bare ``os.path.isdir``, so the mocked drive
    tier (which builds no trees) can say its fake paths exist."""
    return os.path.isdir(path)


# ── who is still working in a tree (#461) ─────────────────────────────────────────────
# The health sweep's last check before it reaps: a process whose cwd is inside the tree —
# the coder's ACP session, a gate, the operator's own shell — means the tree is in use,
# whatever the board's bookkeeping says. Linux reads /proc; elsewhere one `lsof` call per
# sweep lists every process's cwd. Unanswerable (no /proc, no lsof, a timeout) reads as
# "no evidence", never as "in use": the live-drive registry is the primary guard, this is
# its backstop, and a probe that cannot run must not pin every tree forever.
_CWD_PROBE_TIMEOUT_S = 10.0


def _proc_cwds() -> dict[int, str] | None:
    """``{pid: cwd}`` from ``/proc`` (Linux), or None where there is no ``/proc``."""
    if not os.path.isdir("/proc/self"):
        return None
    out: dict[int, str] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            out[int(name)] = os.readlink(f"/proc/{name}/cwd")
        except OSError:  # gone, or not ours to read
            continue
    return out


async def _lsof_cwds() -> dict[int, str] | None:
    """``{pid: cwd}`` from ``lsof -d cwd -Fpn`` (macOS, BSD), or None when it can't answer."""
    exe = shutil.which("lsof")
    if not exe:
        return None
    try:
        proc = await spawn_exec(
            exe,
            "-w",
            "-n",
            "-P",
            "-d",
            "cwd",
            "-F",
            "pn",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await communicate_or_kill(proc, timeout=_CWD_PROBE_TIMEOUT_S)
    except (OSError, asyncio.TimeoutError):
        return None
    cwds: dict[int, str] = {}
    pid = None
    for line in (out or b"").decode("utf-8", "replace").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            cwds[pid] = line[1:]
    return cwds


async def processes_in_trees(paths: Iterable[str]) -> dict[str, list[int]]:
    """For each tree in ``paths``, the pids (other than this process) whose cwd is the tree
    or inside it. Trees nobody is in are left out. Empty when the probe can't answer."""
    trees = {p: os.path.realpath(p) for p in paths}
    if not trees:
        return {}
    cwds = await asyncio.to_thread(_proc_cwds)
    if cwds is None:
        cwds = await _lsof_cwds()
    if not cwds:
        return {}
    me = os.getpid()
    found: dict[str, list[int]] = {}
    for pid, cwd in cwds.items():
        if pid == me or not cwd:
            continue
        real = os.path.realpath(cwd)
        for path, tree in trees.items():
            if real == tree or real.startswith(tree + os.sep):
                found.setdefault(path, []).append(pid)
    return found


async def dispatch_coder(
    coder, worktree: str, prompt: str, *, timeout: float | None = None, env_passthrough: Iterable[str] = ()
) -> str:
    """Dispatch the coder (an ``acp`` Delegate) scoped to ``worktree``.

    Builds a per-feature copy with the worktree as workdir (registry untouched),
    dispatches via the adapter, and ALWAYS tears the ACP subprocess down — the
    cache keys on workdir, so each feature owns a distinct client that must be
    reaped here, not left to pile up.

    Fresh-both: every attempt gets a freshly recreated worktree (``create_worktree``
    wipes + rebuilds it off the base), so the coder must also start a FRESH ACP
    session. Otherwise a re-dispatch (CI-fail bounce, tier escalation, crash
    recovery) would ``session/load``-resume a thread whose memory references a diff
    the wiped tree no longer has — the coder thinks it's already done (→ no diff) or
    edits against stale assumptions. Forgetting the session first keeps its memory in
    step with the empty tree. (A first attempt has no session to forget → no-op.)

    The BOARD owns the git lifecycle for scoped dispatches — worktree, branch,
    commit, push, PR (this module). A delegate configured with ``manage_git: true``
    (ADR 0076's harness-owned lifecycle for direct ``delegate_to`` dispatches) must
    NOT keep it here: the adapter would run a second branch/commit/push/PR on top of
    the board's, yielding duplicate PRs. Force-disable it on the scoped copy
    (guarded, so hosts predating the field still work)."""
    from plugins.delegates.adapters import ADAPTERS, DelegateError

    adapter = ADAPTERS["acp"]
    overrides: dict = {"workdir": worktree}
    if any(f.name == "manage_git" for f in dataclasses.fields(coder)):
        overrides["manage_git"] = False
    if any(f.name == "env" for f in dataclasses.fields(coder)):
        overrides["env"] = coder_python_env(worktree, config.sanitized_env(env_passthrough))
    scoped = dataclasses.replace(coder, **overrides)
    try:
        await adapter.forget_session(scoped)
    except Exception:  # noqa: BLE001 — best-effort; a stale session must not block the build
        log.warning("[project_board] forget_session failed for %s", worktree, exc_info=True)
    try:
        # Hard-bound the dispatch so a hung coder can't hold a worktree/slot forever.
        # On timeout coder_bound cancels the dispatch — the finally below reaps
        # the subprocess — and we raise CoderTimeout (capability, not transient).
        coro = adapter.dispatch(scoped, prompt, timeout=timeout)
        return await coder_bound(coro, timeout)
    except asyncio.TimeoutError:
        raise CoderTimeout(f"coder timed out after {timeout}s")
    except DelegateError as exc:
        raise WorktreeError(f"coder dispatch failed: {exc}")
    finally:
        # #1 lifecycle rule: pop AND close the worktree-scoped subprocess.
        try:
            await adapter.teardown(scoped)
        except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001 — preserve the dispatch result
            # Preserve best-effort teardown, but do not confirm a stopped coder
            # to an operator when its subprocess cleanup failed.
            task = asyncio.current_task()
            if task is not None:
                task._board_coder_teardown_failed = True
            if isinstance(exc, asyncio.CancelledError):
                raise
            log.warning("[project_board] coder teardown failed for %s", worktree, exc_info=True)


async def _gh(*args: str, cwd: str, timeout: float = 60) -> tuple[int, str, str]:
    proc = await spawn_exec(
        "gh",
        *args,
        cwd=cwd,  # spawn_exec: no stdin (#423), own group, killed if cancelled mid-spawn
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        # #211: same as _git — a cancel (or any other abnormal exit) mid-`gh pr create`
        # kills the tree, so the child cannot finish and open a PR nobody owns. (If it
        # already did, the drive's cancel path finds it by branch — pr_url_for_branch —
        # and closes it.)
        out, err = await communicate_or_kill(proc, timeout=timeout)
    except asyncio.TimeoutError:
        raise GhTimeout(f"gh {' '.join(args)} timed out after {timeout}s") from None
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


class IntegrationRequired(WorktreeError):
    """The candidate must return to conflict resolution before any review."""


async def _git_required(path: str, *args: str) -> str:
    rc, out, err = await _git(path, *args, timeout=120)
    if rc:
        error = IntegrationRequired if args[0] == "fetch" else WorktreeError
        raise error(f"git {args[0]} failed: {(err or out).strip()[:300]}")
    return out.strip()


async def _recovery_path(path: str, branch: str) -> str:
    common = await _git_required(path, "rev-parse", "--git-common-dir")
    directory = os.path.join(os.path.abspath(os.path.join(path, common)), "board-recovery")
    return os.path.join(directory, branch.replace("/", "_") + ".json")


async def recovery_context(path: str, branch: str) -> dict:
    """Repository-owned journal survives worktree replacement and loop restart."""
    if not path or not os.path.exists(os.path.join(path, ".git")):
        return {}
    filename = await _recovery_path(path, branch)
    if not os.path.exists(filename):
        return {}
    with open(filename) as stream:
        return json.load(stream)


async def _record_recovery(path: str, branch: str, context: dict) -> None:
    filename = await _recovery_path(path, branch)
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    temporary = filename + ".tmp"
    with open(temporary, "w") as stream:
        json.dump(context, stream)
    os.replace(temporary, filename)


async def _operation_present(path: str, name: str) -> bool:
    filename = await _git_required(path, "rev-parse", "--git-path", name)
    return bool(filename) and os.path.exists(os.path.join(path, filename))


async def _fetch_feature(path: str, branch: str) -> bool:
    """Distinguish a deleted branch from an unavailable remote, without stale refs."""
    rc, out, err = await _git(path, "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}")
    if rc == 2:
        return False
    if rc:
        raise IntegrationRequired(f"git fetch failed: {(err or out).strip()[:300]}")
    await _git_required(path, "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    return True


async def _guard_published_rewind(path: str, context: dict, remote_head: str) -> None:
    """Do not republish removed ancestry merely because new local work exists.

    Keep the checkout intact: choosing how to replay work after an external history
    rewrite is separate from merging a newer base. This also guards callers that
    already hold a worktree and therefore bypass pending_integration.
    """
    published = context.get("published_head_sha")
    if not published or not remote_head:
        return
    rc, _, _ = await _git(path, "merge-base", "--is-ancestor", published, remote_head)
    if rc == 0:
        return
    if rc != 1:
        raise IntegrationRequired("Cannot verify previously published recovery ancestry")
    rc, _, _ = await _git(path, "merge-base", "--is-ancestor", published, "HEAD")
    if rc == 0:
        raise IntegrationRequired(
            f"PR history was rewritten after publication ({published} -> {remote_head}); "
            f"local work preserved in {path}. Reconcile local work onto the current PR head "
            "without restoring removed commits before retrying"
        )
    if rc != 1:
        raise IntegrationRequired("Cannot verify local recovery ancestry")


async def _unpublished_recovery(path: str, branch: str) -> bool:
    context = await recovery_context(path, branch)
    if not context:
        return False
    present = await _fetch_feature(path, branch)
    # Publication is durable evidence even if the remote later rewinds or deletes
    # the branch. Subsequent local commits/edits must not resurrect removed history.
    if context.get("published_head_sha") == await _git_required(path, "rev-parse", "HEAD"):
        if not await _git_required(path, "status", "--porcelain"):
            return False
    if present:
        await _guard_published_rewind(path, context, await _git_required(path, "rev-parse", f"origin/{branch}"))
    if not present:
        return True  # Preserve the only remaining copy of recovery work.
    rc, _, _ = await _git(path, "merge-base", "--is-ancestor", "HEAD", f"origin/{branch}")
    # A journal is evidence, not ownership of the checkout forever. Once its
    # commits are on the remote, a clean checkout must resume the latest PR head.
    return bool(rc or await _git_required(path, "status", "--porcelain"))


# ── a fix round's tree holds only its own card's changes (#854) ───────────────────────
# Card bd-v3y41's fix round opened on a tree that already had ANOTHER card's changes
# staged in it. The coder refused to commit them; `git add -A && git commit` — or the
# board's own "Preserve retained edits" commit in `prepare_integration` — would have
# shipped them inside the wrong PR. So before a fix round starts, every uncommitted path
# the card cannot account for is moved aside: saved to a `stranded/…` branch, then put
# back the way HEAD has it.


def _diff_paths(diff: str) -> set[str]:
    """The paths a ``git diff`` (the recovery journal's ``prepared_edit_state`` text)
    touches. Generous on purpose: a path read too widely is only kept, never cleared."""
    paths: set[str] = set()
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            pair = line[len("diff --git ") :]
            size = (len(pair) - 5) // 2  # "a/P b/P": the common case, spaces included
            if size > 0 and pair[2 : 2 + size] == pair[-size:]:
                paths.add(pair[2 : 2 + size])
            else:
                a, _sep, b = pair.partition(" b/")
                paths.update({a[2:].strip('"'), b.strip('"')})
        elif line.startswith(("--- a/", "+++ b/")):
            paths.add(line[6:])
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            paths.add(line.split(" ", 2)[2])
    return paths


async def _dirty_paths(path: str) -> list[str]:
    """Every path ``status`` reports changed — staged, unstaged or untracked, a rename's
    source too — minus the board's own droppings (``CODER_SCRATCH``, ``node_modules`` links)."""
    excludes = [f":(exclude){p}" for p in CODER_SCRATCH]
    # Raw `_git`, not `_git_required`: its strip would eat the first entry's blank X column.
    rc, out, err = await _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".", *excludes)
    if rc:
        raise WorktreeError(f"git status failed in {path}: {(err or out).strip()[:300]}")
    found: list[str] = []
    items = iter(out.split("\0"))
    for item in items:
        if len(item) < 4:
            continue
        xy, entry = item[:2], item[3:]
        if xy == "??" and _is_board_link(path, entry):
            continue
        found.append(entry.rstrip("/"))
        if xy[0] in "RC":
            source = next(items, None)
            if source:
                found.append(source)
    return found


async def _card_paths(path: str, branch: str, base: str) -> set[str]:
    """The paths a fix round's tree may legitimately hold uncommitted: what the card's
    branch changes against its base (local HEAD and the PR head), what the board's pending
    base merge brings in, its conflict paths, and what the recovery journal recorded as
    the tree's own snapshot. Anything else in the index or working tree is another card's."""
    paths: set[str] = set()
    base_ref = base
    for candidate in (f"origin/{base}", base):
        if (await _git(path, "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"))[0] == 0:
            base_ref = candidate
            break
    heads = ["HEAD"]
    if (await _git(path, "rev-parse", "--verify", "--quiet", f"origin/{branch}^{{commit}}"))[0] == 0:
        heads.append(f"origin/{branch}")
    for head in heads:
        rc, out, _err = await _git(path, "diff", "--name-only", "--no-renames", f"{base_ref}...{head}")
        if rc == 0:
            paths.update(p for p in out.splitlines() if p)
    if await _operation_present(path, "MERGE_HEAD"):
        # The board's prepared merge stays exactly as the board left it: the base side's
        # changes are staged on purpose, and its unmerged paths are the coder's to resolve.
        for args in (
            ("diff", "--name-only", "--no-renames", "HEAD...MERGE_HEAD"),
            ("diff", "--name-only", "--diff-filter=U"),
        ):
            rc, out, _err = await _git(path, *args)
            if rc == 0:
                paths.update(p for p in out.splitlines() if p)
    context = await recovery_context(path, branch)
    paths.update(context.get("conflict_paths") or [])
    snapshot = context.get("prepared_edit_state") or []
    if len(snapshot) >= 3:
        paths |= _diff_paths(snapshot[1] or "")
        paths.update(entry[0] for entry in snapshot[2] or [] if entry)
    return paths


async def clear_foreign_changes(repo: str, path: str, branch: str, base: str) -> list[str]:
    """Take every uncommitted path out of the fix-round tree at ``path`` that ``branch``
    cannot account for (``_card_paths``) — another card's staged or unstaged changes —
    and return them (#854). The tree's whole state is saved to a ``stranded/…`` branch
    first (``preserve_worktree``), so nothing is lost even if a path was misjudged; then
    each foreign path goes back the way HEAD has it, index and working file both. The
    card's own edits, the board's pending merge and the recovery journal are untouched.

    Raises ``StrandedWorkError`` — the tree left exactly as it was — when the save fails,
    and ``WorktreeError`` naming the paths if any of them is still there afterwards: a
    round never starts on a tree holding changes that are not its own."""
    dirty = await _dirty_paths(path)
    if not dirty:
        return []
    allowed = await _card_paths(path, branch, base)
    foreign = sorted({p for p in dirty if p not in allowed})
    if not foreign:
        return []
    summary = f"{len(foreign)} file(s) another card changed: {', '.join(foreign[:8])}"
    try:
        saved = await preserve_worktree(repo, path, branch, summary=summary)
    except WorktreeError as exc:
        raise StrandedWorkError(
            repo,
            [StrandedTree(os.path.abspath(path), branch, f"{summary}; saving them before the fix round failed: {exc}")],
        ) from exc
    rc, out, _err = await _git(path, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *foreign)
    in_head = {p for p in out.split("\0") if p} if rc == 0 else set()
    tracked = [p for p in foreign if p in in_head]
    added = [p for p in foreign if p not in in_head]
    if tracked:
        await _git_required(path, *_NO_HOOKS, "restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked)
    if added:
        await _git_required(path, "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", *added)
        for name in added:
            target = os.path.join(path, name)
            if os.path.isdir(target) and not os.path.islink(target):
                shutil.rmtree(target, ignore_errors=True)
            elif os.path.lexists(target):
                os.remove(target)
    left = sorted(set(foreign) & set(await _dirty_paths(path)))
    if left:
        raise WorktreeError(
            f"fix round refused: {path} still holds changes that are not {branch}'s after clearing them "
            f"(saved on {saved.ref}): {', '.join(left)}"
        )
    log.warning(
        "[project_board] %s: cleared %d foreign change(s) from the fix-round tree %s before the coder ran — "
        "saved first on %s (#854): %s",
        branch,
        len(foreign),
        path,
        saved.ref,
        ", ".join(foreign),
    )
    return foreign


async def preserved_recovery_progress(path: str, branch: str) -> bool:
    """Prove retained coder work against board provenance and the current PR head.

    Divergence or a journal alone is not a repair. Uncommitted output must differ
    from the prepared snapshot on the same head; committed output must contain a
    board-recorded repair still unpublished and not already accepted for this tree.
    Integration checks remain mandatory.
    """
    context = await recovery_context(path, branch)
    if not context:
        return False
    remote = await recovery_round_start(path, branch)
    await _guard_published_rewind(path, context, remote)
    state = await recovery_edit_state(path)
    baseline = context.get("prepared_edit_state")
    if baseline and baseline[0] == state[0] and baseline != json.loads(json.dumps(state)):
        return True
    repair = context.get("repair_head_sha")
    if not repair:
        return False
    if context.get("consumed_repair") == {
        "repair_head_sha": repair,
        "tree_sha": await _git_required(path, "rev-parse", "HEAD^{tree}"),
    }:
        return False
    rc, _, _ = await _git(path, "merge-base", "--is-ancestor", repair, "HEAD")
    if rc:
        return False
    if not remote:
        return True
    rc, _, _ = await _git(path, "merge-base", "--is-ancestor", repair, remote)
    if rc != 1:
        return False
    # A concurrent publisher may already have supplied the same resolution under
    # another commit. Compare against what the authoritative PR plus base contains,
    # not just commit identity (a clean board merge alone is never a repair).
    rc, out, _ = await _git(path, "merge-tree", "--write-tree", remote, context["base_sha"])
    if rc == 0:
        return out.splitlines()[0] != await _git_required(path, "rev-parse", "HEAD^{tree}")
    if rc != 1:
        raise IntegrationRequired("Cannot verify unpublished recovery contents")
    return True


async def consume_recovery_progress(path: str, branch: str, *, goal_followup: bool = False) -> None:
    """Persist a repair request and its optional declaration-only goal follow-up.

    Record both together so a restart cannot lose the permitted non-tree response.
    Other repair requests retire that intent along with candidate progress.
    """
    context = await recovery_context(path, branch)
    if not context:
        return
    # Fixups run after integration and can leave edits outside HEAD. They belong
    # to the candidate the gate rejected, not to the next coder repair. Preserve
    # them before recording consumption, and start edit detection at this exact
    # candidate so prepare/finish_integration cannot rediscover them as progress.
    await commit_worktree(path, "Preserve candidate before gate repair")
    context["prepared_edit_state"] = await recovery_edit_state(path)
    context["requirement_followup_pending"] = False
    context["goal_followup_pending"] = goal_followup
    if context.get("repair_head_sha"):
        context["consumed_repair"] = {
            "repair_head_sha": context["repair_head_sha"],
            "tree_sha": await _git_required(path, "rev-parse", "HEAD^{tree}"),
        }
    await _record_recovery(path, branch, context)


async def request_requirement_followup(path: str, branch: str) -> None:
    """Keep the completion gate's text-only request across process restarts."""
    context = await recovery_context(path, branch)
    if context:
        context["goal_followup_pending"] = False
        context["requirement_followup_pending"] = True
        await _record_recovery(path, branch, context)


async def recovery_round_start(path: str, branch: str) -> str:
    """The PR head a resumed recovery round starts on (#476's ``round_start``).

    A recovery checkout outlives its PR branch on purpose: ``_unpublished_recovery`` keeps
    it when the remote branch was deleted, because it is then the only copy of the work. So
    a deleted branch answers ``""`` (no no-change judgement) and the round continues; the
    lease in ``open_pr`` expects the branch absent and recreates it. Only an UNREACHABLE
    remote raises ``IntegrationRequired``: that is transient, and pushing blind is unsafe."""
    if not await _fetch_feature(path, branch):
        return ""
    return await _git_required(path, "rev-parse", f"origin/{branch}")


async def pending_integration(repo: str, root: str, fid: str, title: str) -> tuple[str, str] | None:
    path = os.path.abspath(os.path.join(repo, root, worktree_dir(fid, title)))
    if not os.path.exists(os.path.join(path, ".git")):
        return None
    if os.path.isdir(path) and (
        await _operation_present(path, "rebase-merge") or await _operation_present(path, "rebase-apply")
    ):
        return path, branch_name(fid, title)
    branch = branch_name(fid, title)
    if await _operation_present(path, "MERGE_HEAD") or await _unpublished_recovery(path, branch):
        if await _git_required(path, "branch", "--show-current") == branch:
            return path, branch
    return None


async def _board_commit(path: str, branch: str, context: dict, message: str) -> bool:
    """Commit as the board, classifying what the commit carries; True for coder output.

    The progress invariant: coder progress is only output that differs from the board's
    own snapshot taken at the same HEAD. Every board write (base/PR-head merge, formatter
    fixups, preservation commits) is absorbed into that snapshot, and a consumed repair
    stays consumed across board-only commits. Only coder output mints ``repair_head_sha``.
    """
    journaled = bool(context)
    baseline = context.get("prepared_edit_state")
    state = json.loads(json.dumps(await recovery_edit_state(path)))
    coder = bool(baseline and baseline[0] == state[0] and baseline != state)
    tree = await _git_required(path, "rev-parse", "HEAD^{tree}")
    await commit_worktree(path, message)
    consumed = context.get("consumed_repair")
    if coder:
        context["repair_head_sha"] = await _git_required(path, "rev-parse", "HEAD")
        context.pop("consumed_repair", None)
    elif consumed and consumed.get("tree_sha") == tree:
        consumed["tree_sha"] = await _git_required(path, "rev-parse", "HEAD^{tree}")
    if journaled:
        context["prepared_edit_state"] = await recovery_edit_state(path)
        await _record_recovery(path, branch, context)
    return coder


async def prepare_integration(path: str, branch: str, base: str) -> dict:
    """Pin a fetched base and merge it with the feature; only the board writes Git.

    Keep the real merge index/MERGE_HEAD while the coder edits ordinary files.
    Never abort an interrupted operation or discard a previous resolution.
    Pin the default merge driver to built-in text for paths without an attribute.
    """
    await _git_required(path, "fetch", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    base_sha = await _git_required(path, "rev-parse", f"origin/{base}")
    fetched_base_sha = base_sha
    remote_head = ""
    if await _fetch_feature(path, branch):
        remote_head = await _git_required(path, "rev-parse", f"origin/{branch}")
    previous = await recovery_context(path, branch)
    await _guard_published_rewind(path, previous, remote_head)
    head_sha = await _git_required(path, "rev-parse", "HEAD")
    if await _operation_present(path, "rebase-merge") or await _operation_present(path, "rebase-apply"):
        raise IntegrationRequired("Interrupted rebase preserved; board integration requires completion before dispatch")
    fresh_merge = False
    if await _operation_present(path, "MERGE_HEAD"):
        # Resume the exact pinned merge first; finish_integration reconciles any newer base.
        integration_sha = await _git_required(path, "rev-parse", "MERGE_HEAD")
        base_sha = previous.get("base_sha", integration_sha)
    else:
        # Preserve overlapping retained edits as feature history before starting a merge.
        # Retained coder output keeps its provenance; the merge below is the board's.
        fresh_merge = True
        await _board_commit(path, branch, previous, "Preserve retained edits before base integration")
        head_sha = await _git_required(path, "rev-parse", "HEAD")
        if remote_head:
            # Adopt an already integrated PR before merging its base separately.
            # Fast-forward only: retained edits/commits must never be replaced.
            base_rc, _, _ = await _git(path, "merge-base", "--is-ancestor", base_sha, remote_head)
            head_rc, _, _ = await _git(path, "merge-base", "--is-ancestor", head_sha, remote_head)
            if base_rc == 0 and head_rc == 0 and head_sha != remote_head:
                await _git_required(path, "merge", "--ff-only", remote_head)
                head_sha = remote_head
        integration_sha = base_sha
        rc, out, err = await _git(
            path, "-c", "merge.default=text", "merge", "--no-commit", "--no-ff", base_sha, timeout=120
        )
        if rc and not await _operation_present(path, "MERGE_HEAD"):
            raise WorktreeError(f"integration failed: {(err or out).strip()[:300]}")
        if previous:
            # The merge is board output: the next commit must not count it as a repair.
            previous["prepared_edit_state"] = await recovery_edit_state(path)
    paths = await _git_required(path, "diff", "--name-only", "--diff-filter=U")
    if not paths and remote_head:
        rc, _, _ = await _git(path, "merge-base", "--is-ancestor", remote_head, "HEAD")
        if rc:
            # Complete a clean merge before integrating concurrent PR work.
            # Conflicted merges stay intact for the edit-only coder.
            await _board_commit(path, branch, previous, "Complete pinned integration before updated PR head")
            fresh_merge = True
            integration_sha = remote_head
            rc, out, err = await _git(
                path, "-c", "merge.default=text", "merge", "--no-commit", "--no-ff", remote_head, timeout=120
            )
            if rc and not await _operation_present(path, "MERGE_HEAD"):
                raise WorktreeError(f"PR head integration failed: {(err or out).strip()[:300]}")
            paths = await _git_required(path, "diff", "--name-only", "--diff-filter=U")
    await _snapshot_conflict_output(path)
    context = {
        "kind": "merge",
        "integration_sha": integration_sha,
        "remote_head_sha": remote_head,
        "base": base,
        "base_sha": base_sha,
        "fetched_base_sha": fetched_base_sha,
        "head_sha": head_sha,
        "conflict_paths": paths.splitlines(),
        "published_head_sha": previous.get("published_head_sha", ""),
        "repair_head_sha": previous.get("repair_head_sha", ""),
        "consumed_repair": previous.get("consumed_repair"),
        "goal_followup_pending": previous.get("goal_followup_pending", False),
        "requirement_followup_pending": previous.get("requirement_followup_pending", False),
    }
    state = json.loads(json.dumps(await recovery_edit_state(path)))
    baseline = previous.get("prepared_edit_state")
    # A merge the board just prepared is board output: snapshot after it, so its
    # changes can never read as coder progress. A resumed merge keeps the snapshot
    # taken when it was prepared, so coder edits made since then stay detectable.
    keep = not fresh_merge and baseline and baseline[0] == state[0]
    context["prepared_edit_state"] = baseline if keep else state
    await _record_recovery(path, branch, context)
    return context


async def refresh_integration_context(
    repo: str, branch: str, base: str, *, root: str = ".worktrees", recovery_path: str | None = None
) -> dict:
    """Refresh evidence from preserved work, or probe the latest available remote head."""
    if recovery_path:
        return await prepare_integration(recovery_path, branch, base)
    await _git_required(repo, "fetch", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
    present = await _fetch_feature(repo, branch)
    start = f"origin/{branch}" if present else f"origin/{base}"
    directory = os.path.abspath(os.path.join(repo, root))
    os.makedirs(directory, exist_ok=True)
    path = tempfile.mkdtemp(prefix=".integration-", dir=directory)
    try:
        await _git_required(repo, "worktree", "add", "--detach", path, start)
        return await prepare_integration(path, branch, base)
    finally:
        await _git(repo, "worktree", "remove", "--force", path)
        if os.path.isdir(path):
            shutil.rmtree(path)


async def finish_integration(path: str, branch: str, base: str) -> None:
    """Complete the pinned merge, reconcile base movement, and prove ancestry."""
    context = await recovery_context(path, branch)
    if not context:
        return
    await _board_commit(path, branch, context, "Integrate current base and resolve conflicts")
    rc, _, _ = await _git(
        path, "merge-base", "--is-ancestor", context.get("integration_sha", context["base_sha"]), "HEAD"
    )
    if rc:
        # A rebased authoritative PR can supersede a journal's old merge target.
        # Content equality is insufficient: both current remote ancestries must
        # be proven before prepare_integration may replace that durable evidence.
        await _git_required(path, "fetch", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
        if not await _fetch_feature(path, branch):
            raise IntegrationRequired("Candidate does not integrate the pinned base")
        remote_head = await _git_required(path, "rev-parse", f"origin/{branch}")
        base_sha = await _git_required(path, "rev-parse", f"origin/{base}")
        await _guard_published_rewind(path, context, remote_head)
        for ancestor, descendant in ((base_sha, remote_head), (remote_head, "HEAD")):
            rc, _, _ = await _git(path, "merge-base", "--is-ancestor", ancestor, descendant)
            if rc:
                raise IntegrationRequired("Candidate does not integrate the pinned base")
    context = await prepare_integration(path, branch, base)
    if context["conflict_paths"]:
        raise IntegrationRequired("Base or PR head advanced during recovery; resolve the refreshed conflict paths")
    await _board_commit(path, branch, context, "Integrate updated base")
    await _git_required(path, "merge-base", "--is-ancestor", context["base_sha"], "HEAD")
    if await _git_required(path, "ls-files", "--unmerged"):
        raise IntegrationRequired("Unresolved index entries prevent publication")


async def _conflict_output(path: str, name: str) -> dict:
    filename = os.path.join(path, name)
    if os.path.islink(filename):
        return {"kind": "symlink", "target": os.readlink(filename)}
    if os.path.isfile(filename):
        return {"kind": "file", "sha": await _git_required(path, "hash-object", "--", name)}
    if not os.path.lexists(filename):
        return {"kind": "absent"}
    if os.path.isdir(filename):
        # Git leaves gitlink directories in place on conflict. Record them so
        # an edit-only deletion or replacement can be distinguished from untouched
        # merge output; directory contents alone do not resolve a gitlink.
        return {"kind": "directory"}
    raise IntegrationRequired(f"Unresolved special-file conflict: {name}")


async def _snapshot_conflict_output(path: str) -> dict:
    """Keep initial merge output in worktree Git metadata across retries.

    Failed custom drivers can leave arbitrary markerless bytes, not stage 2.
    Scope the snapshot to the exact merge and index; never rebaseline coder edits.
    An interrupted merge without a snapshot conservatively requires another edit.
    """
    entries = await _git_required(path, "ls-files", "--unmerged", "-z")
    if not entries:
        return {}
    filename = await _git_required(path, "rev-parse", "--git-path", "board-conflict-output.json")
    filename = os.path.join(path, filename)
    identity = {
        "head": await _git_required(path, "rev-parse", "HEAD"),
        "merge": await _git_required(path, "rev-parse", "MERGE_HEAD"),
        "entries": entries,
    }
    if os.path.exists(filename):
        with open(filename) as stream:
            previous = json.load(stream)
        if previous["identity"] == identity:
            return previous["outputs"]
    names = {entry.split("\t", 1)[1] for entry in entries.split("\0") if entry}
    outputs = {name: await _conflict_output(path, name) for name in names}
    with open(filename + ".tmp", "w") as stream:
        json.dump({"identity": identity, "outputs": outputs}, stream)
    os.replace(filename + ".tmp", filename)
    return outputs


async def _check_unmerged_edits(path: str) -> None:
    """Require unmerged paths with side content to differ from their snapshot.

    An interrupted merge without a snapshot baselines at the current tree and
    needs one more edit per path with stage 2 or 3 content, text files included.
    Failing closed is intentional; Git's marker check still validates text edits.
    """
    entries = await _git_required(path, "ls-files", "--unmerged", "-z")
    conflicts: dict[str, dict[str, tuple[str, str]]] = {}
    for entry in entries.split("\0"):
        if not entry:
            continue
        info, name = entry.split("\t", 1)
        mode, sha, stage = info.split()
        conflicts.setdefault(name, {})[stage] = (mode, sha)
    outputs = await _snapshot_conflict_output(path) if conflicts else {}
    for name, stages in conflicts.items():
        for mode, _sha in stages.values():
            if mode not in ("100644", "100755", "120000", "160000"):
                raise IntegrationRequired(f"Unresolved special-file conflict: {name}")
        # Both sides removed a stage-1-only path (e.g. a rename/rename source).
        # Remaining absent is resolved; recreating it is also allowed.
        if set(stages) == {"1"}:
            continue
        # Stage 2 is not evidence of an edit: a failed driver may change it.
        unchanged = await _conflict_output(path, name) == outputs[name]
        if unchanged:
            raise IntegrationRequired(f"Unresolved markerless conflict requires an explicit resolution: {name}")


async def commit_worktree(worktree: str, message: str) -> None:
    """Commit whatever the coder left uncommitted in the worktree. No-op if the
    tree is clean (the coder may have committed its own work)."""
    if await _operation_present(worktree, "rebase-merge") or await _operation_present(worktree, "rebase-apply"):
        raise IntegrationRequired("Interrupted rebase must be completed before committing or publishing")
    merging = await _operation_present(worktree, "MERGE_HEAD")
    await _check_unmerged_edits(worktree)
    # Disable whitespace diagnostics, retaining Git's conflict-marker detection.
    # Whitespace in either side's changes is not an unresolved merge conflict.
    marker_check = ("-c", "core.whitespace=-blank-at-eol,-blank-at-eof,-space-before-tab", "diff")
    if merging:
        rc, out, err = await _git(worktree, *marker_check, "--check")
        if rc:
            raise IntegrationRequired(f"Unresolved merge content: {(out or err).strip()[:300]}")
    _rc, out, _err = await _git(worktree, "status", "--porcelain")
    if not out.strip() and not merging:
        return
    rc, out, err = await stage_all(worktree)
    if rc:
        raise WorktreeError(f"staging failed: {(err or out).strip()[:200]}")
    if merging:
        rc, out, err = await _git(worktree, *marker_check, "--cached", "--check")
        if rc:
            raise IntegrationRequired(f"Unresolved staged merge content: {(out or err).strip()[:300]}")
    if await _git_required(worktree, "ls-files", "--unmerged"):
        raise IntegrationRequired("Unresolved index entries prevent commit")
    await sync_base_push_guard(worktree)  # #880: the repo's hooks as they are now, for this commit
    rc, o, e = await _git(worktree, "commit", "-m", message)
    if rc != 0 and "nothing to commit" not in (o + e).lower():
        raise WorktreeError(f"commit failed: {(e or o).strip()[:200]}")


async def open_pr(
    worktree: str,
    branch: str,
    *,
    base: str = "main",
    title: str,
    body: str = "",
    promote_draft: bool = True,
    draft: bool = False,
    labels: tuple[str, ...] = (),
) -> str:
    """Commit + push the worktree's branch and open (or reuse) a PR; return its URL.

    Operates **inside the worktree** (the confinement boundary). Raises
    ``NoChangesError`` if the coder produced nothing (no commits vs ``base``) — the
    loop escalates that, vs a push/`gh` failure which it treats as infra → Blocked.
    Idempotent: if a PR already exists for the branch (a re-dispatch after CI fail),
    it pushes the new commits, refreshes the supplied full body, and returns the existing
    PR url instead of erroring. Callers render the body from durable feature context and
    the current PR text before publication, preserving operator edits and issue linkage.

    ``promote_draft`` (#207): when the existing PR is a DRAFT, mark it ready — meant
    for the FIRST adoption only (the card has no ``pr_url`` yet, so the draft is the
    coder's, not the operator's). The loop passes ``False`` on a re-dispatch of a card
    that already owns a PR: an operator who converted the loop's own PR to draft as a
    hold must not have it silently un-drafted by the next CI-fail bounce.

    ``draft`` opens the PR as a draft — the operator's forced salvage of a tree whose
    pre-PR gate is red (#427), which must never read as a green, mergeable PR. A PR that
    already exists for the branch is converted (``gh pr ready --undo``, best-effort — a
    repo without draft support refuses; the caller checks ``isDraft`` and says so).

    ``labels`` go on a NEW PR at create (``--label``), each first created in the repo if
    missing (``gh label create --force``, best-effort). Labels never cost the PR: if GitHub
    refuses one, the PR is created without them. A PR that already exists is labelled too
    (``gh pr edit --add-label``, best-effort) on its FIRST adoption only (``promote_draft``
    or ``draft``): a draft the coder opened itself is the card's PR, and without this it
    went unlabelled for good (pr-reviewer#318). Callers pass ``labels`` only for a card
    that has no PR yet: a re-dispatch or a salvage of a card that already owns its PR
    passes none, so an operator who removed the label keeps it removed."""
    # 1. Commit anything left uncommitted, then guard against an empty result.
    # Integration belongs before goal verification and local gates in the drive.
    # Publication may fetch/check, but must never introduce unverified content.
    if await recovery_context(worktree, branch):
        await _git_required(worktree, "fetch", "origin", f"+refs/heads/{base}:refs/remotes/origin/{base}")
        context = await recovery_context(worktree, branch)
        for ref in (context.get("integration_sha", context["base_sha"]), f"origin/{base}"):
            rc, _, _ = await _git(worktree, "merge-base", "--is-ancestor", ref, "HEAD")
            if rc:
                raise IntegrationRequired("Base advanced or integration incomplete; integrate and rerun verification")
        if await _operation_present(worktree, "MERGE_HEAD") or await _git_required(worktree, "ls-files", "--unmerged"):
            raise IntegrationRequired("Integration incomplete; resolve and rerun verification")
    await commit_worktree(worktree, title)
    # Count against ``origin/<base>`` first, the local ``<base>`` only as a fallback — the
    # same order ``create_worktree`` branches from and ``commits_ahead`` measures by. A bare
    # ``<base>`` alone fails on a checkout with no local branch of that name (an epic base
    # that exists only on the remote), and reading that git error as "0 commits" threw
    # finished work away as NoChangesError. A base that resolves nowhere is infra, not an
    # empty diff.
    n: int | None = None
    for ref in (f"origin/{base}", base):
        rc, out, _err = await _git(worktree, "rev-list", "--count", f"{ref}..HEAD")
        if rc == 0:
            n = int(out.strip()) if out.strip().isdigit() else 0
            break
    if n is None:
        raise WorktreeError(f"cannot count commits vs base: neither origin/{base} nor {base} resolves in {worktree}")
    if n == 0:
        raise NoChangesError("coder produced no commits vs base — nothing to PR")

    # 2. Push the branch from the worktree. `--force-with-lease`: a re-dispatch
    #    (CI-fail bounce) builds a FRESH worktree off origin/<base>, so its history
    #    diverges from the remote `feat/<id>` branch the first attempt pushed — a
    #    plain push would be rejected (non-fast-forward) and the re-dispatch would
    #    never land. The branch is the loop's own throwaway; lease-guarded force is
    #    safe (and a no-op on the first push when the branch is new).
    lease = "--force-with-lease"
    unchanged_head = False
    if await recovery_context(worktree, branch):
        remote_head = ""
        if await _fetch_feature(worktree, branch):
            remote_head = await _git_required(worktree, "rev-parse", f"origin/{branch}")
            await _guard_published_rewind(worktree, await recovery_context(worktree, branch), remote_head)
            rc, _, _ = await _git(worktree, "merge-base", "--is-ancestor", remote_head, "HEAD")
            if rc:
                raise IntegrationRequired(
                    "PR head advanced during recovery; preserve and integrate its commits before publishing"
                )
        # Pin the checked head so another fetch cannot silently widen the lease.
        lease = f"--force-with-lease=refs/heads/{branch}:{remote_head}"
        unchanged_head = remote_head == await _git_required(worktree, "rev-parse", "HEAD")
    # Recheck an unchanged candidate, but retain the exact checked-head lease
    # below: the server can advance after this read, too. An up-to-date push
    # preserves the existing SHA without creating commits or updating the ref.
    if unchanged_head:
        rc, out, err = await _git(worktree, "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}")
        if rc or out.split() != [remote_head, f"refs/heads/{branch}"]:
            raise IntegrationRequired(
                "PR head changed or could not be verified before publication; refresh and rerun verification"
            )
    rc, _o, err = await _git(worktree, "push", "-u", lease, "origin", branch, timeout=180)
    if rc != 0:
        raise WorktreeError(f"git push failed: {err.strip()[:300]}")
    context = await recovery_context(worktree, branch)
    if context:
        context["goal_followup_pending"] = False
        context["published_head_sha"] = await _git_required(worktree, "rev-parse", "HEAD")
        context["requirement_followup_pending"] = False
        await _record_recovery(worktree, branch, context)

    # 3. Open the PR — or recover the existing one (re-dispatch case).
    as_draft = ("--draft",) if draft else ()
    wanted = [str(x).strip() for x in labels if str(x).strip()]
    for label in wanted:
        # Idempotent (--force updates an existing label in place); a failure here only means
        # the create below may refuse the label, which falls back to no labels.
        await _gh(
            "label",
            "create",
            label,
            "--force",
            "--color",
            "5319e7",
            "--description",
            "Reviewed by the project board's review gate (reviewer of record)",
            cwd=worktree,
        )
    as_labels = tuple(arg for label in wanted for arg in ("--label", label))
    rc, out, err = await _gh(
        "pr",
        "create",
        "--head",
        branch,
        "--base",
        base,
        "--title",
        title,
        "--body",
        body or title,
        *as_draft,
        *as_labels,
        cwd=worktree,
    )
    refused = (err + out).lower()
    if rc != 0 and as_labels and "label" in refused and "already exists" not in refused:
        log.warning(
            "[project_board] gh refused the PR label(s) %s; opening the PR without them: %s", wanted, err.strip()[:200]
        )
        rc, out, err = await _gh(
            "pr",
            "create",
            "--head",
            branch,
            "--base",
            base,
            "--title",
            title,
            "--body",
            body or title,
            *as_draft,
            cwd=worktree,
        )
    if rc == 0:
        return out.strip()
    if "already exists" in err.lower() or "already exists" in out.lower():
        vrc, vout, _ve = await _gh("pr", "view", branch, "--json", "url", "--jq", ".url", cwd=worktree)
        if vrc == 0 and vout.strip():
            url = vout.strip()
            if body:
                erc, _eo, eerr = await _gh("pr", "edit", url, "--body", body, cwd=worktree)
                if erc:
                    raise WorktreeError(f"could not refresh PR description: {eerr.strip()[:300]}")
            if wanted and (draft or promote_draft):
                for label in wanted:
                    lrc, _lo, lerr = await _gh("pr", "edit", url, "--add-label", label, cwd=worktree)
                    if lrc != 0:
                        log.warning(
                            "[project_board] could not label the adopted PR %s %s: %s", url, label, lerr.strip()[:200]
                        )
            if draft:
                # The PR already exists, so `--draft` never applied: convert it, best-effort.
                # The caller reads isDraft back rather than trusting this (#427).
                await _gh("pr", "ready", url, "--undo", cwd=worktree)
            elif promote_draft:
                await _promote_adopted_draft(url, branch, cwd=worktree)
            return url
    raise WorktreeError(f"gh pr create failed: {err.strip()[:300]}")


async def _promote_adopted_draft(pr_url: str, branch: str, *, cwd: str, adopted: bool = True) -> bool:
    """#207: the "already exists" PR we adopt may be one the CODER opened itself
    (``gh pr create --draft`` from its worktree, before the loop got here — against a
    brief that tells it to edit only and leave committing, pushing and the PR to the
    loop, #400). The loop owns the PR lifecycle, so a coder's draft is not a signal to
    honour: mark it ready BEFORE the review /
    merge gates run. Otherwise the card walks CI-fix → review-clean normally and then
    parks: GitHub reports ``mergeStateStatus=CLEAN`` for a draft, ``gh pr merge``
    refuses with "pull request is in draft state", and every retry burns an
    ``auto_merge_max`` attempt. Best-effort: an ``isDraft`` read or ``gh pr ready``
    failure logs and proceeds — ``_auto_merge_blockers``' named ``draft`` blocker is
    the backstop. A non-draft is untouched — and ``open_pr`` only calls this on the
    card's FIRST adoption (``promote_draft``), never on a re-dispatch of a card that
    already owns its PR (an operator's draft-as-hold on the loop's own PR stays).

    #691: the review gate also calls it (``adopted=False``) to release the draft the LOOP
    opened while its gate ran. Returns True when the PR is ready afterwards (a non-draft
    counts), False when ``isDraft`` could not be read or ``gh pr ready`` failed."""
    try:
        info = await pr_merge_info(pr_url, cwd=cwd)
    except WorktreeError as exc:
        log.warning("[project_board] %s: could not read isDraft for adopted PR %s: %s", branch, pr_url, exc)
        return False
    if info.get("isDraft") is not True:
        return True
    try:
        rc, _out, err = await _gh("pr", "ready", pr_url, cwd=cwd)
    except WorktreeError as exc:
        rc, err = 1, str(exc)
    if rc == 0:
        if adopted:
            log.info(
                "[project_board] %s adopted the coder's DRAFT PR %s — marked ready (the loop owns the PR lifecycle)",
                branch,
                pr_url,
            )
        return True
    else:
        log.warning(
            "[project_board] %s adopted the coder's DRAFT PR %s but `gh pr ready` failed (%s) — "
            "the auto-merge edge will hold on it as a draft; run `gh pr ready %s`",
            branch,
            pr_url,
            (err or "").strip()[:200],
            pr_url,
        )
    return False


async def pr_state(pr_url: str, *, cwd: str = ".") -> str:
    """The PR's state — ``MERGED`` / ``CLOSED`` / ``OPEN`` — or ``""`` on a ``gh``
    failure (the next poll just retries; this never raises into the loop). The PR
    reconcile drives the board's Done/closed edges off this (the fallback to the
    webhook for deployments with no public webhook URL)."""
    rc, out, _err = await _gh_read(_gh("pr", "view", pr_url, "--json", "state", "--jq", ".state", cwd=cwd))
    return out.strip() if rc == 0 else ""


async def pr_head_sha(pr_url: str, *, cwd: str = ".") -> str:
    """The PR's current head commit sha (``headRefOid``) — or ``""`` on a ``gh``
    failure (the next poll just retries; this never raises into the loop). The
    review-gate reconcile (#328) reads this to tell whether an external/human push
    moved the head out from under a ``changes-requested`` verdict since the gate last
    reviewed it — the recorded-SHA identity a stale-verdict re-arm turns on."""
    rc, out, _err = await _gh_read(_gh("pr", "view", pr_url, "--json", "headRefOid", "--jq", ".headRefOid", cwd=cwd))
    return out.strip() if rc == 0 else ""


async def pr_identity(pr_url: str, *, cwd: str = ".") -> dict:
    """ONE ``gh pr view`` read of the facts that say WHICH PR this is (#402), for the
    attach edge to judge whether the board may adopt it:
    ``{"url", "state", "head", "base", "cross_repo"}``. These are the canonical url (the
    form ``open_pr`` records and the merge webhook's ``html_url`` carries, so
    ``record_merge`` matches it); ``OPEN`` / ``MERGED`` / ``CLOSED``; the head and base
    branch names; and whether the head lives in a fork (``None`` when gh does not say).
    Returns ``{}`` when gh fails, times out or isn't installed. It never raises, because a
    PR the board cannot read is one it will not adopt."""
    try:
        rc, out, _err = await _gh_read(
            _gh("pr", "view", pr_url, "--json", "url,state,headRefName,baseRefName,isCrossRepository", cwd=cwd)
        )
    except (WorktreeError, OSError):
        return {}
    if rc != 0:
        return {}
    try:
        data = json.loads(out or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict) or not str(data.get("url") or "").strip():
        return {}
    cross = data.get("isCrossRepository")
    return {
        "url": str(data["url"]).strip(),
        "state": str(data.get("state") or "").strip().upper(),
        "head": str(data.get("headRefName") or "").strip(),
        "base": str(data.get("baseRefName") or "").strip(),
        "cross_repo": cross if isinstance(cross, bool) else None,
    }


async def pr_risk_facts(pr_url: str, *, cwd: str = ".") -> dict | None:
    """One bounded read of body and file change types. Incomplete reads fail closed.

    GitHub caps connections at 100 nodes; larger PRs require human inspection.
    """
    slug, number = _parse_pr(pr_url)
    owner, _, repo = (slug or "").partition("/")
    if not owner or not repo or not number:
        return None
    query = """query($owner:String!, $repo:String!, $number:Int!) {
      repository(owner:$owner, name:$repo) { pullRequest(number:$number) {
        body files(first:100) { nodes { path changeType } pageInfo { hasNextPage } }
      } }
    }"""
    try:
        rc, out, _ = await _gh_read(
            _gh(
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-F",
                f"owner={owner}",
                "-F",
                f"repo={repo}",
                "-F",
                f"number={number}",
                cwd=cwd,
            )
        )
        if rc:
            return None
        data = json.loads(out)
        if data.get("errors"):
            return None
        pr = data["data"]["repository"]["pullRequest"]
        files = pr["files"]
        if files["pageInfo"]["hasNextPage"] is not False:
            return None
        nodes = files["nodes"]
        if not isinstance(pr["body"], str) or not isinstance(nodes, list):
            return None
        if any(
            not isinstance(f, dict)
            or not isinstance(f.get("path"), str)
            or f.get("changeType") not in {"ADDED", "MODIFIED", "DELETED", "RENAMED", "COPIED", "CHANGED", "UNCHANGED"}
            for f in nodes
        ):
            return None
        return {"body": pr["body"], "files": nodes}
    except (WorktreeError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


async def pr_merge_info(pr_url: str, *, cwd: str = ".") -> dict:
    """ONE ``gh pr view`` read of the merge-relevant PR facts:
    ``{"mergeStateStatus": str, "isDraft": bool | None}``. ``mergeStateStatus`` is
    ``CLEAN`` / ``BEHIND`` / ``DIRTY`` / ``BLOCKED`` / ``UNSTABLE`` / ``UNKNOWN`` /
    ``DRAFT`` / ``HAS_HOOKS`` — or ``""`` on a gh failure; ``isDraft`` is ``None`` when
    unknown (gh failed / field absent). ``isDraft`` rides the same read (#207) because
    GitHub reports ``CLEAN`` for a draft whose checks pass, so the status alone never
    says "draft" — and ``gh pr merge`` on a draft fails. Never raises into the loop."""
    rc, out, _err = await _gh_read(_gh("pr", "view", pr_url, "--json", "isDraft,mergeStateStatus", cwd=cwd))
    if rc != 0:
        return {"mergeStateStatus": "", "isDraft": None}
    try:
        data = json.loads(out or "{}")
    except ValueError:
        return {"mergeStateStatus": "", "isDraft": None}
    if not isinstance(data, dict):
        return {"mergeStateStatus": "", "isDraft": None}
    draft = data.get("isDraft")
    return {
        "mergeStateStatus": str(data.get("mergeStateStatus") or "").strip(),
        "isDraft": draft if isinstance(draft, bool) else None,
    }


# The GitHub label the board mirrors a bead `merge-hold` onto (#bd-t266a): the pr-reviewer
# plugin refuses to arm `gh pr merge --auto` on a PR carrying it (pr-reviewer#376).
PR_MERGE_HOLD_LABEL = "merge-hold"


async def pr_hold_facts(pr_url: str, *, cwd: str = ".") -> dict | None:
    """ONE ``gh pr view`` read of the facts the merge-hold mirror needs:
    ``{"labels": [names], "auto_merge": bool}`` — ``auto_merge`` is True when GitHub
    reports an ``autoMergeRequest`` (auto-merge armed). ``None`` on a gh failure or an
    unparseable answer, so the caller writes nothing on a read it could not make.
    Never raises into the loop."""
    try:
        rc, out, _err = await _gh_read(_gh("pr", "view", pr_url, "--json", "labels,autoMergeRequest", cwd=cwd))
    except (WorktreeError, OSError):
        return None
    if rc != 0:
        return None
    try:
        data = json.loads(out or "{}")
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("labels", []), list):
        return None
    names = [
        str(x.get("name") or "").strip() if isinstance(x, dict) else str(x).strip() for x in data.get("labels") or []
    ]
    return {"labels": [n for n in names if n], "auto_merge": data.get("autoMergeRequest") is not None}


async def _gh_write(*args: str, cwd: str) -> tuple[bool, str]:
    """A best-effort gh write: ``(ok, detail)``, never raises (a timeout is a failure)."""
    try:
        rc, out, err = await _gh(*args, cwd=cwd)
    except (WorktreeError, OSError) as exc:
        return False, str(exc)[:300]
    return rc == 0, (err.strip() or out.strip())[:300]


async def add_pr_label(
    pr_url: str, label: str, *, cwd: str = ".", color: str = "b60205", description: str = ""
) -> tuple[bool, str]:
    """Put ``label`` on the PR, first creating it in the repo if missing (``gh label create
    --force``, best-effort, as ``open_pr`` does for the reviewer-of-record label). Returns
    ``(ok, detail)`` for the ``gh pr edit --add-label`` write; never raises."""
    create = ["label", "create", label, "--force", "--color", color]
    if description:
        create += ["--description", description]
    await _gh_write(*create, cwd=cwd)  # a refusal here only means the edit below may refuse too
    return await _gh_write("pr", "edit", pr_url, "--add-label", label, cwd=cwd)


async def remove_pr_label(pr_url: str, label: str, *, cwd: str = ".") -> tuple[bool, str]:
    """Take ``label`` off the PR (``gh pr edit --remove-label``). ``(ok, detail)``; never raises."""
    return await _gh_write("pr", "edit", pr_url, "--remove-label", label, cwd=cwd)


async def disable_auto_merge(pr_url: str, *, cwd: str = ".") -> tuple[bool, str]:
    """Disarm GitHub auto-merge on the PR (``gh pr merge --disable-auto``). ``(ok, detail)``;
    never raises."""
    return await _gh_write("pr", "merge", pr_url, "--disable-auto", cwd=cwd)


async def pr_merge_state(pr_url: str, *, cwd: str = ".") -> str:
    """The PR's ``mergeStateStatus`` — ``CLEAN`` / ``BEHIND`` / ``DIRTY`` / ``BLOCKED``
    / ``UNSTABLE`` / ``UNKNOWN`` / ``DRAFT`` / ``HAS_HOOKS`` — or ``""`` on a gh
    failure. ``BEHIND`` = stale base, no conflict (a clean rebase fixes it); ``DIRTY``
    = a real conflict with base; ``BLOCKED`` = checks not satisfied (the CI reconcile's
    job, not the rebase's). Never raises into the loop. (The status half of
    ``pr_merge_info`` — the rebase edge only needs this.)"""
    return (await pr_merge_info(pr_url, cwd=cwd))["mergeStateStatus"]


async def merge_pr(pr_url: str, *, method: str = "squash", cwd: str = ".", expected_head: str = "") -> tuple[bool, str]:
    """Merge an open PR via ``gh pr merge`` (the auto-merge edge). ``method`` is
    ``squash`` / ``merge`` / ``rebase``. Returns ``(ok, detail)`` — never raises into
    the loop; a refusal (branch protection, a required review, a race with a
    concurrent merge) is the caller's to log and retry or give up on.

    ``expected_head`` (a commit sha) pins the merge to that head via
    ``gh pr merge --match-head-commit`` (GitHub's ``expectedHeadOid``): if a push
    landed after the caller read/verified the head, GitHub REJECTS the merge atomically
    rather than merging the newer, unreviewed commit. This is the race-free other half
    of the review gate's last-moment head-pin check (#323/#347) — the caller's own
    read-then-compare closes the gate on a stale pin, but only ``--match-head-commit``
    makes the merge itself refuse a head that moved in the window between that read and
    this call. Empty = no constraint (the historical behavior, for the unpinned /
    grandfathered / gate-off paths that have no verified head to pin to).

    Deliberately NOT ``--delete-branch``: gh deletes the LOCAL branch too, and
    ``feat/<fid>`` is checked out in the feature's worktree, so the merge landed and
    then gh exited non-zero on the local delete — a successful merge read as a refusal
    (2026-08-20, bd-p9q/bd-wrl). The remote branch goes via ``delete_remote_branch``
    once the board has read MERGED; the worktree is reaped there too."""
    flag = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}.get(str(method).lower(), "--squash")
    args = ["pr", "merge", pr_url, flag]
    if expected_head:
        args += ["--match-head-commit", expected_head]
    rc, out, err = await _gh(*args, cwd=cwd, timeout=120)
    detail = (err or out or "").strip()
    return rc == 0, detail


# ``close_pr`` / ``close_pr_sync`` detail values for a PR that needed NO close — the
# caller's bead note must say "already merged", never "close it by hand" on a merged PR.
PR_ALREADY_MERGED = "already merged"
PR_ALREADY_CLOSED = "already closed"
_PR_ALREADY = {"MERGED": PR_ALREADY_MERGED, "CLOSED": PR_ALREADY_CLOSED}


async def close_pr(pr_url: str, *, comment: str, cwd: str = ".") -> tuple[bool, str]:
    """Close an open PR with a comment (``gh pr close --comment``) — the operator-
    cancel edge (#211): a cancelled card must not leave an open PR nobody owns.

    Reads the PR's state FIRST: a ``MERGED`` / ``CLOSED`` PR is left alone and reported
    as ``(True, PR_ALREADY_MERGED | PR_ALREADY_CLOSED)`` — a blind ``gh pr close`` on a
    merged PR fails, and "close it by hand" on merged work is the wrong note. Otherwise
    ``(True, "")`` on a close, ``(False, detail)`` on a gh failure / timeout — never
    raises into the loop."""
    try:
        already = _PR_ALREADY.get(await pr_state(pr_url, cwd=cwd))
        if already:
            return True, already
        rc, out, err = await _gh("pr", "close", pr_url, "--comment", comment, cwd=cwd, timeout=60)
    except Exception as exc:  # noqa: BLE001 — best-effort
        return False, str(exc)
    return rc == 0, "" if rc == 0 else (err or out or "").strip()


def _gh_sync(*args: str, cwd: str, timeout: float) -> tuple[int, str, str]:
    """``_gh`` for a sync caller (a worker thread with no event loop). Raises on a
    missing gh / timeout / bad cwd — the callers wrap it."""
    proc = subprocess.run(["gh", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


def close_pr_sync(pr_url: str, *, comment: str, cwd: str = ".", timeout: float = 60) -> tuple[bool, str]:
    """``close_pr`` for a SYNC caller (the ``board_cancel_feature`` tool runs in a
    worker thread with no event loop of its own). Same contract: ``(ok, detail)``
    with the same ``PR_ALREADY_*`` skip for a merged/closed PR, never raises."""
    try:
        rc, out, _err = _gh_sync("pr", "view", pr_url, "--json", "state", "--jq", ".state", cwd=cwd, timeout=timeout)
        already = _PR_ALREADY.get(out.strip()) if rc == 0 else None
        if already:
            return True, already
        rc, out, err = _gh_sync("pr", "close", pr_url, "--comment", comment, cwd=cwd, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 — missing gh, timeout, bad cwd
        return False, str(exc)
    return rc == 0, "" if rc == 0 else (err or out or "").strip()


async def delete_remote_branch(repo: str, branch: str) -> bool:
    """Best-effort ``git push origin --delete <branch>`` — the remote half of the
    merged feature's cleanup. False on any failure (already gone, protected, offline);
    never raises. Touches no local ref, so a worktree holding the branch is fine."""
    try:
        rc, _o, _e = await _git(repo, "push", "origin", "--delete", branch, timeout=60)
    except Exception:  # noqa: BLE001
        return False
    return rc == 0


REFRESH_CONTENT_ERROR = "refresh would change the PR's content: "


async def rebase_onto_base(
    repo: str, branch: str, base: str, *, root: str = ".worktrees", expected_head: str = ""
) -> tuple[str, str]:
    """Refresh the PR in a throwaway DETACHED worktree. Merge base into any
    branch with its own merges: a plain rebase drops fixes made in those commits.
    Only linear branches are rebased and force-pushed with a lease. Returns:

    - ``("clean", "")``       — refreshed + pushed; the PR is fresh against base again
    - ``("conflict", files)`` — the refresh hit conflicts (aborted; remote untouched)
    - ``("error", msg)``      — content mismatch or infra failure (fetch / worktree / push)

    DETACHED (``origin/<branch>`` at a detached HEAD) so it never collides with the
    feature's own checked-out ``feat-<id>`` worktree — a branch can't be checked out
    twice."""
    rel = os.path.join(root, f".rebase-{branch.replace('/', '-')}")
    path = os.path.join(repo, rel)
    await _git(repo, "worktree", "remove", "--force", rel)  # clear a stale leftover
    rc, _o, err = await _git(repo, "fetch", "origin", base, branch, timeout=120)
    if rc != 0:
        return ("error", f"fetch failed: {err.strip()[:200]}")
    # Another fetch can move the shared tracking refs. Use the same two commits
    # for the history check, the refresh and the explicit lease.
    try:
        head = await _git_required(repo, "rev-parse", "--verify", f"origin/{branch}")
        if expected_head and head != expected_head:
            return ("error", "PR head moved before refresh")
        base_sha = await _git_required(repo, "rev-parse", "--verify", f"origin/{base}")
        merges = await _git_required(repo, "rev-list", "--merges", "-1", f"{base_sha}..{head}")
    except WorktreeError as exc:
        return ("error", str(exc))
    rc, _o, err = await _git(repo, "worktree", "add", "--detach", "--force", rel, head, timeout=60)
    if rc != 0:
        return ("error", f"worktree add failed: {err.strip()[:200]}")
    try:
        if merges:
            rc, out, err = await _git(path, "merge", "--no-edit", "--no-ff", base_sha, timeout=180)
        else:
            rc, out, err = await _git(path, "-c", "rebase.autoStash=false", "rebase", base_sha, timeout=180)
        if rc != 0:
            _rc, files, _e = await _git(path, "diff", "--name-only", "--diff-filter=U")
            await _git(path, "merge" if merges else "rebase", "--abort")
            if merges and not files:
                return ("error", f"merge failed: {(err or out).strip()[:200]}")
            try:
                context = await prepare_integration(path, branch, base)
            except WorktreeError as exc:
                return ("error", str(exc))
            files = "\n".join(context["conflict_paths"]) or files
            return ("conflict", files.strip() or (out or err).strip()[:300])
        # A successful refresh can still drop edits. Only a conflicted merge
        # (exit 1) has no clean reference tree. Fail closed on tooling errors.
        rc, expected, err = await _git(path, "merge-tree", "--write-tree", head, base_sha, timeout=180)
        if rc == 0:
            expected = expected.strip()
            try:
                actual = await _git_required(path, "rev-parse", "--verify", "HEAD^{tree}")
                if actual != expected:
                    files = await _git_required(
                        path, "diff", "--name-only", "--ignore-submodules=none", expected, actual
                    )
                    return ("error", REFRESH_CONTENT_ERROR + files)
            except WorktreeError as exc:
                return ("error", str(exc))
        elif rc != 1:
            return ("error", f"merge-tree failed: {err.strip()[:200]}")
        lease = [] if merges else [f"--force-with-lease=refs/heads/{branch}:{head}"]
        rc, _o, err = await _git(path, "push", *lease, "origin", f"HEAD:{branch}", timeout=180)
        if rc != 0:
            return ("error", f"push failed: {err.strip()[:200]}")
        return ("clean", "")
    finally:
        await _git(repo, "worktree", "remove", "--force", rel)


async def origin_head_sha(repo: str, ref: str) -> str:
    """Fetch ``origin/<ref>`` and return its sha — ``""`` on any git failure (the
    caller's next poll retries; never raises into the loop on a plain non-zero
    exit). The merged-state verify (#131) reads this to decide whether base moved
    under an ``in_review`` PR since its verdict was last stamped."""
    rc, _o, _err = await _git(repo, "fetch", "origin", ref, timeout=120)
    if rc != 0:
        return ""
    rc, out, _err = await _git(repo, "rev-parse", f"origin/{ref}")
    return out.strip() if rc == 0 else ""


async def merged_state_worktree(repo: str, branch: str, base_sha: str, *, root: str = ".worktrees") -> tuple[str, str]:
    """Build the MERGED state — ``origin/<branch>`` tip + ``base_sha`` (the base
    commit the verdict will be stamped against, which the caller just fetched via
    ``origin_head_sha`` so it is locally reachable) — in a throwaway DETACHED
    worktree, with NO push: the branch, the PR, and its CI stay untouched (vs
    ``rebase_onto_base``, which pushes). Returns:

    - ``("merged", path)``    — the worktree holds the merged tree; the CALLER runs
      the gate there and must ``remove_worktree(repo, path)`` when done
    - ``("conflict", files)`` — the merge hit conflicts (worktree removed; a real
      conflict is the DIRTY/rebase edge's job, not a verdict)
    - ``("error", msg)``      — an infra failure (fetch / worktree add / merge tooling)

    DETACHED for the same reason as the rebase worktree: ``feat-<id>`` already has
    the branch checked out, and a branch can't be checked out twice. The merge
    commit is local scratch, so the committer identity is pinned inline (no reliance
    on the target repo's git config). ``node_modules`` is linked in like
    ``create_worktree`` so an npm/pnpm gate resolves deps instead of false-failing."""
    rel = os.path.join(root, f".verify-{branch.replace('/', '-')}")
    path = os.path.join(repo, rel)
    await _git(repo, "worktree", "remove", "--force", rel)  # clear a stale leftover
    rc, _o, err = await _git(repo, "fetch", "origin", branch, timeout=120)
    if rc != 0:
        return ("error", f"fetch failed: {err.strip()[:200]}")
    rc, _o, err = await _git(repo, "worktree", "add", "--detach", "--force", rel, f"origin/{branch}", timeout=60)
    if rc != 0:
        return ("error", f"worktree add failed: {err.strip()[:200]}")
    abspath = os.path.abspath(path)
    await asyncio.to_thread(link_node_modules, repo, abspath)
    rc, out, err = await _git(
        abspath,
        "-c",
        "user.name=project-board",
        "-c",
        "user.email=project-board@localhost",
        "merge",
        "--no-edit",
        base_sha,
        timeout=180,
    )
    if rc != 0:
        _rc, files, _e = await _git(abspath, "diff", "--name-only", "--diff-filter=U")
        await _git(abspath, "merge", "--abort")
        await _git(repo, "worktree", "remove", "--force", rel)
        return ("conflict", files.strip() or (out or err).strip()[:300])
    return ("merged", abspath)


# Appended when ``pr_diff`` had to cut the diff. Callers that need the WHOLE diff to be
# sound — grounding a review finding's quote against it (#381) — test for this marker and
# decline rather than judging against a fragment: a quote missing from a truncated diff is
# indistinguishable from a quote that was never in the code.
DIFF_TRUNCATED_MARKER = "…(diff truncated)"

# The prompt budget for a carried diff — one source, so a caller re-cutting a diff it
# already fetched cannot drift from `pr_diff`'s own default.
PR_DIFF_MAX_CHARS = 4000


def truncate_diff(text: str, max_chars: int) -> str:
    """``text`` capped at ``max_chars``, marked when it was actually cut."""
    return text if len(text) <= max_chars else text[:max_chars] + f"\n{DIFF_TRUNCATED_MARKER}"


async def pr_diff(pr_url: str, *, cwd: str = ".", max_chars: int = PR_DIFF_MAX_CHARS) -> str:
    """The PR's unified diff, truncated — the prior attempt's actual work, carried
    into the next (escalated) re-dispatch's prompt so a stronger coder FIXES the
    specific code that failed CI instead of re-deriving from scratch (fresh-both
    keeps a fresh session, but the lesson travels). Best-effort: "" on any gh error.

    ``max_chars`` is a PROMPT budget, not a correctness one. Pass a large cap when the
    caller needs the diff to be complete (see ``DIFF_TRUNCATED_MARKER``)."""
    rc, out, _err = await _gh_read(_gh("pr", "diff", pr_url, cwd=cwd))
    if rc != 0 or not out.strip():
        return ""
    return truncate_diff(out.strip(), max_chars)


def _is_blocking_check(c: dict) -> bool:
    """Whether this check's state should gate the feature — i.e. whether a FAILURE
    here is worth bouncing the feature back to the coder.

    Required checks (branch protection) and GitHub Actions runs are blocking; a
    third-party ADVISORY signal — CodeRabbit, coverage bots, the QA panel — is NOT, so
    its red must never burn a coder run on a signal we can't fix (bd-1zp).

    **Advisory does not imply the commit-status API.** The original rule was
    ``__typename != "StatusContext"``, i.e. every check RUN gates. That assumed
    third parties all publish through the legacy status API, and GitHub Apps do not:
    an App publishes through the Checks API, so its advisory verdict arrives as a
    ``CheckRun`` and gated the board. That is how the ``QA panel`` run from the
    ``protoreview`` App — not required on ``main``, and unfixable by a coder because it
    reports UNRESOLVED REVIEW THREADS rather than anything in the diff — bounced cards
    into escalation and terminal blocks (bd-zrfv burned 5 attempts, bd-sldt 2).

    The discriminator is ``workflowName``: a GitHub Actions run always carries the
    workflow it came from, and an App's check run carries an empty one. Verified against
    a live rollup — all 20 Actions runs populated it; the App's ``QA panel`` was the lone
    ``""``.

    ``isRequired`` still overrides everything: a check the repo marks required gates
    whatever published it. (Note ``gh`` frequently reports ``isRequired: null`` even for
    genuinely required checks, so it can promote but never demote.)

    Conservative default: any shape we do not positively recognise — an older ``gh`` that
    omits ``__typename`` or ``workflowName`` — stays blocking, so a real failure is never
    silently dropped."""
    if c.get("isRequired") is True:
        return True
    typename = str(c.get("__typename") or "")
    if typename == "StatusContext":
        return False
    # Only demote a check run we can positively identify as non-Actions: the key must be
    # present AND empty. A missing key means an older `gh` we cannot judge — stay blocking.
    if typename == "CheckRun" and "workflowName" in c:
        return bool(str(c.get("workflowName") or "").strip())
    return True


# The rollup conclusions that read as a FAILED check (shared by ``pr_ci_status`` and
# ``failed_ci_run_ids`` so "failing" means the same thing to the bounce and the rerun).
_CI_FAIL = frozenset({"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"})


def _ci_conclusion(c: dict) -> str:
    # GH Actions checks carry `conclusion` (+ `status` while running); legacy
    # status contexts carry `state`. Normalize to an upper-case token.
    return str(c.get("conclusion") or c.get("status") or c.get("state") or "").upper()


async def pr_ci_status(pr_url: str, *, cwd: str = ".", log_chars: int = 3000) -> tuple[str, str]:
    """The PR's CI rollup → ``("passing" | "failing" | "pending" | "none", summary)``.

    The closed-loop verify edge: the reconcile poll uses this to bounce a feature
    whose checks FAILED back to the coder with the failure as feedback (vs the old
    behavior — a red PR sat in_review forever). Best-effort: any ``gh`` failure
    returns ``("none", "")`` so the caller just leaves the PR alone (never raises
    into the loop). For a failing rollup, ``summary`` names the failing checks and,
    best-effort, includes a truncated excerpt of the first failing run's log so the
    coder can actually fix it (edit-only — it can't re-run the checks itself).

    Only BLOCKING checks (required checks + GitHub Actions runs, see
    ``_is_blocking_check``) decide the rollup. A red third-party ADVISORY status
    (CodeRabbit, a coverage bot) is ignored — it can't gate the merge, so it must not
    trigger a CI-bounce; the rollup reads ``passing`` when every blocking check is green
    even while an advisory one is red (bd-1zp)."""
    rc, out, _err = await _gh_read(
        _gh("pr", "view", pr_url, "--json", "statusCheckRollup", "--jq", ".statusCheckRollup", cwd=cwd)
    )
    if rc != 0 or not out.strip():
        return "none", ""
    try:
        checks = json.loads(out) or []
    except json.JSONDecodeError:
        return "none", ""
    if not checks:
        return "none", ""

    _FAIL = _CI_FAIL
    _PENDING = {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED", "EXPECTED", ""}
    _conclusion = _ci_conclusion

    def _name(c: dict) -> str:
        return str(c.get("name") or c.get("context") or c.get("workflowName") or "check")

    # Only checks that actually gate the merge count — a red advisory status is dropped
    # here so it can neither read as `failing` nor hold the rollup `pending`.
    gating = [c for c in checks if _is_blocking_check(c)]
    failing = [c for c in gating if _conclusion(c) in _FAIL]
    if not failing:
        pending = [c for c in gating if _conclusion(c) in _PENDING and _conclusion(c) != "SUCCESS"]
        # SUCCESS/NEUTRAL/SKIPPED all count as not-blocking → passing once nothing pends.
        return ("pending", "") if pending else ("passing", "")

    lines = [f"- {_name(c)}: {_conclusion(c)}" for c in failing]
    summary = "Failing checks:\n" + "\n".join(lines)
    # Best-effort: pull the first failing GH-Actions run's failed-step log so the
    # coder sees the actual error, not just the check name.
    detail_url = next((str(c.get("detailsUrl") or "") for c in failing if c.get("detailsUrl")), "")
    run_id = ""
    if "/actions/runs/" in detail_url:
        run_id = detail_url.split("/actions/runs/", 1)[1].split("/", 1)[0]
    if run_id.isdigit():
        lrc, lout, _le = await _gh_read(_gh("run", "view", run_id, "--log-failed", cwd=cwd, timeout=60))
        if lrc == 0 and lout.strip():
            summary += f"\n\nFailing log (truncated):\n{lout.strip()[-log_chars:]}"
    return "failing", summary


# ── #487: rerun a red PR's failed Actions jobs once before a coder fix round ────────
# A red check is not always the code's fault: a flaky e2e, a runner that died, a registry
# that timed out. Spending a coder fix round on one burns a model run and a same-tier budget
# unit on a diff that was fine (protoAgent#3736 needed a hand rerun). So the CI reconcile
# asks GitHub to rerun the failed jobs ONCE per head first, and bounces only if the rerun
# fails again. The run ids ride each Actions check's ``detailsUrl``
# (``https://github.com/<owner>/<repo>/actions/runs/<id>/job/<job>``); a non-Actions status
# has none, and there is nothing to rerun.
_ACTIONS_RUN_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/actions/runs/(\d+)")
# What `gh run rerun` says for a run whose other jobs haven't finished (lower-cased match):
# "run <id> cannot be rerun; This workflow is already running".
_RUN_STILL_RUNNING = "workflow is already running"
_PR_SLUG_RE = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pull/\d+")


def failed_ci_run_ids(checks) -> list[tuple[str, str]]:
    """``(owner/repo, run_id)`` for every GitHub Actions run behind a FAILED blocking check
    in a ``statusCheckRollup``, deduplicated in rollup order (one workflow run carries many
    jobs, and ``gh run rerun --failed`` reruns all of a run's failed jobs at once). Pure: the
    rollup read is the caller's, so the rerun below can also be pointed at known run ids.
    A failed check with no Actions ``detailsUrl`` (a legacy status, a third-party check)
    contributes nothing."""
    out: list[tuple[str, str]] = []
    for c in checks or []:
        if not isinstance(c, dict) or not _is_blocking_check(c) or _ci_conclusion(c) not in _CI_FAIL:
            continue
        m = _ACTIONS_RUN_RE.search(str(c.get("detailsUrl") or ""))
        if m and (m.group(1), m.group(2)) not in out:
            out.append((m.group(1), m.group(2)))
    return out


async def rerun_failed_ci(
    pr_url: str = "",
    *,
    cwd: str = ".",
    run_ids: Iterable[str] | None = None,
    slug: str = "",
    busy: list[str] | None = None,
) -> list[str]:
    """Rerun the failed jobs of a PR's failing GitHub Actions runs (#487) —
    ``gh run rerun <id> --failed`` per run — and return the run ids GitHub accepted.

    With ``run_ids`` the rollup read is skipped and exactly those runs are rerun (in
    ``slug``, else the repo ``cwd`` resolves to). That is the seam the real-GitHub tier
    drives against a pinned, deliberately failed fixture run; the loop passes the PR.

    Best-effort, never raises into the loop: an unreadable rollup, no Actions run behind the
    failures, or a ``gh`` refusal (no ``actions: write``, a run already rerunning, a run too
    old to rerun) is logged and that run is left out, so ``[]`` means "nothing was rerun" and
    the caller bounces the card as it did before #487.

    A run GitHub refuses because it is STILL RUNNING (a fast job failed while its siblings
    finish — ``gh`` says "This workflow is already running") is not a refusal to rerun, only
    "not yet": its id goes into ``busy`` when the caller passes a list, so the caller can
    wait a pass instead of spending a fix round on a run it never got to rerun."""
    if run_ids is None:
        try:
            rc, out, err = await _gh(
                "pr", "view", pr_url, "--json", "statusCheckRollup", "--jq", ".statusCheckRollup", cwd=cwd
            )
        except (WorktreeError, OSError) as exc:
            log.warning("[project_board] rerun_failed_ci: reading %s's checks failed: %s", pr_url, exc)
            return []
        if rc != 0:
            log.warning("[project_board] rerun_failed_ci: reading %s's checks failed: %s", pr_url, err.strip()[:200])
            return []
        try:
            checks = json.loads(out or "[]") or []
        except json.JSONDecodeError:
            return []
        m = _PR_SLUG_RE.search(pr_url or "")
        targets = [(s or (m.group(1) if m else ""), rid) for s, rid in failed_ci_run_ids(checks)]
    else:
        targets = [(slug, str(r).strip()) for r in run_ids if str(r).strip().isdigit()]
    reran: list[str] = []
    for run_slug, rid in targets:
        args = ["run", "rerun", rid, "--failed"] + (["-R", run_slug] if run_slug else [])
        try:
            rc, out, err = await _gh(*args, cwd=cwd, timeout=60)
        except (WorktreeError, OSError) as exc:
            log.warning("[project_board] rerun_failed_ci: gh run rerun %s failed: %s", rid, exc)
            continue
        if rc != 0:
            why = (err or out).strip()
            if busy is not None and _RUN_STILL_RUNNING in why.lower():
                busy.append(rid)
                continue
            log.warning("[project_board] rerun_failed_ci: gh run rerun %s refused: %s", rid, why[:200])
            continue
        reran.append(rid)
    return reran


# ── #347's App-only check-run seam removed (bd-doo0) ─────────────────────────────────
# #347 published the review-gate verdict as a GitHub CHECK RUN (post_review_check /
# read_review_check / _existing_review_check_id). ``POST /check-runs`` requires a GitHub App
# INSTALLATION token, so under the board's user/PAT ``gh`` credential that path ALWAYS 403s
# ("You must authenticate via a GitHub App") — no token scope can make it succeed. #354 moved
# publication + readback to the PAT-compatible COMMIT STATUS seam below; the dead check-run
# helpers (and their mock-only tests) are removed so nothing can reintroduce a publisher that
# is structurally unavailable under the deployed credential model. #512 then split the board's
# OWN verdict onto ``GATE_STATUS_CONTEXT`` below so it can never be read back as the panel's.


# ── #354 / #512: PAT-compatible commit-status publication of the review-gate verdict ──────
# #347 published the verdict as a GitHub CHECK RUN, but ``POST /check-runs`` requires a
# GitHub App INSTALLATION token: under the board's user/PAT ``gh`` credential it ALWAYS
# 403s ("You must authenticate via a GitHub App"), so that path is structurally inert here
# — no token scope can make it succeed. A COMMIT STATUS (``POST /repos/{repo}/statuses/{sha}``)
# is the PAT-compatible signal: a user/PAT token with ``repo`` scope can create it, it is
# pinned to an immutable commit exactly like a check run, and it surfaces on the PR as the
# same merge-relevant rollup.
#
# #354 first wrote this under the historical ``QA panel`` name. That COLLIDED with the external
# review panel's own ``QA panel`` App check run (careercoach#17, #512): the board wrote a FAIL
# status there, then #323's trusted-PASS adoption read it back as though it were the panel's
# verdict and trusted the board's own earlier FAIL ("fail closed" on a head the panel had
# PASSed). #512 gives the board's OWN gate its own ``GATE_STATUS_CONTEXT``; the board writes
# and reads ONLY that. The board's status is a record of ITS verdict, NEVER evidence of the
# external panel's — the panel's PASS lives in its marker review (see ``external_review``), and
# #323's adoption reads that, not a commit status. ``REVIEW_STATUS_CONTEXT`` is retained only
# as the historical ``QA panel`` name an older board wrote under; nothing the board writes uses
# it any more.
GATE_STATUS_CONTEXT = "board/review-gate"
REVIEW_STATUS_CONTEXT = "QA panel"

# GitHub commit-status ``state`` values (the merge-relevant ones the gate uses). An unknown
# value is coerced to ``error`` so a caller typo can never make gh reject the POST and drop
# the verdict entirely (the check-run publisher's ``neutral`` coercion, one layer down).
_STATUS_STATES = frozenset({"success", "failure", "error", "pending"})
# GitHub caps a commit status ``description`` at 140 chars; truncate so a long verdict line
# never makes the whole post fail. The full findings ride the PR comment, not the status.
_STATUS_DESCRIPTION_MAX = 140

# The one board-authored PR comment carrying the blocking verdict's full findings (#354) is
# tagged with this hidden marker, so a re-post UPDATES it in place instead of stacking a new
# comment every reconcile tick (idempotency, r4). One marked comment per PR.
REVIEW_COMMENT_MARKER = "<!-- project-board:review-gate -->"

_PR_URL_RE = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)")


def _parse_pr(pr_url: str) -> tuple[str, str]:
    """``(repo_slug, number)`` from a GitHub PR url, or ``("", "")``. worktree.py's own
    parser — ``loop._parse_pr_url`` lives one layer up (the loop imports worktree, not the
    reverse), so the PR-comment/status helpers here can't borrow it."""
    m = _PR_URL_RE.search(pr_url or "")
    return (m.group(1), m.group(2)) if m else ("", "")


async def post_review_status(
    repo_slug: str,
    head_sha: str,
    *,
    state: str,
    description: str,
    target_url: str = "",
    context: str = GATE_STATUS_CONTEXT,
    cwd: str = ".",
) -> bool:
    """Publish the in-loop review gate's verdict as a PAT-compatible COMMIT STATUS pinned to
    ``head_sha`` (#354) — ``POST /repos/{slug}/statuses/{sha}``. Unlike #347's check run
    (which needs a GitHub App token and 403s under the board's user/PAT credential), a commit
    status is creatable by any token carrying ``repo``/``statuses:write`` scope, so this is
    the endpoint that actually lands the verdict where the PR is reviewed. Returns True on a
    landed POST, False otherwise; NEVER raises into the loop (the bead comment stays the
    durable audit record).

    Head-safe (#328): an empty ``repo_slug`` or ``head_sha`` means the head the gate reviewed
    is unknown, so NOTHING is posted — a verdict must never land against a head the gate did
    not examine. That missing-head skip is the CALLER's to log (distinct from a permission/API
    refusal, #354 r7); this returns False without shelling gh. ``state`` is one of
    ``_STATUS_STATES`` (an unknown value degrades to ``error``); ``description`` is truncated
    to GitHub's 140-char cap; a ``target_url`` (the stable PR link) is attached when given.

    Owns the board's ``board/review-gate`` context by default (#512) — the board's OWN verdict,
    kept apart from the external panel's ``QA panel`` App check so the #323 adoption can never
    read it back as the panel's PASS. Idempotent by construction (r4): a commit status is keyed
    by ``(context, sha)`` — re-posting the same context on the same commit SUPERSEDES the prior
    state in the PR's combined rollup, so a reconcile/retry of the same verdict reconciles the
    single ``board/review-gate`` signal rather than stacking duplicate records."""
    if not repo_slug or not head_sha:
        return False
    if state not in _STATUS_STATES:
        state = "error"
    description = (description or "")[:_STATUS_DESCRIPTION_MAX]
    fields = ["-f", f"state={state}", "-f", f"context={context}", "-f", f"description={description}"]
    if target_url:
        fields += ["-f", f"target_url={target_url}"]
    args = ["api", "--method", "POST", f"/repos/{repo_slug}/statuses/{head_sha}", *fields]
    try:
        rc, _out, err = await _gh(*args, cwd=cwd)
    except WorktreeError as exc:
        log.warning("[project_board] review status post timed out for %s@%s: %s", repo_slug, head_sha[:12], exc)
        return False
    if rc != 0:
        # A publication PERMISSION/API refusal (no `statuses:write`, an App-only token, a
        # network blip) — logged here, distinct from the caller's missing-head skip (#354 r7).
        log.warning(
            "[project_board] review status post failed (%s@%s): %s",
            repo_slug,
            head_sha[:12],
            (err or "").strip()[:200],
        )
        return False
    return True


# Tri-state outcome of a review-gate commit-status read (#512). The strictest-verdict veto in
# #323's adoption MUST tell a PROVEN-ABSENT status apart from an UNREADABLE one: a CLEAN read
# that simply found no status of the context means the gate never ran this head (adoption may
# proceed), whereas a ``gh`` error / timeout / malformed / ambiguous response means the read
# ITSELF failed and NOTHING can be proven (fail closed — never mistake it for "the gate never
# ran" and promote a head the gate may have FAILED). The plain ``read_review_status`` collapses
# both to ``None``; callers that must distinguish them read ``read_review_status_result``.
STATUS_READ_PRESENT = "present"  # a single status of the context is proven for the head
STATUS_READ_ABSENT = "absent"  # a clean read proved NO status of the context exists for the head
STATUS_READ_UNREADABLE = "unreadable"  # the read itself failed — ambiguous / malformed / gh error


async def read_review_status_result(
    repo_slug: str,
    head_sha: str,
    *,
    context: str = GATE_STATUS_CONTEXT,
    cwd: str = ".",
) -> tuple[str, dict | None]:
    """Read back a head-pinned COMMIT STATUS (#354, the PAT-compatible successor to #347's
    ``read_review_check``) as a TRI-STATE so a caller can tell a PROVEN-ABSENT status apart from
    an UNREADABLE one (#512). Defaults to the board's OWN ``board/review-gate`` context: this
    reads what the board ITSELF published, NEVER the external panel's verdict. #323's trusted-PASS
    adoption uses it only as the strictest-verdict VETO (``_reconcile_trusted_qa_pass`` reads this
    gate status to refuse promoting a head its own gate FAILED) — the PASS signal is the external
    panel's marker review, read via ``external_review.evaluate``, not any status.

    Returns ``(outcome, status)`` where ``outcome`` is one of:

    * ``STATUS_READ_PRESENT`` — exactly one status of ``context`` exists for ``head_sha``;
      ``status`` is ``{"state": str, "head_sha": str, "passed": bool}`` (``passed`` is
      ``state == "success"``, so a completed NON-success is a real recorded verdict, not absence).
    * ``STATUS_READ_ABSENT`` — a CLEAN read PROVED no status of ``context`` exists for the head
      (the gate never ran it). ``status`` is ``None``. The veto treats this as "no gate verdict".
    * ``STATUS_READ_UNREADABLE`` — the read could not be trusted: an empty slug/head, a ``gh``
      error, malformed/non-list JSON, or (the defensive case the combined endpoint should
      preclude) MORE THAN ONE match. ``status`` is ``None``. The veto must FAIL CLOSED on this —
      a transient read failure must never be mistaken for ``ABSENT`` and promote a head the gate
      may have FAILED (the careercoach#17 regression, #512).

    Reads the COMBINED status of the commit (``GET /repos/{slug}/commits/{sha}/status``, jq'd to
    ``.statuses``): GitHub collapses that to ONE latest status per context, so a match is
    unambiguous by construction — there is never a stale earlier state of the same context racing
    the current one, and a legacy ``QA panel`` status an older board left is simply a DIFFERENT
    context that this read (defaulting to ``board/review-gate``) never matches. The endpoint is
    head-scoped by the URL, so a status it returns IS for ``head_sha`` (the currency invariant of
    #328). Never raises into the loop."""
    if not repo_slug or not head_sha:
        return (STATUS_READ_UNREADABLE, None)  # can't name a repo/commit → can't PROVE absence
    try:
        rc, out, _err = await _gh_read(
            _gh("api", f"/repos/{repo_slug}/commits/{head_sha}/status", "--jq", ".statuses", cwd=cwd)
        )
    except WorktreeError:
        return (STATUS_READ_UNREADABLE, None)
    if rc != 0 or not out.strip():
        return (STATUS_READ_UNREADABLE, None)
    try:
        statuses = json.loads(out)
    except json.JSONDecodeError:
        return (STATUS_READ_UNREADABLE, None)
    if not isinstance(statuses, list):
        return (STATUS_READ_UNREADABLE, None)
    matched = [s for s in statuses if isinstance(s, dict) and s.get("context") == context]
    if len(matched) == 0:
        return (STATUS_READ_ABSENT, None)  # a CLEAN read proved no status of the context
    if len(matched) != 1:
        return (STATUS_READ_UNREADABLE, None)  # defensively ambiguous → fail closed, not "absent"
    state = matched[0].get("state")
    if not isinstance(state, str) or not state:
        return (STATUS_READ_UNREADABLE, None)  # malformed → fail closed, not "absent"
    return (STATUS_READ_PRESENT, {"state": state, "head_sha": head_sha, "passed": state == "success"})


async def read_review_status(
    repo_slug: str,
    head_sha: str,
    *,
    context: str = GATE_STATUS_CONTEXT,
    cwd: str = ".",
) -> dict | None:
    """Back-compat ``dict | None`` view over ``read_review_status_result`` (#354): the recorded
    verdict for ``head_sha`` as ``{"state": str, "head_sha": str, "passed": bool}``, or ``None``
    when no status of ``context`` can be PROVEN for that exact head. Defaults to the board's OWN
    ``board/review-gate`` context (#512): what the board ITSELF published, NEVER the external
    panel's verdict.

    Fails CLOSED to ``None`` — so a caller can never act on a signal it could not read cleanly
    (#354 r5) — on an empty slug/head, a ``gh`` error, malformed/non-list JSON, NO status of
    ``context``, or MORE THAN ONE match. This collapses a PROVEN-ABSENT status and an UNREADABLE
    one to the SAME ``None``; a caller that must tell them apart (the #323 strictest-verdict veto,
    which has to fail closed on an unreadable gate status but may proceed on a proven-absent one)
    reads ``read_review_status_result`` directly. Never raises into the loop."""
    _outcome, status = await read_review_status_result(repo_slug, head_sha, context=context, cwd=cwd)
    return status


async def pr_review_state(pr_url: str, *, cwd: str = ".") -> dict | None:
    """The PR's state, head, reviews and head-commit check rollup in ONE read (#473) —
    ``gh pr view --json state,headRefOid,reviews,statusCheckRollup`` — for the PR
    reconcile's state edge and the external QA panel's verdict (``external_review.evaluate``
    judges it). One call per card per poll, and the head the reviews and checks are judged
    against is the head they were read with.

    Returns the parsed object, or ``None`` when ``gh`` fails, times out or answers with
    something that is not a JSON object carrying a head. Never raises into the loop: an
    unreadable review state is simply not a FAIL, and the reconcile carries on as before."""
    try:
        rc, out, _err = await _gh_read(
            _gh("pr", "view", pr_url, "--json", "state,headRefOid,reviews,statusCheckRollup", cwd=cwd)
        )
    except (WorktreeError, OSError):  # a timeout, no `gh`, a cwd that is gone
        return None
    if rc != 0 or not out.strip():
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not str(data.get("headRefOid") or "").strip():
        return None
    return data


# A PR's unresolved review threads are read BOUNDED (#495): at most this many threads, each
# thread's first-comment body capped, so one noisy PR (or one essay-length bot comment) cannot
# blow the prompt/log budget or the gh round-trip.
PR_REVIEW_THREADS_MAX = 100
PR_THREAD_BODY_CHARS = 2000

_REVIEW_THREADS_QUERY = (
    "query($owner:String!,$repo:String!,$number:Int!,$first:Int!){"
    "repository(owner:$owner,name:$repo){"
    "pullRequest(number:$number){"
    "reviewThreads(first:$first){nodes{"
    "isResolved isOutdated path line "
    "comments(first:1){nodes{author{login} path originalLine body originalCommit{oid}}}"
    "}}}}}"
)


async def pr_unresolved_threads(
    pr_url: str, *, cwd: str = ".", first: int = PR_REVIEW_THREADS_MAX
) -> list[dict] | None:
    """The PR's UNRESOLVED review threads (#495), read bounded via ``gh api graphql`` —
    ``[{author, path, line, body, commit, isOutdated}, …]``, one entry per thread GitHub reports
    ``isResolved=false``, carrying the thread's first comment's author login, file, line and
    body. At most ``first`` threads; each body capped at ``PR_THREAD_BODY_CHARS``.

    Returns ``None`` when the read is UNKNOWN — a ``gh`` timeout, a non-zero exit, an
    unparseable / error payload, or a url with no repo/number — NEVER ``[]``. "No unresolved
    threads" and "could not read the threads" must not be conflated: a timed-out read read as
    ``[]`` would look like a clean PR and let a merge through (the #495 fail-safe). ``[]`` means
    the read SUCCEEDED and there genuinely are none. Never raises into the loop."""
    repo_slug, number = _parse_pr(pr_url)
    owner, _, repo = (repo_slug or "").partition("/")
    if not owner or not repo or not number:
        return None
    try:
        rc, out, _err = await _gh_read(
            _gh(
                "api",
                "graphql",
                "-f",
                f"query={_REVIEW_THREADS_QUERY}",
                "-F",
                f"owner={owner}",
                "-F",
                f"repo={repo}",
                "-F",
                f"number={number}",
                "-F",
                f"first={max(1, int(first))}",
                cwd=cwd,
            )
        )
    except (WorktreeError, OSError):  # a timeout, no `gh`, a cwd that is gone
        return None
    if rc != 0 or not out.strip():
        return None
    try:
        data = json.loads(out)
        nodes = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    except (json.JSONDecodeError, KeyError, TypeError):
        # A GraphQL error payload (rc 0, but `data.…` is null / absent) reads as UNKNOWN, not
        # as "no threads" — the same fail-safe as a non-zero exit.
        return None
    if not isinstance(nodes, list):
        return None
    threads: list[dict] = []
    for node in nodes:
        if not isinstance(node, dict) or node.get("isResolved"):
            continue
        comments = ((node.get("comments") or {}).get("nodes")) or []
        first_comment = comments[0] if comments and isinstance(comments[0], dict) else {}
        line = node.get("line")
        if line in (None, ""):
            line = first_comment.get("originalLine")
        threads.append(
            {
                "commit": str((first_comment.get("originalCommit") or {}).get("oid") or ""),
                "isOutdated": node.get("isOutdated"),
                "author": str((first_comment.get("author") or {}).get("login") or ""),
                "path": str(node.get("path") or first_comment.get("path") or ""),
                "line": line,
                "body": str(first_comment.get("body") or "")[:PR_THREAD_BODY_CHARS],
            }
        )
    return threads


async def _find_marked_comment(repo_slug: str, number: str, marker: str, *, cwd: str) -> tuple[str, str]:
    """The ``(id, body)`` of the board's marked PR comment (the one whose body contains
    ``marker``), or ``("", "")`` when none exists or the list can't be read — the caller then
    CREATEs. Best-effort; never raises. ``--paginate`` so a long comment thread doesn't hide
    the marked comment past the first page and cause a duplicate post."""
    try:
        rc, out, _err = await _gh_read(
            _gh("api", "--paginate", f"/repos/{repo_slug}/issues/{number}/comments", cwd=cwd)
        )
    except WorktreeError:
        return "", ""
    if rc != 0 or not out.strip():
        return "", ""
    try:
        comments = json.loads(out)
    except json.JSONDecodeError:
        return "", ""
    if not isinstance(comments, list):
        return "", ""
    for c in comments:
        if isinstance(c, dict) and marker in str(c.get("body") or ""):
            return str(c.get("id") or ""), str(c.get("body") or "")
    return "", ""


async def marked_pr_comment_created_at(pr_url: str, marker: str, *, cwd: str = ".") -> str | None:
    """Durable summon time: empty means absent, None means unreadable/unknown.

    Unlike the best-effort posting lookup, an outage must never authorize another
    summon or count as evidence that recovery ran. Read all pages for old summons.
    """
    repo_slug, number = _parse_pr(pr_url)
    if not repo_slug or not number:
        return None
    try:
        rc, out, _err = await _gh_read(
            _gh("api", "--paginate", f"/repos/{repo_slug}/issues/{number}/comments", cwd=cwd)
        )
        if rc != 0:
            return None
        comments = json.loads(out)
        if not isinstance(comments, list):
            return None
        for comment in comments:
            if isinstance(comment, dict) and marker in str(comment.get("body") or ""):
                return str(comment.get("created_at") or "") or None
        return ""
    except (WorktreeError, ValueError):
        return None


async def post_or_update_pr_comment(
    pr_url: str, body: str, *, marker: str = REVIEW_COMMENT_MARKER, cwd: str = "."
) -> bool:
    """Post — or idempotently UPDATE — a single board-authored PR comment identified by a hidden
    HTML ``marker`` (#354). The blocking review-gate verdict's full actionable findings go here
    so a human sees the rationale GitHub-side, while the bead comment stays the board's audit
    record. Returns True on a landed create/update (or an idempotent no-op), False otherwise;
    never raises into the loop.

    Idempotent per PR (r4): the existing marked comment is found and PATCHed in place, so a
    reconcile tick that re-renders the SAME findings does not spam a duplicate — and if the
    rendered body is byte-identical to what is already there, it is a no-op (no needless PATCH
    churn, no "misleading repeated record"). The marker is prepended to the posted body so the
    found/desired comparison is apples-to-apples. An unparseable url (no PR number / repo slug)
    posts nothing → False."""
    repo_slug, number = _parse_pr(pr_url)
    if not repo_slug or not number:
        return False
    full = body if body.startswith(marker) else f"{marker}\n{body}"
    existing_id, existing_body = await _find_marked_comment(repo_slug, number, marker, cwd=cwd)
    if existing_id and existing_body == full:
        return True  # already exactly this comment — idempotent no-op, no PATCH
    if existing_id:
        args = ["api", "--method", "PATCH", f"/repos/{repo_slug}/issues/comments/{existing_id}", "-f", f"body={full}"]
    else:
        args = ["api", "--method", "POST", f"/repos/{repo_slug}/issues/{number}/comments", "-f", f"body={full}"]
    try:
        rc, _out, err = await _gh(*args, cwd=cwd)
    except WorktreeError as exc:
        log.warning("[project_board] review PR comment post timed out for %s#%s: %s", repo_slug, number, exc)
        return False
    if rc != 0:
        log.warning(
            "[project_board] review PR comment post failed (%s#%s): %s",
            repo_slug,
            number,
            (err or "").strip()[:200],
        )
        return False
    return True


async def pr_url_for_branch(branch: str, *, cwd: str = ".") -> str:
    """The URL of the PR whose head is ``branch``, or ``""`` if there is none — used
    by crash recovery to tell a feature that already opened a PR (and just needs
    adopting → in_review) from one that needs a fresh rebuild."""
    rc, out, _err = await _gh_read(_gh("pr", "view", branch, "--json", "url", "--jq", ".url", cwd=cwd))
    return out.strip() if rc == 0 else ""


async def repo_slug(*, cwd: str = ".") -> str:
    """The ``owner/name`` slug of the checkout's default GitHub repo — the repo a PR
    opened from here TARGETS — or ``""`` when it can't be resolved.

    Fails OPEN: a ``gh`` non-zero exit OR a ``WorktreeError`` (the timeout ``_gh``
    raises) returns ``""`` instead of propagating, so a caller (e.g. the PR-body
    source-issue stamp) that can't learn the target repo simply degrades rather than
    blocking the PR. This never raises into the loop."""
    try:
        rc, out, _err = await _gh_read(
            _gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner", cwd=cwd)
        )
    except WorktreeError:
        return ""
    return out.strip() if rc == 0 else ""


# ── release-freeze evidence (release_freeze.py) ─────────────────────────────────────
# Three reads, one per signal a repo can be mid-release by. Each RAISES WorktreeError when
# it cannot answer, so the freeze check can hold the merge on "don't know" (fail closed)
# rather than read an outage as "no release in flight".
_ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})


class SignalUnavailable(WorktreeError):
    """A freeze signal this credential cannot read (403 — e.g. a token without
    ``Actions: read``). Not "don't know whether a release is in flight": the OTHER signals
    still decide, and the operator is told once which one is blind (#457 review, M2)."""


def _forbidden(rc: int, out: str, err: str) -> bool:
    blob = (err or "") + (out or "").replace(" ", "")
    return rc != 0 and ("403" in blob or "Resourcenotaccessiblebyintegration" in blob or "Must have admin" in blob)


async def remote_branches(repo: str, patterns) -> list[str]:
    """The ``origin`` branch names matching any fnmatch ``patterns`` (e.g.
    ``prepare-release*``), via ``git ls-remote --heads origin`` — one network read, no
    local ref touched."""
    import fnmatch

    pats = [str(p) for p in patterns or () if str(p).strip()]
    if not pats:
        return []
    rc, out, err = await _git(repo, "ls-remote", "--heads", "origin", timeout=60)
    if rc != 0:
        raise WorktreeError(f"git ls-remote failed: {(err or out).strip()[:200]}")
    names = []
    for line in out.splitlines():
        _sha, _tab, ref = line.partition("\t")
        name = ref.strip().removeprefix("refs/heads/")
        if name and any(fnmatch.fnmatchcase(name, p) for p in pats):
            names.append(name)
    return sorted(names)


async def open_pr_heads(slug: str, patterns, *, cwd: str = ".") -> list[tuple[int, str]]:
    """``[(number, head_ref)]`` of the OPEN PRs in ``slug`` whose head branch matches any
    fnmatch ``patterns`` — one ``gh api`` page of up to 100 open PRs, newest first."""
    import fnmatch

    pats = [str(p) for p in patterns or () if str(p).strip()]
    if not pats:
        return []
    rc, out, err = await _gh("api", f"/repos/{slug}/pulls?state=open&per_page=100", cwd=cwd)
    if _forbidden(rc, out, err):
        raise SignalUnavailable(f"this gh credential cannot list {slug}'s pull requests (403)")
    if rc != 0:
        raise WorktreeError(f"open-PR list failed for {slug}: {(err or out).strip()[:200]}")
    try:
        prs = json.loads(out or "[]")
    except json.JSONDecodeError as exc:
        raise WorktreeError(f"open-PR list for {slug} was not JSON: {exc}") from exc
    hits = []
    for pr in prs if isinstance(prs, list) else []:
        head = str(((pr or {}).get("head") or {}).get("ref") or "")
        if head and any(fnmatch.fnmatchcase(head, p) for p in pats):
            hits.append((int(pr.get("number") or 0), head))
    return hits


async def active_workflow_runs(slug: str, workflow: str, *, cwd: str = ".") -> list[dict]:
    """The not-yet-completed runs (queued / in_progress / waiting …) of ``workflow`` (a
    file name like ``prepare-release.yml``, or its numeric id) in ``slug`` — ``[]`` when
    none are active OR the repo has no such workflow (a 404 is an answer, not an error:
    most repos have no release workflow, and that must never hold their merges)."""
    import urllib.parse

    wf = urllib.parse.quote(str(workflow).strip(), safe="")
    rc, out, err = await _gh("api", f"/repos/{slug}/actions/workflows/{wf}/runs?per_page=20", cwd=cwd)
    if rc != 0:
        if "404" in err or '"status":"404"' in out.replace(" ", ""):
            return []
        if _forbidden(rc, out, err):
            raise SignalUnavailable(
                f"this gh credential cannot read {slug}'s Actions runs (403 — the token lacks Actions: read)"
            )
        raise WorktreeError(f"workflow-run list failed for {slug}/{workflow}: {(err or out).strip()[:200]}")
    try:
        runs = (json.loads(out or "{}") or {}).get("workflow_runs") or []
    except (json.JSONDecodeError, AttributeError) as exc:
        raise WorktreeError(f"workflow-run list for {slug}/{workflow} was not JSON: {exc}") from exc
    return [
        {"id": r.get("id"), "status": r.get("status"), "url": r.get("html_url", "")}
        for r in runs
        if isinstance(r, dict) and str(r.get("status") or "") in _ACTIVE_RUN_STATUSES
    ]


async def untagged_release_head(slug: str, base: str, patterns, *, cwd: str = ".") -> str:
    """The gap between a release PR MERGING and its tag being pushed: ``base``'s head commit
    is a release commit (its subject matches a ``patterns`` glob, e.g. ``chore: release v*``)
    whose version tag does not exist yet. protoAgent deletes the merged ``prepare-release/*``
    branch at once, so the branch/PR signals go quiet exactly while the release workflow is
    still tagging and publishing from that commit. Returns the evidence sentence, or "".
    Raises SignalUnavailable on a 403, WorktreeError when it cannot answer."""
    import fnmatch

    pats = [str(p) for p in patterns or () if str(p).strip()]
    if not pats or not slug:
        return ""
    import urllib.parse

    ref = urllib.parse.quote(str(base or "main"), safe="")
    rc, out, err = await _gh("api", f"/repos/{slug}/commits/{ref}", cwd=cwd)
    if _forbidden(rc, out, err):
        raise SignalUnavailable(f"this gh credential cannot read {slug}'s commits (403)")
    if rc != 0:
        raise WorktreeError(f"head-commit read failed for {slug}@{base}: {(err or out).strip()[:200]}")
    try:
        head = json.loads(out or "{}")
    except json.JSONDecodeError as exc:
        raise WorktreeError(f"head-commit read for {slug} was not JSON: {exc}") from exc
    sha = str(head.get("sha") or "")
    subject = str(((head.get("commit") or {}).get("message") or "")).split("\n", 1)[0].strip()
    if not any(fnmatch.fnmatchcase(subject, p) for p in pats):
        return ""
    m = re.search(r"\b(v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)", subject)
    if not m:
        return ""
    tag = m.group(1)
    rc, out, err = await _gh("api", f"/repos/{slug}/git/ref/tags/{urllib.parse.quote(tag, safe='')}", cwd=cwd)
    if rc == 0:
        return ""  # tagged — the release finished cutting
    if "404" in err or '"status":"404"' in out.replace(" ", ""):
        return f"release commit {sha[:12]} ({subject}) not tagged {tag} yet"
    if _forbidden(rc, out, err):
        raise SignalUnavailable(f"this gh credential cannot read {slug}'s tags (403)")
    raise WorktreeError(f"tag read failed for {slug} {tag}: {(err or out).strip()[:200]}")
