"""WATCH-CUT-DELIVERY-1 server half: forward-window paging never skips a row."""
import asyncio
import base64
import json
import socket
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from server.main import app
from server.routers import memory
from server.services.memory_service import (
    FORWARD_WINDOW_LIMIT,
    INBOX_NAMESPACE,
    WAKE_SCOPE,
    _delivery_page_sql,
)
from tests.v1_delivery_oracle import assert_v1_exact_ids, drain_v1_stream


def _addr(prefix="wcd"):
    return f"{prefix}-{uuid4().hex[:12]}"


async def _cleanup(db_pool, *addrs):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope IN ('inbox','wake') AND user_id = ANY($1::text[])",
            list(addrs),
        )


async def _insert_mail(conn, addr, body, created_at, from_="peer@elsewhere", intent="action"):
    key = f"inbox/{uuid4()}"
    await conn.execute(
        """INSERT INTO memories (namespace, scope, user_id, key, value, created_at, metadata)
           VALUES ($1, 'inbox', $2, $3, $4, $5, $6::jsonb)""",
        INBOX_NAMESPACE, addr, key, body, created_at,
        json.dumps({"from": from_, "intent": intent, "status": "open"}),
    )
    return key


async def _insert_wake(conn, addr, ref, created_at, from_="peer@elsewhere"):
    key = f"wake/{uuid4()}"
    await conn.execute(
        """INSERT INTO memories (namespace, scope, user_id, key, value, created_at,
                                 expires_at, metadata)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)""",
        INBOX_NAMESPACE, WAKE_SCOPE, addr, key, ref, created_at,
        datetime.now(timezone.utc) + timedelta(hours=1),
        json.dumps({"kind": "wake", "ref": ref, "from": from_}),
    )
    return key


async def _drain_inbox(client, listen, reader, since, limit=FORWARD_WINDOW_LIMIT):
    seen = []
    cursor = since.isoformat() if isinstance(since, datetime) else since
    for _ in range(32):
        r = await client.post("/memory/inbox", json={
            "listen_set": listen, "reader_identity": reader,
            "watch_since": cursor, "limit": limit, "unread_only": False,
        })
        assert r.status_code == 200, r.text
        data = r.json()
        assert "mail_cursor" in data
        batch = data["messages"]
        if not batch:
            return seen, data
        seen.extend(batch)
        cursor = data["mail_cursor"]
    raise AssertionError("forward window did not drain")


@pytest.mark.asyncio
async def test_forward_pages_51_and_cross_address_exactly_once(client, db_pool):
    a, b = _addr("wcd51"), _addr("wcdx")
    await _cleanup(db_pool, a, b)
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    async with db_pool.acquire() as conn:
        for i in range(51):
            await _insert_mail(conn, a, f"a-{i:03d}", base + timedelta(seconds=i))
        for i in range(60):
            await _insert_mail(conn, b, f"b-{i:03d}",
                               base + timedelta(seconds=i, milliseconds=500))
    since = base - timedelta(seconds=1)
    seen_a, _ = await _drain_inbox(client, [a], f"{a}@m", since)
    assert [m["body"] for m in seen_a] == [f"a-{i:03d}" for i in range(51)]
    assert len({m["id"] for m in seen_a}) == 51

    seen_both, _ = await _drain_inbox(client, [a, b], f"{a}@m", since)
    bodies = [m["body"] for m in seen_both]
    expected = []
    for i in range(60):
        if i < 51:
            expected.append(f"a-{i:03d}")
        expected.append(f"b-{i:03d}")
    assert bodies == expected
    assert len(set(bodies)) == 111
    await _cleanup(db_pool, a, b)


@pytest.mark.asyncio
async def test_timestamp_tie_spanning_the_50_boundary(client, db_pool):
    addr = _addr("wcdtie")
    await _cleanup(db_pool, addr)
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    tie = base + timedelta(seconds=49)
    async with db_pool.acquire() as conn:
        for i in range(49):
            await _insert_mail(conn, addr, f"pre-{i:02d}", base + timedelta(seconds=i))
        for i in range(3):
            await _insert_mail(conn, addr, f"tie-{i}", tie)
        await _insert_mail(conn, addr, "after", tie + timedelta(seconds=1))
    since = base - timedelta(seconds=1)
    r1 = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "watch_since": since.isoformat(), "limit": 50, "unread_only": False,
    })
    assert r1.status_code == 200, r1.text
    first = r1.json()["messages"]
    bodies = [m["body"] for m in first]
    assert bodies[:49] == [f"pre-{i:02d}" for i in range(49)]
    assert sorted(bodies[49:]) == ["tie-0", "tie-1", "tie-2"]
    assert "after" not in bodies
    cursor = r1.json()["mail_cursor"]
    assert datetime.fromisoformat(cursor.replace("Z", "+00:00")) == tie

    r2 = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "watch_since": cursor, "limit": 50, "unread_only": False,
    })
    assert [m["body"] for m in r2.json()["messages"]] == ["after"]
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_all_filtered_page_still_advances(client, db_pool):
    addr = _addr("wcdfyi")
    await _cleanup(db_pool, addr)
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    async with db_pool.acquire() as conn:
        for i in range(50):
            await _insert_mail(conn, addr, f"fyi-{i:02d}",
                               base + timedelta(seconds=i), intent="fyi")
        await _insert_mail(conn, addr, "real", base + timedelta(seconds=50),
                           intent="action")
    since = (base - timedelta(seconds=1)).isoformat()
    first = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "since": since, "timeout_seconds": 0,
    })
    assert first.status_code == 200, first.text
    data = first.json()
    assert data["messages"] == []
    cursor = data["cursor"]
    assert cursor
    second = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "since": cursor, "timeout_seconds": 0,
    })
    assert [m["body"] for m in second.json()["messages"]] == ["real"]
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_commit_after_watermark_is_picked_up_next_page(client, db_pool, monkeypatch):
    addr = _addr("wcdlate")
    await _cleanup(db_pool, addr)
    base = datetime.now(timezone.utc) - timedelta(minutes=1)
    async with db_pool.acquire() as conn:
        await _insert_mail(conn, addr, "seed", base)

    hit, proceed = asyncio.Event(), asyncio.Event()
    original = memory.commit_watermark

    async def gated(connection=None):
        wm = await original(connection=connection)
        if not hit.is_set():
            hit.set()
            await proceed.wait()
        return wm

    monkeypatch.setattr(memory, "commit_watermark", gated)
    since = (base - timedelta(seconds=1)).isoformat()
    task = asyncio.create_task(client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "watch_since": since, "limit": 50, "unread_only": False,
    }))
    await asyncio.wait_for(hit.wait(), timeout=5)
    late = await client.post("/memory/send", json={
        "to": addr, "body": "late", "from_": "peer@elsewhere", "intent": "action"})
    assert late.status_code == 200, late.text
    proceed.set()
    first = await asyncio.wait_for(task, timeout=5)
    assert first.status_code == 200, first.text
    bodies = [m["body"] for m in first.json()["messages"]]
    assert "late" not in bodies
    assert "seed" in bodies
    cursor = first.json()["mail_cursor"]
    second = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "watch_since": cursor, "limit": 50, "unread_only": False,
    })
    assert "late" in [m["body"] for m in second.json()["messages"]]
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_mixed_mail_and_wakes_use_min_frontier(client, db_pool):
    addr = _addr("wcdmix")
    await _cleanup(db_pool, addr)
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    async with db_pool.acquire() as conn:
        for i in range(30):
            await _insert_mail(conn, addr, f"m-{i:02d}", base + timedelta(seconds=i))
        for i in range(60):
            await _insert_wake(conn, addr, f"huddle/w-{i:02d}",
                               base + timedelta(seconds=i))
    since = (base - timedelta(seconds=1)).isoformat()
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "since": since, "timeout_seconds": 0, "include_fyi": True,
    })
    assert r.status_code == 200, r.text
    data = r.json()
    cursor = datetime.fromisoformat(data["cursor"].replace("Z", "+00:00"))
    assert [m["body"] for m in data["messages"]] == [f"m-{i:02d}" for i in range(30)]
    first_refs = [w["ref"] for w in data["wakes"]]
    assert first_refs == [f"huddle/w-{i:02d}" for i in range(50)]
    last_wake_at = datetime.fromisoformat(data["wakes"][-1]["at"])
    assert cursor == last_wake_at
    nxt = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "since": data["cursor"], "timeout_seconds": 0, "include_fyi": True,
    })
    rest = [w["ref"] for w in nxt.json()["wakes"]]
    assert first_refs + rest == [f"huddle/w-{i:02d}" for i in range(60)]
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_timeout_cursor_is_watermark_minus_one_us(client, db_pool, monkeypatch):
    addr = _addr("wcdto")
    await _cleanup(db_pool, addr)
    fixed = datetime.now(timezone.utc) + timedelta(minutes=5)

    async def _wm(connection=None):
        return fixed

    monkeypatch.setattr(memory, "commit_watermark", _wm)
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "timeout_seconds": 0,
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "timeout"
    got = datetime.fromisoformat(data["cursor"].replace("Z", "+00:00"))
    assert got == fixed - timedelta(microseconds=1)
    assert "arm" in data
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_plain_inbox_bytes_unchanged_without_watch_since(client, db_pool):
    addr = _addr("wcdplain")
    await _cleanup(db_pool, addr)
    assert (await client.post("/memory/send", json={
        "to": addr, "body": "hello", "from_": "peer@elsewhere"})).status_code == 200
    payload = {"listen_set": [addr], "reader_identity": f"{addr}@m", "unread_only": False}
    r1 = await client.post("/memory/inbox", json=payload)
    r2 = await client.post("/memory/inbox", json=payload)
    assert r1.status_code == r2.status_code == 200
    assert r1.content == r2.content
    assert b"mail_cursor" not in r1.content
    assert "mail_cursor" not in r1.json()
    with_watch = await client.post("/memory/inbox", json={
        **payload, "watch_since": "2000-01-01T00:00:00Z", "mark_delivered": True,
    })
    assert "mail_cursor" in with_watch.json()
    delivered = await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE user_id = $1 AND metadata->'delivered_to' ? $2",
        addr, f"{addr}@m")
    assert delivered == 0
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_unclaimed_wait_stream_sends_early_bytes_without_renewal(
        client, db_pool, monkeypatch):
    addr = _addr("wcdstream")
    await _cleanup(db_pool, addr)
    beats = []

    async def record_beat(*args, **kwargs):
        beats.append((args, kwargs))
        raise AssertionError("unclaimed X-Wait-Stream must not beat or renew")

    monkeypatch.setattr(memory, "watch_beat", record_beat)
    monkeypatch.setattr(memory, "_WAIT_STREAM_INTERVAL_S", 0.05)
    monkeypatch.setattr(memory.settings, "inbox_authz_mode", "off")

    body = json.dumps({
        "listen_set": [addr],
        "reader_identity": f"{addr}@m",
        "timeout_seconds": 8,
    }).encode()
    started = asyncio.Event()
    sent = []

    async def receive():
        if not getattr(receive, "sent", False):
            receive.sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(60)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.start":
            started.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/memory/inbox/wait",
        "raw_path": b"/memory/inbox/wait",
        "query_string": b"",
        "headers": [
            (b"host", b"localhost"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"x-wait-stream", b"1"),
        ],
        "client": ("127.0.0.1", 9),
        "server": ("localhost", 80),
    }
    task = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert not task.done()
        start = next(m for m in sent if m["type"] == "http.response.start")
        header_map = {k.decode().lower(): v.decode() for k, v in start["headers"]}
        assert header_map.get("x-watch-status") is None
        await asyncio.sleep(0.2)
        bodies = [m.get("body") for m in sent if m.get("body")]
        assert any(chunk == b"\n" for chunk in bodies)
        assert not any(chunk and chunk.strip().startswith(b"{") for chunk in bodies)
        assert beats == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_unclaimed_wait_without_stream_header_is_buffered_json(client, db_pool):
    addr = _addr("wcdnostream")
    await _cleanup(db_pool, addr)
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m", "timeout_seconds": 0,
    })
    assert r.status_code == 200
    assert "X-Watch-Status" not in r.headers
    assert r.content.startswith(b"{")
    assert "watch_status" not in r.json()
    await _cleanup(db_pool, addr)


# --- v1 snapshot-difference tokens -----------------------------------------

from server.services import delivery_cursor as dcur
from server.services.delivery_cursor import decode_delivery_token, listen_context


async def _arm_v1(client, listen, reader):
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": listen, "reader_identity": reader,
        "timeout_seconds": 0, "delivery_version": 1,
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["delivery_version"] == 1
    assert data["delivery_arm"]
    assert data["mail_next"]
    assert data["wake_next"]
    assert data["mail_more"] is False
    assert data["wake_more"] is False
    return data


async def _drain_v1_inbox(client, listen, reader, mail_after, limit=FORWARD_WINDOW_LIMIT,
                          extra=None):
    payload = {
        "listen_set": listen, "reader_identity": reader,
        "delivery_version": 1, "unread_only": False, "limit": limit,
        "mail_after": mail_after,
        **(extra or {}),
    }
    return await drain_v1_stream(client, payload)


async def _direct_connect():
    import asyncpg
    from server.config import settings
    return await asyncpg.connect(
        host=settings.db_host, port=settings.db_port,
        user=settings.db_user, database=settings.db_name,
        password=settings.db_password or None,
    )


def test_delivery_token_roundtrip_and_context():
    ctx = listen_context(["Seat@Host", "seat@host", " other "])
    ctx2 = listen_context(["seat@host", "other"])
    assert ctx == ctx2
    snap = dcur.DeliverySnapshot(h=100, p=(90, 95))
    pos = dcur.completed_position(snap, stream="mail", context=ctx)
    token = dcur.encode_delivery_token(pos)
    assert token.startswith("v1.")
    back = decode_delivery_token(token, stream="mail", context=ctx)
    assert back.t.h == 100 and back.t.p == (90, 95) and back.completed
    with pytest.raises(dcur.DeliveryCursorError):
        decode_delivery_token(token, stream="wake", context=ctx)
    with pytest.raises(dcur.DeliveryCursorError):
        decode_delivery_token(token, stream="mail", context="nope")
    mid = dcur.DeliveryPosition(
        t=dcur.DeliverySnapshot(h=120, p=(118,)),
        s=snap, last_xid=110, last_id=7, stream="mail", context=ctx,
    )
    mid_tok = dcur.encode_delivery_token(mid)
    got = decode_delivery_token(mid_tok, stream="mail", context=ctx)
    assert got.last_xid == 110 and got.last_id == 7 and got.s.h == 100
    arm = dcur.encode_delivery_arm(snap, context=ctx)
    arm_snap = dcur.decode_delivery_arm(arm, context=ctx)
    assert arm_snap == snap


@pytest.mark.asyncio
async def test_v1_arm_only_then_drain_51_and_cross_address(client, db_pool):
    a, b = _addr("v151"), _addr("v1x")
    await _cleanup(db_pool, a, b)
    arm = await _arm_v1(client, [a], f"{a}@m")
    ids_a = []
    async with db_pool.acquire() as conn:
        for i in range(51):
            ids_a.append(await _insert_mail(
                conn, a, f"a-{i:03d}", datetime.now(timezone.utc)))
        for i in range(60):
            await _insert_mail(conn, b, f"b-{i:03d}", datetime.now(timezone.utc))
    await assert_v1_exact_ids(
        client, ids_a,
        {
            "listen_set": [a], "reader_identity": f"{a}@m",
            "delivery_version": 1, "unread_only": False, "limit": FORWARD_WINDOW_LIMIT,
            "mail_after": arm["mail_next"],
        },
    )
    arm_both = await _arm_v1(client, [a, b], f"{a}@m")
    late = await client.post("/memory/send", json={
        "to": a, "body": "after-arm", "from_": "peer@elsewhere", "intent": "action"})
    assert late.status_code == 200
    await assert_v1_exact_ids(
        client, [late.json()["id"]],
        {
            "listen_set": [a, b], "reader_identity": f"{a}@m",
            "delivery_version": 1, "unread_only": False, "limit": FORWARD_WINDOW_LIMIT,
            "mail_after": arm_both["mail_next"],
        },
    )
    await _cleanup(db_pool, a, b)


@pytest.mark.asyncio
async def test_delivery_xid_numeric_order_not_text_alias(db_pool):
    """Text-alias ORDER BY would sort 100 before 99 and 10 before 9."""

    async def pages(conn, scope, addr, xids, limit):
        await conn.execute("ALTER TABLE memories DISABLE TRIGGER assign_delivery_xid")
        try:
            for x in xids:
                if scope == WAKE_SCOPE:
                    await conn.execute(
                        """INSERT INTO memories (namespace, scope, user_id, key, value,
                             search_text, delivery_xid, expires_at)
                           VALUES ($1, $2, $3, $4, $5, '', $6::text::xid8,
                                   NOW() + interval '1 hour')""",
                        INBOX_NAMESPACE, scope, addr, f"{scope}/{x}", str(x), str(x),
                    )
                else:
                    await conn.execute(
                        """INSERT INTO memories (namespace, scope, user_id, key, value,
                             search_text, delivery_xid)
                           VALUES ($1, $2, $3, $4, $5, '', $6::text::xid8)""",
                        INBOX_NAMESPACE, scope, addr, f"{scope}/{x}", str(x), str(x),
                    )
        finally:
            await conn.execute("ALTER TABLE memories ENABLE TRIGGER assign_delivery_xid")
        if scope == WAKE_SCOPE:
            match = """
                    FROM memories
                    WHERE namespace = $1 AND scope = $2
                      AND user_id = addr
                      AND expires_at > NOW()"""
        else:
            match = """
                    FROM memories
                    WHERE namespace = $1
                      AND scope = $2
                      AND user_id = addr"""
        got = []
        last_xid, last_id = None, None
        n1 = limit + 1
        for _ in range(8):
            args = [INBOX_NAMESPACE, scope, [addr], n1, "0", "1000", [], []]
            seek = ""
            if last_xid is not None:
                args.extend([str(last_xid), last_id])
                seek = (
                    "AND (memories.delivery_xid, memories.id) > "
                    "($9::text::xid8, $10::bigint)"
                )
            sql = _delivery_page_sql(
                match, n1="$4", sh="$5", th="$6", tp="$7", holes="$8", seek=seek,
            )
            rows = await conn.fetch(sql, *args)
            consumed = rows[:limit]
            got.append([int(r["delivery_xid"]) for r in consumed])
            if consumed:
                last_xid = int(consumed[-1]["delivery_xid"])
                last_id = int(consumed[-1]["id"])
            if len(rows) <= limit:
                break
        else:
            raise AssertionError("injected xid pages did not drain")
        empty_args = [INBOX_NAMESPACE, scope, [addr], n1, "0", "1000", [], []]
        empty_seek = ""
        if last_xid is not None:
            empty_args.extend([str(last_xid), last_id])
            empty_seek = (
                "AND (memories.delivery_xid, memories.id) > "
                "($9::text::xid8, $10::bigint)"
            )
        empty_sql = _delivery_page_sql(
            match, n1="$4", sh="$5", th="$6", tp="$7", holes="$8", seek=empty_seek,
        )
        empty = await conn.fetch(empty_sql, *empty_args)
        got.append([int(r["delivery_xid"]) for r in empty])
        return got

    async with db_pool.acquire() as conn:
        for scope in ("inbox", WAKE_SCOPE):
            a99 = _addr(f"xid99{scope[:1]}")
            a9 = _addr(f"xid9{scope[:1]}")
            await conn.execute(
                "DELETE FROM memories WHERE scope = $1 AND user_id = ANY($2::text[])",
                scope, [a99, a9],
            )
            try:
                assert await pages(conn, scope, a99, [99, 100], 1) == [
                    [99], [100], [],
                ]
                assert await pages(conn, scope, a9, [9, 10, 90], 2) == [
                    [9, 10], [90], [],
                ]
            finally:
                await conn.execute(
                    "DELETE FROM memories WHERE scope = $1 AND user_id = ANY($2::text[])",
                    scope, [a99, a9],
                )


@pytest.mark.asyncio
async def test_v1_from_beginning_drains_mixed_addresses_exactly_once(client, db_pool):
    a, b = _addr("v1beg"), _addr("v1begb")
    await _cleanup(db_pool, a, b)
    ids = []
    async with db_pool.acquire() as conn:
        for i in range(51):
            ids.append(await _insert_mail(
                conn, a, f"a-{i:03d}", datetime.now(timezone.utc)))
        for i in range(60):
            ids.append(await _insert_mail(
                conn, b, f"b-{i:03d}", datetime.now(timezone.utc)))
    r = await client.post("/memory/inbox", json={
        "listen_set": [a, b], "reader_identity": f"{a}@m",
        "delivery_version": 1, "unread_only": False, "limit": 50,
    })
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["delivery_arm"]
    assert first["mail_more"] is True
    first_ids = [m["id"] for m in first["messages"]]
    await assert_v1_exact_ids(
        client, ids,
        {
            "listen_set": [a, b], "reader_identity": f"{a}@m",
            "delivery_version": 1, "unread_only": False, "limit": 50,
            "mail_after": first["mail_next"],
        },
        already=first_ids,
    )
    await _cleanup(db_pool, a, b)


@pytest.mark.asyncio
async def test_v1_same_xid_51_partitions_by_id(client, db_pool):
    addr = _addr("v1xid")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    writer = await _direct_connect()
    try:
        await writer.execute("BEGIN")
        keys = []
        for i in range(51):
            keys.append(await _insert_mail(
                writer, addr, f"same-{i:02d}", datetime.now(timezone.utc)))
        await writer.execute("COMMIT")
    finally:
        await writer.close()
    await assert_v1_exact_ids(
        client, keys,
        {
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "unread_only": False, "limit": 50,
            "mail_after": arm["mail_next"],
        },
    )
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_late_hole_mid_pagination_then_exactly_once(client, db_pool):
    addr = _addr("v1hole")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    writer = await _direct_connect()
    try:
        await writer.execute("BEGIN")
        hole_id = await _insert_mail(writer, addr, "hole", datetime.now(timezone.utc))
        async with db_pool.acquire() as conn:
            vis_ids = []
            for i in range(51):
                vis_ids.append(await _insert_mail(
                    conn, addr, f"vis-{i:02d}", datetime.now(timezone.utc)))
        first = await client.post("/memory/inbox", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "mail_after": arm["mail_next"],
            "unread_only": False, "limit": 50,
        })
        assert first.status_code == 200, first.text
        data = first.json()
        assert data["mail_more"] is True
        assert hole_id not in [m["id"] for m in data["messages"]]
        first_ids = [m["id"] for m in data["messages"]]
        await writer.execute("COMMIT")
        await assert_v1_exact_ids(
            client, vis_ids + [hole_id],
            {
                "listen_set": [addr], "reader_identity": f"{addr}@m",
                "delivery_version": 1, "unread_only": False, "limit": 50,
                "mail_after": data["mail_next"],
            },
            already=first_ids,
        )
    finally:
        if not writer.is_closed():
            await writer.close()
        await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_commit_between_snapshot_and_listing_absent_then_once(
        client, db_pool, monkeypatch):
    addr = _addr("v1gap")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    hit, proceed = asyncio.Event(), asyncio.Event()

    async def hook(_conn, _snap):
        if not hit.is_set():
            hit.set()
            await proceed.wait()

    monkeypatch.setattr(dcur, "after_delivery_snapshot", hook)
    task = asyncio.create_task(client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "delivery_version": 1, "mail_after": arm["mail_next"],
        "unread_only": False, "limit": 50,
    }))
    await asyncio.wait_for(hit.wait(), timeout=5)
    sent = await client.post("/memory/send", json={
        "to": addr, "body": "between", "from_": "peer@elsewhere", "intent": "action"})
    assert sent.status_code == 200, sent.text
    proceed.set()
    first = await asyncio.wait_for(task, timeout=5)
    assert first.status_code == 200, first.text
    between_id = sent.json()["id"]
    assert between_id not in [m["id"] for m in first.json()["messages"]]
    await assert_v1_exact_ids(
        client, [between_id],
        {
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "unread_only": False, "limit": 50,
            "mail_after": first.json()["mail_next"],
        },
        already=[m["id"] for m in first.json()["messages"]],
    )
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_all_filtered_still_exposes_more_then_real(client, db_pool):
    addr = _addr("v1fyi")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    async with db_pool.acquire() as conn:
        for i in range(50):
            await _insert_mail(conn, addr, f"fyi-{i:02d}",
                               datetime.now(timezone.utc), intent="fyi")
        real_id = await _insert_mail(conn, addr, "real", datetime.now(timezone.utc),
                                     intent="action")
    await assert_v1_exact_ids(
        client, [real_id],
        {
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 0, "delivery_version": 1,
            "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
            "delivery_arm": arm["delivery_arm"],
        },
        path="/memory/inbox/wait",
    )
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_unhandled_limit_raw_four_asks_limit_two(client, db_pool):
    addr = _addr("v1ask")
    await _cleanup(db_pool, addr)
    ids = []
    async with db_pool.acquire() as conn:
        for i in range(4):
            ids.append(await _insert_mail(
                conn, addr, f"ask-{i}", datetime.now(timezone.utc),
                intent="action"))
    r1 = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "delivery_version": 1, "unhandled_only": True, "unread_only": False,
        "limit": 2,
    })
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert len(d1["messages"]) == 2
    assert d1["mail_more"] is True
    first_ids = [m["id"] for m in d1["messages"]]
    await assert_v1_exact_ids(
        client, ids,
        {
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "unhandled_only": True, "unread_only": False,
            "limit": 2, "mail_after": d1["mail_next"],
        },
        already=first_ids,
    )
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_case_repeat_listen_set_is_one_subscription(client, db_pool):
    addr = _addr("v1case")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr.upper()], f"{addr}@m")
    sent = await client.post("/memory/send", json={
        "to": addr, "body": "cased", "from_": "peer@elsewhere", "intent": "action"})
    assert sent.status_code == 200, sent.text
    await assert_v1_exact_ids(
        client, [sent.json()["id"]],
        {
            "listen_set": [addr.upper(), addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "unread_only": False, "limit": FORWARD_WINDOW_LIMIT,
            "mail_after": arm["mail_next"],
        },
    )
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_mail_and_wake_positions_are_independent(client, db_pool):
    addr = _addr("v1mix")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    async with db_pool.acquire() as conn:
        for i in range(30):
            await _insert_mail(conn, addr, f"m-{i:02d}", datetime.now(timezone.utc))
        for i in range(60):
            await _insert_wake(conn, addr, f"huddle/w-{i:02d}", datetime.now(timezone.utc))
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0, "delivery_version": 1, "include_fyi": True,
        "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
        "delivery_arm": arm["delivery_arm"],
    })
    data = r.json()
    assert [m["body"] for m in data["messages"]] == [f"m-{i:02d}" for i in range(30)]
    assert data["mail_more"] is False
    first_refs = [w["ref"] for w in data["wakes"]]
    assert first_refs == [f"huddle/w-{i:02d}" for i in range(50)]
    assert data["wake_more"] is True
    nxt = await client.post("/memory/wake/poll", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0, "delivery_version": 1,
        "wake_after": data["wake_next"], "delivery_arm": arm["delivery_arm"],
    })
    rest = [w["ref"] for w in nxt.json()["wakes"]]
    assert first_refs + rest == [f"huddle/w-{i:02d}" for i in range(60)]
    assert nxt.json()["wake_more"] is False
    empty = await client.post("/memory/wake/poll", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0, "delivery_version": 1,
        "wake_after": nxt.json()["wake_next"],
    })
    assert empty.json()["wakes"] == []
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_missing_fields_means_legacy_and_opaque_stays_out_of_since(
        client, db_pool):
    addr = _addr("v1leg")
    await _cleanup(db_pool, addr)
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m", "timeout_seconds": 0,
    })
    data = r.json()
    assert "delivery_version" not in data
    assert "mail_next" not in data
    assert data["cursor"]
    assert "v1." not in str(data["cursor"])
    bad = await client.post("/memory/inbox", json={
        "listen_set": [addr], "watch_since": data["cursor"],
        "unread_only": False,
    })
    assert bad.status_code == 200
    assert "mail_next" not in bad.json()
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_shutdown_returns_unchanged_positions(client, db_pool, monkeypatch):
    from server.shutdown import shutting_down
    addr = _addr("v1shut")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    shutting_down.set()
    try:
        r = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 120, "delivery_version": 1,
            "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
            "delivery_arm": arm["delivery_arm"],
        })
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "timeout"
        assert data["messages"] == []
        assert data["mail_next"] == arm["mail_next"]
        assert data["wake_next"] == arm["wake_next"]
        assert "restarting" in data["guidance"].lower()
    finally:
        shutting_down.clear()
        await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_begin_after_arm_insert_then_rollback_never_appears(
        client, db_pool):
    addr = _addr("v1rb")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    writer = await _direct_connect()
    try:
        await writer.execute("BEGIN")
        await _insert_mail(writer, addr, "rolled", datetime.now(timezone.utc))
        empty = await client.post("/memory/inbox", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "mail_after": arm["mail_next"],
            "unread_only": False,
        })
        assert empty.json()["messages"] == []
        await writer.execute("ROLLBACK")
        again, ids, _ = await _drain_v1_inbox(
            client, [addr], f"{addr}@m", empty.json()["mail_next"])
        assert again == []
        assert ids == []
    finally:
        if not writer.is_closed():
            await writer.close()
        await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_enforce_rr_hold_and_fallback(client, db_pool, monkeypatch):
    from server.config import settings
    from server.services import principal_service
    from tests.test_inbox_authz import claim, claim_data

    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    prefix = f"v1enf-{uuid4().hex[:10]}"
    namespace = settings.primary_namespace
    _, token = await principal_service.create_principal(
        f"{prefix}-holder", "agent",
        read_namespaces=[namespace], write_namespaces=[namespace],
    )
    headers = {"Authorization": f"Bearer {token}"}
    try:
        seat = await claim(client, headers, claim_data(prefix))
        addr = seat
        arm = await client.post("/memory/inbox/wait", headers=headers, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 0, "delivery_version": 1,
        })
        assert arm.status_code == 200, arm.text
        tokens = arm.json()
        sent = await client.post("/memory/send", headers=headers, json={
            "to": addr, "body": "enf-mail", "from_": "peer@elsewhere", "intent": "action"})
        assert sent.status_code == 200, sent.text
        held = await client.post("/memory/inbox/wait", headers=headers, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 0, "delivery_version": 1,
            "mail_after": tokens["mail_next"], "wake_after": tokens["wake_next"],
            "delivery_arm": tokens["delivery_arm"],
        })
        assert held.status_code == 200, held.text
        assert [m["body"] for m in held.json()["messages"]] == ["enf-mail"]
        fb = await client.post("/memory/inbox", headers=headers, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "mail_after": held.json()["mail_next"],
            "unread_only": False,
        })
        assert fb.status_code == 200, fb.text
        assert fb.json()["messages"] == []
        empty = await client.post("/memory/inbox", headers=headers, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "mail_after": fb.json()["mail_next"],
            "unread_only": False,
        })
        assert empty.json()["messages"] == []
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM principals WHERE name = $1", f"{prefix}-holder")
            await conn.execute(
                "DELETE FROM memories WHERE project = $1 OR user_id LIKE $2",
                prefix, prefix + "%")
            await conn.execute("DELETE FROM seat_claimants WHERE project = $1", prefix)


@pytest.mark.asyncio
async def test_plain_inbox_still_omits_v1_without_delivery_version(client, db_pool):
    addr = _addr("v1plain")
    await _cleanup(db_pool, addr)
    assert (await client.post("/memory/send", json={
        "to": addr, "body": "hello", "from_": "peer@elsewhere"})).status_code == 200
    payload = {"listen_set": [addr], "reader_identity": f"{addr}@m", "unread_only": False}
    r1 = await client.post("/memory/inbox", json=payload)
    assert "mail_next" not in r1.json()
    assert "delivery_version" not in r1.json()
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_unhandled_only_skips_open_fyi_like_legacy(client, db_pool):
    addr = _addr("v1fyiask")
    await _cleanup(db_pool, addr)
    async with db_pool.acquire() as conn:
        await _insert_mail(conn, addr, "fyi", datetime.now(timezone.utc), intent="fyi")
        ask_id = await _insert_mail(
            conn, addr, "ask", datetime.now(timezone.utc), intent="action")
    legacy = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "unhandled_only": True, "unread_only": False, "limit": 1,
    })
    assert [m["id"] for m in legacy.json()["messages"]] == [ask_id]
    first = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "delivery_version": 1, "unhandled_only": True, "unread_only": False,
        "limit": 1,
    })
    assert [m["id"] for m in first.json()["messages"]] == [ask_id]
    await assert_v1_exact_ids(
        client, [ask_id],
        {
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "unhandled_only": True, "unread_only": False,
            "limit": 1, "mail_after": first.json()["mail_next"],
        },
        already=[ask_id],
    )
    await _cleanup(db_pool, addr)


def _tamper_issued_token(token: str) -> str:
    assert token.startswith("v1.")
    body = token[3:]
    pad = "=" * ((4 - len(body) % 4) % 4)
    data = json.loads(base64.urlsafe_b64decode(body + pad))
    data["ctx"] = "tampered-context1"
    raw = json.dumps(data, separators=(",", ":"), sort_keys=True).encode()
    return "v1." + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _rewrite_token(token: str, **fields) -> str:
    assert token.startswith("v1.")
    body = token[3:]
    pad = "=" * ((4 - len(body) % 4) % 4)
    data = json.loads(base64.urlsafe_b64decode(body + pad))
    data.update(fields)
    raw = json.dumps(data, separators=(",", ":"), sort_keys=True).encode()
    return "v1." + base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.asyncio
async def test_v1_empty_and_tampered_tokens_are_422(client, db_pool):
    addr = _addr("v1tok")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    issued = {
        "mail_after": arm["mail_next"],
        "wake_after": arm["wake_next"],
        "delivery_arm": arm["delivery_arm"],
    }
    for path, field, extra in (
        ("/memory/inbox", "mail_after", {"unread_only": False}),
        ("/memory/inbox/wait", "mail_after", {"timeout_seconds": 0}),
        ("/memory/wake/poll", "wake_after", {"timeout_seconds": 0}),
        ("/memory/inbox/wait", "delivery_arm", {"timeout_seconds": 0}),
    ):
        empty = await client.post(path, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, field: "", **extra,
        })
        assert empty.status_code == 422, (path, field, empty.text)
        tampered = await client.post(path, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, field: _tamper_issued_token(issued[field]),
            **extra,
        })
        assert tampered.status_code == 422, (path, field, tampered.text)
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_non_ascii_digit_and_overflow_xid_are_422(client, db_pool):
    addr = _addr("v1xid")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    issued = {
        "mail_after": arm["mail_next"],
        "wake_after": arm["wake_next"],
        "delivery_arm": arm["delivery_arm"],
    }
    endpoints = (
        ("/memory/inbox", "mail_after", {"unread_only": False}),
        ("/memory/inbox/wait", "mail_after", {"timeout_seconds": 0}),
        ("/memory/wake/poll", "wake_after", {"timeout_seconds": 0}),
        ("/memory/inbox/wait", "delivery_arm", {"timeout_seconds": 0}),
    )
    for path, field, extra in endpoints:
        non_ascii = await client.post(path, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1,
            field: _rewrite_token(issued[field], h="1\u0662"),
            **extra,
        })
        assert non_ascii.status_code == 422, (path, field, "non-ascii", non_ascii.text)
        overflow = await client.post(path, json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1,
            field: _rewrite_token(issued[field], h=str(2**64)),
            **extra,
        })
        assert overflow.status_code == 422, (path, field, "overflow", overflow.text)
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_idle_deadline_keeps_input_tokens(client, db_pool):
    addr, other = _addr("v1idle"), _addr("v1noise")
    await _cleanup(db_pool, addr, other)
    arm = await _arm_v1(client, [addr], f"{addr}@m")

    async def noise():
        await asyncio.sleep(0.05)
        await client.post("/memory/send", json={
            "to": other, "body": "noise", "from_": "peer@elsewhere", "intent": "action"})

    task = asyncio.create_task(noise())
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0.4, "delivery_version": 1,
        "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
        "delivery_arm": arm["delivery_arm"],
    })
    await task
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "timeout"
    assert data["messages"] == []
    assert data["wakes"] == []
    assert data["mail_next"] == arm["mail_next"]
    assert data["wake_next"] == arm["wake_next"]
    poll = await client.post("/memory/wake/poll", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0.3, "delivery_version": 1,
        "wake_after": arm["wake_next"], "delivery_arm": arm["delivery_arm"],
    })
    assert poll.json()["wake_next"] == arm["wake_next"]
    assert poll.json()["wakes"] == []
    await _cleanup(db_pool, addr, other)


@pytest.mark.asyncio
async def test_v1_shutdown_during_read_keeps_input_on_list_wait_poll(
        client, db_pool, monkeypatch):
    from server.shutdown import shutting_down
    addr = _addr("v1sdr")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    mail_id = await client.post("/memory/send", json={
        "to": addr, "body": "during", "from_": "peer@elsewhere", "intent": "action"})
    assert mail_id.status_code == 200
    async with db_pool.acquire() as conn:
        await _insert_wake(conn, addr, "huddle/during", datetime.now(timezone.utc))

    async def trip(_conn, _snap):
        shutting_down.set()

    monkeypatch.setattr(dcur, "after_delivery_snapshot", trip)
    try:
        listed = await client.post("/memory/inbox", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "unread_only": False,
            "mail_after": arm["mail_next"],
        })
        assert listed.status_code == 200, listed.text
        assert listed.json()["messages"] == []
        assert listed.json()["mail_next"] == arm["mail_next"]
        shutting_down.clear()

        waited = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 30, "delivery_version": 1,
            "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
            "delivery_arm": arm["delivery_arm"],
        })
        assert waited.status_code == 200, waited.text
        assert waited.json()["messages"] == []
        assert waited.json()["wakes"] == []
        assert waited.json()["mail_next"] == arm["mail_next"]
        assert waited.json()["wake_next"] == arm["wake_next"]
        shutting_down.clear()

        polled = await client.post("/memory/wake/poll", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 30, "delivery_version": 1,
            "wake_after": arm["wake_next"], "delivery_arm": arm["delivery_arm"],
        })
        assert polled.json()["wakes"] == []
        assert polled.json()["wake_next"] == arm["wake_next"]
    finally:
        shutting_down.clear()
        await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_expiry_after_read_past_deadline_keeps_input(
        client, db_pool, monkeypatch):
    addr = _addr("v1exp")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    sent = await client.post("/memory/send", json={
        "to": addr, "body": "late", "from_": "peer@elsewhere", "intent": "action"})
    assert sent.status_code == 200
    monkeypatch.setattr(memory.settings, "inbox_authz_mode", "report")
    monkeypatch.setattr(memory, "_INBOX_WAIT_AUTHZ_TTL", 0.01)

    async def linger():
        await asyncio.sleep(0.25)

    monkeypatch.setattr(memory, "after_wait_page", linger)
    r = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0.05, "delivery_version": 1,
        "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
        "delivery_arm": arm["delivery_arm"],
    })
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["messages"] == []
    assert data["mail_next"] == arm["mail_next"]
    assert data["wake_next"] == arm["wake_next"]
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_shutdown_during_recheck_keeps_input_on_list_wait_poll(
        client, db_pool, monkeypatch):
    from server.shutdown import shutting_down
    addr = _addr("v1sdrc")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    sent = await client.post("/memory/send", json={
        "to": addr, "body": "recheck", "from_": "peer@elsewhere", "intent": "action"})
    assert sent.status_code == 200
    async with db_pool.acquire() as conn:
        await _insert_wake(conn, addr, "huddle/recheck", datetime.now(timezone.utc))
    orig = memory._recheck_delivery

    async def trip_in_recheck(cred):
        shutting_down.set()
        await asyncio.sleep(0.05)
        return await orig(cred)

    monkeypatch.setattr(memory, "_recheck_delivery", trip_in_recheck)
    try:
        listed = await client.post("/memory/inbox", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "delivery_version": 1, "unread_only": False,
            "mail_after": arm["mail_next"],
        })
        assert listed.status_code == 200, listed.text
        assert listed.json()["messages"] == []
        assert listed.json()["mail_next"] == arm["mail_next"]
        shutting_down.clear()

        waited = await client.post("/memory/inbox/wait", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 30, "delivery_version": 1,
            "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
            "delivery_arm": arm["delivery_arm"],
        })
        assert waited.status_code == 200, waited.text
        assert waited.json()["messages"] == []
        assert waited.json()["wakes"] == []
        assert waited.json()["mail_next"] == arm["mail_next"]
        assert waited.json()["wake_next"] == arm["wake_next"]
        shutting_down.clear()

        polled = await client.post("/memory/wake/poll", json={
            "listen_set": [addr], "reader_identity": f"{addr}@m",
            "timeout_seconds": 30, "delivery_version": 1,
            "wake_after": arm["wake_next"], "delivery_arm": arm["delivery_arm"],
        })
        assert polled.json()["wakes"] == []
        assert polled.json()["wake_next"] == arm["wake_next"]
    finally:
        shutting_down.clear()
        await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_deadline_during_recheck_keeps_input_on_list_wait_poll(
        client, db_pool, monkeypatch):
    addr = _addr("v1dlrc")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")
    sent = await client.post("/memory/send", json={
        "to": addr, "body": "late-recheck", "from_": "peer@elsewhere",
        "intent": "action"})
    assert sent.status_code == 200
    async with db_pool.acquire() as conn:
        await _insert_wake(conn, addr, "huddle/late-recheck", datetime.now(timezone.utc))
    orig = memory._recheck_delivery

    async def linger_in_recheck(cred):
        await asyncio.sleep(0.25)
        return await orig(cred)

    monkeypatch.setattr(memory, "_recheck_delivery", linger_in_recheck)
    listed = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "delivery_version": 1, "unread_only": False,
        "mail_after": arm["mail_next"],
    })
    assert listed.status_code == 200, listed.text
    # list has no hold deadline; the delayed recheck must still return the page.
    assert [m["id"] for m in listed.json()["messages"]] == [sent.json()["id"]]

    waited = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0.05, "delivery_version": 1,
        "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
        "delivery_arm": arm["delivery_arm"],
    })
    assert waited.status_code == 200, waited.text
    assert waited.json()["messages"] == []
    assert waited.json()["wakes"] == []
    assert waited.json()["mail_next"] == arm["mail_next"]
    assert waited.json()["wake_next"] == arm["wake_next"]

    polled = await client.post("/memory/wake/poll", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0.05, "delivery_version": 1,
        "wake_after": arm["wake_next"], "delivery_arm": arm["delivery_arm"],
    })
    assert polled.json()["wakes"] == []
    assert polled.json()["wake_next"] == arm["wake_next"]
    await _cleanup(db_pool, addr)


@pytest.mark.asyncio
async def test_v1_recheck_401_carries_no_position(client, db_pool, monkeypatch):
    from fastapi import HTTPException
    addr = _addr("v1401")
    await _cleanup(db_pool, addr)
    arm = await _arm_v1(client, [addr], f"{addr}@m")

    async def boom(_cred):
        raise HTTPException(status_code=401, detail="revoked")

    monkeypatch.setattr(memory, "_recheck_delivery", boom)
    listed = await client.post("/memory/inbox", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "delivery_version": 1, "unread_only": False,
        "mail_after": arm["mail_next"],
    })
    assert listed.status_code == 401
    assert "mail_next" not in listed.json()
    waited = await client.post("/memory/inbox/wait", json={
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 0, "delivery_version": 1,
        "mail_after": arm["mail_next"], "wake_after": arm["wake_next"],
        "delivery_arm": arm["delivery_arm"],
    })
    assert waited.status_code == 401
    assert "mail_next" not in waited.json()
    await _cleanup(db_pool, addr)


async def _read_http_headers(reader):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = await reader.read(1)
        assert chunk, "hold closed before response headers"
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    assert rest == b""
    return head


async def _read_chunked_payload(reader):
    size_line = b""
    while not size_line.endswith(b"\r\n"):
        chunk = await reader.read(1)
        assert chunk, "hold closed before chunk size"
        size_line += chunk
    size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
    data = b""
    while len(data) < size + 2:
        chunk = await reader.read(1)
        assert chunk, "hold closed during chunk"
        data += chunk
    assert data.endswith(b"\r\n"), data
    return data[:size]


async def _assert_held_wait_still_open_before_cut(reader, timeout=0.5):
    """The TCP cut is only a cut if the held wait was still writing nothing."""
    try:
        extra = await asyncio.wait_for(reader.read(1), timeout)
    except TimeoutError:
        return
    raise AssertionError(
        "held wait was not still open when the socket was cut: "
        f"got {extra!r} before close (no further bytes, JSON, or "
        "zero-length end chunk may arrive before the cut)"
    )


@pytest.mark.asyncio
async def test_v1_cut_held_wait_resumes_both_streams(db_pool, monkeypatch):
    import httpx
    import uvicorn
    from server.main import app

    addr = _addr("v1cut")
    await _cleanup(db_pool, addr)
    monkeypatch.setattr(memory, "_WAIT_STREAM_INTERVAL_S", 0.05)
    payload = {
        "listen_set": [addr], "reader_identity": f"{addr}@m",
        "timeout_seconds": 30, "delivery_version": 1,
    }
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, lifespan="off", access_log=False, log_level="critical",
        ))
        serve = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                arm = await _arm_v1(client, [addr], f"{addr}@m")
                body = json.dumps({
                    **payload,
                    "mail_after": arm["mail_next"],
                    "wake_after": arm["wake_next"],
                    "delivery_arm": arm["delivery_arm"],
                }).encode()
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(
                    b"POST /memory/inbox/wait HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"X-Wait-Stream: 1\r\n"
                    b"Connection: close\r\n"
                    b"\r\n" + body
                )
                await writer.drain()
                head = await _read_http_headers(reader)
                assert b"transfer-encoding: chunked" in head.lower()
                first = await _read_chunked_payload(reader)
                keepalive = b""
                async with asyncio.timeout(5):
                    while b"\n" not in keepalive:
                        piece = await _read_chunked_payload(reader)
                        assert piece, "response completed before streamed keepalive"
                        keepalive += piece
                body = first + keepalive
                assert b"{" not in body
                # Stretch the next keepalive past the probe so a live hold
                # stays silent; a server that already flushed JSON/end-chunk
                # still fails immediately.
                monkeypatch.setattr(memory, "_WAIT_STREAM_INTERVAL_S", 30.0)
                await _assert_held_wait_still_open_before_cut(reader)
                writer.close()
                await writer.wait_closed()
                mail_ids, wake_ids = [], []
                async with db_pool.acquire() as conn:
                    for i in range(7):
                        mail_ids.append(await _insert_mail(
                            conn, addr, f"cut-m-{i}", datetime.now(timezone.utc)))
                    for i in range(5):
                        wake_ids.append(await _insert_wake(
                            conn, addr, f"huddle/cut-w-{i}", datetime.now(timezone.utc)))
                await assert_v1_exact_ids(
                    client, mail_ids,
                    {
                        "listen_set": [addr], "reader_identity": f"{addr}@m",
                        "delivery_version": 1, "unread_only": False,
                        "limit": FORWARD_WINDOW_LIMIT,
                        "mail_after": arm["mail_next"],
                    },
                )
                await assert_v1_exact_ids(
                    client, wake_ids,
                    {
                        "listen_set": [addr], "reader_identity": f"{addr}@m",
                        "timeout_seconds": 0, "delivery_version": 1,
                        "wake_after": arm["wake_next"],
                        "delivery_arm": arm["delivery_arm"],
                    },
                    path="/memory/wake/poll", items_key="wakes",
                    after_key="wake_after", next_key="wake_next",
                    more_key="wake_more",
                )
        finally:
            server.should_exit = True
            await asyncio.gather(serve, return_exceptions=True)
            await _cleanup(db_pool, addr)
