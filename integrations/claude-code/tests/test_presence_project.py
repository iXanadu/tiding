"""Presence belongs to the session even when its first call targets another project."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from engram_mcp import identity, inbox_wait, server


async def test_cross_project_call_keeps_watcher_on_bridge_project(monkeypatch, tmp_path):
    (tmp_path / ".engram.cfg").write_text("project = visitor\n")
    monkeypatch.setattr(identity, "_STARTUP_CWD", os.getcwd())
    project = server._own_project()
    start = Mock()
    presence = AsyncMock(return_value={})
    monkeypatch.setenv("ENGRAM_BRIDGE_WATCHER", "on")
    monkeypatch.setattr(server, "_ensure_watcher_supervisor", start)
    monkeypatch.setattr(server, "_claim_seat", AsyncMock())
    monkeypatch.setattr(server, "_refresh_watch_state", AsyncMock())
    monkeypatch.setattr(server, "_last_heartbeat", float("-inf"))
    monkeypatch.setattr(server, "_last_activity_beat", float("-inf"))
    monkeypatch.setattr(server._client, "presence_update", presence)

    await server._heartbeat(str(tmp_path))
    beat = presence.await_args.kwargs
    await inbox_wait._beat(server._client, beat["identity"], start.call_args.args[0])
    assert [call.kwargs["project"] for call in presence.await_args_list] == [
        project, project
    ]


def test_presence_uses_config_at_start_even_before_first_beat(tmp_path):
    (tmp_path / ".engram.cfg").write_text("project = origin\n")
    subprocess.run(
        [sys.executable, "-c", """
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from engram_mcp import server

Path(".engram.cfg").write_text("project = changed")
server._claim_seat = AsyncMock()
server._refresh_watch_state = AsyncMock()
server._client.presence_update = AsyncMock(return_value={})
asyncio.run(server._heartbeat(None))
assert server._client.presence_update.await_args.kwargs["project"] == "origin"
"""],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        check=True,
    )
