"""install-mcp-wrapper.sh closing summary matches links on disk."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from engram_mcp.stable_links import (
    NOFOLLOW_BLOCK,
    PICKUP_LINE,
    SUDO_MISSING_BLOCK,
    link_resolves_to,
)

CMDS = ("engram-mcp", "engram-inbox-wait", "engram-doctor")
INSTALLER = (
    Path(__file__).resolve().parents[3] / "scripts" / "install-mcp-wrapper.sh"
)
HELPER = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "engram_mcp"
    / "stable_links.py"
)


def _write_exec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _plant_release(pyenv_root: Path, sha: str) -> Path:
    dest = pyenv_root / "versions" / f"cc-memory-3.12-{sha}"
    subprocess.run(
        [sys.executable, "-m", "venv", str(dest)],
        check=True,
        capture_output=True,
    )
    sp = next(dest.glob("lib/python*/site-packages"))
    pkg = sp / "engram_mcp"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "_build.py").write_text(f'SHA = "{sha}"\n')
    (pkg / "server.py").write_text("def main():\n    print('ok')\n")
    (pkg / "inbox_wait.py").write_text("def main():\n    print('ok')\n")
    (pkg / "doctor.py").write_text("def main():\n    print('ok')\n")
    python = dest / "bin" / "python"
    for cmd, mod in (
        ("engram-mcp", "server"),
        ("engram-inbox-wait", "inbox_wait"),
        ("engram-doctor", "doctor"),
    ):
        script = dest / "bin" / cmd
        script.write_text(
            f"#!{python}\n"
            "import sys\n"
            f"from engram_mcp.{mod} import main\n"
            "if len(sys.argv) > 1 and sys.argv[1] in ('--version', '-V'):\n"
            "    from engram_mcp._build import SHA\n"
            "    print(SHA)\n"
            "else:\n"
            "    main()\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    dist = sp / "engram_mcp-0.2.0.dist-info"
    dist.mkdir()
    metadata = (
        "Metadata-Version: 2.1\n"
        "Name: engram-mcp\n"
        "Version: 0.2.0\n"
    )
    entry_points = (
        "[console_scripts]\n"
        "engram-mcp = engram_mcp.server:main\n"
        "engram-inbox-wait = engram_mcp.inbox_wait:main\n"
        "engram-doctor = engram_mcp.doctor:main\n"
    )
    (dist / "METADATA").write_text(metadata)
    (dist / "entry_points.txt").write_text(entry_points)

    def _rec(rel: str, data: bytes) -> str:
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")
        return f"{rel},sha256={digest},{len(data)}"

    records = [
        _rec("engram_mcp/__init__.py", (pkg / "__init__.py").read_bytes()),
        _rec("engram_mcp/_build.py", (pkg / "_build.py").read_bytes()),
        _rec("engram_mcp/server.py", (pkg / "server.py").read_bytes()),
        _rec("engram_mcp/inbox_wait.py", (pkg / "inbox_wait.py").read_bytes()),
        _rec("engram_mcp/doctor.py", (pkg / "doctor.py").read_bytes()),
        _rec("engram_mcp-0.2.0.dist-info/METADATA", metadata.encode()),
        _rec("engram_mcp-0.2.0.dist-info/entry_points.txt", entry_points.encode()),
    ]
    for cmd in ("engram-mcp", "engram-inbox-wait", "engram-doctor"):
        path = dest / "bin" / cmd
        rel = os.path.relpath(path, sp).replace(os.sep, "/")
        records.append(_rec(rel, path.read_bytes()))
    records.append("engram_mcp-0.2.0.dist-info/RECORD,,")
    (dist / "RECORD").write_text("\n".join(records) + "\n")
    ready = {"sha": sha, "version": "0.2.0", "wheel_digest": "sha256:dead"}
    (dest / "engram-bridge-READY").write_text(json.dumps(ready) + "\n")
    return dest


def _harness(tmp_path: Path, *, venv_bin: Path | None = None) -> dict[str, Path]:
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    mcp = repo / "integrations" / "claude-code"
    pkg = mcp / "src" / "engram_mcp"
    scripts.mkdir(parents=True)
    pkg.mkdir(parents=True)
    (mcp / "pyproject.toml").write_text('[project]\nname = "engram-mcp"\n')
    (pkg / "__init__.py").write_text("")
    shutil.copy(INSTALLER, scripts / "install-mcp-wrapper.sh")
    shutil.copy(
        INSTALLER.parent / "bridge_release.py",
        scripts / "bridge_release.py",
    )
    shutil.copy(HELPER, pkg / "stable_links.py")

    pyenv_root = tmp_path / "pyenv"
    pyenv_bin_dir = pyenv_root / "bin"
    pyenv_bin_dir.mkdir(parents=True)
    (pyenv_root / "versions").mkdir(parents=True)
    sha = "a" * 40
    _plant_release(pyenv_root, sha)
    if venv_bin is None:
        venv_bin = pyenv_root / "versions" / "cc-memory-3.12" / "bin"
    venv_bin.mkdir(parents=True)
    for name in (*CMDS, "pip"):
        _write_exec(venv_bin / name, "#!/bin/sh\nexit 0\n")
    _write_exec(
        venv_bin / "python",
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} \"$@\"\n",
    )

    pyenv = pyenv_bin_dir / "pyenv"
    _write_exec(
        pyenv,
        "#!/bin/sh\n"
        'if [ "$1" = versions ]; then echo cc-memory-3.12; echo 3.12.16; fi\n'
        "exit 0\n",
    )

    _write_exec(
        scripts / "resolve-venv-python.sh",
        "#!/bin/bash\n"
        "set -e\n"
        f"if [ \"$1\" = \"--root\" ]; then echo {shlex.quote(str(pyenv_root))}; exit 0; fi\n"
        f"if [ \"$1\" = \"--pyenv-bin\" ]; then echo {shlex.quote(str(pyenv))}; exit 0; fi\n"
        f"echo {shlex.quote(str(venv_bin))}/\"${{2:-python}}\"\n",
    )

    sudo_log = tmp_path / "sudo.log"
    sudo_log.write_text("")
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir()
    _write_failing_sudo(path_bin, sudo_log)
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
        "pyenv_root": pyenv_root,
        "pyenv": pyenv,
        "repo": repo,
        "sha": sha,
    }


def _write_failing_sudo(path_bin: Path, sudo_log: Path) -> None:
    _write_exec(
        path_bin / "sudo",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{sudo_log}"\n'
        "exit 1\n",
    )


def _write_working_sudo(path_bin: Path, sudo_log: Path) -> None:
    # Runs the command as the test user: if the dest dir is not writable,
    # lift write for the duration of ln (the real sudo would be root).
    _write_exec(
        path_bin / "sudo",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{sudo_log}"\n'
        'while [ "$1" = "-n" ]; do shift; done\n'
        'restore=""\n'
        'restore_mode=""\n'
        'if [ "$1" = "ln" ]; then echo "bare ln rejected" >&2; exit 1; fi\n'
        'if [ "$1" = "/bin/ln" ]; then\n'
        '  dest="${4:-}"\n'
        '  dir=$(dirname "$dest")\n'
        '  if [ -d "$dir" ] && [ ! -w "$dir" ]; then\n'
        '    restore="$dir"\n'
        '    restore_mode=$(stat -f %OLp "$dir" 2>/dev/null || stat -c %a "$dir")\n'
        '    chmod u+w "$dir"\n'
        "  fi\n"
        "fi\n"
        '"$@"\n'
        "st=$?\n"
        'if [ -n "$restore" ]; then chmod "$restore_mode" "$restore"; fi\n'
        "exit $st\n",
    )


def _run_helper(h: dict[str, Path], stable: Path) -> subprocess.CompletedProcess[str]:
    """stable_links.py only: summary/repair, including incomplete links."""
    env = os.environ.copy()
    env["PATH"] = str(h["path_bin"]) + os.pathsep + env["PATH"]
    env["STABLE_BIN_DIR"] = str(stable)
    env["SUDO_ASKPASS"] = "/usr/bin/false"
    helper = (
        h["script"].resolve().parents[1]
        / "integrations"
        / "claude-code"
        / "src"
        / "engram_mcp"
        / "stable_links.py"
    )
    return subprocess.run(
        [
            str(h["venv_bin"] / "python"),
            str(helper),
            "--venv-python",
            str(h["venv_bin"] / "python"),
            "--stable-bin-dir",
            str(stable),
        ],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
    )


def _run(h: dict[str, Path], stable: Path) -> subprocess.CompletedProcess[str]:
    """End-to-end --activate. Requires a complete stable relink (READY gate)."""
    env = os.environ.copy()
    env["PATH"] = str(h["path_bin"]) + os.pathsep + env["PATH"]
    env["STABLE_BIN_DIR"] = str(stable)
    env["SUDO_ASKPASS"] = "/usr/bin/false"
    env["PYENV_ROOT"] = str(h["pyenv_root"])
    env["ENGRAM_BRIDGE_APP_DIR"] = str(h["repo"])
    env["ENGRAM_BRIDGE_PYTHON"] = sys.executable
    env["ENGRAM_BRIDGE_PYENV_BIN"] = str(h["pyenv"])
    env["ENGRAM_BRIDGE_BASE_PYTHON"] = sys.executable
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        ["bash", str(h["script"]), "--activate", str(h["sha"])],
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
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return None
    if stat.S_ISDIR(st.st_mode):
        return "directory"
    if stat.S_ISREG(st.st_mode):
        return "regular file"
    return "entry"


def _assert_no_rm(done: str) -> None:
    for line in done.splitlines():
        body = line.split("#", 1)[0].strip()
        if not body:
            continue
        parts = shlex.split(body)
        if not parts:
            continue
        assert parts[0] != "rm", line


def _link_ok(stable: Path, venv_bin: Path, cmd: str) -> bool:
    return link_resolves_to(str(stable / cmd), str(venv_bin / cmd))


def _done_section(result: subprocess.CompletedProcess[str]) -> str:
    assert "=== Done ===" in result.stdout, result.stdout + result.stderr
    return result.stdout.split("=== Done ===", 1)[1]


def _done_text(result: subprocess.CompletedProcess[str]) -> str:
    assert result.returncode == 0, result.stdout + result.stderr
    return _done_section(result)


def _ln_src_dest(line: str) -> tuple[str, str]:
    work = line.split(" && ", 1)[-1]
    parts = shlex.split(work.strip())
    if parts and parts[0] == "sudo":
        parts = parts[1:]
    assert parts[0] == "/bin/ln", line
    assert parts[1] in ("-sfh", "-sfn"), line
    assert len(parts) == 4, line
    return parts[2], parts[3]


def _repair_then_activate(
    h: dict[str, Path],
    stable: Path,
    result: subprocess.CompletedProcess[str],
) -> subprocess.CompletedProcess[str]:
    done = _done_section(result)
    lines = _ln_lines(done)
    assert lines, done
    _write_working_sudo(h["path_bin"], h["sudo_log"])
    for line in lines:
        _execute_repair(line, h["path_bin"])
        src, dest = _ln_src_dest(line)
        dest_path = Path(dest)
        src_path = Path(src)
        assert dest_path.is_symlink(), dest
        assert os.path.samefile(dest_path, src_path), (dest, src)
    # Working fake sudo must not survive into the --activate retry: a missed
    # repair would otherwise be corrected before the post-retry assertions.
    _write_failing_sudo(h["path_bin"], h["sudo_log"])
    rerun = _run(h, stable)
    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    return rerun


def _helper_with_extra_command(h: dict[str, Path], cmd: str) -> None:
    """Make relink observe a name install_dispatchers never writes."""
    path = (
        h["script"].resolve().parents[1]
        / "integrations"
        / "claude-code"
        / "src"
        / "engram_mcp"
        / "stable_links.py"
    )
    needle = 'COMMANDS = ("engram-mcp", "engram-inbox-wait", "engram-doctor")'
    text = path.read_text()
    assert needle in text, text[:400]
    path.write_text(
        text.replace(
            needle,
            f'COMMANDS = ("engram-mcp", "engram-inbox-wait", "engram-doctor", {cmd!r})',
            1,
        )
    )


def _assert_run_from_fallback(
    done: str, cmd: str, src: Path, h: dict[str, Path]
) -> None:
    quoted = shlex.quote(str(src))
    line = f"Run {cmd} from: {quoted}"
    assert line in done, done
    current_dir = h["pyenv_root"] / "engram-bridge"
    current_dir.mkdir(parents=True, exist_ok=True)
    current = current_dir / "current"
    if not current.exists() and not current.is_symlink():
        release = h["pyenv_root"] / "versions" / f"cc-memory-3.12-{h['sha']}"
        current.symlink_to(release)
    ran = subprocess.run([str(src)], capture_output=True, text=True)
    assert ran.returncode == 0, ran.stderr + ran.stdout


def _claimed_line(done: str) -> str:
    stable_lines = [
        line
        for line in done.splitlines()
        if line.startswith("Stable commands:")
        or line.startswith("Stable commands linked to this venv:")
    ]
    assert len(stable_lines) == 1, done
    return stable_lines[0]


def _ln_lines(done: str) -> list[str]:
    lines = []
    for line in done.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if "ln -sfh" in stripped or "ln -sfn" in stripped:
            lines.append(stripped)
    return lines


def _assert_ln_one_arg_per_path(
    line: str, src: str, dest: str, *, sudo: bool, mkdir: str | None = None
) -> None:
    assert "#" not in line, line
    work = line
    if mkdir is not None:
        left, right = work.split(" && ", 1)
        mkdir_parts = shlex.split(left)
        assert mkdir_parts == ["sudo", "mkdir", "-p", mkdir], line
        work = right
        sudo = True
    parts = shlex.split(work.strip())
    if sudo:
        assert parts[0] == "sudo", line
        parts = parts[1:]
    else:
        assert parts[0] != "sudo", line
    assert parts[0] == "/bin/ln", line
    assert parts[1] in ("-sfh", "-sfn"), line
    assert parts[2] == src, line
    assert parts[3] == dest, line
    assert len(parts) == 4, line


def _execute_repair(line: str, path_bin: Path) -> None:
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh is not available")
    env = os.environ.copy()
    env["PATH"] = str(path_bin) + os.pathsep + env["PATH"]
    result = subprocess.run(
        [zsh, "-f", "-c", line],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr + result.stdout


def _fs_case_insensitive(path: Path) -> bool:
    probe = path / "CaseProbeEnGram"
    probe.mkdir()
    alias = path / "caseprobeengram"
    try:
        return alias.exists() and os.path.samefile(probe, alias)
    except OSError:
        return False
    finally:
        probe.rmdir()


def _case_alias(path: Path) -> Path | None:
    text = str(path)
    for i, ch in enumerate(text):
        if ch.isalpha():
            alias = Path(text[:i] + ch.swapcase() + text[i + 1 :])
            try:
                if os.path.samefile(path, alias):
                    return alias
            except OSError:
                return None
            return None
    return None


def _assert_summary_matches_disk(
    result: subprocess.CompletedProcess[str],
    stable: Path,
    venv_bin: Path,
) -> None:
    done = _done_section(result)
    claimed = _claimed_line(done)
    dir_exists = os.path.isdir(stable)
    writable = dir_exists and os.access(stable, os.W_OK)
    src_all = all(_is_exec_regular_file(venv_bin / cmd) for cmd in CMDS)
    all_ok = src_all and all(_link_ok(stable, venv_bin, cmd) for cmd in CMDS)
    if all_ok:
        assert PICKUP_LINE in done
    else:
        assert PICKUP_LINE not in done
    for cmd in CMDS:
        dest = str(stable / cmd)
        src = str(venv_bin / cmd)
        on_disk = _link_ok(stable, venv_bin, cmd)
        src_ok = _is_exec_regular_file(venv_bin / cmd)
        if on_disk:
            assert dest in claimed, claimed
            for line in _ln_lines(done):
                parts = shlex.split(line)
                assert dest not in parts, line
        elif not src_ok:
            assert dest not in claimed, claimed
            assert f"{cmd} isn't installed in the venv" in done
            assert f"Run {cmd} from:" not in done
            for line in _ln_lines(done):
                parts = shlex.split(line)
                assert src not in parts and dest not in parts, line
        else:
            assert dest not in claimed, claimed
            assert f"Run {cmd} from:" in done
            kind = _blocker_kind(stable / cmd)
            matching = [
                line for line in _ln_lines(done) if dest in shlex.split(line)
            ]
            if kind:
                assert f"blocked by existing {kind}: {dest}" in done
                assert matching == [], done
                _assert_no_rm(done)
            else:
                assert len(matching) == 1, done
                _assert_ln_one_arg_per_path(
                    matching[0],
                    src,
                    dest,
                    sudo=not writable,
                    mkdir=None if dir_exists else str(stable),
                )
                if not writable or not dir_exists:
                    lines = [ln.strip() for ln in done.splitlines()]
                    idx = lines.index(matching[0])
                    assert lines[idx - 1] == "# needs an administrator"


def _assert_sudo_never_prompts(sudo_log: Path) -> None:
    for line in sudo_log.read_text().splitlines():
        if line.strip():
            assert line.split()[0] == "-n", line


def test_summary_lists_every_created_link(tmp_path):
    h = _harness(tmp_path)
    result = _run(h, h["stable"])
    for cmd in CMDS:
        assert _link_ok(h["stable"], h["venv_bin"], cmd)
        assert os.path.samefile(h["stable"] / cmd, h["venv_bin"] / cmd)
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])
    assert PICKUP_LINE in _done_text(result)


def test_summary_when_no_links_possible(tmp_path):
    h = _harness(tmp_path)
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        for cmd in CMDS:
            assert not (h["stable"] / cmd).exists()
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
        assert PICKUP_LINE not in _done_text(result)
    finally:
        h["stable"].chmod(0o755)


def test_printed_sudo_repair_executes(tmp_path):
    h = _harness(tmp_path)
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        lines = _ln_lines(done)
        assert len(lines) == len(CMDS), done
        _write_working_sudo(h["path_bin"], h["sudo_log"])
        for line in lines:
            _execute_repair(line, h["path_bin"])
        for cmd in CMDS:
            assert os.path.samefile(h["stable"] / cmd, h["venv_bin"] / cmd)
            assert (h["stable"] / cmd).is_symlink()
    finally:
        h["stable"].chmod(0o755)


def test_summary_ignores_preexisting_link_pointing_elsewhere(tmp_path):
    h = _harness(tmp_path)
    wrong = tmp_path / "other-engram-mcp"
    wrong.write_text("not-the-venv\n")
    (h["stable"] / "engram-mcp").symlink_to(wrong)
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        assert os.path.samefile(h["stable"] / "engram-mcp", wrong)
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        for cmd in CMDS[1:]:
            assert not (h["stable"] / cmd).exists()
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
        done = _done_text(result)
        claimed = _claimed_line(done)
        dest = str(h["stable"] / "engram-mcp")
        assert dest not in claimed
        assert PICKUP_LINE not in done
        assert f"Stable link points elsewhere: {dest}" in done
    finally:
        h["stable"].chmod(0o755)


def test_upgrade_previous_venv_summary_names_this_venv_none(tmp_path):
    """Routine upgrade: links run the previous venv; summary does not say none on disk."""
    prev_bin = tmp_path / "prev-venv" / "bin"
    prev_bin.mkdir(parents=True)
    h = _harness(tmp_path)
    for cmd in CMDS:
        marker = tmp_path / f"ran-{cmd}"
        _write_exec(
            prev_bin / cmd,
            "#!/bin/sh\n"
            f"touch {shlex.quote(str(marker))}\n"
            "exit 0\n",
        )
        (h["stable"] / cmd).symlink_to(prev_bin / cmd)
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        assert "Stable commands: (none on disk)" not in done
        assert "Stable commands linked to this venv: none" in done
        for cmd in CMDS:
            dest = h["stable"] / cmd
            target = os.path.realpath(dest)
            assert target == str((prev_bin / cmd).resolve())
            assert f"Stable link points elsewhere: {dest} -> {target}" in done
            ran = subprocess.run(
                [str(dest)],
                capture_output=True,
                text=True,
            )
            assert ran.returncode == 0, ran.stderr
            assert (tmp_path / f"ran-{cmd}").exists()
        _assert_sudo_never_prompts(h["sudo_log"])
        assert PICKUP_LINE not in done
    finally:
        h["stable"].chmod(0o755)


def test_missing_venv_script_previous_install_points_at_realpath(tmp_path):
    """Link still runs a previous install; do not call that path uninstalled."""
    prev_bin = tmp_path / "prev-venv" / "bin"
    prev_bin.mkdir(parents=True)
    h = _harness(tmp_path)
    marker = tmp_path / "ran-engram-mcp"
    _write_exec(
        prev_bin / "engram-mcp",
        "#!/bin/sh\n"
        f"touch {shlex.quote(str(marker))}\n"
        "exit 0\n",
    )
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(prev_bin / "engram-mcp")
    (h["venv_bin"] / "engram-mcp").unlink()
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        target = os.path.realpath(dest)
        assert target == str((prev_bin / "engram-mcp").resolve())
        assert f"Stable link points elsewhere: {dest} -> {target}" in done or (
            f"{dest} points at {target} (a different install)" in done
        )
        ran = subprocess.run([str(dest)], capture_output=True, text=True)
        assert ran.returncode == 0, ran.stderr
        assert marker.exists()
        _assert_sudo_never_prompts(h["sudo_log"])
        assert PICKUP_LINE not in done
    finally:
        h["stable"].chmod(0o755)


def test_wrong_tree_link_withholds_pickup(tmp_path):
    h = _harness(tmp_path)
    wrong = tmp_path / "other-tree"
    wrong.write_text("#!/bin/sh\nexit 0\n")
    wrong.chmod(wrong.stat().st_mode | stat.S_IXUSR)
    (h["stable"] / "engram-mcp").symlink_to(wrong)
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        assert PICKUP_LINE not in done
        assert f"Stable link points elsewhere: {h['stable'] / 'engram-mcp'}" in done
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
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
        result = _run_helper(h, h["stable"])
        assert dest.is_symlink()
        assert not src.exists()
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        done = _done_text(result)
        claimed = _claimed_line(done)
        assert str(dest) not in claimed
        assert "engram-mcp isn't installed in the venv" in done
        for line in _ln_lines(done):
            parts = shlex.split(line)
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
        result = _run_helper(h, h["stable"])
        assert dest.is_symlink()
        assert not os.path.isabs(os.readlink(dest))
        assert os.path.samefile(dest, src)
        assert _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        done = _done_text(result)
        claimed = _claimed_line(done)
        assert str(dest) in claimed
        for line in _ln_lines(done):
            parts = shlex.split(line)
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
        result = _run_helper(h, stable)
        done = _done_text(result)
        writable = os.access(stable, os.W_OK)
        assert not writable
        for cmd in CMDS:
            src = str(h["venv_bin"] / cmd)
            dest = str(stable / cmd)
            matching = [
                line for line in _ln_lines(done) if dest in shlex.split(line)
            ]
            assert len(matching) == 1, done
            _assert_ln_one_arg_per_path(matching[0], src, dest, sudo=True)
            lines = [ln.strip() for ln in done.splitlines()]
            idx = lines.index(matching[0])
            assert lines[idx - 1] == "# needs an administrator"
        _assert_summary_matches_disk(result, stable, h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        stable.chmod(0o755)


def test_missing_source_script_no_link_line(tmp_path):
    h = _harness(tmp_path)
    (h["venv_bin"] / "engram-doctor").unlink()
    result = _run(h, h["stable"])
    done = _done_text(result)
    dest = str(h["stable"] / "engram-doctor")
    # Installer --activate rewrites dispatchers then relinks; doctor is restored.
    assert _link_ok(h["stable"], h["venv_bin"], "engram-doctor")
    assert dest in _claimed_line(done)
    assert _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
    assert PICKUP_LINE in done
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
    stable = tmp_path / "stable bin; $`* リンク"
    stable.mkdir()
    stable.chmod(0o555)
    try:
        result = _run_helper(h, stable)
        done = _done_text(result)
        lines = _ln_lines(done)
        assert len(lines) == len(CMDS), done
        _write_working_sudo(h["path_bin"], h["sudo_log"])
        for cmd in CMDS:
            src = str(h["venv_bin"] / cmd)
            dest = str(stable / cmd)
            matching = [
                line for line in _ln_lines(done) if dest in shlex.split(line)
            ]
            assert len(matching) == 1, done
            line = matching[0]
            assert "#" not in line, line
            _assert_ln_one_arg_per_path(line, src, dest, sudo=True)
            lines_txt = [ln.strip() for ln in done.splitlines()]
            idx = lines_txt.index(line)
            assert lines_txt[idx - 1] == "# needs an administrator"
            _execute_repair(line, h["path_bin"])
        for cmd in CMDS:
            assert os.path.samefile(stable / cmd, h["venv_bin"] / cmd)
            assert (stable / cmd).is_symlink()
    finally:
        stable.chmod(0o755)


def test_existing_directory_blocks_without_ln(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.mkdir()
    result = _run_helper(h, h["stable"])
    done = _done_text(result)
    nested = dest / "engram-mcp"
    assert dest.is_dir()
    assert not dest.is_symlink()
    assert not nested.exists()
    claimed = _claimed_line(done)
    assert str(dest) not in claimed
    assert f"blocked by existing directory: {dest}" in done
    assert "Run engram-mcp from:" in done
    for line in _ln_lines(done):
        parts = shlex.split(line)
        assert str(dest) not in parts
    _assert_no_rm(done)
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])
    assert PICKUP_LINE not in done


def test_existing_regular_file_blocks_without_ln(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.write_text("not-a-symlink\n")
    dest.chmod(0o755)
    result = _run_helper(h, h["stable"])
    done = _done_text(result)
    assert dest.is_file()
    assert not dest.is_symlink()
    assert dest.read_text() == "not-a-symlink\n"
    claimed = _claimed_line(done)
    assert str(dest) not in claimed
    assert f"blocked by existing regular file: {dest}" in done
    assert "Run engram-mcp from:" in done
    for line in _ln_lines(done):
        parts = shlex.split(line)
        assert str(dest) not in parts
    _assert_no_rm(done)
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    _assert_sudo_never_prompts(h["sudo_log"])
    assert PICKUP_LINE not in done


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
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        assert dest.is_symlink()
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-doctor")
        claimed = _claimed_line(done)
        assert str(dest) not in claimed
        assert "engram-doctor isn't installed in the venv" in done
        assert "Run engram-doctor from:" not in done
        for line in _ln_lines(done):
            parts = shlex.split(line)
            assert str(src) not in parts and str(dest) not in parts
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_dir_symlink_destination_not_followed(tmp_path):
    h = _harness(tmp_path)
    real = tmp_path / "mcp-as-dir"
    real.mkdir()
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(real)
    result = _run(h, h["stable"])
    nested = real / "engram-mcp"
    assert not nested.exists()
    assert dest.is_symlink()
    assert os.path.samefile(dest, h["venv_bin"] / "engram-mcp")
    done = _done_text(result)
    assert f"blocked by existing directory: {dest}" not in done
    assert "blocked by existing directory:" not in done or str(real) not in done
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])


def test_dir_symlink_repair_executes_without_nesting(tmp_path):
    h = _harness(tmp_path)
    real = tmp_path / "mcp-as-dir"
    real.mkdir()
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(real)
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        matching = [
            line for line in _ln_lines(done) if str(dest) in shlex.split(line)
        ]
        assert len(matching) == 1, done
        _write_working_sudo(h["path_bin"], h["sudo_log"])
        _execute_repair(matching[0], h["path_bin"])
        nested = real / "engram-mcp"
        assert not nested.exists()
        assert dest.is_symlink()
        assert os.path.samefile(dest, h["venv_bin"] / "engram-mcp")
    finally:
        h["stable"].chmod(0o755)


def test_trailing_newline_target_name(tmp_path):
    venv_bin = tmp_path / "venv_nl\n" / "bin"
    h = _harness(tmp_path, venv_bin=venv_bin)
    result = _run_helper(h, h["stable"])
    src = venv_bin / "engram-mcp"
    dest = h["stable"] / "engram-mcp"
    assert "\n" in str(src)
    assert dest.is_symlink()
    assert os.path.samefile(dest, src)
    assert _link_ok(h["stable"], venv_bin, "engram-mcp")
    _assert_summary_matches_disk(result, h["stable"], venv_bin)
    assert PICKUP_LINE in _done_text(result)


def test_case_alias_on_case_insensitive_fs(tmp_path):
    h = _harness(tmp_path)
    if not _fs_case_insensitive(tmp_path):
        pytest.skip("tmp filesystem is case-sensitive")
    src = h["venv_bin"] / "engram-mcp"
    alias = _case_alias(src)
    if alias is None:
        pytest.skip("could not form a case alias of the venv script")
    assert str(alias) != str(src)
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(alias)
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        assert os.path.samefile(dest, src)
        assert _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        done = _done_text(result)
        assert str(dest) in _claimed_line(done)
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    finally:
        h["stable"].chmod(0o755)


def test_absent_stable_dir_repair_executes(tmp_path):
    h = _harness(tmp_path)
    stable = tmp_path / "missing-stable"
    assert not stable.exists()
    result = _run_helper(h, stable)
    done = _done_text(result)
    assert not stable.exists()
    assert PICKUP_LINE not in done
    lines = _ln_lines(done)
    assert len(lines) == len(CMDS), done
    _write_working_sudo(h["path_bin"], h["sudo_log"])
    for line in lines:
        assert "mkdir -p" in line
        _execute_repair(line, h["path_bin"])
    for cmd in CMDS:
        dest = stable / cmd
        assert dest.is_symlink()
        assert os.path.samefile(dest, h["venv_bin"] / cmd)


def test_plain_file_blocker_named_and_preserved(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.write_text("keep-me\n")
    dest.chmod(0o644)
    result = _run_helper(h, h["stable"])
    done = _done_text(result)
    assert dest.read_text() == "keep-me\n"
    assert not dest.is_symlink()
    assert f"blocked by existing regular file: {dest}" in done
    assert _ln_lines(done) == [
        line for line in _ln_lines(done) if str(dest) not in shlex.split(line)
    ]
    _assert_no_rm(done)
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])


def test_capability_failures_degrade_never_abort(tmp_path, monkeypatch, capsys):
    from engram_mcp import stable_links as sl

    h = _harness(tmp_path)
    real_run = sl.subprocess.run
    orig_probe = sl._ln_flag_replaces_dir_symlink
    orig_which = sl.shutil.which

    def run_sudo_missing(argv, *args, **kwargs):
        if argv and argv[0] == "sudo":
            raise FileNotFoundError(2, "No such file or directory", "sudo")
        return real_run(argv, *args, **kwargs)

    def which_no_sudo(name, *args, **kwargs):
        if name == "sudo":
            return None
        return orig_which(name, *args, **kwargs)

    monkeypatch.setattr(sl.subprocess, "run", run_sudo_missing)
    monkeypatch.setattr(sl.shutil, "which", which_no_sudo)
    monkeypatch.setattr(sl, "_ln_flag_replaces_dir_symlink", lambda _flag: False)

    rc = sl.install_and_summarize(str(h["venv_bin"]), str(h["stable"]))
    assert rc == 0
    for cmd in CMDS:
        assert (h["stable"] / cmd).is_symlink()
        assert os.path.samefile(h["stable"] / cmd, h["venv_bin"] / cmd)
    writable_out = capsys.readouterr().out
    assert "=== Done ===" in writable_out
    assert PICKUP_LINE in writable_out

    ro = tmp_path / "ro-bin"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        rc = sl.install_and_summarize(str(h["venv_bin"]), str(ro))
        assert rc == 0
        out = capsys.readouterr().out
        assert "=== Done ===" in out
        assert PICKUP_LINE not in out.split("=== Done ===", 1)[1]
        assert NOFOLLOW_BLOCK in out
        for cmd in CMDS:
            assert not (ro / cmd).exists()
    finally:
        ro.chmod(0o755)

    monkeypatch.setattr(sl, "_ln_flag_replaces_dir_symlink", orig_probe)
    ro2 = tmp_path / "ro-bin-sudo-missing"
    ro2.mkdir()
    ro2.chmod(0o555)
    try:
        rc = sl.install_and_summarize(str(h["venv_bin"]), str(ro2))
        assert rc == 0
        out = capsys.readouterr().out
        assert "=== Done ===" in out
        assert SUDO_MISSING_BLOCK in out
        for cmd in CMDS:
            assert not (ro2 / cmd).exists()
    finally:
        ro2.chmod(0o755)


def test_summary_truth_dangling_missing_source_and_file_dir(tmp_path):
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    src = h["venv_bin"] / "engram-mcp"
    dest.symlink_to(src)
    src.unlink()
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        assert f"{dest} is dangling" in done
        assert f"{dest} points at {src}, which isn't installed" not in done
        assert f"Stable link points elsewhere: {dest}" not in done
        assert "engram-mcp isn't installed in the venv" in done
        assert str(dest) not in _claimed_line(done)
    finally:
        h["stable"].chmod(0o755)
        dest.unlink()
        _write_exec(src, "#!/bin/sh\nexit 0\n")

    dest_doctor = h["stable"] / "engram-doctor"
    src_doctor = h["venv_bin"] / "engram-doctor"
    src_doctor.unlink()
    dest_doctor.write_text("blocker\n")
    result = _run_helper(h, h["stable"])
    done = _done_text(result)
    assert "engram-doctor isn't installed in the venv" in done
    assert f"blocked by existing regular file: {dest_doctor}" in done
    dest_doctor.unlink()
    _write_exec(src_doctor, "#!/bin/sh\nexit 0\n")

    file_dir = tmp_path / "stable-as-file"
    file_dir.write_text("not a directory\n")
    result = _run_helper(h, file_dir)
    done = _done_text(result)
    assert result.returncode == 0
    assert f"blocked by existing regular file: {file_dir}" in done
    for cmd in CMDS:
        child = file_dir / cmd
        assert f": {child}" not in done
    assert PICKUP_LINE not in done


def test_absent_dir_without_sudo_prints_no_sudo_command(tmp_path, monkeypatch, capsys):
    from engram_mcp import stable_links as sl

    h = _harness(tmp_path)
    orig_which = sl.shutil.which

    def which_no_sudo(name, *args, **kwargs):
        if name == "sudo":
            return None
        return orig_which(name, *args, **kwargs)

    monkeypatch.setattr(sl.shutil, "which", which_no_sudo)
    missing = tmp_path / "missing-stable"
    assert not missing.exists()
    rc = sl.install_and_summarize(str(h["venv_bin"]), str(missing))
    assert rc == 0
    assert not missing.exists()
    done = capsys.readouterr().out.split("=== Done ===", 1)[1]
    assert SUDO_MISSING_BLOCK in done
    assert done.count(SUDO_MISSING_BLOCK) == len(CMDS)
    assert "sudo mkdir" not in done
    assert "sudo /bin/ln" not in done
    for line in done.splitlines():
        body = line.split("#", 1)[0].strip()
        if body:
            assert shlex.split(body)[:1] != ["sudo"], line
    assert _ln_lines(done) == []


def test_non_executable_sudo_degrades_exit_zero(tmp_path, monkeypatch, capsys):
    from engram_mcp import stable_links as sl

    h = _harness(tmp_path)
    sudo_path = h["path_bin"] / "sudo"
    sudo_path.chmod(0o644)
    orig_which = sl.shutil.which
    real_run = sl.subprocess.run

    def which_nonexec_sudo(name, *args, **kwargs):
        if name == "sudo":
            return str(sudo_path)
        return orig_which(name, *args, **kwargs)

    def run_permission_error(argv, *args, **kwargs):
        if argv and os.path.basename(str(argv[0])) == "sudo":
            raise PermissionError(13, "Permission denied", argv[0])
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(sl.shutil, "which", which_nonexec_sudo)
    monkeypatch.setattr(sl.subprocess, "run", run_permission_error)
    h["stable"].chmod(0o555)
    try:
        rc = sl.install_and_summarize(str(h["venv_bin"]), str(h["stable"]))
        assert rc == 0
        done = capsys.readouterr().out.split("=== Done ===", 1)[1]
        assert SUDO_MISSING_BLOCK in done
        assert "sudo /bin/ln" not in done
        assert "sudo mkdir" not in done
        for cmd in CMDS:
            assert not (h["stable"] / cmd).exists()
    finally:
        h["stable"].chmod(0o755)


def test_symlink_dotdot_names_realpath_not_dangling(tmp_path):
    h = _harness(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    jump = h["venv_bin"] / "jump"
    jump.symlink_to(elsewhere)
    physical = tmp_path / "engram-mcp"
    _write_exec(physical, "#!/bin/sh\nexit 0\n")
    raw = str(jump / os.pardir / "engram-mcp")
    dest = h["stable"] / "engram-mcp"
    src = h["venv_bin"] / "engram-mcp"
    dest.symlink_to(raw)
    lexical = os.path.normpath(raw)
    resolved = os.path.realpath(dest)
    assert lexical == str(src)
    assert resolved == str(physical)
    assert os.path.exists(resolved)
    src.unlink()
    h["stable"].chmod(0o555)
    try:
        result = _run_helper(h, h["stable"])
        done = _done_text(result)
        assert result.returncode == 0
        assert f"{dest} points at {resolved}" in done
        assert f"{dest} points at {src}" not in done
        assert f"{dest} is dangling" not in done
        assert "dangling" not in done
        assert str(dest) not in _claimed_line(done)
    finally:
        h["stable"].chmod(0o755)


def test_unsearchable_stable_dir_one_inspect_error(tmp_path):
    h = _harness(tmp_path)
    parent = tmp_path / "locked-parent"
    parent.mkdir()
    stable = parent / "bin"
    stable.mkdir()
    parent.chmod(0)
    try:
        result = _run_helper(h, stable)
        assert result.returncode == 0
        done = _done_text(result)
        msg = f"cannot inspect {stable}: permission denied"
        assert done.count(msg) == 1
        assert _ln_lines(done) == []
        assert "blocked by existing" not in done
        assert PICKUP_LINE not in done
    finally:
        parent.chmod(0o755)


def test_probe_and_automatic_sudo_pin_bin_ln_once(tmp_path, monkeypatch, capsys):
    from engram_mcp import stable_links as sl

    h = _harness(tmp_path)
    real_run = sl.subprocess.run
    probes: list[list[str]] = []
    sudo_ln: list[list[str]] = []

    def wrapped(argv, *args, **kwargs):
        cmd0 = str(argv[0]) if argv else ""
        if cmd0 == "/bin/ln":
            probes.append(list(argv))
            return real_run(argv, *args, **kwargs)
        if os.path.basename(cmd0) == "sudo":
            sudo_ln.append(list(argv))
            rest = [a for a in argv[1:] if a != "-n"]
            assert rest[0] != "ln", argv
            assert rest[0] == "/bin/ln", argv
            return subprocess.CompletedProcess(argv, 1, "", "")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(sl.subprocess, "run", wrapped)
    rc = sl.install_and_summarize(str(h["venv_bin"]), str(h["stable"]))
    assert rc == 0
    assert len(probes) == 1
    assert probes[0][0] == "/bin/ln"
    assert sudo_ln == []
    capsys.readouterr()

    probes.clear()
    ro = tmp_path / "ro-stable"
    ro.mkdir()
    ro.chmod(0o555)
    try:
        rc = sl.install_and_summarize(str(h["venv_bin"]), str(ro))
        assert rc == 0
        assert len(probes) == 1
        assert probes[0][0] == "/bin/ln"
        assert sudo_ln
        for argv in sudo_ln:
            rest = [a for a in argv[1:] if a != "-n"]
            assert rest[0] == "/bin/ln"
            assert "ln" not in rest[:1]
    finally:
        ro.chmod(0o755)


def test_fake_working_sudo_rejects_bare_ln(tmp_path):
    h = _harness(tmp_path)
    _write_working_sudo(h["path_bin"], h["sudo_log"])
    src = h["venv_bin"] / "engram-mcp"
    dest = h["stable"] / "engram-mcp"
    result = subprocess.run(
        [str(h["path_bin"] / "sudo"), "-n", "ln", "-sfh", str(src), str(dest)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert not dest.exists()


def test_skip_correct_links_before_sudo(tmp_path):
    """Root-owned (or otherwise unwritable) links that already samefile
    to this venv must not invoke sudo. Helper still exits 0."""
    h = _harness(tmp_path)
    for cmd in CMDS:
        (h["stable"] / cmd).symlink_to(h["venv_bin"] / cmd)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode == 0, result.stdout + result.stderr
        for cmd in CMDS:
            assert os.path.samefile(h["stable"] / cmd, h["venv_bin"] / cmd)
        assert h["sudo_log"].read_text().strip() == ""
        done = _done_text(result)
        assert PICKUP_LINE in done
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_activate_refuses_unwritable_empty_stable(tmp_path):
    """Installer --activate cannot complete when stable links cannot be written."""
    h = _harness(tmp_path)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        for cmd in CMDS:
            assert not (h["stable"] / cmd).exists()
    finally:
        h["stable"].chmod(0o755)


def test_installer_activate_refuses_regular_file_blocker(tmp_path):
    """Installer --activate refuses when a stable name is a regular file."""
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.write_text("keep-me\n")
    dest.chmod(0o644)
    result = _run(h, h["stable"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert dest.read_text() == "keep-me\n"
    assert not dest.is_symlink()


def test_helper_returns_zero_even_for_blockers(tmp_path):
    from engram_mcp import stable_links as sl

    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.write_text("blocker\n")
    rc = sl.install_and_summarize(str(h["venv_bin"]), str(h["stable"]))
    assert rc == 0
    assert dest.read_text() == "blocker\n"
    assert not dest.is_symlink()


def _assert_no_repair_for(done: str, dest: Path) -> None:
    target = str(dest)
    for line in _ln_lines(done):
        assert target not in shlex.split(line), line
    _assert_no_rm(done)


def test_installer_unwritable_empty_suppresses_pickup_and_noninteractive_sudo(tmp_path):
    """r6 :485 via --activate: refusal, no links, no pickup, sudo -n."""
    h = _harness(tmp_path)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        for cmd in CMDS:
            assert not (h["stable"] / cmd).exists()
        done = _done_section(result)
        assert PICKUP_LINE not in done
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
        _assert_sudo_never_prompts(h["sudo_log"])
        assert h["sudo_log"].read_text().strip() != ""
    finally:
        h["stable"].chmod(0o755)


def test_installer_printed_repair_zsh_paste_then_activate_succeeds(tmp_path):
    """r6 :499 via --activate: paste the printed repair, then --activate succeeds."""
    h = _harness(tmp_path)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        lines = _ln_lines(done)
        assert len(lines) == len(CMDS), done
        for cmd in CMDS:
            src = str(h["venv_bin"] / cmd)
            dest = str(h["stable"] / cmd)
            matching = [line for line in lines if dest in shlex.split(line)]
            assert len(matching) == 1, done
            _assert_ln_one_arg_per_path(matching[0], src, dest, sudo=True)
        rerun = _repair_then_activate(h, h["stable"], result)
        for cmd in CMDS:
            assert os.path.samefile(h["stable"] / cmd, h["venv_bin"] / cmd)
            assert (h["stable"] / cmd).is_symlink()
        assert PICKUP_LINE in _done_text(rerun)
    finally:
        h["stable"].chmod(0o755)


def test_installer_preserves_wrong_target_on_denied_relink(tmp_path):
    """r6 :517 via --activate: wrong existing target stays; pickup withheld."""
    h = _harness(tmp_path)
    wrong = tmp_path / "other-engram-mcp"
    wrong.write_text("not-the-venv\n")
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(wrong)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        assert os.path.samefile(dest, wrong)
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        done = _done_section(result)
        assert str(dest) not in _claimed_line(done)
        assert PICKUP_LINE not in done
        assert f"Stable link points elsewhere: {dest}" in done
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_protected_previous_venv_links_still_launch(tmp_path):
    """r6 :541 via --activate: protected previous-venv links still run."""
    prev_bin = tmp_path / "prev-venv" / "bin"
    prev_bin.mkdir(parents=True)
    h = _harness(tmp_path)
    for cmd in CMDS:
        marker = tmp_path / f"ran-{cmd}"
        _write_exec(
            prev_bin / cmd,
            "#!/bin/sh\n"
            f"touch {shlex.quote(str(marker))}\n"
            "exit 0\n",
        )
        (h["stable"] / cmd).symlink_to(prev_bin / cmd)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        assert "Stable commands linked to this venv: none" in done
        assert PICKUP_LINE not in done
        for cmd in CMDS:
            dest = h["stable"] / cmd
            target = os.path.realpath(dest)
            assert target == str((prev_bin / cmd).resolve())
            ran = subprocess.run([str(dest)], capture_output=True, text=True)
            assert ran.returncode == 0, ran.stderr
            assert (tmp_path / f"ran-{cmd}").exists()
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_protected_link_still_launches_previous_install(tmp_path):
    """r6 :579 via --activate: a protected previous install still launches."""
    prev_bin = tmp_path / "prev-venv" / "bin"
    prev_bin.mkdir(parents=True)
    h = _harness(tmp_path)
    marker = tmp_path / "ran-engram-mcp"
    _write_exec(
        prev_bin / "engram-mcp",
        "#!/bin/sh\n"
        f"touch {shlex.quote(str(marker))}\n"
        "exit 0\n",
    )
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(prev_bin / "engram-mcp")
    (h["venv_bin"] / "engram-mcp").unlink()
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        target = os.path.realpath(dest)
        assert target == str((prev_bin / "engram-mcp").resolve())
        ran = subprocess.run([str(dest)], capture_output=True, text=True)
        assert ran.returncode == 0, ran.stderr
        assert marker.exists()
        done = _done_section(result)
        assert PICKUP_LINE not in done
        assert f"Stable link points elsewhere: {dest} -> {target}" in done or (
            f"{dest} points at {target} (a different install)" in done
        )
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_denied_relink_withholds_pickup(tmp_path):
    """r6 :612 via --activate: pickup suppressed when relink is denied."""
    h = _harness(tmp_path)
    wrong = tmp_path / "other-tree"
    wrong.write_text("#!/bin/sh\nexit 0\n")
    wrong.chmod(wrong.stat().st_mode | stat.S_IXUSR)
    (h["stable"] / "engram-mcp").symlink_to(wrong)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        assert PICKUP_LINE not in done
        assert f"Stable link points elsewhere: {h['stable'] / 'engram-mcp'}" in done
        assert not _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_dangling_link_not_claimed(tmp_path):
    """r6 :629 via --activate: no repair for a link whose source is missing.

    install_dispatchers rewrites the three launchers before relink, so the
    missing source is a command name the installer never creates. Relink
    still runs (the three dispatchers are linked).
    """
    h = _harness(tmp_path)
    cmd = "engram-ghost"
    _helper_with_extra_command(h, cmd)
    src = h["venv_bin"] / cmd
    dest = h["stable"] / cmd
    dest.symlink_to(src)
    result = _run(h, h["stable"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert dest.is_symlink()
    assert not src.exists()
    assert not dest.exists()
    done = _done_section(result)
    assert str(dest) not in _claimed_line(done)
    assert f"{dest} is dangling" in done
    assert f"{cmd} isn't installed in the venv" in done
    for line in _ln_lines(done):
        parts = shlex.split(line)
        assert str(src) not in parts and str(dest) not in parts
    for launcher in CMDS:
        assert _link_ok(h["stable"], h["venv_bin"], launcher)
    assert PICKUP_LINE not in done
    _assert_sudo_never_prompts(h["sudo_log"])


def test_installer_keeps_relative_link_without_sudo(tmp_path):
    """r6 :654 via --activate: relative spelling stays; no sudo."""
    h = _harness(tmp_path)
    for cmd in CMDS:
        src = h["venv_bin"] / cmd
        dest = h["stable"] / cmd
        dest.symlink_to(os.path.relpath(src, start=h["stable"]))
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode == 0, result.stdout + result.stderr
        dest = h["stable"] / "engram-mcp"
        assert dest.is_symlink()
        assert not os.path.isabs(os.readlink(dest))
        assert os.path.samefile(dest, h["venv_bin"] / "engram-mcp")
        assert h["sudo_log"].read_text().strip() == ""
        done = _done_text(result)
        assert str(dest) in _claimed_line(done)
        assert PICKUP_LINE in done
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_space_path_quotes_repair_and_zsh_paste(tmp_path):
    """r6 :678 via --activate: spaces are quoted; zsh paste repairs."""
    h = _harness(tmp_path)
    stable = tmp_path / "stable bin"
    stable.mkdir()
    stable.chmod(0o555)
    try:
        result = _run(h, stable)
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        for cmd in CMDS:
            src = str(h["venv_bin"] / cmd)
            dest = str(stable / cmd)
            matching = [
                line for line in _ln_lines(done) if dest in shlex.split(line)
            ]
            assert len(matching) == 1, done
            _assert_ln_one_arg_per_path(matching[0], src, dest, sudo=True)
        rerun = _repair_then_activate(h, stable, result)
        for cmd in CMDS:
            assert os.path.samefile(stable / cmd, h["venv_bin"] / cmd)
        assert PICKUP_LINE in _done_text(rerun)
    finally:
        stable.chmod(0o755)


def test_installer_metacharacter_path_zsh_paste_repair(tmp_path):
    """r6 :732 via --activate: metacharacters survive a zsh paste."""
    h = _harness(tmp_path)
    stable = tmp_path / "stable bin; $`* リンク"
    stable.mkdir()
    stable.chmod(0o555)
    try:
        result = _run(h, stable)
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        for cmd in CMDS:
            src = str(h["venv_bin"] / cmd)
            dest = str(stable / cmd)
            matching = [
                line for line in _ln_lines(done) if dest in shlex.split(line)
            ]
            assert len(matching) == 1, done
            line = matching[0]
            assert "#" not in line, line
            _assert_ln_one_arg_per_path(line, src, dest, sudo=True)
        rerun = _repair_then_activate(h, stable, result)
        for cmd in CMDS:
            assert os.path.samefile(stable / cmd, h["venv_bin"] / cmd)
            assert (stable / cmd).is_symlink()
        assert PICKUP_LINE in _done_text(rerun)
    finally:
        stable.chmod(0o755)


def test_installer_directory_blocker_no_nesting_no_repair(tmp_path):
    """r6 :764 via --activate: a directory blocker is preserved; no nested ln."""
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.mkdir()
    result = _run(h, h["stable"])
    assert result.returncode != 0, result.stdout + result.stderr
    nested = dest / "engram-mcp"
    assert dest.is_dir()
    assert not dest.is_symlink()
    assert not nested.exists()
    done = _done_section(result)
    assert str(dest) not in _claimed_line(done)
    assert f"blocked by existing directory: {dest}" in done
    _assert_no_repair_for(done, dest)
    _assert_run_from_fallback(done, "engram-mcp", h["venv_bin"] / "engram-mcp", h)
    assert PICKUP_LINE not in done
    _assert_sudo_never_prompts(h["sudo_log"])


def test_installer_executable_file_blocker_preserved_no_repair(tmp_path):
    """r6 :787 via --activate: an executable regular file is preserved."""
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.write_text("not-a-symlink\n")
    dest.chmod(0o755)
    result = _run(h, h["stable"])
    assert result.returncode != 0, result.stdout + result.stderr
    assert dest.is_file()
    assert not dest.is_symlink()
    assert dest.read_text() == "not-a-symlink\n"
    done = _done_section(result)
    assert str(dest) not in _claimed_line(done)
    assert f"blocked by existing regular file: {dest}" in done
    _assert_no_repair_for(done, dest)
    _assert_run_from_fallback(done, "engram-mcp", h["venv_bin"] / "engram-mcp", h)
    assert PICKUP_LINE not in done


def test_installer_directory_at_source(tmp_path):
    """r6 :810 via --activate: a directory at the source is kept through relink.

    A directory on a dispatcher name is replaced before relink. Use a command
    install_dispatchers never writes so the directory is still there when
    relink runs.
    """
    h = _harness(tmp_path)
    cmd = "engram-ghost"
    _helper_with_extra_command(h, cmd)
    src = h["venv_bin"] / cmd
    src.mkdir()
    src.chmod(0o755)
    dest = h["stable"] / cmd
    dest.symlink_to(src)
    result = _run(h, h["stable"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert src.is_dir()
    assert not (src / cmd).exists()
    assert dest.is_symlink()
    assert os.path.samefile(dest, src)
    done = _done_section(result)
    assert str(dest) not in _claimed_line(done)
    assert f"{cmd} isn't installed in the venv" in done
    assert f"Run {cmd} from:" not in done
    for line in _ln_lines(done):
        parts = shlex.split(line)
        assert str(src) not in parts and str(dest) not in parts
    for launcher in CMDS:
        assert _link_ok(h["stable"], h["venv_bin"], launcher)
    assert PICKUP_LINE not in done


def test_installer_dir_symlink_printed_repair_no_nesting(tmp_path):
    """r6 :856 via --activate: printed repair replaces a dir symlink, no nest."""
    h = _harness(tmp_path)
    real = tmp_path / "mcp-as-dir"
    real.mkdir()
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(real)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        matching = [
            line for line in _ln_lines(done) if str(dest) in shlex.split(line)
        ]
        assert len(matching) == 1, done
        rerun = _repair_then_activate(h, h["stable"], result)
        nested = real / "engram-mcp"
        assert not nested.exists()
        assert dest.is_symlink()
        assert os.path.samefile(dest, h["venv_bin"] / "engram-mcp")
        assert PICKUP_LINE in _done_text(rerun)
    finally:
        h["stable"].chmod(0o755)


def test_installer_newline_bearing_target(tmp_path):
    """r6 :880 via --activate: a newline in the link target is preserved.

    --activate cannot bake a pyenv root that contains a newline (dispatcher
    render refuses it). An existing newline-bearing alias to a valid
    dispatcher is kept without sudo.
    """
    h = _harness(tmp_path)
    src = h["venv_bin"] / "engram-mcp"
    alias_dir = tmp_path / "target\nbin"
    alias_dir.mkdir()
    alias = alias_dir / "engram-mcp"
    alias.symlink_to(src)
    dest = h["stable"] / "engram-mcp"
    dest.symlink_to(alias)
    assert "\n" in os.readlink(dest)
    for cmd in CMDS:
        if cmd == "engram-mcp":
            continue
        (h["stable"] / cmd).symlink_to(h["venv_bin"] / cmd)
    result = _run(h, h["stable"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert dest.is_symlink()
    assert os.readlink(dest) == str(alias)
    assert "\n" in os.readlink(dest)
    assert os.path.samefile(dest, src)
    assert _link_ok(h["stable"], h["venv_bin"], "engram-mcp")
    assert h["sudo_log"].read_text().strip() == ""
    done = _done_text(result)
    assert str(dest) in _claimed_line(done)
    assert PICKUP_LINE in done
    _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])


def test_installer_keeps_case_alias_without_sudo(tmp_path):
    """r6 :894 via --activate: a case alias stays; no sudo."""
    h = _harness(tmp_path)
    if not _fs_case_insensitive(tmp_path):
        pytest.skip("tmp filesystem is case-sensitive")
    src = h["venv_bin"] / "engram-mcp"
    alias = _case_alias(src)
    if alias is None:
        pytest.skip("could not form a case alias of the venv script")
    assert str(alias) != str(src)
    for cmd in CMDS:
        dest = h["stable"] / cmd
        target = alias if cmd == "engram-mcp" else (h["venv_bin"] / cmd)
        dest.symlink_to(target)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode == 0, result.stdout + result.stderr
        dest = h["stable"] / "engram-mcp"
        assert os.readlink(dest) == str(alias)
        assert os.path.samefile(dest, src)
        assert h["sudo_log"].read_text().strip() == ""
        done = _done_text(result)
        assert str(dest) in _claimed_line(done)
        _assert_summary_matches_disk(result, h["stable"], h["venv_bin"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_absent_stable_dir_mkdir_relink_then_activate(tmp_path):
    """r6 :917 via --activate: mkdir plus relink, then --activate succeeds."""
    h = _harness(tmp_path)
    stable = tmp_path / "missing-stable"
    assert not stable.exists()
    result = _run(h, stable)
    assert result.returncode != 0, result.stdout + result.stderr
    done = _done_section(result)
    assert not stable.exists()
    assert PICKUP_LINE not in done
    lines = _ln_lines(done)
    assert len(lines) == len(CMDS), done
    for line in lines:
        assert "mkdir -p" in line
        _assert_ln_one_arg_per_path(
            line,
            str(h["venv_bin"] / Path(shlex.split(line)[-1]).name),
            shlex.split(line)[-1],
            sudo=True,
            mkdir=str(stable),
        )
    rerun = _repair_then_activate(h, stable, result)
    for cmd in CMDS:
        dest = stable / cmd
        assert dest.is_symlink()
        assert os.path.samefile(dest, h["venv_bin"] / cmd)
    assert PICKUP_LINE in _done_text(rerun)


def test_installer_plain_file_blocker_no_repair(tmp_path):
    """r6 :937 via --activate: plain file preserved; repair does not name it."""
    h = _harness(tmp_path)
    dest = h["stable"] / "engram-mcp"
    dest.write_text("keep-me\n")
    dest.chmod(0o644)
    result = _run(h, h["stable"])
    assert result.returncode != 0, result.stdout + result.stderr
    done = _done_section(result)
    assert dest.read_text() == "keep-me\n"
    assert not dest.is_symlink()
    assert f"blocked by existing regular file: {dest}" in done
    _assert_no_repair_for(done, dest)
    _assert_run_from_fallback(done, "engram-mcp", h["venv_bin"] / "engram-mcp", h)


def test_installer_regular_file_in_place_of_stable_dir(tmp_path):
    """r6 :1016 via --activate: a regular file as STABLE_BIN_DIR is preserved."""
    h = _harness(tmp_path)
    file_dir = tmp_path / "stable-as-file"
    file_dir.write_text("not a directory\n")
    result = _run(h, file_dir)
    assert result.returncode != 0, result.stdout + result.stderr
    done = _done_section(result)
    assert file_dir.read_text() == "not a directory\n"
    assert not file_dir.is_symlink()
    assert f"blocked by existing regular file: {file_dir}" in done
    for cmd in CMDS:
        child = file_dir / cmd
        assert f": {child}" not in done
    _assert_no_repair_for(done, file_dir)
    assert _ln_lines(done) == []
    assert PICKUP_LINE not in done


def test_installer_symlink_physical_dotdot_not_dangling(tmp_path):
    """r6 :1123 via --activate: a physical '..' is named by realpath, not dangling."""
    h = _harness(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    jump = h["venv_bin"] / "jump"
    jump.symlink_to(elsewhere)
    physical = tmp_path / "engram-mcp"
    _write_exec(physical, "#!/bin/sh\nexit 0\n")
    raw = str(jump / os.pardir / "engram-mcp")
    dest = h["stable"] / "engram-mcp"
    src = h["venv_bin"] / "engram-mcp"
    dest.symlink_to(raw)
    lexical = os.path.normpath(raw)
    resolved = os.path.realpath(dest)
    assert lexical == str(src)
    assert resolved == str(physical)
    h["stable"].chmod(0o555)
    try:
        result = _run(h, h["stable"])
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        assert f"{dest} points at {resolved}" in done or (
            f"Stable link points elsewhere: {dest} -> {resolved}" in done
        )
        assert f"{dest} is dangling" not in done
        assert "dangling" not in done
        assert str(dest) not in _claimed_line(done)
        assert os.readlink(dest) == raw
        _assert_sudo_never_prompts(h["sudo_log"])
    finally:
        h["stable"].chmod(0o755)


def test_installer_unsearchable_parent_withholds_repair(tmp_path):
    """r6 :1155 via --activate: an unsearchable parent withholds the repair."""
    h = _harness(tmp_path)
    parent = tmp_path / "locked-parent"
    parent.mkdir()
    stable = parent / "bin"
    stable.mkdir()
    parent.chmod(0)
    try:
        result = _run(h, stable)
        assert result.returncode != 0, result.stdout + result.stderr
        done = _done_section(result)
        msg = f"cannot inspect {stable}: permission denied"
        assert msg in done
        assert _ln_lines(done) == []
        assert "blocked by existing" not in done
        assert PICKUP_LINE not in done
    finally:
        parent.chmod(0o755)
