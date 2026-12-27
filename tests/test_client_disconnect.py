"""CLIENT-DISCONNECT-500-1 — a hangup mid-body is 499, not a server 500."""
import logging
from uuid import uuid4

import asyncpg
import pytest

from server.main import app
from server.routers import memory
from server.request_logging import CLIENT_CLOSED_REQUEST


async def _asgi_post_until_disconnect(path: str, machine: str) -> list[dict]:
    """POST a partial JSON body, then hang up before the rest arrives."""
    sent = []
    chunks = [
        {"type": "http.request", "body": b"{", "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive():
        return chunks.pop(0) if chunks else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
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
        },
        receive,
        send,
    )
    return sent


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


@pytest.mark.parametrize("path", ["/session/watch/release", "/memory/set"])
async def test_client_disconnect_mid_body_records_499(
    services, db_test_target, caplog, path,
):
    machine = f"cd499-{uuid4().hex[:12]}"
    with caplog.at_level(logging.INFO, logger="server.request_logging"):
        sent = await _asgi_post_until_disconnect(path, machine)
    statuses = [
        message["status"]
        for message in sent
        if message["type"] == "http.response.start"
    ]
    assert statuses == [CLIENT_CLOSED_REQUEST]
    assert await _logged_status(db_test_target, machine) == [CLIENT_CLOSED_REQUEST]
    lines = _closed_info_lines(caplog, path)
    assert len(lines) == 1, caplog.text
    assert lines[0].startswith(f"client closed request POST {path}")
    assert "Traceback" not in caplog.text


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
