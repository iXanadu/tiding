"""PROBE-VISIBLE: record the decision's probe; status reports it without a verdict."""
from __future__ import annotations

import asyncio
import errno
import fcntl
import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import time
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


@pytest.fixture(autouse=True)
def legacy_watch_capabilities(monkeypatch):
    monkeypatch.setattr(iw, "_negotiate_watch", AsyncMock(return_value=False))


def _write_sidecar(path, result, at="2026-12-29T13:40:00Z", probed_pid=4242, writer_pid=7):
    if result == "not armed":
        probed_pid = None
    payload = {
        "result": result, "at": at,
        "probed_pid": probed_pid, "writer_pid": writer_pid,
    }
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


def _publish(tmp_path, monkeypatch, fifo_name="seat.fifo"):
    fifo = str(tmp_path / fifo_name)
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    iw._publish_probe_if_changed()
    return tmp_path / f"{fifo_name}.probe"


def test_each_probe_result_lands_in_the_sidecar(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    monkeypatch.setattr(identity, "LAST_PROBE", None)
    monkeypatch.setattr(identity, "LAST_PROBE_PID", None)
    monkeypatch.setattr(identity, "LAST_PROBE_AT", None)
    iw._record_probe(None)
    iw._publish_probe_if_changed()
    assert json.loads((tmp_path / "seat.fifo.probe").read_text())["result"] == "not armed"

    stamp = "2026-12-29T12:34:00Z"
    cases = [
        (Same(ppid=1, token=_TOKEN), "Same"),
        (ABSENT, "Absent"),
        (UNKNOWN, "Unknown"),
    ]
    for result, label in cases:
        monkeypatch.setattr(identity, "LAST_PROBE", result)
        monkeypatch.setattr(identity, "LAST_PROBE_PID", 1234)
        monkeypatch.setattr(identity, "LAST_PROBE_AT", stamp)
        monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
        iw._record_probe((1234, _TOKEN))
        iw._publish_probe_if_changed()
        data = json.loads((tmp_path / "seat.fifo.probe").read_text())
        assert data["result"] == label
        assert data["probed_pid"] == 1234
        assert data["writer_pid"] == os.getpid()
        assert data["at"] == stamp


def test_record_probe_does_no_file_io(monkeypatch, tmp_path):
    src = inspect.getsource(iw._record_probe)
    for banned in ("open(", "os.replace", "os.write", "unlink", "mkdir"):
        assert banned not in src
    monkeypatch.setattr(iw, "_FIFO_PATH", str(tmp_path / "seat.fifo"))
    monkeypatch.setattr(identity, "LAST_PROBE", UNKNOWN)
    monkeypatch.setattr(identity, "LAST_PROBE_PID", 1234)
    monkeypatch.setattr(identity, "LAST_PROBE_AT", "2026-12-29T12:34:00Z")
    monkeypatch.setattr(iw.os, "replace", lambda *a, **k: (_ for _ in ()).throw(AssertionError("I/O")))
    iw._record_probe((9999, _TOKEN))
    assert iw._PROBE_MEASUREMENT[0] == "Unknown"
    assert iw._PROBE_MEASUREMENT[1] == 1234
    assert iw._PROBE_MEASUREMENT[2] == "2026-12-29T12:34:00Z"
    assert not (tmp_path / "seat.fifo.probe").exists()


def test_death_check_sidecar_uses_one_ps(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    calls = []

    def traced(cmd, **kw):
        calls.append(list(cmd))
        return _ps(0, _STABLE, "")

    monkeypatch.setattr(identity.subprocess, "run", traced)
    gone = identity.process_is_gone(1234, _TOKEN)
    iw._record_probe((1234, _TOKEN))
    iw._publish_probe_if_changed()
    assert gone is False
    assert len(calls) == 1
    data = json.loads((tmp_path / "seat.fifo.probe").read_text())
    assert data["result"] == "Same"
    assert data["probed_pid"] == 1234
    assert data["writer_pid"] == os.getpid()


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


def test_slow_replace_does_not_change_farewell_traces(monkeypatch):
    blob = _load_blob_identity()
    clock = {"t": 0.0}
    real_replace = os.replace

    def monotonic():
        return clock["t"]

    def sleep(s):
        clock["t"] += s

    def slow_replace(*a, **k):
        clock["t"] += 0.6
        return real_replace(*a, **k)

    monkeypatch.setattr(iw.time, "monotonic", monotonic)
    monkeypatch.setattr(iw.time, "sleep", sleep)
    monkeypatch.setattr(iw.os, "replace", slow_replace)
    monkeypatch.setattr(iw, "_WATCHED", (1234, _TOKEN))
    monkeypatch.setattr(iw, "_WATCHED_READER_IDENTITY", "proj-claude-2")
    monkeypatch.setattr(iw, "_WATCHED_PROJECT_DIR", "/tmp/proj")
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    runner = _ps_run(_ps(0, _STABLE, ""))
    here = _trace(identity, monkeypatch, runner)
    assert iw._farewell_after_signal(window=8.0, poll=0.5) is False
    current = (list(here), clock["t"])

    clock["t"] = 0.0
    blob_calls = []

    def blob_traced(cmd, **kw):
        blob_calls.append(list(cmd))
        return runner(cmd, **kw)

    monkeypatch.setattr(blob.subprocess, "run", blob_traced)
    deadline = 8.0
    gone_seen = 0
    while True:
        gone = blob.process_is_gone(1234, _TOKEN)
        gone_seen = gone_seen + 1 if gone else 0
        if gone_seen >= 2:
            break
        if clock["t"] >= deadline:
            blob_ok = False
            break
        clock["t"] += 0.5
    else:
        blob_ok = True
    assert blob_ok is False
    assert current[0] == blob_calls
    assert current[1] == clock["t"]


@pytest.mark.asyncio
async def test_slow_replace_does_not_change_orphan_farewell(monkeypatch):
    clock = {"t": 0.0}

    def monotonic():
        return clock["t"]

    async def asleep(s):
        clock["t"] += s

    real_replace = os.replace

    def slow_replace(*a, **k):
        clock["t"] += 0.6
        return real_replace(*a, **k)

    monkeypatch.setattr(iw.time, "monotonic", monotonic)
    monkeypatch.setattr(iw.asyncio, "sleep", asleep)
    monkeypatch.setattr(iw.os, "replace", slow_replace)
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    runner = _ps_run(_ps(0, _STABLE, ""))
    here = _trace(identity, monkeypatch, runner)

    class Client:
        farewells = []

        async def presence_farewell(self, **kw):
            self.farewells.append(kw)

    c = Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, _TOKEN), "proj-claude-2@host", "/tmp/proj",
        window=8.0, poll=0.5)
    assert ok is False and c.farewells == []
    slow_calls = list(here)
    slow_t = clock["t"]

    clock["t"] = 0.0
    here.clear()
    monkeypatch.setattr(iw.os, "replace", real_replace)
    ok = await iw._observe_exit_then_farewell(
        c, (1234, _TOKEN), "proj-claude-2@host", "/tmp/proj",
        window=8.0, poll=0.5)
    assert ok is False
    assert list(here) == slow_calls
    assert clock["t"] == slow_t


def test_failed_probe_write_is_silent_and_retries(tmp_path, monkeypatch, capsys):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    meas = ("Same", 1234, "2026-12-29T13:40:00Z", os.getpid())
    denied = OSError(1, "Operation not permitted")
    denied.errno = 1
    n = {"n": 0}

    def boom(*a, **k):
        n["n"] += 1
        raise denied

    monkeypatch.setattr(iw.os, "replace", boom)
    assert iw._write_probe_sidecar(meas) is False
    assert iw._write_probe_sidecar(meas) is False
    assert n["n"] == 2
    assert capsys.readouterr().err == ""
    for fn in (
        iw._write_probe_sidecar, iw._publish_probe_if_changed,
        iw._probe_publisher_loop, iw._ensure_probe_publisher,
        iw._flush_probe_publisher,
    ):
        src = inspect.getsource(fn)
        assert "print(" not in src and "stderr" not in src

    monkeypatch.setattr(iw.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(ValueError("serialize")))
    iw._write_probe_sidecar(("Unknown", 1, "2026-12-29T13:40:00Z", 1))
    assert capsys.readouterr().err == ""
    src = inspect.getsource(iw._probe_publisher_loop)
    except_at = src.find("except BaseException")
    close_at = src.find("_close_probe_dirfd()")
    assert 0 < close_at < except_at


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
        "  watcher probe: Unknown of pid 4242 at 2026-12-29T13:40:00Z (5s ago) "
        "— written by watcher pid 7"
    )
    _write_sidecar(fifo + ".probe", "Same")
    text = iw.watcher_probe_status_line(fifo, now=now).lower()
    assert "liveness" not in text and "alive" not in text and "dead" not in text
    _write_sidecar(fifo + ".probe", "identified")
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert line == (
        "  watcher probe: identified pid 4242 from its .proc record "
        "at 2026-12-29T13:40:00Z (5s ago; not probed) — written by watcher pid 7"
    )
    assert "not armed" not in line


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
    frozen = now
    monkeypatch.setattr(
        iw, "watcher_probe_status_line",
        lambda path, now=None, **k: real(path, now=frozen),
    )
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
        if result == "not armed":
            assert probe_line.startswith(
                "  watcher probe: not armed (no process identified) at 2026-12-29T13:40:00Z"
            )
        else:
            assert probe_line.startswith(
                f"  watcher probe: {result} of pid 4242 at 2026-12-29T13:40:00Z"
            )
        assert "cannot observe" not in probe_line
        assert "written by watcher pid 7" in probe_line


@pytest.mark.asyncio
async def test_memory_status_probe_line_on_standby_and_unreachable(monkeypatch, tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    _write_sidecar(fifo + ".probe", "Unknown")
    monkeypatch.setattr(srv, "_WATCHER_SUP", {
        "fifo": fifo, "log": str(tmp_path / "seat.log"), "started": True,
    })
    frozen = datetime(2026, 12, 29, 13, 40, 5, tzinfo=timezone.utc)
    real = iw.watcher_probe_status_line
    monkeypatch.setattr(
        iw, "watcher_probe_status_line",
        lambda path, now=None, **k: real(path, now=frozen),
    )
    expected = (
        "  watcher probe: Unknown of pid 4242 at 2026-12-29T13:40:00Z (5s ago) "
        "— written by watcher pid 7"
    )
    stamp = "2026-01-01T00:00:00Z"
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={
        "standby": True, "data_as_of": stamp, "status": "ok",
    }))
    monkeypatch.setattr(srv._client, "whoami", AsyncMock(return_value={
        "standby": True, "data_as_of": stamp, "name": "reader",
    }))
    standby = await srv.memory_status()
    assert expected in standby.splitlines()
    assert "Read from standby" in standby

    monkeypatch.setattr(
        srv._client, "health",
        AsyncMock(side_effect=Exception("Connection refused")),
    )
    unreachable = await srv.memory_status()
    assert "unreachable" in unreachable
    assert expected in unreachable.splitlines()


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
    _write_sidecar(fifo + ".probe", "Unknown", at="2026-12-29T13:41:00Z")
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert "in the future (clock skew?)" in line
    assert "0s ago" not in line
    assert "cannot observe" not in line
    assert "could not observe" not in line

    stale_at = (now - timedelta(seconds=iw.PROBE_STALE_AFTER_SECONDS + 1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    _write_sidecar(fifo + ".probe", "Unknown", at=stale_at)
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert line.startswith("  watcher probe: STALE: Unknown of pid 4242")
    assert "cannot observe" not in line
    assert "could not observe" not in line


def test_identified_status_line_keeps_age_stale_and_future(tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    now = datetime(2026, 12, 29, 13, 40, 5, tzinfo=timezone.utc)
    _write_sidecar(fifo + ".probe", "identified")
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert line == (
        "  watcher probe: identified pid 4242 from its .proc record "
        "at 2026-12-29T13:40:00Z (5s ago; not probed) — written by watcher pid 7"
    )
    assert "liveness" not in line.lower()

    _write_sidecar(fifo + ".probe", "identified", at="2026-12-29T13:41:00Z")
    future = iw.watcher_probe_status_line(fifo, now=now)
    assert "in the future (clock skew?); not probed" in future
    assert "0s ago" not in future
    assert not future.startswith("  watcher probe: STALE:")

    stale_at = (now - timedelta(seconds=iw.PROBE_STALE_AFTER_SECONDS + 1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    _write_sidecar(fifo + ".probe", "identified", at=stale_at)
    stale = iw.watcher_probe_status_line(fifo, now=now)
    assert stale.startswith(
        "  watcher probe: STALE: identified pid 4242 from its .proc record"
    )
    assert "; not probed" in stale
    assert "in the future (clock skew?)" not in stale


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


def test_strict_parse_rejects_non_iso_z_and_bad_pid(tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    _write_sidecar(fifo + ".probe", "Same", at="2026-12-29T13:40:00+00:00")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    _write_sidecar(fifo + ".probe", "Same", probed_pid=0)
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    _write_sidecar(fifo + ".probe", "Same", writer_pid=-3)
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    _write_sidecar(fifo + ".probe", "Same", at="2026-02-30T13:40:00Z")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    _write_sidecar(fifo + ".probe", "not armed", probed_pid=1)
    # helper forces probed_pid None for not armed; write raw
    path = fifo + ".probe"
    Path(path).write_text(json.dumps({
        "result": "not armed", "probed_pid": 1,
        "at": "2026-12-29T13:40:00Z", "writer_pid": 7,
    }))
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"


def test_strict_json_rejects_nan_infinity_and_extra_keys(tmp_path):
    fifo = str(tmp_path / "seat.fifo")
    path = fifo + ".probe"
    four = (
        '{"result":"Same","probed_pid":4242,'
        '"at":"2026-12-29T13:40:00Z","writer_pid":7}'
    )
    Path(path).write_text(four.replace('"Same"', "NaN"))
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    Path(path).write_text(four.replace('"Same"', "Infinity"))
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    Path(path).write_text(four.replace('"Same"', "-Infinity"))
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    extra = json.loads(four)
    extra["extra"] = 1
    Path(path).write_text(json.dumps(extra))
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    missing = json.loads(four)
    del missing["writer_pid"]
    Path(path).write_text(json.dumps(missing))
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    Path(path).write_text("[]")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"


def test_renderer_rejects_fifo_device_and_symlink_sidecar(tmp_path, monkeypatch):
    import stat as statmod
    fifo = str(tmp_path / "seat.fifo")
    path = tmp_path / "seat.fifo.probe"
    os.mkfifo(path)
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    path.unlink()
    path.symlink_to("missing-target")
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"
    path.unlink()
    _write_sidecar(str(path), "Same")

    class Chr:
        st_mode = statmod.S_IFCHR | 0o666

    monkeypatch.setattr(iw.os, "fstat", lambda fd: Chr())
    assert iw.watcher_probe_status_line(fifo) == "  watcher probe: unreadable"


def test_symlinked_wake_dir_does_not_write(tmp_path, monkeypatch, capsys):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setattr(iw, "_FIFO_PATH", str(link / "seat.fifo"))
    iw._write_probe_sidecar(("Same", 4242, "2026-12-29T13:40:00Z", 7))
    assert capsys.readouterr().err == ""
    assert not (real / "seat.fifo.probe").exists()
    assert not (link / "seat.fifo.probe").exists()


def test_ancestor_fallback_records_same(monkeypatch):
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
    identity.LAST_PROBE_AT = None
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(
        identity, "_proc_file_path",
        lambda key=None: "/tmp/own.proc" if key is None else "/tmp/auto.proc",
    )
    monkeypatch.setattr(
        identity, "_read_proc_at",
        lambda path: None if path == "/tmp/own.proc" else (4242, _TOKEN),
    )

    probed = []

    def proc_info(pid, observer=None):
        probed.append(pid)
        identity.LAST_PROBE = Same(ppid=1, token=_TOKEN)
        identity.LAST_PROBE_PID = pid
        identity.LAST_PROBE_AT = "2026-12-29T12:34:00Z"
        if observer is not None:
            observer(identity.LAST_PROBE)
        return 1, _TOKEN

    monkeypatch.setattr(identity, "_proc_info", proc_info)
    watched = identity.discover_session_process()
    assert watched == (4242, _TOKEN)
    iw._record_probe(watched)
    assert iw._PROBE_MEASUREMENT[0] == "Same"
    assert iw._PROBE_MEASUREMENT[1] == probed[-1]
    assert iw._PROBE_MEASUREMENT[1] != 4242
    assert iw._PROBE_MEASUREMENT[2] == "2026-12-29T12:34:00Z"


def test_slow_proc_read_keeps_probe_completion_time(monkeypatch, tmp_path):
    """Delay after probe() must not re-stamp; renderer uses the probe's own at."""
    t0 = datetime(2026, 12, 29, 12, 34, 0, tzinfo=timezone.utc)
    clock = {"t": t0}

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["t"]

    monkeypatch.setattr(identity, "datetime", FrozenDateTime)
    monkeypatch.setattr(identity.os, "getpid", lambda: 555)
    monkeypatch.setattr(
        identity, "_proc_file_path",
        lambda key=None: "/tmp/own.proc" if key is None else "/tmp/auto.proc",
    )

    def read_proc(path):
        if path == "/tmp/own.proc":
            return None
        clock["t"] = t0 + timedelta(minutes=6)
        return (4242, _TOKEN)

    monkeypatch.setattr(identity, "_read_proc_at", read_proc)
    monkeypatch.setattr(identity.subprocess, "run", _ps_run(_ps(0, _STABLE, "")))
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
    identity.LAST_PROBE_AT = None
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    watched = identity.discover_session_process()
    assert watched == (4242, _TOKEN)
    assert identity.LAST_PROBE_AT == "2026-12-29T12:34:00Z"
    iw._record_probe(watched)
    assert iw._PROBE_MEASUREMENT[0] == "Same"
    assert iw._PROBE_MEASUREMENT[2] == "2026-12-29T12:34:00Z"
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    iw._publish_probe_if_changed()
    data = json.loads((tmp_path / "seat.fifo.probe").read_text())
    assert data["at"] == "2026-12-29T12:34:00Z"
    now = t0 + timedelta(minutes=6)
    line = iw.watcher_probe_status_line(fifo, now=now)
    assert line.startswith("  watcher probe: STALE:")
    assert "2026-12-29T12:34:00Z" in line


def test_own_proc_file_arm_records_identified_not_a_probe(monkeypatch):
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
    identity.LAST_PROBE_AT = None
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(identity, "_proc_file_path", lambda key=None: "/tmp/own.proc")
    monkeypatch.setattr(identity, "_read_proc_at", lambda path: (4242, _TOKEN))
    monkeypatch.setattr(
        identity, "_proc_info",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ps")),
    )
    watched = identity.discover_session_process()
    iw._record_probe(watched)
    assert watched == (4242, _TOKEN)
    assert iw._PROBE_MEASUREMENT[0] == "identified"
    assert iw._PROBE_MEASUREMENT[1] == 4242


@pytest.mark.asyncio
async def test_direct_proc_arm_through_fifo_and_claim_is_identified(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(identity, "_IDENTITY_ANCHOR", identity._IDENTITY_ANCHOR)
    fifo = str(tmp_path / "seat.fifo")
    os.mkfifo(fifo)
    ready = threading.Event()

    def _read():
        fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        ready.set()
        time.sleep(8)
        os.close(fd)

    threading.Thread(target=_read, daemon=True).start()
    assert ready.wait(timeout=2)
    _reset_publisher(monkeypatch, fifo)
    monkeypatch.setattr(iw, "_MIRROR_TO_STDOUT", False)
    monkeypatch.setattr(
        iw, "compute_identity",
        lambda d: ("engram-cursor-7@host", ["engram-cursor-7"]),
    )
    monkeypatch.setattr(iw, "_identity_conflict", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_maybe_sweep_fifo_orphans", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_warn_plaintext_url", lambda *a, **k: None)
    monkeypatch.setattr(iw, "process_is_gone", lambda *a, **k: False)
    monkeypatch.setattr(iw, "_poll", AsyncMock(return_value=[]))
    monkeypatch.setattr(iw, "_emit_backlog_digest", AsyncMock(return_value=0))
    monkeypatch.setattr(iw, "emit_estate_survey_if_due", AsyncMock())
    monkeypatch.setattr(
        iw, "_fetch_cycle", AsyncMock(return_value=([], [], None, True, True, True)),
    )
    monkeypatch.setattr(identity, "_proc_file_path", lambda key=None: "/tmp/own.proc")
    monkeypatch.setattr(identity, "_read_proc_at", lambda path: (4242, _TOKEN))
    monkeypatch.setattr(
        identity, "_proc_info",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("ps")),
    )

    class Client:
        async def close(self):
            pass

        async def watch_claim(self, **kw):
            return {"verdict": "granted"}

        async def watch_beat(self, **kw):
            return {"verdict": "holder"}

        async def watch_release(self, *a, **k):
            return {"verdict": "released"}

        async def session_addresses(self, **kw):
            return {"entries": []}

    monkeypatch.setattr(iw, "_watcher_client", lambda: Client())
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
    identity.LAST_PROBE_AT = None
    args = types.SimpleNamespace(
        fifo=fifo, claim=True, follow=True, project_dir=str(tmp_path),
        identity="", address="", timeout=0.05, poll_interval=0.01,
        include_existing=False,
    )
    await iw._run(args)
    assert iw._PROBE_MEASUREMENT[0] == "identified"
    assert iw._PROBE_MEASUREMENT[1] == 4242
    iw._flush_probe_publisher()
    data = json.loads((tmp_path / "seat.fifo.probe").read_text())
    assert data["result"] == "identified"
    assert data["probed_pid"] == 4242
    line = iw.watcher_probe_status_line(fifo)
    assert "identified pid 4242 from its .proc record" in line
    assert "; not probed)" in line
    assert "not armed" not in line


def test_publisher_start_failure_writes_nothing_and_no_stderr(
    monkeypatch, tmp_path, capsys,
):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_PUBLISH_DISABLED", False)
    monkeypatch.setattr(iw, "_PROBE_PUBLISHER", None)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)

    def boom(*a, **k):
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(iw.threading, "Thread", boom)
    iw._ensure_probe_publisher()
    assert iw._PROBE_PUBLISH_DISABLED is True
    identity.LAST_PROBE = UNKNOWN
    identity.LAST_PROBE_PID = 99
    iw._record_probe(None)
    iw._flush_probe_publisher()
    err = capsys.readouterr().err
    assert err == ""
    assert not (tmp_path / "seat.fifo.probe").exists()
    iw._ensure_probe_publisher()
    assert capsys.readouterr().err == ""


def test_fifo_order_records_not_armed_before_reader_wait():
    src = inspect.getsource(iw._run_loop)
    rec = src.find("_record_probe(None)")
    pub = src.find("_ensure_probe_publisher()")
    attach = src.find("_open_fifo_for_write(args.fifo)")
    claim = src.find("claim_state.acquire")
    assert 0 < rec < pub < attach < claim


def test_short_write_is_failure_and_retries(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    iw._PROBE_MEASUREMENT = ("Same", 1234, "2026-12-29T13:40:00Z", 7)
    real_write = iw._write_fully
    monkeypatch.setattr(iw, "_write_fully", lambda fd, data: (_ for _ in ()).throw(OSError("short write")))
    iw._publish_probe_if_changed()
    assert iw._PROBE_WRITTEN is None
    assert not (tmp_path / "seat.fifo.probe").exists()
    monkeypatch.setattr(iw, "_write_fully", real_write)
    iw._publish_probe_if_changed()
    assert iw._PROBE_WRITTEN == (iw._PROBE_MEASUREMENT, False)
    assert (tmp_path / "seat.fifo.probe").exists()


def test_temp_unlink_only_if_created(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    unlinks = []
    real_unlink = os.unlink
    real_open = os.open

    def tracking_unlink(path, *a, dir_fd=None, **k):
        unlinks.append(path)
        if dir_fd is not None:
            return real_unlink(path, *a, dir_fd=dir_fd, **k)
        return real_unlink(path, *a, **k)

    def fail_tmp(path, flags, mode=0o777, dir_fd=None, **k):
        if dir_fd is not None:
            raise OSError(1, "create failed")
        return real_open(path, flags, mode, **k)

    monkeypatch.setattr(iw.os, "unlink", tracking_unlink)
    monkeypatch.setattr(iw.os, "open", fail_tmp)
    iw._write_probe_sidecar(("Same", 1, "2026-12-29T13:40:00Z", 7))
    assert unlinks == []


def test_temp_close_eio_after_release_leaves_reused_fifo_fd(tmp_path, monkeypatch):
    fifo = tmp_path / "seat.fifo"
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    monkeypatch.setattr(iw, "_FIFO_PATH", str(fifo))
    real_close = os.close
    reused = {}

    def close_eio(fd):
        if "fifo" not in reused:
            real_close(fd)
            reused["fifo"] = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            raise OSError(errno.EIO, "close failed after release")
        real_close(fd)

    monkeypatch.setattr(iw.os, "close", close_eio)
    iw._write_probe_sidecar(("Same", 1, "2026-12-29T13:40:00Z", 7))
    fifo_fd = reused["fifo"]
    fcntl.fcntl(fifo_fd, fcntl.F_GETFD)
    os.write(fifo_fd, b"x")
    real_close(fifo_fd)
    real_close(reader)


def test_flush_hands_last_slot_to_publisher(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(iw, "_PROBE_PUBLISH_DISABLED", False)
    monkeypatch.setattr(iw, "_PROBE_PUBLISHER", None)
    monkeypatch.setattr(iw, "PROBE_PUBLISH_EVERY", 60.0)
    iw._PROBE_PUBLISHER_STOP.clear()
    identity.LAST_PROBE = UNKNOWN
    identity.LAST_PROBE_PID = 77
    iw._ensure_probe_publisher()
    iw._record_probe(None)
    assert not (tmp_path / "seat.fifo.probe").exists()
    iw._flush_probe_publisher()
    data = json.loads((tmp_path / "seat.fifo.probe").read_text())
    assert data["result"] == "Unknown"
    assert data["probed_pid"] == 77
    assert "_flush_probe_publisher" not in inspect.getsource(iw._run)
    main_src = inspect.getsource(iw.main)
    assert main_src.count("_flush_probe_publisher()") == 1
    inner_try = main_src.find("try:\n        try:")
    flush_at = main_src.find("_flush_probe_publisher()")
    assert 0 <= inner_try < flush_at
    assert main_src.find("_farewell_after_signal()") < flush_at
    assert main_src.find("_release_after_signal()") < flush_at


def test_failed_arming_records_unknown_of_probed_pid(monkeypatch):
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
    identity.LAST_PROBE_AT = None
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(identity, "_proc_file_path", lambda key=None: "/tmp/missing.proc")
    monkeypatch.setattr(identity, "_read_proc_at", lambda path: None)
    monkeypatch.setattr(identity.os, "getpid", lambda: 555)

    def proc_info(pid, observer=None):
        identity.LAST_PROBE = UNKNOWN
        identity.LAST_PROBE_PID = pid
        return None

    monkeypatch.setattr(identity, "_proc_info", proc_info)
    watched = identity.discover_session_process()
    assert watched is None
    iw._record_probe(watched)
    assert iw._PROBE_MEASUREMENT[0] == "Unknown"
    assert iw._PROBE_MEASUREMENT[1] == 555


def test_failed_arming_records_absent_of_probed_pid(monkeypatch):
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
    identity.LAST_PROBE_AT = None
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(identity, "_proc_file_path", lambda key=None: "/tmp/missing.proc")
    monkeypatch.setattr(identity, "_read_proc_at", lambda path: None)
    monkeypatch.setattr(identity.os, "getpid", lambda: 556)

    def proc_info(pid, observer=None):
        identity.LAST_PROBE = ABSENT
        identity.LAST_PROBE_PID = pid
        return None

    monkeypatch.setattr(identity, "_proc_info", proc_info)
    watched = identity.discover_session_process()
    assert watched is None
    iw._record_probe(watched)
    assert iw._PROBE_MEASUREMENT[0] == "Absent"
    assert iw._PROBE_MEASUREMENT[1] == 556


def test_not_armed_only_when_no_pid_was_probed(monkeypatch):
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
    identity.LAST_PROBE_AT = None
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    iw._record_probe(None)
    assert iw._PROBE_MEASUREMENT[0] == "not armed"
    assert iw._PROBE_MEASUREMENT[1] is None


def _reset_publisher(monkeypatch, fifo):
    iw._close_probe_dirfd()
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(iw, "_PROBE_PUBLISH_DISABLED", False)
    monkeypatch.setattr(iw, "_PROBE_PUBLISHER", None)
    monkeypatch.setattr(iw, "_PROBE_DIRFD", -1)
    monkeypatch.setattr(iw, "PROBE_PUBLISH_EVERY", 60.0)
    iw._PROBE_PUBLISHER_STOP.clear()


def _main_under_signal(monkeypatch, tmp_path, sig):
    fifo = str(tmp_path / "seat.fifo")
    _reset_publisher(monkeypatch, fifo)
    real_replace = iw.os.replace

    def slow_replace(*a, **k):
        time.sleep(0.6)
        return real_replace(*a, **k)

    monkeypatch.setattr(iw.os, "replace", slow_replace)
    times = {}
    ready = threading.Event()

    async def stub_run(args):
        identity.LAST_PROBE = UNKNOWN
        identity.LAST_PROBE_PID = 42
        iw._record_probe(None)
        iw._ensure_probe_publisher()
        ready.set()
        while True:
            await asyncio.sleep(0.05)

    def release():
        times["release"] = time.monotonic()

    def farewell(*a, **k):
        times["farewell"] = time.monotonic()
        identity.LAST_PROBE = ABSENT
        identity.LAST_PROBE_PID = 99
        iw._record_probe((99, _TOKEN))
        return False

    monkeypatch.setattr(iw, "_run", stub_run)
    monkeypatch.setattr(iw, "_release_after_signal", release)
    monkeypatch.setattr(iw, "_farewell_after_signal", farewell)
    monkeypatch.setattr(iw, "_dying_gasp", lambda *a, **k: None)
    monkeypatch.setattr(iw.sys, "argv", ["engram-inbox-wait", "--follow"])

    def killer():
        ready.wait(timeout=5)
        times["kill"] = time.monotonic()
        os.kill(os.getpid(), sig)

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    threading.Thread(target=killer, daemon=True).start()
    try:
        iw.main()
    except SystemExit:
        pass
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
    return times, tmp_path / "seat.fifo.probe"


def test_sigint_through_main_flush_after_farewell(monkeypatch, tmp_path):
    times, probe = _main_under_signal(monkeypatch, tmp_path, signal.SIGINT)
    assert "farewell" in times and "release" in times
    assert times["release"] - times["kill"] < 0.35
    assert times["farewell"] - times["kill"] < 0.35
    data = json.loads(probe.read_text())
    assert data["result"] == "Absent"
    assert data["probed_pid"] == 99


def test_sigterm_through_main_flush_after_farewell(monkeypatch, tmp_path):
    times, probe = _main_under_signal(monkeypatch, tmp_path, signal.SIGTERM)
    assert "farewell" in times and "release" in times
    assert times["release"] - times["kill"] < 0.35
    assert times["farewell"] - times["kill"] < 0.35
    data = json.loads(probe.read_text())
    assert data["result"] == "Absent"
    assert data["probed_pid"] == 99


def test_claim_refusal_exit_leaves_probe_file(monkeypatch, tmp_path):
    monkeypatch.setattr(identity, "_IDENTITY_ANCHOR", identity._IDENTITY_ANCHOR)
    fifo = str(tmp_path / "seat.fifo")
    _reset_publisher(monkeypatch, fifo)
    monkeypatch.setattr(iw, "_MIRROR_TO_STDOUT", False)
    monkeypatch.setattr(iw, "compute_identity",
                        lambda d: ("engram-cursor-7@host", ["engram-cursor-7"]))
    monkeypatch.setattr(iw, "_identity_conflict", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_maybe_sweep_fifo_orphans", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_warn_plaintext_url", lambda *a, **k: None)

    class Fifo:
        def fileno(self):
            return 1

    monkeypatch.setattr(iw, "_open_fifo_for_write", lambda path: Fifo())

    class Client:
        async def close(self):
            pass

        async def watch_claim(self, **kw):
            return {"verdict": "held"}

    monkeypatch.setattr(iw, "_watcher_client", lambda: Client())

    async def refuse(self, *a, **k):
        return iw.EXIT_DISPLACED

    monkeypatch.setattr(iw._WatchClaimState, "acquire", refuse)
    monkeypatch.setattr(iw, "_dying_gasp", lambda *a, **k: None)
    monkeypatch.setattr(iw.sys, "argv", [
        "engram-inbox-wait", "--follow", "--claim", "--fifo", fifo,
        "--project-dir", str(tmp_path),
    ])
    try:
        iw.main()
    except SystemExit as e:
        assert e.code == iw.EXIT_DISPLACED
    data = json.loads((tmp_path / "seat.fifo.probe").read_text())
    assert data["result"] == "not armed"


def test_fifo_orphan_exit_leaves_probe_file(monkeypatch, tmp_path):
    monkeypatch.setattr(identity, "_IDENTITY_ANCHOR", identity._IDENTITY_ANCHOR)
    fifo = str(tmp_path / "seat.fifo")
    _reset_publisher(monkeypatch, fifo)
    monkeypatch.setattr(iw, "_MIRROR_TO_STDOUT", False)
    monkeypatch.setattr(iw, "compute_identity",
                        lambda d: ("engram-cursor-7@host", ["engram-cursor-7"]))
    monkeypatch.setattr(iw, "_identity_conflict", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_maybe_sweep_fifo_orphans", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_warn_plaintext_url", lambda *a, **k: None)

    class Client:
        async def close(self):
            pass

    monkeypatch.setattr(iw, "_watcher_client", lambda: Client())

    def orphan_open(path):
        raise SystemExit(0)

    monkeypatch.setattr(iw, "_open_fifo_for_write", orphan_open)
    monkeypatch.setattr(iw, "_dying_gasp", lambda *a, **k: None)
    monkeypatch.setattr(iw.sys, "argv", [
        "engram-inbox-wait", "--follow", "--fifo", fifo,
        "--project-dir", str(tmp_path),
    ])
    try:
        iw.main()
    except SystemExit as e:
        assert e.code == 0
    data = json.loads((tmp_path / "seat.fifo.probe").read_text())
    assert data["result"] == "not armed"


def _load_inbox_wait_at(sha):
    src = subprocess.check_output(
        ["git", "show", f"{sha}:integrations/claude-code/src/engram_mcp/inbox_wait.py"],
        cwd=_REPO,
    )
    name = f"inbox_wait_{sha[:8]}"
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    exec(compile(src, f"{name}.py", "exec"), mod.__dict__)
    return mod


def test_stalled_stderr_failed_replace_matches_5fba628_fifo_claim(
    monkeypatch, tmp_path,
):
    """Shared stderr lock: wait until the publisher is inside write, then
    FIFO-attach. Fails on 1da0e3b (publisher logged); passes now."""
    stall_s = 0.4

    def with_reader(name):
        path = tmp_path / name
        os.mkfifo(path)
        ready = threading.Event()

        def _read():
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            ready.set()
            time.sleep(6)
            os.close(fd)

        threading.Thread(target=_read, daemon=True).start()
        assert ready.wait(timeout=2)
        return str(path)

    async def claim():
        class Client:
            async def watch_claim(self, **kw):
                return {"verdict": "granted"}

        st = iw._WatchClaimState("proj-claude-2")
        assert await st.acquire(Client(), str(tmp_path), ["proj-claude-2"]) is None

    def fifo_then_claim(mod, path):
        t0 = time.monotonic()
        f = mod._open_fifo_for_write(path)
        t_open = time.monotonic()
        asyncio.run(claim())
        t_claim = time.monotonic()
        f.close()
        return t_open - t0, t_claim - t0

    def run_with_publisher(mod, path):
        lock = threading.Lock()
        inside = threading.Event()
        publisher = []

        class LockedStderr:
            encoding = "utf-8"

            def write(self, s):
                with lock:
                    if publisher and threading.current_thread() is publisher[0]:
                        inside.set()
                        time.sleep(stall_s)
                    return len(s)

            def flush(self):
                with lock:
                    return None

            def fileno(self):
                return sys.stderr.fileno()

        monkeypatch.setattr(mod.sys, "stderr", LockedStderr())
        monkeypatch.setattr(mod, "_maybe_sweep_fifo_orphans", lambda *a, **k: None)
        monkeypatch.setattr(mod, "_orphaned", lambda: False)
        monkeypatch.setattr(
            mod.os, "replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError(1, "replace failed")),
        )
        mod._FIFO_PATH = path
        mod._PROBE_WRITTEN = None
        mod._PROBE_MEASUREMENT = None
        identity.LAST_PROBE = UNKNOWN
        identity.LAST_PROBE_PID = 7
        mod._record_probe(None)
        stop = threading.Event()

        def hammer():
            while not stop.wait(0.01):
                mod._PROBE_WRITTEN = None
                mod._publish_probe_if_changed()

        worker = threading.Thread(target=hammer, daemon=True)
        publisher.append(worker)
        worker.start()
        inside.wait(timeout=0.2)
        try:
            return fifo_then_claim(mod, path)
        finally:
            stop.set()
            worker.join(timeout=1)

    monkeypatch.setattr(iw, "_maybe_sweep_fifo_orphans", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_orphaned", lambda: False)
    blob_fifo = with_reader("blob.fifo")
    open_blob, claim_blob = fifo_then_claim(iw, blob_fifo)

    old = _load_inbox_wait_at("1da0e3b")
    open_old, claim_old = run_with_publisher(old, with_reader("old.fifo"))
    assert open_old - open_blob >= stall_s * 0.5
    assert claim_old - claim_blob >= stall_s * 0.5

    open_now, claim_now = run_with_publisher(iw, with_reader("live.fifo"))
    assert abs(open_now - open_blob) < stall_s * 0.4
    assert abs(claim_now - claim_blob) < stall_s * 0.4


def test_publisher_opens_wake_dir_once(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    _reset_publisher(monkeypatch, fifo)
    dir_opens = []
    real_open = os.open

    def tracking(path, flags=0, mode=0o777, dir_fd=None, **k):
        if isinstance(flags, int) and flags & os.O_DIRECTORY:
            dir_opens.append(path)
        if dir_fd is not None:
            return real_open(path, flags, mode, dir_fd=dir_fd, **k)
        return real_open(path, flags, mode, **k)

    monkeypatch.setattr(iw.os, "open", tracking)
    identity.LAST_PROBE = UNKNOWN
    identity.LAST_PROBE_PID = 7
    iw._record_probe(None)
    iw._ensure_probe_publisher()
    deadline = time.monotonic() + 2
    while iw._PROBE_DIRFD < 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    iw._PROBE_WRITTEN = None
    iw._publish_probe_if_changed()
    iw._PROBE_WRITTEN = None
    iw._publish_probe_if_changed()
    iw._flush_probe_publisher()
    assert len(dir_opens) == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_publisher_target_symlink_dir_does_not_stall_fifo_or_stderr(
    monkeypatch, tmp_path,
):
    """Thread.start of the real worker target: symlink wake dir + FIFO reader
    + stalled stderr. Timing matches 5fba628 now; fails at 51f3098."""
    stall_s = 0.4
    writes = []
    lock = threading.Lock()
    inside = threading.Event()

    class StallStderr:
        encoding = "utf-8"

        def write(self, s):
            with lock:
                if threading.current_thread() is not threading.main_thread():
                    writes.append(s)
                    inside.set()
                    time.sleep(stall_s)
                return len(s)

        def flush(self):
            with lock:
                return None

        def fileno(self):
            return sys.stderr.fileno()

    def with_reader(fifo_path):
        os.mkfifo(fifo_path)
        ready = threading.Event()

        def _read():
            fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
            ready.set()
            time.sleep(6)
            os.close(fd)

        threading.Thread(target=_read, daemon=True).start()
        assert ready.wait(timeout=2)

    async def claim():
        class Client:
            async def watch_claim(self, **kw):
                return {"verdict": "granted"}

        st = iw._WatchClaimState("proj-claude-2")
        assert await st.acquire(Client(), str(tmp_path), ["proj-claude-2"]) is None

    def fifo_then_claim(mod, path):
        t0 = time.monotonic()
        f = mod._open_fifo_for_write(path)
        t_open = time.monotonic()
        asyncio.run(claim())
        t_claim = time.monotonic()
        f.close()
        return t_open - t0, t_claim - t0

    def run(mod, fifo_path, sink):
        def thread_hook(args):
            print("Exception in thread", file=sys.stderr, flush=True)

        monkeypatch.setattr(threading, "excepthook", thread_hook)
        monkeypatch.setattr(sys, "stderr", sink)
        monkeypatch.setattr(mod.sys, "stderr", sink)
        monkeypatch.setattr(mod, "_maybe_sweep_fifo_orphans", lambda *a, **k: None)
        monkeypatch.setattr(mod, "_orphaned", lambda: False)
        mod._FIFO_PATH = fifo_path
        mod._PROBE_WRITTEN = None
        mod._PROBE_MEASUREMENT = None
        if hasattr(mod, "_PROBE_DIRFD"):
            mod._PROBE_DIRFD = -1
        mod._PROBE_PUBLISH_DISABLED = False
        mod._PROBE_PUBLISHER = None
        mod._PROBE_PUBLISHER_STOP.clear()
        identity.LAST_PROBE = UNKNOWN
        identity.LAST_PROBE_PID = 7
        mod._record_probe(None)
        mod._ensure_probe_publisher()
        worker = mod._PROBE_PUBLISHER
        assert worker is not None
        assert worker.name == "engram-probe-publisher"
        inside.wait(timeout=1.0)
        try:
            return fifo_then_claim(mod, fifo_path)
        finally:
            mod._flush_probe_publisher()

    blob_dir = tmp_path / "blob"
    blob_dir.mkdir()
    blob_fifo = str(blob_dir / "seat.fifo")
    with_reader(blob_fifo)
    monkeypatch.setattr(iw, "_maybe_sweep_fifo_orphans", lambda *a, **k: None)
    monkeypatch.setattr(iw, "_orphaned", lambda: False)
    open_blob, claim_blob = fifo_then_claim(iw, blob_fifo)

    def linked_fifo(name):
        real = tmp_path / f"{name}-real"
        real.mkdir()
        link = tmp_path / f"{name}-link"
        link.symlink_to(real)
        path = str(link / "seat.fifo")
        with_reader(path)
        return path

    old = _load_inbox_wait_at("51f3098")
    old_writes_before = len(writes)
    open_old, claim_old = run(old, linked_fifo("old"), StallStderr())
    assert open_old - open_blob >= stall_s * 0.5
    assert claim_old - claim_blob >= stall_s * 0.5
    assert len(writes) > old_writes_before

    writes.clear()
    inside.clear()
    sink = StallStderr()
    open_now, claim_now = run(iw, linked_fifo("now"), sink)
    assert abs(open_now - open_blob) < stall_s * 0.4
    assert abs(claim_now - claim_blob) < stall_s * 0.4
    assert writes == []

