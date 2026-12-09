"""VER-BOOT-1: /health reads HEAD from the git files, not a boot-time subprocess."""
import logging
import subprocess
from pathlib import Path

import pytest

from server.routers import health


def _git(cwd, *args):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", "one")
    return root


def test_loose_ref(repo):
    assert health._head_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_packed_ref(repo):
    _git(repo, "pack-refs", "--all")
    assert not (repo / ".git/refs/heads/main").exists()
    assert health._head_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_detached_head(repo):
    _git(repo, "checkout", "-q", "--detach")
    assert health._head_commit(repo) == _git(repo, "rev-parse", "HEAD")


def test_worktree(repo, tmp_path):
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(wt))
    _git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
         "--allow-empty", "-m", "two")
    assert health._head_commit(wt) == _git(wt, "rev-parse", "HEAD")
    assert health._head_commit(wt) != health._head_commit(repo)


def test_unreadable_head_is_logged(monkeypatch, caplog):
    def broken(_root: Path) -> str:
        raise OSError("boot")

    monkeypatch.setattr(health, "_head_commit", broken)
    with caplog.at_level(logging.WARNING, logger=health.__name__):
        assert health._server_sha() == "unknown"
    assert "VER-BOOT-1" in caplog.text and "boot" in caplog.text
