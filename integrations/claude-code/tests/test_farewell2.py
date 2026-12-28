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
async def test_empty_legacy_reask_is_unknown(monkeypatch):
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    stored = "Wed Aug 13 10:52:42 2026"
    monkeypatch.setattr(
        identity.subprocess, "run",
        _ps_run(_ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""), _ps(0, "", "")),
    )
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
async def test_junk_lstart_never_farewells_on_primary(monkeypatch):
    junk_primary = [
        "  1 Wed Aug 13 14:52:42 202\n",
        "  1 this is not a timestamp\n",
    ]
    for stdout in junk_primary:
        ok, c = await _no_farewell(
            monkeypatch, lambda *a, row=stdout, **k: _ps(0, row, ""))
        assert identity.probe(1234) is identity.UNKNOWN
        assert ok is False and c.farewells == []

@pytest.mark.asyncio
async def test_out_of_range_clock_never_farewells_on_primary(monkeypatch):
    ok, c = await _no_farewell(
        monkeypatch,
        lambda *a, **k: _ps(0, "  1 Wed Aug 13 99:99:99 2026\n", ""),
    )
    assert identity.probe(1234) is identity.UNKNOWN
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


def _c40e4f0_legacy_token(stdout: str) -> str | None:
    parts = stdout.split()
    if not parts:
        return None
    return " ".join(parts[:5])


# Locale renderings used in this file. Historical tokens are join(split()[:5]).
_LEGACY_PARITY_ROWS = (
    ("Wed Aug 13 14:52:42 2026", "Wed Aug  13 14:52:42 2026\n"),
    ("Wed Aug 13 14:52:42 2026", "Wed Aug 13 14:52:42 2026 extra field\n"),
    ("lördag 5 december 2026 07:00:04", "lördag  5 december 2026 07:00:04 CET\n"),
    ("Sa. 5 Dez 2026 07.00.04", "Sa. 5 Dez 2026 07.00.04 MEZ\n"),
    ("Wed Aug 13 10:52:42 2026", "Fri Aug 15 05:00:00 2026\n"),
    ("juov 05 2026 07:00:04", "juov 05 2026 07:00:04\n"),
    ("juov 05 2026 07:00:04", "juov 06 2026 08:11:04\n"),
)


@pytest.mark.asyncio
async def test_double_spaced_c_percent_c_is_same_as_historical_token(monkeypatch):
    stored = "Wed Aug 13 14:52:42 2026"
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(
        identity.subprocess, "run",
        _ps_run(
            _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, "Wed Aug  13 14:52:42 2026\n", ""),
        ),
    )
    assert identity.process_is_gone(1234, stored) is False
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, stored), "proj-claude-2@host", "/tmp/proj",
        window=0.05, poll=0.005)
    assert ok is False and c.farewells == []


def test_legacy_parity_matches_c40e4f0_join_of_first_five(monkeypatch):
    stable = _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", "")
    for stored, stdout in _LEGACY_PARITY_ROWS:
        monkeypatch.setattr(
            identity.subprocess, "run",
            _ps_run(stable, _ps(0, stdout, "")),
        )
        token = _c40e4f0_legacy_token(stdout)
        assert token is not None
        result = identity.probe(1234, stored=stored)
        assert isinstance(result, identity.Same)
        assert result.legacy_token == token
        assert identity.process_is_gone(1234, stored) is (token != stored)


@pytest.mark.asyncio
async def test_four_field_locale_live_is_same_reuse_farewells_once(monkeypatch):
    stored = "juov 05 2026 07:00:04"
    monkeypatch.setattr(iw, "derive_project_name", lambda d: "proj")
    monkeypatch.setattr(
        identity.subprocess, "run",
        _ps_run(
            _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, "juov 05 2026 07:00:04\n", ""),
        ),
    )
    assert identity.process_is_gone(1234, stored) is False
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, stored), "proj-claude-2@host", "/tmp/proj",
        window=0.05, poll=0.005)
    assert ok is False and c.farewells == []

    monkeypatch.setattr(
        identity.subprocess, "run",
        _ps_run(
            _ps(0, "  1 Fri Aug 15 09:00:00 2026\n", ""),
            _ps(0, "juov 06 2026 08:11:04\n", ""),
        ),
    )
    assert identity.process_is_gone(1234, stored) is True
    c = _Client()
    ok = await iw._observe_exit_then_farewell(
        c, (1234, stored), "proj-claude-2@host", "/tmp/proj",
        window=2.0, poll=0.01)
    assert ok is True and len(c.farewells) == 1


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
