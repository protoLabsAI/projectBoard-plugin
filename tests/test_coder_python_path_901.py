"""Project Python discovery and worktree source precedence (#901)."""

import os
import subprocess
import sys

import pytest

from project_board import worktree


def venv(root):
    interpreter = root / ".venv/bin/python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    return interpreter.parent.parent


@pytest.mark.parametrize("src_layout", [False, True])
def test_own_environment(tmp_path, src_layout):
    environment = venv(tmp_path)
    source = tmp_path / "src" if src_layout else tmp_path
    package = source / "sample_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    original = {"PATH": "/usr/bin", "PYTHONPATH": "/other"}
    result = worktree.coder_python_env(str(tmp_path), original)
    assert result["PATH"] == f"{environment}/bin:/usr/bin"
    assert result["VIRTUAL_ENV"] == str(environment)
    assert result["PYTHONPATH"] == f"{source}:/other"
    assert original == {"PATH": "/usr/bin", "PYTHONPATH": "/other"}


def test_main_checkout_and_real_import(tmp_path):
    main = tmp_path / "main"
    main.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(main), *args], check=True, capture_output=True)

    git("init")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "initial")
    tree = tmp_path / "tree"
    git("worktree", "add", "-b", "test-tree", str(tree))
    environment = venv(main)
    package = tree / "src/sample_pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    env = worktree.coder_python_env(str(tree), dict(os.environ))
    assert env["PATH"].split(os.pathsep)[0] == str(environment / "bin")
    result = subprocess.run(
        ["python", "-c", "import sample_pkg; print(sample_pkg.__file__)"],
        cwd=tree,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout.strip() == str(package / "__init__.py")
    assert str(environment / "bin/python") in worktree.worktree_environment(str(tree))
    own = venv(tree)
    assert worktree.coder_python_env(str(tree), {})["VIRTUAL_ENV"] == str(own)


def test_missing_and_failed_discovery(tmp_path, monkeypatch):
    env = {"PATH": "/bin"}
    assert worktree.coder_python_env(str(tmp_path), env) == env

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(worktree.os.path, "isfile", fail)
    assert worktree.coder_python_env(str(tmp_path), env) == env


@pytest.mark.parametrize("route", ["direct", "tapped", "task"])
async def test_scoped_dispatch_environment(tmp_path, monkeypatch, route):
    import dataclasses
    from project_board import coder_seam
    from test_env_sanitization import _inject_fake_acp_adapter

    @dataclasses.dataclass
    class Delegate:
        workdir: str = ""
        env: dict = dataclasses.field(default_factory=dict)
        manage_git: bool = True

    environment = venv(tmp_path)
    monkeypatch.setenv("AGENT_NAME", "private")
    captured = {}
    _inject_fake_acp_adapter(monkeypatch, captured)
    if route == "direct":
        await worktree.dispatch_coder(Delegate(), str(tmp_path), "test")
    elif route == "tapped":
        await coder_seam.dispatch_coder_tapped(Delegate(), str(tmp_path), "test", fid="bd-test", gen=1)
    else:
        await coder_seam.dispatch_task(Delegate(), "test", cwd=str(tmp_path))
    env = captured["scoped"].env
    assert env["PATH"].split(os.pathsep)[0] == str(environment / "bin")
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(tmp_path)
    assert "AGENT_NAME" not in env
