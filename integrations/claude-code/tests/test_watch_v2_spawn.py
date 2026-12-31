"""watch-claim v2 step 2: the bridge-owned watcher spawn path.

These tests exercise the code that 360 green tests just proved they DON'T:
a missing `import sys` sat in the supervisor unnoticed because nothing ran
it. Import checks prove parsing; only execution proves execution.
"""

import asyncio
import os
import stat
import sys

import pytest

import engram_mcp.server as server
from engram_mcp.inbox_wait import EXIT_DISPLACED, _WatchClaimState, _open_fifo_for_write


def test_supervisor_references_resolve():
    """Every name the supervisor touches must exist at module scope — the
    exact defect found here (sys.executable, no import sys) survives import
    and the full suite, then NameErrors on first real spawn."""
    import inspect
    src = inspect.getsource(server._watcher_supervisor_thread)
    cmd_src = inspect.getsource(server._watcher_command)
    ns = vars(server)
    for name in ("sys", "os", "resolve_session_key"):
        assert name in ns, f"supervisor uses {name} but module doesn't bind it"
    assert "_watcher_command" in src
    assert "sys.executable" in cmd_src  # the line that was dead code
    assert "os.readlink" not in cmd_src
    assert "os.path.realpath" not in cmd_src


def test_fifo_open_blocks_until_reader_attaches(tmp_path):
    """The load-bearing ordering: claim follows attach, because the open
    cannot return before a reader exists. If this ever stops blocking, a
    FIFO nobody tails could claim coverage — F4 with extra steps."""
    import threading, time as _t
    fifo = str(tmp_path / "wake.fifo")
    opened = threading.Event()

    def writer():
        f = _open_fifo_for_write(fifo)
        opened.set()
        f.close()

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    _t.sleep(0.5)
    assert not opened.is_set(), (
        "open-for-write returned with NO reader attached — the claim-after-"
        "attach guarantee just silently vanished"
    )
    # attach a reader; the writer must now unblock
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    assert opened.wait(timeout=5), "writer never unblocked after attach"
    os.close(fd)
    assert stat.S_ISFIFO(os.stat(fifo).st_mode)


@pytest.mark.asyncio
async def test_claim_state_retries_on_held_and_stops_on_partial():
    """K1 / WATCH-RECLAIM-1 F2: held → retry in-process within expiry (never
    exit-and-respawn). F10: partial → unretryable exit code."""
    calls = []

    class FakeClient:
        def __init__(self, verdicts):
            self.verdicts = list(verdicts)

        async def watch_claim(self, **kw):
            calls.append(kw)
            v = self.verdicts.pop(0)
            if v == "held":
                return {"verdict": "held", "retry_after_seconds": 0.01,
                        "holder_armed_by": "ab"}
            if v == "partial":
                return {"verdict": "partial-refused", "reason": "no seat in set"}
            return {"verdict": "granted"}

    st = _WatchClaimState("proj-claude-2")
    rc = await st.acquire(FakeClient(["held", "held", "granted"]), "/tmp", ["proj-claude-2"])
    assert rc is None and st.held and len(calls) == 3, "held did not retry to grant"

    st2 = _WatchClaimState("proj-claude-2")
    rc2 = await st2.acquire(FakeClient(["partial"]), "/tmp", ["proj"])
    from engram_mcp.inbox_wait import EXIT_PARTIAL_CLAIM
    assert rc2 == EXIT_PARTIAL_CLAIM and not st2.held


@pytest.mark.asyncio
async def test_unseated_claim_exits_quietly_on_first_response(capsys):
    from engram_mcp.inbox_wait import EXIT_UNSEATED
    from engram_mcp.server import next_watcher_respawn

    class UnseatedClient:
        calls = 0

        async def watch_claim(self, **kwargs):
            self.calls += 1
            assert self.calls == 1
            return {"verdict": "unseated-refused", "code": "watch_claim_unseated"}

    client = UnseatedClient()
    state = _WatchClaimState("proj-claude-2")
    code = await state.acquire(client, "/tmp", ["proj-claude-2"])
    assert code == EXIT_UNSEATED
    assert client.calls == 1
    assert not state.held
    assert capsys.readouterr().err == ""
    assert next_watcher_respawn(code, 0)[0] == 300


@pytest.mark.asyncio
async def test_claim_api_unreachable_exits_displaced():
    class DeadClient:
        async def watch_claim(self, **kw):
            raise ConnectionError("store is sick")

    st = _WatchClaimState("proj-claude-2")
    rc = await st.acquire(DeadClient(), "/tmp", ["proj-claude-2"])
    assert rc == EXIT_DISPLACED and not st.held


@pytest.mark.asyncio
async def test_beat_distinguishes_holder_displaced_and_unknown():
    class C:
        def __init__(self, r):
            self.r = r

        async def watch_beat(self, *a, **kw):
            if isinstance(self.r, Exception):
                raise self.r
            return self.r

    st = _WatchClaimState("s")
    st.held = True
    assert await st.beat(C({"verdict": "holder"})) == "holder"
    assert await st.beat(C({"verdict": "displaced"})) == "displaced"
    assert await st.beat(C(ConnectionError("blip"))) == "unknown"


def _stream_probe(cmd: str, fifo: str, process_group, timeout: float = 3.0) -> str:
    """Run `cmd` (the hinted consumer) against `fifo` while a writer HOLDS the
    FIFO open, write two lines, and return what the consumer emitted within
    `timeout`. A consumer that only prints at writer-EOF returns ''."""
    import errno
    import subprocess
    import time
    with process_group(
        ["sh", "-c", cmd], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as exc:
                if exc.errno != errno.ENXIO:
                    raise
                assert time.monotonic() < deadline, "consumer never opened the FIFO"
                time.sleep(0.05)
        with os.fdopen(fd, "w", buffering=1) as w:
            w.write("wake-1\n"); w.write("wake-2\n")
            got = b""
            deadline = time.monotonic() + timeout
            os.set_blocking(proc.stdout.fileno(), False)
            while time.monotonic() < deadline and b"wake-2" not in got:
                try:
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if chunk:
                        got += chunk
                        continue
                except BlockingIOError:
                    pass
                time.sleep(0.05)
            return got.decode()


def test_watcher_attach_command_streams_live(tmp_path, monkeypatch, process_group):
    """The command memory_status hands the agent must emit each wake AS IT
    LANDS while the watcher (the writer) is alive. `tail -F` does not: on a
    FIFO it reads to EOF before printing, EOF never comes while the watcher
    lives, so the seat read `covered` and the session was deaf
    (owner-found, 2026-08-21). This runs the hinted command for real."""
    fifo = str(tmp_path / "wake.fifo")
    os.mkfifo(fifo, 0o600)
    monkeypatch.setitem(server._WATCHER_SUP, "fifo", fifo)
    cmd = server._watcher_attach_command()
    assert cmd and fifo in cmd
    got = _stream_probe(cmd, fifo, process_group)
    assert "wake-1" in got and "wake-2" in got, (
        f"hinted consumer {cmd!r} emitted {got!r} while the writer was alive — "
        "a covered seat whose wakes never reach the session")


def test_tail_on_a_fifo_is_deaf_until_writer_eof(tmp_path, process_group):
    """The negative control: this is WHY the hint is not tail. If a platform
    ever makes tail stream a live FIFO, this goes red and the comment in
    _watcher_attach_command can be revisited — until then it documents the
    measured failure."""
    fifo = str(tmp_path / "wake.fifo")
    os.mkfifo(fifo, 0o600)
    got = _stream_probe(f"exec tail -F {fifo}", fifo, process_group, timeout=1.5)
    assert got == "", f"tail -F streamed a live FIFO here: {got!r}"


@pytest.mark.asyncio
async def test_release_on_exit_gives_the_watch_back_once():
    """WATCH-CLAIM-4(c), wild specimen 2026-08-21: a watcher that died with
    the session (restart) left its claim held; the successor sat `held` until
    expiry. release() must POST once, flip held, clear the active record, and
    be idempotent; a not-held state must not POST at all."""
    import engram_mcp.inbox_wait as iw
    released = []

    class FakeClient:
        async def watch_claim(self, **kw):
            return {"verdict": "granted"}

        async def watch_release(self, seat, nonce):
            released.append((seat, nonce))
            return {"verdict": "released"}

    st = _WatchClaimState("proj-claude-2")
    assert await st.acquire(FakeClient(), "/tmp", ["proj-claude-2"]) is None
    assert st.held and iw._ACTIVE_CLAIM is st

    assert await st.release(FakeClient()) is True
    assert released == [("proj-claude-2", st.nonce)]
    assert not st.held and iw._ACTIVE_CLAIM is None
    assert await st.release(FakeClient()) is False and len(released) == 1

    # not-held (never granted / unheld mode) never POSTs
    st2 = _WatchClaimState("proj-claude-3")
    assert await st2.release(FakeClient()) is False and len(released) == 1


def test_release_after_signal_uses_a_fresh_loop(monkeypatch):
    """The SIGTERM path runs after asyncio.run() has torn the loop down —
    _release_after_signal must still POST the release (fresh loop), and be a
    no-op when nothing is held."""
    import engram_mcp.inbox_wait as iw
    released = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def watch_release(self, seat, nonce):
            released.append((seat, nonce))
            return {"verdict": "released"}

        async def close(self):
            pass

    monkeypatch.setattr(iw, "MemoryClient", FakeClient)
    st = _WatchClaimState("proj-claude-9")
    st.held = True
    monkeypatch.setattr(iw, "_ACTIVE_CLAIM", st)
    iw._release_after_signal()
    assert released == [("proj-claude-9", st.nonce)] and not st.held
    iw._release_after_signal()          # idempotent, nothing held now
    assert len(released) == 1



@pytest.mark.asyncio
async def test_failed_beat_and_recovery_log_once(capsys):
    """Log one failure per outage and log recovery on the next holder verdict."""
    class C:
        def __init__(self, r):
            self.r = r

        async def watch_beat(self, *a, **kw):
            if isinstance(self.r, Exception):
                raise self.r
            return self.r

    st = _WatchClaimState("s")
    st.held = True

    assert await st.beat(C(ConnectionError("blip"))) == "unknown"
    assert await st.beat(C(ConnectionError("blip"))) == "unknown"  # still down
    assert await st.beat(C({"verdict": "holder"})) == "holder"     # recovered
    err = capsys.readouterr().err
    assert err.count("watch beat failed — coverage unconfirmed") == 1
    assert err.count("watch beat recovered") == 1


@pytest.mark.asyncio
async def test_steady_holder_beats_log_nothing(capsys):
    class C:
        async def watch_beat(self, *a, **kw):
            return {"verdict": "holder"}

    st = _WatchClaimState("s")
    st.held = True
    for _ in range(3):
        assert await st.beat(C()) == "holder"
    err = capsys.readouterr().err
    assert not err


@pytest.mark.asyncio
async def test_watcher_sends_the_bridges_seat_nonce_so_the_claim_follows_the_seat(monkeypatch):
    """WATCH-CLAIM-4(b): the bridge hands its spawned watcher ENGRAM_SEAT_NONCE
    (the seat register's per-process nonce); the watcher sends it as
    seat_nonce on every claim. Absent → None (hand-launched watcher, old
    rules)."""
    calls = []

    class FakeClient:
        async def watch_claim(self, **kw):
            calls.append(kw)
            return {"verdict": "granted", "stolen": True,
                    "displaced_reason": "claim-follows-seat"}

    monkeypatch.setenv("ENGRAM_SEAT_NONCE", "abc123nonce")
    st = _WatchClaimState("proj-claude-2")
    assert st.seat_nonce == "abc123nonce"
    assert await st.acquire(FakeClient(), "/tmp", ["proj-claude-2"]) is None
    assert calls and calls[-1]["seat_nonce"] == "abc123nonce"

    monkeypatch.delenv("ENGRAM_SEAT_NONCE", raising=False)
    st2 = _WatchClaimState("proj-claude-2")
    assert st2.seat_nonce is None
    await st2.acquire(FakeClient(), "/tmp", ["proj-claude-2"])
    assert calls[-1]["seat_nonce"] is None


def test_spawned_watcher_env_carries_seat_and_dead_child_nonces(monkeypatch, tmp_path):
    """Only a respawn after confirmed exit carries the preceding child nonce."""
    import subprocess
    import time as _t
    import engram_mcp.server as srv
    captured = {}
    children = []

    real_popen = subprocess.Popen

    class ExitedChild:
        returncode = -9

        def poll(self):
            return self.returncode

    def fake_popen(cmd, **kw):
        if not (isinstance(cmd, list) and "engram_mcp.inbox_wait" in cmd):
            return real_popen(cmd, **kw)  # anything else (ps probes) runs for real
        captured["cmd"] = cmd
        captured["env"] = kw.get("env")
        captured["start_new_session"] = kw.get("start_new_session")
        children.append(kw["env"])
        if len(children) == 2:
            raise KeyboardInterrupt
        return ExitedChild()

    delays = []

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(_t, "sleep", delays.append)
    monkeypatch.setattr(srv, "_WATCHER_SUP", {})
    monkeypatch.setattr(srv, "_wake_state_dir", lambda: str(tmp_path))
    monkeypatch.setattr(srv, "resolve_session_key", lambda: "testkey-spawn-env")
    with pytest.raises(KeyboardInterrupt):
        srv._watcher_supervisor_thread(str(tmp_path))
    assert captured["env"] is not None, "Popen was not given an env"
    assert captured["env"]["ENGRAM_SEAT_NONCE"] == srv._SESSION_NONCE
    assert captured["env"]["PATH"] == os.environ["PATH"]  # inherited, not replaced
    first, successor = children
    assert first["ENGRAM_WATCH_PREDECESSOR_NONCE"] == ""
    assert successor["ENGRAM_WATCH_PREDECESSOR_NONCE"] == first["ENGRAM_WATCH_NONCE"]
    assert successor["ENGRAM_WATCH_NONCE"] != first["ENGRAM_WATCH_NONCE"]
    assert delays == [5.0]
    assert "--claim" in captured["cmd"]
    # FAREWELL-2: the watcher runs in its OWN session, so a force-quit aimed
    # at the session's process group cannot take it down before it observes
    # and reports the exit. Graceful stop still terminates it by PID.
    assert captured["start_new_session"] is True


def test_wake_by_launcher_flag_reads_env(monkeypatch):
    """CODEX-WAKE-NOISE-1: a launcher that delivers wakes itself sets
    ENGRAM_WAKE_BY_LAUNCHER, and memory_status names launcher delivery
    instead of NOT COVERED (which sent 58 identical reports to engram)."""
    from engram_mcp import server as srv
    monkeypatch.delenv("ENGRAM_WAKE_BY_LAUNCHER", raising=False)
    assert srv._wake_by_launcher() is False
    for v in ("1", "true", "YES", " on "):
        monkeypatch.setenv("ENGRAM_WAKE_BY_LAUNCHER", v)
        assert srv._wake_by_launcher() is True
    for v in ("", "0", "false", "off"):
        monkeypatch.setenv("ENGRAM_WAKE_BY_LAUNCHER", v)
        assert srv._wake_by_launcher() is False


@pytest.mark.asyncio
async def test_held_retries_in_process_then_claims_when_free(capsys):
    """WATCH-RECLAIM-1 F2: A holds; B retries in this process (FIFO stays).
    When A expires, the next attempt is GRANTED — within expiry, not 6–30 min."""
    calls = []

    class FakeClient:
        def __init__(self, verdicts):
            self.verdicts = list(verdicts)

        async def watch_claim(self, **kw):
            calls.append(kw)
            v = self.verdicts.pop(0)
            if v == "held":
                return {"verdict": "held", "retry_after_seconds": 0.01,
                        "holder_armed_by": "bridge"}
            return {"verdict": "granted"}

        async def watch_beat(self, *a, **kw):
            return {"verdict": "holder"}

    b = _WatchClaimState("proj-claude-2")
    rc = await b.acquire(FakeClient(["held", "granted"]), "/tmp", ["proj-claude-2"])
    assert rc is None and b.held and len(calls) == 2
    err = capsys.readouterr().err
    assert "re-claiming in" in err and "FIFO stays attached" in err
    assert await b.beat(FakeClient([])) == "holder"


def test_displaced_supervisor_delay_is_one_expiry_not_minutes():
    """WATCH-RECLAIM-1 F2: if the child still exits DISPLACED, wait 150s
    (claim expiry), never a 6/12/30 minute ladder."""
    from engram_mcp.server import next_watcher_respawn

    d1, _, _ = next_watcher_respawn(rc=4, lived=3.0, displaced_failures=0, crash_backoff=5.0)
    d2, _, _ = next_watcher_respawn(rc=4, lived=3.0, displaced_failures=4, crash_backoff=5.0)
    d3, _, _ = next_watcher_respawn(rc=4, lived=180.0, displaced_failures=4, crash_backoff=5.0)
    assert d1 == d2 == d3 == 150.0


def test_partial_after_hold_is_handover_not_crash_backoff():
    from engram_mcp.server import next_watcher_respawn

    delay, failures, backoff = next_watcher_respawn(
        rc=5, lived=3.0, displaced_failures=0, crash_backoff=5.0)
    assert delay is None and failures == 0 and backoff == 5.0
    first, _, first_backoff = next_watcher_respawn(rc=6, lived=0.2, crash_backoff=5.0)
    assert first == 300.0 and first_backoff == 5.0


def test_supervisor_fast_confirmed_handover_has_no_retry():
    from engram_mcp.server import next_watcher_respawn

    delay, failures, backoff = next_watcher_respawn(
        rc=5, lived=1.0, displaced_failures=0, crash_backoff=5.0)
    assert delay is None and failures == 0 and backoff == 5.0


def test_fifo_reader_probe_sees_absence_and_presence(tmp_path):
    """FALSE-COVERED-1: the watcher must learn a reader is gone WITHOUT
    waiting for an emit to EPIPE — a quiet seat otherwise beats `covered`
    while deaf. The probe must not EOF a live reader either."""
    from engram_mcp.inbox_wait import _fifo_has_reader
    fifo = str(tmp_path / "wake.fifo")
    os.mkfifo(fifo, 0o600)
    assert _fifo_has_reader(fifo) is False          # nobody reading
    r = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)  # a reader attaches
    w = os.open(fifo, os.O_WRONLY)                  # the watcher's write end
    try:
        assert _fifo_has_reader(fifo) is True
        assert _fifo_has_reader(fifo) is True       # probing twice is harmless
        os.write(w, b"wake\n")
        assert os.read(r, 64) == b"wake\n"          # reader not EOF'd by probes
    finally:
        os.close(w)
        os.close(r)
    assert _fifo_has_reader(fifo) is False          # reader gone again
    assert _fifo_has_reader(None) is True           # not in FIFO mode


def test_managed_watcher_uses_isolated_physical_python(monkeypatch):
    monkeypatch.setattr(server, "_managed_bridge_build", lambda: True)
    frozen = "/release/cc-memory-3.12-abc/bin/python"
    monkeypatch.setattr(server.sys, "executable", frozen)
    cmd = server._watcher_command("/proj", "/tmp/wake.fifo")
    assert cmd[0] == frozen
    assert cmd[1] == "-I"
    assert cmd[2:4] == ["-m", "engram_mcp.inbox_wait"]
    assert "--fifo" in cmd and "/tmp/wake.fifo" in cmd
    assert "--claim" in cmd


def test_dev_watcher_keeps_unisolated_module_form(monkeypatch):
    monkeypatch.setattr(server, "_managed_bridge_build", lambda: False)
    cmd = server._watcher_command("/proj", "/tmp/wake.fifo")
    assert cmd[0] == sys.executable
    assert "-I" not in cmd
    assert cmd[1:3] == ["-m", "engram_mcp.inbox_wait"]


def test_watcher_cmd_does_not_reread_current_after_selector_flip(
    tmp_path, monkeypatch
):
    """A parent already running on A must respawn its watcher on A's python
    after current flips to B — never by re-resolving the selector."""
    monkeypatch.setattr(server, "_managed_bridge_build", lambda: True)
    frozen = str(tmp_path / "A" / "bin" / "python")
    monkeypatch.setattr(server.sys, "executable", frozen)
    first = server._watcher_command("/p", "/f")
    (tmp_path / "engram-bridge").mkdir()
    (tmp_path / "engram-bridge" / "current").symlink_to(tmp_path / "B")
    monkeypatch.setenv("PYENV_ROOT", str(tmp_path))
    second = server._watcher_command("/p", "/f")
    assert first == second
    assert first[0] == frozen
    assert first[1] == "-I"
