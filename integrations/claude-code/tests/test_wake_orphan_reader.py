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
from unittest.mock import AsyncMock, Mock, call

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


@pytest.mark.parametrize("counts, expected", [
    pytest.param((0, 0), "NOT COVERED (store says covered, 0 readers on this box's FIFO) "
                 "— attach with Monitor (persistent) ->", id="zero-twice"),
    pytest.param((0, 1), "COVERED (seat demo, reader attached, last beat now) — consumer:", id="reopened"),
    pytest.param((None,), "COVERED (seat demo, reader count unavailable, last beat now) — consumer:", id="unknown"),
    pytest.param((1,), "COVERED (seat demo, reader attached, last beat now) — consumer:", id="single"),
    pytest.param((2,), "COVERED (2 readers — one may be stale) "
                 "(seat demo, reader attached, last beat now) — consumer:", id="duplicate"),
])
async def test_wake_reader_status(monkeypatch, counts, expected):
    fifo = "/tmp/seat.fifo"
    monkeypatch.setattr(srv._client, "health", AsyncMock(return_value={"status": "ok"}))
    monkeypatch.setattr(srv, "_project_rename_line", AsyncMock(return_value=None))
    monkeypatch.setattr(srv, "_refresh_watch_state", AsyncMock())
    srv._WATCH_STATE.update(state="covered", seat="demo", last_beat="now")
    monkeypatch.setattr(srv, "_WATCHER_SUP", {"fifo": fifo, "log": "/tmp/seat.log"})
    count = Mock(side_effect=counts)
    wait = AsyncMock()
    monkeypatch.setattr(iw, "count_fifo_readers", count)
    monkeypatch.setattr(srv.asyncio, "sleep", wait)

    status = await srv.memory_status()
    line = next(line for line in status.splitlines() if "wake stream:" in line)
    assert line == f"  wake stream: {expected} {wake_consumer_command(fifo)}  (log: /tmp/seat.log)"
    assert count.call_args_list == [call(fifo)] * len(counts)
    if counts[0] == 0:
        wait.assert_awaited_once()
        assert 0 < wait.await_args.args[0] <= 1.5
    else:
        wait.assert_not_awaited()


def test_list_fifo_holders_sees_live_cat(tmp_path):
    """F1: lsof-by-path is empty for a FIFO on macOS; listing must still
    report the live cat. No mocks — a real cat, a real writer, the real OS."""
    cat_bin = shutil.which("cat")
    if not cat_bin:
        pytest.skip("cat not on PATH")
    if not shutil.which("lsof") and not os.path.isdir("/proc"):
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
        shell_name, shell_path, tmp_path):
    if shell_name == "skip":
        pytest.skip("neither bash nor zsh on PATH")
    fifo = str(tmp_path / "wake.fifo")
    os.mkfifo(fifo, 0o600)
    cmd = wake_consumer_command(fifo)
    proc = subprocess.Popen(
        [shell_path, "-c", cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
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
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
