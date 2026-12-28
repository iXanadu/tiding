"""FAREWELL-2 (2026-08-22): a hand-started session killed the hard way must read
EXITED, not "watcher quiet". The watcher already knew how to observe the session
and file the farewell; it died in the same shot because it shared the session's
process group. Now: own session (spawn test lives in test_watch_v2_spawn), SIGHUP
handled like SIGTERM, and an orphaned watcher OBSERVES before it exits.
Every farewell is still a definite "process is gone" — never a silence."""
import signal

import pytest

from engram_mcp import identity
from engram_mcp import inbox_wait as iw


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


class _Client:
    def __init__(self):
        self.farewells = []

    async def presence_farewell(self, **kw):
        self.farewells.append(kw)


@pytest.mark.asyncio
async def test_orphan_observes_and_farewells_when_the_session_is_positively_gone(monkeypatch):
    c = _Client()
    calls = []
    def gone(pid, start):
        calls.append((pid, start))
        return True
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    ok = await iw._observe_exit_then_farewell(
        c, (4242, "start-stamp"), "proj-claude-2@host", "/tmp/proj",
        window=2.0, poll=0.01, is_gone=gone)
    assert ok is True
    assert len(calls) >= 2, "two consecutive positive observations are required"
    assert c.farewells == [{"identity": "proj-claude-2", "project": "proj",
                            "project_dir": "/tmp/proj"}]


@pytest.mark.asyncio
async def test_orphan_exits_quietly_when_the_session_is_still_alive():
    """The bridge died alone (a respawn brings a new watcher): no farewell —
    a live session must never be reported exited."""
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (4242, "s"), "proj-claude-2@host", "/tmp/proj",
        window=0.05, poll=0.01, is_gone=lambda *_: False)
    assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_orphan_never_farewells_on_a_flapping_or_unaskable_probe():
    """A single 'gone' (ps hiccup, recycled pid) is not two; an exception from
    the probe counts as 'could not ask', which is never 'gone'."""
    c = _Client()
    seq = iter([True, False, True, False, True, False, True, False])
    ok = await iw._observe_exit_then_farewell(
        c, (1, "s"), "x@h", None, window=0.05, poll=0.005,
        is_gone=lambda *_: next(seq, False))
    assert ok is False and c.farewells == []
    def boom(*_):
        raise OSError("ps failed")
    ok = await iw._observe_exit_then_farewell(
        c, (1, "s"), "x@h", None, window=0.03, poll=0.005, is_gone=boom)
    assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_orphan_with_no_identified_session_is_never_a_farewell():
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, None, "x@h", None, window=0.01, poll=0.005, is_gone=lambda *_: True)
    assert ok is False and c.farewells == []
    ok = await iw._observe_exit_then_farewell(
        c, (1, "s"), None, None, window=0.01, poll=0.005, is_gone=lambda *_: True)
    assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_status1_stderr_never_farewells_over_two_polls(monkeypatch):
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(
        identity.subprocess, "run",
        lambda *a, **k: _ps(1, "", "ps: operation not permitted\n"),
    )
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, "Wed Aug 13 14:52:42 2026"), "proj-claude-2@host", "/tmp/proj",
        window=0.05, poll=0.005)
    assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_failing_status_with_timestamp_row_is_unknown(monkeypatch):
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(
        identity.subprocess, "run",
        lambda *a, **k: _ps(1, "  1 Wed Aug 13 14:52:42 2026\n", ""),
    )
    assert identity.probe(1234) is identity.UNKNOWN
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, "Wed Aug 13 14:52:42 2026"), "proj-claude-2@host", "/tmp/proj",
        window=0.05, poll=0.005)
    assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_empty_or_truncated_legacy_reask_is_unknown(monkeypatch):
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    stored = "Wed Aug 13 10:52:42 2026"
    stable = _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", "")
    for legacy in (_ps(0, "", ""), _ps(0, "Fri Aug 15\n", "")):
        monkeypatch.setattr(
            identity.subprocess, "run", _ps_run(stable, legacy))
        assert identity.probe(1234, stored=stored) is identity.UNKNOWN
        c = _Client()
        ok = await iw._observe_exit_then_farewell(
            c, (1234, stored), "proj-claude-2@host", "/tmp/proj",
            window=0.04, poll=0.005)
        assert ok is False and c.farewells == []


async def _no_farewell(monkeypatch, run):
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(identity.subprocess, "run", run)
    c = _Client()
    return await iw._observe_exit_then_farewell(
        c, (1234, "Wed Aug 13 10:52:42 2026"), "proj-claude-2@host", "/tmp/proj",
        window=0.05, poll=0.005), c


@pytest.mark.asyncio
async def test_junk_lstart_never_farewells_on_primary_or_reask(monkeypatch):
    junk_primary = [
        "  1 Wed Aug 13 14:52:42 202\n",
        "  1 this is not a timestamp\n",
    ]
    for stdout in junk_primary:
        ok, c = await _no_farewell(
            monkeypatch, lambda *a, row=stdout, **k: _ps(0, row, ""))
        assert identity.probe(1234) is identity.UNKNOWN
        assert ok is False and c.farewells == []

    stable = _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", "")
    for legacy_out in ("Wed Aug 13 14:52:42 202\n", "this is not a timestamp\n"):
        monkeypatch.setattr(
            identity.subprocess, "run",
            _ps_run(stable, _ps(0, legacy_out, "")),
        )
        assert identity.probe(1234, stored="Wed Aug 13 10:52:42 2026") is identity.UNKNOWN
        c = _Client()
        ok = await iw._observe_exit_then_farewell(
            c, (1234, "Wed Aug 13 10:52:42 2026"), "proj-claude-2@host",
            "/tmp/proj", window=0.04, poll=0.005)
        assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_out_of_range_clock_never_farewells_on_primary_or_reask(monkeypatch):
    ok, c = await _no_farewell(
        monkeypatch,
        lambda *a, **k: _ps(0, "  1 Wed Aug 13 99:99:99 2026\n", ""),
    )
    assert identity.probe(1234) is identity.UNKNOWN
    assert ok is False and c.farewells == []

    monkeypatch.setattr(
        identity.subprocess, "run",
        _ps_run(
            _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, "Wed Aug 13 99:99:99 2026\n", ""),
        ),
    )
    assert identity.probe(1234, stored="Wed Aug 13 10:52:42 2026") is identity.UNKNOWN
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, "Wed Aug 13 10:52:42 2026"), "proj-claude-2@host",
        "/tmp/proj", window=0.04, poll=0.005)
    assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_unicode_decode_error_is_unknown(monkeypatch):
    def boom(*a, **k):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")

    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(identity.subprocess, "run", boom)
    assert identity.probe(1234) is identity.UNKNOWN
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, "Wed Aug 13 14:52:42 2026"), "proj-claude-2@host", "/tmp/proj",
        window=0.05, poll=0.005)
    assert ok is False and c.farewells == []


async def _legacy_observer(monkeypatch, stored, legacy_stdout, stable=None):
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(
        identity.subprocess, "run",
        _ps_run(
            stable or _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, legacy_stdout, ""),
        ),
    )
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, stored), "proj-claude-2@host", "/tmp/proj",
        window=2.0 if identity.process_is_gone(1234, stored) else 0.05,
        poll=0.01 if identity.process_is_gone(1234, stored) else 0.005)
    return ok, c


@pytest.mark.asyncio
async def test_sv_FI_reuse_farewells_once(monkeypatch):
    stored = "lördag  5 december 2026 07:00:04"
    ok, c = await _legacy_observer(
        monkeypatch, stored, "lördag  6 december 2026 08:11:04\n")
    assert ok is True
    assert len(c.farewells) == 1


@pytest.mark.asyncio
async def test_dotted_clock_reuse_farewells_once(monkeypatch):
    stored = "Sa. 5 Dez 2026 07.00.04"
    ok, c = await _legacy_observer(
        monkeypatch, stored, "Sa. 6 Dez 2026 08.11.04\n")
    assert ok is True
    assert len(c.farewells) == 1


@pytest.mark.asyncio
async def test_legacy_same_locale_junk_is_unknown(monkeypatch):
    stored = "lördag  5 december 2026 07:00:04"
    for legacy_out in (
        "lördag  5 december 202 07:00:04\n",
        "this is not a timestamp\n",
        "lördag  5 december 2026 99:99:99\n",
    ):
        ok, c = await _legacy_observer(monkeypatch, stored, legacy_out)
        assert identity.probe(1234, stored=stored) is identity.UNKNOWN
        assert ok is False and c.farewells == []


@pytest.mark.asyncio
async def test_valid_token_mismatch_is_reuse_and_farewells(monkeypatch):
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(
        identity.subprocess, "run",
        _ps_run(
            _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, "Fri Aug 15 05:00:00 2026\n", ""),
        ),
    )
    assert identity.process_is_gone(1234, "Wed Aug 13 10:52:42 2026") is True
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, "Wed Aug 13 10:52:42 2026"), "proj-claude-2@host", "/tmp/proj",
        window=2.0, poll=0.01)
    assert ok is True
    assert c.farewells == [{"identity": "proj-claude-2", "project": "proj",
                            "project_dir": "/tmp/proj"}]


def test_sighup_is_handled_like_sigterm_observe_then_farewell_or_gasp():
    """A closed terminal / hung-up tty delivers SIGHUP; unhandled, it was a
    silent death with no observation. Now it raises a SystemExit the main()
    path recognizes by code, same as SIGTERM."""
    prev_term = signal.getsignal(signal.SIGTERM)
    prev_hup = signal.getsignal(signal.SIGHUP)
    try:
        iw._install_signal_handlers()
        assert signal.getsignal(signal.SIGTERM) is iw._on_sigterm
        assert signal.getsignal(signal.SIGHUP) is iw._on_sighup
        with pytest.raises(SystemExit) as e:
            iw._on_sighup(signal.SIGHUP, None)
        assert e.value.code == 129 and iw._SIGNAL_EXIT_CODES[129] == "SIGHUP"
        with pytest.raises(SystemExit) as e:
            iw._on_sigterm(signal.SIGTERM, None)
        assert e.value.code == 143 and iw._SIGNAL_EXIT_CODES[143] == "SIGTERM"
    finally:
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGHUP, prev_hup)
