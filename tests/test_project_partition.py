"""Project memory follows the person attached to an authenticated principal."""

import hashlib
import json
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from server.config import settings
from server.embeddings import embed
from server.services import principal_service
from server.services.memory_service import _upsert_memory

pytestmark = pytest.mark.asyncio

HARNESSES = ("grok", "claude-code", "codex", "cursor")


@pytest_asyncio.fixture
async def family(client, monkeypatch):
    suffix = uuid4().hex
    person = f"person-{suffix}"
    await principal_service.create_principal(person, "human")
    agents = {}
    for harness in HARNESSES:
        agent, token = await principal_service.create_principal(
            f"{harness}-{suffix}", "agent", read_namespaces=["test"], write_namespaces=["test"],
        )
        await principal_service.set_person(agent["name"], person, agent)
        agents[harness] = (agent["name"], token)
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "project_partition", "person")
    return person, agents


async def memory(client, verb, token, project, **fields):
    response = await client.post(
        f"/memory/{verb}",
        json={"namespace": "test", "scope": "project", "project": project, **fields},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("writer", HARNESSES)
async def test_harnesses_share_person_partition(client, family, writer):
    person, agents = family
    name, token = agents[writer]
    result = await memory(client, "set", token, person, key="decision/test", value=writer,
                          user_id="unrelated")
    assert result["user_id"] == person
    for _, reader in agents.values():
        item = await memory(client, "get", reader, person, key="decision/test", user_id="*")
        assert item["memory"]["value"] == writer
        assert item["memory"]["user_id"] == person
        listing = await memory(client, "keys", reader, person, prefix="decision/")
        assert [(row["user_id"], row["owner"]) for row in listing["keys"]] == [(person, name)]
        hits = await memory(client, "search", reader, person, query=writer)
        assert [row["key"] for row in hits["results"]] == ["decision/test"]


async def test_people_and_wip_are_separate(client, db_pool, family):
    person, agents = family
    other = f"other-{person}"
    await principal_service.create_principal(other, "human")
    outsider, other_token = await principal_service.create_principal(
        f"agent-{other}", "agent", read_namespaces=["test"], write_namespaces=["test"],
    )
    await principal_service.set_person(outsider["name"], other, outsider)
    grok, grok_token = agents["grok"]
    claude, claude_token = agents["claude-code"]
    await memory(client, "set", grok_token, person, key="decision/test", value="private decision")
    assert (await memory(client, "get", other_token, person, key="decision/test",
                         user_id=person))["memory"] is None
    assert (await memory(client, "keys", other_token, person, user_id="*"))["total"] == 0
    assert (await memory(client, "search", other_token, person, query="private decision",
                         user_id="*"))["results"] == []
    await memory(client, "set", other_token, person, key="decision/test", value="other decision")
    assert (await memory(client, "get", grok_token, person,
                         key="decision/test"))["memory"]["value"] == "private decision"

    for name, token in ((grok, grok_token), (claude, claude_token)):
        await memory(client, "set", token, person, key="wip/current", value=name, user_id=person)
    for name, token in ((grok, grok_token), (claude, claude_token)):
        listing = await memory(client, "keys", token, person, prefix="wip/", user_id="*")
        assert [row["user_id"] for row in listing["keys"]] == [name]
    rows = await db_pool.fetch(
        "SELECT user_id, metadata->>'status' AS status FROM memories WHERE project=$1 AND key='wip/current'",
        person,
    )
    assert {(row["user_id"], row["status"]) for row in rows} == {(grok, None), (claude, None)}


async def test_legacy_duplicates_rank_once_and_support_guarded_updates(client, db_pool, family):
    person, agents = family
    key = "decision/legacy"
    versions = [("grok", "legacy first"), ("codex", "legacy newest")]
    async with db_pool.acquire() as conn:
        for harness, value in versions:
            name = agents[harness][0]
            await _upsert_memory(conn, "test", key, value, "project", name, person,
                                 "", "", await embed(value), value, None, None, name)
    token = agents["cursor"][1]
    item = (await memory(client, "get", token, person, key=key))["memory"]
    assert item["value"] == "legacy newest"
    assert item["user_id"] == agents["codex"][0]
    listing = await memory(client, "keys", token, person, prefix=key, limit=1)
    assert listing["total"] == 1
    assert listing["keys"][0]["user_id"] == item["user_id"]
    hits = await memory(client, "search", token, person, query="legacy newest")
    assert [row["value"] for row in hits["results"]] == ["legacy newest"]
    updated = await memory(client, "set", token, person, key=key, value="canonical update",
                           if_match=item["version"])
    assert updated["created"] is False
    updated_item = (await memory(client, "get", agents["grok"][1], person, key=key))["memory"]
    assert updated_item["user_id"] == person
    assert updated_item["value"] == "canonical update"


async def test_principal_flag_preserves_legacy_queries(client, db_pool, family, monkeypatch):
    person, agents = family
    monkeypatch.setattr(settings, "project_partition", "principal")
    token = agents["grok"][1]
    queries = []
    connections = set()
    acquire = asyncpg.Pool._acquire

    async def observed_acquire(pool, timeout):
        proxy = await acquire(pool, timeout)
        conn = proxy._con
        if pool is db_pool and conn not in connections:
            conn.add_query_logger(queries.append)
            connections.add(conn)
        return proxy

    with monkeypatch.context() as patch:
        patch.setattr(asyncpg.Pool, "_acquire", observed_acquire)
        try:
            stored = await memory(client, "set", token, person, key="decision/legacy",
                                  value="legacy decision", user_id="explicit")
            fetched = await memory(client, "get", token, person, key="decision/legacy",
                                   user_id="explicit")
            listed = await memory(client, "keys", token, person, user_id="explicit")
            found = await memory(client, "search", token, person, query="legacy decision",
                                 user_id="explicit")
        finally:
            for conn in connections:
                conn.remove_query_logger(queries.append)

    assert stored["user_id"] == fetched["memory"]["user_id"] == "explicit"
    assert listed["keys"][0]["user_id"] == found["results"][0]["user_id"] == "explicit"
    statements = [record.query for record in queries if "memories" in record.query]
    assert len(statements) == 9
    # Normalized statements captured from the same requests on origin/main.
    normalized = [" ".join(statement.split()) for statement in statements]
    digest = hashlib.sha256(json.dumps(normalized).encode()).hexdigest()
    assert digest == "01caa5042ed7e0b97d27c1c4dc63f584285561336067acd7187cfd625a8d0382"
    assert all("project_rows" not in query and "COALESCE(person, name)" not in query
               for query in (record.query for record in queries))


async def test_admin_can_set_and_clear_person_with_audit(client, db_pool, family):
    person, agents = family
    agent_name, agent_token = agents["grok"]
    _, admin_token = await principal_service.create_principal(
        f"admin-{person}", "agent", is_admin=True,
    )
    inactive = f"inactive-{person}"
    await principal_service.create_principal(inactive, "human")
    await principal_service.deactivate_principal(inactive)
    url = f"/admin/principals/{agent_name}/person"
    headers = {"Authorization": f"Bearer {admin_token}"}
    for candidate in (agent_name, inactive, f"missing-{person}"):
        assert (await client.put(url, headers=headers, json={"person": candidate})).status_code == 422
    assert (await client.put(url, headers={"Authorization": f"Bearer {agent_token}"},
                             json={"person": None})).status_code == 403
    for candidate in (person, None):
        response = await client.put(url, headers=headers, json={"person": candidate})
        assert response.status_code == 200, response.text
        assert response.json()["person"] == candidate
    records = await db_pool.fetch(
        """SELECT detail FROM audit_log WHERE action = 'principal.person.set'
           AND detail::jsonb->>'target' = $1 AND detail::jsonb->>'by' = $2 ORDER BY created_at""",
        agent_name, f"admin-{person}",
    )
    assert [json.loads(row["detail"])["person"] for row in records] == [person, None]
