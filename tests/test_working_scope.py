"""Generic routes reserve internal working rows for dedicated maintenance."""

from uuid import uuid4

import pytest
import pytest_asyncio

from server.services.admin_service import list_namespaces
from server.services.memory_service import estate_transfer

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("scope", ["working", "WORKING"])
@pytest.mark.parametrize("verb,fields", [
    ("set", {"key": "wip/current", "value": "working value"}),
    ("get", {"key": "wip/current"}),
    ("search", {"query": "working value"}),
    ("keys", {"prefix": "wip/"}),
    ("forget", {"key": "wip/current"}),
    ("flag_deletion", {"key": "wip/current", "reason": "Retire example"}),
    ("supersede", {"key": "wip/current", "reason": "Retire example"}),
])
async def test_generic_memory_scope_rejected(client, scope, verb, fields):
    response = await client.post(f"/memory/{verb}", json={
        "namespace": "test", "scope": scope, **fields,
    })
    assert response.status_code in (400, 422), response.text
    assert "scope" in response.text.lower()


@pytest.mark.parametrize("method,path,fields", [
    ("GET", "/admin/memories", {"scope": "working"}),
    ("PATCH", "/admin/memories", {"scope": "working", "new_scope": "project"}),
    ("PATCH", "/admin/memories", {"scope": "project", "new_scope": "WORKING"}),
    ("POST", "/admin/bulk-delete", {"scope": "working", "key_prefix": "wip/current"}),
    ("POST", "/admin/deletion-queue/reject", {"scope": "WORKING", "reason": "Keep example"}),
])
async def test_explicit_admin_working_scope_rejected(client, method, path, fields):
    payload = {"namespace": "test", **fields}
    if method != "GET" and path != "/admin/bulk-delete":
        payload.update(key="wip/current", user_id="default")
    request = {"params": payload} if method == "GET" else {"json": payload}
    response = await client.request(method, path, **request)
    assert response.status_code == 400, response.text
    assert "reserved" in response.text


@pytest_asyncio.fixture
async def working_bucket(db_pool):
    namespace = f"test-working-{uuid4().hex}"
    await db_pool.execute(
        """
        INSERT INTO memories(namespace, scope, key, value, owner, expires_at, metadata)
        VALUES ($1, 'project', 'wip/current', 'legacy value', 'writer', NULL, NULL),
               ($1, 'working', 'wip/current', 'working value', 'writer', NOW() - INTERVAL '1 day',
                '{"status":"deletion_requested","machine":"working-machine"}')
        """,
        namespace,
    )
    yield namespace
    await db_pool.execute("DELETE FROM memories WHERE namespace=$1", namespace)


async def test_broad_admin_listing_omits_working_scope(client, working_bucket):
    response = await client.get("/admin/memories", params={
        "namespace": working_bucket, "include_value": True,
    })
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    assert [item["value"] for item in response.json()["items"]] == ["legacy value"]


async def test_broad_admin_stats_omit_working_scope(client, working_bucket):
    response = await client.get("/admin/stats", params={
        "namespace": working_bucket, "by_scope": True,
    })
    assert response.status_code == 200, response.text
    assert [(stat["scope"], stat["count"]) for stat in response.json()["stats"]] == [("project", 1)]


async def test_admin_machines_omit_working_scope(client, working_bucket):
    response = await client.get("/admin/machines")
    assert response.status_code == 200, response.text
    assert "working-machine" not in response.json()["machines"]


async def test_namespace_discovery_omits_working_only_namespace(db_pool, working_bucket):
    assert working_bucket in await list_namespaces()
    await db_pool.execute("DELETE FROM memories WHERE namespace=$1 AND scope='project'", working_bucket)
    assert working_bucket not in await list_namespaces()


async def test_deletion_queue_omits_working_scope(client, working_bucket):
    response = await client.get("/admin/deletion-queue")
    assert response.status_code == 200, response.text
    assert working_bucket not in {item["namespace"] for item in response.json()["items"]}


async def test_broad_admin_bulk_delete_omits_working_scope(client, db_pool, working_bucket):
    payload = {"namespace": working_bucket, "key_prefix": "wip/current"}
    preview = await client.post("/admin/bulk-delete", json=payload)
    assert preview.status_code == 200, preview.text
    assert preview.json()["matched_count"] == 1
    result = await client.post("/admin/bulk-delete", json={
        **payload, "dry_run": False,
        "i_understand_this_deletes": f"{working_bucket}:wip/current",
    })
    assert result.status_code == 200, result.text
    assert result.json()["deleted_count"] == 1
    assert await db_pool.fetchval("SELECT scope FROM memories WHERE namespace=$1", working_bucket) == "working"


async def test_cleanup_omits_working_scope(client, db_pool, working_bucket):
    response = await client.post("/admin/cleanup")
    assert response.status_code == 200, response.text
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE namespace=$1 AND scope='working'", working_bucket,
    ) == 1


async def test_estate_transfer_excludes_working_scope(db_pool, working_bucket):
    assert await estate_transfer("writer", "heir", namespace=working_bucket, dry_run=True) == 1
    assert await estate_transfer("writer", "heir", namespace=working_bucket) == 1
    rows = await db_pool.fetch("SELECT scope, custodian FROM memories WHERE namespace=$1", working_bucket)
    assert dict(map(tuple, rows)) == {"project": "heir", "working": None}
