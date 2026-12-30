"""install-mcp-wrapper.sh closing summary matches links on disk."""

from __future__ import annotations

import os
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
    return dest.is_symlink() and os.readlink(dest) == str(venv_bin / cmd)


def _assert_summary_matches_disk(
    result: subprocess.CompletedProcess[str],
    stable: Path,
    venv_bin: Path,
) -> None:
    assert result.returncode == 0, result.stdout + result.stderr
    assert "=== Done ===" in result.stdout
    done = result.stdout.split("=== Done ===", 1)[1]
    stable_lines = [
        line for line in done.splitlines() if line.startswith("Stable commands:")
    ]
    assert len(stable_lines) == 1, done
    claimed = stable_lines[0]
    for cmd in CMDS:
        dest = str(stable / cmd)
        src = str(venv_bin / cmd)
        on_disk = _link_ok(stable, venv_bin, cmd)
        if on_disk:
            assert dest in claimed, claimed
            assert f"ln -sf {src} {dest}" not in done
        else:
            assert dest not in claimed, claimed
            assert f"Run {cmd} from: {src}" in done
            assert f"ln -sf {src} {dest}" in done


def _assert_sudo_never_prompts(sudo_log: Path) -> None:
    for line in sudo_log.read_text().splitlines():
        if line.strip():
            assert line.split()[0] == "-n", line


def test_summary_lists_every_created_link(tmp_path):
    h = _harness(tmp_path)
    result = _run(h, h["stable"])
    for cmd in CMDS:
        assert _link_ok(h["stable"], h["venv_bin"], cmd)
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
        assert os.readlink(h["stable"] / "engram-mcp") == str(wrong)
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        for cmd in CMDS[1:]:
            assert not (h["stable"] / cmd).exists()
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
        done = result.stdout.split("=== Done ===", 1)[1]
        assert str(h["stable"] / "engram-mcp") not in [
            line for line in done.splitlines() if line.startswith("Stable commands:")
        ][0]
    finally:
        h["stable"].chmod(0o755)
