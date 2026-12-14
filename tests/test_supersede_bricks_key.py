"""SUPERSEDE-BRICKS-KEY-1: a superseded row must not permanently brick its key.

Measured (peer project 2026-08-28; mediaStudio reconfirmed 2026-09-08):
supersede retires a foreign-owned row in the caller's partition; default reads
return nothing; store then 409s ownership_conflict; forget is correctly REFUSED
(MEM-8 — do not loosen). Net: the handoff key is dead.

Fix shape (a): a drained row stops reserving its unique slot for ownership /
create-only. Hard-delete ownership stays strict.
"""

import json
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from unittest.mock import patch

from server.services import principal_service as ps
from server.services.memory_service import compute_version


PROJ = "bricks-key-proj"
NS = "test"
KEY = "startup/next"
STALE_VALUE = "stale handoff from a departed identity"


async def _cleanup_principal(name: str):
    pool = await ps.get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM principals WHERE name = $1", name)


async def _cleanup_rows():
    pool = await ps.get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE project = $1 AND key = $2", PROJ, KEY
        )


@pytest_asyncio.fixture
async def enforced_client(services):
    with patch("server.auth.settings") as mock_settings, \
         patch("server.dependencies.settings") as mock_dep_settings:
        mock_settings.require_auth = True
        mock_settings.api_token = ""
        mock_dep_settings.require_auth = True
        mock_dep_settings.api_token = ""
        from server.main import app
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost") as c:
            yield c


def _row(value, user_id="claude-code", **kw):
    body = {
        "namespace": NS,
        "key": KEY,
        "value": value,
        "scope": "project",
        "project": PROJ,
        "user_id": user_id,
    }
    body.update(kw)
    return body


async def _seed_foreign_drained(conn, status="superseded", scope="project"):
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, value, scope, user_id, project, owner, metadata, created_at)
        VALUES ($1, $2, $3, $4, 'claude-code', $5, 'ixanadu', $6::jsonb, NOW() - INTERVAL '90 days')
        """,
        NS,
        KEY,
        STALE_VALUE,
        scope,
        PROJ,
        json.dumps({"status": status}),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["superseded", "deletion_requested"])
@pytest.mark.parametrize("scope", ["project", "shared"])
@pytest.mark.parametrize("if_match", [None, compute_version(STALE_VALUE)], ids=["plain", "matching-version"])
async def test_store_reclaims_foreign_owned_slot(enforced_client, status, scope, if_match):
    try:
        principal, tok = await ps.create_principal(
            name="bricks-claude", type="agent",
            write_namespaces=[NS], read_namespaces=[NS],
        )
        pool = await ps.get_pool()
        async with pool.acquire() as conn:
            await _seed_foreign_drained(conn, status=status, scope=scope)

        started_at = datetime.now(timezone.utc)
        resp = await enforced_client.post(
            "/memory/set",
            json=_row("fresh handoff", scope=scope, if_match=if_match),
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["created"] is True

        got = await enforced_client.post(
            "/memory/get",
            json=_row("", scope=scope),
            headers={"Authorization": f"Bearer {tok}"},
        )
        body = got.json()
        assert body["status"] == "ok"
        assert body["memory"]["value"] == "fresh handoff"
        assert datetime.fromisoformat(body["memory"]["created_at"]) >= started_at

        async with pool.acquire() as conn:
            audited_created = await conn.fetchval(
                """
                SELECT (detail::jsonb->>'created')::boolean FROM audit_log
                WHERE action = 'memory.set' AND principal_id = $1
                """,
                principal["id"],
            )
            assert audited_created is resp.json()["created"]
            row = await conn.fetchrow(
                """
                SELECT owner, value, metadata->>'status' AS status
                FROM memories
                WHERE project = $1 AND key = $2 AND user_id = 'claude-code'
                """,
                PROJ,
                KEY,
            )
        assert row["owner"] == "bricks-claude"
        assert row["value"] == "fresh handoff"
        assert row["status"] is None or row["status"] not in (
            "superseded", "deletion_requested",
        )
    finally:
        await _cleanup_rows()
        await _cleanup_principal("bricks-claude")


@pytest.mark.asyncio
async def test_live_foreign_owner_still_409s(enforced_client):
    """Reclaim is only for drained rows — OWN-1 must still protect live peers."""
    try:
        _, tok_a = await ps.create_principal(
            name="bricks-live-a", type="agent",
            write_namespaces=[NS], read_namespaces=[NS],
        )
        _, tok_b = await ps.create_principal(
            name="bricks-live-b", type="agent",
            write_namespaces=[NS], read_namespaces=[NS],
        )
        assert (
            await enforced_client.post(
                "/memory/set",
                json=_row("A's live note", user_id="shared-partition"),
                headers={"Authorization": f"Bearer {tok_a}"},
            )
        ).status_code == 200

        resp = await enforced_client.post(
            "/memory/set",
            json=_row("B tries to clobber", user_id="shared-partition"),
            headers={"Authorization": f"Bearer {tok_b}"},
        )
        assert resp.status_code == 409
        assert resp.json()["detail"]["error"] == "ownership_conflict"
        assert resp.json()["detail"]["owner"] == "bricks-live-a"
    finally:
        await _cleanup_rows()
        await _cleanup_principal("bricks-live-a")
        await _cleanup_principal("bricks-live-b")


@pytest.mark.asyncio
async def test_forget_still_refuses_foreign_superseded(enforced_client):
    """MEM-8 unchanged: hard-delete stays controller-only even when drained."""
    try:
        _, tok = await ps.create_principal(
            name="bricks-forget", type="agent",
            write_namespaces=[NS], read_namespaces=[NS],
        )
        pool = await ps.get_pool()
        async with pool.acquire() as conn:
            await _seed_foreign_drained(conn)

        resp = await enforced_client.post(
            "/memory/forget",
            json={
                "namespace": NS,
                "key": KEY,
                "scope": "project",
                "project": PROJ,
                "user_id": "claude-code",
            },
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert resp.status_code in (403, 409), resp.text
        detail = resp.json().get("detail") or {}
        if isinstance(detail, dict):
            msg = json.dumps(detail).lower()
        else:
            msg = str(detail).lower()
        assert "ixanadu" in msg or "control" in msg or "refus" in msg or "owner" in msg
    finally:
        await _cleanup_rows()
        await _cleanup_principal("bricks-forget")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["superseded", "deletion_requested"])
@pytest.mark.parametrize("scope", ["project", "shared"])
async def test_create_only_reclaims_drained_slot(enforced_client, status, scope):
    try:
        _, tok = await ps.create_principal(
            name="bricks-create", type="agent",
            write_namespaces=[NS], read_namespaces=[NS],
        )
        pool = await ps.get_pool()
        async with pool.acquire() as conn:
            await _seed_foreign_drained(conn, status=status, scope=scope)

        started_at = datetime.now(timezone.utc)
        resp = await enforced_client.post(
            "/memory/set",
            json=_row("create-only reclaim", scope=scope, if_match=""),
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["created"] is True

        got = await enforced_client.post(
            "/memory/get",
            json=_row("", scope=scope),
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert datetime.fromisoformat(got.json()["memory"]["created_at"]) >= started_at
    finally:
        await _cleanup_rows()
        await _cleanup_principal("bricks-create")
