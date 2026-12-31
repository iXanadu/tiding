import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from server import db, standby
from server.config import settings
from server.main import app
from server.routers import memory
from server.services.memory_service import INBOX_NAMESPACE, WATCH_EXPIRY_SECONDS
from server.services.principal_service import create_principal
from tests.conftest import scratch_database
from tests.test_startup_ddl_lock import _run_db_cli
from tests.test_watch_cut_delivery import _insert_mail, _insert_wake

CLAIM = "/session/watch/claim"
RELEASE = "/session/watch/release"
BEAT = "/session/watch/beat"
COMMIT = "/session/watch/commit"
STATUS = "/session/watch/status"
LIST = "/memory/inbox"
WAIT = "/memory/inbox/wait"
WAKE = "/memory/wake/poll"
REPORT = "/admin/inbox-authz/report"


def _uid():
    return uuid4().hex


def _now():
    return datetime.now(timezone.utc)


async def _post(client, route, body, status=200):
    res = await client.post(route, json=body)
    assert res.status_code == status, res.text
    return res.json()


def _fence(claim, grant):
    return {
        "seat": claim["seat"], "nonce": claim["nonce"], "subscription": grant["subscription"],
        "epoch": grant["epoch"], "expected_revision": grant["revision"],
    }


def _fetch(claim, grant, seq, **extra):
    return {
        **_fence(claim, grant), "fetch_seq": seq, "delivery_version": 1,
        "listen_set": claim["listen_set"], "reader_identity": claim["reader_identity"], **extra,
    }


def _operation(claim, grant, **accepted):
    return {**_fence(claim, grant), "op_uuid": _uid(), "accepted": accepted}


async def _commit(client, claim, grant, **accepted):
    return await _post(client, COMMIT, _operation(claim, grant, **accepted))


def _ids(result, field="messages"):
    return [item["id"] for item in result[field]]


@asynccontextmanager
async def _wire(client, rewrite=None):
    async def asgi(scope, receive, send):
        async def intercept(frame):
            if rewrite and frame["type"] == "http.response.body" and frame.get("body"):
                frame = {**frame, "body": rewrite(frame.get("body", b""))}
            await send(frame)

        await app(scope, receive, intercept)

    async with AsyncClient(
        transport=ASGITransport(app=asgi), base_url="http://localhost", headers=client.headers,
    ) as peer:
        yield peer


@pytest_asyncio.fixture
async def watcher(client, monkeypatch):
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    name = f"watcher-{_uid()[:12]}"
    _, token = await create_principal(
        name, "agent", read_namespaces=[INBOX_NAMESPACE], write_namespaces=[INBOX_NAMESPACE],
    )
    client.headers["Authorization"] = f"Bearer {token}"
    project = f"project-{_uid()[:12]}"
    parent = {
        "project": project, "session_key": _uid(), "session_nonce": _uid(),
        "provider": "claude", "host": "sample-host",
    }
    seat = (await _post(client, "/session/claim", parent))["seat"]
    claim = {
        "seat": seat, "nonce": _uid(), "seat_nonce": parent["session_nonce"],
        "project": project, "listen_set": [seat, project], "progress_version": 1,
        "attempt": _uid(), "reader_identity": f"{seat}@sample-host", "filters": {},
    }
    return client, parent, claim


async def _arm(client, claim):
    res = await _post(client, CLAIM, claim)
    assert res["verdict"] == "granted" and res["bootstrap_phase"] == "pending"
    assert res["revision"] == 0 and res["delivery_arm"] and res["subscription"]
    return res


async def _live(client, claim):
    armed = await _arm(client, claim)
    page = await _post(client, LIST, _fetch(claim, armed, 1, bootstrap=True))
    assert page["offered"] == ["bootstrap"] and not page["mail_more"]
    return await _commit(client, claim, armed, bootstrap=1)


async def _progress(db_pool, grant):
    row = await db_pool.fetchrow(
        "SELECT * FROM watch_progress WHERE subscription=$1", grant["subscription"],
    )
    return dict(row)


async def _assert_unread(db_pool, ids):
    rows = await db_pool.fetch(
        """SELECT key, metadata->'read_by' AS read_by, metadata->'delivered_to' AS delivered
           FROM memories WHERE scope='inbox' AND key=ANY($1)""",
        ids,
    )
    assert sorted(row["key"] for row in rows) == sorted(ids)
    assert all(row["read_by"] is None and row["delivered"] is None for row in rows)


@pytest.mark.asyncio
async def test_cut_arm_reply_late_hole(watcher, db_test_target, db_pool):
    client, _, claim = watcher
    conn = await asyncpg.connect(**db_test_target)
    try:
        async with conn.transaction():
            late = await _insert_mail(conn, claim["seat"], "late hole", _now())
            async with _wire(client, lambda _: b"") as cut:
                res = await cut.post(CLAIM, json=claim)
                assert res.status_code == 200 and not res.content
            durable = await db_pool.fetchrow(
                "SELECT arm, epoch FROM watch_progress WHERE binding->>'seat'=$1", claim["seat"],
            )
            assert durable is not None
            arm = await _arm(client, claim)
            assert arm["delivery_arm"] == durable["arm"] and arm["epoch"] == str(durable["epoch"])
            assert await _arm(client, claim) == arm
            await _post(client, RELEASE, _fence(claim, arm))
            claim["attempt"] = _uid()
            resumed = await _arm(client, claim)
            assert resumed["epoch"] != arm["epoch"]
            assert resumed["delivery_arm"] == arm["delivery_arm"]
            page = await _post(client, LIST, _fetch(claim, resumed, 1, bootstrap=True))
            assert not page["messages"] and "bootstrap_digest" not in page
            live = await _commit(client, claim, resumed, bootstrap=1)
        page = await _post(client, LIST, _fetch(claim, live, 2))
        assert _ids(page) == [late]
        committed = await _commit(client, claim, live, mail=2)
        assert not _ids(await _post(client, LIST, _fetch(claim, committed, 3)))
        await _assert_unread(db_pool, [late])
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_split_failure_delayed_hold(watcher, db_pool, monkeypatch):
    client, _, claim = watcher
    live = await _live(client, claim)
    mail = await _insert_mail(db_pool, claim["seat"], "mail", _now())
    wake = await _insert_wake(db_pool, claim["seat"], "wake", _now())
    reached, unblock = asyncio.Event(), asyncio.Event()

    async def block_first():
        if not reached.is_set():
            reached.set()
            await unblock.wait()

    monkeypatch.setattr(memory, "after_wait_page", block_first)
    async with _wire(client) as peer:
        wait = asyncio.create_task(peer.post(WAIT, json=_fetch(claim, live, 2, timeout_seconds=10)))
        try:
            await asyncio.wait_for(reached.wait(), 3)
            await _post(client, WAKE, _fetch(claim, live, 3, listen_set=[claim["seat"]]), 409)
            page = await _post(client, LIST, _fetch(claim, live, 4))
            assert _ids(page) == [mail]
            unblock.set()
            stale = await wait
            assert stale.status_code == 409
            assert stale.json()["detail"]["code"] == "watch_fetch_stale"
            saved = await _commit(client, claim, live, mail=4)
            assert saved["wake_next"] == live["wake_next"]
            await _post(client, COMMIT, _operation(claim, saved, wake=2), 409)
            page = await _post(client, WAKE, _fetch(claim, saved, 5))
            assert _ids(page, "wakes") == [wake]
            await _commit(client, claim, saved, wake=5)
        finally:
            unblock.set()
            await wait
    await _assert_unread(db_pool, [mail])


@pytest.mark.asyncio
async def test_empty_more_echo_shutdown(watcher, db_pool, monkeypatch):
    client, _, claim = watcher
    live = await _live(client, claim)
    async with db_pool.acquire() as conn, conn.transaction():
        for _ in range(50):
            await _insert_mail(conn, claim["seat"], "intentional skip", _now(), intent="fyi")
        tail = await _insert_mail(conn, claim["seat"], "tail", _now())
    page = await _post(client, WAIT, _fetch(claim, live, 2, timeout_seconds=0))
    assert not page["messages"] and page["mail_more"] and page["offered"] == ["mail"]
    saved = await _commit(client, claim, live, mail=2)
    try:
        monkeypatch.setattr(memory, "after_wait_page", _set_shutdown)
        echo = await _post(client, WAIT, _fetch(claim, saved, 3, timeout_seconds=0))
    finally:
        memory.shutting_down.clear()
    assert echo["mail_next"] == saved["mail_next"] and echo["mail_more"]
    assert "fetch_seq" not in echo and echo["messages"] == []
    await _post(client, COMMIT, _operation(claim, saved, mail=3), 409)
    monkeypatch.setattr(memory, "after_wait_page", None)
    page = await _post(client, LIST, _fetch(claim, saved, 4))
    assert _ids(page) == [tail] and not page["mail_more"]
    saved = await _commit(client, claim, saved, mail=4)
    echo = await _post(client, WAIT, _fetch(claim, saved, 5, timeout_seconds=0.05))
    assert echo["mail_next"] == saved["mail_next"] and "fetch_seq" not in echo


@pytest.mark.asyncio
async def test_progress_list_no_offer_is_timeout(watcher, db_pool, monkeypatch):
    client, _, claim = watcher
    live = await _live(client, claim)
    tail = await _insert_mail(db_pool, claim["seat"], "tail", _now())
    try:
        monkeypatch.setattr(memory, "after_wait_page", _set_shutdown)
        echo = await _post(client, LIST, _fetch(claim, live, 2))
    finally:
        memory.shutting_down.clear()
    assert echo["status"] == "timeout"
    assert echo["messages"] == [] and "fetch_seq" not in echo
    assert echo["mail_next"] == live["mail_next"]
    await _assert_unread(db_pool, [tail])


async def _set_shutdown():
    memory.shutting_down.set()


@pytest.mark.asyncio
async def test_commit_reply_lost_db_rollback(watcher, db_pool):
    client, _, claim = watcher
    live = await _live(client, claim)
    mid = await _insert_mail(db_pool, claim["seat"], "pending", _now())
    page = await _post(client, LIST, _fetch(claim, live, 2))
    assert _ids(page) == [mid]
    operation = _operation(claim, live, mail=2)
    _, token = await create_principal(f"operator-{_uid()[:12]}", "agent", is_admin=True)
    admin = {"Authorization": f"Bearer {token}"}
    assert (await client.get(REPORT)).status_code == 403

    async def report():
        res = await client.get(REPORT, headers=admin)
        assert res.status_code == 200, res.text
        return res.json()["watch_progress"]

    initial = await report()
    await db_pool.execute(
        """
        UPDATE watch_progress SET offers=jsonb_set(
            offers, '{mail,first_offered_at}', to_jsonb((NOW()-interval '61 seconds')::text)
        ) WHERE subscription=$1
        """,
        live["subscription"],
    )
    overdue = await report()
    assert overdue["overdue_subscriptions"] == initial["overdue_subscriptions"] + 1
    assert {"reader": claim["reader_identity"], "project": claim["project"]} in overdue["subscriptions"]
    before = await _progress(db_pool, live)
    constraint = f"commit_fault_{_uid()[:12]}"
    await db_pool.execute(
        f"ALTER TABLE watch_progress ADD CONSTRAINT {constraint} "
        f"CHECK (subscription <> '{live['subscription']}' OR revision < 2) NOT VALID"
    )
    try:
        await _post(client, COMMIT, operation, 500)
        assert await _progress(db_pool, live) == before
        assert (await report())["commit_db_errors"] == initial["commit_db_errors"] + 1
    finally:
        await db_pool.execute(f"ALTER TABLE watch_progress DROP CONSTRAINT {constraint}")

    async with _wire(client, lambda _: b"") as cut:
        res = await cut.post(COMMIT, json=operation)
        assert res.status_code == 200 and not res.content
    committed = await _progress(db_pool, live)
    saved = await _post(client, COMMIT, operation)
    assert await _post(client, COMMIT, operation) == saved
    assert saved["revision"] == live["revision"] + 1
    assert saved["mail_next"] == page["mail_next"]
    assert await _progress(db_pool, live) == committed
    await _post(client, COMMIT, {**operation, "op_uuid": _uid()}, 409)
    assert await report() == {**initial, "commit_db_errors": initial["commit_db_errors"] + 1}
    await _assert_unread(db_pool, [mid])


@pytest.mark.asyncio
async def test_seed_111_directive_once(watcher, db_pool):
    client, _, claim = watcher
    ids, directives = [], []
    async with db_pool.acquire() as conn, conn.transaction():
        for i in range(111):
            intent = "authority-directive" if i in (0, 50, 110) else "action"
            mid = await _insert_mail(conn, claim["project"], "queued", _now(), intent=intent)
            ids.append(mid)
            if intent == "authority-directive":
                directives.append(mid)
    state = await _arm(client, claim)
    for seq in (1, 2, 3):
        seed = await _post(client, LIST, _fetch(claim, state, seq, bootstrap=True))
        assert seed["offered"] == ["bootstrap"] and not _ids(seed)
        assert seed["mail_more"] is (seq < 3)
        if seq < 3:
            assert "bootstrap_directive" not in seed and "bootstrap_digest" not in seed
        else:
            assert seed["bootstrap_digest"]["addresses"][claim["project"]]["unread_count"] == 111
            directive = seed["bootstrap_directive"]
            assert directive["id"] == directives[-1] and directive["count"] == 3
            assert "body" not in directive
        state = await _commit(client, claim, state, bootstrap=seq)
    assert state["bootstrap_phase"] == "done"
    await _post(client, RELEASE, _fence(claim, state))
    resumed = await _post(client, CLAIM, {**claim, "attempt": _uid()})
    assert resumed["subscription"] == state["subscription"] and resumed["revision"] == 3
    echo = await _post(client, LIST, _fetch(claim, resumed, 1))
    assert "bootstrap_directive" not in echo and not _ids(echo)
    await _assert_unread(db_pool, ids)


@pytest.mark.asyncio
async def test_planned_parent_nonce_rotation_unread(watcher, db_pool):
    client, parent, claim = watcher
    dm = await _insert_mail(db_pool, claim["seat"], "unread grant DM", _now())
    async with db_pool.acquire() as conn, conn.transaction():
        history = [
            await _insert_mail(conn, claim["project"], "queued", _now())
            for _ in range(50)
        ]
        directives = [
            await _insert_mail(conn, claim["project"], "private body", _now(), intent="authority-directive")
            for _ in range(2)
        ]
    arm = await _arm(client, claim)
    seed = await _post(client, LIST, _fetch(claim, arm, 1, bootstrap=True))
    assert _ids(seed) == [dm] and seed["mail_more"]
    assert "bootstrap_digest" not in seed and "bootstrap_directive" not in seed
    pending = await _commit(client, claim, arm, bootstrap=1)
    seed = await _post(client, LIST, _fetch(claim, pending, 2, bootstrap=True))
    assert not _ids(seed) and not seed["mail_more"]
    assert seed["bootstrap_digest"]["addresses"][claim["project"]]["unread_count"] == 52
    directive = seed["bootstrap_directive"]
    assert directive["id"] == directives[-1] and directive["count"] == 2 and "body" not in directive
    live = await _commit(client, claim, pending, bootstrap=2)
    before = await _progress(db_pool, live)
    await _post(client, RELEASE, _fence(claim, live))
    parent["session_nonce"] = _uid()
    assert (await _post(client, "/session/claim", parent))["seat"] == claim["seat"]
    claim.update(seat_nonce=parent["session_nonce"], attempt=_uid())
    saved = await _post(client, CLAIM, claim)
    after = await _progress(db_pool, live)
    assert saved["subscription"] == live["subscription"] and saved["epoch"] != live["epoch"]
    assert after["binding"] == before["binding"] and after["current_grant"] > before["current_grant"]
    assert saved["bootstrap_phase"] == "done"
    assert saved["mail_next"] == live["mail_next"]
    assert not _ids(await _post(client, LIST, _fetch(claim, saved, 1)))
    await _assert_unread(db_pool, [dm, *history, *directives])


@pytest.mark.asyncio
async def test_paused_same_nonce_stale_commit_beat_release(watcher, db_pool):
    client, _, claim = watcher
    live = await _live(client, claim)
    mid = await _insert_mail(db_pool, claim["seat"], "pending across displacement", _now())
    page = await _post(client, LIST, _fetch(claim, live, 2))
    assert _ids(page) == [mid]
    stale = _fence(claim, live)
    await db_pool.execute(
        "UPDATE memories SET metadata=jsonb_set(metadata, '{last_beat}', to_jsonb($2::text)) "
        "WHERE scope='watch' AND key=$1",
        f"watch/{claim['seat']}", (_now() - timedelta(seconds=WATCH_EXPIRY_SECONDS + 1)).isoformat(),
    )
    async with _wire(client) as peer:
        successor = await _post(peer, CLAIM, {**claim, "attempt": _uid()})
        assert successor["stolen"] and successor["epoch"] != live["epoch"]
        for route, body in (
            (BEAT, stale), (RELEASE, stale), (COMMIT, _operation(claim, live, mail=2)),
            (WAIT, _fetch(claim, live, 3, timeout_seconds=0)),
        ):
            await _post(client, route, body, 409)
        legacy = {field: stale[field] for field in ("seat", "nonce")}
        assert (await _post(client, BEAT, legacy))["verdict"] == "displaced"
        assert (await _post(client, RELEASE, legacy))["verdict"] == "not-holder"
        page = await _post(peer, LIST, _fetch(claim, successor, 1))
        assert _ids(page) == [mid]
        await _commit(peer, claim, successor, mail=1)


@pytest.mark.asyncio
async def test_shared_host_regrant_gc(watcher, db_pool):
    client, parent, claim = watcher
    seated = await _live(client, claim)
    _, token = await create_principal(f"operator-{_uid()[:12]}", "agent", is_admin=True)
    async with _wire(client) as peer:
        peer.headers["Authorization"] = f"Bearer {token}"
        first, second = [
            {
                **claim, "seat": "admin", "seat_nonce": None, "reader_identity": f"admin@{host}",
                "listen_set": [f"admin@{host}"], "attempt": _uid(),
            }
            for host in (f"sample-{_uid()[:8]}", f"sample-{_uid()[:8]}")
        ]
        legacy = {k: first[k] for k in ("seat", "nonce", "listen_set")}
        old = await _post(peer, CLAIM, legacy)
        legacy_key = old["key"] + ".example.test"
        await db_pool.execute(
            """UPDATE memories SET key=$2, metadata=jsonb_set(metadata, '{last_beat}', to_jsonb($3::text))
               WHERE scope='watch' AND key=$1""",
            old["key"], legacy_key, (_now() - timedelta(days=1)).isoformat(),
        )
        a, b = await _arm(peer, first), await _arm(peer, second)
        assert a["key"] == legacy_key and a["subscription"] != b["subscription"]
        await _post(peer, RELEASE, _fence(first, a))
        first["attempt"] = _uid()
        resumed = await _arm(peer, first)
        assert resumed["subscription"] == a["subscription"] and resumed["epoch"] != a["epoch"]
        assert (await _post(peer, BEAT, _fence(second, b)))["verdict"] == "holder"
        peer.headers["X-Engram-Machine"] = first["reader_identity"].partition("@")[2]
        await _post(peer, BEAT, _fence(second, b), 409)

    await _post(client, RELEASE, _fence(claim, seated))
    await _post(client, "/session/release", {
        **{k: parent[k] for k in ("session_key", "session_nonce", "project")},
        "evidence": "performed",
    })
    parent["session_nonce"] = _uid()
    successor = await _post(client, "/session/claim", parent)
    assert successor["seat"] == claim["seat"]
    claim.update(seat_nonce=parent["session_nonce"], attempt=_uid())
    next_grant = await _arm(client, claim)
    assert next_grant["subscription"] != seated["subscription"]
    from server.services.watch_progress import sweep_retired_grants

    await sweep_retired_grants()
    assert not await db_pool.fetchval(
        "SELECT 1 FROM watch_progress WHERE subscription=$1", seated["subscription"],
    )
    for grant in (a, b, next_grant):
        assert (await _progress(db_pool, grant))["subscription"] == grant["subscription"]


@pytest.mark.asyncio
async def test_refused_truncated_standby_no_progress(watcher, db_pool, monkeypatch, tmp_path):
    client, _, claim = watcher
    live = await _live(client, claim)
    mid = await _insert_mail(db_pool, claim["seat"], "payload", _now())
    before = await _progress(db_pool, live)
    request = _fetch(claim, live, 2)
    forbidden = [*claim["listen_set"], "forbidden"]
    await _post(client, LIST, {**request, "listen_set": forbidden}, 409)
    await _post(client, CLAIM, {**claim, "listen_set": forbidden}, 403)
    assert await _progress(db_pool, live) == before
    with monkeypatch.context() as patch:
        patch.setattr(app.state, "standby", standby.Standby(tmp_path / "stamp", tmp_path / "marker"),
                      raising=False)
        patch.setattr(settings, "standby_mode", True)
        res = await client.post(LIST, json=request)
        assert res.status_code == 503
        res = await client.get(STATUS, params={"seat": claim["seat"], "capabilities": True})
        assert res.status_code == 503
    assert await _progress(db_pool, live) == before
    async with _wire(client, lambda body: body[: len(body) // 2]) as cut:
        res = await cut.post(LIST, json=request)
        with pytest.raises(ValueError):
            res.json()
    after = await _progress(db_pool, live)
    assert after["revision"] == before["revision"] and after["mail_next"] == before["mail_next"]
    assert after["last_commit"] == before["last_commit"]
    page = await _post(client, LIST, _fetch(claim, live, 3))
    assert _ids(page) == [mid]
    await _commit(client, claim, live, mail=3)
    await _assert_unread(db_pool, [mid])


@pytest.mark.asyncio
async def test_ttl_expiry(watcher, db_pool):
    client, _, claim = watcher
    live = await _live(client, claim)
    stale = await _insert_wake(db_pool, claim["seat"], "expires", _now())
    first = await _post(client, WAKE, _fetch(claim, live, 2))
    assert _ids(first, "wakes") == [stale]
    await db_pool.execute("UPDATE memories SET expires_at=NOW()-interval '1 second' WHERE key=$1", stale)
    fresh = await _insert_wake(db_pool, claim["seat"], "retained", _now())
    repeated = await _post(client, WAKE, _fetch(claim, live, 3))
    assert not _ids(repeated, "wakes") and repeated["wake_next"] == first["wake_next"]
    saved = await _commit(client, claim, live, wake=3)
    page = await _post(client, WAKE, _fetch(claim, saved, 4))
    assert _ids(page, "wakes") == [fresh]


@pytest.mark.asyncio
async def test_non_opt_in_shared_claim_keeps_base_key_after_release(watcher, db_pool):
    client, _, claim = watcher
    _, token = await create_principal(f"operator-{_uid()[:12]}", "agent", is_admin=True)
    async with _wire(client) as peer:
        peer.headers["Authorization"] = f"Bearer {token}"
        host = f"sample-{_uid()[:8]}"
        progress = {
            **claim, "seat": "admin", "seat_nonce": None, "reader_identity": f"admin@{host}",
            "listen_set": [f"admin@{host}"], "attempt": _uid(),
        }
        legacy = {k: progress[k] for k in ("seat", "nonce", "listen_set")}
        old = await _post(peer, CLAIM, legacy)
        fqdn_key = old["key"] + ".example.test"
        await db_pool.execute(
            """UPDATE memories SET key=$2, metadata=jsonb_set(metadata, '{last_beat}', to_jsonb($3::text))
               WHERE scope='watch' AND key=$1""",
            old["key"], fqdn_key, (_now() - timedelta(days=1)).isoformat(),
        )
        armed = await _arm(peer, progress)
        assert armed["key"] == fqdn_key
        await _post(peer, RELEASE, _fence(progress, armed))
        legacy["nonce"] = _uid()
        granted = await _post(peer, CLAIM, legacy)
        assert granted["verdict"] == "granted" and granted["key"] == old["key"]


@pytest.mark.asyncio
async def test_legacy_wire(watcher):
    client, _, claim = watcher
    seat = claim["seat"]
    before = (await client.get(STATUS, params={"seat": seat})).json()
    capability = (await client.get(STATUS, params={"seat": seat, "capabilities": True})).json()
    assert before == {"state": "uncovered", "seat": seat}
    assert capability == {**before, "watch_progress_version": 1}
    old = {k: claim[k] for k in ("seat", "nonce", "seat_nonce", "listen_set")}
    granted = await _post(client, CLAIM, old)
    assert set(granted) == {"verdict", "seat", "key", "expiry_seconds", "seat_granted_at"}
    assert (await _post(client, BEAT, old)) == {"verdict": "holder", "seat": seat}
    wait = await _post(client, WAIT, {
        "listen_set": claim["listen_set"], "reader_identity": claim["reader_identity"],
        "watch_nonce": claim["nonce"], "timeout_seconds": 0,
    })
    assert wait["watch_status"] == "renewed"
    assert not ({"fetch_seq", "offered", "delivery_version"} & wait.keys())
    assert (await _post(client, RELEASE, old)) == {"verdict": "released", "seat": seat}


@pytest.mark.asyncio
async def test_latest_offer_commits_all_unsaved_pages(watcher, db_pool):
    client, _, claim = watcher
    live = await _live(client, claim)
    async with db_pool.acquire() as conn, conn.transaction():
        mails = [await _insert_mail(conn, claim["seat"], "mail", _now()) for _ in range(120)]
        wakes = [await _insert_wake(conn, claim["seat"], "wake", _now()) for _ in range(120)]

    first = await _post(client, WAIT, _fetch(claim, live, 2, timeout_seconds=0))
    assert _ids(first) == mails[:50] and _ids(first, "wakes") == wakes[:50]
    oldest = json.loads((await _progress(db_pool, live))["offers"])
    second_req = _fetch(claim, live, 3, timeout_seconds=0, advance_after={"mail": 2, "wake": 2})
    second = await _post(client, WAIT, second_req)
    assert _ids(second) == mails[50:100] and _ids(second, "wakes") == wakes[50:100]

    # The predecessor in a retry can still name the page before the lost reply.
    retry = await _post(client, WAIT, {**second_req, "fetch_seq": 4})
    assert _ids(retry) == _ids(second) and _ids(retry, "wakes") == _ids(second, "wakes")
    last = await _post(client, WAIT, _fetch(
        claim, live, 5, timeout_seconds=0, advance_after={"mail": 4, "wake": 4},
    ))
    assert _ids(last) == mails[100:] and _ids(last, "wakes") == wakes[100:]
    unchanged = await _progress(db_pool, live)
    assert unchanged["revision"] == live["revision"]
    for stream in ("mail", "wake"):
        assert unchanged[f"{stream}_next"] == live[f"{stream}_next"]
        slot = json.loads(unchanged["offers"])[stream]
        assert slot["first_offered_at"] == oldest[stream]["first_offered_at"]
        await _post(client, COMMIT, _operation(claim, live, **{stream: 4}), 409)
    assert await _progress(db_pool, live) == unchanged

    saved = await _commit(client, claim, live, mail=5, wake=5)
    assert saved["revision"] == live["revision"] + 1
    assert all(saved[f"{stream}_next"] == last[f"{stream}_next"] for stream in ("mail", "wake"))
    empty = await _post(client, WAIT, _fetch(claim, saved, 6, timeout_seconds=0))
    assert not _ids(empty) and not _ids(empty, "wakes")
    await _assert_unread(db_pool, mails)


@pytest.mark.asyncio
async def test_preflight_migrate_twice_standby_types(db_test_target):
    async with scratch_database(db_test_target) as (name, conn):
        await conn.execute(db.SCHEMA_SQL)
        await conn.execute(db._render_migrate_sql())
        await db.apply_memories_indexes(conn)
        await conn.execute("DROP TABLE IF EXISTS watch_progress")
        before = _run_db_cli(["--preflight"], db_test_target, name)
        assert before.returncode != 0 and "watch_progress" in before.stdout
        first = _run_db_cli(["--migrate"], db_test_target, name)
        assert first.returncode == 0 and "apply CREATE TABLE IF NOT EXISTS watch_progress" in first.stdout
        second = _run_db_cli(["--migrate"], db_test_target, name)
        assert second.returncode == 0 and "all startup DDL current" in second.stdout
        after = _run_db_cli(["--preflight"], db_test_target, name)
        assert after.returncode == 0, after.stdout + after.stderr
        actual = dict(await conn.fetch("""
            SELECT column_name, udt_name FROM information_schema.columns
            WHERE table_schema='public' AND table_name='watch_progress'
        """))
        expected = {
            col.partition(":")[0]: col.partition(":")[2] or "text"
            for col in standby.SCHEMA_COLUMNS["watch_progress"].split()
        }
        assert actual == {key: {"boolean": "bool", "bigint": "int8"}.get(typ, typ)
                          for key, typ in expected.items()}
        assert "watch_progress" not in standby.READ_TABLES
        assert await conn.fetchval("""
            SELECT pg_get_constraintdef(oid) FROM pg_constraint
            WHERE conrelid='watch_progress'::regclass AND contype='p'
        """) == "PRIMARY KEY (subscription)"
