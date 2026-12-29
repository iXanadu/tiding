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
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    iw._publish_probe_if_changed()
    return tmp_path / f"{fifo_name}.probe"


def test_each_probe_result_lands_in_the_sidecar(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    monkeypatch.setattr(identity, "LAST_PROBE", None)
    monkeypatch.setattr(identity, "LAST_PROBE_PID", None)
    iw._record_probe(None)
    iw._publish_probe_if_changed()
    assert json.loads((tmp_path / "seat.fifo.probe").read_text())["result"] == "not armed"

    cases = [
        (Same(ppid=1, token=_TOKEN), "Same"),
        (ABSENT, "Absent"),
        (UNKNOWN, "Unknown"),
    ]
    for result, label in cases:
        monkeypatch.setattr(identity, "LAST_PROBE", result)
        monkeypatch.setattr(identity, "LAST_PROBE_PID", 1234)
        monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
        iw._record_probe((1234, _TOKEN))
        iw._publish_probe_if_changed()
        data = json.loads((tmp_path / "seat.fifo.probe").read_text())
        assert data["result"] == label
        assert data["probed_pid"] == 1234
        assert data["writer_pid"] == os.getpid()
        assert data["at"].endswith("Z")


def test_record_probe_does_no_file_io(monkeypatch, tmp_path):
    import inspect
    src = inspect.getsource(iw._record_probe)
    for banned in ("open(", "os.replace", "os.write", "unlink", "mkdir"):
        assert banned not in src
    monkeypatch.setattr(iw, "_FIFO_PATH", str(tmp_path / "seat.fifo"))
    monkeypatch.setattr(identity, "LAST_PROBE", UNKNOWN)
    monkeypatch.setattr(identity, "LAST_PROBE_PID", 1234)
    monkeypatch.setattr(iw.os, "replace", lambda *a, **k: (_ for _ in ()).throw(AssertionError("I/O")))
    iw._record_probe((9999, _TOKEN))
    assert iw._PROBE_MEASUREMENT[0] == "Unknown"
    assert iw._PROBE_MEASUREMENT[1] == 1234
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


def test_failed_probe_write_logs_once_and_never_raises(tmp_path, monkeypatch, capsys):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    meas = ("Same", 1234, "2026-12-29T13:40:00Z", os.getpid())
    denied = OSError(1, "Operation not permitted")
    denied.errno = 1
    monkeypatch.setattr(iw.os, "replace", lambda *a, **k: (_ for _ in ()).throw(denied))
    iw._write_probe_sidecar(meas)
    iw._write_probe_sidecar(meas)
    err = capsys.readouterr().err
    assert err.count("cannot save probe") == 1

    def boom_print(*a, **k):
        raise RuntimeError("log failed")

    monkeypatch.setattr(iw.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError(13, "Permission denied")))
    monkeypatch.setattr("builtins.print", boom_print)
    iw._write_probe_sidecar(("Absent", 1, "2026-12-29T13:40:00Z", 1))

    monkeypatch.setattr(iw.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(ValueError("serialize")))
    iw._write_probe_sidecar(("Unknown", 1, "2026-12-29T13:40:00Z", 1))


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


def test_symlinked_wake_dir_does_not_write(tmp_path, monkeypatch, capsys):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    monkeypatch.setattr(iw, "_FIFO_PATH", str(link / "seat.fifo"))
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    iw._write_probe_sidecar(("Same", 4242, "2026-12-29T13:40:00Z", 7))
    err = capsys.readouterr().err
    assert err.count("cannot save probe") == 1
    assert not (real / "seat.fifo.probe").exists()
    assert not (link / "seat.fifo.probe").exists()


def test_ancestor_fallback_records_same(monkeypatch):
    identity.LAST_PROBE = None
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


def test_own_proc_file_arm_does_not_publish_stale_probe(monkeypatch):
    identity.LAST_PROBE = None
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(identity, "_proc_file_path", lambda key=None: "/tmp/own.proc")
    monkeypatch.setattr(identity, "_read_proc_at", lambda path: (4242, _TOKEN))
    watched = identity.discover_session_process()
    iw._record_probe(watched)
    assert iw._PROBE_MEASUREMENT is None


def test_publisher_start_failure_writes_nothing_and_no_stderr(
    monkeypatch, tmp_path, capsys,
):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_PUBLISH_DISABLED", False)
    monkeypatch.setattr(iw, "_PROBE_PUBLISHER", None)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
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
    import inspect
    src = inspect.getsource(iw._run)
    rec = src.find("_record_probe(None)")
    pub = src.find("_ensure_probe_publisher()")
    attach = src.find("_open_fifo_for_write(args.fifo)")
    claim = src.find("claim_state.acquire")
    assert 0 < rec < pub < attach < claim


def test_short_write_is_failure_and_retries(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    iw._PROBE_MEASUREMENT = ("Same", 1234, "2026-12-29T13:40:00Z", 7)
    real_write = iw._write_fully
    monkeypatch.setattr(iw, "_write_fully", lambda fd, data: (_ for _ in ()).throw(OSError("short write")))
    iw._publish_probe_if_changed()
    assert iw._PROBE_WRITTEN is None
    assert not (tmp_path / "seat.fifo.probe").exists()
    monkeypatch.setattr(iw, "_write_fully", real_write)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
    iw._publish_probe_if_changed()
    assert iw._PROBE_WRITTEN == iw._PROBE_MEASUREMENT
    assert (tmp_path / "seat.fifo.probe").exists()


def test_temp_unlink_only_if_created(tmp_path, monkeypatch):
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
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


def test_flush_hands_last_slot_to_publisher(tmp_path, monkeypatch):
    import inspect
    fifo = str(tmp_path / "seat.fifo")
    monkeypatch.setattr(iw, "_FIFO_PATH", fifo)
    monkeypatch.setattr(iw, "_PROBE_WRITTEN", None)
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    monkeypatch.setattr(iw, "_PROBE_PUBLISH_DISABLED", False)
    monkeypatch.setattr(iw, "_PROBE_PUBLISHER", None)
    monkeypatch.setattr(iw, "_PROBE_WRITE_FAIL", None)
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
    src = inspect.getsource(iw._run)
    farewells = [src.find("_farewell("), src.find("await _farewell(")]
    flush = src.find("_flush_probe_publisher()")
    assert flush > 0
    assert all(f < flush for f in farewells if f >= 0)
    main_src = inspect.getsource(iw.main)
    assert main_src.find("_farewell_after_signal()") < main_src.find(
        "_flush_probe_publisher()",
    )


def test_failed_arming_records_unknown_of_probed_pid(monkeypatch):
    identity.LAST_PROBE = None
    identity.LAST_PROBE_PID = None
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
    monkeypatch.setattr(iw, "_PROBE_MEASUREMENT", None)
    iw._record_probe(None)
    assert iw._PROBE_MEASUREMENT[0] == "not armed"
    assert iw._PROBE_MEASUREMENT[1] is None

