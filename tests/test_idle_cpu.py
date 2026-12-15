"""IDLE-CPU-1: the inbox/wait long-poll pushes its `since` cursor into SQL.

Before the fix every 2s poll fetched the newest 50 unread rows and dropped
the ones at/before the cursor in Python, so the query sorted the reader's
whole unread inbox each time. These tests pin that the cursor moved into the
SQL without changing what a waiter sees.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from server.services.memory_service import INBOX_NAMESPACE, inbox_list, inbox_list_page, wake_list_fresh


ADDR = "idlecpu-probe"


async def _cleanup(db_pool):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope IN ('inbox','wake') "
            "AND user_id LIKE 'idlecpu-%'")


async def _backdate(db_pool, key, when):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memories SET created_at = $2 WHERE key = $1", key, when)


@pytest.mark.asyncio
async def test_wait_returns_mail_that_arrives_after_since(client, db_pool):
    await _cleanup(db_pool)
    # A deep unread backlog older than the cursor (> the 50-row window) must
    # neither be returned nor hide the new arrival.
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    for i in range(55):
        r = await client.post("/memory/send", json={
            "to": ADDR, "body": f"old-{i}", "from_": "peer@elsewhere"})
        await _backdate(db_pool, r.json()["id"], old + timedelta(seconds=i))

    async def send_later():
        await asyncio.sleep(0.3)
        return await client.post("/memory/send", json={
            "to": ADDR, "body": "arrived", "from_": "peer@elsewhere"})

    wait = client.post("/memory/inbox/wait", json={
        "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
        "timeout_seconds": 6})  # since defaults to request arrival
    r, sent = await asyncio.gather(wait, send_later())
    assert sent.status_code == 200
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "ok"
    assert [m["body"] for m in data["messages"]] == ["arrived"]
    await _cleanup(db_pool)


@pytest.mark.asyncio
async def test_wait_ignores_unread_mail_older_than_since(client, db_pool):
    await _cleanup(db_pool)
    for i in range(3):
        r = await client.post("/memory/send", json={
            "to": ADDR, "body": f"stale-{i}", "from_": "peer@elsewhere"})
        assert r.status_code == 200
    cursor = (datetime.now(timezone.utc) + timedelta(milliseconds=1)).isoformat()
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
        "timeout_seconds": 1, "since": cursor})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "timeout"
    assert r.json()["messages"] == []
    await _cleanup(db_pool)


@pytest.mark.asyncio
async def test_wait_reads_a_naive_since_as_utc(client, db_pool):
    """NAIVE-CURSOR-1: a since with no offset means UTC, not server-local."""
    await _cleanup(db_pool)
    r = await client.post("/memory/send", json={
        "to": ADDR, "body": "recent", "from_": "peer@elsewhere"})
    assert r.status_code == 200
    naive = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(tzinfo=None)
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [ADDR], "reader_identity": f"{ADDR}@m",
        "timeout_seconds": 1, "since": naive.isoformat()})
    assert r.status_code == 200, r.text
    assert [m["body"] for m in r.json()["messages"]] == ["recent"]
    await _cleanup(db_pool)


@pytest.mark.asyncio
async def test_inbox_list_created_after(client, db_pool):
    await _cleanup(db_pool)
    base = datetime.now(timezone.utc) - timedelta(hours=2)
    keys = []
    for i in range(6):
        r = await client.post("/memory/send", json={
            "to": ADDR, "body": f"m{i}", "from_": "peer@elsewhere"})
        keys.append(r.json()["id"])
        await _backdate(db_pool, keys[-1], base + timedelta(minutes=i))

    kw = dict(listen_set=[ADDR], reader_identity=f"{ADDR}@m",
              unread_only=True, limit=50, newest_first=True)
    everything = await inbox_list(**kw)
    assert [m.body for m in everything] == [f"m{i}" for i in reversed(range(6))]

    # None is the old behaviour, exactly.
    assert [m.id for m in await inbox_list(**kw, created_after=None)] == \
        [m.id for m in everything]

    # Strictly-after: the row AT the cursor is excluded, like the old filter.
    cut = base + timedelta(minutes=2)
    after = await inbox_list(**kw, created_after=cut)
    assert [m.body for m in after] == ["m5", "m4", "m3"]
    assert [m.id for m in after] == [
        m.id for m in everything if m.created_at > cut]

    # LIMIT interplay: rows newer than the cursor are a prefix of the DESC
    # order, so a small window keeps the same rows either way.
    small = dict(kw, limit=2)
    old_way = [m for m in await inbox_list(**small) if m.created_at > cut]
    assert [m.id for m in await inbox_list(**small, created_after=cut)] == \
        [m.id for m in old_way]

    assert await inbox_list(**kw, created_after=base + timedelta(hours=1)) == []
    await _cleanup(db_pool)


@pytest.mark.asyncio
async def test_inbox_list_matches_single_partition_query(db_pool, monkeypatch):
    """Compare with the original ANY query, breaking timestamp ties by row id."""
    other, alias, sent = "idlecpu-other", "idlecpu-alias", "idlecpu-sent"
    monkeypatch.setattr("server.services.memory_service.expand_listen_set",
                        AsyncMock(return_value=[alias]))
    base = datetime.now(timezone.utc)
    mail = [
        (ADDR, 0, {}),
        (other, 1, {"status": None}),
        (alias, 2, {"status": "open"}),
        (ADDR, 2, {"from_principal": "sender"}),
        (other, 2, {"read_by": ["someone"]}),
        (ADDR, 2, {}),
        (sent, 3, {"from_principal": "sender"}),
        (sent, 4, {"from_principal": "someone"}),
        (ADDR, 5, {"read_by": ["reader"]}),
        (other, 6, {"read_labels_by_principal": {"sender": ["reader"]}}),
        (other, 7, {"status": "resolved"}),
        (ADDR, 8, {"status": "superseded"}),
        (ADDR, 9, {"archived": True}),
    ]
    listen = [ADDR.upper(), other, ADDR]
    cases = [
        dict(limit=20, newest_first=True, created_after=base + timedelta(seconds=2)),
        dict(limit=3),
        dict(limit=20, expand_addresses=False),
        dict(limit=20, reader_identity=None),
        dict(limit=20, unread_only=False, include_resolved=True),
        dict(limit=3, scoped_reader="sender", newest_first=True),
        dict(limit=20, scoped_reader="sender", sent_to=[sent, ADDR, sent]),
        dict(limit=4, scoped_reader="sender", sent_to=[sent], created_after=base,
             include_resolved=True),
        dict(limit=1, listen_set=[], expand_addresses=False, scoped_reader="sender", sent_to=[sent]),
        dict(limit=20, sent_to=[sent]),
    ]
    async with db_pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.executemany(
                """INSERT INTO memories (namespace, scope, user_id, key, value, created_at, metadata)
                   VALUES ($1, 'inbox', $2, $3, 'body', $4, $5)""",
                [(INBOX_NAMESPACE, addr, f"inbox/idlecpu-{i}", base + timedelta(seconds=t),
                  json.dumps(md)) for i, (addr, t, md) in enumerate(mail)])
            for case in cases:
                kw = dict(listen_set=listen, reader_identity="reader", unread_only=True,
                          include_resolved=False, newest_first=False, expand_addresses=True,
                          scoped_reader=None, sent_to=[], created_after=None) | case
                addresses = [a.lower() for a in kw["listen_set"]]
                if addresses and kw["expand_addresses"]:
                    addresses.append(alias)
                order = "DESC" if kw["newest_first"] else "ASC"
                read_by = ("metadata->'read_labels_by_principal'->$9::text"
                           if kw["scoped_reader"] is not None else "metadata->'read_by'")
                expected = await conn.fetch(
                    f"""
                    SELECT key, total FROM (
                        SELECT key, created_at, id, count(*) OVER () AS total FROM memories
                        WHERE namespace = $1 AND scope = $2
                          AND (user_id = ANY($3::text[]) OR
                               (user_id = ANY($10::text[]) AND metadata->>'from_principal' = $9))
                          AND COALESCE((metadata->>'archived')::bool, false) = false
                          AND ($7::bool OR COALESCE(metadata->>'status', $8) = $8)
                          AND (NOT $4::bool OR $5::text IS NULL
                               OR NOT COALESCE({read_by}, '[]'::jsonb) ? $5::text)
                          AND ($11::timestamptz IS NULL OR created_at > $11)
                        ORDER BY created_at DESC, id DESC LIMIT $6
                    ) recent ORDER BY created_at {order}, id {order}
                    """,
                    INBOX_NAMESPACE, "inbox", addresses, kw["unread_only"], kw["reader_identity"],
                    kw["limit"], kw["include_resolved"], "open", kw["scoped_reader"],
                    kw["sent_to"], kw["created_after"])
                observed = Mock(wraps=conn)
                actual, hidden = await inbox_list_page(connection=observed, **kw)
                assert [m.id for m in actual] == [r["key"] for r in expected], case
                assert hidden == expected[0]["total"] - len(expected), case
                assert len(observed.method_calls) == (2 if len(actual) == kw["limit"] else 1), case
        finally:
            await tx.rollback()


@pytest.mark.asyncio
async def test_wake_list_fresh_respects_since(client, db_pool):
    await _cleanup(db_pool)
    r = await client.post("/memory/wake", json={
        "to": ADDR, "ref": "huddle/old", "from_": "p"})
    old_id = r.json()["ids"][0]
    await _backdate(db_pool, old_id,
                    datetime.now(timezone.utc) - timedelta(minutes=10))
    r = await client.post("/memory/wake", json={
        "to": ADDR, "ref": "huddle/new", "from_": "p"})
    assert r.status_code == 200

    every = await wake_list_fresh([ADDR], reader_identity=f"{ADDR}@m")
    assert {w["ref"] for w in every} == {"huddle/old", "huddle/new"}

    since = datetime.now(timezone.utc) - timedelta(minutes=1)
    fresh = await wake_list_fresh([ADDR], since=since,
                                  reader_identity=f"{ADDR}@m")
    assert [w["ref"] for w in fresh] == ["huddle/new"]

    assert await wake_list_fresh(
        [ADDR], since=datetime.now(timezone.utc) + timedelta(seconds=1),
        reader_identity=f"{ADDR}@m") == []
    await _cleanup(db_pool)


@pytest.mark.asyncio
async def test_cursor_edges_ties_offsets_addresses_and_wake_backlog(client, db_pool):
    """IDLE-CPU-TESTS-1: tied timestamps across the LIMIT boundary, several
    addresses, non-UTC cursor offsets, and a wake backlog above 50."""
    await _cleanup(db_pool)
    other = "idlecpu-probe-2"
    tied = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    for i, to in enumerate([ADDR, other, ADDR, other]):
        r = await client.post("/memory/send", json={
            "to": to, "body": f"tie-{i}", "from_": "peer@elsewhere"})
        await _backdate(db_pool, r.json()["id"], tied)
    for i, to in enumerate([ADDR, other]):
        r = await client.post("/memory/send", json={
            "to": to, "body": f"new-{i}", "from_": "peer@elsewhere"})
        await _backdate(db_pool, r.json()["id"], tied + timedelta(minutes=i + 1))

    kw = dict(listen_set=[ADDR, other], reader_identity=f"{ADDR}@m",
              unread_only=True, newest_first=True)
    plus5 = timezone(timedelta(hours=5))
    minus8 = timezone(timedelta(hours=-8))
    at_tie = tied.astimezone(plus5)
    before_tie = (tied - timedelta(seconds=1)).astimezone(minus8)

    after = await inbox_list(**kw, limit=50, created_after=at_tie)
    assert sorted(m.body for m in after) == ["new-0", "new-1"]
    every = await inbox_list(**kw, limit=50, created_after=before_tie)
    assert sorted(m.body for m in every) == sorted(
        ["tie-0", "tie-1", "tie-2", "tie-3", "new-0", "new-1"])

    for limit in (1, 2, 3, 4, 5):
        old_way = [m.id for m in await inbox_list(**kw, limit=limit)
                   if m.created_at > before_tie]
        new_way = [m.id for m in await inbox_list(
            **kw, limit=limit, created_after=before_tie)]
        assert new_way == old_way, limit

    old = datetime.now(timezone.utc) - timedelta(minutes=30)
    for i in range(55):
        r = await client.post("/memory/wake", json={
            "to": ADDR, "ref": f"huddle/old-{i}", "from_": "p"})
        await _backdate(db_pool, r.json()["ids"][0], old)
    r = await client.post("/memory/wake", json={
        "to": ADDR, "ref": "huddle/fresh", "from_": "p"})
    since = (datetime.now(timezone.utc) - timedelta(minutes=1)).astimezone(minus8)
    fresh = await wake_list_fresh([ADDR], since=since, reader_identity=f"{ADDR}@m")
    assert [w["ref"] for w in fresh] == ["huddle/fresh"]
    await _cleanup(db_pool)


@pytest.mark.asyncio
async def test_created_at_index_is_in_the_schema(db_pool):
    async with db_pool.acquire() as conn:
        idx = await conn.fetchval(
            "SELECT indexdef FROM pg_indexes "
            "WHERE indexname = 'idx_memories_ns_scope_uid_created'")
    assert idx is not None
    assert "(namespace, scope, user_id, created_at DESC)" in idx


@pytest.mark.asyncio
async def test_handled_verdict_lookups_are_indexed(db_pool):
    """INBOX-HANDLED-SCAN-1: the reply and thread lookups behind every
    listing's handled verdict use their indexes, whatever rows and planner
    statistics earlier tests left behind."""
    async with db_pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            await conn.execute("""
                TRUNCATE memories;
                INSERT INTO memories (id, namespace, scope, key, value, metadata)
                SELECT i, 'fleet', 'inbox', i::text, '',
                       jsonb_build_object('in_reply_to', i, 'thread_id', i)
                FROM generate_series(1, 500) i;
                ANALYZE memories;
            """)
            for field, index in (
                ("in_reply_to", "idx_memories_ns_scope_in_reply_to"),
                ("thread_id", "idx_memories_ns_scope_thread"),
            ):
                plan = [r[0] for r in await conn.fetch(
                    "EXPLAIN SELECT 1 FROM memories WHERE namespace = $1 AND scope = $2"
                    f" AND metadata->>'{field}' = ANY($3::text[])",
                    "fleet", "inbox", ["1"])]
                assert any(index in line for line in plan), plan
                assert any("Index Cond:" in line and field in line for line in plan), plan
        finally:
            await tx.rollback()
