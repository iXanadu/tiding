"""Install and summarize fleet-stable command symlinks.

The MCP wrapper installer calls this with the verified venv interpreter so
path decisions never go through the shell. Links are created without
following the destination: a temp symlink in the same directory is
os.replace'd onto the dest only when dest is missing or is itself a symlink.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile

COMMANDS = ("engram-mcp", "engram-inbox-wait", "engram-doctor")
ADMIN_LABEL = "# needs an administrator"
PICKUP_LINE = (
    "New Claude Code sessions will pick up the updated wrapper automatically"
)
PICKUP_NOTE = (
    "(the MCP bridge is spawned per-session; no restart needed)."
)


def is_exec_regular_file(path: str) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and os.access(path, os.X_OK)


def blocker_kind(path: str) -> str | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "entry"
    if stat.S_ISLNK(st.st_mode):
        return None
    if stat.S_ISDIR(st.st_mode):
        return "directory"
    if stat.S_ISREG(st.st_mode):
        return "regular file"
    return "entry"


def link_resolves_to(dest: str, src: str) -> bool:
    try:
        st = os.lstat(dest)
    except OSError:
        return False
    if not stat.S_ISLNK(st.st_mode):
        return False
    if not is_exec_regular_file(src):
        return False
    try:
        return os.path.samefile(dest, src)
    except OSError:
        return False


def _quote_cmd(parts: list[str]) -> str:
    return " ".join(shlex.quote(p) for p in parts)


def detect_ln_nofollow_flag() -> str:
    """Return -sfh or -sfn after probing ln; never guess from the OS name."""
    for flag in ("-sfh", "-sfn"):
        if _ln_flag_replaces_dir_symlink(flag):
            return flag
    raise RuntimeError(
        "ln supports neither -sfh nor -sfn; cannot print a no-follow repair"
    )


def _ln_flag_replaces_dir_symlink(flag: str) -> bool:
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "srcfile")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write("x\n")
        realdir = os.path.join(td, "realdir")
        os.mkdir(realdir)
        dest = os.path.join(td, "dest")
        os.symlink(realdir, dest)
        result = subprocess.run(
            ["ln", flag, src, dest],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return False
        nested = os.path.join(realdir, "srcfile")
        if os.path.lexists(nested):
            return False
        try:
            st = os.lstat(dest)
        except OSError:
            return False
        return stat.S_ISLNK(st.st_mode) and os.readlink(dest) == src


def atomic_symlink(src: str, dest: str) -> None:
    dest_dir = os.path.dirname(dest) or "."
    last_error: OSError | None = None
    for _ in range(8):
        tmp = os.path.join(
            dest_dir, f".engram-link-{os.getpid()}-{secrets.token_hex(8)}"
        )
        try:
            os.symlink(src, tmp)
        except FileExistsError as exc:
            last_error = exc
            continue
        kind = blocker_kind(dest)
        if kind is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise FileExistsError(f"{dest} is a {kind}")
        try:
            os.replace(tmp, dest)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return
    raise OSError(last_error or "could not allocate a temp symlink name")


def _sudo_ln(src: str, dest: str, flag: str) -> bool:
    result = subprocess.run(
        ["sudo", "-n", "ln", flag, src, dest],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _print_blocker(dest: str, kind: str) -> None:
    print(f"  blocked by existing {kind}: {dest}")


def _print_admin_ln(src: str, dest: str, flag: str, *, mkdir_dir: str | None) -> None:
    print(f"  {ADMIN_LABEL}")
    if mkdir_dir is not None:
        line = (
            f"{_quote_cmd(['sudo', 'mkdir', '-p', mkdir_dir])}"
            f" && {_quote_cmd(['sudo', 'ln', flag, src, dest])}"
        )
    else:
        line = _quote_cmd(["sudo", "ln", flag, src, dest])
    print(f"  {line}")


def install_and_summarize(venv_bin_dir: str, stable_bin_dir: str) -> int:
    flag = detect_ln_nofollow_flag()
    dir_exists = os.path.isdir(stable_bin_dir)
    dir_writable = dir_exists and os.access(stable_bin_dir, os.W_OK)

    for cmd in COMMANDS:
        src = os.path.join(venv_bin_dir, cmd)
        dest = os.path.join(stable_bin_dir, cmd)
        if not is_exec_regular_file(src):
            print(f"WARNING: {cmd} not found in venv — skipping symlink")
            continue
        kind = blocker_kind(dest)
        if kind is not None:
            continue
        if not dir_exists:
            continue
        if dir_writable:
            try:
                atomic_symlink(src, dest)
            except OSError as exc:
                print(
                    f"WARNING: could not symlink {dest} ({exc}; "
                    "continuing — venv path still works)"
                )
                continue
            print(f"Symlink: {dest} -> {src}")
            continue
        if _sudo_ln(src, dest, flag):
            print(f"Symlink: {dest} -> {src}")
        else:
            print(
                f"WARNING: could not symlink {dest} "
                "(continuing — venv path still works)"
            )

    print()
    print("=== Done ===")
    linked: list[str] = []
    elsewhere: list[str] = []
    for cmd in COMMANDS:
        src = os.path.join(venv_bin_dir, cmd)
        dest = os.path.join(stable_bin_dir, cmd)
        if link_resolves_to(dest, src):
            linked.append(dest)
            continue
        try:
            st = os.lstat(dest)
        except OSError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            elsewhere.append(dest)
        if not is_exec_regular_file(src):
            print(f"{cmd} isn't installed in the venv")
            continue
        print(f"Run {cmd} from: {shlex.quote(src)}")
        kind = blocker_kind(dest)
        if kind is not None:
            _print_blocker(dest, kind)
            continue
        if not dir_exists:
            _print_admin_ln(src, dest, flag, mkdir_dir=stable_bin_dir)
            continue
        if dir_writable:
            print(f"  {_quote_cmd(['ln', flag, src, dest])}")
            continue
        _print_admin_ln(src, dest, flag, mkdir_dir=None)

    if linked:
        print("Stable commands: " + " ".join(linked))
    else:
        print("Stable commands: (none on disk)")

    expected = [
        os.path.join(stable_bin_dir, cmd)
        for cmd in COMMANDS
        if is_exec_regular_file(os.path.join(venv_bin_dir, cmd))
    ]
    all_ok = bool(expected) and all(
        link_resolves_to(os.path.join(stable_bin_dir, cmd), os.path.join(venv_bin_dir, cmd))
        for cmd in COMMANDS
        if is_exec_regular_file(os.path.join(venv_bin_dir, cmd))
    ) and all(
        is_exec_regular_file(os.path.join(venv_bin_dir, cmd)) for cmd in COMMANDS
    )
    if all_ok:
        print(PICKUP_LINE)
        print(PICKUP_NOTE)
    else:
        for dest in elsewhere:
            print(f"Stable link points elsewhere: {dest}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv-python", required=True)
    parser.add_argument("--stable-bin-dir", required=True)
    args = parser.parse_args(argv)
    venv_bin_dir = os.path.dirname(args.venv_python)
    return install_and_summarize(venv_bin_dir, args.stable_bin_dir)


if __name__ == "__main__":
    sys.exit(main())
