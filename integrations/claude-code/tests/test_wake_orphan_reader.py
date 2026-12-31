"""WAKE-ORPHAN-1: a killed Monitor shell must not leave a cat holding the FIFO.

The documented consumer used `cat` as a child. Harness SIGKILL of the loop
shell (exit 144) reparented that cat to pid 1; `_fifo_has_reader` then said
COVERED while nobody was listening, and a re-arm split wakes with the orphan.
"""
from __future__ import annotations

import os
import select
import shutil
import signal
import subprocess
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from engram_mcp import inbox_wait as iw
from engram_mcp import server as srv
from engram_mcp.inbox_wait import FifoHolder, sweep_fifo_orphan_readers, wake_consumer_command


NEW_CMD_INNER = 'while IFS= read -r l; do printf \'%s\\n\' "$l"; done'


def test_wake_consumer_command_is_builtin_read_loop(monkeypatch):
    cmd = wake_consumer_command("/tmp/seat.fifo")
    assert "cat " not in cmd
    assert NEW_CMD_INNER in cmd
    assert cmd == (
        'while true; do while IFS= read -r l; do printf \'%s\\n\' "$l"; '
        "done < /tmp/seat.fifo 2>/dev/null; sleep 1; done"
    )
    monkeypatch.setattr(iw, "_FIFO_PATH", "/tmp/seat.fifo")
    assert iw._attach_command() == cmd
    monkeypatch.setitem(srv._WATCHER_SUP, "fifo", "/tmp/seat.fifo")
    assert srv._watcher_attach_command() == cmd


def test_orphan_sweep_kills_only_reparented_cat_same_uid_same_fifo():
    fifo = "/tmp/this-seat.fifo"
    other = "/tmp/other-seat.fifo"
    uid = 501
    holders = [
        FifoHolder(pid=10, ppid=1, uid=uid, command="cat", path=fifo, access="r"),
        FifoHolder(pid=11, ppid=1, uid=uid, command="cat", path=other, access="r"),
        FifoHolder(pid=12, ppid=50, uid=uid, command="cat", path=fifo, access="r"),
        FifoHolder(pid=13, ppid=1, uid=9999, command="cat", path=fifo, access="r"),
        FifoHolder(pid=14, ppid=1, uid=uid, command="bash", path=fifo, access="r"),
        FifoHolder(pid=15, ppid=1, uid=uid, command="/bin/cat", path=fifo, access="r"),
        FifoHolder(pid=16, ppid=1, uid=uid, command="cat", path=fifo, access="w"),
        FifoHolder(pid=17, ppid=1, uid=uid, command="catch", path=fifo, access="r"),
    ]
    killed = []
    logs = []

    def fake_kill(pid, sig):
        killed.append((pid, sig))

    result = sweep_fifo_orphan_readers(
        fifo, holders=holders, uid=uid, kill=fake_kill, log=logs.append,
    )
    assert killed == [(10, signal.SIGTERM), (15, signal.SIGTERM)]
    assert result.killed_pids == [10, 15]
    assert any("10" in line and "pid" in line.lower() for line in logs)
    assert 11 not in result.killed_pids
    assert 12 not in result.killed_pids
    assert 13 not in result.killed_pids
    assert 14 not in result.killed_pids
    assert 16 not in result.killed_pids
    assert 17 not in result.killed_pids


def test_orphan_sweep_duplicate_readers_warns():
    fifo = "/tmp/this-seat.fifo"
    uid = 501
    holders = [
        FifoHolder(pid=20, ppid=80, uid=uid, command="zsh", path=fifo, access="r"),
        FifoHolder(pid=21, ppid=81, uid=uid, command="bash", path=fifo, access="r"),
    ]
    logs = []
    result = sweep_fifo_orphan_readers(
        fifo, holders=holders, uid=uid, kill=lambda *a: None, log=logs.append,
    )
    assert result.killed_pids == []
    assert result.reader_count == 2
    assert result.duplicate_warning
    assert any("2" in line and "stale" in line.lower() for line in logs)


def _fixed_utc(moment: datetime):
    def _now() -> datetime:
        return moment
    return _now


def _pg_now_text(dt: datetime) -> str:
    """ISO DateStyle timestamptz::text — watch_claim last_beat is NOW()::text."""
    offset = dt.utcoffset()
    if dt.tzinfo is None or offset is None:
        raise ValueError("NOW()::text last_beat is timezone-aware")
    total = int(offset.total_seconds())
    sign = "+" if total >= 0 else "-"
    hours, rem = divmod(abs(total), 3600)
    minutes, seconds = divmod(rem, 60)
    if seconds:
        raise ValueError("offset must be whole minutes")
    frac = f".{dt.microsecond:06d}" if dt.microsecond else ""
    tz = f"{sign}{hours:02d}:{minutes:02d}" if minutes else f"{sign}{hours:02d}"
    return f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}{frac}{tz}"


@pytest.mark.parametrize("state, count, expected", [
    ("covered", 1, "COVERED (seat demo, reader attached at last observation, last beat 14:02:07Z (0s ago))"),
    ("covered", 2, "COVERED (2 readers — one may be stale)"),
    ("covered", 0, "COVERED (seat demo, reader attached at last observation, last beat 14:02:07Z (0s ago))"),
    ("uncovered", 0, "NOT COVERED (state=uncovered)"),
    ("unknown", 1, "UNKNOWN (reader attachment unconfirmed)"),
])
async def test_wake_reader_status_matches_server(monkeypatch, state, count, expected):
    fifo = "/tmp/seat.fifo"
    now = datetime(2026, 12, 28, 14, 2, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(now))
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={"status": "ok"}))
    watch_status = AsyncMock(return_value={
        "state": state, "last_beat": "2026-12-28T14:02:07Z",
    })
    monkeypatch.setattr(srv._client, "watch_status", watch_status)
    monkeypatch.setattr(srv, "compute_identity", lambda _: ("demo@host", ["demo"]))
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=None))
    monkeypatch.setattr(srv, "_WATCHER_SUP", {"fifo": fifo, "log": "/tmp/seat.log", "started": True})
    monkeypatch.setattr(iw, "count_fifo_readers", lambda _: count)

    status = await srv.memory_status()
    line = next(line for line in status.splitlines() if "wake stream:" in line)
    assert line.startswith(f"  wake stream: {expected}")
    assert wake_consumer_command(fifo) in line
    watch_status.assert_awaited_once_with("demo")


async def test_status_reports_missing_lsof(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(iw, "_PROC_ROOT", str(tmp_path / "no-proc"))
    monkeypatch.setattr(iw, "_LSOF_SYSTEM_PATHS", tuple(
        str(tmp_path / path.lstrip("/")) for path in iw._LSOF_SYSTEM_PATHS
    ))
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={"status": "ok"}))
    monkeypatch.setattr(srv._client, "watch_status", AsyncMock(return_value={"state": "unknown"}))
    monkeypatch.setattr(srv, "compute_identity", lambda _: ("demo@host", ["demo"]))
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=None))
    monkeypatch.setattr(srv, "_WATCHER_SUP", {"fifo": str(tmp_path / "seat.fifo")})

    assert iw.count_fifo_readers(str(tmp_path / "seat.fifo")) is None
    status = await srv.memory_status()
    wake_line = next(line.strip() for line in status.splitlines() if "wake stream:" in line)
    assert "reader check unavailable: lsof not found on PATH or in /usr/sbin or /usr/bin" in wake_line
    assert not wake_line.startswith("wake stream: COVERED")


@pytest.mark.parametrize("path", [".", ".:/usr/bin:/bin", ":/usr/bin"])
def test_resolve_lsof_ignores_relative_path_hit(tmp_path, monkeypatch, path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", path)
    fake_lsof = tmp_path / "lsof"
    fake_lsof.write_text("#!/bin/sh\nexit 0\n")
    try:
        fake_lsof.chmod(0o700)
        fallback = shutil.which("/usr/sbin/lsof") or shutil.which("/usr/bin/lsof")
        assert iw._resolve_lsof() == fallback
    finally:
        fake_lsof.unlink()


async def test_stale_last_beat_overrides_covered_watch_row(monkeypatch):
    """memory_status force-reads watch_status; last_beat is the store field.

    A live lease can still carry a last beat older than the reader interval.
    Render that field's age, not cache-fetch age. The 200s covered throttle
    must not skip this read.
    """
    fifo = "/tmp/seat.fifo"
    now = datetime(2026, 12, 28, 14, 2, 7, tzinfo=timezone.utc)
    old = now - timedelta(seconds=iw.WATCH_READER_BEAT_SECONDS + 1)
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(now))
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={"status": "ok"}))
    watch_status = AsyncMock(return_value={
        "state": "covered",
        "last_beat": old.strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    monkeypatch.setattr(srv._client, "watch_status", watch_status)
    monkeypatch.setattr(srv, "compute_identity", lambda _: ("demo@host", ["demo"]))
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=None))
    monkeypatch.setattr(srv, "_WATCHER_SUP", {"fifo": fifo, "log": "/tmp/seat.log", "started": True})
    monkeypatch.setattr(iw, "count_fifo_readers", lambda _: 1)
    monkeypatch.setattr(srv, "_WATCH_STATE", {
        "state": "covered",
        "checked": time.monotonic(),
        "seat": "demo",
        "last_beat": "1999-01-01T00:00:00Z",
    })

    status = await srv.memory_status()
    line = next(line for line in status.splitlines() if "wake stream:" in line)
    watch_status.assert_awaited_once_with("demo")
    assert line.startswith("  wake stream: NOT COVERED (seat demo, last beat 14:01:06Z stale (1m ago))")
    assert "1999" not in line
    assert "observed" not in line


def test_watch_last_beat_fresh(monkeypatch):
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(
        datetime(2026, 12, 28, 14, 2, 7, tzinfo=timezone.utc)))
    monkeypatch.setattr(srv, "_WATCH_STATE", {
        "last_beat": "2026-12-28T14:02:07Z",
    })
    assert srv._watch_last_beat_details()[0] == "last beat 14:02:07Z (0s ago)"


def test_watch_last_beat_offset_converts_to_utc(monkeypatch):
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(
        datetime(2026, 12, 28, 14, 2, 7, tzinfo=timezone.utc)))
    monkeypatch.setattr(srv, "_WATCH_STATE", {
        "last_beat": "2026-12-28T09:02:07-05:00",
    })
    assert srv._watch_last_beat_details()[0] == "last beat 14:02:07Z (0s ago)"


def test_watch_last_beat_aged_is_stale(monkeypatch):
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(
        datetime(2026, 12, 28, 14, 2, 7, tzinfo=timezone.utc)))
    monkeypatch.setattr(srv, "_WATCH_STATE", {
        "last_beat": "2026-12-25T14:02:07Z",
    })
    assert srv._watch_last_beat_details()[0] == "last beat 14:02:07Z stale (3d ago)"


def test_watch_last_beat_unparseable(monkeypatch):
    monkeypatch.setattr(srv, "_WATCH_STATE", {"last_beat": "not-a-time"})
    assert srv._watch_last_beat_details()[0] == "last beat unparseable"
    monkeypatch.setattr(srv, "_WATCH_STATE", {"state": "covered", "seat": "demo"})
    assert srv._watch_last_beat_details()[0] == "last beat unparseable"


def test_watch_last_beat_future_is_clock_skew(monkeypatch):
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(
        datetime(2026, 12, 28, 14, 2, 7, tzinfo=timezone.utc)))
    monkeypatch.setattr(srv, "_WATCH_STATE", {
        "last_beat": "2026-12-28T14:02:08Z",
    })
    assert srv._watch_last_beat_details()[0] == (
        "last beat 14:02:08Z (in the future (clock skew?))"
    )
    assert "0s ago" not in srv._watch_last_beat_details()[0]


@pytest.mark.parametrize("last_beat", [
    "0001-01-01T00:00:00+00:01",
    "9999-12-31T23:59:59-00:01",
    "2026-12-28T14:02:07+00:99",
    "2026-12-28",
    "not-a-time",
    "",
])
def test_watch_last_beat_strict_unparseable(monkeypatch, last_beat):
    monkeypatch.setattr(srv, "_WATCH_STATE", {"last_beat": last_beat})
    assert srv._watch_last_beat_details()[0] == "last beat unparseable"


def _patch_status_watch(monkeypatch, last_beat, *, state="covered", count=1):
    fifo = "/tmp/seat.fifo"
    now = datetime(2026, 12, 28, 14, 2, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(now))
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={"status": "ok"}))
    watch_status = AsyncMock(return_value={"state": state, "last_beat": last_beat})
    monkeypatch.setattr(srv._client, "watch_status", watch_status)
    monkeypatch.setattr(srv, "compute_identity", lambda _: ("demo@host", ["demo"]))
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=None))
    monkeypatch.setattr(srv, "_WATCHER_SUP", {"fifo": fifo, "log": "/tmp/seat.log", "started": True})
    monkeypatch.setattr(iw, "count_fifo_readers", lambda _: count)
    return watch_status


_PG_BEAT_UTC = _pg_now_text(datetime(2026, 12, 28, 14, 2, 7, 123456, tzinfo=timezone.utc))
_PG_BEAT_MINUS_FIVE = _pg_now_text(
    datetime(2026, 12, 28, 14, 2, 7, 123456, tzinfo=timezone(timedelta(hours=-5))),
)


@pytest.mark.parametrize("last_beat, beat_fragment", [
    ("2026-12-28T14:02:07Z", "last beat 14:02:07Z (0s ago)"),
    ("2026-12-28T09:02:07-05:00", "last beat 14:02:07Z (0s ago)"),
    ("2026-12-25T14:02:07Z", "last beat 14:02:07Z stale (3d ago)"),
    ("2026-12-28T14:02:08Z", "last beat 14:02:08Z (in the future (clock skew?))"),
    ("0001-01-01T00:00:00+00:01", "last beat unparseable"),
    ("9999-12-31T23:59:59-00:01", "last beat unparseable"),
    ("2026-12-28T14:02:07+00:99", "last beat unparseable"),
    ("2026-12-28", "last beat unparseable"),
    ("not-a-time", "last beat unparseable"),
])
async def test_memory_status_reports_last_beat(
    monkeypatch, last_beat, beat_fragment,
):
    _patch_status_watch(monkeypatch, last_beat)
    status = await srv.memory_status()
    assert "Memory service unreachable" not in status
    line = next(line for line in status.splitlines() if "wake stream:" in line)
    coverage = "NOT COVERED" if "stale" in beat_fragment else "COVERED"
    assert line.startswith(f"  wake stream: {coverage} (seat demo,")
    assert beat_fragment in line


def test_pg_now_text_matches_watch_claim_now_text():
    assert _PG_BEAT_UTC == "2026-12-28 14:02:07.123456+00"
    assert _PG_BEAT_MINUS_FIVE == "2026-12-28 14:02:07.123456-05"


@pytest.mark.parametrize("last_beat, now, clock", [
    (
        _PG_BEAT_UTC,
        datetime(2026, 12, 28, 14, 2, 7, 123456, tzinfo=timezone.utc),
        "14:02:07Z",
    ),
    (
        _PG_BEAT_MINUS_FIVE,
        datetime(2026, 12, 28, 19, 2, 7, 123456, tzinfo=timezone.utc),
        "19:02:07Z",
    ),
])
async def test_memory_status_accepts_watch_claim_now_text(
    monkeypatch, last_beat, now, clock,
):
    _patch_status_watch(monkeypatch, last_beat)
    monkeypatch.setattr(srv, "_utc_now", _fixed_utc(now))
    status = await srv.memory_status()
    assert "Memory service unreachable" not in status
    line = next(line for line in status.splitlines() if "wake stream:" in line)
    assert line.startswith("  wake stream: COVERED (seat demo,")
    assert f"last beat {clock} (0s ago)" in line
    assert "unparseable" not in line


@pytest.mark.parametrize("restricted_path", [False, True])
def test_list_fifo_holders_sees_live_cat(tmp_path, monkeypatch, restricted_path):
    """F1: lsof-by-path is empty for a FIFO on macOS; listing must still
    report the live cat. No mocks — a real cat, a real writer, the real OS."""
    if restricted_path:
        if not shutil.which("/usr/sbin/lsof"):
            pytest.skip("/usr/sbin/lsof unavailable")
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        assert iw._resolve_lsof() == "/usr/sbin/lsof"
    cat_bin = shutil.which("cat")
    if not cat_bin:
        pytest.skip("cat not on PATH")
    if not iw._resolve_lsof() and not os.path.isdir("/proc"):
        pytest.skip("neither lsof nor /proc")
    fifo = str(tmp_path / "wake.fifo")
    os.mkfifo(fifo, 0o600)
    cat = subprocess.Popen(
        [cat_bin, fifo], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    w = None
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                w = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError:
                time.sleep(0.05)
        assert w is not None, "writer never attached; cat did not open the FIFO"
        holders = None
        for _ in range(20):
            if restricted_path:
                holders = iw._list_fifo_holders_lsof(fifo)
            else:
                holders = iw._list_fifo_holders(fifo)
            if holders and any(h.pid == cat.pid for h in holders):
                break
            time.sleep(0.1)
        assert holders is not None, "listing unavailable (lsof/proc failed)"
        cats = [h for h in holders if h.pid == cat.pid]
        assert cats, (
            f"cat pid {cat.pid} missing from holders "
            f"{[(h.pid, h.command, h.access, h.path) for h in holders]}"
        )
        assert cats[0].access in ("r", "u"), cats[0].access
        assert _is_cat_cmd(cats[0].command)
    finally:
        cat.kill()
        try:
            cat.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cat.send_signal(signal.SIGKILL)
            cat.wait(timeout=5)
        if w is not None:
            try:
                os.close(w)
            except OSError:
                pass


def _is_cat_cmd(command: str) -> bool:
    return os.path.basename((command or "").strip()) == "cat"


def test_orphan_sweep_unavailable_listing_is_quiet():
    logs = []
    killed = []
    result = sweep_fifo_orphan_readers(
        "/tmp/this-seat.fifo",
        holders=None,
        list_holders=lambda path: None,
        uid=501,
        kill=lambda pid, sig: killed.append(pid),
        log=logs.append,
    )
    assert killed == []
    assert logs == []
    assert result.listing_unavailable


def _shells_present():
    found = []
    for name in ("bash", "zsh"):
        path = shutil.which(name)
        if path:
            found.append((name, path))
    return found


def _fifo_has_any_reader(path: str) -> bool:
    import errno
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as e:
        return e.errno != errno.ENXIO
    os.close(fd)
    return True


@pytest.mark.parametrize("shell_name,shell_path", _shells_present() or [("skip", "skip")])
def test_builtin_consumer_no_orphan_after_sigkill_and_delivers_lines(
        shell_name, shell_path, tmp_path, process_group):
    if shell_name == "skip":
        pytest.skip("neither bash nor zsh on PATH")
    fifo = str(tmp_path / "wake.fifo")
    os.mkfifo(fifo, 0o600)
    cmd = wake_consumer_command(fifo)
    with process_group(
        [shell_path, "-c", cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        w = None
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    w = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                    break
                except OSError:
                    time.sleep(0.05)
            assert w is not None, f"{shell_name} never opened the FIFO for read"

            os.write(w, b"hello world\n")
            os.write(w, b"path\\with\\backslashes and spaces\n")
            got = b""
            out_fd = proc.stdout.fileno()
            end = time.monotonic() + 3
            while time.monotonic() < end and got.count(b"\n") < 2:
                r, _, _ = select.select([out_fd], [], [], 0.2)
                if r:
                    chunk = os.read(out_fd, 4096)
                    if not chunk:
                        break
                    got += chunk
            assert b"hello world\n" in got, (
                f"{shell_name} buffered or dropped the line: {got!r}")
            assert b"path\\with\\backslashes and spaces\n" in got, (
                f"{shell_name} mangled backslashes/spaces: {got!r}")

            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            time.sleep(0.2)
            assert not _fifo_has_any_reader(fifo), (
                f"{shell_name} left a reader on the FIFO after SIGKILL (pid was {proc.pid})")
        finally:
            if w is not None:
                try:
                    os.close(w)
                except OSError:
                    pass
