"""PROBE-VISIBLE: record the decision's probe; status reports it without a verdict."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from engram_mcp import identity
from engram_mcp import inbox_wait as iw
from engram_mcp import server as srv
from engram_mcp.identity import ABSENT, UNKNOWN, Same

_REPO = Path(__file__).resolve().parents[3]
_BLOB = "5fba628:integrations/claude-code/src/engram_mcp/identity.py"
_TOKEN = "Wed Dec 29 13:00:00 2026"
_STABLE = "  1 Wed Dec 29 13:00:00 2026\n"


def _write_sidecar(path, result, at="2026-12-29T13:40:00Z", pid=4242):
    payload = {"result": result, "at": at, "pid": pid}
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def _ps(returncode, stdout, stderr=""):
    class R:
        pass
    r = R()
    r.returncode = returncode
    r.stdout = stdout
    r.stderr = stderr
    return r


def _ps_run(stable, legacy=None):
    def fake(cmd, **kw):
        spec = ""
        if "-o" in cmd:
            spec = cmd[cmd.index("-o") + 1]
        if spec.startswith("lstart=") and not spec.startswith("ppid"):
            return legacy if legacy is not None else stable
        return stable
    return fake


def _load_blob_identity():
    src = subprocess.check_output(["git", "show", _BLOB], cwd=_REPO)
    mod = types.ModuleType("identity_5fba628")
    sys.modules["identity_5fba628"] = mod
    exec(compile(src, "identity_5fba628.py", "exec"), mod.__dict__)
    return mod


def _trace(identity_mod, monkeypatch, runner):
    calls = []

    def traced(cmd, **kw):
        calls.append(list(cmd))
        return runner(cmd, **kw)

    monkeypatch.setattr(identity_mod.subprocess, "run", traced)
    return calls


def test_each_probe_result_lands_in_the_sidecar(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    iw._persist_decision_probe(None)
    assert json.loads((tmp_path / "seat.fifo.probe").read_text())["result"] == "not armed"

    cases = [
        (Same(ppid=1, token=_TOKEN), "Same"),
        (ABSENT, "Absent"),
        (UNKNOWN, "Unknown"),
    ]
    for result, label in cases:
        monkeypatch.setattr(identity, "LAST_PROBE", result)
        iw._persist_decision_probe((1234, _TOKEN))
        data = json.loads((tmp_path / "seat.fifo.probe").read_text())
        assert data["result"] == label
        assert data["pid"] == os.getpid()
        assert data["at"].endswith("Z")


def test_death_check_sidecar_uses_one_ps(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    calls = []

    def traced(cmd, **kw):
        calls.append(list(cmd))
        return _ps(0, _STABLE, "")

    monkeypatch.setattr(identity.subprocess, "run", traced)
    gone = identity.process_is_gone(1234, _TOKEN)
    iw._persist_decision_probe((1234, _TOKEN))
    assert gone is False
    assert len(calls) == 1
    assert json.loads((tmp_path / "seat.fifo.probe").read_text())["result"] == "Same"


def test_persist_does_not_call_probe(monkeypatch, tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(identity, "LAST_PROBE", UNKNOWN)

    def boom(*a, **k):
        raise AssertionError("persist must not probe")

    monkeypatch.setattr(identity, "probe", boom)
    monkeypatch.setattr(iw, "process_is_gone", boom)
    iw._persist_decision_probe((1234, _TOKEN))
    assert json.loads((tmp_path / "seat.fifo.probe").read_text())["result"] == "Unknown"


def test_ps_traces_match_5fba628_blob(monkeypatch):
    blob = _load_blob_identity()
    stored = "Wed Aug 13 10:52:42 2026"
    scripts = [
        _ps_run(_ps(0, _STABLE, "")),
        _ps_run(_ps(1, "", "")),
        _ps_run(_ps(1, "", "ps: operation not permitted\n")),
        _ps_run(
            _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, "Wed Aug 13 10:52:42 2026\n", ""),
        ),
        _ps_run(
            _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, "Fri Aug 15 05:00:00 2026\n", ""),
        ),
    ]
    for runner in scripts:
        here = _trace(identity, monkeypatch, runner)
        gone_now = identity.process_is_gone(1234, stored)
        there = _trace(blob, monkeypatch, runner)
        gone_then = blob.process_is_gone(1234, stored)
        assert here == there
        assert gone_now is gone_then
        assert any(cmd[0] == "ps" for cmd in here)


def test_farewell_window_ps_count_matches_5fba628(monkeypatch):
    blob = _load_blob_identity()
    clock = {"t": 0.0}
    sleeps = []

    def monotonic():
        return clock["t"]

    def sleep(s):
        sleeps.append(s)
        clock["t"] += s

    monkeypatch.setattr(iw.time, "monotonic", monotonic)
    monkeypatch.setattr(iw.time, "sleep", sleep)
    monkeypatch.setattr(iw, "_WATCHED", (1234, _TOKEN))
    monkeypatch.setattr(iw, "_WATCHED_READER_IDENTITY", "proj-claude-2")
    monkeypatch.setattr(iw, "_WATCHED_PROJECT_DIR", "/tmp/proj")
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")

    runner = _ps_run(_ps(0, _STABLE, ""))
    here = _trace(identity, monkeypatch, runner)
    assert iw._farewell_after_signal(window=8.0, poll=0.5) is False
    current_calls = list(here)
    current_sleeps = list(sleeps)

    clock["t"] = 0.0
    blob_calls = []

    def blob_traced(cmd, **kw):
        blob_calls.append(list(cmd))
        return runner(cmd, **kw)

    monkeypatch.setattr(blob.subprocess, "run", blob_traced)
    deadline = 8.0
    gone_seen = 0
    blob_sleeps = []
    blob_outcome = True
    while True:
        gone = blob.process_is_gone(1234, _TOKEN)
        gone_seen = gone_seen + 1 if gone else 0
        if gone_seen >= 2:
            break
        if clock["t"] >= deadline:
            blob_outcome = False
            break
        blob_sleeps.append(0.5)
        clock["t"] += 0.5

    assert blob_outcome is False
    assert current_calls == blob_calls
    assert current_sleeps == blob_sleeps


def test_failed_probe_write_logs_once_and_never_raises(tmp_path, monkeypatch, capsys):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    denied = OSError(1, "Operation not permitted")
    denied.errno = 1
    monkeypatch.setattr(iw.os, "replace", lambda *a, **k: (_ for _ in ()).throw(denied))
    iw._write_probe_sidecar("Same")
    iw._write_probe_sidecar("Same")
    err = capsys.readouterr().err
    assert err.count("cannot save probe") == 1

    def boom_print(*a, **k):
        raise RuntimeError("log failed")

    monkeypatch.setattr(iw.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError(13, "Permission denied")))
    monkeypatch.setattr("builtins.print", boom_print)
    iw._write_probe_sidecar("Absent")  # must not raise

    monkeypatch.setattr(iw.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(ValueError("serialize")))
    iw._write_probe_sidecar("Unknown")  # must not raise


def test_probe_write_has_no_fsync():
    import inspect
    src = inspect.getsource(iw._write_probe_sidecar)
    assert "fsync" not in src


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
    text = iw.watcher_probe_status_line(fifo, now=now).lower()
    assert "liveness" not in text and "alive" not in text and "dead" not in text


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
    monkeypatch.setattr(iw, "watcher_probe_status_line", lambda path, **k: real(path, now=now))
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
        if result == "Unknown":
            assert "this watcher cannot observe this session's exit" in probe_line


def test_renderer_never_raises(tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    path = tmp_path / "seat.fifo.probe"
    path.write_bytes(b"\xff\xfe not utf-8")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    path.write_text("[" * 2000 + "]" * 2000)
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    path.write_bytes(b"x" * (iw._PROBE_SIDECAR_MAX + 1))
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    _write_sidecar(str(path), "Same")
    assert iw.watcher_probe_status_line(None) == "  watcher probe: not reported"


def test_future_and_stale_wording(tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    now = datetime(2026, 12, 29, 13, 40, 0, tzinfo=timezone.utc)
    _write_sidecar(fifo + ".probe", "Same", at="2026-12-29T13:41:00Z")
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert "in the future (clock skew?)" in line
    assert "0s ago" not in line

    stale_at = (now - timedelta(seconds=iw.PROBE_STALE_AFTER_SECONDS + 1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    _write_sidecar(fifo + ".probe", "Unknown", at=stale_at)
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert line.startswith("  watcher probe: STALE: Unknown")
    assert "could not observe this session's exit as of " in line
    assert "cannot observe" not in line


def test_probe_age_matches_age_line_bands_past_a_minute():
    assert iw.format_probe_age(5) == "5s ago"
    assert iw.format_probe_age(-3) == "in the future (clock skew?)"
    assert iw.format_probe_age(90) == "1m ago"
    assert iw.format_probe_age(3600) == "1.0h ago"
    assert iw.format_probe_age(48 * 3600) == "2d ago"


def test_recent_probe_does_not_block_fifo_cleanup(tmp_path, monkeypatch):
    import time as time_mod
    fifo = tmp_path / "stale.fifo"
    log = tmp_path / "stale.log"
    os.mkfifo(fifo)
    log.touch()
    old = time_mod.time() - 8 * 86400
    os.utime(fifo, (old, old))
    os.utime(log, (old, old))
    probe = tmp_path / "stale.fifo.probe"
    probe.write_text("{}")
    monkeypatch.setattr(iw, "_wake_process_snapshot", lambda: ("pytest\n", set()))
    iw.sweep_wake_files(str(tmp_path / "own.fifo"))
    assert not fifo.exists() and not log.exists() and not probe.exists()

