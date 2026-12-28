import asyncio
import json
import os
import stat
import time

import httpx
import pytest

from engram_mcp import identity, inbox_wait, server, session_token
from engram_mcp.client import MemoryClient

CHILD = "engram_session." + "A" * 43
SUCCESSOR = "engram_session." + "B" * 42 + "A"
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
        marker = (sidecar_dir / dst).with_suffix(".bound").stat()
        assert stat.S_IMODE(marker.st_mode) == 0o600
        assert marker.st_mtime_ns == os.stat(src, dir_fd=fds["src_dir_fd"]).st_mtime_ns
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

    (sidecar_dir / "fixture-session.token").unlink()
    (sidecar_dir / "fixture-session.bound").symlink_to(target)
    with pytest.raises(OSError):
        session_token.write_session_token("fixture-session", CHILD)
    assert not (sidecar_dir / "fixture-session.token").exists()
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
    claim = respx_mock.post("http://example.test/session/watch/claim").respond(
        json={"verdict": "granted"},
    )
    poll = respx_mock.post("http://example.test/memory/wake/poll").respond(json={"wakes": []})
    client = inbox_wait._watcher_client()
    try:
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            await client.watch_claim("seat", "watch-nonce", "bridge", "", ["seat"])
        session_token.write_session_token("fixture-session", CHILD)
        await client.watch_claim("seat", "watch-nonce", "bridge", "", ["seat"])
        await client.wake_poll(["seat"])
        assert claim.call_count == 1
        assert claim.calls.last.request.headers["Authorization"] == f"Bearer {CHILD}"
        assert poll.calls.last.request.headers["Authorization"] == f"Bearer {CHILD}"
        path = sidecar_dir / "fixture-session.token"
        path.chmod(0o644)
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            await client.watch_claim("seat", "watch-nonce", "bridge", "", ["seat"])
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


def _age_sidecars(directory, stem, *, token_days, marker_days):
    now = time.time_ns()
    for suffix, days in (("token", token_days), ("bound", marker_days)):
        timestamp = now - days * 86400 * 1_000_000_000
        os.utime(directory / f"{stem}.{suffix}", ns=(timestamp, timestamp))


@pytest.mark.parametrize("has_dead_process", [False, True], ids=["no-process", "dead-process"])
def test_token_sweep_removes_stale_pairs_and_keeps_live_and_current(
    sidecar_dir, monkeypatch, has_dead_process,
):
    for name in ("dead", "live", "current"):
        session_token.write_session_token(name, CHILD)
        _age_sidecars(sidecar_dir, name, token_days=8, marker_days=8)
    if has_dead_process:
        (sidecar_dir / "dead.proc").write_text("100 old")
    (sidecar_dir / "live.proc").write_text("101 new")
    monkeypatch.setattr(session_token, "process_is_gone", lambda pid, start: (pid, start) == (100, "old"))
    session_token.sweep_session_tokens(keep="current")
    for suffix in ("token", "bound"):
        assert not (sidecar_dir / f"dead.{suffix}").exists()
        assert (sidecar_dir / f"live.{suffix}").exists()
        assert (sidecar_dir / f"current.{suffix}").exists()


def test_successor_publish_refreshes_marker_and_survives_sweep(sidecar_dir):
    session_token.write_session_token("reused", CHILD)
    _age_sidecars(sidecar_dir, "reused", token_days=8, marker_days=8)
    session_token.remove_session_token("reused", CHILD)
    marker = sidecar_dir / "reused.bound"
    old_stamp = marker.stat().st_mtime_ns

    session_token.write_session_token("reused", SUCCESSOR)
    session_token.remove_session_token("reused", CHILD)
    session_token.sweep_session_tokens(keep="other")

    token = sidecar_dir / "reused.token"
    assert token.read_text() == SUCCESSOR
    assert marker.stat().st_mtime_ns == token.stat().st_mtime_ns > old_stamp


@pytest.mark.parametrize(
    ("token_days", "marker_days", "has_dead_process"),
    [(0, 8, False), (0, 8, True), (8, 9, False), (8, 0, False), (0, 0, True)],
    ids=["fresh-successor", "fresh-successor-dead-process", "newer-stale-token",
         "fresh-marker", "fresh-pair-dead-process"],
)
def test_token_sweep_keeps_fresh_or_newer_sidecars(
    sidecar_dir, monkeypatch, token_days, marker_days, has_dead_process,
):
    session_token.write_session_token("reused", CHILD)
    _age_sidecars(sidecar_dir, "reused", token_days=token_days, marker_days=marker_days)
    if has_dead_process:
        (sidecar_dir / "reused.proc").write_text("100 old")
        monkeypatch.setattr(session_token, "process_is_gone", lambda *_: True)

    session_token.sweep_session_tokens(keep="other")

    assert (sidecar_dir / "reused.token").read_text() == CHILD
    assert (sidecar_dir / "reused.bound").exists()


def test_token_sweep_rechecks_pair_after_concurrent_publish(sidecar_dir, monkeypatch):
    session_token.write_session_token("reused", CHILD)
    _age_sidecars(sidecar_dir, "reused", token_days=8, marker_days=8)
    (sidecar_dir / "reused.proc").write_text("100 old")

    def publish_successor(pid, start):
        assert (pid, start) == (100, "old")
        session_token.write_session_token("reused", SUCCESSOR)
        return True

    monkeypatch.setattr(session_token, "process_is_gone", publish_successor)
    session_token.sweep_session_tokens(keep="other")

    assert (sidecar_dir / "reused.token").read_text() == SUCCESSOR
    assert (sidecar_dir / "reused.bound").exists()


@pytest.fixture
def fresh_bridge(sidecar_dir, monkeypatch):
    monkeypatch.setattr(server, "_LAUNCHER_SEAT", None)
    monkeypatch.setattr(server, "_SEAT_CLAIM_LOCK", asyncio.Lock())
    monkeypatch.setattr(server, "_SEAT_CLAIM_REPROBE_AT", None)
    monkeypatch.setattr(server, "_BOUND_WATCH_SESSION", False)
    monkeypatch.setattr(server, "_EXIT_NOTICE", {})
    monkeypatch.setattr(server, "_SEAT_CLAIMED", False)
    monkeypatch.setattr(server, "_own_project", lambda: "sample")
    monkeypatch.setattr(server, "compute_identity", lambda _: ("sample-agent@host", []))
    monkeypatch.setattr(identity, "ASSIGNMENT", None)
    monkeypatch.setattr(identity, "ASSIGNMENT_REFUSAL", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("initial", "issued"), [(MACHINE, CHILD), (CHILD, None), (MACHINE, None)],
                         ids=["mint-at-claim", "launcher-child", "setting-off"])
async def test_claim_switches_bridge_bearer_only_when_a_child_is_issued(
    fresh_bridge, sidecar_dir, tmp_path, monkeypatch, respx_mock, initial, issued,
):
    identity_path = tmp_path / "identity"
    identity_path.write_text(MACHINE)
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


@pytest.mark.asyncio
async def test_overlapping_startup_claims_wait_for_child(fresh_bridge, monkeypatch, respx_mock):
    first_in_flight = asyncio.Event()
    release_first = asyncio.Event()
    bearers = []

    async def claim(request):
        bearers.append(request.headers["Authorization"])
        if len(bearers) == 1:
            first_in_flight.set()
            await release_first.wait()
            return httpx.Response(200, json={"seat": "sample-agent", "raw_token": CHILD})
        if request.headers["Authorization"] != f"Bearer {CHILD}":
            return httpx.Response(409, json={"detail": {"code": "session_key_occupancy_held"}})
        return httpx.Response(200, json={"seat": "sample-agent"})

    respx_mock.post("http://example.test/session/claim").mock(side_effect=claim)
    client = MemoryClient("http://example.test", MACHINE)
    monkeypatch.setattr(server, "_client", client)
    try:
        first = asyncio.create_task(server._claim_seat(None))
        await asyncio.wait_for(first_in_flight.wait(), 1)
        second = asyncio.create_task(server._claim_seat(None))
        await asyncio.sleep(0)
        calls_while_first_in_flight = list(bearers)
        release_first.set()
        await asyncio.gather(first, second)
        assert calls_while_first_in_flight == [f"Bearer {MACHINE}"]
        assert bearers == [f"Bearer {MACHINE}", f"Bearer {CHILD}"]
    finally:
        await client.close()


async def test_mail_and_room_wake_lines_preserve_server_sender_binding(monkeypatch):
    emitted = []
    async def capture(line, *, client=None):
        emitted.append(line)

    monkeypatch.setattr(inbox_wait, "_out", capture)
    binding = {
        "from_principal": "principal", "from_parent_key_id": "parent-id",
        "from_child_key_id": "child-id", "from_seat": "bound-seat",
        "from_nonce": "occupancy-epoch", "from_project": "bound-project",
    }
    message = {"id": "record", "from_": "bound-seat", **binding}
    await inbox_wait._emit(message)
    await inbox_wait._emit_wake(message)
    for line in emitted:
        payload = json.loads(line)
        assert payload["from"] == "bound-seat"
        assert {name: payload[name] for name in binding} == binding
