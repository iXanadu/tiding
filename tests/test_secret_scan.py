import json
import logging
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from server.auth import PrincipalAuthMiddleware

from server.config import settings
from server.main import _RedactSignalKey
from server.routers.session import _log_client_refusal
from server.services.mail_signal import generate_key
from server.services.principal_service import generate_token

_PARTITION = {"namespace": "test-ns", "key": "secret-scan", "scope": "user"}
_MESSAGE = {"to": "recipient", "body": "Read the reference."}
_WATCH = {"seat": "worker", "nonce": "example-nonce"}


@pytest.fixture(scope="module")
async def principal_token():
    raw, _ = await generate_token()
    return raw


def assert_refused(response, raw):
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "raw_token_refused"
    assert "reference to where the token lives" in detail["message"]
    assert raw not in response.text


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/memory/set", {**_PARTITION, "value": "Token: <token>"}),
    ("POST", "/memory/supersede", {
        **_PARTITION, "scope": "project", "target_user_id": "writer", "reason": "<token>",
    }),
    ("POST", "/memory/send", {**_MESSAGE, "body": "<token>"}),
    ("POST", "/memory/send", {**_MESSAGE, "subject": "<token>"}),
    ("POST", "/memory/send", {**_MESSAGE, "in_reply_to": "inbox/previous", "body": "<token>"}),
    ("POST", "/memory/send", {**_MESSAGE, "in_reply_to": "inbox/previous", "subject": "<token>"}),
    ("POST", "/memory/wake", {"to": "recipient", "ref": "notes/example", "note": "<token>"}),
    ("POST", "/memory/forget", {**_PARTITION, "key": "<token>"}),
    ("POST", "/memory/flag_deletion", {**_PARTITION, "reason": "<token>"}),
    ("POST", "/memory/inbox", {
        "listen_set": ["worker"], "reader_identity": "<token>", "mark_delivered": True,
    }),
    ("POST", "/memory/inbox/inbox/example/ack", {"reader_identity": "<token>"}),
    ("POST", "/memory/inbox/inbox/example/archive", {"reader_identity": "<token>"}),
    ("POST", "/memory/inbox/inbox/example/resolve", {"reader_identity": "<token>"}),
    ("POST", "/memory/inbox/resolve-thread", {"listen_set": ["worker"], "thread_id": "<token>"}),
    ("POST", "/memory/presence", {
        "identity": "worker", "project": "example", "state": "running",
        "collision": {"details": ["<token>"]},
    }),
    ("POST", "/session/claim", {"session_key": "<token>", "project": "example"}),
    ("POST", "/session/release", {"session_key": "<token>", "project": "example"}),
    ("POST", "/session/death", {
        "project": "example", "provider": "test", "seat": "worker",
        "died_at": "2026-01-01T12:00:00Z", "cause": "<token>",
    }),
    ("POST", "/session/watch/claim", {**_WATCH, "listen_set": ["<token>"]}),
    ("POST", "/session/watch/beat", {**_WATCH, "fetched_through": "<token>"}),
    ("POST", "/session/watch/release", {**_WATCH, "nonce": "<token>"}),
    ("PATCH", "/admin/memories", {**_PARTITION, "user_id": "default", "new_tags": "<token>"}),
    ("POST", "/admin/bulk-delete", {"namespace": "test-ns", "key_prefix": "<token>"}),
    ("POST", "/admin/estate/transfer", {"from_principal": "example", "to_principal": "<token>"}),
    ("POST", "/admin/deletion-queue/reject", {**_PARTITION, "reason": "<token>"}),
    ("POST", "/admin/signal", {"address": "<token>"}),
    ("POST", "/admin/projects/relabel", {"sources": ["<token>"], "target": "example"}),
    ("POST", "/admin/projects/relabel/reverse", {"source": "example", "target": "<token>"}),
    ("PUT", "/admin/roles/example", {"holder": "<token>"}),
    ("POST", "/admin/principals", {"name": "<token>", "type": "agent"}),
    ("PATCH", "/admin/principals/example", {"write_namespaces": ["<token>"]}),
    ("POST", "/admin/principals/example/keys", {"name": "<token>"}),
    ("POST", "/admin/principals/example/aliases", {"alias": "example", "source": "<token>"}),
    ("DELETE", "/admin/principals/example/aliases", {"alias": "example", "source": "<token>"}),
])
async def test_write_bodies_refuse_tokens(client, principal_token, method, path, body):
    response = await client.request(method, path, json=json.loads(
        json.dumps(body).replace("<token>", principal_token)
    ))
    assert_refused(response, principal_token)


async def test_signal_key_in_escaped_json(client):
    raw = generate_key()
    key = json.dumps(raw).replace("s", r"\u0073", 1)
    body = json.dumps({**_PARTITION, "value": "placeholder"}).replace('"placeholder"', key)
    response = await client.post("/memory/set", content=body, headers={"Content-Type": "application/json"})
    assert_refused(response, raw)


@pytest.mark.parametrize(("method", "path", "params", "headers"), [
    ("DELETE", "/admin/principals/example%23<token>", {}, {}),
    ("POST", "/admin/principals/<token>/token", {}, {}),
    ("POST", "/admin/principals/example/keys/<token>/rotate", {}, {}),
    ("DELETE", "/admin/principals/example/keys/<token>", {}, {}),
    ("DELETE", "/admin/signal/<token>", {}, {}),
    ("DELETE", "/admin/roles/<token>", {}, {}),
    ("PUT", "/admin/inbox-authz/seat-homes/worker", {"project": "<token>"}, {}),
    ("POST", "/memory/set", {}, {"X-Engram-Model": "<token>"}),
    ("POST", "/memory/send", {}, {"X-Engram-Project": "<token>"}),
    ("POST", "/memory/send", {}, {"X-Engram-Seat": "<token>"}),
])
async def test_write_metadata_refuses_tokens(client, principal_token, method, path, params, headers):
    response = await client.request(
        method, path.replace("<token>", principal_token),
        params={name: value.replace("<token>", principal_token) for name, value in params.items()},
        headers={name: value.replace("<token>", principal_token) for name, value in headers.items()},
    )
    assert_refused(response, principal_token)


async def test_refused_write_leaves_no_token_in_logs_or_database(
    client, db_pool, caplog, monkeypatch, principal_token,
):
    monkeypatch.setattr(settings, "request_log_enabled", True)
    caplog.set_level(logging.DEBUG)
    raw = principal_token
    response = await client.post("/memory/set", json={**_PARTITION, "key": raw, "value": "note"})
    assert_refused(response, raw)
    assert raw not in caplog.text

    async with db_pool.acquire() as conn:
        assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM memories WHERE key = $1)", raw)
        assert not await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM audit_log WHERE strpos(detail::text, $1) > 0)", raw,
        )
        assert await conn.fetchval(
            "SELECT status FROM request_log WHERE path = '/memory/set' ORDER BY id DESC LIMIT 1"
        ) == 422

    response = await client.post(
        "/memory/set", json={**_PARTITION, "value": "note"}, headers={"X-Engram-Project": raw},
    )
    assert_refused(response, raw)
    assert raw not in caplog.text
    async with db_pool.acquire() as conn:
        assert not await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM request_log WHERE project = $1)", raw,
        )


@pytest.mark.parametrize("url_token", [
    "<principal>", "%65ngram_session.short-secret.part_2",
    "engram_session.short-secret%2Epart_2",
])
def test_access_log_suppresses_token_urls(principal_token, url_token):
    url_token = url_token.replace("<principal>", principal_token)
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("client", "DELETE", "/admin/principals/" + url_token, "1.1", 422), None,
    )
    assert not _RedactSignalKey().filter(record)


async def test_prose_still_stores_and_existing_values_still_read(client, db_pool, principal_token):
    partition = {**_PARTITION, "key": f"secret-scan/{uuid4()}"}
    prose = (
        "See engram_<random>, engram_mcp, engram_test, sig_placeholder and "
        "engram_" + "A" * 42 + "; also engram_" + "A" * 44 + "."
    )
    try:
        stored = await client.post("/memory/set", json={**partition, "value": prose})
        assert stored.is_success
        fetched = await client.post("/memory/get", json=partition)
        assert fetched.json()["memory"]["value"] == prose

        async with db_pool.acquire() as conn:
            await conn.execute("UPDATE memories SET value = $1 WHERE key = $2", principal_token, partition["key"])
        fetched = await client.post("/memory/get", json=partition)
        assert fetched.json()["memory"]["value"] == principal_token
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM memories WHERE key = $1", partition["key"])


async def test_raw_token_in_seat_skips_read_log(client, db_pool, principal_token):
    project = f"seat-probe-{uuid4()}"
    response = await client.get("/whoami", headers={
        "X-Engram-Project": project,
        "X-Engram-Seat": "x" * 64 + " " + principal_token,
    })
    assert response.status_code == 401
    assert not await db_pool.fetchval("SELECT 1 FROM request_log WHERE project = $1", project)


@pytest.mark.parametrize("prefix", ["engram_", "engram_session.", "sig_"])
@pytest.mark.parametrize("sink", [
    "access", "request-row", "admin", "owner-relay", "service-sender",
    "anonymous", "auth-failed", "session-refusal",
])
async def test_log_paths_redact_entire_noncanonical_token(
    sink, prefix, client, db_pool, caplog, monkeypatch,
):
    path_root = f"/missing/{uuid4()}"
    token = prefix + "short-secret.part_2"
    path = f"{path_root}/{token}/tail"
    safe_path = f"{path_root}/<redacted>/tail"

    if sink == "access":
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
            ("client", "GET", f"{path}?value={token}", "1.1", 404), None,
        )
        assert _RedactSignalKey().filter(record)
        assert record.args[2] == f"{safe_path}?value=<redacted>"
        return

    if sink == "request-row":
        assert (await client.get(path)).status_code == 404
        assert await db_pool.fetchval(
            "SELECT path FROM request_log WHERE path LIKE $1", f"{path_root}/%",
        ) == safe_path
        return

    request = Request({
        "type": "http", "method": "GET", "path": path,
        "headers": [(b"x-public", b"yes")],
    })
    auth = PrincipalAuthMiddleware(None)
    principal = {"name": "fixture", "is_admin": True}

    if sink == "admin":
        monkeypatch.setattr(settings, "public_proxy_header", "x-public")
        assert auth._refuse_admin_on_public(request, principal).status_code == 403
    elif sink == "owner-relay":
        monkeypatch.setattr("server.auth.is_owner_relay", lambda _: True)
        assert auth._fence_owner_relay(request, principal).status_code == 403
    elif sink == "service-sender":
        monkeypatch.setattr(settings, "service_sender_principals", "fixture")
        assert auth._fence_service_sender(request, principal).status_code == 403
    elif sink == "anonymous":
        auth._warn_unauthed(request, "fixture")
    elif sink == "auth-failed":
        assert auth._reject(request, "fixture").status_code == 401
    else:
        _log_client_refusal(request, HTTPException(403))

    assert safe_path in caplog.text
    assert token not in caplog.text
