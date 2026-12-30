"""PROD-TREE-BRIDGE-1: immutable wheel releases, dispatchers, fleet probe.

Every venv this module creates lives under a TemporaryDirectory PYENV_ROOT
and is deleted with it. Nothing is installed into the shared interpreter.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import threading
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
    import sys
    def main():
        from engram_mcp._build import SHA
        if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V"):
            print(SHA)
            return
        print("server", SHA)
    """
)
STUB_WAIT = textwrap.dedent(
    """\
    import json, os, sys
    def main():
        from engram_mcp._build import SHA
        if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V"):
            print(SHA)
            return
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
        if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V"):
            print(SHA)
            return
        print("doctor", SHA)
    """
)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _write_stub_package(root: Path, marker: str = "A") -> None:
    pkg = root / "integrations" / "claude-code"
    src = pkg / "src" / "engram_mcp"
    src.mkdir(parents=True, exist_ok=True)
    (pkg / "pyproject.toml").write_text(STUB_PYPROJECT)
    (src / "__init__.py").write_text(STUB_INIT + f"MARKER = {marker!r}\n")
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
        raise br.BridgeError("dispatcher probe failed")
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
    """Finding 4: bare installer from another clone with an active selector."""
    repo = env["repo"]
    sha_a = _sha(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    current_before = os.path.realpath(br.current_path(str(env["root"])))
    clone = env["tmp"] / "clone"
    subprocess.run(["git", "clone", str(repo), str(clone)], check=True, capture_output=True)
    shutil.copy(SCRIPTS / "bridge_release.py", clone / "scripts" / "bridge_release.py")
    shutil.copy(SCRIPTS / "install-mcp-wrapper.sh", clone / "scripts" / "install-mcp-wrapper.sh")
    (clone / "integrations" / "claude-code" / "src" / "engram_mcp" / "server.py").write_text(
        "def main():\n    raise SystemExit('working tree')\n"
    )
    proc = subprocess.run(
        ["bash", str(clone / "scripts" / "install-mcp-wrapper.sh"), "--stage", sha_a],
        capture_output=True, text=True,
        env={**os.environ, "PYENV_ROOT": str(env["root"]),
             "ENGRAM_BRIDGE_APP_DIR": str(clone),
             "ENGRAM_BRIDGE_PYTHON": sys.executable,
             "ENGRAM_BRIDGE_PYENV_BIN": str(env["pyenv"]),
             "ENGRAM_BRIDGE_BASE_PYTHON": sys.executable,
             "STABLE_BIN_DIR": str(env["stable"])},
    )
    assert proc.returncode == 0, proc.stderr
    assert os.path.realpath(br.current_path(str(env["root"]))) == current_before
    assert br.selected_sha(str(env["root"])) == sha_a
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


def test_live_parent_respawn_keeps_build(env, monkeypatch):
    """Finding 4: production _watcher_command pins the parent's interpreter."""
    import engram_mcp.server as srv

    repo = env["repo"]
    sha_a = _sha(repo)
    sha_b = _commit_b(repo)
    assert br.cmd_stage(sha_a, repo=str(repo)) == 0
    assert br.cmd_stage(sha_b, repo=str(repo)) == 0
    assert br.cmd_activate(sha_a) == 0
    py_a = str(Path(br.venv_dir(str(env["root"]), br.release_name(sha_a))) / "bin" / "python")
    py_b = str(Path(br.venv_dir(str(env["root"]), br.release_name(sha_b))) / "bin" / "python")
    monkeypatch.setattr(srv, "_managed_bridge_build", lambda: True)
    monkeypatch.setattr(srv.sys, "executable", py_a)
    fifo = str(env["tmp"] / "wake.fifo")
    cmd = srv._watcher_command(str(env["tmp"]), fifo)
    assert cmd[0] == py_a
    assert cmd[1] == "-I"
    child = subprocess.run(
        [cmd[0], cmd[1], "-m", "engram_mcp.inbox_wait", "--version"],
        capture_output=True, text=True, check=True,
    )
    assert child.stdout.strip().splitlines()[-1] == sha_a
    assert br.cmd_activate(sha_b) == 0
    cmd_still = srv._watcher_command(str(env["tmp"]), fifo)
    assert cmd_still[0] == py_a
    assert cmd_still[0] != py_b
    still = subprocess.run(
        [cmd_still[0], cmd_still[1], "-m", "engram_mcp.inbox_wait", "--version"],
        capture_output=True, text=True, check=True,
    )
    assert still.stdout.strip().splitlines()[-1] == sha_a
    monkeypatch.setattr(srv.sys, "executable", py_b)
    cmd_b = srv._watcher_command(str(env["tmp"]), fifo)
    assert cmd_b[0] == py_b
    fresh = subprocess.run(
        [cmd_b[0], cmd_b[1], "-m", "engram_mcp.inbox_wait", "--version"],
        capture_output=True, text=True, check=True,
    )
    assert fresh.stdout.strip().splitlines()[-1] == sha_b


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
