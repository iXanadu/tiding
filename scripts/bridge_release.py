#!/usr/bin/env python3
"""MCP bridge release tooling: stage, activate, migrate, status, probe.

A box's MCP bridge moves only when this sweep moves the selector
($PYENV_ROOT/engram-bridge/current). Server pull, install.sh and restart.sh
do not install or replace the bridge.

Stdlib only. Never pip-installs into the interpreter that is running this
file; wheels go into a fresh named venv under PYENV_ROOT.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from typing import Any

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
LEGACY_VENV = "cc-memory-3.12"
COMMANDS = ("engram-mcp", "engram-inbox-wait", "engram-doctor")
READY_NAME = "engram-bridge-READY"
MIGRATE_STATE = "migrate-state.json"
PACKAGE = "engram-mcp"
ARCHIVE_PREFIX = "integrations/claude-code"

DISPATCHER_TEMPLATE = """\
#!/bin/sh
# Permanent dispatcher under {legacy}/bin. The physical release is selected
# by $PYENV_ROOT/engram-bridge/current; this file must not follow python to
# the pyenv base, and it must not reread current after the first resolve.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
venv=$(CDPATH= cd -- "$here/.." && pwd)
versions=$(CDPATH= cd -- "$venv/.." && pwd)
root=$(CDPATH= cd -- "$versions/.." && pwd)
D=$(cd -P "$root/engram-bridge/current" && pwd -P) || {{
  echo "{cmd}: no selected bridge release at $root/engram-bridge/current" >&2
  exit 1
}}
unset PYTHONPATH || true
export PYTHONSAFEPATH=1
if [ "${{ENGRAM_DISPATCHER_PROBE:-}}" = "1" ]; then
  exec "$D/bin/python" -I -c "from engram_mcp._build import SHA; print(SHA)"
fi
exec "$D/bin/python" -I "$D/bin/{cmd}" "$@"
"""


class BridgeError(Exception):
    """Operator-facing failure; message is printed, exit 1."""


def full_sha(value: str) -> str:
    sha = value.strip().lower()
    if not SHA_RE.match(sha):
        raise BridgeError(f"need a 40-character lowercase hex SHA, got {value!r}")
    return sha


def app_dir() -> str:
    env = os.environ.get("ENGRAM_BRIDGE_APP_DIR")
    if env:
        return os.path.abspath(env)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))


def pyenv_root() -> str:
    env = os.environ.get("PYENV_ROOT")
    if env:
        return os.path.abspath(env)
    resolver = os.path.join(app_dir(), "scripts", "resolve-venv-python.sh")
    if os.path.isfile(resolver):
        proc = subprocess.run(
            [resolver, "--root"], capture_output=True, text=True
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    home = os.path.expanduser("~/.pyenv")
    if os.path.isdir(home):
        return home
    raise BridgeError("no PYENV_ROOT (set PYENV_ROOT or install pyenv)")


def pyenv_bin(root: str) -> str:
    env = os.environ.get("ENGRAM_BRIDGE_PYENV_BIN")
    if env:
        return env
    resolver = os.path.join(app_dir(), "scripts", "resolve-venv-python.sh")
    if os.path.isfile(resolver):
        proc = subprocess.run(
            [resolver, "--pyenv-bin"], capture_output=True, text=True
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    for candidate in (
        os.path.join(root, "bin", "pyenv"),
        shutil.which("pyenv") or "",
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise BridgeError("pyenv binary not found")


def release_name(sha: str) -> str:
    return f"{LEGACY_VENV}-{sha}"


def versions_dir(root: str) -> str:
    return os.path.join(root, "versions")


def venv_dir(root: str, name: str) -> str:
    return os.path.join(versions_dir(root), name)


def current_path(root: str) -> str:
    return os.path.join(root, "engram-bridge", "current")


def ready_path(venv: str) -> str:
    return os.path.join(venv, READY_NAME)


def lock_path(root: str) -> str:
    return os.path.join(root, "engram-bridge", "lock")


@contextmanager
def release_lock(root: str):
    os.makedirs(os.path.dirname(lock_path(root)), exist_ok=True)
    fd = os.open(lock_path(root), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read_ready(venv: str) -> dict[str, Any] | None:
    path = ready_path(venv)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("sha"):
        return None
    return data


def write_ready(venv: str, payload: dict[str, Any]) -> None:
    path = ready_path(venv)
    if os.path.exists(path):
        existing = read_ready(venv)
        if existing and existing.get("sha") == payload.get("sha"):
            return
        raise BridgeError(f"READY already exists at {path}; refuse overwrite")
    tmp = path + f".tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def file_digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest()


def is_python_script(path: str) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or not os.access(path, os.X_OK):
        return False
    with open(path, "rb") as fh:
        start = fh.read(512)
    if b"\0" in start:
        return False
    text = start.decode("utf-8", "replace")
    first = text.splitlines()[0] if text else ""
    return first.startswith("#!") and "python" in first.lower()


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, **kwargs)


def require_ok(proc: subprocess.CompletedProcess[str], what: str) -> None:
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-2000:]
        raise BridgeError(f"{what} failed (exit {proc.returncode}): {tail}")


def pick_base_python(root: str, pyenv: str) -> str:
    """A 3.12.x interpreter to clone; never a named virtualenv."""
    proc = run([pyenv, "versions", "--bare"], env={**os.environ, "PYENV_ROOT": root})
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    numbered = [
        ln
        for ln in lines
        if ln.startswith("3.12.") and "/" not in ln and "cc-memory" not in ln
    ]
    numbered.sort()
    if numbered:
        candidate = os.path.join(root, "versions", numbered[-1], "bin", "python")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return numbered[-1]
        return numbered[-1]
    explicit = os.environ.get("ENGRAM_BRIDGE_BASE_PYTHON")
    if explicit and os.path.isfile(explicit):
        return explicit
    raise BridgeError("no Python 3.12.x in pyenv to clone a release venv from")


def create_release_venv(root: str, pyenv: str, sha: str) -> str:
    name = release_name(sha)
    dest = venv_dir(root, name)
    if os.path.isdir(dest) and read_ready(dest):
        return dest
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    base = pick_base_python(root, pyenv)
    env = {**os.environ, "PYENV_ROOT": root}
    proc = run([pyenv, "virtualenv", base, name], env=env)
    if proc.returncode != 0:
        # Tests (and a bare temp PYENV_ROOT) stub virtualenv as `python -m venv`.
        fallback_py = os.environ.get("ENGRAM_BRIDGE_BASE_PYTHON") or sys.executable
        dest_parent = os.path.dirname(dest)
        os.makedirs(dest_parent, exist_ok=True)
        proc2 = run([fallback_py, "-m", "venv", dest])
        require_ok(proc2, f"python -m venv {dest}")
    if not os.path.isdir(dest):
        raise BridgeError(f"release venv was not created at {dest}")
    return dest


def extract_commit_package(repo: str, sha: str, dest: str) -> str:
    """git archive of exact commit — never the working tree."""
    proc = subprocess.run(
        ["git", "-C", repo, "archive", "--format=tar", sha, ARCHIVE_PREFIX],
        capture_output=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace")[-2000:]
        raise BridgeError(f"git archive {sha} {ARCHIVE_PREFIX} failed: {err}")
    import tarfile
    from io import BytesIO

    os.makedirs(dest, exist_ok=True)
    with tarfile.open(fileobj=BytesIO(proc.stdout), mode="r:") as tar:
        kwargs = {"filter": "data"} if sys.version_info >= (3, 12) else {}
        tar.extractall(dest, **kwargs)
    pkg = os.path.join(dest, ARCHIVE_PREFIX)
    if not os.path.isfile(os.path.join(pkg, "pyproject.toml")):
        raise BridgeError(
            f"commit {sha} has no {ARCHIVE_PREFIX}/pyproject.toml"
        )
    return pkg


def stamp_build(pkg: str, sha: str) -> None:
    path = os.path.join(pkg, "src", "engram_mcp", "_build.py")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f'SHA = "{sha}"\n')


def build_wheel(pkg: str, wheel_dir: str) -> str:
    os.makedirs(wheel_dir, exist_ok=True)
    base = os.environ.get("ENGRAM_BRIDGE_BASE_PYTHON") or sys.executable
    proc = run(
        [
            base,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "-w",
            wheel_dir,
            pkg,
        ]
    )
    if proc.returncode != 0:
        # Throwaway venv so a box whose tooling python has no setuptools
        # still stages; never pip-installs into the tooling interpreter.
        build_venv = os.path.join(os.path.dirname(wheel_dir), "build-venv")
        proc_v = run([base, "-m", "venv", build_venv])
        require_ok(proc_v, "create throwaway build venv")
        pip = os.path.join(build_venv, "bin", "pip")
        proc_i = run([pip, "install", "--quiet", "setuptools>=75.0", "wheel", "pip"])
        require_ok(proc_i, "install setuptools into throwaway build venv")
        proc = run(
            [pip, "wheel", "--no-deps", "--no-build-isolation", "-w", wheel_dir, pkg]
        )
    require_ok(proc, "pip wheel")
    wheels = [
        os.path.join(wheel_dir, name)
        for name in os.listdir(wheel_dir)
        if name.endswith(".whl") and "engram_mcp" in name.replace("-", "_")
    ]
    if not wheels:
        wheels = [
            os.path.join(wheel_dir, name)
            for name in os.listdir(wheel_dir)
            if name.endswith(".whl")
        ]
    if len(wheels) != 1:
        raise BridgeError(f"expected one wheel, found {wheels!r}")
    return wheels[0]


def venv_python(venv: str) -> str:
    path = os.path.join(venv, "bin", "python")
    if not os.path.isfile(path):
        raise BridgeError(f"no python in {venv}")
    return path


def install_wheel(venv: str, wheel: str) -> None:
    pip = os.path.join(venv, "bin", "pip")
    proc = run([pip, "install", "--no-compile", wheel])
    require_ok(proc, f"pip install {os.path.basename(wheel)}")
    proc = run([os.path.join(venv, "bin", "pip"), "check"])
    require_ok(proc, "pip check")


def origin_is_noneditable(venv: str, python: str) -> None:
    egg = None
    for dirpath, _dirnames, filenames in os.walk(os.path.join(venv, "lib")):
        for name in filenames:
            if name.endswith(".egg-link") or name == "__editable__.pth":
                egg = os.path.join(dirpath, name)
            if name.startswith("__editable___") and name.endswith(".pth"):
                egg = os.path.join(dirpath, name)
    if egg:
        raise BridgeError(f"editable residue at {egg}")
    code = (
        "import json, pathlib, sys\n"
        "from importlib.metadata import distribution\n"
        "dist = distribution('engram-mcp')\n"
        "direct = None\n"
        "for p in dist.files or []:\n"
        "    if str(p).endswith('direct_url.json'):\n"
        "        direct = json.loads(pathlib.Path(dist.locate_file(p)).read_text())\n"
        "        break\n"
        "print('DIRECT', json.dumps(direct))\n"
    )
    proc = run([python, "-I", "-c", code])
    require_ok(proc, "inspect direct_url.json")
    line = ""
    for raw in proc.stdout.splitlines():
        if raw.startswith("DIRECT "):
            line = raw[len("DIRECT ") :]
    data = json.loads(line) if line else None
    if isinstance(data, dict):
        info = data.get("dir_info") or {}
        if info.get("editable"):
            raise BridgeError("installed origin is editable (direct_url.json)")


def verify_isolated(python: str, sha: str) -> None:
    code = (
        "from engram_mcp._build import SHA\n"
        "import engram_mcp, engram_mcp.server, engram_mcp.inbox_wait, engram_mcp.doctor\n"
        "print(SHA)\n"
        "print(engram_mcp.__file__)\n"
    )
    proc = run([python, "-I", "-c", code])
    require_ok(proc, "isolated import")
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines or lines[0] != sha:
        raise BridgeError(f"stamp mismatch: got {lines[:1]!r}, expected {sha}")
    imported = lines[1] if len(lines) > 1 else ""
    if "site-packages" not in imported.replace("\\", "/"):
        raise BridgeError(f"import is not from site-packages: {imported}")


def verify_entry_points(venv: str) -> None:
    for cmd in COMMANDS:
        path = os.path.join(venv, "bin", cmd)
        if not is_python_script(path):
            raise BridgeError(f"{cmd} is missing or not a Python script at {path}")


def cmd_stage(sha: str, repo: str | None = None) -> int:
    sha = full_sha(sha)
    repo = os.path.abspath(repo or app_dir())
    root = pyenv_root()
    pyenv = pyenv_bin(root)
    with release_lock(root):
        dest = venv_dir(root, release_name(sha))
        existing = read_ready(dest) if os.path.isdir(dest) else None
        if existing and existing.get("sha") == sha:
            print(f"already staged {sha} at {dest}")
            return 0
        with tempfile.TemporaryDirectory(prefix="engram-bridge-stage-") as td:
            pkg = extract_commit_package(repo, sha, os.path.join(td, "src"))
            stamp_build(pkg, sha)
            wheel = build_wheel(pkg, os.path.join(td, "wheels"))
            digest = file_digest(wheel)
            venv = create_release_venv(root, pyenv, sha)
            install_wheel(venv, wheel)
            python = venv_python(venv)
            origin_is_noneditable(venv, python)
            verify_isolated(python, sha)
            verify_entry_points(venv)
            version = _dist_version(python)
            write_ready(
                venv,
                {
                    "sha": sha,
                    "version": version,
                    "wheel_digest": digest,
                },
            )
        print(f"staged {sha} -> {venv_dir(root, release_name(sha))}")
        return 0


def _dist_version(python: str) -> str:
    proc = run(
        [
            python,
            "-I",
            "-c",
            "from importlib.metadata import version; print(version('engram-mcp'))",
        ]
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return "0.2.0"


def physical_current(root: str) -> str | None:
    path = current_path(root)
    if not os.path.lexists(path):
        return None
    try:
        return os.path.realpath(path)
    except OSError:
        return None


def verify_through_dispatcher(root: str, sha: str) -> None:
    legacy_bin = os.path.join(venv_dir(root, LEGACY_VENV), "bin")
    dispatcher = os.path.join(legacy_bin, "engram-mcp")
    env = {**os.environ, "ENGRAM_DISPATCHER_PROBE": "1", "PYENV_ROOT": root}
    if os.path.isfile(dispatcher) and os.access(dispatcher, os.X_OK):
        proc = run([dispatcher], env=env)
        if proc.returncode == 0 and proc.stdout.strip() == sha:
            return
        # Dispatcher may be the pre-migration console script; fall through.
    phys = physical_current(root)
    if not phys:
        raise BridgeError("selector current does not resolve")
    python = os.path.join(phys, "bin", "python")
    proc = run(
        [python, "-I", "-c", "from engram_mcp._build import SHA; print(SHA)"],
        env={k: v for k, v in env.items() if k != "PYTHONPATH"},
    )
    require_ok(proc, "verify selected python -I")
    if proc.stdout.strip() != sha:
        raise BridgeError(
            f"selected build stamp is {proc.stdout.strip()!r}, expected {sha}"
        )


def cmd_activate(sha: str) -> int:
    sha = full_sha(sha)
    root = pyenv_root()
    with release_lock(root):
        _activate_locked(root, sha)
    print(f"activated {sha}")
    return 0


def _activate_locked(root: str, sha: str) -> None:
    venv = venv_dir(root, release_name(sha))
    ready = read_ready(venv)
    if not ready or ready.get("sha") != sha:
        raise BridgeError(f"no READY manifest for {sha} at {venv}")
    current = current_path(root)
    os.makedirs(os.path.dirname(current), exist_ok=True)
    if os.path.lexists(current) and not os.path.islink(current):
        raise BridgeError(f"{current} exists and is not a symlink")
    old: str | None = None
    if os.path.islink(current):
        old = os.readlink(current)
    tmp = current + f".tmp.{os.getpid()}.{os.getpid()}"
    # Same-directory temp + os.replace is the atomic swap.
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(venv, tmp)
    try:
        os.replace(tmp, current)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        verify_through_dispatcher(root, sha)
    except Exception:
        _restore_selector(current, old)
        raise


def _restore_selector(current: str, old: str | None) -> None:
    tmp = current + f".restore.{os.getpid()}"
    try:
        if old is None:
            if os.path.lexists(current):
                os.unlink(current)
            return
        os.symlink(old, tmp)
        os.replace(tmp, current)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def find_legacy_python(root: str) -> str:
    """Existing cc-memory-3.12 python, walking dual roots before --root fallback."""
    resolver = os.path.join(app_dir(), "scripts", "resolve-venv-python.sh")
    if os.path.isfile(resolver):
        proc = run([resolver, LEGACY_VENV, "python"])
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    direct = os.path.join(venv_dir(root, LEGACY_VENV), "bin", "python")
    if os.path.isfile(direct) and os.access(direct, os.X_OK):
        return direct
    raise BridgeError(
        f"no {LEGACY_VENV} python found (searched resolver then {direct})"
    )


def inspect_legacy(python: str, expected_sha: str) -> dict[str, Any]:
    code = r"""
import json, sys
from importlib.metadata import distribution
import engram_mcp
dist = distribution("engram-mcp")
direct = None
for p in dist.files or []:
    if str(p).endswith("direct_url.json"):
        direct = json.loads(open(dist.locate_file(p), encoding="utf-8").read())
        break
print("FILE", engram_mcp.__file__)
print("DIRECT", json.dumps(direct))
"""
    proc = run([python, "-I", "-c", code])
    if proc.returncode != 0:
        return {
            "ok": False,
            "reason": (proc.stderr or proc.stdout or "inspect failed")[-500:],
        }
    file_line = ""
    direct = None
    for raw in proc.stdout.splitlines():
        if raw.startswith("FILE "):
            file_line = raw[5:]
        elif raw.startswith("DIRECT "):
            try:
                direct = json.loads(raw[7:])
            except json.JSONDecodeError:
                direct = None
    if isinstance(direct, dict) and (direct.get("dir_info") or {}).get("editable"):
        url = direct.get("url") or ""
        path = url[7:] if url.startswith("file://") else ""
        if not path or not os.path.isdir(path):
            return {"ok": False, "reason": "editable mapping path missing"}
        git = run(["git", "-C", path, "rev-parse", "HEAD"])
        dirty = run(["git", "-C", path, "status", "--porcelain"])
        if git.returncode != 0:
            return {"ok": False, "reason": f"mapped path is not a git tree: {path}"}
        head = git.stdout.strip()
        if head != expected_sha:
            return {
                "ok": False,
                "reason": f"mapped commit {head} is not {expected_sha}",
            }
        if dirty.stdout.strip():
            return {"ok": False, "reason": f"mapped tree is dirty: {path}"}
        return {
            "ok": True,
            "kind": "editable",
            "path": path,
            "file": file_line,
            "sha": head,
        }
    # Already a wheel? Accept if the stamp matches.
    stamp = run(
        [python, "-I", "-c", "from engram_mcp._build import SHA; print(SHA)"]
    )
    if stamp.returncode == 0 and stamp.stdout.strip() == expected_sha:
        return {
            "ok": True,
            "kind": "wheel",
            "file": file_line,
            "sha": expected_sha,
        }
    return {
        "ok": False,
        "reason": "ambiguous origin (not a clean editable map of the requested SHA, and no matching stamp)",
    }


def dispatcher_body(cmd: str) -> str:
    return DISPATCHER_TEMPLATE.format(cmd=cmd, legacy=LEGACY_VENV)


def install_dispatchers(root: str) -> None:
    bin_dir = os.path.join(venv_dir(root, LEGACY_VENV), "bin")
    os.makedirs(bin_dir, exist_ok=True)
    for cmd in COMMANDS:
        dest = os.path.join(bin_dir, cmd)
        tmp = dest + f".tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(dispatcher_body(cmd))
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)


def uninstall_legacy(python: str) -> None:
    proc = run([python, "-I", "-m", "pip", "uninstall", "-y", PACKAGE])
    # pip uninstall exits 0 even when already gone in recent pip; tolerate either.
    if proc.returncode != 0 and "as it is not installed" not in (proc.stdout + proc.stderr):
        require_ok(proc, "pip uninstall engram-mcp")


def relink_stable(root: str) -> int:
    src = os.path.join(app_dir(), "integrations", "claude-code", "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from engram_mcp.stable_links import install_and_summarize

    python = os.path.join(venv_dir(root, LEGACY_VENV), "bin", "python")
    stable = os.environ.get("STABLE_BIN_DIR", "/usr/local/bin")
    return install_and_summarize(os.path.dirname(python), stable)


def migrate_state_path(root: str) -> str:
    return os.path.join(root, "engram-bridge", MIGRATE_STATE)


def load_migrate_state(root: str) -> dict[str, Any]:
    path = migrate_state_path(root)
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_migrate_state(root: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(migrate_state_path(root)), exist_ok=True)
    tmp = migrate_state_path(root) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, migrate_state_path(root))


def cmd_migrate(sha: str) -> int:
    sha = full_sha(sha)
    root = pyenv_root()
    with release_lock(root):
        state = load_migrate_state(root)
        if state.get("sha") not in (None, sha):
            # A different migration is recorded; start a new one.
            state = {"sha": sha, "done": []}
        state["sha"] = sha
        done = list(state.get("done") or [])

        def mark(step: str) -> None:
            if step not in done:
                done.append(step)
            state["done"] = done
            save_migrate_state(root, state)

        if "inspect" not in done:
            python = find_legacy_python(root)
            info = inspect_legacy(python, sha)
            if not info.get("ok"):
                raise BridgeError(
                    f"inspect refused (ambiguity or mismatch): {info.get('reason')}"
                )
            print(f"inspect: {info.get('kind')} at {info.get('file')}")
            mark("inspect")

        if "activate" not in done:
            _activate_locked(root, sha)
            mark("activate")

        if "uninstall" not in done:
            python = find_legacy_python(root)
            uninstall_legacy(python)
            mark("uninstall")

        if "dispatchers" not in done:
            install_dispatchers(root)
            mark("dispatchers")

        if "links" not in done:
            relink_stable(root)
            mark("links")

        verify_through_dispatcher(root, sha)
        mark("done")
        print(f"migrated selector to {sha}")
        return 0


def selected_sha(root: str) -> str | None:
    phys = physical_current(root)
    if not phys:
        return None
    ready = read_ready(phys)
    if ready:
        return str(ready.get("sha") or "") or None
    name = os.path.basename(phys)
    prefix = LEGACY_VENV + "-"
    if name.startswith(prefix) and SHA_RE.match(name[len(prefix) :]):
        return name[len(prefix) :]
    return None


def origin_of(root: str) -> str:
    sha = selected_sha(root)
    if sha:
        venv = venv_dir(root, release_name(sha))
        if read_ready(venv):
            return "wheel"
    try:
        python = find_legacy_python(root)
    except BridgeError:
        return "none"
    code = r"""
import json
from importlib.metadata import distribution
try:
    dist = distribution("engram-mcp")
except Exception:
    print("none")
    raise SystemExit
direct = None
for p in dist.files or []:
    if str(p).endswith("direct_url.json"):
        direct = json.loads(open(dist.locate_file(p), encoding="utf-8").read())
        break
if direct and (direct.get("dir_info") or {}).get("editable"):
    print("legacy-editable")
else:
    print("wheel-or-unknown")
"""
    proc = run([python, "-I", "-c", code])
    kind = (proc.stdout or "").strip() or "unknown"
    return kind


def cmd_status() -> int:
    root = pyenv_root()
    sha = selected_sha(root)
    current = current_path(root)
    phys = physical_current(root)
    origin = origin_of(root)
    version = ""
    if phys:
        ready = read_ready(phys)
        if ready:
            version = str(ready.get("version") or "")
            sha = sha or str(ready.get("sha") or "")
    state = "READY" if sha and phys and read_ready(phys) else origin
    if origin in ("legacy-editable",) and not sha:
        state = "LEGACY"
    print(f"pyenv_root: {root}")
    print(f"current: {current}")
    print(f"physical: {phys or ''}")
    print(f"sha: {sha or ''}")
    print(f"version: {version}")
    print(f"origin: {origin}")
    print(f"state: {state}")
    print(f"next_launch: {version} ({(sha or '')[:7]})".rstrip() if sha else "next_launch:")
    return 0


def collect_probe(root: str | None = None) -> dict[str, Any]:
    """Read-only local probe for bridge-versions.sh."""
    try:
        root = root or pyenv_root()
    except BridgeError as exc:
        return {"state": "UNKNOWN", "error": str(exc)}
    current = current_path(root)
    phys = physical_current(root)
    sha = selected_sha(root)
    origin = origin_of(root)
    version = ""
    stamp = ""
    imported = ""
    if phys and os.path.isfile(os.path.join(phys, "bin", "python")):
        python = os.path.join(phys, "bin", "python")
        proc = run(
            [
                python,
                "-I",
                "-c",
                "from engram_mcp._build import SHA; import engram_mcp, importlib.metadata as m; "
                "print(SHA); print(engram_mcp.__file__); print(m.version('engram-mcp'))",
            ]
        )
        if proc.returncode == 0:
            parts = proc.stdout.splitlines()
            stamp = parts[0] if parts else ""
            imported = parts[1] if len(parts) > 1 else ""
            version = parts[2] if len(parts) > 2 else ""
        ready = read_ready(phys) or {}
        version = version or str(ready.get("version") or "")
    state = "READY"
    if origin == "legacy-editable":
        state = "LEGACY"
    elif not phys:
        state = "UNKNOWN"
    elif sha and stamp and stamp != sha:
        state = "DRIFT"
    elif not sha:
        state = "UNKNOWN"
    links_ok = True
    legacy_bin = os.path.join(venv_dir(root, LEGACY_VENV), "bin")
    for cmd in COMMANDS:
        path = os.path.join(legacy_bin, cmd)
        if not os.path.isfile(path):
            links_ok = False
    return {
        "state": state,
        "sha": sha or "",
        "version": version,
        "origin": origin,
        "physical": phys or "",
        "current": current,
        "stamp": stamp,
        "imported": imported,
        "links_ok": links_ok,
        "next_launch": f"{version} ({(sha or stamp or '')[:7]})".strip(),
    }


def cmd_probe() -> int:
    json.dump(collect_probe(), sys.stdout)
    sys.stdout.write("\n")
    return 0


def cmd_versions(inventory_path: str, ssh: str, batch: int) -> int:
    rows = []
    with open(inventory_path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                rows.append((parts[0] if parts else "?", "MISSING", parts))
                continue
            rows.append((parts[0], parts[1], parts))
    expected = [r[0] for r in rows]
    results: dict[str, dict[str, Any]] = {}
    gaps = 0
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pending = list(rows)
    self_py = os.path.abspath(__file__)

    def run_one(name: str, host: str) -> dict[str, Any]:
        if host in ("local", "localhost", "-"):
            data = collect_probe()
            data["host"] = name
            data["via"] = "local"
            return data
        proc = subprocess.run(
            ssh.split()
            + [
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=8",
                host,
                "python3",
                "-",
                "--probe",
            ],
            input=open(self_py, encoding="utf-8").read(),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return {
                "host": name,
                "state": "UNREACHABLE",
                "error": (proc.stderr or proc.stdout or "")[-300:],
                "via": host,
            }
        try:
            data = json.loads(proc.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return {
                "host": name,
                "state": "UNKNOWN",
                "error": "unparseable probe",
                "via": host,
            }
        data["host"] = name
        data["via"] = host
        return data

    i = 0
    while i < len(pending):
        chunk = pending[i : i + max(1, batch)]
        i += len(chunk)
        for name, host, _parts in chunk:
            if host == "MISSING":
                results[name] = {"host": name, "state": "missing"}
                gaps += 1
                continue
            data = run_one(name, host)
            results[name] = data
            if data.get("state") in (
                "UNREACHABLE",
                "UNKNOWN",
                "DRIFT",
                "LEGACY",
                "missing",
            ):
                gaps += 1

    for name in expected:
        data = results.get(name) or {"host": name, "state": "missing"}
        if name not in results:
            gaps += 1
        print(
            f"{now} {data.get('host', name)} "
            f"next={data.get('next_launch') or data.get('state')} "
            f"origin={data.get('origin', '')} "
            f"state={data.get('state')}"
        )
        if data.get("state") == "LEGACY":
            print(f"  LEGACY mapping: {data.get('imported') or data.get('physical') or ''}")
    missing = [n for n in expected if n not in results]
    for name in missing:
        print(f"{now} {name} next= state=missing")
    if gaps or missing:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Stage, activate and migrate immutable MCP bridge releases."
    )
    p.add_argument("--status", action="store_true", help="read-only status (default)")
    p.add_argument("--stage", metavar="FULL_SHA", help="build and install a release venv")
    p.add_argument("--activate", metavar="FULL_SHA", help="point current at a staged SHA (also rollback)")
    p.add_argument("--migrate", metavar="OLD_SHA", help="resumable cutover from legacy editable to SHA")
    p.add_argument("--probe", action="store_true", help="JSON probe of this box (read-only)")
    p.add_argument("--versions", metavar="INVENTORY", help="fleet probe (used by bridge-versions.sh)")
    p.add_argument("--ssh", default="ssh", help="ssh executable for --versions")
    p.add_argument("--batch", type=int, default=4, help="bounded SSH batch size")
    p.add_argument("--repo", default="", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ops = [
        bool(args.status),
        bool(args.stage),
        bool(args.activate),
        bool(args.migrate),
        bool(args.probe),
        bool(args.versions),
    ]
    if sum(ops) > 1:
        print("specify only one of --status --stage --activate --migrate --probe --versions", file=sys.stderr)
        return 2
    try:
        if args.stage:
            return cmd_stage(args.stage, repo=args.repo or None)
        if args.activate:
            return cmd_activate(args.activate)
        if args.migrate:
            return cmd_migrate(args.migrate)
        if args.probe:
            return cmd_probe()
        if args.versions:
            return cmd_versions(args.versions, ssh=args.ssh, batch=args.batch)
        return cmd_status()
    except BridgeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
