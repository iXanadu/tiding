"""EXIT-NOTICE-1 (2026-08-21): on a clean exit the bridge certifies its own
session's death, so a hand-started agent reads EXITED on the roster like an
Projalpha-spawned one — no skill, nothing for the agent to remember.

Measured the same day: the harness closes the bridge's stdin on /exit, the
MCP loop returns, atexit runs 0.1s later. These tests pin the hook's
contract: posts the LANE-4 certificate for the GRANTED seat with
cause="session-exit", graceful=True; never posts when no seat was ever held;
never raises.
"""

import pytest

from engram_mcp import client as client_mod
from engram_mcp import server as srv


@pytest.fixture
def captured(monkeypatch):
    calls = []

    def _fake_post(url, token, payload):
        calls.append((url, token, payload))
        return True

    monkeypatch.setattr(srv, "_post_exit_notice_sync", _fake_post)
    monkeypatch.setattr(srv.settings, "memory_api_token", "engram_test")
    monkeypatch.setattr(srv.settings, "memory_api_url", "http://store.test:8920")
    return calls


def test_exit_notice_posts_certificate_for_granted_seat(captured, monkeypatch):
    import os
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {
        "session_key": "auto-claude-abc123", "seat": "proj-claude-3",
        "lane": "proj-claude", "project": "proj", "provider": "claude",
        "host": "hosta", "pid": os.getpid(),
    })
    srv._exit_notice()
    assert len(captured) == 1
    url, token, payload = captured[0]
    assert url == "http://store.test:8920" and token == "engram_test"
    assert payload["session_key"] == "auto-claude-abc123"
    assert payload["seat"] == "proj-claude-3"           # the GRANTED seat, ordinal kept
    assert payload["lane"] == "proj-claude"
    assert payload["project"] == "proj"
    assert payload["provider"] == "claude"
    assert payload["host"] == "hosta"
    assert payload["cause"] == "session-exit"
    assert payload["graceful"] is True
    assert payload["session_nonce"] == srv._SESSION_NONCE
    assert payload["died_at"].endswith("+00:00") or payload["died_at"].endswith("Z")


def test_no_seat_no_notice(captured, monkeypatch):
    # never seated (store unreachable all session, or claims refused) → nothing
    # to certify, and the hook must not INVENT a seat to certify
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {})
    srv._exit_notice()
    assert captured == []
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {"seat": "proj-claude-3"})  # no key
    srv._exit_notice()
    assert captured == []


def test_no_token_no_notice(captured, monkeypatch):
    monkeypatch.setattr(srv.settings, "memory_api_token", "")
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {
        "session_key": "k", "seat": "proj-claude-3", "project": "proj",
    })
    srv._exit_notice()
    assert captured == []


def test_exit_notice_never_raises(monkeypatch):
    def _boom(url, token, payload):
        raise RuntimeError("store down")

    monkeypatch.setattr(srv, "_post_exit_notice_sync", _boom)
    monkeypatch.setattr(srv.settings, "memory_api_token", "engram_test")
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {
        "session_key": "k", "seat": "proj-claude-3", "project": "proj",
    })
    srv._exit_notice()  # must not raise — a goodbye never breaks a clean exit


def test_exit_hook_is_registered_to_run_before_watcher_kill():
    # atexit is LIFO: registered AFTER _kill_watcher_child means it runs FIRST,
    # so the notice posts while the process is still fully alive.
    import atexit
    # atexit has no public registry; assert by source order instead.
    import inspect
    src = inspect.getsource(srv)
    assert src.index("_atexit.register(_kill_watcher_child)") < src.index("_atexit.register(_exit_notice)")


def test_pid_guard_blocks_a_different_pid(captured, monkeypatch):
    # A fork child / inheriting subprocess reaches atexit with the parent's
    # _EXIT_NOTICE but its own pid. It must NOT certify the parent's live seat.
    import os
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {
        "session_key": "claude-ab-claude-engram", "seat": "engram-claude-8",
        "project": "engram", "pid": os.getpid() + 100000,  # not this process
    })
    srv._exit_notice()
    assert captured == [], "a foreign pid must not file a death certificate"


def test_pid_guard_allows_the_claiming_pid(captured, monkeypatch):
    import os
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {
        "session_key": "k", "seat": "engram-claude-8", "project": "engram",
        "pid": os.getpid(),
    })
    srv._exit_notice()
    assert len(captured) == 1


def test_pid_guard_missing_pid_is_failsafe_skip(captured, monkeypatch):
    # An older stash with no pid recorded → skip rather than risk a false cert.
    monkeypatch.setattr(srv, "_EXIT_NOTICE", {
        "session_key": "k", "seat": "engram-claude-8", "project": "engram",
    })
    srv._exit_notice()
    assert captured == []


def test_exit_notice_uses_granted_seat_and_normalized_machine(mock_api, monkeypatch):
    monkeypatch.setattr(client_mod.socket, "gethostname", lambda: "Worker-Host.example")
    monkeypatch.setattr(client_mod, "resolve_session_identity", lambda _: "other-seat@worker-host")
    route = mock_api.post("/session/death").respond(200)

    assert srv._post_exit_notice_sync("http://localhost:8920", "", {"seat": "worker-1"})
    headers = route.calls.last.request.headers
    assert headers["X-Engram-Seat"] == "worker-1"
    assert headers["X-Engram-Machine"] == "worker-host"
    assert "Authorization" not in headers


@pytest.mark.asyncio
async def test_exit_notice_matches_regular_bridge_identity_headers(mock_api, monkeypatch):
    monkeypatch.setattr(client_mod, "resolve_session_identity", lambda _: "worker-1@worker-host")
    regular = mock_api.get("/health").respond(200, json={})
    exit_notice = mock_api.post("/session/death").respond(200)
    url = "http://localhost:8920"
    token = "engram_test"
    client = client_mod.MemoryClient(url, token)
    try:
        await client.health()
        assert srv._post_exit_notice_sync(url, token, {"seat": "worker-1"})
    finally:
        await client.close()

    for header in ("X-Engram-Seat", "X-Engram-Machine", "Authorization"):
        assert exit_notice.calls.last.request.headers[header] == regular.calls.last.request.headers[header]
