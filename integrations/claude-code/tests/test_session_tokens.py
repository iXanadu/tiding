import json
import os
import stat

import httpx
import pytest

from engram_mcp import identity, inbox_wait, server, session_token
from engram_mcp.client import MemoryClient

CHILD = "engram_session." + "A" * 43
MACHINE = "fixture-machine-key"


@pytest.fixture
def sidecar_dir(tmp_path, monkeypatch):
    path = tmp_path / "seats"
    monkeypatch.setenv(identity.SEATS_DIR_ENV, str(path))
    monkeypatch.setenv(identity.SESSION_KEY_ENV, "fixture-session")
    monkeypatch.delenv("ENGRAM_WATCH_SESSION_KEY", raising=False)
    monkeypatch.delenv("ENGRAM_WATCH_SESSION_BOUND", raising=False)
    return path


def test_token_sidecar_is_private_from_creation_and_published_atomically(sidecar_dir, monkeypatch):
    real_replace = os.replace
    real_fsync = os.fsync
    synced = []

    def fsync(fd):
        assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
        synced.append(True)
        real_fsync(fd)

    def replace(src, dst, **fds):
        assert synced
        assert not (sidecar_dir / dst).exists()
        assert stat.S_IMODE(os.stat(src, dir_fd=fds["src_dir_fd"]).st_mode) == 0o600
        real_replace(src, dst, **fds)

    monkeypatch.setattr(session_token.os, "fsync", fsync)
    monkeypatch.setattr(session_token.os, "replace", replace)
    session_token.write_session_token("fixture-session", CHILD)
    assert stat.S_IMODE(sidecar_dir.stat().st_mode) == 0o700
    assert (sidecar_dir / "fixture-session.token").read_text() == CHILD
    assert not list(sidecar_dir.glob("*.token-tmp-*"))


def test_token_sidecar_refuses_file_and_directory_symlinks(sidecar_dir, tmp_path):
    sidecar_dir.mkdir(mode=0o700)
    target = tmp_path / "identity"
    target.write_text(MACHINE)
    target.chmod(0o600)
    (sidecar_dir / "fixture-session.token").symlink_to(target)
    with pytest.raises(OSError):
        session_token.write_session_token("fixture-session", CHILD)
    with pytest.raises(OSError):
        session_token.watcher_token_source(MACHINE)()
    assert target.read_text() == MACHINE

    real_dir = sidecar_dir.rename(tmp_path / "other-seats")
    sidecar_dir.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(OSError):
        session_token.write_session_token("other-session", CHILD)


@pytest.mark.asyncio
async def test_bound_watcher_uses_child_and_fails_closed_on_missing_or_invalid_sidecar(
    sidecar_dir, monkeypatch, respx_mock,
):
    monkeypatch.setenv("ENGRAM_WATCH_SESSION_KEY", "fixture-session")
    monkeypatch.setenv("ENGRAM_WATCH_SESSION_BOUND", "1")
    monkeypatch.setattr(inbox_wait.settings, "memory_api_token", MACHINE)
    monkeypatch.setattr(inbox_wait.settings, "memory_api_url", "http://example.test")
    poll = respx_mock.post("http://example.test/memory/wake/poll").respond(json={"wakes": []})
    client = inbox_wait._watcher_client()
    try:
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            await client.wake_poll(["seat"])
        session_token.write_session_token("fixture-session", CHILD)
        await client.wake_poll(["seat"])
        assert poll.calls.last.request.headers["Authorization"] == f"Bearer {CHILD}"
        path = sidecar_dir / "fixture-session.token"
        path.chmod(0o644)
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            await client.wake_poll(["seat"])
        path.chmod(0o600)
        path.write_text("malformed")
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            await client.wake_poll(["seat"])
        path.unlink()
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            await client.wake_poll(["seat"])
        assert poll.call_count == 1
    finally:
        await client.close()


def test_token_sweep_removes_dead_sidecars_and_keeps_live_sessions(sidecar_dir, monkeypatch):
    for name in ("dead", "live", "current"):
        session_token.write_session_token(name, CHILD)
    (sidecar_dir / "dead.proc").write_text("100 old")
    (sidecar_dir / "live.proc").write_text("101 new")
    monkeypatch.setattr(session_token, "process_is_gone", lambda pid, start: (pid, start) == (100, "old"))
    session_token.sweep_session_tokens(keep="current")
    assert not (sidecar_dir / "dead.token").exists()
    assert not (sidecar_dir / "dead.bound").exists()
    assert (sidecar_dir / "live.token").exists()
    assert (sidecar_dir / "current.token").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial", "issued"), [(MACHINE, CHILD), (CHILD, None), (MACHINE, None)],
                         ids=["mint-at-claim", "launcher-child", "setting-off"])
async def test_claim_switches_bridge_bearer_only_when_a_child_is_issued(
    sidecar_dir, tmp_path, monkeypatch, respx_mock, initial, issued,
):
    identity_path = tmp_path / "identity"
    identity_path.write_text(MACHINE)
    monkeypatch.setattr(server, "_SEAT_CLAIM_REPROBE_AT", None)
    monkeypatch.setattr(server, "_BOUND_WATCH_SESSION", False)
    monkeypatch.setattr(server, "_EXIT_NOTICE", {})
    monkeypatch.setattr(server, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(server, "_own_project", lambda: "sample")
    monkeypatch.setattr(server, "compute_identity", lambda _: ("sample-agent@host", []))
    monkeypatch.setattr(identity, "ASSIGNMENT", None)
    monkeypatch.setattr(identity, "ASSIGNMENT_REFUSAL", None)
    client = MemoryClient("http://example.test", initial)
    monkeypatch.setattr(server, "_client", client)
    claim = respx_mock.post("http://example.test/session/claim").respond(json={
        "seat": "sample-agent", **({"raw_token": issued} if issued else {}),
    })
    read = respx_mock.get("http://example.test/whoami").respond(json={"name": "sample"})
    try:
        await server._claim_seat(None)
        await client.whoami()
        assert claim.calls.last.request.headers["Authorization"] == f"Bearer {initial}"
        assert read.calls.last.request.headers["Authorization"] == f"Bearer {issued or initial}"
        monkeypatch.setattr(session_token, "discover_seat_file", lambda: None)
        assert session_token.watcher_token_source(initial)() == (issued or initial)
        assert identity_path.read_text() == MACHINE
        assert (sidecar_dir / "fixture-session.token").exists() == bool(issued)
        if issued:
            release = respx_mock.post("http://example.test/session/release").respond(
                json={"released": "sample-agent"},
            )
            await client.session_release("fixture-session", "sample", session_nonce="epoch")
            assert release.calls.last.request.headers["Authorization"] == f"Bearer {issued}"
            assert not (sidecar_dir / "fixture-session.token").exists()
            with pytest.raises(OSError):
                session_token.watcher_token_source(MACHINE)()
    finally:
        await client.close()


def test_mail_and_room_wake_lines_preserve_server_sender_binding(monkeypatch):
    emitted = []
    monkeypatch.setattr(inbox_wait, "_out", emitted.append)
    binding = {
        "from_principal": "principal", "from_parent_key_id": "parent-id",
        "from_child_key_id": "child-id", "from_seat": "bound-seat",
        "from_nonce": "occupancy-epoch", "from_project": "bound-project",
    }
    message = {"id": "record", "from_": "bound-seat", **binding}
    inbox_wait._emit(message)
    inbox_wait._emit_wake(message)
    for line in emitted:
        payload = json.loads(line)
        assert payload["from"] == "bound-seat"
        assert {name: payload[name] for name in binding} == binding
