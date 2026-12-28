"""The wake stream must survive its consumer (watch-claim v2 §Consumer,
corrected 2026-08-21).

Measured in production that morning: the session's Monitor reader died; the
next emit hit EPIPE; the watcher crashed (its gasp down the same dead pipe);
the supervisor's replacement blocked at open forever; the seat read `expired`
while the owner typed at a session that believed itself covered. These tests
pin the repaired contract: a detached reader is waited for again and the lost
line is re-sent; an orphaned watcher exits instead of blocking; the gasp tells
the agent to ATTACH, never to arm; the bridge banners a live session whose
stream is not covered.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time

import httpx
import pytest
import respx

from engram_mcp import inbox_wait as iw
from engram_mcp.client import MemoryClient


@pytest.fixture
def fifo(tmp_path, monkeypatch):
    path = str(tmp_path / "wake.fifo")
    os.mkfifo(path, 0o600)
    monkeypatch.setattr(iw, "_FIFO_PATH", path)
    monkeypatch.setattr(iw, "_FIFO_FD", None)
    monkeypatch.setattr(iw, "_FIFO_FILE", None)
    monkeypatch.setattr(iw, "_MIRROR_TO_STDOUT", False)  # leave pytest's fd 1 alone
    return path


def _read_line(fd: int, timeout: float = 5.0) -> str:
    buf = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            time.sleep(0.02)
            continue
        if chunk:
            buf += chunk
            if b"\n" in buf:
                return buf.decode()
        else:
            time.sleep(0.02)
    raise AssertionError(f"no line within {timeout}s; got {buf!r}")


def test_open_for_write_waits_for_a_reader_then_goes_blocking(fifo):
    got = {}
    def writer():
        got["f"] = iw._open_fifo_for_write(fifo)
    th = threading.Thread(target=writer); th.start()
    time.sleep(0.3)
    assert th.is_alive(), "open must not return before a reader exists (claim follows attach)"
    r = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    th.join(timeout=5); assert not th.is_alive()
    import fcntl
    assert not (fcntl.fcntl(got["f"].fileno(), fcntl.F_GETFL) & os.O_NONBLOCK), \
        "once attached the write end is blocking (a full pipe stalls, never drops)"
    got["f"].close(); os.close(r)


def test_emit_survives_consumer_detach_and_resends_the_lost_line(fifo):
    # attach reader #1, arm the write end the way _run does
    r1 = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    f = iw._open_fifo_for_write(fifo)
    iw._FIFO_FILE = f; iw._FIFO_FD = f.fileno()
    asyncio.run(iw._out('{"id":"inbox/1"}'))
    assert json.loads(_read_line(r1))["id"] == "inbox/1"

    # reader #1 dies (the Monitor cat-loop vanished). Next emit must NOT raise
    # and must NOT be lost: it blocks for reader #2 and re-sends.
    os.close(r1)
    done = threading.Event()
    def emit_two():
        asyncio.run(iw._out('{"id":"inbox/2"}'))
        done.set()
    th = threading.Thread(target=emit_two, daemon=True); th.start()
    time.sleep(0.5)
    assert not done.is_set(), "with no reader the emit waits (it does not crash)"
    r2 = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    assert done.wait(5), "emit completes once a new reader attaches"
    assert json.loads(_read_line(r2))["id"] == "inbox/2", "the line that hit EPIPE is re-sent"
    asyncio.run(iw._out('{"id":"inbox/3"}'))
    assert json.loads(_read_line(r2))["id"] == "inbox/3"
    os.close(r2)


@pytest.mark.parametrize("response", ["holder", "connection error", "slow fallback"])
@respx.mock(base_url="http://localhost:8920")
async def test_epipe_reports_detach_before_reattaching(
    respx_mock, fifo, monkeypatch, response,
):
    state = iw._WatchClaimState("seat")
    state.held = True
    monkeypatch.setattr(iw, "_ACTIVE_CLAIM", state)
    # The write error is evidence of detach and needs no platform reader scan.
    def unexpected_scan(_):
        pytest.fail("an EPIPE detach report must not count FIFO readers")

    monkeypatch.setattr(iw, "count_fifo_readers", unexpected_scan)
    events = []

    async def beat(request):
        payload = json.loads(request.content)
        if "reader_attached" in payload:
            assert payload["reader_attached"] is False
            assert iw._parse_ts(payload["reader_observed_at"]) is not None
            events.append("false beat")
            if response == "slow fallback":
                await asyncio.sleep(0.2)
                return httpx.Response(422, json={"detail": "unexpected field reader_attached"})
        else:
            events.append("legacy retry")
            await asyncio.sleep(10)
        if response == "connection error":
            raise httpx.ConnectError("unreachable")
        return httpx.Response(200, json={"verdict": "holder"})

    respx_mock.post("/session/watch/beat").mock(side_effect=beat)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    writer = iw._open_fifo_for_write(fifo)
    os.close(reader)
    monkeypatch.setattr(iw, "_FIFO_FILE", writer)
    monkeypatch.setattr(iw, "_FIFO_FD", writer.fileno())
    reattach = iw._reattach_fifo
    readers = []
    reattached_at = []

    def replace_reader():
        events.append("reattach")
        reattached_at.append(time.monotonic())
        readers.append(os.open(fifo, os.O_RDONLY | os.O_NONBLOCK))
        reattach()

    monkeypatch.setattr(iw, "_reattach_fifo", replace_reader)
    client = MemoryClient()
    try:
        start = time.monotonic()
        await iw._out('{"id":"inbox/1"}', client=client)
        expected = ["false beat"]
        if response == "slow fallback":
            expected.append("legacy retry")
        assert events == [*expected, "reattach"]
        assert reattached_at[0] - start < 1.1
        assert json.loads(_read_line(readers[0]))["id"] == "inbox/1"
        assert state.reader_beat_due()
    finally:
        await client.close()
        for fd in readers:
            os.close(fd)
        iw._FIFO_FILE.close()
        writer.close()


def test_open_for_write_exits_instead_of_orphaning(fifo, monkeypatch):
    monkeypatch.setattr(iw, "_orphaned", lambda: True)
    t0 = time.monotonic()
    with pytest.raises(SystemExit):
        iw._open_fifo_for_write(fifo)   # no reader will ever come
    assert time.monotonic() - t0 < 5


def test_dying_gasp_in_fifo_mode_says_attach_never_arm(fifo, capsys):
    r = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    f = iw._open_fifo_for_write(fifo)
    iw._FIFO_FILE = f; iw._FIFO_FD = f.fileno()
    iw._dying_gasp("test")
    obj = json.loads(_read_line(r))
    assert obj["event"] == "watcher-dying"
    assert "while IFS= read -r l;" in obj["command"] and "cat " not in obj["command"], obj
    assert "engram-inbox-wait" not in obj["command"]
    assert "do NOT launch engram-inbox-wait" in obj["action"]
    assert "dying — test" in capsys.readouterr().err
    # and with NOBODY listening the gasp must not block or raise
    os.close(r)
    t0 = time.monotonic()
    iw._dying_gasp("nobody home")
    assert time.monotonic() - t0 < 2


def test_dying_gasp_legacy_mode_says_do_not_rearm(capsys, monkeypatch):
    monkeypatch.setattr(iw, "_FIFO_PATH", None)
    iw._dying_gasp("legacy")
    obj = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert obj["command"] == "memory_status"
    assert "Do NOT re-arm" in obj["action"]


@pytest.mark.parametrize("provider", ["claude", "unknown"])
def test_bridge_banner_for_uncovered_manual_reader(monkeypatch, provider):
    from engram_mcp import server as srv
    monkeypatch.setitem(srv._WATCHER_SUP, "fifo", "/tmp/x.fifo")
    monkeypatch.setattr(srv, "resolve_provider", lambda: provider)
    for st in (None, "covered"):
        monkeypatch.setitem(srv._WATCH_STATE, "state", st)
        assert srv._wake_stream_banner() == ""
    monkeypatch.setitem(srv._WATCH_STATE, "state", "expired")
    monkeypatch.setitem(srv._WATCH_STATE, "seat", "proj-claude-2")
    b = srv._wake_stream_banner()
    assert b.startswith("⛔ WAKE STREAM NOT COVERED")
    assert "while IFS= read -r l;" in b and "/tmp/x.fifo" in b
    assert "Never launch engram-inbox-wait" in b
    # a harness without a background stream tool is never handed a command
    # that does not return
    monkeypatch.setattr(srv, "resolve_provider", lambda: "grok")
    assert srv._wake_stream_banner() == ""


@pytest.fixture
def covered_banner(monkeypatch):
    from unittest.mock import Mock
    from engram_mcp import server as srv

    monkeypatch.setattr(srv, "_WATCH_STATE", {"state": "covered", "seat": "test"})
    monkeypatch.setattr(srv, "_SHOWN_ONCE", set())
    monkeypatch.setitem(srv._WATCHER_SUP, "fifo", "/tmp/test.fifo")
    monkeypatch.setattr(srv, "resolve_provider", lambda: "claude")
    monkeypatch.delenv("ENGRAM_WAKE_BY_LAUNCHER", raising=False)
    clock = Mock(return_value=0)
    count = Mock(return_value=0)
    monkeypatch.setattr(srv.time, "monotonic", clock)
    monkeypatch.setattr(iw, "count_fifo_readers", count)
    return srv, clock, count


def test_covered_banner_after_two_zero_checks(covered_banner):
    srv, clock, count = covered_banner
    assert srv._wake_stream_banner() == ""
    clock.return_value = 59
    assert srv._wake_stream_banner() == ""
    clock.return_value = 60
    full = srv._wake_stream_banner()
    assert "store says covered, 0 readers on this box's FIFO" in full
    assert "Never launch engram-inbox-wait" in full
    short = srv._wake_stream_banner()
    assert "Never launch engram-inbox-wait" not in short
    assert srv._watcher_attach_command() in full and srv._watcher_attach_command() in short
    assert count.call_count == 2
    clock.return_value = 120
    count.return_value = 1
    assert srv._wake_stream_banner() == ""


def test_covered_banner_survives_unknown_count_until_reader_returns(covered_banner):
    srv, clock, count = covered_banner
    count.side_effect = [0, 0, None, 1]
    assert srv._wake_stream_banner() == ""
    clock.return_value = 60
    assert "WAKE STREAM NOT COVERED" in srv._wake_stream_banner()
    clock.return_value = 120
    assert "WAKE STREAM NOT COVERED" in srv._wake_stream_banner()
    assert srv._WATCH_STATE["zero_checks"] == 2
    clock.return_value = 180
    assert srv._wake_stream_banner() == ""


def test_covered_banner_unknown_does_not_advance_and_reader_resets(covered_banner):
    srv, clock, count = covered_banner
    count.side_effect = [None, 0, 1, 0, None]
    for clock.return_value in (0, 60, 120, 180, 240):
        assert srv._wake_stream_banner() == ""
    assert count.call_count == 5


@pytest.mark.parametrize("provider,launcher", [("codex", "0"), ("claude", "1")])
def test_covered_banner_skips_external_readers(covered_banner, monkeypatch, provider, launcher):
    srv, clock, count = covered_banner
    monkeypatch.setattr(srv, "resolve_provider", lambda: provider)
    monkeypatch.setenv("ENGRAM_WAKE_BY_LAUNCHER", launcher)
    for clock.return_value in (0, 60):
        assert srv._wake_stream_banner() == ""
    count.assert_not_called()
