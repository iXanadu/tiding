"""Exercise bridge startup under a project CWD in a fresh process."""

import json
import os
import subprocess
import sys
from pathlib import Path

from mcp.types import LATEST_PROTOCOL_VERSION


# The bridge must be imported after installing the filesystem probes.
_BRIDGE_SCRIPT = """
import os
import sys

cwd = os.getcwd()
dotenv = os.path.join(cwd, '.env')
deny = sys.argv[1] == 'denied'
accesses = []


def check_path(operation, path):
    if not isinstance(path, int) and os.path.abspath(os.fsdecode(path)) == dotenv:
        accesses.append(operation)
        if deny:
            raise PermissionError(f'project .env denied: {operation}')


def guard_stat(stat):
    def checked(path, *args, **kwargs):
        check_path(stat.__name__, path)
        return stat(path, *args, **kwargs)
    return checked


def audit(event, args):
    if event == 'open':
        check_path(event, args[0])
    if event == 'os.chdir':
        raise AssertionError('bridge changed the launch CWD')


os.stat = guard_stat(os.stat)
os.lstat = guard_stat(os.lstat)
sys.addaudithook(audit)

from mcp.server.fastmcp.server import Settings as FastMCPSettings

original_config = FastMCPSettings.model_config.copy()

from engram_mcp import server


async def no_background_beat():
    pass


server._background_beat = no_background_beat  # keep startup offline
server.main()

assert not accesses, f'project .env accessed: {accesses}'
assert os.getcwd() == server.identity_anchor_dir() == cwd
assert server.settings.memory_api_token == sys.argv[2]
assert not server.mcp.settings.debug
assert server.mcp.settings.port == 8000
assert type(server.mcp.settings) is FastMCPSettings, 'FastMCP changed its settings class'
assert FastMCPSettings.model_config == original_config, 'FastMCP settings override leaked'
"""


def _initialize_bridge(tmp_path, access, *, identity=None):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text(
        "FASTMCP_DEBUG=true\nFASTMCP_PORT=9123\nMEMORY_API_TOKEN=project-token\n"
    )

    home = tmp_path / "home"
    store = home / ".config" / "engram"
    (store / "identities").mkdir(parents=True)
    (store / "identity").write_text("memory_api_token=legacy-token\n")
    env = {
        "HOME": str(home),
        "PATH": os.defpath,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    token = "legacy-token"
    if identity is not None:
        env["ENGRAM_IDENTITY"] = identity
        (store / "identities" / identity).write_text("memory_api_token=selected-token\n")
        token = "selected-token"

    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "bridge-test", "version": "1"},
        },
    }
    proc = subprocess.run(
        [sys.executable, "-c", _BRIDGE_SCRIPT, access, token],
        cwd=project,
        env=env,
        input=json.dumps(request) + "\n",
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    response = json.loads(proc.stdout)
    assert response["id"] == request["id"]
    assert response["result"]["serverInfo"]["name"] == "claude-memory"
    assert response["result"]["protocolVersion"] == LATEST_PROTOCOL_VERSION


def test_bridge_initializes_with_denied_project_envfile(tmp_path):
    _initialize_bridge(tmp_path, "denied")


def test_bridge_ignores_readable_project_envfile(tmp_path):
    _initialize_bridge(tmp_path, "readable", identity="named")
