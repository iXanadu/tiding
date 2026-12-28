import asyncio
import socket
from datetime import datetime, timezone
from uuid import uuid4

import bcrypt
import httpx
import pytest
import pytest_asyncio
import uvicorn

from server.config import settings
from server.services import principal_service as principals

pytestmark = pytest.mark.asyncio


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def refusal(response, code):
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == code


async def post(client, path, token, **body):
    return await client.post(path, headers=auth(token), json=body)


@pytest_asyncio.fixture
async def setup(client, db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    monkeypatch.setattr(settings, "request_log_enabled", False)

    async def fast_hash(token):
        return bcrypt.hashpw(principals._bcrypt_input(token), bcrypt.gensalt(rounds=4)).decode()

    monkeypatch.setattr(principals, "_hash_token", fast_hash)
    project = f"role-mail-{uuid4().hex[:8]}"

    for person_label in ("example-person", "another-person"):
        await principals.create_principal(f"{project}-{person_label}", "human")

    async def principal(label, *, person="example-person", admin=False):
        name = f"{project}-{label}"
        _, token = await principals.create_principal(
            name, "agent", is_admin=admin,
            read_namespaces=[settings.primary_namespace],
            write_namespaces=[settings.primary_namespace],
        )
        await db_pool.execute("UPDATE principals SET person = $2 WHERE name = $1", name, f"{project}-{person}")
        return name, token

    _, admin = await principal("admin", admin=True)
    name, launcher = await principal("launcher")
    changed = await client.patch(
        f"/admin/principals/{name}", headers=auth(admin), json={"assign_roles": True},
    )
    assert changed.status_code == 200
    assert changed.json().get("assign_roles") is True

    class Case:
        async def grant(self, http, label, *, person="example-person", target=None, role="pm"):
            _, parent = await principal(label, person=person)
            fields = dict(project=target or project, session_key=label, session_nonce=uuid4().hex)
            pending = await post(http, "/session/credentials", parent, **fields)
            assert pending.status_code == 200
            key = pending.json()
            response = await post(
                http, "/session/claim", launcher, **fields, provider=label,
                holder_key_name=key["key_name"], assigned_role=role,
            )
            assert response.status_code == 200
            assert response.json().get("assigned_role") == role
            return parent, key["raw_token"], response.json()["seat"], fields

        async def finish(self, http, occupancy, *, mode="certified"):
            parent, _, seat, fields = occupancy
            if mode == "release":
                return await post(http, "/session/release", parent, **fields)
            if mode == "wrong-nonce":
                fields = {**fields, "session_nonce": uuid4().hex}
            died = "2000-01-01T00:00:00Z" if mode == "stale" else datetime.now(timezone.utc).isoformat()
            return await post(http, "/session/death", parent, **fields, seat=seat, died_at=died)

    case = Case()
    case.project = project
    case.admin = admin
    case.principal = principal
    case.launcher = launcher
    return case


async def send(client, sender, recipient, subject):
    response = await post(client, "/memory/send", sender, to=recipient, subject=subject, body=subject)
    assert response.status_code == 200


async def transcript(client, case, db_pool, successor):
    old = await case.grant(client, "old")
    await send(client, case.admin, old[2], "received sample")
    await send(client, old[1], "example-peer", "sent sample")
    assert (await case.finish(client, old)).status_code == 200
    _, reader, _, _ = await case.grant(client, successor)
    query = """
        SELECT key, last_used_at, metadata->'read_by' AS read_by
        FROM memories WHERE scope = 'inbox' AND value IN ('received sample', 'sent sample')
        ORDER BY key
    """
    before = await db_pool.fetch(query)
    page = await post(client, "/memory/role-history", reader, query="sample", limit=1)
    assert page.status_code == 200
    data = page.json()
    assert len(data["items"]) == 1
    assert data["next_cursor"]
    next_page = await post(
        client, "/memory/role-history", reader, query="sample", limit=1, cursor=data["next_cursor"],
    )
    assert next_page.status_code == 200
    items = data["items"] + next_page.json()["items"]
    assert {item["subject"] for item in items} == {"sent sample", "received sample"}
    assert {match["direction"] for item in items for match in item["matches"]} == {"to", "from"}
    item = next(item for item in items if item["subject"] == "received sample")
    fetched = await post(
        client, "/memory/get", reader, scope="inbox", namespace=settings.primary_namespace, key=item["id"],
    )
    assert fetched.status_code == 200
    assert fetched.json()["memory"]["value"] == "received sample"
    for action in ("ack", "archive", "resolve"):
        denied = await post(client, f"/memory/inbox/{item['id']}/{action}", reader, reader_identity=old[2])
        refusal(denied, "inbox_party_required")
    listing = await post(client, "/memory/inbox", reader, listen_set=[old[2]], reader_identity=old[2])
    assert old[2] in listing.json()["refused_addresses"]
    assert before == await db_pool.fetch(query)


@pytest.mark.parametrize("successor", ["claude-code", "codex", "cursor", "grok"])
async def test_cross_harness_transcript(client, setup, db_pool, successor):
    await transcript(client, setup, db_pool, successor)


@pytest.mark.parametrize("mode", ["live", "release", "stale", "wrong-nonce", "head-only"])
async def test_predecessor_requires_exact_certificate(client, setup, db_pool, mode):
    old = await setup.grant(client, "old", role="product")
    await send(client, setup.admin, old[2], "private predecessor")
    if mode == "head-only":
        # A mutable legacy death head is not a pinned proof.
        await db_pool.execute(
            """
            INSERT INTO memories (namespace, key, scope, user_id, project, value, metadata)
            VALUES ($1, $2, 'death', 'global', $3, '', jsonb_build_object(
                'session_key', $4::text, 'session_nonce', $5::text, 'seat', $6::text, 'died_at', now()))
            """,
            settings.primary_namespace, "death/old", setup.project, "old", old[3]["session_nonce"], old[2],
        )
    elif mode != "live":
        await setup.finish(client, old, mode=mode)
    _, reader, _, _ = await setup.grant(client, "next", role="product")
    response = await post(client, "/memory/role-history", reader, query="private predecessor")
    assert response.status_code == 200
    assert response.json()["items"] == []


@pytest.mark.parametrize("boundary", ["person", "project", "role", "worker"])
async def test_role_boundaries(client, setup, boundary):
    old = await setup.grant(client, "old")
    await send(client, setup.admin, old[2], "private predecessor")
    assert (await setup.finish(client, old)).status_code == 200
    choices = {
        "person": {"person": "another-person"},
        "project": {"target": setup.project + "-other"},
        "role": {"role": "senior_staff"},
        "worker": {"role": "worker"},
    }
    _, reader, _, _ = await setup.grant(client, "next", **choices[boundary])
    response = await post(client, "/memory/role-history", reader, query="private predecessor")
    if boundary == "worker":
        refusal(response, "role_history_disabled")
    else:
        assert response.status_code == 200
        assert response.json()["items"] == []


async def test_role_assignment_requires_machine_permission(client, setup):
    parent, child, _, fields = await setup.grant(client, "old")
    for token in (parent, child, setup.admin):
        result = await post(client, "/session/claim", token, **fields,
                            assigned_role="pm", holder_key_name="untrusted")
        refusal(result, "role_assignment_required")


async def test_unassigned_claim_has_no_role(client, setup):
    _, parent = await setup.principal("legacy")
    legacy = await post(client, "/session/claim", parent, project=setup.project,
                        session_key="legacy", session_nonce="legacy-nonce")
    assert legacy.status_code == 200
    assert "assigned_role" not in legacy.json()
    reader = legacy.json()["raw_token"]
    history = await post(client, "/memory/role-history", reader)
    refusal(history, "role_binding_required")


async def test_local_http_transcript(setup, db_pool):
    from server.main import app

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_level="critical"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                await transcript(client, setup, db_pool, "local")
        finally:
            server.should_exit = True
            await task
