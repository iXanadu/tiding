"""CLIENT-DISCONNECT-500-1 — a hangup mid-body is 499, not a server 500."""
import asyncio
import logging
from uuid import uuid4

import asyncpg
import pytest
from starlette.requests import ClientDisconnect, Request

from server.auth import PrincipalAuthMiddleware
from server.config import settings
from server.main import app
from server.routers import memory
from server.request_logging import CLIENT_CLOSED_REQUEST
from server.standby import StandbyMiddleware


class _HangingClient:
    """Partial body, then hang up. send() raises once the client is gone."""

    def __init__(self, chunks: list[dict]):
        self.chunks = list(chunks)
        self.hung_up = False
        self.send_attempts: list[dict] = []

    async def receive(self):
        message = self.chunks.pop(0) if self.chunks else {"type": "http.disconnect"}
        if message["type"] == "http.disconnect":
            self.hung_up = True
        return message

    async def send(self, message):
        self.send_attempts.append(message)
        if self.hung_up:
            raise BrokenPipeError("client gone")


def _partial_json_chunks() -> list[dict]:
    return [
        {"type": "http.request", "body": b"{", "more_body": True},
        {"type": "http.disconnect"},
    ]


def _http_scope(path: str, machine: str, method: str = "POST") -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"host", b"localhost"),
            (b"content-type", b"application/json"),
            (b"x-engram-machine", machine.encode()),
        ],
        "client": ("127.0.0.1", 9),
        "server": ("localhost", 80),
    }


async def _asgi_until_disconnect(
    path: str, machine: str, *, method: str = "POST",
) -> list[dict]:
    client = _HangingClient(_partial_json_chunks())
    await app(_http_scope(path, machine, method), client.receive, client.send)
    return client.send_attempts


async def _logged_status(db_test_target, machine: str) -> list[int]:
    conn = await asyncpg.connect(**db_test_target)
    try:
        rows = await conn.fetch(
            "SELECT status FROM request_log WHERE machine = $1 ORDER BY id",
            machine,
        )
    finally:
        await conn.close()
    return [row["status"] for row in rows]


def _closed_info_lines(caplog, path: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "server.request_logging"
        and record.levelno == logging.INFO
        and "client closed request" in record.getMessage()
        and path in record.getMessage()
        and record.exc_info is None
    ]


def _assert_closed_without_send(sent: list[dict], caplog, path: str) -> None:
    assert sent == []
    lines = _closed_info_lines(caplog, path)
    assert len(lines) == 1, caplog.text
    assert lines[0].startswith(f"client closed request POST {path}")
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("path", ["/session/watch/release", "/memory/set", "/memory/get"])
async def test_client_disconnect_mid_body_records_499(
    services, db_test_target, caplog, path,
):
    machine = f"cd499-{uuid4().hex[:12]}"
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        sent = await _asgi_until_disconnect(path, machine)
    _assert_closed_without_send(sent, caplog, path)
    assert await _logged_status(db_test_target, machine) == [CLIENT_CLOSED_REQUEST]


async def test_disconnect_inside_auth_records_499(
    services, db_test_target, caplog, monkeypatch,
):
    original = PrincipalAuthMiddleware.dispatch

    async def read_then_dispatch(self, request, call_next):
        await request.body()
        return await original(self, request, call_next)

    monkeypatch.setattr(PrincipalAuthMiddleware, "dispatch", read_then_dispatch)
    path = "/memory/set"
    machine = f"cd499-auth-{uuid4().hex[:12]}"
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        sent = await _asgi_until_disconnect(path, machine)
    _assert_closed_without_send(sent, caplog, path)
    assert await _logged_status(db_test_target, machine) == [CLIENT_CLOSED_REQUEST]


async def test_disconnect_inside_standby_does_not_send(
    services, db_test_target, caplog, monkeypatch,
):
    original = StandbyMiddleware.__call__

    async def read_then_call(self, scope, receive, send):
        if settings.standby_mode and scope.get("type") == "http":
            await Request(scope, receive).body()
        await original(self, scope, receive, send)

    monkeypatch.setattr(StandbyMiddleware, "__call__", read_then_call)
    monkeypatch.setattr(settings, "standby_mode", True)
    path = "/memory/get"
    machine = f"cd499-sb-{uuid4().hex[:12]}"
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        sent = await _asgi_until_disconnect(path, machine)
    _assert_closed_without_send(sent, caplog, path)
    # Standby is a read-only replica — request_log INSERT is a write, so the
    # one disconnect INFO line is the only record.
    assert await _logged_status(db_test_target, machine) == []


async def test_disconnect_after_headers_drops_all_later_sends(
    services, db_test_target, caplog, monkeypatch,
):
    start = {"type": "http.response.start", "status": 200, "headers": []}

    async def stream(self, scope, receive, send):
        await send(start)
        assert (await receive())["type"] == "http.disconnect"
        await send({"type": "http.response.body", "body": b"never sent"})

    monkeypatch.setattr(StandbyMiddleware, "__call__", stream)
    machine = f"cd499-stream-{uuid4().hex[:12]}"
    path = "/memory/get"
    client = _HangingClient([])
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        await app(_http_scope(path, machine), client.receive, client.send)
    assert client.send_attempts == [start]
    assert len(_closed_info_lines(caplog, path)) == 1
    assert await _logged_status(db_test_target, machine) == [CLIENT_CLOSED_REQUEST]


@pytest.mark.parametrize("error_type", [RuntimeError, BrokenPipeError, ConnectionResetError])
async def test_application_error_after_disconnect_still_records_500(
    services, db_test_target, caplog, monkeypatch, error_type,
):
    async def read_then_fail(self, scope, receive, send):
        assert (await receive())["type"] == "http.request"
        assert (await receive())["type"] == "http.disconnect"
        raise error_type("synthetic application failure")

    monkeypatch.setattr(StandbyMiddleware, "__call__", read_then_fail)
    machine = f"cd500-closed-{uuid4().hex[:12]}"
    path = "/memory/get"
    client = _HangingClient(_partial_json_chunks())
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        with pytest.raises(error_type, match="synthetic application failure"):
            await app(_http_scope(path, machine), client.receive, client.send)
    assert client.send_attempts == []
    assert _closed_info_lines(caplog, path) == []
    assert await _logged_status(db_test_target, machine) == [500]


@pytest.mark.parametrize("path", ["/memory/set", "/memory/get"])
async def test_disconnect_exception_before_receive_yields_records_499(
    services, db_test_target, caplog, path,
):
    # The write validator sees the exception directly on /memory/set.
    # FastAPI's body parser wraps it on /memory/get.
    async def receive():
        raise ClientDisconnect()

    client = _HangingClient([])
    machine = f"cd499-early-{uuid4().hex[:12]}"
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        await app(_http_scope(path, machine), receive, client.send)
    _assert_closed_without_send(client.send_attempts, caplog, path)
    assert await _logged_status(db_test_target, machine) == [CLIENT_CLOSED_REQUEST]


@pytest.mark.parametrize("error_type", [BrokenPipeError, ConnectionResetError])
async def test_in_flight_send_failure_after_disconnect_records_499(
    services, db_test_target, caplog, monkeypatch, error_type,
):
    send_started = asyncio.Event()
    disconnect_observed = asyncio.Event()

    async def stream(self, scope, receive, send):
        async def observe_disconnect():
            await send_started.wait()
            assert (await receive())["type"] == "http.disconnect"
            disconnect_observed.set()

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(observe_disconnect())
            await send({"type": "http.response.start", "status": 200, "headers": []})

    async def send(message):
        send_started.set()
        await disconnect_observed.wait()
        raise error_type("client gone during send")

    monkeypatch.setattr(StandbyMiddleware, "__call__", stream)
    machine = f"cd499-send-{uuid4().hex[:12]}"
    path = "/memory/get"
    client = _HangingClient([])
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        await app(_http_scope(path, machine), client.receive, send)
    assert len(_closed_info_lines(caplog, path)) == 1
    assert await _logged_status(db_test_target, machine) == [CLIENT_CLOSED_REQUEST]


async def test_unhandled_exception_still_records_500(
    client, db_test_target, monkeypatch,
):
    machine = f"cd500-{uuid4().hex[:12]}"

    def boom(*_args, **_kwargs):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(memory, "check_namespace_access", boom)
    with pytest.raises(RuntimeError, match="synthetic failure"):
        await client.post(
            "/memory/set",
            headers={"X-Engram-Machine": machine},
            json={"namespace": "fleet", "key": "k", "value": "v"},
        )
    assert await _logged_status(db_test_target, machine) == [500]


async def test_cancelled_error_propagates_without_499(
    services, db_test_target, caplog, monkeypatch,
):
    # Raise from a pure-ASGI layer. BaseHTTPMiddleware (auth) turns a
    # CancelledError in a route into "No response returned" instead of
    # propagating the cancellation.
    async def cancel(self, scope, receive, send):
        assert (await receive())["type"] == "http.disconnect"
        raise asyncio.CancelledError()

    monkeypatch.setattr(StandbyMiddleware, "__call__", cancel)
    machine = f"cd499-cancel-{uuid4().hex[:12]}"
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        with pytest.raises(asyncio.CancelledError):
            await app(_http_scope("/memory/set", machine), receive, send)
    assert not sent
    assert CLIENT_CLOSED_REQUEST not in await _logged_status(db_test_target, machine)
    assert "client closed request" not in caplog.text
