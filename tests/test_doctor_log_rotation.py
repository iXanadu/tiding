"""doctor.sh log_rotation checks the LOG-ROTATE-1 agent, not the retired newsyslog conf."""

import json
import os
import platform
import subprocess
from pathlib import Path

import pytest

DOCTOR = Path(__file__).resolve().parents[1] / "scripts" / "doctor.sh"

pytestmark = pytest.mark.skipif(platform.system() != "Darwin", reason="macOS-only check")


def _check(tmp_path, **env):
    run = subprocess.run(
        ["bash", str(DOCTOR), "check", "log_rotation"],
        env={**os.environ, "HOME": str(tmp_path), "LOG_DIR": str(tmp_path / "logs"), **env},
        capture_output=True, text=True, check=True,
    )
    return json.loads(run.stdout)


def test_log_rotation_follows_the_agent_and_the_log_sizes(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "engram.log").write_bytes(b"x" * 4096)

    assert _check(tmp_path)["status"] == "crit"  # no agent installed

    agents = tmp_path / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.engram.log-rotate.plist").write_text("")
    assert _check(tmp_path)["status"] == "ok"

    result = _check(tmp_path, LOG_MAX_KB="1")
    assert result["status"] == "crit" and "engram.log=4KB" in result["detail"]
