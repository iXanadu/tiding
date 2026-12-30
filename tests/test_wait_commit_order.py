"""REMOTE-AGENT-1(i) hypothesis: a message whose transaction starts before,
and commits after, a later message is skipped by a `since` cursor.

created_at defaults to now(), the TRANSACTION START. A reader that advances
its cursor to the newest created_at it has seen can therefore pass a message
that was still uncommitted at the time, and never see it."""
import asyncio
from datetime import datetime, timezone

import pytest

from server.services.memory_service import INBOX_NAMESPACE

ADDR = "commitorder-seat"


async def _cleanup(db_pool):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope = 'inbox' AND user_id = $1", ADDR)


@pytest.mark.asyncio
async def test_slow_commit_is_not_skipped_by_the_cursor(client, db_pool):
    await _cleanup(db_pool)
    seed = await client.post("/memory/send", json={
        "to": ADDR, "body": "seed", "from_": "peer@elsewhere"})
    assert seed.status_code == 200, seed.text
    since = datetime.now(timezone.utc)
    await asyncio.sleep(0.05)

    conn = await db_pool.acquire()
    tx = conn.transaction()
    await tx.start()  # the slow sender's clock starts here
    committed = False
    try:
        await conn.execute("SELECT 1")
        await asyncio.sleep(0.3)
        fast = await client.post("/memory/send", json={
            "to": ADDR, "body": "fast", "from_": "peer@elsewhere"})
        assert fast.status_code == 200, fast.text
        await conn.execute(
            """INSERT INTO memories (key, value, scope, user_id, namespace,
                                     embedding, search_text, metadata)
               SELECT 'inbox/slow-commit', 'slow', scope, user_id, namespace,
                      embedding, search_text, metadata
               FROM memories WHERE key = $1""", seed.json()["id"])

        first = await client.post("/memory/inbox/wait", json={
            "listen_set": [ADDR], "reader_identity": "reader@m",
            "since": since.isoformat(), "timeout_seconds": 3})
        got = first.json()["messages"]
        cursor = max((m["created_at"] for m in got), default=since.isoformat())

        await tx.commit()
        committed = True

        second = await client.post("/memory/inbox/wait", json={
            "listen_set": [ADDR], "reader_identity": "reader@m",
            "since": cursor, "timeout_seconds": 3})
        bodies = [m["body"] for m in got + second.json()["messages"]]
        assert sorted(bodies) == ["fast", "slow"], (
            f"a message was skipped by the cursor: {bodies}")
        # While the slow sender was open, the newer message was held back
        # rather than handed out ahead of it.
        assert got == [], [m["body"] for m in got]
    finally:
        if not committed:
            await tx.rollback()
        await db_pool.release(conn)
        await _cleanup(db_pool)


@pytest.mark.asyncio
async def test_wait_cursor_sees_row_stamped_at_watermark(client, db_pool):
    """F4: cursor = watermark − 1µs, so a row at xact_start is visible after commit.

    The oldest open transaction sets watermark = its xact_start. Its INSERT
    stamps created_at at that same instant. Pass N holds the row back
    (created_at < watermark is false once it would be visible). Pass N+1
    with since=cursor must still see it.
    """
    addr = "cursor-boundary-seat"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope = 'inbox' AND user_id = $1", addr)
    seed = await client.post("/memory/send", json={
        "to": addr, "body": "seed", "from_": "peer@elsewhere"})
    assert seed.status_code == 200, seed.text
    since = datetime.now(timezone.utc).isoformat()
    await asyncio.sleep(0.05)

    conn = await db_pool.acquire()
    tx = conn.transaction()
    await tx.start()
    committed = False
    try:
        await conn.execute("SELECT 1")
        await conn.execute(
            """INSERT INTO memories (key, value, scope, user_id, namespace,
                                     embedding, search_text, metadata)
               SELECT 'inbox/at-watermark', 'held', scope, user_id, namespace,
                      embedding, search_text, metadata
               FROM memories WHERE key = $1""", seed.json()["id"])

        first = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "since": since, "timeout_seconds": 0})
        assert first.status_code == 200, first.text
        data = first.json()
        assert "held" not in [m["body"] for m in data["messages"]]
        cursor = data["cursor"]
        assert cursor

        await tx.commit()
        committed = True

        second = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "since": cursor, "timeout_seconds": 3})
        bodies = [m["body"] for m in second.json()["messages"]]
        assert "held" in bodies, (
            f"row at watermark missed by since=cursor: {bodies} cursor={cursor}")
    finally:
        if not committed:
            await tx.rollback()
        await db_pool.release(conn)
        async with db_pool.acquire() as c:
            await c.execute(
                "DELETE FROM memories WHERE scope = 'inbox' AND user_id = $1", addr)


@pytest.mark.asyncio
async def test_watermark_ignores_a_transaction_left_open_too_long(db_pool):
    """An idle-in-transaction session must not stall every wake."""
    from server.services import memory_service as ms

    conn = await db_pool.acquire()
    tx = conn.transaction()
    await tx.start()
    await conn.execute("SELECT 1")
    try:
        held = await ms.commit_watermark()
        old, ms.COMMIT_WATERMARK_MAX_HOLD_SECONDS = ms.COMMIT_WATERMARK_MAX_HOLD_SECONDS, 0
        try:
            free = await ms.commit_watermark()
        finally:
            ms.COMMIT_WATERMARK_MAX_HOLD_SECONDS = old
        assert held < free
    finally:
        await tx.rollback()
        await db_pool.release(conn)


@pytest.mark.asyncio
async def test_v1_long_open_writer_does_not_skip_later_commit(client, db_pool):
    """DEFAULT now() insert before arm, open >30s; later writer drains; recover once."""
    import asyncpg
    from server.config import settings

    addr = "v1-long-open"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope IN ('inbox','wake') AND user_id = $1", addr)
    slow = await asyncpg.connect(
        host=settings.db_host, port=settings.db_port,
        user=settings.db_user, database=settings.db_name,
        password=settings.db_password or None,
    )
    try:
        await slow.execute("BEGIN")
        await slow.execute(
            """INSERT INTO memories (key, value, scope, user_id, namespace, metadata)
               VALUES ('inbox/v1-slow', 'slow', 'inbox', $2, $1,
                       '{"from":"peer@elsewhere","intent":"action","status":"open"}'::jsonb)""",
            INBOX_NAMESPACE, addr,
        )
        arm = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "timeout_seconds": 0, "delivery_version": 1,
        })
        assert arm.status_code == 200, arm.text
        tokens = arm.json()
        await asyncio.sleep(31)
        fast = await client.post("/memory/send", json={
            "to": addr, "body": "fast", "from_": "peer@elsewhere", "intent": "action"})
        assert fast.status_code == 200, fast.text
        first = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "timeout_seconds": 0, "delivery_version": 1,
            "mail_after": tokens["mail_next"], "wake_after": tokens["wake_next"],
            "delivery_arm": tokens["delivery_arm"],
        })
        bodies = [m["body"] for m in first.json()["messages"]]
        assert bodies == ["fast"]
        assert "slow" not in bodies
        await slow.execute("COMMIT")
        second = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "timeout_seconds": 0, "delivery_version": 1,
            "mail_after": first.json()["mail_next"],
            "wake_after": first.json()["wake_next"],
            "delivery_arm": tokens["delivery_arm"],
        })
        got = bodies + [m["body"] for m in second.json()["messages"]]
        assert got == ["fast", "slow"]
        empty = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "timeout_seconds": 0, "delivery_version": 1,
            "mail_after": second.json()["mail_next"],
            "wake_after": second.json()["wake_next"],
        })
        assert empty.json()["messages"] == []
    finally:
        if not slow.is_closed():
            await slow.close()
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM memories WHERE scope IN ('inbox','wake') AND user_id = $1", addr)


@pytest.mark.asyncio
async def test_v1_begin_before_arm_insert_after_then_commit(client, db_pool):
    import asyncpg
    from server.config import settings

    addr = "v1-begin-before"
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope IN ('inbox','wake') AND user_id = $1", addr)
    writer = await asyncpg.connect(
        host=settings.db_host, port=settings.db_port,
        user=settings.db_user, database=settings.db_name,
        password=settings.db_password or None,
    )
    try:
        await writer.execute("BEGIN")
        arm = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "timeout_seconds": 0, "delivery_version": 1,
        })
        tokens = arm.json()
        await writer.execute(
            """INSERT INTO memories (key, value, scope, user_id, namespace, metadata)
               VALUES ('inbox/v1-after', 'late-insert', 'inbox', $2, $1,
                       '{"from":"peer@elsewhere","intent":"action","status":"open"}'::jsonb)""",
            INBOX_NAMESPACE, addr,
        )
        before = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "timeout_seconds": 0, "delivery_version": 1,
            "mail_after": tokens["mail_next"], "wake_after": tokens["wake_next"],
        })
        assert [m["body"] for m in before.json()["messages"]] == []
        await writer.execute("COMMIT")
        after = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": "reader@m",
            "timeout_seconds": 0, "delivery_version": 1,
            "mail_after": before.json()["mail_next"],
            "wake_after": before.json()["wake_next"],
        })
        assert [m["body"] for m in after.json()["messages"]] == ["late-insert"]
    finally:
        if not writer.is_closed():
            await writer.close()
        async with db_pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM memories WHERE scope IN ('inbox','wake') AND user_id = $1", addr)
