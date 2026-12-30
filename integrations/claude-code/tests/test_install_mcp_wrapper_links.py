"""install-mcp-wrapper.sh closing summary matches links on disk."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

CMDS = ("engram-mcp", "engram-inbox-wait", "engram-doctor")
INSTALLER = (
    Path(__file__).resolve().parents[3] / "scripts" / "install-mcp-wrapper.sh"
)


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _harness(tmp_path: Path) -> dict[str, Path]:
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    mcp = repo / "integrations" / "claude-code"
    scripts.mkdir(parents=True)
    mcp.mkdir(parents=True)
    (mcp / "pyproject.toml").write_text('[project]\nname = "engram-mcp"\n')
    shutil.copy(INSTALLER, scripts / "install-mcp-wrapper.sh")

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    for name in (*CMDS, "pip", "python"):
        _write_exec(venv_bin / name, "#!/bin/sh\nexit 0\n")

    pyenv_root = tmp_path / "pyenv"
    pyenv_bin_dir = pyenv_root / "bin"
    pyenv_bin_dir.mkdir(parents=True)
    pyenv = pyenv_bin_dir / "pyenv"
    _write_exec(
        pyenv,
        "#!/bin/sh\n"
        'if [ "$1" = versions ]; then echo cc-memory-3.12; fi\n'
        "exit 0\n",
    )

    _write_exec(
        scripts / "resolve-venv-python.sh",
        "#!/bin/bash\n"
        "set -e\n"
        f'if [ "$1" = "--root" ]; then echo "{pyenv_root}"; exit 0; fi\n'
        f'if [ "$1" = "--pyenv-bin" ]; then echo "{pyenv}"; exit 0; fi\n'
        f'echo "{venv_bin}/${{2:-python}}"\n',
    )

    sudo_log = tmp_path / "sudo.log"
    sudo_log.write_text("")
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir()
    _write_exec(
        path_bin / "sudo",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{sudo_log}"\n'
        "exit 1\n",
    )

    stable = tmp_path / "stable-bin"
    stable.mkdir()
    return {
        "script": scripts / "install-mcp-wrapper.sh",
        "venv_bin": venv_bin,
        "stable": stable,
        "path_bin": path_bin,
        "sudo_log": sudo_log,
    }


def _run(h: dict[str, Path], stable: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = str(h["path_bin"]) + os.pathsep + env["PATH"]
    env["STABLE_BIN_DIR"] = str(stable)
    # Never prompt even if a real sudo leaked onto PATH.
    env["SUDO_ASKPASS"] = "/usr/bin/false"
    return subprocess.run(
        ["bash", str(h["script"])],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
    )


def _link_ok(stable: Path, venv_bin: Path, cmd: str) -> bool:
    dest = stable / cmd
    src = venv_bin / cmd
    if not dest.is_symlink():
        return False
    if not os.access(src, os.X_OK):
        return False
    resolved_dest = os.path.realpath(dest)
    resolved_src = os.path.realpath(src)
    return os.access(resolved_dest, os.X_OK) and resolved_dest == resolved_src


def _done_text(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stdout + result.stderr
    assert "=== Done ===" in result.stdout
    return result.stdout.split("=== Done ===", 1)[1]


def _claimed_line(done: str) -> str:
    stable_lines = [
        line for line in done.splitlines() if line.startswith("Stable commands:")
    ]
    assert len(stable_lines) == 1, done
    return stable_lines[0]


def _ln_lines(done: str) -> list[str]:
    return [line for line in done.splitlines() if "ln -sf" in line]


def _assert_ln_one_arg_per_path(
    line: str, src: str, dest: str, *, sudo: bool
) -> None:
    labelled = "needs an administrator" in line
    body = line.split("#", 1)[0].strip()
    parts = shlex.split(body)
    if sudo:
        assert parts[0] == "sudo", line
        assert labelled, line
        parts = parts[1:]
    else:
        assert parts[0] != "sudo", line
        assert not labelled, line
    assert parts[:2] == ["ln", "-sf"], line
    assert parts[2] == src, line
    assert parts[3] == dest, line
    assert len(parts) == 4, line


def _assert_summary_matches_disk(
    result: subprocess.CompletedProcess[str],
    stable: Path,
    venv_bin: Path,
) -> None:
    done = _done_text(result)
    claimed = _claimed_line(done)
    writable = os.access(stable, os.W_OK)
    for cmd in CMDS:
        dest = str(stable / cmd)
        src = str(venv_bin / cmd)
        on_disk = _link_ok(stable, venv_bin, cmd)
        src_ok = os.access(venv_bin / cmd, os.X_OK)
        if on_disk:
            assert dest in claimed, claimed
            for line in _ln_lines(done):
                body = line.split("#", 1)[0]
                parts = shlex.split(body)
                assert dest not in parts, line
        elif not src_ok:
            assert dest not in claimed, claimed
            assert f"{cmd} isn't installed in the venv" in done
            assert f"Run {cmd} from:" not in done
            for line in _ln_lines(done):
                body = line.split("#", 1)[0]
                parts = shlex.split(body)
                assert src not in parts and dest not in parts, line
        else:
            assert dest not in claimed, claimed
            assert f"Run {cmd} from:" in done
            matching = [
                line
                for line in _ln_lines(done)
                if dest in shlex.split(line.split("#", 1)[0])
            ]
            assert len(matching) == 1, done
            _assert_ln_one_arg_per_path(
                matching[0], src, dest, sudo=not writable
            )


def _assert_sudo_never_prompts(sudo_log: Path) -> None:
    for line in sudo_log.read_text().splitlines():
        if line.strip():
            assert line.split()[0] == "-n", line


def test_summary_lists_every_created_link(tmp_path):
    h = _harness(tmp_path)
    result = _run(h, h["stable"])
    for cmd in CMDS:
        assert _link_ok(h["stable"], h["venv_bin"], cmd)
        assert os.path.realpath(h["stable"] / cmd) == os.path.realpath(
            h["venv_bin"] / cmd
        )
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])


def test_summary_when_no_links_possible(tmp_path):
    h = _harness(tmp_path)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        for cmd in CMDS:
            assert not (h["stable"] / cmd).exists()
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_summary_ignores_preexisting_link_pointing_elsewhere(tmp_path):
    h = _harness(tmp_path)
    wrong = tmp_path / "other-engram-mcp"
    wrong.write_text("not-the-venv\n")
    (h["stable"] / "engram-mcp").symlink_to(wrong)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert os.path.realpath(h["stable"] / "engram-mcp") == os.path.realpath(
            wrong
        )
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        for cmd in CMDS[1:]:
            assert not (h["stable"] / cmd).exists()
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
        claimed = _claimed_line(_done_text(result))
        assert str(h["stable"] / "engram-mcp") not in claimed
    finally:
        h["stable"].chmod(0o755)


def test_dangling_absolute_link_not_claimed(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    src = h["venv_bin"] / "engram-mcp"
    dest.symlink_to(src)
    src.unlink()
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert dest.is_symlink()
        assert not src.exists()
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        done = _done_text(result)
        claimed = _claimed_line(done)
        assert str(dest) not in claimed
        assert "engram-mcp isn't installed in the venv" in done
        for line in _ln_lines(done):
            parts = shlex.split(line.split("#", 1)[0])
            assert str(src) not in parts and str(dest) not in parts
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_relative_link_to_right_script_is_claimed(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    src = h["venv_bin"] / "engram-mcp"
    dest.symlink_to(os.path.relpath(src, start=h["stable"]))
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert dest.is_symlink()
        assert not os.path.isabs(os.readlink(dest))
        assert os.path.realpath(dest) == os.path.realpath(src)
        assert _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        done = _done_text(result)
        claimed = _claimed_line(done)
        assert str(dest) in claimed
        for line in _ln_lines(done):
            parts = shlex.split(line.split("#", 1)[0])
            assert str(dest) not in parts
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_path_with_space_quotes_remedy(tmp_path):
    h = _harness(tmp_path)
    stable = tmp_path / "stable bin"
    stable.mkdir()
    stable.chmod(0o555)
    try:
        result = _run(h, stable)
        done = _done_text(result)
        writable = os.access(stable, os.W_OK)
        assert not writable
        for cmd in CMDS:
            src = str(h["venv_bin"] / cmd)
            dest = str(stable / cmd)
            matching = [
                line
                for line in _ln_lines(done)
                if dest in shlex.split(line.split("#", 1)[0])
            ]
            assert len(matching) == 1, done
            _assert_ln_one_arg_per_path(
                matching[0], src, dest, sudo=True
            )
        _assert_summary_matches_disk(result, stable, h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        stable.chmod(0o755)


def test_missing_source_script_no_link_line(tmp_path):
    h = _harness(tmp_path)
    (h["venv_bin"] / "engram-doctor").unlink()
    result = _run(h, h["stable"])
    done = _done_text(result)
    src = str(h["venv_bin"] / "engram-doctor")
    dest = str(h["stable"] / "engram-doctor")
    assert "engram-doctor isn't installed in the venv" in done
    assert "Run engram-doctor from:" not in done
    for line in _ln_lines(done):
        parts = shlex.split(line.split("#", 1)[0])
        assert src not in parts and dest not in parts
    assert dest not in _claimed_line(done)
    assert _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])
