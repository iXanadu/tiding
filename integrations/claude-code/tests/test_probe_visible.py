"""PROBE-VISIBLE-1: the watcher records what probe() returned; status reports it.

A status line reports only what was measured, by whom, and when. It never
infers a liveness verdict.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from engram_mcp import inbox_wait as iw
from engram_mcp import server as srv
from engram_mcp.identity import ABSENT, UNKNOWN, Same


def _write_sidecar(path, result, at="2026-12-29T13:40:00Z", pid=4242):
    payload = {"result": result, "at": at, "pid": pid}
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def test_each_probe_result_lands_in_the_sidecar(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    cases = [
        (None, "not armed"),
        (Same(ppid=1, token="Wed Dec 29 13:00:00 2026"), "Same"),
        (ABSENT, "Absent"),
        (UNKNOWN, "Unknown"),
    ]
    for result, label in cases:
        if result is None:
            iw._note_probe(None)
        else:
            monkeypatch.setattr(iw, "probe", lambda pid, stored=None, r=result: r)
            iw._note_probe((1234, "Wed Dec 29 13:00:00 2026"))
        data = json.loads((tmp_path / "seat.fifo.probe").read_text())
        assert data["result"] == label
        assert data["pid"] == os.getpid()
        assert data["at"].endswith("Z")
        datetime.fromisoformat(data["at"].replace("Z", "+00:00"))


def test_failed_probe_write_logs_once_per_failure_state(tmp_path, monkeypatch, capsys):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    denied = OSError(1, "Operation not permitted")
    denied.errno = 1
    other = OSError(13, "Permission denied")
    other.errno = 13

    def boom_replace(src, dst, first=denied):
        raise first

    monkeypatch.setattr(iw.os, "replace", boom_replace)
    iw._write_probe_sidecar("Same")
    iw._write_probe_sidecar("Same")
    err = capsys.readouterr().err
    assert err.count("cannot save probe") == 1
    assert "Operation not permitted" in err

    monkeypatch.setattr(
        iw.os, "replace", lambda src, dst: (_ for _ in ()).throw(other),
    )
    iw._write_probe_sidecar("Same")
    iw._write_probe_sidecar("Absent")
    err = capsys.readouterr().err
    assert err.count("cannot save probe") == 1
    assert "Permission denied" in err


def test_session_gone_still_uses_process_is_gone(monkeypatch):
    monkeypatch.setattr(iw, "_note_probe", lambda watched: None)
    monkeypatch.setattr(iw, "process_is_gone", lambda pid, start: (pid, start) == (7, "s"))
    assert iw._session_gone((7, "s")) is True
    assert iw._session_gone((8, "s")) is False
    assert iw._session_gone(None) is False


def test_probe_status_line_reports_measurement_not_verdict(tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    now = datetime(2026, 12, 29, 13, 40, 5, tzinfo=timezone.utc)
    _write_sidecar(fifo + ".probe", "Unknown")
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert line == (
        "  watcher probe: Unknown at 2026-12-29T13:40:00Z (5s ago) "
        "— measured by watcher pid 4242"
        " — this watcher cannot observe this session's exit"
    )
    _write_sidecar(fifo + ".probe", "Same")
    assert "liveness" not in iw.watcher_probe_status_line(fifo, now=now).lower()
    assert "alive" not in iw.watcher_probe_status_line(fifo, now=now).lower()
    assert "dead" not in iw.watcher_probe_status_line(fifo, now=now).lower()


@pytest.mark.asyncio
async def test_memory_status_probe_line_all_five_states(monkeypatch, tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={"status": "ok"}))
    monkeypatch.setattr(srv._client, "watch_status", AsyncMock(
        return_value={"state": "covered", "last_beat": "now"}))
    monkeypatch.setattr(srv, "compute_identity", lambda _: ("demo@host", ["demo"]))
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=None))
    monkeypatch.setattr(iw, "count_fifo_readers", lambda _: 1)
    now = datetime(2026, 12, 29, 13, 41, 0, tzinfo=timezone.utc)

    real = iw.watcher_probe_status_line

    def frozen(path, *, now=now):
        return real(path, now=now)

    monkeypatch.setattr(iw, "watcher_probe_status_line", frozen)
    monkeypatch.setattr(srv, "_WATCHER_SUP", {
        "fifo": fifo, "log": str(tmp_path / "seat.log"), "started": True,
    })

    status = await srv.memory_status()
    lines = status.splitlines()
    wake_i = next(i for i, line in enumerate(lines) if "wake stream:" in line)
    assert lines[wake_i + 1] == "  watcher probe: not reported"

    for result in ("Same", "Absent", "Unknown", "not armed"):
        _write_sidecar(fifo + ".probe", result)
        status = await srv.memory_status()
        lines = status.splitlines()
        wake_i = next(i for i, line in enumerate(lines) if "wake stream:" in line)
        probe_line = lines[wake_i + 1]
        assert probe_line.startswith(f"  watcher probe: {result} at 2026-12-29T13:40:00Z")
        assert "measured by watcher pid 4242" in probe_line
        if result == "Unknown":
            assert "this watcher cannot observe this session's exit" in probe_line


def test_unreadable_and_malformed_sidecar(tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    path = fifo + ".probe"
    path_obj = tmp_path / "seat.fifo.probe"
    path_obj.write_text("not-json")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    _write_sidecar(path, "Alive")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    _write_sidecar(path, "Same", pid="not-an-int")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    assert iw.watcher_probe_status_line(None) == "  watcher probe: not reported"


def test_probe_age_matches_age_line_bands_past_a_minute():
    assert iw.format_probe_age(5) == "5s ago"
    assert iw.format_probe_age(90) == "1m ago"
    assert iw.format_probe_age(3600) == "1.0h ago"
    assert iw.format_probe_age(48 * 3600) == "2d ago"
