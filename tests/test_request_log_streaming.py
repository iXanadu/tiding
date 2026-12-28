"""REQLOG-EARLY-1 — response headers can precede the outcome by minutes."""
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from server import request_logging
from server.routers import memory


@pytest.mark.parametrize("status", [200, 401, 500])
async def test_early_wait_log(client, db_pool, monkeypatch, status):
    seat = f"wait-{uuid4().hex[:12]}"
    holder = {"verdict": "holder"}
    beat = AsyncMock(return_value=holder)
    if status != 200:
        error = HTTPException(status) if status == 401 else RuntimeError()
        beat.side_effect = [holder, holder, error]
    monkeypatch.setattr(memory, "watch_beat", beat)
    monkeypatch.setattr(memory, "_INBOX_WAIT_AUTHZ_TTL", 0.05)
    monkeypatch.setattr(memory.settings, "inbox_authz_mode", "off")

    started = perf_counter()
    response = await client.post(
        "/memory/inbox/wait",
        headers={"X-Watch-Ack": "early", "X-Engram-Machine": seat},
        json={"listen_set": [seat], "reader_identity": seat,
              "watch_nonce": uuid4().hex, "timeout_seconds": 0.2},
    )
    elapsed_ms = (perf_counter() - started) * 1000
    assert response.status_code == 200
    assert response.headers["X-Watch-Status"] == "renewed"
    assert response.content.startswith(b"\n")
    rows = await db_pool.fetch(
        "SELECT status, duration_ms FROM request_log WHERE machine = $1", seat)
    assert [row["status"] for row in rows] == [status]
    if status == 200:
        assert response.json()["status"] == "timeout"
        assert 200 <= rows[0]["duration_ms"] <= elapsed_ms
    else:
        assert response.json()["status_code"] == status


@pytest.mark.parametrize("outcome", ["complete", "eof", "disconnect", "broken_pipe", "raise"])
async def test_stream_log(monkeypatch, outcome):
    clock = 0
    monkeypatch.setattr(request_logging, "time", SimpleNamespace(perf_counter=lambda: clock))
    record = AsyncMock()
    monkeypatch.setattr(request_logging, "record_request", record)
    sent = []

    async def send(message):
        nonlocal clock
        record.assert_not_called()
        clock += 1
        if outcome == "broken_pipe" and message.get("body") == b"end":
            raise BrokenPipeError
        sent.append(message)

    async def receive():
        nonlocal clock
        clock += 1
        return {"type": "http.disconnect"}

    async def stream(scope, receive, send):
        nonlocal clock
        await send({"type": "http.response.start", "status": 206, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        if outcome == "raise":
            raise RuntimeError("stream failed")
        if outcome == "disconnect":
            assert (await receive())["type"] == "http.disconnect"
        else:
            try:
                await send({"type": "http.response.body", "body": b"end"})
            except BrokenPipeError:
                pass
        if outcome == "eof":
            # Servers may report http.disconnect after delivering the whole response.
            assert (await receive())["type"] == "http.disconnect"
        clock += 10  # Post-response work must not count toward duration.

    scope = {"type": "http", "method": "GET", "path": "/stream", "headers": []}
    middleware = request_logging.RequestLogMiddleware(stream)
    if outcome == "raise":
        with pytest.raises(RuntimeError, match="stream failed"):
            await middleware(scope, receive, send)
    else:
        await middleware(scope, receive, send)
    record.assert_awaited_once()
    row = record.await_args.kwargs
    expected_status = {
        "complete": 206,
        "eof": 206,
        "disconnect": request_logging.CLIENT_CLOSED_REQUEST,
        "broken_pipe": 206,
        "raise": 500,
    }
    assert row["status"] == expected_status[outcome]
    assert row["duration_ms"] == (2000 if outcome == "raise" else 3000)
    assert [m.get("body") for m in sent] == (
        [None, b"part", b"end"] if outcome in {"complete", "eof"} else [None, b"part"])
