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
import signal
import stat
import subprocess
import sys
import tempfile
import time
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
# by the recorded pyenv root's engram-bridge/current. That root is written
# at stage/migrate time from the real install location; never walk $0
# (a pyenv alias would redirect that walk to versions/<base>/envs/...).
set -eu
root='{root}'
D=$(cd -P "$root/engram-bridge/current" && pwd -P) || {{
  echo "{cmd}: no selected bridge release at $root/engram-bridge/current" >&2
  exit 1
}}
unset PYTHONPATH || true
export PYTHONSAFEPATH=1
if [ "${{ENGRAM_DISPATCHER_PROBE:-}}" = "1" ]; then
  printf '%s\\n' "$D/bin/python" "$D/bin/{cmd}"
  exit 0
fi
exec "$D/bin/python" -I "$D/bin/{cmd}" "$@"
"""
# 93e876a / 42b0e46 / ad8c5f9: byte-identical baked root, no probe branch.
BAKED_DISPATCHER_TEMPLATE = """\
#!/bin/sh
# Permanent dispatcher under {legacy}/bin. The physical release is selected
# by the recorded pyenv root's engram-bridge/current. That root is written
# at stage/migrate time from the real install location; never walk $0
# (a pyenv alias would redirect that walk to versions/<base>/envs/...).
set -eu
root='{root}'
D=$(cd -P "$root/engram-bridge/current" && pwd -P) || {{
  echo "{cmd}: no selected bridge release at $root/engram-bridge/current" >&2
  exit 1
}}
unset PYTHONPATH || true
export PYTHONSAFEPATH=1
exec "$D/bin/python" -I "$D/bin/{cmd}" "$@"
"""
# f026793 walked $0 and probed the installed SHA.
F026793_DISPATCHER_TEMPLATE = """\
#!/bin/sh
# Permanent dispatcher under {legacy}/bin. The physical release is selected
# by $PYENV_ROOT/engram-bridge/current; this file must not follow python to
# the pyenv base, and it must not reread current after the first resolve.
# Resolve THIS file (follow a stable-bin symlink) so dirname is the venv
# bin, never /usr/local/bin or $HOME/.local/bin.
set -eu
target=$0
case $target in
  /*) ;;
  *) target=$(pwd)/$target ;;
esac
n=0
while [ -L "$target" ] && [ "$n" -lt 32 ]; do
  link=$(readlink "$target")
  dir=$(CDPATH= cd -- "$(dirname -- "$target")" && pwd)
  case $link in
    /*) target=$link ;;
    *) target="$dir/$link" ;;
  esac
  n=$((n + 1))
done
here=$(CDPATH= cd -- "$(dirname -- "$target")" && pwd)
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
KIND_CURRENT = "current"
KIND_BAKED = "baked"
KIND_F026 = "f026793"
ENTRY_TARGETS = {
    "engram-mcp": "engram_mcp.server:main",
    "engram-inbox-wait": "engram_mcp.inbox_wait:main",
    "engram-doctor": "engram_mcp.doctor:main",
}
BAKED_ROOT_RE = re.compile(r"^root='([^']+)'", re.M)

PROBE_TIMEOUT_DEFAULT = 20.0
DEFAULT_STABLE_BIN_DIR = "/usr/local/bin"
LEGACY_NEXT_STEPS = """\
next_steps:
  1. freeze the mapped tree (no git pull on that checkout)
  2. get the tooling from a separate checkout
  3. scripts/install-mcp-wrapper.sh --stage <40-char-sha>
  4. scripts/install-mcp-wrapper.sh --migrate <40-char-sha>
"""


class BridgeError(Exception):
    """Operator-facing failure; message is printed, exit 1."""


class InspectFailure(BridgeError):
    """Release inspection or route check failed.

    bucket is one of: link, import, metadata.
    stamp is the installed SHA when the inspector learned it.
    """

    def __init__(self, bucket: str, message: str, *, stamp: str = "") -> None:
        super().__init__(message)
        if bucket not in ("link", "import", "metadata"):
            bucket = "import"
        self.bucket = bucket
        self.stamp = stamp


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


def candidate_pyenv_roots(timeout: float | None = None) -> list[str]:
    """Search order when PYENV_ROOT is unset: user then system roots."""
    env = os.environ.get("PYENV_ROOT")
    if env:
        return [os.path.abspath(env)]
    found: list[str] = []
    for candidate in (
        os.path.expanduser("~/.pyenv"),
        "/usr/local/pyenv",
        "/opt/pyenv",
    ):
        if os.path.isdir(candidate) and candidate not in found:
            found.append(candidate)
    resolver = os.path.join(app_dir(), "scripts", "resolve-venv-python.sh")
    if os.path.isfile(resolver):
        try:
            proc = subprocess.run(
                [resolver, "--root"],
                capture_output=True,
                text=True,
                timeout=probe_timeout() if timeout is None else timeout,
            )
        except subprocess.TimeoutExpired:
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            resolved = proc.stdout.strip()
            if resolved not in found:
                found.insert(0, resolved)
    return found


def pyenv_root() -> str:
    env = os.environ.get("PYENV_ROOT")
    if env:
        return os.path.abspath(env)
    found = candidate_pyenv_roots()
    if found:
        return found[0]
    raise BridgeError("no PYENV_ROOT (set PYENV_ROOT or install pyenv)")


def probe_timeout() -> float:
    raw = os.environ.get("ENGRAM_BRIDGE_PROBE_TIMEOUT", str(PROBE_TIMEOUT_DEFAULT))
    try:
        return max(1.0, float(raw))
    except ValueError:
        return PROBE_TIMEOUT_DEFAULT


def root_from_venv_python(python: str) -> str:
    """.../versions/<venv>/bin/python → pyenv root."""
    return os.path.abspath(
        os.path.join(os.path.dirname(python), os.pardir, os.pardir, os.pardir)
    )


def is_our_dispatcher(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read(2000)
    except OSError:
        return False
    return "engram-bridge/current" in text and os.access(path, os.X_OK)


def pyenv_bin(root: str) -> str:
    env = os.environ.get("ENGRAM_BRIDGE_PYENV_BIN")
    if env:
        return env
    resolver = os.path.join(app_dir(), "scripts", "resolve-venv-python.sh")
    if os.path.isfile(resolver):
        try:
            proc = subprocess.run(
                [resolver, "--pyenv-bin"],
                capture_output=True,
                text=True,
                timeout=probe_timeout(),
            )
        except subprocess.TimeoutExpired:
            proc = None
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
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
    python = os.path.join(venv, "bin", "python")
    if not os.path.isfile(python) or not os.access(python, os.X_OK):
        raise BridgeError(f"READY requires a runnable venv python at {python}")
    proc = run([python, "-I", "-c", "import sys; print(sys.executable)"], timeout=probe_timeout())
    require_ok(proc, "READY python -I probe")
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


def run(cmd: list[str], timeout: float | None = None, **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, text=True, capture_output=True, timeout=timeout, **kwargs
    )


def _launch(
    cmd: list[str],
    *,
    path: str,
    timeout: float | None = None,
    **kwargs,
) -> subprocess.CompletedProcess[str]:
    """subprocess.run that turns exec failures into InspectFailure."""
    try:
        return run(cmd, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        raise
    except OSError as exc:
        raise InspectFailure("import", f"{path} launch failed: {exc}") from exc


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


def _is_selected_venv(root: str, dest: str) -> bool:
    phys = physical_current(root)
    if not phys:
        return False
    try:
        if os.path.lexists(dest) and os.path.samefile(phys, dest):
            return True
    except OSError:
        pass
    return os.path.realpath(phys) == os.path.realpath(dest)


def _remove_incomplete_venv(dest: str) -> None:
    """Drop a half-built dest. Unlink pyenv aliases; rmtree real trees."""
    if os.path.islink(dest):
        os.unlink(dest)
        return
    if os.path.isdir(dest):
        shutil.rmtree(dest)
        return
    if os.path.lexists(dest):
        os.unlink(dest)


def create_release_venv(root: str, pyenv: str, sha: str) -> str:
    name = release_name(sha)
    dest = venv_dir(root, name)
    existing = read_ready(dest) if os.path.lexists(dest) else None
    if existing and existing.get("sha") == sha:
        return dest
    if existing and existing.get("sha") != sha:
        raise BridgeError(
            f"READY at {dest} is for {existing.get('sha')}, not {sha}; "
            "refuse to install into an existing venv"
        )
    if _is_selected_venv(root, dest):
        raise BridgeError(
            f"refusing to mutate the selected release at {dest} "
            "(current still points here; restore READY or activate another SHA first)"
        )
    if os.path.lexists(dest):
        _remove_incomplete_venv(dest)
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


def _remaining(deadline: float | None) -> float:
    if deadline is None:
        return probe_timeout()
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("inspect_release", probe_timeout())
    return max(0.1, left)


INSPECT_SOURCE = r"""
import base64, hashlib, json, os, re, stat, sys, sysconfig
from importlib.metadata import distribution
from pathlib import Path

spec = json.loads(sys.argv[1])

def fail(bucket, msg, **extra):
    payload = {"ok": False, "bucket": bucket, "error": msg}
    payload.update(extra)
    print(json.dumps(payload), flush=True)
    raise SystemExit(1)

try:
    venv = spec["venv"]
    expected = spec["sha"]
    commands = spec["commands"]
    targets = spec["targets"]
    prefix = sys.prefix
    if os.path.realpath(prefix) != os.path.realpath(venv):
        fail("metadata", f"sys.prefix {prefix!r} is not venv {venv!r}")
    venv_real = os.path.realpath(venv)
    purelib = sysconfig.get_path("purelib")
    pure_real = os.path.realpath(purelib)
    try:
        if os.path.commonpath([pure_real, venv_real]) != venv_real:
            fail("metadata", f"site-packages {purelib!r} not under venv {venv!r}")
    except ValueError:
        fail("metadata", f"site-packages {purelib!r} not under venv {venv!r}")

    for dirpath, _dirnames, filenames in os.walk(os.path.join(venv, "lib")):
        for name in filenames:
            if name.endswith(".egg-link") or name == "__editable__.pth":
                fail("metadata", f"editable residue at {os.path.join(dirpath, name)}")
            if name.startswith("__editable___") and name.endswith(".pth"):
                fail("metadata", f"editable residue at {os.path.join(dirpath, name)}")

    dist = distribution("engram-mcp")
    dist_path = str(getattr(dist, "_path", "") or dist.locate_file(""))
    try:
        if os.path.commonpath([os.path.realpath(dist_path), venv_real]) != venv_real:
            fail("metadata", f"dist origin {dist_path!r} not under venv")
    except ValueError:
        fail("metadata", f"dist origin {dist_path!r} not under venv")

    direct = None
    for p in dist.files or []:
        if str(p).endswith("direct_url.json"):
            direct = json.loads(Path(dist.locate_file(p)).read_text())
            break
    if isinstance(direct, dict) and (direct.get("dir_info") or {}).get("editable"):
        fail("metadata", "installed origin is editable (direct_url.json)")

    import engram_mcp
    import engram_mcp.server
    import engram_mcp.inbox_wait
    import engram_mcp.doctor
    import engram_mcp._build

    for mod in (engram_mcp, engram_mcp.server, engram_mcp.inbox_wait, engram_mcp.doctor, engram_mcp._build):
        origin = getattr(mod, "__file__", None) or ""
        if not origin:
            fail("import", f"{mod.__name__} has no __file__")
        real = os.path.realpath(origin)
        try:
            under = os.path.commonpath([real, pure_real]) == pure_real
        except ValueError:
            under = False
        if not under or "site-packages" not in origin.replace("\\", "/"):
            fail("import", f"{mod.__name__} origin {origin!r} not under site-packages")

    eps = list(dist.entry_points.select(group="console_scripts"))
    for cmd in commands:
        hits = [ep for ep in eps if ep.name == cmd]
        if len(hits) != 1:
            fail("import", f"console_scripts {cmd!r} count {len(hits)}")
        ep = hits[0]
        want = targets[cmd]
        got = ep.value
        if got != want:
            fail("import", f"{cmd} entry point {got!r} != {want!r}")
        obj = ep.load()
        if not callable(obj):
            fail("import", f"{cmd} loaded {obj!r} is not callable")

    sha = getattr(engram_mcp._build, "SHA", None)
    if not isinstance(sha, str) or not sha:
        fail("metadata", "missing/invalid stamp")
    if sha != expected:
        fail("metadata", f"stamp mismatch: got {sha!r}, expected {expected}", sha=sha)

    build_py = None
    for p in dist.files or []:
        rel = str(p).replace("\\", "/")
        if rel.endswith("engram_mcp/_build.py"):
            build_py = Path(dist.locate_file(p))
            break
    if build_py is None:
        loaded = Path(getattr(engram_mcp._build, "__file__", "") or "")
        if loaded.suffix == ".pyc":
            loaded = loaded.with_suffix(".py")
        build_py = loaded
    if not build_py or not build_py.is_file():
        fail("metadata", "missing/invalid stamp file")
    source = build_py.read_bytes()
    compile(source, str(build_py), "exec")
    match = re.search(r'^SHA\s*=\s*["\']([0-9a-f]{40})["\']', source.decode("utf-8"), re.M)
    if not match or match.group(1) != sha:
        fail("metadata", "stamp source disagrees with loaded SHA")

    def b64_sha256(data):
        return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode("ascii").rstrip("=")

    def norm(p):
        return os.path.normcase(os.path.normpath(os.path.realpath(p)))

    def record_entry(dest):
        dest_n = norm(dest)
        for p in dist.files or []:
            try:
                located = str(dist.locate_file(p))
            except Exception:
                continue
            if norm(located) == dest_n:
                return p
        return None

    def check_recorded(path, executable):
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            fail("import", f"{path} is not a regular file")
        if executable and not os.access(path, os.X_OK):
            fail("import", f"{path} is not executable")
        rec = record_entry(path)
        if rec is None:
            fail("import", f"{path} missing from RECORD")
        h = rec.hash
        if h is None:
            fail("import", f"{path} RECORD hash absent")
        mode = getattr(h, "mode", None)
        value = getattr(h, "value", None)
        if not mode or not value:
            fail("import", f"{path} RECORD hash absent")
        if mode != "sha256":
            fail("import", f"{path} RECORD hash mode {mode!r}")
        data = open(path, "rb").read()
        try:
            compile(data, path, "exec")
        except SyntaxError as exc:
            fail("import", f"{path} does not compile: {exc}")
        if b64_sha256(data) != value:
            fail("import", f"{path} RECORD hash mismatch")

    for cmd in commands:
        check_recorded(os.path.join(venv, "bin", cmd), True)
    check_recorded(str(build_py), False)

    print(json.dumps({
        "ok": True,
        "sha": sha,
        "version": dist.version,
        "origin": engram_mcp.__file__,
        "prefix": prefix,
        "purelib": purelib,
    }), flush=True)
except SystemExit:
    raise
except Exception as exc:
    print(json.dumps({"ok": False, "bucket": "import", "error": type(exc).__name__ + ": " + str(exc)}), flush=True)
    raise SystemExit(1)
"""


def inspect_release(
    venv: str,
    expected_sha: str,
    deadline: float | None = None,
    *,
    selected_root: str | None = None,
) -> dict[str, Any]:
    """Offline identity + integrity of a staged venv. Never calls main."""
    expected_sha = full_sha(expected_sha)
    venv_abs = os.path.abspath(venv)
    want_name = release_name(expected_sha)
    if os.path.basename(os.path.realpath(venv_abs)) != want_name:
        raise InspectFailure(
            "metadata",
            f"venv {venv_abs} is not {want_name}",
        )
    if selected_root is not None:
        want = venv_dir(selected_root, want_name)
        if os.path.realpath(venv_abs) != os.path.realpath(want):
            raise InspectFailure(
                "metadata",
                f"selected directory {venv_abs} is not {want}",
            )
        phys = physical_current(selected_root)
        if not phys or os.path.realpath(phys) != os.path.realpath(venv_abs):
            raise InspectFailure(
                "metadata",
                f"selector does not point at {want}",
            )
    ready = read_ready(venv_abs)
    if ready is not None and ready.get("sha") != expected_sha:
        raise InspectFailure(
            "metadata",
            f"READY.sha {ready.get('sha')!r} != {expected_sha}",
            stamp=str(ready.get("sha") or ""),
        )
    python = os.path.join(venv_abs, "bin", "python")
    if not os.path.isfile(python) or not os.access(python, os.X_OK):
        raise InspectFailure("import", f"no python in {venv_abs}")
    payload = json.dumps(
        {
            "venv": venv_abs,
            "sha": expected_sha,
            "commands": list(COMMANDS),
            "targets": dict(ENTRY_TARGETS),
        }
    )
    proc = _launch(
        [python, "-I", "-B", "-c", INSPECT_SOURCE, payload],
        path=python,
        timeout=_remaining(deadline),
    )
    data = None
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            data = parsed
            break
    if not isinstance(data, dict):
        tail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-2000:]
        raise InspectFailure(
            "import",
            f"inspect returned no JSON (exit {proc.returncode}): {tail}",
        )
    if proc.returncode != 0 or not data.get("ok"):
        bucket = str(data.get("bucket") or "import")
        raise InspectFailure(
            bucket,
            str(data.get("error") or "inspect failed"),
            stamp=str(data.get("sha") or ""),
        )
    for key in ("sha", "version", "origin"):
        if key not in data:
            raise InspectFailure("import", f"inspect JSON missing {key}")
    if data["sha"] != expected_sha:
        raise InspectFailure(
            "metadata",
            f"stamp mismatch: got {data['sha']!r}, expected {expected_sha}",
            stamp=str(data["sha"]),
        )
    return data


def _render_dispatcher(template: str, cmd: str, root: str) -> str:
    if "'" in root or "\n" in root or "\r" in root:
        raise BridgeError(f"pyenv root contains unsafe characters: {root!r}")
    return template.format(cmd=cmd, legacy=LEGACY_VENV, root=root)


def classify_dispatcher_body(data: bytes, cmd: str, root: str) -> str | None:
    """Exact byte match against known dispatcher templates. No newline translation."""
    if data == _render_dispatcher(DISPATCHER_TEMPLATE, cmd, root).encode("utf-8"):
        return KIND_CURRENT
    if data == _render_dispatcher(BAKED_DISPATCHER_TEMPLATE, cmd, root).encode("utf-8"):
        return KIND_BAKED
    if data == _render_dispatcher(F026793_DISPATCHER_TEMPLATE, cmd, root).encode("utf-8"):
        return KIND_F026
    return None


def _read_dispatcher_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError as exc:
        raise InspectFailure("link", f"cannot read {path}: {exc}") from exc


def _require_dispatcher_file(path: str, cmd: str, root: str) -> tuple[str, bytes]:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise InspectFailure("link", f"dispatcher missing at {path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode) or not os.access(path, os.X_OK):
        raise InspectFailure(
            "link", f"dispatcher is not a regular executable at {path}"
        )
    data = _read_dispatcher_bytes(path)
    kind = classify_dispatcher_body(data, cmd, root)
    if kind is None:
        raise InspectFailure("import", f"unsupported dispatcher body at {path}")
    return kind, data


def _require_stable_link(link: str, dispatcher: str) -> None:
    if not os.path.lexists(link):
        raise InspectFailure("link", f"stable launcher missing at {link}")
    if not os.path.islink(link):
        raise InspectFailure("link", f"stable launcher {link} is not a symlink")
    try:
        if not os.path.samefile(link, dispatcher):
            raise InspectFailure(
                "link",
                f"stable launcher {link} does not resolve to {dispatcher}",
            )
    except OSError as exc:
        raise InspectFailure(
            "link",
            f"stable launcher {link} is not samefile {dispatcher}: {exc}",
        ) from exc


def _probe_current(path: str, cmd: str, root: str, deadline: float | None) -> None:
    env = {**os.environ, "ENGRAM_DISPATCHER_PROBE": "1", "PYENV_ROOT": root}
    proc = _launch([path], path=path, env=env, timeout=_remaining(deadline))
    if proc.returncode != 0:
        raise InspectFailure(
            "import",
            f"{path} probe exit {proc.returncode}: {(proc.stderr or proc.stdout or '')[-500:]}",
        )
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln != ""]
    phys = physical_current(root)
    if not phys:
        raise InspectFailure("link", "selector current does not resolve")
    want_py = os.path.join(phys, "bin", "python")
    want_cmd = os.path.join(phys, "bin", cmd)
    if len(lines) < 2 or lines[0] != want_py or lines[1] != want_cmd:
        raise InspectFailure(
            "import",
            f"{path} probe paths {lines[:2]!r} != {[want_py, want_cmd]!r}",
        )


def _probe_f026(path: str, sha: str, root: str, deadline: float | None) -> None:
    env = {**os.environ, "ENGRAM_DISPATCHER_PROBE": "1", "PYENV_ROOT": root}
    proc = _launch([path], path=path, env=env, timeout=_remaining(deadline))
    if proc.returncode != 0:
        raise InspectFailure(
            "import",
            f"{path} probe exit {proc.returncode}: {(proc.stderr or proc.stdout or '')[-500:]}",
        )
    got = (proc.stdout or "").strip().splitlines()[-1] if (proc.stdout or "").strip() else ""
    if got != sha:
        raise InspectFailure("import", f"{path} probe SHA {got!r} != {sha}")


def _probe_baked(
    path: str,
    cmd: str,
    root: str,
    deadline: float | None,
    data: bytes,
) -> None:
    exec_line = f'exec "$D/bin/python" -I "$D/bin/{cmd}" "$@"'.encode("utf-8")
    replacement = f'printf "%s\\n" "$D/bin/python" "$D/bin/{cmd}"'.encode("utf-8")
    if exec_line not in data:
        raise InspectFailure("import", f"{path} baked exec line missing")
    replaced = data.replace(exec_line, replacement, 1)
    if replaced == data:
        raise InspectFailure("import", f"{path} could not rewrite exec")
    fd, tmp = tempfile.mkstemp(prefix="engram-baked-probe-")
    try:
        os.write(fd, replaced)
        os.close(fd)
        fd = -1
        os.chmod(tmp, 0o755)
        proc = _launch(
            [tmp],
            path=path,
            env={**os.environ, "PYENV_ROOT": root},
            timeout=_remaining(deadline),
        )
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
    if proc.returncode != 0:
        raise InspectFailure(
            "import",
            f"{path} simulated probe exit {proc.returncode}: {(proc.stderr or proc.stdout or '')[-500:]}",
        )
    lines = [ln for ln in (proc.stdout or "").splitlines() if ln != ""]
    phys = physical_current(root)
    if not phys:
        raise InspectFailure("link", "selector current does not resolve")
    want_py = os.path.join(phys, "bin", "python")
    want_cmd = os.path.join(phys, "bin", cmd)
    if len(lines) < 2 or lines[0] != want_py or lines[1] != want_cmd:
        raise InspectFailure(
            "import",
            f"{path} simulated paths {lines[:2]!r} != {[want_py, want_cmd]!r}",
        )


def _probe_launcher(
    path: str,
    cmd: str,
    root: str,
    sha: str,
    kind: str,
    deadline: float | None,
    data: bytes | None = None,
) -> None:
    if kind == KIND_CURRENT:
        _probe_current(path, cmd, root, deadline)
        return
    if kind == KIND_F026:
        _probe_f026(path, sha, root, deadline)
        return
    if kind == KIND_BAKED:
        body = data if data is not None else _read_dispatcher_bytes(path)
        _probe_baked(path, cmd, root, deadline, body)
        return
    raise InspectFailure("import", f"unsupported dispatcher kind {kind!r} at {path}")


def verify_routes(
    root: str,
    sha: str,
    deadline: float | None = None,
    *,
    probe: bool = True,
    require_stable: bool = True,
) -> None:
    """Exact dispatcher bodies and stable symlinks. Optional live probe."""
    stable_dir = os.environ.get("STABLE_BIN_DIR", DEFAULT_STABLE_BIN_DIR)
    for cmd in COMMANDS:
        dispatcher = dispatcher_path(root, cmd)
        kind, data = _require_dispatcher_file(dispatcher, cmd, root)
        link = os.path.join(stable_dir, cmd)
        if require_stable or os.path.lexists(link):
            _require_stable_link(link, dispatcher)
        if probe:
            _probe_launcher(dispatcher, cmd, root, sha, kind, deadline, data)
            if os.path.lexists(link):
                _probe_launcher(
                    link, cmd, root, sha, kind, deadline, _read_dispatcher_bytes(link)
                )


def cmd_stage(sha: str, repo: str | None = None) -> int:
    sha = full_sha(sha)
    repo = os.path.abspath(repo or app_dir())
    root = pyenv_root()
    pyenv = pyenv_bin(root)
    with release_lock(root):
        dest = venv_dir(root, release_name(sha))
        existing = read_ready(dest) if os.path.lexists(dest) else None
        if existing and existing.get("sha") == sha:
            inspect_release(dest, sha)
            print(f"already staged {sha} at {dest}")
            return 0
        if existing and existing.get("sha") != sha:
            raise BridgeError(
                f"READY at {dest} is for {existing.get('sha')}, not {sha}; "
                "refuse to install into an existing venv"
            )
        if _is_selected_venv(root, dest) and not (existing and existing.get("sha") == sha):
            raise BridgeError(
                f"refusing to mutate the selected release at {dest}"
            )
        with tempfile.TemporaryDirectory(prefix="engram-bridge-stage-") as td:
            pkg = extract_commit_package(repo, sha, os.path.join(td, "src"))
            stamp_build(pkg, sha)
            wheel = build_wheel(pkg, os.path.join(td, "wheels"))
            digest = file_digest(wheel)
            venv = create_release_venv(root, pyenv, sha)
            install_wheel(venv, wheel)
            python = venv_python(venv)
            origin_is_noneditable(venv, python)
            info = inspect_release(venv, sha)
            write_ready(
                venv,
                {
                    "sha": sha,
                    "version": info["version"],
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


def dispatcher_path(root: str, cmd: str = "engram-mcp") -> str:
    return os.path.join(venv_dir(root, LEGACY_VENV), "bin", cmd)


def preflight_release(root: str, sha: str, deadline: float | None = None) -> str:
    """Validate a staged venv before the selector moves."""
    venv = venv_dir(root, release_name(sha))
    ready = read_ready(venv)
    if not ready or ready.get("sha") != sha:
        raise BridgeError(f"no READY manifest for {sha} at {venv}")
    inspect_release(venv, sha, deadline)
    return venv


def verify_through_dispatcher(
    root: str, sha: str, deadline: float | None = None
) -> None:
    phys = physical_current(root)
    if not phys:
        raise InspectFailure("link", "selector current does not resolve")
    inspect_release(phys, sha, deadline, selected_root=root)
    verify_routes(root, sha, deadline, probe=True, require_stable=True)


def cmd_activate(sha: str) -> int:
    sha = full_sha(sha)
    root = pyenv_root()
    with release_lock(root):
        _activate_locked(root, sha)
    print(f"activated {sha}")
    return 0


def _activate_locked(
    root: str, sha: str, *, through_dispatcher: bool = True
) -> None:
    deadline = time.monotonic() + probe_timeout()
    venv = preflight_release(root, sha, deadline)
    if through_dispatcher:
        # Fresh activate (no pending pip uninstall) writes dispatchers first
        # so post-swap verify cannot fall back to a raw python.
        install_dispatchers(root)
        relink_stable(root)
        verify_routes(root, sha, deadline, probe=False, require_stable=True)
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
    restored = False

    def rollback() -> None:
        nonlocal restored
        if restored:
            return
        restored = True
        if os.path.lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        _restore_selector(current, old)

    def _on_sigint(signum: int, frame: object) -> None:
        rollback()
        raise KeyboardInterrupt()

    handler_installed = False
    prev_handler = None
    try:
        prev_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _on_sigint)
        handler_installed = True
    except ValueError:
        # signal.signal is main-thread only; concurrent activate tests
        # still have the except-KeyboardInterrupt rollback.
        handler_installed = False
    try:
        try:
            os.replace(tmp, current)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if through_dispatcher:
            verify_through_dispatcher(root, sha, deadline)
        else:
            inspect_release(venv, sha, deadline)
    except (Exception, KeyboardInterrupt):
        rollback()
        raise
    finally:
        if handler_installed:
            signal.signal(signal.SIGINT, prev_handler)


def _restore_selector(current: str, old: str | None) -> None:
    tmp = current + f".restore.{os.getpid()}"
    try:
        if old is None:
            if os.path.lexists(current):
                os.unlink(current)
            return
        if os.path.lexists(tmp):
            os.unlink(tmp)
        os.symlink(old, tmp)
        os.replace(tmp, current)
    except OSError as exc:
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise BridgeError(
            f"failed to restore selector to {old!r} at {current}: {exc}"
        ) from exc


def find_legacy_python(root: str, timeout: float | None = None) -> str:
    """Existing cc-memory-3.12 python, walking dual roots before --root fallback."""
    resolver = os.path.join(app_dir(), "scripts", "resolve-venv-python.sh")
    if os.path.isfile(resolver):
        proc = run(
            [resolver, LEGACY_VENV, "python"],
            timeout=probe_timeout() if timeout is None else timeout,
        )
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
        file_real = os.path.realpath(file_line) if file_line else ""
        map_real = os.path.realpath(path)
        if not file_real or not (
            file_real == map_real
            or file_real.startswith(map_real.rstrip(os.sep) + os.sep)
        ):
            return {
                "ok": False,
                "reason": (
                    f"import path {file_line!r} disagrees with direct_url "
                    f"mapping {path!r}"
                ),
            }
        return {
            "ok": True,
            "kind": "editable",
            "path": path,
            "file": file_line,
            "sha": head,
            "python": python,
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


def dispatcher_body(cmd: str, root: str) -> str:
    return _render_dispatcher(DISPATCHER_TEMPLATE, cmd, root)


def baked_root_from_dispatcher(path: str) -> str | None:
    try:
        with open(path, "rb") as fh:
            data = fh.read(4000)
    except OSError:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    match = BAKED_ROOT_RE.search(text)
    return match.group(1) if match else None


def install_dispatchers(root: str) -> None:
    bin_dir = os.path.join(venv_dir(root, LEGACY_VENV), "bin")
    os.makedirs(bin_dir, exist_ok=True)
    for cmd in COMMANDS:
        dest = os.path.join(bin_dir, cmd)
        tmp = dest + f".tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(dispatcher_body(cmd, root))
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)


def uninstall_legacy(python: str, *, allow_absent: bool = False) -> None:
    proc = run([python, "-I", "-m", "pip", "uninstall", "-y", PACKAGE])
    text = (proc.stdout or "") + (proc.stderr or "")
    absent = "as it is not installed" in text or "not installed" in text.lower()
    if proc.returncode != 0:
        if absent and allow_absent:
            return
        if absent:
            raise BridgeError(
                "pip uninstall: engram-mcp already absent, but uninstall was "
                "not checkpointed as started"
            )
        require_ok(proc, "pip uninstall engram-mcp")


def relink_stable(root: str) -> int:
    import importlib.util

    path = os.path.join(
        app_dir(), "integrations", "claude-code", "src", "engram_mcp", "stable_links.py"
    )
    if not os.path.isfile(path):
        raise BridgeError(f"stable_links.py missing at {path}")
    spec = importlib.util.spec_from_file_location("_engram_stable_links", path)
    if spec is None or spec.loader is None:
        raise BridgeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    python = os.path.join(venv_dir(root, LEGACY_VENV), "bin", "python")
    stable = os.environ.get("STABLE_BIN_DIR", DEFAULT_STABLE_BIN_DIR)
    return mod.install_and_summarize(os.path.dirname(python), stable)


def stable_links_ok(root: str) -> bool:
    import importlib.util

    path = os.path.join(
        app_dir(), "integrations", "claude-code", "src", "engram_mcp", "stable_links.py"
    )
    if not os.path.isfile(path):
        return False
    spec = importlib.util.spec_from_file_location("_engram_stable_links_ok", path)
    if spec is None or spec.loader is None:
        return False
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    venv_bin = os.path.join(venv_dir(root, LEGACY_VENV), "bin")
    stable = os.environ.get("STABLE_BIN_DIR", DEFAULT_STABLE_BIN_DIR)
    for cmd in COMMANDS:
        src = os.path.join(venv_bin, cmd)
        dest = os.path.join(stable, cmd)
        if not mod.is_exec_regular_file(src):
            return False
        if not mod.link_resolves_to(dest, src):
            return False
    return True


def _mapping_checkpoint(info: dict[str, Any]) -> dict[str, str]:
    path = str(info.get("path") or info.get("file") or "")
    return {
        "path": os.path.abspath(path) if path else "",
        "realpath": os.path.realpath(path) if path else "",
        "sha": str(info.get("sha") or ""),
        "kind": str(info.get("kind") or ""),
    }


def _mapping_matches(ckpt: Any, info: dict[str, Any]) -> bool:
    live = _mapping_checkpoint(info)
    if isinstance(ckpt, dict):
        ckpt_real = str(ckpt.get("realpath") or "")
        if not ckpt_real:
            ckpt_path = str(ckpt.get("path") or "")
            ckpt_real = os.path.realpath(ckpt_path) if ckpt_path else ""
        ckpt_sha = str(ckpt.get("sha") or "")
        ckpt_kind = str(ckpt.get("kind") or "")
    else:
        ckpt_path = str(ckpt or "")
        ckpt_real = os.path.realpath(ckpt_path) if ckpt_path else ""
        ckpt_sha = str(info.get("sha") or "")
        ckpt_kind = str(info.get("kind") or "")
    if live["realpath"] != ckpt_real:
        return False
    if ckpt_sha and live["sha"] != ckpt_sha:
        return False
    if ckpt_kind and live["kind"] != ckpt_kind:
        return False
    return True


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


def _legacy_python_or_none(root: str, timeout: float | None = None) -> str | None:
    try:
        return find_legacy_python(root, timeout=timeout)
    except (BridgeError, subprocess.TimeoutExpired):
        return None


def _package_present(python: str) -> bool:
    proc = run(
        [
            python,
            "-I",
            "-c",
            "from importlib.metadata import distribution; distribution('engram-mcp')",
        ],
        timeout=probe_timeout(),
    )
    return proc.returncode == 0


def cmd_migrate(sha: str) -> int:
    sha = full_sha(sha)
    preferred = pyenv_root()
    found_python = _legacy_python_or_none(preferred)
    # Bind every migrate step to the root that actually holds the live
    # cc-memory-3.12 python. An empty preferred PYENV_ROOT must not inspect
    # one tree and uninstall/write dispatchers in another.
    if found_python:
        root = root_from_venv_python(found_python)
    else:
        root = preferred
    with release_lock(root):
        state = load_migrate_state(root)
        if state.get("sha") not in (None, sha):
            # A different migration is recorded; start a new one.
            state = {"sha": sha, "done": []}
        state["sha"] = sha
        state["root"] = root
        done = list(state.get("done") or [])

        def mark(step: str) -> None:
            if step not in done:
                done.append(step)
            state["done"] = done
            save_migrate_state(root, state)

        python: str | None = state.get("python") or found_python
        fresh = python is None

        if "inspect" not in done:
            if fresh:
                print("inspect: fresh install (no legacy python)")
                mark("inspect")
            else:
                info = inspect_legacy(python, sha)
                if not info.get("ok"):
                    raise BridgeError(
                        f"inspect refused (ambiguity or mismatch): {info.get('reason')}"
                    )
                print(f"inspect: {info.get('kind')} at {info.get('file')}")
                # Keep the venv wrapper path. realpath(python) follows the
                # venv symlink to the pyenv base, which is the wrong interpreter.
                state["python"] = python
                state["mapping"] = _mapping_checkpoint(info)
                mark("inspect")

        if "activate" not in done:
            # Do not write dispatchers yet: pip uninstall of the legacy
            # editable would delete console-script names we just wrote.
            _activate_locked(root, sha, through_dispatcher=False)
            mark("activate")

        if "uninstall" not in done:
            if fresh:
                mark("uninstall")
            else:
                pinned = state.get("python")
                live = _legacy_python_or_none(root)
                started = "uninstall-started" in done
                if not pinned or not live:
                    raise BridgeError(
                        "uninstall refused: inspected python is no longer bound"
                    )
                if os.path.normpath(live) != os.path.normpath(pinned):
                    raise BridgeError(
                        f"uninstall refused: live python {live} is not the "
                        f"inspected python {pinned}"
                    )
                if started:
                    if _package_present(pinned):
                        info = inspect_legacy(pinned, sha)
                        if not info.get("ok") or not _mapping_matches(
                            state.get("mapping"), info
                        ):
                            raise BridgeError(
                                "revalidate before uninstall refused: mapping "
                                "(path and checkout identity) differs from inspect"
                            )
                    uninstall_legacy(pinned, allow_absent=True)
                    mark("uninstall")
                else:
                    info = inspect_legacy(pinned, sha)
                    if not info.get("ok"):
                        raise BridgeError(
                            f"revalidate before uninstall refused: {info.get('reason')}"
                        )
                    if not _mapping_matches(state.get("mapping"), info):
                        raise BridgeError(
                            "revalidate before uninstall refused: mapping "
                            "(path and checkout identity) differs from inspect"
                        )
                    mark("uninstall-started")
                    uninstall_legacy(pinned, allow_absent=False)
                    mark("uninstall")

        if "dispatchers" not in done:
            install_dispatchers(root)
            mark("dispatchers")

        if "links" not in done:
            relink_stable(root)
            if not stable_links_ok(root):
                raise BridgeError(
                    "stable links could not be made correct; leaving links/done unset"
                )
            mark("links")
        elif not stable_links_ok(root):
            raise BridgeError(
                "stable links incorrect on retry; on-disk check is not skipped"
            )

        deadline = time.monotonic() + probe_timeout()
        verify_routes(root, sha, deadline, probe=True, require_stable=True)
        verify_through_dispatcher(root, sha, deadline)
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


def origin_of(root: str, timeout: float | None = None) -> str:
    sha = selected_sha(root)
    if sha:
        venv = venv_dir(root, release_name(sha))
        if read_ready(venv):
            return "wheel"
    try:
        python = find_legacy_python(root, timeout=timeout)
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
    try:
        proc = run(
            [python, "-I", "-c", code],
            timeout=probe_timeout() if timeout is None else timeout,
        )
    except subprocess.TimeoutExpired:
        return "unknown"
    kind = (proc.stdout or "").strip() or "unknown"
    return kind


def cmd_status() -> int:
    root = pyenv_root()
    data = release_verdict(root, time.monotonic() + probe_timeout())
    print(f"pyenv_root: {root}")
    print(f"current: {data.get('current') or ''}")
    print(f"physical: {data.get('physical') or ''}")
    print(f"sha: {data.get('sha') or ''}")
    print(f"version: {data.get('version') or ''}")
    print(f"origin: {data.get('origin') or ''}")
    print(f"state: {data.get('state') or 'UNKNOWN'}")
    if data.get("mapping"):
        print(f"mapping: {data['mapping']}")
    sha = data.get("sha") or ""
    version = data.get("version") or ""
    print(f"next_launch: {version} ({sha[:7]})".rstrip() if sha else "next_launch:")
    if data.get("state") == "LEGACY":
        print(LEGACY_NEXT_STEPS.rstrip())
    return 0


def legacy_mapping(root: str, timeout: float | None = None) -> str:
    python = _legacy_python_or_none(root, timeout=timeout)
    if not python:
        return ""
    code = r"""
import json
from importlib.metadata import distribution
import engram_mcp
direct = None
try:
    dist = distribution("engram-mcp")
    for p in dist.files or []:
        if str(p).endswith("direct_url.json"):
            direct = json.loads(open(dist.locate_file(p), encoding="utf-8").read())
            break
except Exception:
    pass
url = ""
if isinstance(direct, dict):
    url = direct.get("url") or ""
print(engram_mcp.__file__)
print(url)
"""
    try:
        proc = run(
            [python, "-I", "-c", code],
            timeout=probe_timeout() if timeout is None else timeout,
        )
    except subprocess.TimeoutExpired:
        return ""
    if proc.returncode != 0:
        return ""
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    imported = lines[0] if lines else ""
    url = lines[1] if len(lines) > 1 else ""
    path = url[7:] if url.startswith("file://") else url
    return path or imported


def dispatchers_run(root: str, sha: str) -> bool:
    if not sha:
        return False
    data = release_verdict(root, time.monotonic() + probe_timeout())
    return (
        data.get("state") == "READY"
        and data.get("sha") == sha
        and (data.get("failures") or {}).get("link", 1) == 0
        and (data.get("failures") or {}).get("import", 1) == 0
        and (data.get("failures") or {}).get("metadata", 1) == 0
    )


def _choose_probe_root(
    root: str | None, deadline: float
) -> str:
    if root:
        return os.path.abspath(root)

    def remaining() -> float:
        return max(0.1, deadline - time.monotonic())

    chosen = None
    stable_dir = os.environ.get("STABLE_BIN_DIR", DEFAULT_STABLE_BIN_DIR)
    for cmd in COMMANDS:
        link = os.path.join(stable_dir, cmd)
        baked = baked_root_from_dispatcher(link)
        if baked and os.path.isdir(baked):
            chosen = os.path.abspath(baked)
            break
    if chosen is None:
        roots = candidate_pyenv_roots(timeout=remaining()) or [pyenv_root()]
        chosen = roots[0]
        for candidate in roots:
            try:
                _require_dispatcher_file(
                    dispatcher_path(candidate), "engram-mcp", candidate
                )
                chosen = candidate
                break
            except InspectFailure:
                pass
            found_py = _legacy_python_or_none(candidate, timeout=remaining())
            if found_py:
                found_root = root_from_venv_python(found_py)
                chosen = found_root if os.path.isdir(found_root) else candidate
                break
    return chosen


def release_verdict(root: str, deadline: float) -> dict[str, Any]:
    """Shared READY/failure verdict for status, probe, dispatchers and fleet."""
    failures = {"link": 0, "metadata": 0, "import": 0}
    current = current_path(root)
    start_phys = physical_current(root)
    sha = selected_sha(root)
    version = ""
    stamp = ""
    imported = ""
    origin = "unknown"
    mapping = ""
    selector_ok = True
    try:
        origin = origin_of(root, timeout=_remaining(deadline))
        mapping = (
            legacy_mapping(root, timeout=_remaining(deadline))
            if origin == "legacy-editable"
            else ""
        )
        phys = start_phys
        if origin == "legacy-editable" and not sha:
            if not mapping:
                failures["metadata"] += 1
            state = "LEGACY"
            return {
                "state": state,
                "sha": "",
                "version": "",
                "origin": origin,
                "physical": phys or "",
                "current": current,
                "stamp": "",
                "imported": mapping,
                "mapping": mapping,
                "links_ok": failures["link"] == 0,
                "failures": failures,
                "next_launch": "",
                "host_root": root,
            }
        if not phys or not sha:
            failures["metadata"] += 1
            return {
                "state": "UNKNOWN",
                "sha": sha or "",
                "version": "",
                "origin": origin,
                "physical": phys or "",
                "current": current,
                "stamp": "",
                "imported": mapping,
                "mapping": mapping,
                "links_ok": False,
                "failures": failures,
                "next_launch": "",
                "host_root": root,
            }
        try:
            verify_routes(root, sha, deadline, probe=True, require_stable=True)
        except InspectFailure as exc:
            failures[exc.bucket] += 1
        except OSError:
            failures["import"] += 1
        info = None
        try:
            info = inspect_release(phys, sha, deadline, selected_root=root)
        except InspectFailure as exc:
            failures[exc.bucket] += 1
            if exc.stamp:
                stamp = exc.stamp
        except OSError:
            failures["import"] += 1
        if info:
            stamp = str(info.get("sha") or "")
            version = str(info.get("version") or "")
            imported = str(info.get("origin") or "")
        ready = read_ready(phys) or {}
        version = version or str(ready.get("version") or "")
        if info and stamp and sha and stamp != sha:
            failures["metadata"] += 1
        end_phys = physical_current(root)
        end_sha = selected_sha(root)
        if os.path.realpath(end_phys or "") != os.path.realpath(start_phys or "") or end_sha != sha:
            selector_ok = False
            failures["metadata"] += 1
    except subprocess.TimeoutExpired:
        return {
            "state": "UNKNOWN",
            "error": "probe timeout",
            "sha": sha or "",
            "origin": origin,
            "failures": failures,
            "links_ok": failures["link"] == 0,
            "host_root": root,
            "current": current,
            "physical": start_phys or "",
            "stamp": stamp,
            "version": version,
            "imported": mapping or imported,
            "mapping": mapping or imported,
            "next_launch": f"{version} ({(sha or stamp or '')[:7]})".strip(),
        }
    except (OSError, BridgeError) as exc:
        if isinstance(exc, InspectFailure):
            failures[exc.bucket] += 1
            if exc.stamp:
                stamp = exc.stamp
        else:
            failures["import"] += 1

    phys = physical_current(root)
    total = failures["link"] + failures["metadata"] + failures["import"]
    links_ok = failures["link"] == 0
    if stamp and sha and stamp != sha:
        state = "DRIFT"
    elif origin == "legacy-editable" and total:
        state = "LEGACY"
    elif total == 0 and selector_ok and sha and phys and read_ready(phys or ""):
        state = "READY"
    else:
        state = "UNKNOWN"
    imported_out = mapping or imported
    return {
        "state": state,
        "sha": sha or "",
        "version": version,
        "origin": origin,
        "physical": phys or "",
        "current": current,
        "stamp": stamp or sha or "",
        "imported": imported_out,
        "mapping": mapping or imported_out,
        "links_ok": links_ok,
        "failures": failures,
        "next_launch": f"{version} ({(sha or stamp or '')[:7]})".strip(),
        "host_root": root,
    }


def collect_probe(root: str | None = None) -> dict[str, Any]:
    """Read-only local probe for bridge-versions.sh.

    Starts from the configured dispatcher (never python -m). Counts link,
    metadata and import failures. Overall timeout. When PYENV_ROOT is unset,
    searches user then system pyenv roots.
    """
    deadline = time.monotonic() + probe_timeout()
    try:
        chosen = _choose_probe_root(root, deadline)
    except BridgeError as exc:
        return {"state": "UNKNOWN", "error": str(exc), "host_root": root or ""}
    except UnicodeDecodeError as exc:
        return {
            "state": "UNKNOWN",
            "error": f"{type(exc).__name__}: {exc}",
            "failures": {"link": 0, "metadata": 0, "import": 1},
            "host_root": root or "",
        }
    except subprocess.TimeoutExpired:
        return {
            "state": "UNKNOWN",
            "error": "probe timeout",
            "failures": {"link": 0, "metadata": 0, "import": 0},
            "host_root": root or "",
        }
    try:
        return release_verdict(chosen, deadline)
    except subprocess.TimeoutExpired:
        return {
            "state": "UNKNOWN",
            "error": "probe timeout",
            "failures": {"link": 0, "metadata": 0, "import": 0},
            "host_root": chosen,
        }
    except (OSError, BridgeError) as exc:
        return {
            "state": "UNKNOWN",
            "error": str(exc),
            "failures": {"link": 0, "metadata": 0, "import": 1},
            "host_root": chosen,
        }


def cmd_probe() -> int:
    data = collect_probe()
    json.dump(data, sys.stdout)
    sys.stdout.write("\n")
    failures = data.get("failures") or {}
    total = sum(int(failures.get(k, 0) or 0) for k in ("link", "metadata", "import"))
    if data.get("state") != "READY" or not data.get("links_ok", False) or total:
        return 1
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
            try:
                data = collect_probe()
            except (OSError, BridgeError, subprocess.TimeoutExpired) as exc:
                data = {
                    "state": "UNKNOWN",
                    "error": str(exc),
                    "failures": {"link": 0, "metadata": 0, "import": 1},
                }
            data["host"] = name
            data["via"] = "local"
            return data
        ssh_timeout = probe_timeout() * 2.0
        try:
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
                timeout=ssh_timeout,
            )
        except subprocess.TimeoutExpired:
            return {
                "host": name,
                "state": "UNREACHABLE",
                "error": "ssh timeout",
                "via": host,
            }
        stdout = proc.stdout or ""
        try:
            data = json.loads(stdout.strip().splitlines()[-1])
            data["host"] = name
            data["via"] = host
            return data
        except (json.JSONDecodeError, IndexError, ValueError):
            if proc.returncode != 0:
                return {
                    "host": name,
                    "state": "UNREACHABLE",
                    "error": (proc.stderr or stdout)[-300:],
                    "via": host,
                }
            return {
                "host": name,
                "state": "UNKNOWN",
                "error": "unparseable probe",
                "via": host,
            }

    i = 0
    while i < len(pending):
        chunk = pending[i : i + max(1, batch)]
        i += len(chunk)
        for name, host, _parts in chunk:
            if host == "MISSING":
                results[name] = {"host": name, "state": "missing"}
                gaps += 1
                continue
            try:
                data = run_one(name, host)
            except (OSError, BridgeError, subprocess.TimeoutExpired) as exc:
                data = {
                    "host": name,
                    "state": "UNKNOWN",
                    "error": str(exc),
                    "via": host,
                    "failures": {"link": 0, "metadata": 0, "import": 1},
                }
            results[name] = data
            fails = data.get("failures") or {}
            if (
                data.get("state") != "READY"
                or data.get("links_ok") is False
                or any(fails.get(k, 0) for k in ("link", "metadata", "import"))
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
            print(
                f"  LEGACY mapping: "
                f"{data.get('mapping') or data.get('imported') or data.get('physical') or ''}"
            )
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
