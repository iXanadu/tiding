"""install-mcp-wrapper.sh closing summary matches links on disk."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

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
    for name in (*CMDS, "pip"):
        _write_exec(venv_bin / name, "#!/bin/sh\nexit 0\n")
    # _realpath uses this interpreter; a stub that exits 0 prints nothing.
    _write_exec(
        venv_bin / "python",
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} \"$@\"\n",
    )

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
    # Bare python3 must not be what the summary uses to resolve links.
    _write_exec(
        path_bin / "python3",
        "#!/bin/sh\n"
        "echo 'bare python3 must not be used' >&2\n"
        "exit 99\n",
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


def _is_exec_regular_file(path: Path) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(path, os.X_OK)


def _blocker_kind(path: Path) -> str | None:
    if path.is_symlink() or not path.exists():
        return None
    if path.is_dir():
        return "directory"
    if path.is_file():
        return "regular file"
    return "entry"


def _assert_no_rm(done: str) -> None:
    for line in done.splitlines():
        body = line.split("#", 1)[0].strip()
        if not body:
            continue
        parts = shlex.split(body)
        assert parts[0] != "rm", line


def _link_ok(stable: Path, venv_bin: Path, cmd: str) -> bool:
    dest = stable / cmd
    src = venv_bin / cmd
    if not dest.is_symlink():
        return False
    if not _is_exec_regular_file(src):
        return False
    resolved_dest = os.path.realpath(dest)
    resolved_src = os.path.realpath(src)
    return _is_exec_regular_file(Path(resolved_dest)) and resolved_dest == resolved_src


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
    assert "#" not in line, line
    parts = shlex.split(line.strip())
    if sudo:
        assert parts[0] == "sudo", line
        parts = parts[1:]
    else:
        assert parts[0] != "sudo", line
    assert parts[:2] == ["ln", "-sf"], line
    assert parts[2] == src, line
    assert parts[3] == dest, line
    assert len(parts) == 4, line


def _zsh_words(line: str) -> list[str]:
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is not available")
    result = subprocess.run(
        [
            zsh,
            "-f",
            "-c",
            'args=(${(z)1}); printf "%s\\n" "${args[@]}"',
            "--",
            line.strip(),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return [w for w in result.stdout.splitlines() if w]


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
        src_ok = _is_exec_regular_file(venv_bin / cmd)
        if on_disk:
            assert dest in claimed, claimed
            for line in _ln_lines(done):
                parts = shlex.split(line.strip())
                assert dest not in parts, line
        elif not src_ok:
            assert dest not in claimed, claimed
            assert f"{cmd} isn't installed in the venv" in done
            assert f"Run {cmd} from:" not in done
            for line in _ln_lines(done):
                parts = shlex.split(line.strip())
                assert src not in parts and dest not in parts, line
        else:
            assert dest not in claimed, claimed
            assert f"Run {cmd} from:" in done
            kind = _blocker_kind(stable / cmd)
            matching = [
                line
                for line in _ln_lines(done)
                if dest in shlex.split(line.strip())
            ]
            if kind:
                assert f"blocked by an existing {kind}" in done
                assert matching == [], done
                _assert_no_rm(done)
            else:
                assert len(matching) == 1, done
                _assert_ln_one_arg_per_path(
                    matching[0], src, dest, sudo=not writable
                )
                if not writable:
                    lines = done.splitlines()
                    idx = lines.index(matching[0])
                    assert lines[idx - 1].strip() == "# needs an administrator"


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
            parts = shlex.split(line.strip())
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
            parts = shlex.split(line.strip())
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
                if dest in shlex.split(line.strip())
            ]
            assert len(matching) == 1, done
            _assert_ln_one_arg_per_path(
                matching[0], src, dest, sudo=True
            )
            lines = done.splitlines()
            idx = lines.index(matching[0])
            assert lines[idx - 1].strip() == "# needs an administrator"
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
        parts = shlex.split(line.strip())
        assert src not in parts and dest not in parts
    assert dest not in _claimed_line(done)
    assert _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])


def test_summary_uses_venv_python_when_bare_python3_fails(tmp_path):
    h = _harness(tmp_path)
    result = _run(h, h["stable"])
    done = _done_text(result)
    assert "bare python3 must not be used" not in result.stderr
    assert "Stable commands: (none on disk)" not in done
    for cmd in CMDS:
        assert _link_ok(h["stable"], h["venv_bin"], cmd)
        assert str(h["stable"] / cmd) in _claimed_line(done)
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])


def test_sudo_repair_line_is_zsh_paste_safe(tmp_path):
    h = _harness(tmp_path)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        done = _done_text(result)
        for cmd in CMDS:
            src = str(h["venv_bin"] / cmd)
            dest = str(h["stable"] / cmd)
            matching = [
                line
                for line in _ln_lines(done)
                if dest in shlex.split(line.strip())
            ]
            assert len(matching) == 1, done
            line = matching[0]
            assert "#" not in line, line
            words = _zsh_words(line)
            assert words == ["sudo", "ln", "-sf", src, dest], words
            lines = done.splitlines()
            idx = lines.index(line)
            assert lines[idx - 1].strip() == "# needs an administrator"
            assert words[-4:] != ["#", "needs", "an", "administrator"]
    finally:
        h["stable"].chmod(0o755)


def test_existing_directory_blocks_without_ln(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.mkdir()
    result = _run(h, h["stable"])
    done = _done_text(result)
    nested = dest / "engram-mcp"
    assert dest.is_dir()
    assert not dest.is_symlink()
    assert not nested.exists()
    claimed = _claimed_line(done)
    assert str(dest) not in claimed
    assert "blocked by an existing directory" in done
    assert "Run engram-mcp from:" in done
    for line in _ln_lines(done):
        parts = shlex.split(line.strip())
        assert str(dest) not in parts
    _assert_no_rm(done)
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])


def test_existing_regular_file_blocks_without_ln(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.write_text("not-a-symlink\n")
    dest.chmod(0o755)
    result = _run(h, h["stable"])
    done = _done_text(result)
    assert dest.is_file()
    assert not dest.is_symlink()
    assert dest.read_text() == "not-a-symlink\n"
    claimed = _claimed_line(done)
    assert str(dest) not in claimed
    assert "blocked by an existing regular file" in done
    assert "Run engram-mcp from:" in done
    for line in _ln_lines(done):
        parts = shlex.split(line.strip())
        assert str(dest) not in parts
    _assert_no_rm(done)
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])


def test_directory_source_is_missing_not_claimed(tmp_path):
    h = _harness(tmp_path)
    src = h["venv_bin"] / "engram-doctor"
    src.unlink()
    src.mkdir()
    src.chmod(0o755)
    assert os.access(src, os.X_OK)
    assert src.is_dir()
    dest = h["stable"] / "engram-doctor"
    dest.symlink_to(src)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        done = _done_text(result)
        assert dest.is_symlink()
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-doctor")
        claimed = _claimed_line(done)
        assert str(dest) not in claimed
        assert "engram-doctor isn't installed in the venv" in done
        assert "Run engram-doctor from:" not in done
        for line in _ln_lines(done):
            parts = shlex.split(line.strip())
            assert str(src) not in parts and str(dest) not in parts
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)
