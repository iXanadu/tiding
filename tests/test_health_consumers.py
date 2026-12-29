"""Probe executable operator scripts against a disposable loopback response."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

import pytest

from health_cases import DEGRADED, EMBEDDINGS_DOWN, HEALTH_CASES

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def health_endpoint():
    replies = []
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            code, payload = replies[min(len(requests) - 1, len(replies) - 1)]
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            if code == 302:
                self.send_header("Location", "/redirected")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", replies, requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("script, arguments", [
    ("graceful-deploy.sh", ["--no-pull"]),
    ("start.sh", []),
    ("restart.sh", []),
])
def test_service_scripts_wait_for_core_health(script, arguments, tmp_path, health_endpoint):
    url, replies, requests = health_endpoint
    replies.extend([
        (200, EMBEDDINGS_DOWN),
        (200, {**DEGRADED, "sha": "deadbee"}),
    ])
    app_scripts = tmp_path / "scripts"
    app_scripts.mkdir()
    for name in (script, "health_usable.py"):
        shutil.copy(SCRIPTS / name, app_scripts / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "git": (
            'for a in "$@"; do\n'
            '  if [ "$a" = rev-parse ]; then echo deadbeefdeadbeefdeadbeefdeadbeefdeadbee; exit 0; fi\n'
            'done\n'
            'exit 0\n'
        ),
        "psql": "exit 0",
        "uname": "echo Linux",
        "sudo": "exit 0",
        "launchctl": 'printf "  pid = %s\\n" "$TEST_SERVICE_PID"',
        "python-stub": 'if [ "$1" = -m ]; then exit 0; fi\nexec "$TEST_PYTHON" "$@"',
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    resolver = app_scripts / "resolve-venv-python.sh"
    resolver.write_text('#!/bin/sh\nprintf "%s\\n" "$TEST_PYTHON_WRAPPER"\n')
    resolver.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
        "ENGRAM_APP_DIR": str(tmp_path), "ENGRAM_URL": url,
        "TEST_PYTHON": sys.executable, "TEST_PYTHON_WRAPPER": str(bin_dir / "python-stub"),
    }
    # The deploy script sends SIGTERM to this isolated process reported by
    # the launchctl stub. The test only reaps that process.
    with subprocess.Popen(["sleep", "30"]) as service:
        reaper = threading.Thread(target=service.wait, daemon=True)
        reaper.start()
        try:
            result = subprocess.run(
                ["bash", str(app_scripts / script), *arguments],
                env={**env, "TEST_SERVICE_PID": str(service.pid)},
                capture_output=True, text=True, timeout=20, check=True,
            )
        finally:
            if service.poll() is None:
                service.terminate()
            reaper.join(timeout=5)
    assert requests == ["/health", "/health"]
    assert '"status":"degraded"' in result.stdout
    assert "still unhealthy" not in result.stdout


def test_restart_sh_exits_nonzero_on_health_timeout(tmp_path, health_endpoint):
    url, replies, _requests = health_endpoint
    replies.extend([(503, {"status": "down"})])
    app_scripts = tmp_path / "scripts"
    app_scripts.mkdir()
    for name in ("restart.sh", "health_usable.py"):
        shutil.copy(SCRIPTS / name, app_scripts / name)
    git_log = tmp_path / "git.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "git": (
            f'printf "%s\\n" "$*" >> "{git_log}"\n'
            'for a in "$@"; do\n'
            '  if [ "$a" = rev-parse ]; then echo deadbeefdeadbeefdeadbeefdeadbeefdeadbee; exit 0; fi\n'
            'done\n'
            'exit 0\n'
        ),
        "uname": "echo Linux",
        "sudo": "exit 0",
        "systemctl": "exit 0",
        "python-stub": (
            'for a in "$@"; do\n'
            '  if [ "$a" = --preflight ] || [ "$a" = --wait-xact ]; then exit 0; fi\n'
            'done\n'
            'exec "$TEST_PYTHON" "$@"\n'
        ),
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    resolver = app_scripts / "resolve-venv-python.sh"
    resolver.write_text('#!/bin/sh\nprintf "%s\\n" "$TEST_PYTHON_WRAPPER"\n')
    resolver.chmod(0o755)
    result = subprocess.run(
        ["bash", str(app_scripts / "restart.sh")],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "ENGRAM_URL": url,
            "ENGRAM_HEALTH_TIMEOUT": "2",
            "TEST_PYTHON": sys.executable,
            "TEST_PYTHON_WRAPPER": str(bin_dir / "python-stub"),
        },
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Health check failed after 2s" in result.stdout
    assert "WARNING" not in result.stdout


def test_restart_sh_rejects_old_process_sha(tmp_path, health_endpoint):
    url, replies, _requests = health_endpoint
    replies.append((200, {**DEGRADED, "sha": "oldproc"}))
    app_scripts = tmp_path / "scripts"
    app_scripts.mkdir()
    for name in ("restart.sh", "health_usable.py"):
        shutil.copy(SCRIPTS / name, app_scripts / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "git": (
            'for a in "$@"; do\n'
            '  if [ "$a" = rev-parse ]; then echo deadbeefdeadbeefdeadbeefdeadbeefdeadbee; exit 0; fi\n'
            'done\n'
            'exit 0\n'
        ),
        "uname": "echo Linux",
        "sudo": "exit 0",
        "systemctl": "exit 0",
        "python-stub": (
            'for a in "$@"; do\n'
            '  if [ "$a" = --preflight ] || [ "$a" = --wait-xact ]; then exit 0; fi\n'
            'done\n'
            'exec "$TEST_PYTHON" "$@"\n'
        ),
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    resolver = app_scripts / "resolve-venv-python.sh"
    resolver.write_text('#!/bin/sh\nprintf "%s\\n" "$TEST_PYTHON_WRAPPER"\n')
    resolver.chmod(0o755)
    result = subprocess.run(
        ["bash", str(app_scripts / "restart.sh")],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "ENGRAM_URL": url,
            "ENGRAM_HEALTH_TIMEOUT": "2",
            "TEST_PYTHON": sys.executable,
            "TEST_PYTHON_WRAPPER": str(bin_dir / "python-stub"),
        },
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "deadbee" in result.stdout
    assert "oldproc" in result.stdout


def test_restart_sh_polls_until_new_tree_sha(tmp_path, health_endpoint):
    url, replies, requests = health_endpoint
    replies.extend([
        (200, {**DEGRADED, "sha": "oldproc"}),
        (200, {**DEGRADED, "sha": "deadbee"}),
    ])
    app_scripts = tmp_path / "scripts"
    app_scripts.mkdir()
    for name in ("restart.sh", "health_usable.py"):
        shutil.copy(SCRIPTS / name, app_scripts / name)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "git": (
            'for a in "$@"; do\n'
            '  if [ "$a" = rev-parse ]; then echo deadbeefdeadbeefdeadbeefdeadbeefdeadbee; exit 0; fi\n'
            'done\n'
            'exit 0\n'
        ),
        "uname": "echo Linux",
        "sudo": "exit 0",
        "systemctl": "exit 0",
        "python-stub": (
            'for a in "$@"; do\n'
            '  if [ "$a" = --preflight ] || [ "$a" = --wait-xact ]; then exit 0; fi\n'
            'done\n'
            'exec "$TEST_PYTHON" "$@"\n'
        ),
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
    resolver = app_scripts / "resolve-venv-python.sh"
    resolver.write_text('#!/bin/sh\nprintf "%s\\n" "$TEST_PYTHON_WRAPPER"\n')
    resolver.chmod(0o755)
    result = subprocess.run(
        ["bash", str(app_scripts / "restart.sh")],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "ENGRAM_URL": url,
            "ENGRAM_HEALTH_TIMEOUT": "5",
            "TEST_PYTHON": sys.executable,
            "TEST_PYTHON_WRAPPER": str(bin_dir / "python-stub"),
        },
        capture_output=True, text=True, timeout=20, check=True,
    )
    assert requests == ["/health", "/health"]
    assert '"sha":"deadbee"' in result.stdout
    assert result.returncode == 0


def test_host_doctor_keeps_degraded_diagnostics(health_endpoint):
    url, replies, requests = health_endpoint
    replies.append((200, DEGRADED))
    result = subprocess.run(
        ["bash", str(SCRIPTS / "doctor.sh"), "check", "engram_health"],
        env={**os.environ, "ENGRAM_URL": url}, capture_output=True, text=True, timeout=10, check=True,
    )
    health = json.loads(result.stdout)
    assert requests == ["/health"]
    assert health["status"] == "ok"
    assert "status:degraded" in health["detail"]


@pytest.mark.parametrize("code,payload,usable", HEALTH_CASES)
def test_shell_health_probe_exit_code(health_endpoint, code, payload, usable):
    url, replies, requests = health_endpoint
    replies.append((code, payload))
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "health_usable.py"), url + "/health"],
        capture_output=True, text=True, timeout=10,
    )
    assert requests == ["/health"]
    assert result.returncode == (0 if usable else 1)


def test_shell_health_probe_requires_direct_http_200(health_endpoint):
    url, replies, requests = health_endpoint
    replies.extend([(302, DEGRADED), (200, DEGRADED)])
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "health_usable.py"), url + "/health"],
        capture_output=True, text=True, timeout=10,
    )
    assert requests == ["/health"]
    assert result.returncode == 1
    assert result.stdout.strip() == "HTTP 302"


@pytest.mark.parametrize("payload,exit_code", [(DEGRADED, 0), (EMBEDDINGS_DOWN, 1)])
def test_container_healthcheck_uses_shared_probe(health_endpoint, payload, exit_code):
    url, replies, requests = health_endpoint
    replies.append((200, payload))
    dockerfile = (SCRIPTS.parent / "Dockerfile").read_text()
    healthcheck = dockerfile.split("HEALTHCHECK ", 1)[1].splitlines()[1].strip()
    python, script, endpoint = json.loads(healthcheck.removeprefix("CMD "))
    assert (python, script, endpoint) == (
        "python", "/app/scripts/health_usable.py", "http://127.0.0.1:8920/health",
    )
    assert f"COPY scripts/health_usable.py {script}" in dockerfile
    assert "!scripts/health_usable.py" in (SCRIPTS.parent / ".dockerignore").read_text().splitlines()
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / Path(script).name), url + "/health"],
        capture_output=True, text=True, timeout=10,
    )
    assert requests == ["/health"]
    assert result.returncode == exit_code
