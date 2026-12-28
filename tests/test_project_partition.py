"""Project memory follows the person attached to an authenticated principal."""

import hashlib
import json
import runpy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from server.config import settings
from server.embeddings import embed
from server.services import memory_service, principal_service
from server.services.memory_service import _upsert_memory
from server.services.project_partition import (
    KeyFamily, classify_project_key, working_key_predicate,
)

pytestmark = pytest.mark.asyncio

HARNESSES = ("grok", "claude-code", "codex", "cursor")


KEY_FAMILIES = [
    (None, KeyFamily.KNOWLEDGE),
    ("", KeyFamily.KNOWLEDGE),
    ("startup", KeyFamily.KNOWLEDGE),
    ("startup-guide/example", KeyFamily.KNOWLEDGE),
    ("decision/x", KeyFamily.KNOWLEDGE),
    (" startup/next", KeyFamily.KNOWLEDGE),
    ("WİP/current", KeyFamily.KNOWLEDGE),
    ("wip/", KeyFamily.WIP),
    ("WIP/current", KeyFamily.WIP),
    ("StArTuP/next", KeyFamily.STARTUP),
    ("handoff/x", KeyFamily.HANDOFF),
    ("HANDOFF/x", KeyFamily.HANDOFF),
]


@pytest.mark.parametrize("key,family", KEY_FAMILIES)
async def test_project_key_classifier(key, family):
    assert classify_project_key(key) is family


async def test_project_predicate_matches_classifier(db_pool):
    keys = [key for key, _ in KEY_FAMILIES]
    rows = await db_pool.fetch(
        f"""
        SELECT {working_key_predicate()} AS working,
               {working_key_predicate(families=(KeyFamily.WIP,))} AS writer_only
        FROM unnest($1::text[]) WITH ORDINALITY AS x(key, position)
        ORDER BY position
        """,
        keys,
    )
    assert [tuple(row) for row in rows] == [
        (classify_project_key(key) is not KeyFamily.KNOWLEDGE,
         classify_project_key(key) is KeyFamily.WIP)
        for key in keys
    ]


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
async def test_harnesses_share_person_partition(client, db_pool, family, monkeypatch, writer):
    person, agents = family
    name, token = agents[writer]
    key = "decision/test"
    version = ""
    previous_write = None
    for value in (writer, f"{writer} updated"):
        with monkeypatch.context() as patch:
            embedding = AsyncMock(wraps=embed)
            patch.setattr(memory_service, "embed", embedding)
            result = await memory(client, "set", token, person, key=key, value=value,
                                  user_id="unrelated", if_match=version)
            embedding.assert_awaited_once()
        assert result["user_id"] == person
        version = result["version"]
        rows = await db_pool.fetch(
            """SELECT user_id, owner, value, created_at, written_at FROM memories
               WHERE namespace = 'test' AND project = $1 AND key = $2""",
            person, key,
        )
        assert {(row["user_id"], row["owner"], row["value"]) for row in rows} == {
            (person, name, value), (name, name, value),
        }
        assert rows[0]["created_at"] == rows[1]["created_at"]
        written_at = rows[0]["written_at"]
        assert written_at is not None and written_at == rows[1]["written_at"]
        assert previous_write is None or written_at > previous_write
        previous_write = written_at

    for _, reader in agents.values():
        item = await memory(client, "get", reader, person, key=key, user_id="*")
        assert item["memory"]["value"] == value
        assert item["memory"]["user_id"] == person
        listing = await memory(client, "keys", reader, person, prefix="decision/")
        assert [(row["user_id"], row["owner"]) for row in listing["keys"]] == [(person, name)]
        hits = await memory(client, "search", reader, person, query=value)
        assert [(row["key"], row["user_id"]) for row in hits["results"]] == [(key, person)]

    monkeypatch.setattr(settings, "project_partition", "principal")
    rolled_back = await memory(client, "get", token, person, key=key, user_id=name)
    assert rolled_back["memory"]["user_id"] == name
    assert rolled_back["memory"]["value"] == value


@pytest.mark.parametrize("writer", ["claude-code", "codex", "cursor"])
async def test_working_families_preserve_legacy_routing(client, db_pool, family, writer):
    person, agents = family
    name, token = agents[writer]
    keys = ["wip/current", "startup/next", "handoff/x", "decision/x", "startup"]
    for key in keys:
        expected_partition = name if key == "wip/current" else person
        result = await memory(client, "set", token, person, key=key.upper(),
                              value=f"legacy {key}", user_id="*")
        assert result["user_id"] == expected_partition
        copies = await db_pool.fetch(
            "SELECT user_id, owner FROM memories WHERE scope='project' AND project=$1 AND key=$2",
            person, key,
        )
        assert {tuple(row) for row in copies} == {(expected_partition, name), (name, name)}
        for reader, reader_token in agents.values():
            result = await memory(client, "get", reader_token, person, key=key, user_id="*")
            if reader != name and key == "wip/current":
                assert result["memory"] is None
            else:
                assert result["memory"]["user_id"] == expected_partition

    for reader, reader_token in agents.values():
        expected = {key: person for key in keys if key != "wip/current"}
        if reader == name:
            expected["wip/current"] = name
        listing = await memory(client, "keys", reader_token, person, user_id="*")
        assert {row["key"]: row["user_id"] for row in listing["keys"]} == expected
        hits = await memory(client, "search", reader_token, person, query="legacy", user_id="*")
        assert {row["key"]: row["user_id"] for row in hits["results"]} == expected


async def test_legacy_twin_failure_rolls_back_person_write(client, db_pool, family, monkeypatch):
    person, agents = family
    writer, token = agents["grok"]
    key = "decision/atomic"
    upsert = memory_service._upsert_memory
    first_write = None

    async def fail_legacy_write(conn, namespace, key, value, scope, user_id, project,
                                *args, **kwargs):
        nonlocal first_write
        if user_id == writer:
            value_in_transaction = await conn.fetchval(
                """SELECT value FROM memories
                   WHERE namespace = $1 AND key = $2 AND project = $3 AND user_id = $4""",
                namespace, key, project, person,
            )
            first_write = conn.is_in_transaction(), value_in_transaction
            await conn.execute("SELECT 1 / 0")
        return await upsert(conn, namespace, key, value, scope, user_id, project, *args, **kwargs)

    monkeypatch.setattr(memory_service, "_upsert_memory", fail_legacy_write)
    response = await client.post(
        "/memory/set",
        json={"namespace": "test", "scope": "project", "project": person,
              "key": key, "value": "atomic write"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 500
    assert first_write == (True, "atomic write")
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE namespace = 'test' AND project = $1 AND key = $2",
        person, key,
    ) == 0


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
    before_written_at = [
        statement.replace(", written_at)", ")").replace(", NOW())", ")")
        .replace(" written_at = EXCLUDED.written_at,", "")
        for statement in normalized
    ]
    assert hashlib.sha256(json.dumps(before_written_at).encode()).hexdigest() == (
        "01caa5042ed7e0b97d27c1c4dc63f584285561336067acd7187cfd625a8d0382"
    )
    digest = hashlib.sha256(json.dumps(normalized).encode()).hexdigest()
    assert digest == "39f01db533d3c3523072136e0858f833df4258bb34dac59a811e1f00e1fc8ef0"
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


async def seed_project_row(db_pool, project, key, user_id, owner, value, *, status=None,
                           created_at="2026-01-01"):
    metadata = json.dumps({"status": status}) if status else None
    async with db_pool.acquire() as conn:
        await _upsert_memory(conn, "test", key, value, "project", user_id, project,
                             "", "", await embed(value), value, None, metadata, owner)
        await conn.execute(
            """UPDATE memories SET created_at = $4::text::timestamptz, written_at = NULL
               WHERE namespace = 'test' AND project = $1 AND key = $2 AND user_id = $3""",
            project, key, user_id, created_at,
        )


async def mutate(client, verb, token, project, key, *, target=None):
    fields = {}
    if target is not None:
        field = "target_user_id" if verb == "supersede" else "user_id"
        fields[field] = target
    if verb != "forget":
        fields["reason"] = "test lifecycle target"
    return await client.post(
        f"/memory/{verb}",
        json={"namespace": "test", "scope": "project", "project": project, "key": key, **fields},
        headers={"Authorization": f"Bearer {token}"},
    )


async def physical_status(db_pool, project, key, user_id):
    return await db_pool.fetchrow(
        """SELECT COALESCE(metadata->>'status', 'live') AS status FROM memories
           WHERE namespace = 'test' AND project = $1 AND key = $2 AND user_id = $3""",
        project, key, user_id,
    )


@pytest.mark.parametrize("verb,retired", [
    ("flag_deletion", "deletion_requested"), ("supersede", "superseded"), ("forget", None),
])
@pytest.mark.parametrize("partition_name", ["own", "person", "sibling"])
async def test_implicit_lifecycle_stays_in_own_partitions(
    client, db_pool, family, verb, retired, partition_name,
):
    person, agents = family
    writer, token = agents["grok"]
    sibling, _ = agents["codex"]
    key = "decision/lifecycle"
    await seed_project_row(db_pool, person, key, sibling, sibling, "sibling copy",
                           created_at="2026-01-03")
    if partition_name != "sibling":
        target = writer if partition_name == "own" else person
        older = person if partition_name == "own" else writer
        await seed_project_row(db_pool, person, key, older, writer, "older eligible copy")
        await seed_project_row(db_pool, person, key, target, writer, "eligible copy",
                               created_at="2026-01-02")

    response = await mutate(client, verb, token, person, key)
    assert (await physical_status(db_pool, person, key, sibling))["status"] == "live"
    if partition_name != "sibling":
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "ok"
        for user_id in (target, older):
            updated = await physical_status(db_pool, person, key, user_id)
            assert (updated["status"] if updated else None) == retired
    else:
        if verb == "forget":
            assert response.status_code == 200
            assert response.json()["status"] == "not_found"
        else:
            assert response.status_code == 404
        response = await mutate(client, verb, token, person, key, target=sibling)
        assert response.status_code == (403 if verb == "forget" else 200), response.text
        updated = await physical_status(db_pool, person, key, sibling)
        assert updated["status"] == ("live" if verb == "forget" else retired)


@pytest.mark.parametrize("status", ["superseded", "deletion_requested"])
async def test_retired_twins_do_not_win_collapse(client, db_pool, family, status):
    person, agents = family
    key = "decision/live-twin"
    writer, token = agents["grok"]
    await seed_project_row(db_pool, person, key, writer, writer, "live copy")
    await seed_project_row(db_pool, person, key, person, writer, "newer retired copy",
                           status=status, created_at="2026-01-02")
    result = await memory(client, "get", token, person, key=key)
    assert result["memory"]["value"] == "live copy"
    results = await memory(client, "search", token, person, query="live copy",
                           include_superseded=True)
    assert [row["value"] for row in results["results"]] == ["live copy"]
    listing = await memory(client, "keys", token, person, prefix=key)
    assert [row["user_id"] for row in listing["keys"]] == [writer]
    if status == "superseded":
        updated = await memory(client, "set", token, person, key=key, value="guarded update",
                               if_match=result["memory"]["version"])
        assert updated["created"] is False


async def test_rewritten_legacy_copy_outranks_later_creation(client, db_pool, family):
    person, agents = family
    older, _ = agents["grok"]
    newer, reader_token = agents["codex"]
    key = "decision/rewrite"
    await seed_project_row(db_pool, person, key, older, older, "first value")
    await seed_project_row(db_pool, person, key, newer, newer, "sibling value",
                           created_at="2026-01-02")
    first_read = await memory(client, "get", reader_token, person, key=key)
    assert first_read["memory"]["user_id"] == newer

    value = "rewritten value"
    async with db_pool.acquire() as conn:
        await _upsert_memory(conn, "test", key, value, "project", older, person,
                             "", "", await embed(value), value, None, None, older)
        rows = await conn.fetch(
            """SELECT created_at, written_at FROM memories
               WHERE namespace = 'test' AND project = $1 AND key = $2
               ORDER BY created_at""",
            person, key,
        )
    assert rows[0]["created_at"] < rows[1]["created_at"] < rows[0]["written_at"]
    assert rows[1]["written_at"] is None
    item = (await memory(client, "get", reader_token, person, key=key))["memory"]
    assert item["value"] == value and item["user_id"] == older
    hits = await memory(client, "search", reader_token, person, query=value)
    assert [row["user_id"] for row in hits["results"]] == [older]
    listing = await memory(client, "keys", reader_token, person, prefix=key)
    assert [row["user_id"] for row in listing["keys"]] == [older]


async def test_equal_timestamps_prefer_person_then_partition_name(client, db_pool, family):
    person, agents = family
    key = "decision/tie"
    ids = sorted((agents["grok"][0], agents["codex"][0]), reverse=True)
    for user_id in ids:
        await seed_project_row(db_pool, person, key, user_id, user_id, "tie copy")
    token = agents["cursor"][1]
    assert (await memory(client, "get", token, person, key=key))["memory"]["user_id"] == ids[-1]
    await seed_project_row(db_pool, person, key, person, ids[0], "tie copy")
    for verb, fields, field in [
        ("get", {"key": key}, "memory"),
        ("search", {"query": "tie copy"}, "results"),
        ("keys", {"prefix": key}, "keys"),
    ]:
        rows = (await memory(client, verb, token, person, **fields))[field]
        if verb == "get":
            rows = [rows]
        assert [row["user_id"] for row in rows] == [person]


@pytest.mark.parametrize("verb,retired", [
    ("flag_deletion", "deletion_requested"), ("supersede", "superseded"), ("forget", None),
])
async def test_principal_mode_lifecycle_respects_explicit_partition(
    client, db_pool, family, monkeypatch, verb, retired,
):
    monkeypatch.setattr(settings, "project_partition", "principal")
    person, agents = family
    writer, token = agents["grok"]
    key = "decision/legacy-mutation"
    await seed_project_row(db_pool, person, key, writer, writer, "own copy")
    await seed_project_row(db_pool, person, key, person, writer, "newer person copy",
                           created_at="2026-01-02")
    if verb == "supersede":
        missing = await mutate(client, verb, token, person, key)
        assert missing.status_code == 422
    response = await mutate(client, verb, token, person, key, target=writer)
    assert response.status_code == 200, response.text
    row = await physical_status(db_pool, person, key, writer)
    assert (row["status"] if row else None) == retired
    assert (await physical_status(db_pool, person, key, person))["status"] == "live"


@pytest.mark.parametrize("writer", HARNESSES)
@pytest.mark.parametrize("target_kind", ["self", "person", "unnamed"])
@pytest.mark.parametrize("verb,retired", [
    ("flag_deletion", "deletion_requested"), ("supersede", "superseded"), ("forget", None),
])
async def test_person_mutation_hides_both_copies_from_all_harnesses(
    client, db_pool, family, writer, target_kind, verb, retired,
):
    person, agents = family
    name, token = agents[writer]
    key = "decision/harness-mutation"
    await memory(client, "set", token, person, key=key, value="shared decision")
    target = {"self": name, "person": person, "unnamed": None}[target_kind]
    response = await mutate(client, verb, token, person, key, target=target)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok"
    for user_id in (name, person):
        row = await physical_status(db_pool, person, key, user_id)
        assert (row["status"] if row else None) == retired
    for _, reader_token in agents.values():
        got = await memory(client, "get", reader_token, person, key=key, user_id="*")
        assert got["memory"] is None


@pytest.mark.parametrize("verb,retired", [
    ("flag_deletion", "deletion_requested"), ("supersede", "superseded"), ("forget", None),
])
@pytest.mark.parametrize("admin_override", [False, True])
async def test_explicit_lifecycle_touches_only_named_row(
    client, db_pool, family, verb, retired, admin_override,
):
    person, agents = family
    writer, token = agents["grok"]
    sibling, _ = agents["codex"]
    key = "decision/explicit-mutation"
    await memory(client, "set", token, person, key=key, value="shared decision")
    await seed_project_row(db_pool, person, key, sibling, sibling, "sibling copy")
    if admin_override:
        _, token = await principal_service.create_principal(
            f"admin-{person}", "agent", is_admin=True,
        )
    response = await mutate(client, verb, token, person, key, target=sibling)
    denied = verb == "forget" and not admin_override
    assert response.status_code == (403 if denied else 200), response.text
    row = await physical_status(db_pool, person, key, sibling)
    assert (row["status"] if row else None) == ("live" if denied else retired)
    for user_id in (person, writer):
        assert (await physical_status(db_pool, person, key, user_id))["status"] == "live"


async def test_person_rollback_report(client, db_pool, family, monkeypatch, capsys):
    report = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "scripts" / "silo-rollback-report.py"
    ))["report"]
    person, agents = family
    writer, token = agents["grok"]
    since = datetime.now(timezone.utc)
    for key in ("equal", "different", "missing", "forgotten", "old", "hidden-twin"):
        await memory(client, "set", token, person, key=key, value="shared decision")

    monkeypatch.setattr(settings, "project_partition", "principal")
    response = await mutate(client, "forget", token, person, "forgotten", target=writer)
    assert response.status_code == 200 and response.json()["status"] == "ok"
    await db_pool.execute(
        "DELETE FROM memories WHERE project = $1 AND key = 'missing' AND user_id = $2",
        person, writer,
    )
    await db_pool.execute(
        "UPDATE memories SET value = 'different' WHERE project = $1 AND key = 'different' AND user_id = $2",
        person, writer,
    )
    await db_pool.execute(
        "UPDATE memories SET written_at = $2::timestamptz - interval '1 second' WHERE project = $1 AND key = 'old'",
        person, since,
    )
    response = await mutate(client, "supersede", token, person, "hidden-twin", target=writer)
    assert response.status_code == 200
    reader_token = agents["claude-code"][1]

    expected = {
        "equal": "twin present and equal",
        "different": "twin present and different",
        "hidden-twin": "twin present and different",
        "missing": "twin missing",
        "forgotten": "person row is a forget leftover (twin gone)",
    }
    for retire in (False, True):
        async with db_pool.acquire() as conn:
            await report(conn, since, retire=retire)
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        rows = [row for row in rows if row["project"] == person]
        assert {row["key"]: row["twin_state"] for row in rows} == expected
        for row in rows:
            key = row["key"]
            assert datetime.fromisoformat(row["written_at"]) >= since
            action = "superseded" if key == "equal" else "untouched"
            assert row.get("action") == (action if retire else None)
            status = await physical_status(db_pool, person, key, person)
            assert status["status"] == ("superseded" if retire and key == "equal" else "live")

    got = await memory(client, "get", reader_token, person, key="equal", user_id="*")
    assert got["memory"]["user_id"] == writer
    assert got["memory"]["value"] == "shared decision"


async def test_person_duplicate_report(db_pool, family, capsys):
    script = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "scripts" / "silo-dup-report.py"
    ))
    person, agents = family
    writer = agents["grok"][0]
    sibling = agents["codex"][0]
    old = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new = datetime(2026, 1, 2, tzinfo=timezone.utc)
    decision = "é" * 200 + "beyond the preview"
    async with db_pool.acquire() as conn:
        await conn.executemany(
            """
            INSERT INTO memories
                (namespace, scope, project, key, user_id, value, created_at,
                 written_at, expires_at, metadata)
            VALUES ('test', 'project', $1, $2, $3, $4, $5, $6, $7, $8)
            """,
            [
                (person, key, partition, value, created, written, expires, metadata)
                for key, partition, value, created, written, expires, metadata in [
                    ("note/equal", person, "same", old, new, None, None),
                    ("note/equal", writer, "same", new, None, None, None),
                    ("note/changed", writer, "old", old, None, None, None),
                    ("note/changed", sibling, "new", new, None, None, None),
                    ("decision/conflict", person, decision, old, new, None, None),
                    ("decision/conflict", writer, "alternate", old, None, None, None),
                    ("wip/current", person, "one", old, None, None, None),
                    ("wip/current", writer, "two", new, None, None, None),
                    ("startup/next", person, "one", old, None, None, None),
                    ("startup/next", writer, "two", new, None, None, None),
                    ("handoff/x", person, "one", old, None, None, None),
                    ("handoff/x", writer, "two", new, None, None, None),
                    ("note/equal", "unrelated", "foreign", new, None, None, None),
                    ("single", writer, "live", old, None, None, None),
                    ("single", person, "expired", old, new, old, None),
                    ("single", sibling, "hidden", old, new, None, '{"status":"superseded"}'),
                    ("single", "unrelated", "other person", old, new, None, None),
                ]
            ],
        )
        snapshot = "SELECT * FROM memories WHERE project = $1 ORDER BY id"
        before = await conn.fetch(snapshot, person)
        result = await script["report"](conn, person)
        after = await conn.fetch(snapshot, person)

    assert len(after) == len(before) == 17
    assert after == before
    assert result["summary"] == {
        "total_groups": 3,
        "groups_by_prefix": {"decision/": 1, "note/": 2},
        "identical_groups": 1,
        "different_groups": 2,
        "decision_conflicts": 1,
    }
    assert {group["key"]: group["winner"] for group in result["groups"]} == {
        "decision/conflict": person,
        "note/changed": sibling,
        "note/equal": person,
    }
    equal = next(group for group in result["groups"] if group["key"] == "note/equal")
    assert equal["identical_values"] is True
    assert equal["copies"] == [
        {
            "user_id": partition,
            "timestamp": new.isoformat(),
            "value_length": 4,
            "value_hash": hashlib.sha256(b"same").hexdigest()[:12],
        }
        for partition in (person, writer)
    ]
    assert result["decision_conflicts"] == [{
        "namespace": "test",
        "project": person,
        "key": "decision/conflict",
        "copies": [
            {"user_id": person, "preview": decision[:200]},
            {"user_id": writer, "preview": "alternate"},
        ],
    }]
    assert "beyond the preview" not in json.dumps(result)
    script["print_report"](result)
    output = capsys.readouterr().out
    assert "Decision conflicts for owner review" in output
    assert decision[:200] in output
    assert "beyond the preview" not in output


async def test_working_state_inventory(client, db_pool, family, monkeypatch):
    report = runpy.run_path(str(
        Path(__file__).resolve().parents[1] / "scripts" / "working-state-inventory.py"
    ))["report"]
    person, agents = family
    writer, token = agents["claude-code"]
    for key in ("wip/current", "startup/next", "handoff/x", "startup", "decision/x"):
        await memory(client, "set", token, person, key=key, value="private payload")

    alias = f"canonical-{person}"
    foreign, _ = await principal_service.create_principal(f"foreign-{person}", "agent")
    monkeypatch.setattr(settings, "namespace_aliases", "test=canonical-test")

    class ReadOnlyConnection:
        def __init__(self, conn):
            self.conn = conn

        def transaction(self, **kwargs):
            return self.conn.transaction(**kwargs)

        async def fetch(self, *args):
            assert await self.conn.fetchval("SHOW transaction_read_only") == "on"
            return await self.conn.fetch(*args)

    async with db_pool.acquire() as conn:
        await conn.execute("INSERT INTO project_aliases(old_name, new_name) VALUES ($1, $2)", person, alias)
        try:
            await conn.execute("UPDATE principals SET active=false WHERE name=$1", writer)
            await conn.execute(
                """
                UPDATE memories SET value='other private payload', written_at=NOW(),
                    expires_at=NOW() - INTERVAL '1 day', metadata='{"status":"superseded"}'
                WHERE project=$1 AND key='handoff/x' AND user_id=$2
                """,
                person, writer,
            )
            await conn.execute(
                """
                INSERT INTO memories(namespace, scope, key, project, user_id, value, owner)
                VALUES ('test', 'project', 'handoff/unattributed', $1, 'unknown-writer', 'private payload', NULL),
                       ('test', 'project', 'handoff/ambiguous', $1, $2, 'private payload', $3)
                """,
                person, foreign["name"], writer,
            )
            rows = [row for row in await report(ReadOnlyConnection(conn)) if row["project"] == alias]
        finally:
            await conn.execute("DELETE FROM project_aliases WHERE old_name=$1", person)

    assert {"canonical-test"} == {row["namespace"] for row in rows}
    assert {"missing", "ambiguous"} == {row["assignment"] for row in rows}
    assert {None} == {row["proposed_lane"] for row in rows}
    assert "private payload" not in json.dumps(rows)
    assert {key: [row["copy_agreement"] for row in rows if row["key"] == key]
            for key in {row["key"] for row in rows}} == {
        "wip/current": ["not_expected"],
        "startup/next": ["match"],
        "handoff/x": ["different", "different"],
        "handoff/unattributed": ["missing"],
        "handoff/ambiguous": ["missing"],
    }
    mirror = next(row for row in rows if row["key"] == "startup/next")
    assert mirror["person"] == person
    assert {source["partition"] for source in mirror["sources"]} == {person, writer}
    assert len({source["row_id"] for source in mirror["sources"]}) == 2
    assert len({source["written_at"] for source in mirror["sources"]}) == 1
    assert {source["version"] for source in mirror["sources"]} == {
        memory_service.compute_version("private payload"),
    }
    divergent = [row["sources"][0] for row in rows if row["key"] == "handoff/x"]
    assert {(source["status"], source["expired"]) for source in divergent} == {
        ("live", False), ("superseded", True),
    }
    missing = next(row for row in rows if row["key"] == "handoff/unattributed")
    assert missing["person"] is None
    assert missing["person_resolution"] == missing["assignment"] == "missing"
    ambiguous = next(row for row in rows if row["key"] == "handoff/ambiguous")
    assert ambiguous["person"] is None
    assert ambiguous["person_resolution"] == ambiguous["assignment"] == "ambiguous"
    assert set(ambiguous["person_candidates"]) == {person, foreign["name"]}
