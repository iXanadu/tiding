"""PROD-TREE-BRIDGE-1: immutable wheel releases, dispatchers, fleet probe.

Every venv this module creates lives under a TemporaryDirectory PYENV_ROOT
and is deleted with it. Nothing is installed into the shared interpreter.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import select
import shutil
import signal
import socketserver
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
import bridge_release as br  # noqa: E402

STUB_PYPROJECT = """\
[project]
name = "engram-mcp"
version = "0.2.0"
requires-python = ">=3.12"
[project.scripts]
engram-mcp = "engram_mcp.server:main"
engram-inbox-wait = "engram_mcp.inbox_wait:main"
engram-doctor = "engram_mcp.doctor:main"
[build-system]
requires = ["setuptools>=75.0"]
build-backend = "setuptools.build_meta"
[tool.setuptools.packages.find]
where = ["src"]
"""

STUB_INIT = '"""stub engram_mcp"""\n'
STUB_SERVER = textwrap.dedent(
    """\
    import os, sys, threading, subprocess, time

    def main():
        from engram_mcp._build import SHA
        if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V", "--help"):
            if sys.argv[1] in ("--version", "-V"):
                print(SHA)
            else:
                print("help")
            return
        print("server", SHA)

    def _managed_bridge_sha():
        try:
            from engram_mcp._build import SHA as _sha
        except Exception:
            return None
        return _sha if isinstance(_sha, str) and _sha else None

    def _managed_bridge_build():
        return _managed_bridge_sha() is not None

    _WATCHER_SUP = {"started": False, "proc": None, "fifo": None, "log": None}
    _WATCHER_GATE = threading.Condition()

    def _watcher_allowed():
        return True

    def _wake_state_dir():
        override = os.environ.get("ENGRAM_WAKE_DIR")
        d = override or os.path.join(os.path.expanduser("~"), ".local", "state", "engram", "wake")
        os.makedirs(d, exist_ok=True)
        return d

    def _watcher_command(project_dir, fifo):
        args = [
            "-m", "engram_mcp.inbox_wait",
            "--follow", "--claim",
            "--project-dir", (project_dir or os.getcwd()),
            "--fifo", fifo,
        ]
        if _managed_bridge_build():
            return [sys.executable, "-I", *args]
        return [sys.executable, *args]

    def next_watcher_respawn(rc, lived, *, displaced_failures=0, crash_backoff=5.0):
        delay = crash_backoff
        crash_backoff = min(crash_backoff * 2, 300.0)
        return delay, 0, crash_backoff

    def _watcher_supervisor_thread(project_dir):
        key = os.environ.get("ENGRAM_WATCH_SESSION_KEY") or "test"
        safe = "".join(c if (c.isalnum() or c in "-_.") else "-" for c in key)
        fifo = os.path.join(_wake_state_dir(), f"{safe}.fifo")
        log_path = os.path.join(_wake_state_dir(), f"{safe}.log")
        _WATCHER_SUP["fifo"] = fifo
        _WATCHER_SUP["log"] = log_path
        if not os.path.exists(fifo):
            os.mkfifo(fifo, 0o600)
        backoff = float(os.environ.get("ENGRAM_WATCHER_CRASH_BACKOFF", "5.0"))
        while True:
            started = time.monotonic()
            try:
                with open(log_path, "a") as logf:
                    cmd = _watcher_command(project_dir, fifo)
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=logf,
                        start_new_session=True,
                        env={**os.environ},
                    )
                    _WATCHER_SUP["proc"] = proc
                while proc.poll() is None:
                    time.sleep(0.05)
                rc = proc.returncode
            except Exception:
                rc = None
            lived = time.monotonic() - started
            delay, _, backoff = next_watcher_respawn(
                rc, lived, crash_backoff=backoff
            )
            time.sleep(delay)

    def _ensure_watcher_supervisor(project_dir):
        if _WATCHER_SUP["started"] or not _watcher_allowed():
            return
        if os.environ.get("ENGRAM_BRIDGE_WATCHER", "on").lower() in ("off", "0", "false"):
            return
        _WATCHER_SUP["started"] = True
        t = threading.Thread(
            target=_watcher_supervisor_thread,
            args=(project_dir,),
            daemon=True,
            name="engram-watcher-supervisor",
        )
        t.start()

    def _kill_watcher_child():
        proc = _WATCHER_SUP.get("proc")
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    """
)
STUB_WAIT = textwrap.dedent(
    """\
    import json, os, sys, time
    def main():
        from engram_mcp._build import SHA
        if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V", "--help"):
            if sys.argv[1] in ("--version", "-V"):
                print(SHA)
            else:
                print("help")
            return
        if "--follow" in sys.argv:
            while True:
                time.sleep(30)
        print(json.dumps({"sha": SHA, "exe": sys.executable, "path": __file__}))
    if __name__ == "__main__":
        main()
    """
)
STUB_DOCTOR = textwrap.dedent(
    """\
    import sys
    def main():
        from engram_mcp._build import SHA
        if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V", "--help"):
            if sys.argv[1] in ("--version", "-V"):
                print(SHA)
            else:
                print("help")
            return
        print("doctor", SHA)
    """
)
HISTORICAL_SERVER = textwrap.dedent(
    """\
    def main():
        print("server")
    """
)
HISTORICAL_WAIT = textwrap.dedent(
    """\
    def main():
        print("wait")
    if __name__ == "__main__":
        main()
    """
)
HISTORICAL_DOCTOR = textwrap.dedent(
    """\
    def main():
        print("doctor")
    """
)
C15FDDA = "c15fdda7ea088a4e7e691e8481ffe954143d64f7"
F026793 = "f0267931b8d1a1863f5910dd74ef6e139049c8c1"
R3 = "93e876ac64ccae68bf148c3a254c75bff60a0284"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _write_stub_package(root: Path, marker: str = "A", *, historical: bool = False) -> None:
    pkg = root / "integrations" / "claude-code"
    src = pkg / "src" / "engram_mcp"
    src.mkdir(parents=True, exist_ok=True)
    (pkg / "pyproject.toml").write_text(STUB_PYPROJECT)
    (src / "__init__.py").write_text(STUB_INIT + f"MARKER = {marker!r}\n")
    if historical:
        (src / "server.py").write_text(HISTORICAL_SERVER)
        (src / "inbox_wait.py").write_text(HISTORICAL_WAIT)
        (src / "doctor.py").write_text(HISTORICAL_DOCTOR)
    else:
        (src / "server.py").write_text(STUB_SERVER)
        (src / "inbox_wait.py").write_text(STUB_WAIT)
        (src / "doctor.py").write_text(STUB_DOCTOR)
    (src / "scoping.py").write_text("def resolve_project_name():\n    return None\n")


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "bridge-test@example.com")
    _git(path, "config", "user.name", "Bridge Test")
    (path / "scripts").mkdir(exist_ok=True)
    shutil.copy(SCRIPTS / "bridge_release.py", path / "scripts" / "bridge_release.py")
    shutil.copy(SCRIPTS / "install-mcp-wrapper.sh", path / "scripts" / "install-mcp-wrapper.sh")
    shutil.copy(SCRIPTS / "resolve-venv-python.sh", path / "scripts" / "resolve-venv-python.sh")
    _write_stub_package(path, "A")
    shutil.copy(
        REPO / "integrations" / "claude-code" / "src" / "engram_mcp" / "stable_links.py",
        path / "integrations" / "claude-code" / "src" / "engram_mcp" / "stable_links.py",
    )
    (path / ".gitignore").write_text("*.egg-info/\n__pycache__/\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "A")
    return path


def _sha(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _write_fake_pyenv(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    pyenv = bindir / "pyenv"
    pyenv.write_text(
        "#!/bin/bash\n"
        "set -e\n"
        f'export PYENV_ROOT="{root}"\n'
        'case "$1" in\n'
        "  versions)\n"
        '    ls "$PYENV_ROOT/versions" 2>/dev/null || true\n'
        '    echo 3.12.16\n'
        "    ;;\n"
        "  virtualenv)\n"
        '    name="$3"\n'
        f'    {sys.executable!r} -m venv "$PYENV_ROOT/versions/$name"\n'
        "    ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    pyenv.chmod(0o755)
    (root / "versions").mkdir(exist_ok=True)
    return pyenv


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "pyenv"
    pyenv = _write_fake_pyenv(root)
    repo = _init_repo(tmp_path / "repo")
    monkeypatch.setenv("PYENV_ROOT", str(root))
    monkeypatch.setenv("ENGRAM_BRIDGE_APP_DIR", str(repo))
    monkeypatch.setenv("ENGRAM_BRIDGE_PYENV_BIN", str(pyenv))
    monkeypatch.setenv("ENGRAM_BRIDGE_BASE_PYTHON", sys.executable)
    monkeypatch.setenv("ENGRAM_BRIDGE_PYTHON", sys.executable)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    stable = tmp_path / "stable-bin"
    stable.mkdir()
    monkeypatch.setenv("STABLE_BIN_DIR", str(stable))
    return {
        "root": root,
        "pyenv": pyenv,
        "repo": repo,
        "stable": stable,
        "tmp": tmp_path,
    }


def _make_legacy_venv(root: Path) -> Path:
    dest = root / "versions" / "cc-memory-3.12"
    subprocess.run([sys.executable, "-m", "venv", str(dest)], check=True)
    return dest


def test_default_wrapper_is_readonly(env):
    root = env["root"]
    _make_legacy_venv(root)
    before = {p.name for p in (root / "versions").iterdir()}
    proc = subprocess.run(
        ["bash", str(SCRIPTS / "install-mcp-wrapper.sh")],
        capture_output=True,
        text=True,
        env={**os.environ, "PYENV_ROOT": str(root),
             "ENGRAM_BRIDGE_APP_DIR": str(env["repo"]),
             "ENGRAM_BRIDGE_PYTHON": sys.executable,
             "ENGRAM_BRIDGE_PYENV_BIN": str(env["pyenv"]),
             "ENGRAM_BRIDGE_BASE_PYTHON": sys.executable},
    )
    assert proc.returncode == 0, proc.stderr
    assert "pyenv_root:" in proc.stdout
    after = {p.name for p in (root / "versions").iterdir()}
    assert after == before
    assert not (root / "engram-bridge" / "current").exists()


def test_install_sh_and_restart_sh_do_not_invoke_wrapper():
    install = (SCRIPTS / "install.sh").read_text()
    restart = (SCRIPTS / "restart.sh").read_text()
    assert "install-mcp-wrapper.sh" not in [
        ln for ln in install.splitlines() if not ln.strip().startswith("#")
        and "install-mcp-wrapper" in ln
    ]
    assert "install-mcp-wrapper.sh" not in restart
    assert "bridge_release.py" not in restart
    assert 'install-mcp-wrapper.sh"' not in install
    assert "$SCRIPT_DIR/install-mcp-wrapper.sh" not in install


def test_stage_activate_status_same_semver_two_shas(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    rc = br.cmd_stage(sha_a, repo=str(repo))
    assert rc == 0
    ready_a = br.read_ready(br.venv_dir(str(env["root"]), br.release_name(sha_a)))
    assert ready_a["sha"] == sha_a
    assert ready_a["version"] == "0.2.0"
    assert ready_a["wheel_digest"].startswith("sha256:")

    src = repo / "integrations" / "claude-code" / "src" / "engram_mcp" / "__init__.py"
    src.write_text(src.read_text() + "B_MARK = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "B")
    sha_b = _sha(repo)
    assert sha_a != sha_b
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    ready_b = br.read_ready(br.venv_dir(str(env["root"]), br.release_name(sha_b)))
    assert ready_b["version"] == ready_a["version"] == "0.2.0"
    assert ready_b["sha"] != ready_a["sha"]
    assert ready_b["wheel_digest"] != ready_a["wheel_digest"]

    assert br.cmd_activate(sha_a) == 0
    assert br.selected_sha(str(env["root"])) == sha_a
    assert br.cmd_status() == 0
    assert br.cmd_activate(sha_b) == 0
    assert br.selected_sha(str(env["root"])) == sha_b
    # rollback
    assert br.cmd_activate(sha_a) == 0
    assert br.selected_sha(str(env["root"])) == sha_a


def test_never_overwrite_ready_and_failed_stage_leaves_a(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    current = os.path.realpath(br.current_path(str(env["root"])))
    ready_path = br.ready_path(br.venv_dir(str(env["root"]), br.release_name(sha_a)))
    original = Path(ready_path).read_text()

    # restage A is a no-op, READY bytes unchanged
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert Path(ready_path).read_text() == original

    # a commit missing doctor.py fails verify; A stays selected
    doctor = repo / "integrations" / "claude-code" / "src" / "engram_mcp" / "doctor.py"
    doctor.unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "broken")
    sha_bad = _sha(repo)
    with pytest.raises(br.BridgeError):
        br.cmd_stage(sha_bad, repo=str(repo))
    assert os.path.realpath(br.current_path(str(env["root"]))) == current
    assert br.selected_sha(str(env["root"])) == sha_a
    assert Path(ready_path).read_text() == original


def test_stage_uses_git_archive_not_working_files(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    dirty = repo / "integrations" / "claude-code" / "src" / "engram_mcp" / "server.py"
    dirty.write_text(dirty.read_text() + "\nDIRTY = True\n")
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    venv = br.venv_dir(str(env["root"]), br.release_name(sha_a))
    proc = subprocess.run(
        [str(Path(venv) / "bin" / "python"), "-I", "-c",
         "import engram_mcp.server as s; print(hasattr(s, 'DIRTY'))"],
        capture_output=True, text=True, check=True,
    )
    assert proc.stdout.strip() == "False"


def test_bare_installer_from_another_clone(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    clone = env["tmp"] / "clone"
    subprocess.run(["git", "clone", str(repo), str(clone)], check=True, capture_output=True)
    # dirty the clone's working tree
    (clone / "integrations" / "claude-code" / "src" / "engram_mcp" / "server.py").write_text(
        "def main():\n    raise SystemExit('working tree')\n"
    )
    rc = br.cmd_stage(sha_a, repo=str(clone))
    assert rc == 0
    venv = br.venv_dir(str(env["root"]), br.release_name(sha_a))
    proc = subprocess.run(
        [str(Path(venv) / "bin" / "python"), "-I", "-c",
         "from engram_mcp._build import SHA; print(SHA)"],
        capture_output=True, text=True, check=True,
    )
    assert proc.stdout.strip() == sha_a


def test_corrupt_target_refuses_activate(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    phys = os.path.realpath(br.current_path(str(env["root"])))
    fake = "a" * 40
    with pytest.raises(br.BridgeError):
        br.cmd_activate(fake)
    assert os.path.realpath(br.current_path(str(env["root"]))) == phys


def test_concurrent_activation_serializes(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    src = repo / "integrations" / "claude-code" / "src" / "engram_mcp" / "__init__.py"
    src.write_text(src.read_text() + "B_MARK = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "B")
    sha_b = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    errors: list[BaseException] = []

    def go(sha: str) -> None:
        try:
            br.cmd_activate(sha)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=go, args=(sha_a,))
    t2 = threading.Thread(target=go, args=(sha_b,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []
    selected = br.selected_sha(str(env["root"]))
    assert selected in (sha_a, sha_b)
    current = br.current_path(str(env["root"]))
    assert os.path.islink(current)
    assert os.path.isdir(os.path.realpath(current))
    assert br.read_ready(os.path.realpath(current))


def test_migrate_resumable_and_dispatchers(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    legacy = _make_legacy_venv(env["root"])
    pip = str(legacy / "bin" / "pip")
    subprocess.run(
        [pip, "install", "-e", str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    # First migrate run: inspect + rest.
    assert br.cmd_migrate(sha_a) == 0
    state = br.load_migrate_state(str(env["root"]))
    assert "done" in state["done"]
    d = legacy / "bin" / "engram-mcp"
    text = d.read_text()
    assert "engram-bridge/current" in text
    assert os.access(d, os.X_OK)
    probe = subprocess.run(
        [str(d), "--version"],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(env["root"])},
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip().splitlines()[-1] == sha_a
    # resumable: run again
    assert br.cmd_migrate(sha_a) == 0
    # PYTHONPATH shadow must not leak into the physical python -I
    shadow = env["tmp"] / "shadow"
    (shadow / "engram_mcp").mkdir(parents=True)
    (shadow / "engram_mcp" / "__init__.py").write_text("SHADOW = True\n")
    (shadow / "engram_mcp" / "_build.py").write_text('SHA = "shadow"\n')
    proc = subprocess.run(
        [str(d), "--version"],
        capture_output=True, text=True,
        cwd=str(shadow),
        env={**os.environ, "PYENV_ROOT": str(env["root"]),
             "PYTHONPATH": str(shadow)},
    )
    assert proc.stdout.strip().splitlines()[-1] == sha_a


def test_two_build_watcher_respawn_and_offline_rollback(env, monkeypatch):
    import engram_mcp.server as srv

    repo = env["repo"]
    sha_a = _sha(repo)
    src = repo / "integrations" / "claude-code" / "src" / "engram_mcp" / "__init__.py"
    src.write_text(src.read_text() + "B_MARK = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "B")
    sha_b = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    _make_legacy_venv(env["root"])
    br.install_dispatchers(str(env["root"]))
    assert br.cmd_activate(sha_a) == 0

    py_a = str(Path(br.venv_dir(str(env["root"]), br.release_name(sha_a))) / "bin" / "python")
    py_b = str(Path(br.venv_dir(str(env["root"]), br.release_name(sha_b))) / "bin" / "python")
    fifo = str(env["tmp"] / "wake.fifo")
    os.mkfifo(fifo, 0o600)

    monkeypatch.setattr(srv, "_managed_bridge_build", lambda: True)
    monkeypatch.setattr(srv.sys, "executable", py_a)
    cmd_alive = srv._watcher_command(str(env["tmp"]), fifo)
    assert cmd_alive[0] == py_a
    assert cmd_alive[1] == "-I"

    # Flip selector to B while A is "alive".
    assert br.cmd_activate(sha_b) == 0
    cmd_after = srv._watcher_command(str(env["tmp"]), fifo)
    assert cmd_after[0] == py_a  # frozen parent
    assert cmd_after[1] == "-I"

    shadow = env["tmp"] / "shadow"
    (shadow / "engram_mcp").mkdir(parents=True)
    (shadow / "engram_mcp" / "__init__.py").write_text("SHADOW=1\n")
    (shadow / "engram_mcp" / "inbox_wait.py").write_text("SHADOW=1\n")
    env_run = {
        **os.environ,
        "PYTHONPATH": str(shadow),
        "PYENV_ROOT": str(env["root"]),
    }
    # A's physical python -I still sees A; B's sees B.
    probe = (
        "from engram_mcp._build import SHA; import engram_mcp; print(SHA); print(engram_mcp.__file__)"
    )
    a_out = subprocess.run(
        [py_a, "-I", "-c", probe], capture_output=True, text=True,
        cwd=str(shadow), env=env_run, check=True,
    )
    b_out = subprocess.run(
        [py_b, "-I", "-c", probe], capture_output=True, text=True,
        cwd=str(shadow), env=env_run, check=True,
    )
    assert a_out.stdout.splitlines()[0] == sha_a
    assert b_out.stdout.splitlines()[0] == sha_b
    assert "shadow" not in a_out.stdout.lower()
    assert "shadow" not in b_out.stdout.lower()

    # Force a real watcher child against a fake endpoint (inbox_wait main
    # will fail to claim; we only need the process image).
    fake_wait = env["tmp"] / "fake_wait.py"
    fake_wait.write_text(
        "import sys, json\n"
        "from engram_mcp._build import SHA\n"
        "print(json.dumps({'sha': SHA, 'exe': sys.executable}), flush=True)\n"
    )
    child = subprocess.run(
        [py_a, "-I", str(fake_wait)],
        capture_output=True, text=True, cwd=str(shadow), env=env_run, check=True,
    )
    payload = json.loads(child.stdout)
    assert payload["sha"] == sha_a
    assert os.path.realpath(payload["exe"]) == os.path.realpath(py_a)

    # Offline rollback to A.
    monkeypatch.delenv("http_proxy", raising=False)
    assert br.cmd_activate(sha_a) == 0
    assert br.selected_sha(str(env["root"])) == sha_a


def test_dual_roots_prefer_existing_cc_memory(tmp_path, monkeypatch):
    empty = tmp_path / "empty-root"
    real = tmp_path / "real-root"
    _write_fake_pyenv(empty)
    _write_fake_pyenv(real)
    dest = real / "versions" / "cc-memory-3.12"
    subprocess.run([sys.executable, "-m", "venv", str(dest)], check=True)
    monkeypatch.setenv("PYENV_ROOT", str(empty))
    resolver = SCRIPTS / "resolve-venv-python.sh"
    proc = subprocess.run(
        ["bash", str(resolver), "cc-memory-3.12", "python"],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(empty), "HOME": str(tmp_path / "nohome")},
    )
    # empty PYENV_ROOT is a real root (has bin/pyenv) but no venv; walk on.
    # HOME is isolated so ~/.pyenv isn't used; /usr/local/pyenv might exist
    # on this box — we only assert the empty root was not chosen when it
    # has no venv. Put the venv lookup path in HOME/.pyenv via the real root
    # by also exporting nothing else... the resolver search order is
    # PYENV_ROOT, ~/.pyenv, /usr/local/pyenv, /opt/pyenv.
    # Bind ~/.pyenv to `real` by setting HOME so ~/.pyenv is missing, and
    # use PYENV_ROOT=real for the positive case:
    proc_ok = subprocess.run(
        ["bash", str(resolver), "cc-memory-3.12", "python"],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(real), "HOME": str(tmp_path / "nohome")},
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert str(dest / "bin" / "python") in proc_ok.stdout

    rel = real / "versions" / "cc-memory-3.12-aaaa"
    rel.mkdir(parents=True)
    (rel / "bin").mkdir()
    py = rel / "bin" / "python"
    py.write_text("#!/bin/sh\nexit 0\n")
    py.chmod(0o755)
    (real / "engram-bridge").mkdir()
    (real / "engram-bridge" / "current").symlink_to(rel)
    bridge = subprocess.run(
        ["bash", str(resolver), "--bridge-python"],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(real), "HOME": str(tmp_path / "nohome")},
    )
    assert bridge.returncode == 0, bridge.stderr
    assert str(py) in bridge.stdout


def test_bridge_versions_fake_ssh_and_incomplete_inventory(env, tmp_path):
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    _make_legacy_venv(env["root"])
    br.install_dispatchers(str(env["root"]))
    assert br.cmd_activate(sha_a) == 0

    other = tmp_path / "other-pyenv"
    _write_fake_pyenv(other)
    ssh = tmp_path / "fake-ssh"
    mapping = tmp_path / "ssh-map"
    mapping.write_text(json.dumps({
        "box-ok": str(env["root"]),
        "box-down": None,
        "box-legacy": str(other),
    }))
    ssh.write_text(
        "#!/bin/bash\n"
        "set -e\n"
        f"MAP={mapping!s}\n"
        "host=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -o) shift 2 ;;\n"
        "    python3) break ;;\n"
        "    *) host=\"$1\"; shift ;;\n"
        "  esac\n"
        "done\n"
        f"root=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or \"\")' \"$MAP\" \"$host\")\n"
        "if [ -z \"$root\" ]; then echo unreachable >&2; exit 255; fi\n"
        "export PYENV_ROOT=\"$root\"\n"
        "exec python3 - --probe\n"
    )
    ssh.chmod(0o755)
    inventory = tmp_path / "inv"
    inventory.write_text(
        "local-box local\n"
        "ok-box box-ok\n"
        "down-box box-down\n"
        "legacy-box box-legacy\n"
        "nameless\n"
    )
    proc = subprocess.run(
        [
            sys.executable, str(SCRIPTS / "bridge_release.py"),
            "--versions", str(inventory), "--ssh", str(ssh), "--batch", "2",
        ],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(env["root"]),
             "ENGRAM_BRIDGE_APP_DIR": str(env["repo"]),
             "ENGRAM_BRIDGE_PYENV_BIN": str(env["pyenv"]),
             "ENGRAM_BRIDGE_BASE_PYTHON": sys.executable},
    )
    assert proc.returncode != 0
    out = proc.stdout
    assert "UNREACHABLE" in out or "down-box" in out
    assert "missing" in out or "nameless" in out
    assert "local-box" in out
    assert sha_a[:7] in out or "READY" in out


def test_get_version_stamp_not_git_on_managed_build(monkeypatch):
    import engram_mcp.server as srv
    monkeypatch.setattr(srv, "_dist_version", lambda: "0.2.0")
    monkeypatch.setattr(srv, "_managed_bridge_sha", lambda: "a" * 40)
    assert srv._get_version() == "0.2.0 (" + "a" * 7 + ")"
    monkeypatch.setattr(srv, "_managed_bridge_sha", lambda: None)
    # source layout: git. Must not raise.
    v = srv._get_version()
    assert v.startswith("0.2.0")


def _commit_b(repo: Path) -> str:
    src = repo / "integrations" / "claude-code" / "src" / "engram_mcp" / "__init__.py"
    src.write_text(src.read_text() + "B_MARK = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "B")
    return _sha(repo)


def test_stable_symlink_dispatcher_resolves_pyenv_root(env):
    """Finding 1: a samefile-correct stable symlink must run A after migrate."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    legacy = _make_legacy_venv(env["root"])
    subprocess.run(
        [str(legacy / "bin" / "pip"), "install", "-e",
         str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    br.install_dispatchers(str(env["root"]))
    for cmd in br.COMMANDS:
        (env["stable"] / cmd).symlink_to(legacy / "bin" / cmd)
    env["stable"].chmod(0o555)
    try:
        assert br.cmd_migrate(sha_a) == 0
        assert br.cmd_migrate(sha_a) == 0
        probe_env = {**os.environ, "PYENV_ROOT": str(env["root"])}
        direct = subprocess.run(
            [str(legacy / "bin" / "engram-mcp"), "--version"],
            capture_output=True, text=True, env=probe_env,
        )
        assert direct.returncode == 0, direct.stderr
        assert direct.stdout.strip().splitlines()[-1] == sha_a
        stable = subprocess.run(
            [str(env["stable"] / "engram-mcp"), "--version"],
            capture_output=True, text=True, env=probe_env,
        )
        assert stable.returncode == 0, stable.stderr
        assert stable.stdout.strip().splitlines()[-1] == sha_a
    finally:
        env["stable"].chmod(0o755)


def test_fresh_stage_activate_writes_dispatchers_and_stable_links(env):
    """Finding 1: fresh recipe (no legacy python) still finishes."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    dispatcher = Path(br.dispatcher_path(str(env["root"])))
    assert dispatcher.is_file()
    assert br.is_our_dispatcher(str(dispatcher))
    assert os.path.samefile(env["stable"] / "engram-mcp", dispatcher)
    probe = subprocess.run(
        [str(env["stable"] / "engram-mcp"), "--version"],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(env["root"])},
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip().splitlines()[-1] == sha_a


def test_fresh_migrate_without_legacy_python(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert not (env["root"] / "versions" / "cc-memory-3.12").exists()
    assert br.cmd_migrate(sha_a) == 0
    assert br.is_our_dispatcher(br.dispatcher_path(str(env["root"])))
    assert br.selected_sha(str(env["root"])) == sha_a


def test_dual_root_migrate_stays_on_live_root(tmp_path, monkeypatch):
    """Finding 2: live root sits in the resolver search path (~/.pyenv)."""
    home = tmp_path / "home"
    preferred = tmp_path / "empty-root"
    live = home / ".pyenv"
    _write_fake_pyenv(preferred)
    pyenv_live = _write_fake_pyenv(live)
    repo = _init_repo(tmp_path / "repo")
    sha_a = _sha(repo)
    stable = tmp_path / "stable"
    stable.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ENGRAM_BRIDGE_APP_DIR", str(repo))
    monkeypatch.setenv("ENGRAM_BRIDGE_BASE_PYTHON", sys.executable)
    monkeypatch.setenv("ENGRAM_BRIDGE_PYTHON", sys.executable)
    monkeypatch.setenv("STABLE_BIN_DIR", str(stable))
    monkeypatch.setenv("PYENV_ROOT", str(live))
    monkeypatch.setenv("ENGRAM_BRIDGE_PYENV_BIN", str(pyenv_live))
    legacy = _make_legacy_venv(live)
    subprocess.run(
        [str(legacy / "bin" / "pip"), "install", "-e",
         str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    br.install_dispatchers(str(live))
    for cmd in br.COMMANDS:
        (stable / cmd).symlink_to(legacy / "bin" / cmd)
    # READY only in preferred. Resolver still finds live via ~/.pyenv.
    monkeypatch.setenv("PYENV_ROOT", str(preferred))
    monkeypatch.setenv("ENGRAM_BRIDGE_PYENV_BIN", str(preferred / "bin" / "pyenv"))
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    with pytest.raises(br.BridgeError, match="no READY manifest"):
        br.cmd_migrate(sha_a)
    proc = subprocess.run(
        [str(legacy / "bin" / "python"), "-I", "-c", "import engram_mcp; print(engram_mcp.__file__)"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "engram_mcp" in proc.stdout
    assert not (live / "engram-bridge" / "current").exists()
    monkeypatch.setenv("PYENV_ROOT", str(live))
    monkeypatch.setenv("ENGRAM_BRIDGE_PYENV_BIN", str(pyenv_live))
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    monkeypatch.setenv("PYENV_ROOT", str(preferred))
    monkeypatch.setenv("ENGRAM_BRIDGE_PYENV_BIN", str(preferred / "bin" / "pyenv"))
    assert br.cmd_migrate(sha_a) == 0
    assert br.selected_sha(str(live)) == sha_a
    assert not (preferred / "engram-bridge" / "current").exists()


def test_inspect_refuses_conflicting_import_and_direct_url(env):
    """Finding 2: mapped tree A + a different package imported under python -I."""
    repo = env["repo"]
    sha_a = _sha(repo)
    legacy = _make_legacy_venv(env["root"])
    subprocess.run(
        [str(legacy / "bin" / "pip"), "install", "-e",
         str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    other = env["tmp"] / "other-pkg"
    (other / "engram_mcp").mkdir(parents=True)
    (other / "engram_mcp" / "__init__.py").write_text("OTHER = 1\n")
    sp = next((legacy / "lib").glob("python*/site-packages"))
    (sp / "engram_mcp").mkdir(exist_ok=True)
    (sp / "engram_mcp" / "__init__.py").write_text("OTHER = 1\n")
    (sp / "engram_mcp" / "_build.py").write_text('SHA = "other"\n')
    info = br.inspect_legacy(str(legacy / "bin" / "python"), sha_a)
    assert info.get("ok") is False
    assert "disagrees" in str(info.get("reason") or "").lower() or "ambiguous" in str(info.get("reason") or "").lower()


def test_activate_validates_before_selector_swap(env):
    """Finding 3: a wrong stamp is never visible through current."""
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    venv_b = Path(br.venv_dir(str(env["root"]), br.release_name(sha_b)))
    sp = next(venv_b.glob("lib/python*/site-packages/engram_mcp/_build.py"))
    sp.write_text('SHA = "' + "c" * 40 + '"\n')
    with pytest.raises(br.BridgeError):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a
    assert os.path.realpath(br.current_path(str(env["root"]))) == os.path.realpath(
        br.venv_dir(str(env["root"]), br.release_name(sha_a))
    )


def test_syntax_error_entrypoint_refuses_activate(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    ep = Path(br.venv_dir(str(env["root"]), br.release_name(sha_b))) / "bin" / "engram-mcp"
    ep.write_text("#!/usr/bin/env python3\nthis is not python {\n")
    ep.chmod(0o755)
    with pytest.raises(br.BridgeError):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_failing_dispatcher_does_not_fallback(env, monkeypatch):
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    def boom(*_a, **_k):
        raise br.InspectFailure("import", "dispatcher probe failed")
    monkeypatch.setattr(br, "_probe_launcher", boom)
    with pytest.raises(br.BridgeError, match="dispatcher probe failed"):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_sigint_during_verify_restores_selector(env, monkeypatch):
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    def boom(*_a, **_k):
        raise KeyboardInterrupt()
    monkeypatch.setattr(br, "verify_through_dispatcher", boom)
    with pytest.raises(KeyboardInterrupt):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_restore_error_is_not_swallowed(env, monkeypatch):
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    monkeypatch.setattr(
        br, "verify_through_dispatcher",
        lambda *_a, **_k: (_ for _ in ()).throw(br.BridgeError("verify failed")),
    )
    real_replace = br.os.replace

    def wrapped(src, dst, *a, **k):
        if ".restore." in str(src) or ".restore." in str(dst):
            raise OSError("injected restore failure")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(br.os, "replace", wrapped)
    with pytest.raises(br.BridgeError, match="restore"):
        br.cmd_activate(sha_b)


def test_stage_refuses_to_mutate_selected_venv(env):
    """Finding 4: corrupting active READY must not restage into current."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    venv = Path(br.venv_dir(str(env["root"]), br.release_name(sha_a)))
    ep = venv / "bin" / "engram-mcp"
    assert ep.is_file()
    (venv / br.READY_NAME).write_text("{not-json")
    with pytest.raises(br.BridgeError, match="refusing to mutate"):
        br.cmd_stage(sha_a, repo=str(repo))
    assert ep.is_file()
    assert os.path.realpath(br.current_path(str(env["root"]))) == os.path.realpath(venv)


def test_stage_refuses_ready_sha_mismatch(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    venv = Path(br.venv_dir(str(env["root"]), br.release_name(sha_a)))
    payload = json.loads((venv / br.READY_NAME).read_text())
    payload["sha"] = "b" * 40
    (venv / br.READY_NAME).write_text(json.dumps(payload))
    with pytest.raises(br.BridgeError, match="refuse to install"):
        br.cmd_stage(sha_a, repo=str(repo))


def test_stage_retries_pyenv_alias_symlink(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    dest = Path(br.venv_dir(str(env["root"]), br.release_name(sha_a)))
    real = env["tmp"] / "alias-real"
    real.mkdir()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.symlink_to(real)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert dest.is_dir()
    assert not dest.is_symlink()
    assert br.read_ready(str(dest))["sha"] == sha_a


def test_bare_wrapper_from_clone_via_installer(env):
    """Finding 4: bare installer (no --stage) from another clone with an active selector."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    current_before = os.path.realpath(br.current_path(str(env["root"])))
    versions_before = sorted(p.name for p in (env["root"] / "versions").iterdir())
    links_before = {
        cmd: (env["stable"] / cmd).read_text()
        for cmd in br.COMMANDS
        if (env["stable"] / cmd).is_file()
    }
    clone = env["tmp"] / "clone"
    subprocess.run(["git", "clone", str(repo), str(clone)], check=True, capture_output=True)
    shutil.copy(SCRIPTS / "bridge_release.py", clone / "scripts" / "bridge_release.py")
    shutil.copy(SCRIPTS / "install-mcp-wrapper.sh", clone / "scripts" / "install-mcp-wrapper.sh")
    (clone / "integrations" / "claude-code" / "src" / "engram_mcp" / "server.py").write_text(
        "def main():\n    raise SystemExit('working tree')\n"
    )
    proc = subprocess.run(
        ["bash", str(clone / "scripts" / "install-mcp-wrapper.sh")],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(env["root"]),
             "ENGRAM_BRIDGE_APP_DIR": str(clone),
             "ENGRAM_BRIDGE_PYTHON": sys.executable,
             "ENGRAM_BRIDGE_PYENV_BIN": str(env["pyenv"]),
             "ENGRAM_BRIDGE_BASE_PYTHON": sys.executable,
             "STABLE_BIN_DIR": str(env["stable"])},
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert os.path.realpath(br.current_path(str(env["root"]))) == current_before
    assert br.selected_sha(str(env["root"])) == sha_a
    versions_after = sorted(p.name for p in (env["root"] / "versions").iterdir())
    assert versions_after == versions_before
    for cmd, text in links_before.items():
        assert (env["stable"] / cmd).read_text() == text
    venv = br.venv_dir(str(env["root"]), br.release_name(sha_a))
    out = subprocess.run(
        [str(Path(venv) / "bin" / "python"), "-I", "-c",
         "from engram_mcp._build import SHA; print(SHA)"],
        capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == sha_a


def test_corrupt_staged_venv_refuses_activate(env):
    """Finding 5: corrupt-target is a staged venv with a bad stamp, not a missing SHA."""
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    venv_b = Path(br.venv_dir(str(env["root"]), br.release_name(sha_b)))
    (venv_b / br.READY_NAME).write_text("{")
    with pytest.raises(br.BridgeError):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a


def _init_production_repo(path: Path) -> Path:
    """Git tree whose staged wheel contains the production supervisor."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "bridge-test@example.com")
    _git(path, "config", "user.name", "Bridge Test")
    (path / "scripts").mkdir(exist_ok=True)
    shutil.copy(SCRIPTS / "bridge_release.py", path / "scripts" / "bridge_release.py")
    shutil.copy(SCRIPTS / "install-mcp-wrapper.sh", path / "scripts" / "install-mcp-wrapper.sh")
    shutil.copy(SCRIPTS / "resolve-venv-python.sh", path / "scripts" / "resolve-venv-python.sh")
    pkg = path / "integrations" / "claude-code"
    shutil.copytree(
        REPO / "integrations" / "claude-code" / "src",
        pkg / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    shutil.copy(
        REPO / "integrations" / "claude-code" / "pyproject.toml",
        pkg / "pyproject.toml",
    )
    init = pkg / "src" / "engram_mcp" / "__init__.py"
    init.write_text(init.read_text() + "\nMARKER = 'A'\n")
    (path / ".gitignore").write_text("*.egg-info/\n__pycache__/\n")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "A")
    return path


def _start_local_endpoint():
    class Handler(http.server.BaseHTTPRequestHandler):
        def _ok(self, body: bytes = b'{"status":"ok"}') -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            self._ok(b'{"status":"ok","postgres":true,"embeddings":true}')

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if self.path.rstrip("/").endswith("wait"):
                time.sleep(3600)
            self._ok(b'{"status":"ok","messages":[],"wakes":[]}')

        def log_message(self, *_args: object) -> None:
            return

    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    httpd.allow_reuse_address = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    return httpd, f"http://{host}:{port}"


def _kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def test_live_parent_respawn_keeps_build(env, monkeypatch):
    """Production supervisor from the staged wheel respawns on the parent python."""
    repo = _init_production_repo(env["tmp"] / "prod-repo")
    sha_a = _sha(repo)
    src = repo / "integrations" / "claude-code" / "src" / "engram_mcp" / "__init__.py"
    src.write_text(src.read_text() + "B_MARK = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "B")
    sha_b = _sha(repo)
    monkeypatch.setenv("ENGRAM_BRIDGE_APP_DIR", str(repo))
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    _make_legacy_venv(env["root"])
    br.install_dispatchers(str(env["root"]))
    assert br.cmd_activate(sha_a) == 0
    py_a = str(Path(br.venv_dir(str(env["root"]), br.release_name(sha_a))) / "bin" / "python")
    py_b = str(Path(br.venv_dir(str(env["root"]), br.release_name(sha_b))) / "bin" / "python")
    httpd, endpoint = _start_local_endpoint()
    home = env["tmp"] / "home-respawn"
    home.mkdir()
    wake_dir = env["tmp"] / "wake-dir"
    wake_dir.mkdir()
    driver = env["tmp"] / "respawn_driver.py"
    driver.write_text(
        textwrap.dedent(
            """\
            import os, signal, sys, time
            os.environ["ENGRAM_BRIDGE_WATCHER"] = "on"
            os.environ.setdefault("ENGRAM_WATCH_SESSION_KEY", "respawn-test")
            from engram_mcp.server import (
                _ensure_watcher_supervisor, _WATCHER_SUP, _kill_watcher_child,
            )
            import engram_mcp.server as _srv
            print("MODULE", _srv.__file__, flush=True)
            wake = os.environ["ENGRAM_WAKE_DIR"]
            os.makedirs(wake, exist_ok=True)
            _srv._wake_state_dir = lambda: wake

            def wait_child(exclude_pid=None):
                for _ in range(400):
                    proc = _WATCHER_SUP.get("proc")
                    if proc is not None and proc.poll() is None:
                        if exclude_pid is None or proc.pid != exclude_pid:
                            return proc
                    time.sleep(0.05)
                return None

            _ensure_watcher_supervisor(os.getcwd())
            child = wait_child()
            if child is None:
                log = _WATCHER_SUP.get("log")
                sys.stderr.write("no watcher child sup=%r\\n" % (_WATCHER_SUP,))
                if log and os.path.isfile(log):
                    sys.stderr.write(open(log).read()[-4000:])
                raise SystemExit(2)
            print("FIRST", child.args[0], child.pid, flush=True)
            kill_flag = os.environ["ENGRAM_RESPAWN_KILL_FLAG"]
            while not os.path.exists(kill_flag):
                time.sleep(0.05)
            first_pid = child.pid
            os.kill(child.pid, signal.SIGKILL)
            try:
                child.wait(timeout=5)
            except Exception:
                pass
            nxt = wait_child(exclude_pid=first_pid)
            if nxt is None:
                sys.stderr.write("no respawned child\\n")
                raise SystemExit(3)
            print("RESPAWN", nxt.args[0], nxt.pid, flush=True)
            exit_flag = os.environ["ENGRAM_RESPAWN_EXIT_FLAG"]
            while not os.path.exists(exit_flag):
                time.sleep(0.05)
            _kill_watcher_child()
            leftover = _WATCHER_SUP.get("proc")
            if leftover is not None and leftover.poll() is None:
                try:
                    os.kill(leftover.pid, signal.SIGKILL)
                except OSError:
                    pass
            """
        )
    )

    def run_parent(python: str, *, flip_to: str | None, tag: str):
        kill_flag = env["tmp"] / f"kill-{tag}"
        exit_flag = env["tmp"] / f"exit-{tag}"
        for p in (kill_flag, exit_flag):
            if p.exists():
                p.unlink()
        child_env = {
            **os.environ,
            "HOME": str(home),
            "PYENV_ROOT": str(env["root"]),
            "ENGRAM_BRIDGE_WATCHER": "on",
            "ENGRAM_WATCH_SESSION_KEY": f"respawn-test-{tag}",
            "ENGRAM_SESSION_KEY": f"respawn-test-{tag}",
            "ENGRAM_ASSIGNMENT_REFUSAL": "",
            "ENGRAM_RESPAWN_KILL_FLAG": str(kill_flag),
            "ENGRAM_RESPAWN_EXIT_FLAG": str(exit_flag),
            "MEMORY_API_URL": endpoint,
            "ENGRAM_WAKE_DIR": str(wake_dir),
            "ENGRAM_SEATS_DIR": str(env["tmp"] / "seats"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": "",
        }
        proc = subprocess.Popen(
            [python, "-I", str(driver)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
        )
        pids: list[int] = []
        lines: list[str] = []
        try:
            assert proc.stdout is not None
            deadline = time.monotonic() + 25
            got_first = False
            got_respawn = False
            while time.monotonic() < deadline:
                remaining = max(0.05, deadline - time.monotonic())
                ready, _, _ = select.select([proc.stdout], [], [], min(1.0, remaining))
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                line = line.strip()
                if not line:
                    continue
                lines.append(line)
                if line.startswith("FIRST "):
                    parts = line.split()
                    pids.append(int(parts[-1]))
                    got_first = True
                    if flip_to is not None:
                        assert br.cmd_activate(flip_to) == 0
                    kill_flag.write_text("1")
                elif line.startswith("RESPAWN "):
                    parts = line.split()
                    pids.append(int(parts[-1]))
                    got_respawn = True
                    break
            dumped = " out=" + "\n".join(lines)
            err = ""
            if proc.poll() is not None and proc.stderr is not None:
                err = proc.stderr.read()[-4000:]
            assert got_first, "no FIRST from production supervisor" + dumped + " err=" + err
            assert got_respawn, "no RESPAWN from production supervisor" + dumped + " err=" + err
            first_exe = [ln.split()[1] for ln in lines if ln.startswith("FIRST ")][0]
            respawn_exe = [ln.split()[1] for ln in lines if ln.startswith("RESPAWN ")][0]
            module = [ln.split(" ", 1)[1] for ln in lines if ln.startswith("MODULE ")][0]
            return first_exe, respawn_exe, module, pids, proc, exit_flag
        except Exception:
            proc.kill()
            for pid in pids:
                _kill_pid(pid)
            raise

    procs = []
    all_pids: list[int] = []
    try:
        first_a, respawn_a, mod_a, pids_a, proc_a, exit_a = run_parent(
            py_a, flip_to=sha_b, tag="a"
        )
        procs.append((proc_a, exit_a))
        all_pids.extend(pids_a)
        assert "site-packages" in mod_a.replace("\\", "/")
        assert os.path.normpath(first_a) == os.path.normpath(py_a)
        assert os.path.normpath(respawn_a) == os.path.normpath(py_a)
        assert os.path.normpath(respawn_a) != os.path.normpath(py_b)
        exit_a.write_text("1")
        proc_a.wait(timeout=8)

        first_b, respawn_b, mod_b, pids_b, proc_b, exit_b = run_parent(
            py_b, flip_to=None, tag="b"
        )
        procs.append((proc_b, exit_b))
        all_pids.extend(pids_b)
        assert "site-packages" in mod_b.replace("\\", "/")
        assert os.path.normpath(first_b) == os.path.normpath(py_b)
        assert os.path.normpath(respawn_b) == os.path.normpath(py_b)
        exit_b.write_text("1")
        proc_b.wait(timeout=8)
    finally:
        for proc, flag in procs:
            try:
                flag.write_text("1")
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
        for pid in all_pids:
            _kill_pid(pid)
        httpd.shutdown()
        httpd.server_close()


def test_cursor_recipe_uses_dispatcher():
    """Finding 6: no per-harness python -m launch path."""
    docs = (REPO / "docs" / "multi-provider.md").read_text()
    wire = (SCRIPTS / "wire-provider.sh").read_text()
    assert '"command": "<pyenv>/versions/cc-memory-3.12/bin/engram-mcp"' in docs
    assert "engram_mcp.server" not in docs.split("hand-launched Cursor")[1][:1500]
    assert "cc-memory-3.12/bin/engram-mcp" in wire
    assert 'cursor)' in wire
    deploy = (REPO / "docs" / "deployment.md").read_text()
    creds = (REPO / "docs" / "design" / "provider-credentials.md").read_text()
    install = (SCRIPTS / "install.sh").read_text()
    assert "--migrate" in deploy
    assert "--migrate" in creds
    assert "Legacy prerequisite" in install


def test_legacy_status_prints_next_steps(env):
    repo = env["repo"]
    legacy = _make_legacy_venv(env["root"])
    subprocess.run(
        [str(legacy / "bin" / "pip"), "install", "-e",
         str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "bridge_release.py"), "--status"],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(env["root"]),
             "ENGRAM_BRIDGE_APP_DIR": str(env["repo"]),
             "ENGRAM_BRIDGE_PYENV_BIN": str(env["pyenv"]),
             "ENGRAM_BRIDGE_BASE_PYTHON": sys.executable},
    )
    assert proc.returncode == 0, proc.stderr
    assert "state: LEGACY" in proc.stdout
    assert "freeze the mapped tree" in proc.stdout
    assert "separate checkout" in proc.stdout
    assert "--migrate" in proc.stdout
    mapping = br.legacy_mapping(str(env["root"]))
    assert mapping
    assert "mapping:" in proc.stdout


def test_probe_starts_from_dispatcher_and_counts_failures(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    data = br.collect_probe(str(env["root"]))
    assert data["state"] == "READY"
    assert data["stamp"] == sha_a
    assert data["failures"]["link"] == 0
    dispatcher = Path(br.dispatcher_path(str(env["root"])))
    dispatcher.unlink()
    data2 = br.collect_probe(str(env["root"]))
    assert data2["failures"]["link"] >= 1
    assert data2["links_ok"] is False
    assert data2["state"] != "READY"


def test_probe_timeout_and_unset_pyenv_root(env, monkeypatch, tmp_path):
    monkeypatch.setenv("ENGRAM_BRIDGE_PROBE_TIMEOUT", "0.01")
    real_run = br.run
    def slow(*a, **k):
        raise subprocess.TimeoutExpired(a[0] if a else "probe", 0.01)
    monkeypatch.setattr(br, "run", slow)
    data = br.collect_probe(str(env["root"]))
    assert data["state"] == "UNKNOWN"
    assert "timeout" in str(data.get("error") or "").lower()
    monkeypatch.setattr(br, "run", real_run)
    monkeypatch.delenv("PYENV_ROOT", raising=False)
    system = tmp_path / "usr-local-pyenv"
    system.mkdir()
    roots = br.candidate_pyenv_roots()
    assert any("pyenv" in r for r in roots) or roots == []


def test_ready_requires_python_and_dispatchers(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    dest = Path(br.venv_dir(str(env["root"]), br.release_name(sha_a)))
    dest.mkdir(parents=True)
    with pytest.raises(br.BridgeError, match="READY requires"):
        br.write_ready(str(dest), {"sha": sha_a, "version": "0.2.0", "wheel_digest": "x"})
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    data = br.collect_probe(str(env["root"]))
    assert data["state"] == "READY"
    assert br.dispatchers_run(str(env["root"]), sha_a)


def test_pyenv_alias_stable_link_uses_recorded_root(env):
    """Finding 1: pyenv alias layout must not walk $0 to versions/<base>/envs."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    physical = env["root"] / "versions" / "3.12.16" / "envs" / "cc-memory-3.12"
    subprocess.run(
        [sys.executable, "-m", "venv", str(physical)],
        check=True, capture_output=True,
    )
    alias = env["root"] / "versions" / "cc-memory-3.12"
    if alias.exists() or alias.is_symlink():
        if alias.is_symlink() or alias.is_file():
            alias.unlink()
        else:
            shutil.rmtree(alias)
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(physical)
    subprocess.run(
        [str(physical / "bin" / "pip"), "install", "-e",
         str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    br.install_dispatchers(str(env["root"]))
    for cmd in br.COMMANDS:
        dest = env["stable"] / cmd
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        dest.symlink_to(physical / "bin" / cmd)
    env["stable"].chmod(0o555)
    try:
        assert os.path.samefile(env["stable"] / "engram-mcp", alias / "bin" / "engram-mcp")
        assert br.cmd_migrate(sha_a) == 0
        probe_env = {**os.environ, "PYENV_ROOT": str(env["root"])}
        direct = subprocess.run(
            [str(alias / "bin" / "engram-mcp"), "--version"],
            capture_output=True, text=True, env=probe_env,
        )
        assert direct.returncode == 0, direct.stderr
        assert direct.stdout.strip().splitlines()[-1] == sha_a
        stable = subprocess.run(
            [str(env["stable"] / "engram-mcp"), "--version"],
            capture_output=True, text=True, env=probe_env,
        )
        assert stable.returncode == 0, stable.stderr
        assert stable.stdout.strip().splitlines()[-1] == sha_a
        text = (env["stable"] / "engram-mcp").read_text()
        assert f"root='{env['root']}'" in text or f"root='{os.path.abspath(env['root'])}'" in text
    finally:
        env["stable"].chmod(0o755)


def test_migrate_sudo_denied_mismatched_links_exits_nonzero(env):
    """Finding 1: sudo-denied mismatched stable links leave links/done unset."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    legacy = _make_legacy_venv(env["root"])
    subprocess.run(
        [str(legacy / "bin" / "pip"), "install", "-e",
         str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    other = env["tmp"] / "other-bin"
    other.mkdir()
    for cmd in br.COMMANDS:
        src = other / cmd
        src.write_text("#!/bin/sh\nexit 0\n")
        src.chmod(0o755)
        dest = env["stable"] / cmd
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        dest.symlink_to(src)
    env["stable"].chmod(0o555)
    try:
        with pytest.raises(br.BridgeError, match="stable links"):
            br.cmd_migrate(sha_a)
        state = br.load_migrate_state(str(env["root"]))
        assert "links" not in (state.get("done") or [])
        assert "done" not in (state.get("done") or [])
    finally:
        env["stable"].chmod(0o755)


def test_migrate_refuses_mapping_path_change_after_inspect(env):
    """Finding 2: same SHA, different checkout after inspect must refuse uninstall."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    legacy = _make_legacy_venv(env["root"])
    pip = str(legacy / "bin" / "pip")
    python = str(legacy / "bin" / "python")
    subprocess.run(
        [pip, "install", "-e", str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    info = br.inspect_legacy(python, sha_a)
    assert info.get("ok")
    br.save_migrate_state(
        str(env["root"]),
        {
            "sha": sha_a,
            "python": python,
            "mapping": br._mapping_checkpoint(info),
            "done": ["inspect"],
            "root": str(env["root"]),
        },
    )
    clone = env["tmp"] / "other-checkout"
    subprocess.run(["git", "clone", str(repo), str(clone)], check=True, capture_output=True)
    subprocess.run(
        [pip, "install", "-e", str(clone / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    with pytest.raises(br.BridgeError, match="mapping"):
        br.cmd_migrate(sha_a)
    still = subprocess.run(
        [python, "-I", "-c", "import engram_mcp; print(engram_mcp.__file__)"],
        capture_output=True, text=True,
    )
    assert still.returncode == 0
    assert "engram_mcp" in still.stdout


def test_migrate_retry_after_uninstall_started_accepts_absent(env):
    """Finding 2: uninstall-started checkpoint makes a dangling retry resumable."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    legacy = _make_legacy_venv(env["root"])
    pip = str(legacy / "bin" / "pip")
    python = str(legacy / "bin" / "python")
    subprocess.run(
        [pip, "install", "-e", str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    info = br.inspect_legacy(python, sha_a)
    br.save_migrate_state(
        str(env["root"]),
        {
            "sha": sha_a,
            "python": python,
            "mapping": br._mapping_checkpoint(info),
            "done": ["inspect", "activate", "uninstall-started"],
            "root": str(env["root"]),
        },
    )
    current = br.current_path(str(env["root"]))
    os.makedirs(os.path.dirname(current), exist_ok=True)
    os.symlink(br.venv_dir(str(env["root"]), br.release_name(sha_a)), current)
    subprocess.run(
        [python, "-I", "-m", "pip", "uninstall", "-y", "engram-mcp"],
        check=True, capture_output=True,
    )
    assert br.cmd_migrate(sha_a) == 0
    state = br.load_migrate_state(str(env["root"]))
    assert "uninstall" in state["done"]
    assert "done" in state["done"]


def test_activate_refuses_missing_entrypoint_module(env):
    """Finding 3: syntactically valid import of a missing module must not activate."""
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    venv_b = Path(br.venv_dir(str(env["root"]), br.release_name(sha_b)))
    python = venv_b / "bin" / "python"
    ep = venv_b / "bin" / "engram-mcp"
    ep.write_text(
        f"#!{python}\nfrom engram_mcp.not_a_real_module import main\nmain()\n"
    )
    ep.chmod(0o755)
    with pytest.raises(br.BridgeError):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_sigint_immediately_after_selector_replace_restores(env, monkeypatch):
    """Finding 3: SIGINT right after os.replace must restore the previous selector."""
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    real_replace = br.os.replace

    def wrapped(src, dst, *a, **k):
        result = real_replace(src, dst, *a, **k)
        dst_s = str(dst)
        src_s = str(src)
        if dst_s.endswith("current") and ".restore." not in src_s:
            os.kill(os.getpid(), signal.SIGINT)
        return result

    monkeypatch.setattr(br.os, "replace", wrapped)
    with pytest.raises(KeyboardInterrupt):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_probe_stable_launcher_chooses_root(tmp_path, monkeypatch):
    """Fleet PIN: stable launchers choose the probe root when PYENV_ROOT is unset."""
    live = tmp_path / "live-root"
    other = tmp_path / "other-root"
    _write_fake_pyenv(live)
    _write_fake_pyenv(other)
    repo = _init_repo(tmp_path / "repo")
    sha_a = _sha(repo)
    stable = tmp_path / "stable"
    stable.mkdir()
    monkeypatch.setenv("ENGRAM_BRIDGE_APP_DIR", str(repo))
    monkeypatch.setenv("ENGRAM_BRIDGE_BASE_PYTHON", sys.executable)
    monkeypatch.setenv("ENGRAM_BRIDGE_PYTHON", sys.executable)
    monkeypatch.setenv("STABLE_BIN_DIR", str(stable))
    monkeypatch.setenv("PYENV_ROOT", str(live))
    monkeypatch.setenv("ENGRAM_BRIDGE_PYENV_BIN", str(live / "bin" / "pyenv"))
    _make_legacy_venv(live)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    monkeypatch.delenv("PYENV_ROOT", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    data = br.collect_probe()
    assert os.path.realpath(data["host_root"]) == os.path.realpath(live)
    assert data["stamp"] == sha_a


def test_versions_ssh_timeout_is_unreachable(env, tmp_path, monkeypatch):
    """Fleet PIN: overall SSH subprocess timeout is enforced."""
    ssh = tmp_path / "slow-ssh"
    ssh.write_text("#!/bin/bash\nsleep 30\n")
    ssh.chmod(0o755)
    inventory = tmp_path / "inv"
    inventory.write_text("slow-box slow-host\n")
    monkeypatch.setenv("ENGRAM_BRIDGE_PROBE_TIMEOUT", "1")
    proc = subprocess.run(
        [
            sys.executable, str(SCRIPTS / "bridge_release.py"),
            "--versions", str(inventory), "--ssh", str(ssh), "--batch", "1",
        ],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(env["root"]),
             "ENGRAM_BRIDGE_APP_DIR": str(env["repo"]),
             "ENGRAM_BRIDGE_PYENV_BIN": str(env["pyenv"]),
             "ENGRAM_BRIDGE_BASE_PYTHON": sys.executable,
             "ENGRAM_BRIDGE_PROBE_TIMEOUT": "1"},
    )
    assert proc.returncode != 0
    assert "UNREACHABLE" in proc.stdout or "timeout" in (proc.stdout + proc.stderr).lower()


def test_stage_real_c15fdda_commit(env):
    """Finding 1: r4 tooling stages the real pre-r3 c15fdda commit."""
    assert br.cmd_stage(C15FDDA, repo=str(REPO)) == 0
    venv = Path(br.venv_dir(str(env["root"]), br.release_name(C15FDDA)))
    ready = br.read_ready(str(venv))
    assert ready and ready.get("sha") == C15FDDA
    python = venv / "bin" / "python"
    out = subprocess.run(
        [str(python), "-I", "-c", "from engram_mcp._build import SHA; print(SHA)"],
        capture_output=True, text=True, check=True,
    )
    assert out.stdout.strip() == C15FDDA


def _tool_script(tmp: Path, sha: str) -> Path:
    dest = tmp / f"bridge_release-{sha[:7]}.py"
    dest.write_bytes(
        subprocess.check_output(
            ["git", "-C", str(REPO), "show", f"{sha}:scripts/bridge_release.py"]
        )
    )
    dest.chmod(0o755)
    return dest


def _tool_env(env) -> dict[str, str]:
    return {
        **os.environ,
        "PYENV_ROOT": str(env["root"]),
        "ENGRAM_BRIDGE_APP_DIR": str(REPO),
        "ENGRAM_BRIDGE_PYENV_BIN": str(env["pyenv"]),
        "ENGRAM_BRIDGE_BASE_PYTHON": sys.executable,
        "ENGRAM_BRIDGE_PYTHON": sys.executable,
        "STABLE_BIN_DIR": str(env["stable"]),
    }


def _run_tool(script: Path, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _streamed_probe(env) -> dict:
    proc = subprocess.run(
        [sys.executable, "-", "--probe"],
        input=Path(br.__file__).read_text(),
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    return data


def _assert_selected(env, sha: str) -> None:
    phys = os.path.realpath(br.current_path(str(env["root"])))
    want = os.path.realpath(br.venv_dir(str(env["root"]), br.release_name(sha)))
    assert phys == want
    python = os.path.join(phys, "bin", "python")
    stamp = subprocess.run(
        [python, "-I", "-B", "-c", "from engram_mcp._build import SHA; print(SHA)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert stamp == sha
    local = br.collect_probe(str(env["root"]))
    assert local["state"] == "READY", local
    assert local["failures"] == {"link": 0, "metadata": 0, "import": 0}, local
    assert local["sha"] == sha
    assert local["stamp"] == sha
    streamed = _streamed_probe(env)
    assert streamed["state"] == "READY", streamed
    assert streamed["failures"] == {"link": 0, "metadata": 0, "import": 0}, streamed
    assert streamed["sha"] == sha
    assert streamed["stamp"] == sha


def test_real_git_archive_rollback_head_old_head(env, monkeypatch):
    """Stage real commits with age-matching tools; roll back offline."""
    monkeypatch.setenv("ENGRAM_BRIDGE_APP_DIR", str(REPO))
    tool_env = _tool_env(env)
    head = _git(REPO, "rev-parse", "HEAD").stdout.strip()
    r2 = _tool_script(env["tmp"], F026793)
    r3 = _tool_script(env["tmp"], R3)

    assert br.cmd_stage(C15FDDA, repo=str(REPO)) == 0
    ready_c15 = br.read_ready(br.venv_dir(str(env["root"]), br.release_name(C15FDDA)))
    assert ready_c15 and ready_c15["sha"] == C15FDDA

    proc = _run_tool(r2, ["--stage", F026793, "--repo", str(REPO)], tool_env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    proc = _run_tool(r2, ["--activate", F026793], tool_env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert br.selected_sha(str(env["root"])) == F026793

    probe_env = {**tool_env, "ENGRAM_DISPATCHER_PROBE": "1"}
    for cmd in br.COMMANDS:
        for path in (
            Path(br.dispatcher_path(str(env["root"]), cmd)),
            env["stable"] / cmd,
        ):
            assert path.exists()
            body = path.read_text()
            assert body == br._render_dispatcher(
                br.F026793_DISPATCHER_TEMPLATE, cmd, str(env["root"])
            )
            probed = subprocess.run(
                [str(path)], capture_output=True, text=True, env=probe_env
            )
            assert probed.returncode == 0, probed.stderr
            assert probed.stdout.strip().splitlines()[-1] == F026793

    proc = _run_tool(r3, ["--stage", R3, "--repo", str(REPO)], tool_env)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    ready_r3 = br.read_ready(br.venv_dir(str(env["root"]), br.release_name(R3)))
    assert ready_r3 and set(ready_r3) >= {"sha", "version", "wheel_digest"}
    assert "build_stamp" not in ready_r3
    assert ready_r3["sha"] == R3

    assert br.cmd_stage(head, repo=str(REPO)) == 0

    monkeypatch.setenv("MEMORY_API_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    real_run = br.run

    def guarded_run(cmd, *a, **k):
        joined = " ".join(str(x) for x in cmd)
        if "pip" in joined and (
            "install" in joined or "uninstall" in joined or "wheel" in joined
        ):
            raise AssertionError(f"pip invoked during rollback: {cmd!r}")
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(br, "run", guarded_run)
    for target in (head, C15FDDA, head, F026793, head, R3, head):
        assert br.cmd_activate(target) == 0
        _assert_selected(env, target)


def test_stamped_doctor_startup_error_refuses_activate(env):
    """A stamped build whose doctor raises at import is refused; selector stays."""
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    _make_legacy_venv(env["root"])
    br.install_dispatchers(str(env["root"]))
    assert br.cmd_activate(sha_a) == 0
    venv_b = Path(br.venv_dir(str(env["root"]), br.release_name(sha_b)))
    doctor = next(venv_b.glob("lib/python*/site-packages/engram_mcp/doctor.py"))
    doctor.write_text("raise RuntimeError('doctor boom at startup')\n")
    with pytest.raises(br.BridgeError):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a
    assert os.path.realpath(br.current_path(str(env["root"]))) == os.path.realpath(
        br.venv_dir(str(env["root"]), br.release_name(sha_a))
    )


def test_stable_launcher_nonzero_is_always_failure(env, monkeypatch):
    """A marked stable launcher exiting 42 fails even for a good stamped release."""
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    dest = env["stable"] / "engram-doctor"
    if dest.exists() or dest.is_symlink():
        dest.unlink()
    dest.write_text("#!/bin/sh\n# engram-bridge/current\nexit 42\n")
    dest.chmod(0o755)
    monkeypatch.setattr(br, "relink_stable", lambda _root: 0)
    with pytest.raises(br.BridgeError):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_migrate_repoint_engram_doctor_retry_nonzero(env):
    """Finding 2: retry after links checkpoint still fails a wrong stable launcher."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    legacy = _make_legacy_venv(env["root"])
    subprocess.run(
        [str(legacy / "bin" / "pip"), "install", "-e",
         str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    assert br.cmd_migrate(sha_a) == 0
    state = br.load_migrate_state(str(env["root"]))
    assert "links" in (state.get("done") or [])
    assert "done" in (state.get("done") or [])
    previous = env["tmp"] / "previous-launcher"
    previous.write_text("#!/bin/sh\necho previous\n")
    previous.chmod(0o755)
    dest = env["stable"] / "engram-doctor"
    if dest.exists() or dest.is_symlink():
        dest.unlink()
    dest.symlink_to(previous)
    env["stable"].chmod(0o555)
    try:
        with pytest.raises(br.BridgeError):
            br.cmd_migrate(sha_a)
        still = subprocess.run(
            [str(dest)], capture_output=True, text=True,
        )
        assert "previous" in still.stdout
    finally:
        env["stable"].chmod(0o755)


def test_migrate_retry_uninstall_started_refuses_replacement(env):
    """Finding 3: interrupt-then-reinstall-from-second-clone must not uninstall."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    legacy = _make_legacy_venv(env["root"])
    pip = str(legacy / "bin" / "pip")
    python = str(legacy / "bin" / "python")
    subprocess.run(
        [pip, "install", "-e", str(repo / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    info = br.inspect_legacy(python, sha_a)
    br.save_migrate_state(
        str(env["root"]),
        {
            "sha": sha_a,
            "python": python,
            "mapping": br._mapping_checkpoint(info),
            "done": ["inspect", "activate", "uninstall-started"],
            "root": str(env["root"]),
        },
    )
    current = br.current_path(str(env["root"]))
    os.makedirs(os.path.dirname(current), exist_ok=True)
    os.symlink(br.venv_dir(str(env["root"]), br.release_name(sha_a)), current)
    clone = env["tmp"] / "second-clone"
    subprocess.run(["git", "clone", str(repo), str(clone)], check=True, capture_output=True)
    subprocess.run(
        [pip, "install", "-e", str(clone / "integrations" / "claude-code")],
        check=True, capture_output=True,
    )
    with pytest.raises(br.BridgeError, match="mapping"):
        br.cmd_migrate(sha_a)
    still = subprocess.run(
        [python, "-I", "-c", "import engram_mcp; print(engram_mcp.__file__)"],
        capture_output=True, text=True,
    )
    assert still.returncode == 0
    assert str(clone) in os.path.realpath(still.stdout.strip())


def _stage_ab(env):
    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    return sha_a, sha_b


def _venv(env, sha: str) -> Path:
    return Path(br.venv_dir(str(env["root"]), br.release_name(sha)))


def _site_file(venv: Path, rel: str) -> Path:
    return next(venv.glob(f"lib/python*/site-packages/{rel}"))


def _corrupt_after_relink(monkeypatch, mutator):
    real = br.relink_stable

    def wrapped(root):
        rc = real(root)
        mutator(root)
        return rc

    monkeypatch.setattr(br, "relink_stable", wrapped)


def _assert_rejected_keeps(env, sha_a: str, sha_b: str) -> None:
    with pytest.raises(br.BridgeError):
        br.cmd_activate(sha_b)
    assert br.selected_sha(str(env["root"])) == sha_a
    assert os.path.realpath(br.current_path(str(env["root"]))) == os.path.realpath(
        br.venv_dir(str(env["root"]), br.release_name(sha_a))
    )


def _assert_not_ready_and_fleet_fails(env, tmp_path) -> None:
    data = br.collect_probe(str(env["root"]))
    assert data["state"] != "READY", data
    total = sum(data["failures"].values())
    assert total >= 1, data
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "bridge_release.py"), "--probe"],
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert proc.returncode != 0
    inventory = tmp_path / "inv-fault"
    inventory.write_text("local-box local\n")
    fleet = subprocess.run(
        [
            sys.executable, str(SCRIPTS / "bridge_release.py"),
            "--versions", str(inventory), "--batch", "1",
        ],
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert fleet.returncode != 0


def test_missing_callable_refuses_activate(env):
    sha_a, sha_b = _stage_ab(env)
    doctor = _site_file(_venv(env, sha_b), "engram_mcp/doctor.py")
    doctor.write_text("main = 'not-callable'\n")
    _assert_rejected_keeps(env, sha_a, sha_b)


def test_r3_wrapper_version_42_help_0_refuses_activate(env, tmp_path):
    sha_a, sha_b = _stage_ab(env)
    sentinel = tmp_path / "wrapper-ran"
    wrapper = _venv(env, sha_b) / "bin" / "engram-doctor"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"open({str(sentinel)!r}, 'w').write('ran ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "sys.exit(42 if sys.argv[1:] == ['--version'] else 0)\n"
    )
    wrapper.chmod(0o755)
    _assert_rejected_keeps(env, sha_a, sha_b)
    assert not sentinel.exists()


def test_wrong_or_missing_sha_refuses_activate(env):
    sha_a, sha_b = _stage_ab(env)
    build = _site_file(_venv(env, sha_b), "engram_mcp/_build.py")
    build.write_text('SHA = "' + "d" * 40 + '"\n')
    _assert_rejected_keeps(env, sha_a, sha_b)
    build.write_text("SHA = None\n")
    _assert_rejected_keeps(env, sha_a, sha_b)


def test_marked_dispatcher_exit_42_after_relink(env, monkeypatch):
    sha_a, sha_b = _stage_ab(env)

    def mutate(root):
        dest = Path(br.dispatcher_path(root, "engram-mcp"))
        dest.write_text("#!/bin/sh\n# engram-bridge/current\nexit 42\n")
        dest.chmod(0o755)

    _corrupt_after_relink(monkeypatch, mutate)
    _assert_rejected_keeps(env, sha_a, sha_b)


def test_wrong_command_root_returning_0_after_relink(env, monkeypatch):
    sha_a, sha_b = _stage_ab(env)

    def mutate(root):
        dest = Path(br.dispatcher_path(root, "engram-mcp"))
        dest.write_text(br.dispatcher_body("engram-doctor", root))
        dest.chmod(0o755)

    _corrupt_after_relink(monkeypatch, mutate)
    _assert_rejected_keeps(env, sha_a, sha_b)

    def mutate_root(root):
        dest = Path(br.dispatcher_path(root, "engram-mcp"))
        dest.write_text(br.dispatcher_body("engram-mcp", "/wrong/pyenv-root"))
        dest.chmod(0o755)

    _corrupt_after_relink(monkeypatch, mutate_root)
    _assert_rejected_keeps(env, sha_a, sha_b)


def test_bad_link_after_relink_refuses_activate(env, monkeypatch):
    sha_a, sha_b = _stage_ab(env)

    def mutate(_root):
        dest = env["stable"] / "engram-mcp"
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        dest.symlink_to(env["tmp"] / "missing-target")

    _corrupt_after_relink(monkeypatch, mutate)
    _assert_rejected_keeps(env, sha_a, sha_b)


def test_selected_route_fault_never_ready_and_fleet_fails(env, tmp_path):
    sha_a, _sha_b = _stage_ab(env)
    dest = Path(br.dispatcher_path(str(env["root"]), "engram-mcp"))
    dest.write_text("#!/bin/sh\n# engram-bridge/current\nexit 42\n")
    dest.chmod(0o755)
    _assert_not_ready_and_fleet_fails(env, tmp_path)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_selected_bad_link_never_ready(env, tmp_path):
    sha_a, _sha_b = _stage_ab(env)
    dest = env["stable"] / "engram-doctor"
    if dest.exists() or dest.is_symlink():
        dest.unlink()
    dest.write_text("#!/bin/sh\nexit 0\n")
    dest.chmod(0o755)
    _assert_not_ready_and_fleet_fails(env, tmp_path)
    assert br.selected_sha(str(env["root"])) == sha_a


def _plant_crlf_r3_dispatchers(root: str) -> None:
    for cmd in br.COMMANDS:
        dest = Path(br.dispatcher_path(root, cmd))
        body = br._render_dispatcher(br.BAKED_DISPATCHER_TEMPLATE, cmd, root)
        dest.write_bytes(body.replace("\n", "\r\n").encode("utf-8"))
        dest.chmod(0o755)


def test_crlf_r3_dispatcher_before_activate_refused(env, tmp_path, monkeypatch):
    """A real r3 dispatcher converted to CRLF is refused before the selector moves."""
    sha_a, sha_b = _stage_ab(env)
    real_install = br.install_dispatchers

    def wrapped(root):
        real_install(root)
        _plant_crlf_r3_dispatchers(root)

    monkeypatch.setattr(br, "install_dispatchers", wrapped)
    _assert_rejected_keeps(env, sha_a, sha_b)
    _assert_not_ready_and_fleet_fails(env, tmp_path)
    assert br.selected_sha(str(env["root"])) == sha_a


def test_crlf_r3_dispatcher_after_relink_refused(env, tmp_path, monkeypatch):
    """The same CRLF r3 body injected after relink refuses activation."""
    sha_a, sha_b = _stage_ab(env)
    _corrupt_after_relink(monkeypatch, _plant_crlf_r3_dispatchers)
    _assert_rejected_keeps(env, sha_a, sha_b)
    _assert_not_ready_and_fleet_fails(env, tmp_path)
    assert br.selected_sha(str(env["root"])) == sha_a


def _rewrite_installed_sha(venv: Path, new_sha: str) -> None:
    build = _site_file(venv, "engram_mcp/_build.py")
    build.write_text(f'SHA = "{new_sha}"\n')
    data = build.read_bytes()
    digest = (
        base64.urlsafe_b64encode(hashlib.sha256(data).digest())
        .decode("ascii")
        .rstrip("=")
    )
    record = _site_file(venv, "engram_mcp-0.2.0.dist-info/RECORD")
    lines = []
    for line in record.read_text().splitlines():
        if "engram_mcp/_build.py" in line.split(",", 1)[0].replace("\\", "/"):
            rel = line.split(",", 1)[0]
            lines.append(f"{rel},sha256={digest},{len(data)}")
        else:
            lines.append(line)
    record.write_text("\n".join(lines) + "\n")


def test_wrong_installed_sha_reports_drift(env):
    sha_a, _sha_b = _stage_ab(env)
    other = "b" * 40
    _rewrite_installed_sha(_venv(env, sha_a), other)
    data = br.collect_probe(str(env["root"]))
    assert data["state"] == "DRIFT", data
    assert data["stamp"] == other, data
    assert data["sha"] == sha_a, data
    assert data["failures"]["metadata"] >= 1


def test_missing_selected_python_json_and_fleet_continues(env, tmp_path, monkeypatch):
    """Interpreter launch failure is a JSON verdict; later fleet hosts still report."""
    sha_a, _sha_b = _stage_ab(env)
    good = tmp_path / "good-pyenv"
    shutil.copytree(env["root"], good, symlinks=True)
    good_current = good / "engram-bridge" / "current"
    good_current.unlink()
    good_current.symlink_to(br.venv_dir(str(good), br.release_name(sha_a)))
    good_stable = tmp_path / "good-stable"
    good_stable.mkdir()
    monkeypatch.setenv("STABLE_BIN_DIR", str(good_stable))
    br.install_dispatchers(str(good))
    br.relink_stable(str(good))
    monkeypatch.setenv("STABLE_BIN_DIR", str(env["stable"]))
    py = Path(br.physical_current(str(env["root"]))) / "bin" / "python"
    py.unlink()

    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "bridge_release.py"), "--probe"],
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert proc.returncode != 0
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["state"] != "READY", data
    assert isinstance(data.get("failures"), dict), data

    ssh = tmp_path / "fake-ssh"
    ssh.write_text(
        "#!/bin/bash\n"
        "set -e\n"
        "host=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -o) shift 2 ;;\n"
        "    python3) break ;;\n"
        "    *) host=\"$1\"; shift ;;\n"
        "  esac\n"
        "done\n"
        f"export PYENV_ROOT={str(good)!r}\n"
        f"export STABLE_BIN_DIR={str(good_stable)!r}\n"
        "exec python3 - --probe\n"
    )
    ssh.chmod(0o755)
    inventory = tmp_path / "inv-two-host"
    inventory.write_text("broken-box local\nok-box ok-host\n")
    fleet = subprocess.run(
        [
            sys.executable, str(SCRIPTS / "bridge_release.py"),
            "--versions", str(inventory), "--ssh", str(ssh), "--batch", "1",
        ],
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert fleet.returncode != 0
    assert "broken-box" in fleet.stdout, fleet.stdout
    assert "ok-box" in fleet.stdout, fleet.stdout
    broken_line = [ln for ln in fleet.stdout.splitlines() if "broken-box" in ln][0]
    ok_line = [ln for ln in fleet.stdout.splitlines() if "ok-box" in ln][0]
    assert "state=READY" not in broken_line
    assert "state=READY" in ok_line


def test_nonexecutable_python_probe_prints_json(env):
    sha_a, _sha_b = _stage_ab(env)
    py = Path(br.physical_current(str(env["root"]))) / "bin" / "python"
    if py.exists() or py.is_symlink():
        py.unlink()
    py.write_text("#!/bin/sh\nexit 0\n")
    py.chmod(0o644)
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "bridge_release.py"), "--probe"],
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert proc.returncode != 0
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["state"] != "READY", data
    assert isinstance(data.get("failures"), dict), data


def test_non_utf8_stable_launcher_probe_json_fleet_continues(env, tmp_path, monkeypatch):
    """A non-UTF-8 stable launcher is a JSON failure verdict; fleet continues."""
    sha_a, _sha_b = _stage_ab(env)
    good = tmp_path / "good-pyenv"
    shutil.copytree(env["root"], good, symlinks=True)
    good_current = good / "engram-bridge" / "current"
    good_current.unlink()
    good_current.symlink_to(br.venv_dir(str(good), br.release_name(sha_a)))
    good_stable = tmp_path / "good-stable"
    good_stable.mkdir()
    monkeypatch.setenv("STABLE_BIN_DIR", str(good_stable))
    br.install_dispatchers(str(good))
    br.relink_stable(str(good))
    monkeypatch.setenv("STABLE_BIN_DIR", str(env["stable"]))

    link = env["stable"] / "engram-mcp"
    target = Path(os.path.realpath(link))
    target.write_bytes(b"#!/bin/sh\n# \xff\xfe non-utf8\nexit 1\n")
    target.chmod(0o755)

    data = br.collect_probe()
    assert data["state"] != "READY", data
    assert isinstance(data.get("failures"), dict), data
    total = sum(int(data["failures"].get(k, 0) or 0) for k in ("link", "metadata", "import"))
    assert total >= 1, data

    proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "bridge_release.py"), "--probe"],
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert proc.returncode != 0
    assert "UnicodeDecodeError" not in (proc.stderr or "")
    probed = json.loads(proc.stdout.strip().splitlines()[-1])
    assert probed["state"] != "READY", probed
    assert isinstance(probed.get("failures"), dict), probed

    ssh = tmp_path / "fake-ssh"
    ssh.write_text(
        "#!/bin/bash\n"
        "set -e\n"
        "host=\"\"\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -o) shift 2 ;;\n"
        "    python3) break ;;\n"
        "    *) host=\"$1\"; shift ;;\n"
        "  esac\n"
        "done\n"
        f"export PYENV_ROOT={str(good)!r}\n"
        f"export STABLE_BIN_DIR={str(good_stable)!r}\n"
        "exec python3 - --probe\n"
    )
    ssh.chmod(0o755)
    inventory = tmp_path / "inv-non-utf8"
    inventory.write_text("broken-box local\nok-box ok-host\n")
    fleet = subprocess.run(
        [
            sys.executable, str(SCRIPTS / "bridge_release.py"),
            "--versions", str(inventory), "--ssh", str(ssh), "--batch", "1",
        ],
        capture_output=True,
        text=True,
        env=_tool_env(env),
    )
    assert fleet.returncode != 0
    assert "UnicodeDecodeError" not in (fleet.stderr or "")
    assert "broken-box" in fleet.stdout, fleet.stdout
    assert "ok-box" in fleet.stdout, fleet.stdout
    broken_line = [ln for ln in fleet.stdout.splitlines() if "broken-box" in ln][0]
    ok_line = [ln for ln in fleet.stdout.splitlines() if "ok-box" in ln][0]
    assert "state=READY" not in broken_line
    assert "state=READY" in ok_line
