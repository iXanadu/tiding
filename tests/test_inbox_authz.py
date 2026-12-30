"""Authenticated inbound authorization tests."""

import asyncio
import json
import logging
from collections import Counter, defaultdict, deque
from datetime import datetime, timezone
from uuid import uuid4

import pytest
import pytest_asyncio

from server.config import settings
from server.services import inbox_authz, principal_service
from server.services.session_registry import seat_claim


@pytest_asyncio.fixture
async def secured_inbox(client, db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    prefix = f"authz-{uuid4().hex[:10]}"
    namespace = settings.primary_namespace
    actors = {}
    for role in ("holder", "peer", "reader", "admin"):
        name = f"{prefix}-{role}"
        _, token = await principal_service.create_principal(
            name, "agent", is_admin=role == "admin",
            read_namespaces=[namespace],
            write_namespaces=[] if role == "reader" else [namespace],
        )
        actors[role] = {"Authorization": f"Bearer {token}"}
    try:
        yield client, prefix, actors
    finally:
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM principals WHERE name = ANY($1)", [
                f"{prefix}-{role}" for role in actors
            ])
            await conn.execute("DELETE FROM memories WHERE project = $1 OR user_id LIKE $2",
                               prefix, prefix + "%")
            await conn.execute("DELETE FROM seat_claimants WHERE project = $1", prefix)
            await conn.execute("DELETE FROM seat_homes WHERE seat LIKE $1", prefix + "%")
            await conn.execute("DELETE FROM seat_merge_snapshots WHERE seat LIKE $1", prefix + "%")


def claim_data(project):
    return {"session_key": f"{project}-key", "session_nonce": f"{project}-nonce",
            "project": project, "provider": "codex", "host": f"{project}-host",
            "preferred_seat": f"{project}-seat"}


async def claim(client, headers, data):
    response = await client.post("/session/claim", headers=headers, json=data)
    assert response.status_code == 200, response.text
    return response.json()["seat"]


def assert_refusal(response, reason):
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == {"code": reason}


@pytest.mark.asyncio
async def test_legacy_seat_attests_only_with_both_credentials(secured_inbox, db_pool, caplog):
    client, project, actors = secured_inbox
    data = claim_data(project)
    await seat_claim(**data)
    denied = await client.post("/session/claim", headers=actors["peer"],
                              json=dict(data, session_nonce="different-nonce"))
    assert_refusal(denied, "seat_claimant_required")
    with caplog.at_level("INFO", logger="server.services.session_registry"):
        seat = await claim(client, actors["holder"], data)
    assert "seat_claimant_recorded" in caplog.text
    assert seat in caplog.text
    assert await db_pool.fetchval(
        "SELECT claimant FROM seat_claimants WHERE project = $1 AND seat = $2",
        project, seat,
    ) == f"{project}-holder"


@pytest.mark.asyncio
async def test_seat_credentials_and_release_are_principal_scoped(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    listing = await client.post("/session/seats", headers=actors["peer"], json={"project": project})
    assert listing.status_code == 200, listing.text
    assert listing.json()["seats"][0]["session_key"] is None
    assert listing.json()["refusal_code"] == "seat_credentials_private"
    listing = await client.post("/session/seats", headers=actors["holder"], json={"project": project})
    assert listing.json()["seats"][0]["session_key"] == data["session_key"]
    release = {k: data[k] for k in ("project", "session_key", "session_nonce")}
    response = await client.post("/session/release", headers=actors["peer"], json=release)
    assert_refusal(response, "seat_claimant_required")
    response = await client.post("/session/release", headers=actors["holder"], json=release)
    assert response.json()["released"] == seat
    assert await db_pool.fetchval(
        "SELECT claimant FROM seat_claimants WHERE project = $1 AND seat = $2",
        project, seat,
    ) == f"{project}-holder"


@pytest.mark.asyncio
async def test_death_requires_write_holder_and_current_nonce(secured_inbox):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    cert = {k: data[k] for k in ("project", "provider", "session_key", "session_nonce")}
    cert.update(seat=seat, died_at=datetime.now(timezone.utc).isoformat())
    for role, reason in (("reader", "seat_write_required"), ("peer", "seat_claimant_required")):
        response = await client.post("/session/death", headers=actors[role], json=cert)
        assert_refusal(response, reason)
    for payload in ({k: v for k, v in cert.items() if k != "session_nonce"},
                    dict(cert, session_nonce="another-nonce")):
        response = await client.post("/session/death", headers=actors["admin"], json=payload)
        assert_refusal(response, "seat_occupant_mismatch")
    response = await client.post("/session/death", headers=actors["admin"], json=cert)
    assert response.status_code == 200, response.text


async def send(client, headers, target, **fields):
    response = await client.post("/memory/send", headers=headers,
                                 json={"to": target, "body": "Sample", **fields})
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["ack", "archive", "resolve"])
async def test_message_actions_require_a_party(secured_inbox, db_pool, action):
    client, project, actors = secured_inbox
    target = f"{project}-holder"
    message = await send(client, actors["reader"], target)
    url = f"/memory/inbox/{message}/{action}"
    response = await client.post(url, headers=actors["peer"],
                                 json={"reader_identity": target})
    assert_refusal(response, "inbox_party_required")
    response = await client.post(url, headers=actors["holder"],
                                 json={"reader_identity": "local-label"})
    assert response.status_code == 200, response.text
    metadata = json.loads(await db_pool.fetchval("SELECT metadata FROM memories WHERE key = $1",
                                                   message))
    assert metadata["read_by_principals"] == [target]
    assert metadata["recipient_read_principals"] == [target]
    if action != "ack":
        assert metadata[f"{action}d_by_principal"] == target


@pytest.mark.asyncio
async def test_supersede_requires_original_sending_principal(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    target = f"{project}-holder"
    original = await send(client, actors["reader"], target)
    payload = {"to": [target, f"{project}-reader"], "body": "Changed",
               "supersedes": original}
    response = await client.post("/memory/send", headers=actors["peer"], json=payload)
    assert_refusal(response, "inbox_sender_required")
    assert await db_pool.fetchval(
        "SELECT count(*) FROM memories WHERE user_id = ANY($1) AND scope = 'inbox'",
        payload["to"],
    ) == 1
    replacement = await send(client, actors["reader"], target, supersedes=original)
    assert await db_pool.fetchval("SELECT metadata->>'superseded_by' FROM memories WHERE key = $1",
                                 original) == replacement
    response = await client.post(f"/memory/inbox/{replacement}/resolve",
                                 headers=actors["reader"], json={"reader_identity": f"{project}-reader"})
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_resolve_thread_drains_root_and_replies_by_root_id(secured_inbox):
    client, project, actors = secured_inbox
    own = f"{project}-holder"
    root = await send(client, actors["reader"], own)
    reply = await send(client, actors["reader"], own, thread_id=root)
    await send(client, actors["peer"], own, thread_id=root)
    url = "/memory/inbox/resolve-thread"
    request = {"listen_set": [own], "reader_identity": own}
    denied = await client.post(url, headers=actors["peer"], json={**request, "thread_id": root})
    assert_refusal(denied, "inbox_address_not_held")
    response = await client.post(url, headers=actors["holder"], json={**request, "thread_id": reply})
    assert response.json()["resolved"] == 0
    response = await client.post(url, headers=actors["holder"], json={**request, "thread_id": root})
    assert response.json()["resolved"] == 3


@pytest.mark.asyncio
async def test_thread_resolution_touches_held_recipients_only(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    own, other = f"{project}-holder", f"{project}-peer"
    thread = f"sample/{project}"
    first = await send(client, actors["reader"], own, thread_id=thread)
    second = await send(client, actors["reader"], other, thread_id=thread)
    url = "/memory/inbox/resolve-thread"
    response = await client.post(url, headers=actors["holder"],
                                 json={"thread_id": thread, "listen_set": [other], "reader_identity": own})
    assert_refusal(response, "inbox_address_not_held")
    response = await client.post(url, headers=actors["holder"],
                                 json={"thread_id": thread, "listen_set": [own, other], "reader_identity": own})
    assert response.json()["resolved"] == 1
    assert response.json()["refusal_code"] == "inbox_address_not_held"
    assert await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1", first) == "resolved"
    assert await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1", second) == "open"


@pytest.mark.asyncio
async def test_sender_ack_does_not_qualify_as_recipient_read(secured_inbox, db_pool):
    from server.services.memory_service import inbox_autoresolve_stale

    client, project, actors = secured_inbox
    target = f"{project}-holder"
    message = await send(client, actors["reader"], target)
    url = f"/memory/inbox/{message}/ack"
    response = await client.post(url, headers=actors["reader"], json={"reader_identity": target})
    assert response.status_code == 200, response.text
    await db_pool.execute("UPDATE memories SET created_at = NOW() - INTERVAL '4 days' WHERE key = $1",
                          message)
    await inbox_autoresolve_stale()
    assert await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1", message) == "open"
    response = await client.post(url, headers=actors["holder"], json={"reader_identity": target})
    assert response.status_code == 200, response.text
    await inbox_autoresolve_stale()
    assert await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1", message) == "resolved"


@pytest.mark.asyncio
async def test_named_succession_and_sender_resolution_after_release(secured_inbox):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    original = await send(client, actors["reader"], seat)
    release = {k: data[k] for k in ("project", "session_key", "session_nonce")}
    response = await client.post("/session/release", headers=actors["holder"], json=release)
    assert response.json()["released"] == seat
    new_data = dict(data, session_key=f"{project}-next-key", session_nonce=f"{project}-next-nonce")
    response = await client.post("/session/claim", headers=actors["peer"],
                                 json=dict(new_data, session_key=f"{project}-peer-key"))
    assert response.status_code == 200, response.text
    assert response.json()["seat"] != seat
    assert response.json()["refusal_code"] == "seat_claimant_required"
    assert "seat_claimant_required" in response.json()["warning"]
    assert "inherited_parked_mail" not in response.json()["warning"]
    response = await client.post(f"/memory/inbox/{original}/resolve",
                                 headers=actors["reader"], json={"reader_identity": f"{project}-reader"})
    assert response.status_code == 200, response.text
    waiting = await send(client, actors["reader"], seat)
    assert await claim(client, actors["holder"], new_data) == seat
    result = await inbox(client, actors["holder"], [seat])
    assert [m["id"] for m in result["messages"]] == [waiting]


@pytest.mark.asyncio
@pytest.mark.parametrize("releaser", ["peer", "admin"])
async def test_report_claimant_can_release_but_cannot_hold_seat_mail_after_enforce(
    secured_inbox, db_pool, monkeypatch, releaser,
):
    client, project, actors = secured_inbox
    original = claim_data(project)
    seat = await claim(client, actors["holder"], original)
    qualified = f"{seat}@{original['host']}"
    parked = await send(client, actors["reader"], qualified)
    release_fields = ("project", "session_key", "session_nonce")
    response = await client.post("/session/release", headers=actors["holder"],
                                 json={name: original[name] for name in release_fields})
    assert response.json()["released"] == seat

    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    takeover = dict(original, session_key=f"{project}-new-key", session_nonce=f"{project}-new-nonce",
                    host=f"{project}-other-host")
    assert await claim(client, actors["peer"], takeover) == seat
    report = await client.get("/admin/inbox-authz/report", headers=actors["admin"])
    assert any(record.get("mail_blocked_seat") == seat and record["principal"] == f"{project}-peer"
               for record in report.json()["recent"])
    assert await db_pool.fetchval(
        "SELECT claimant FROM seat_claimants WHERE project = $1 AND seat = $2", project, seat,
    ) == f"{project}-holder"

    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    assert await claim(client, actors["peer"], takeover) == seat
    assert await db_pool.fetchval(
        "SELECT mail_blocked FROM seat_claimants WHERE project = $1 AND seat = $2", project, seat,
    ) is True
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    assert await claim(client, actors["peer"], takeover) == seat
    later = await send(client, actors["reader"], seat)
    lane = f"{project}-{original['provider']}"
    lane_message = await send(client, actors["reader"], lane)
    listed = await inbox(client, actors["peer"], [seat, qualified, lane])
    assert listed["refused_addresses"] == [seat, qualified]
    assert [entry["id"] for entry in listed["messages"]] == [lane_message]
    for action in ("ack", "resolve", "archive"):
        refused = await client.post(f"/memory/inbox/{parked}/{action}", headers=actors["peer"],
                                    json={"reader_identity": seat})
        assert_refusal(refused, "inbox_party_required")
    assert await db_pool.fetchval("SELECT metadata->>'status' FROM memories WHERE key = $1",
                                 parked) == "open"

    response = await client.post("/session/release", headers=actors[releaser],
                                 json={name: takeover[name] for name in release_fields})
    assert response.json()["released"] == seat
    assert await claim(client, actors["holder"], original) == seat
    listed = await inbox(client, actors["holder"], [seat, qualified])
    assert {entry["id"] for entry in listed["messages"]} == {parked, later}


@pytest.mark.asyncio
async def test_report_mail_block_with_empty_history_survives_off_reclaim(
    secured_inbox, db_pool, monkeypatch,
):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = data["preferred_seat"]
    parked = await send(client, actors["reader"], seat)

    async def release(registration):
        response = await client.post("/session/release", headers=actors["peer"], json={
            key: registration[key] for key in ("project", "session_key", "session_nonce")
        })
        assert response.json()["released"] == seat

    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    assert await claim(client, actors["peer"], data) == seat
    stored = await db_pool.fetchrow(
        "SELECT claimant, mail_blocked FROM seat_claimants WHERE project = $1 AND seat = $2",
        project, seat,
    )
    assert dict(stored) == {"claimant": None, "mail_blocked": True}
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    assert await claim(client, actors["peer"], data) == seat
    await release(data)
    report = await client.get("/admin/inbox-authz/report", headers=actors["admin"])
    assert {"namespace": settings.primary_namespace, "seat": seat, "project": project} in (
        report.json()["mail_blocked_seats"]
    )
    successor = dict(data, session_key=f"{project}-second", session_nonce="second")
    assert await claim(client, actors["peer"], successor) == seat
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    assert await claim(client, actors["peer"], successor) == seat
    refused = await inbox(client, actors["peer"], [seat])
    assert refused["refused_addresses"] == [seat]
    assert refused["messages"] == []

    resolved = await client.post(f"/memory/inbox/{parked}/resolve", headers=actors["reader"],
                                 json={"reader_identity": f"{project}-reader"})
    assert resolved.status_code == 200, resolved.text
    await release(successor)
    assert await claim(client, actors["peer"], data) == seat
    assert await db_pool.fetchval(
        "SELECT mail_blocked FROM seat_claimants WHERE project = $1 AND seat = $2", project, seat,
    ) is False
    fresh = await send(client, actors["reader"], seat)
    listed = await inbox(client, actors["peer"], [seat])
    assert [entry["id"] for entry in listed["messages"]] == [fresh]
    report = await client.get("/admin/inbox-authz/report", headers=actors["admin"])
    assert all(record["seat"] != seat for record in report.json()["mail_blocked_seats"])


async def inbox(client, headers, addresses, path="/memory/inbox", **fields):
    response = await client.post(path, headers=headers,
                                 json={"listen_set": addresses, **fields})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_seatless_admin_mail_requires_its_own_principal(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    namespace = settings.primary_namespace
    headers = {}
    incoming = set()
    addresses = ["admin", "admin@hosta", "admin@fleet"]
    listen = [*addresses, "machine:hosta"]
    try:
        for name in ("admin", "claude-code"):
            created = await client.post("/admin/principals", headers=actors["admin"], json={
                "name": name, "type": "agent", "is_admin": False,
                "read_namespaces": [namespace], "write_namespaces": [namespace],
            })
            assert created.status_code == 200, created.text
            data = created.json()
            headers[name] = {"Authorization": f"Bearer {data['raw_token']}"}
            assert data["principal"]["is_admin"] is False

        for address in addresses:
            incoming.add(await send(client, actors["peer"], address))
        result = await inbox(client, headers["admin"], listen, reader_identity="admin@hosta")
        assert incoming <= {m["id"] for m in result["messages"]}
        assert not set(addresses).intersection(result["refused_addresses"])

        denied = await inbox(client, headers["claude-code"], listen, reader_identity="admin@hosta")
        assert set(addresses) <= set(denied["refused_addresses"])
        assert not incoming.intersection(m["id"] for m in denied["messages"])

        peer = f"{project}-peer"
        sent = await send(client, headers["admin"], peer, from_="admin@hosta")
        received = await inbox(client, actors["peer"], [peer])
        message = next(m for m in received["messages"] if m["id"] == sent)
        assert message["from_"] == "admin@hosta"
        assert message["from_principal"] == "admin"
    finally:
        await db_pool.execute("DELETE FROM memories WHERE scope = 'inbox' AND key = ANY($1)",
                              list(incoming))
        await db_pool.execute("DELETE FROM principals WHERE name = ANY($1)", list(headers))


@pytest.mark.asyncio
async def test_inbox_and_related_reads_filter_unheld_addresses(secured_inbox, caplog):
    client, project, actors = secured_inbox
    own, other = f"{project}-holder", f"{project}-peer"
    first = await send(client, actors["reader"], own)
    second = await send(client, actors["reader"], other)
    result = await inbox(client, actors["holder"], [own, other])
    assert [m["id"] for m in result["messages"]] == [first]
    assert result["refused_addresses"] == [other]
    assert result["refusal_code"] == "inbox_address_not_held"
    warning, = [entry for entry in caplog.records if entry.name == inbox_authz.__name__]
    assert warning.levelno == logging.WARNING
    report = await client.get("/admin/inbox-authz/report", headers=actors["admin"])
    assert report.status_code == 200, report.text
    record, = [row for row in report.json()["recent"] if row["principal"] == own]
    assert record == {
        "at": record["at"], "principal": own, "endpoint": "/memory/inbox",
        "reason": "inbox_address_not_held", "target_id": other,
        "site": "inbox.read", "partial": True,
    }
    assert warning.getMessage() == f"inbox_authz_refused_partial {inbox_authz.ReportRecord(**record)}"
    summary = await inbox(client, actors["holder"], [own, other],
                          "/memory/inbox/unread-summary", reader_identity=own)
    assert summary["total"] == 1
    assert summary["refused_addresses"] == [other]
    wait = await inbox(client, actors["holder"], [own, other], "/memory/inbox/wait",
                       since="2020-01-01T00:00:00Z", timeout_seconds=0)
    assert [m["id"] for m in wait["messages"]] == [first]
    assert wait["refused_addresses"] == [other]
    by_sender = await inbox(client, actors["reader"], [other])
    assert [m["id"] for m in by_sender["messages"]] == [second]
    raw_read = await client.post("/memory/get", headers=actors["holder"],
                                 json={"namespace": settings.primary_namespace,
                                       "scope": "inbox", "user_id": other, "key": second})
    assert_refusal(raw_read, "inbox_party_required")


@pytest.mark.asyncio
async def test_long_poll_refreshes_after_seat_release(secured_inbox, monkeypatch):
    from server.routers import memory

    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    clock = 100.0
    reads = []
    started, resume = asyncio.Event(), asyncio.Event()
    original_list = memory.inbox_list_page

    async def observe_read(*args, **kwargs):
        nonlocal clock
        reads.append(kwargs["listen_set"])
        if len(reads) == 1:
            started.set()
            await resume.wait()
        else:
            clock = 131.0
        return await original_list(*args, **kwargs)

    monkeypatch.setattr(memory, "monotonic", lambda: clock)
    monkeypatch.setattr(memory, "inbox_list_page", observe_read)
    wait = asyncio.create_task(client.post("/memory/inbox/wait", headers=actors["holder"],
                                           json={"listen_set": [seat], "timeout_seconds": 31}))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        release = {key: data[key] for key in ("project", "session_key", "session_nonce")}
        response = await client.post("/session/release", headers=actors["holder"], json=release)
        assert response.json()["released"] == seat
        successor = dict(data, session_key=f"{project}-successor", session_nonce="successor")
        assert await claim(client, actors["peer"], successor) == seat
        await send(client, actors["reader"], seat)
        clock = 130.0
        resume.set()
        response = await asyncio.wait_for(wait, timeout=5)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "timeout"
        assert result["messages"] == []
        assert result["refused_addresses"] == [seat]
        assert reads == [[seat], []]
    finally:
        if not wait.done():
            wait.cancel()
            await asyncio.gather(wait, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,lane", [("codex", "codex"), ("unknown", "claude")])
async def test_recorded_claim_holds_seat_lane_project_and_machine(
    secured_inbox, db_pool, provider, lane,
):
    client, project, actors = secured_inbox
    data = dict(claim_data(project), provider=provider)
    seat = await claim(client, actors["holder"], data)
    addresses = [seat, f"{project}-{lane}", project, f"machine:{data['host']}"]
    for address in addresses:
        message = await send(client, actors["reader"], address)
        listed = await inbox(client, actors["holder"], [address], reader_identity=seat)
        assert message in [m["id"] for m in listed["messages"]]
        assert not listed["refused_addresses"]
        for action in ("ack", "resolve"):
            response = await client.post(f"/memory/inbox/{message}/{action}",
                                         headers=actors["holder"],
                                         json={"reader_identity": seat})
            assert response.status_code == 200, response.text
    siblings = await inbox(client, actors["peer"], addresses)
    assert siblings["refused_addresses"] == addresses
    assert not siblings["messages"]
    await db_pool.execute("DELETE FROM memories WHERE user_id = $1", addresses[-1])


@pytest.mark.asyncio
async def test_wake_uses_mail_destinations_and_held_poll_addresses(secured_inbox):
    client, project, actors = secured_inbox
    holder = f"{project}-holder"
    payload = {"ref": "sample/thread", "to": "#retired"}
    refusal = await client.post("/memory/wake", headers=actors["reader"], json=payload)
    assert_refusal(refusal, "wake_recipient_not_sendable")
    response = await client.post("/memory/wake", headers=actors["reader"],
                                 json=dict(payload, to=holder))
    assert response.status_code == 200, response.text
    result = await inbox(client, actors["peer"], [holder], "/memory/wake/poll")
    assert result["wakes"] == []
    assert result["refusal_code"] == "inbox_address_not_held"
    assert result["refused_addresses"] == [holder]
    result = await inbox(client, actors["holder"], [holder], "/memory/wake/poll")
    assert [w["id"] for w in result["wakes"]] == response.json()["ids"]


@pytest.mark.asyncio
async def test_admin_and_owner_relay_read_boundaries(secured_inbox, monkeypatch):
    client, project, actors = secured_inbox
    owner, peer = f"{project}-admin", f"{project}-peer"
    monkeypatch.setattr(settings, "owner_principal_name", owner)
    monkeypatch.setattr(settings, "owner_relay_principals", f"{project}-reader")
    incoming = await send(client, actors["holder"], owner)
    foreign = await send(client, actors["holder"], peer)
    for role in ("admin", "reader"):
        result = await inbox(client, actors[role], [owner])
        assert [m["id"] for m in result["messages"]] == [incoming]
    response = await client.post("/memory/inbox", headers=actors["reader"],
                                 json={"listen_set": [peer]})
    assert response.status_code == 403
    result = await inbox(client, actors["admin"], [peer])
    assert [m["id"] for m in result["messages"]] == [foreign]
    for action in ("resolve", "archive"):
        response = await client.post(f"/memory/inbox/{foreign}/{action}",
                                     headers=actors["admin"],
                                     json={"reader_identity": owner})
        assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_janitor_keeps_climb_and_sweep_access(secured_inbox, db_pool):
    client, project, _ = secured_inbox
    janitor = f"{project}-inbox-janitor"
    namespace = settings.primary_namespace
    _, token = await principal_service.create_principal(
        janitor, "agent", is_admin=True,
        read_namespaces=[namespace], write_namespaces=[namespace],
    )
    try:
        headers = {"Authorization": f"Bearer {token}"}
        for action in ("climb", "sweep"):
            response = await client.post(f"/admin/inbox/{action}", headers=headers)
            assert response.status_code == 200, response.text
    finally:
        await db_pool.execute("DELETE FROM principals WHERE name = $1", janitor)


@pytest.mark.asyncio
async def test_own_watcher_can_file_farewell(secured_inbox, db_pool):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    body = {"identity": seat, "project": project, "state": "running",
            "provider": data["provider"], "session_nonce": data["session_nonce"]}
    started = await client.post("/memory/presence", headers=actors["holder"], json=body)
    assert started.status_code == 200, started.text
    body["farewell"] = True
    denied = await client.post("/memory/presence", headers=actors["peer"], json=body)
    assert_refusal(denied, "seat_claimant_required")
    response = await client.post("/memory/presence", headers=actors["holder"], json=body)
    assert response.status_code == 200, response.text
    assert await db_pool.fetchval(
        "SELECT metadata->>'farewell_at' FROM memories WHERE scope = 'presence' AND key = $1",
        f"presence/{seat}",
    )


@pytest.mark.asyncio
async def test_named_claim_cannot_shadow_principal_or_machine_addresses(secured_inbox):
    client, project, actors = secured_inbox
    data = claim_data(project)
    principal = f"{project}-peer"
    alias = f"{project}-alias"
    await principal_service.add_alias(principal, alias.upper(), "test")
    for i, address in enumerate((principal, alias, f"machine:{data['host']}")):
        response = await client.post("/session/claim", headers=actors["holder"],
                                     json=dict(data, session_key=f"{project}-key-{i}",
                                               preferred_seat=address))
        assert response.status_code == 200, response.text
        assert response.json()["seat"] != address
        assert "seat_address_collision" in response.json()["warning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["owner", "principal", "alias", "inactive"])
@pytest.mark.parametrize("claim_field", ["project", "host"])
async def test_principal_mail_is_reserved_across_host_qualifiers(
    secured_inbox, db_pool, monkeypatch, kind, claim_field,
):
    client, project, actors = secured_inbox
    principal = f"{project}-peer"
    if kind == "owner":
        monkeypatch.setattr(settings, "owner_principal_name", principal)
    if kind == "alias":
        reserved = f"{project}-alias"
        await principal_service.add_alias(principal, reserved.upper(), "test")
    else:
        reserved = principal
    if kind == "inactive":
        await db_pool.execute("UPDATE principals SET active = false WHERE name = $1", principal)
    data = claim_data(reserved if claim_field == "project" else project)
    if claim_field == "host":
        data["host"] = reserved
    thread = f"sample/{project}"
    targets = [reserved, f"{reserved}@{data['host']}"]
    lane = f"{data['project']}-{data['provider']}"
    machine = f"machine:{data['host']}"
    try:
        seat = await claim(client, actors["holder"], data)
        blocked = list(dict.fromkeys([*targets, data["project"], lane, machine,
                                      f"{lane}@{data['host']}", f"{seat}@{data['host']}"]))
        for path, fields in (("/memory/inbox", {}), ("/memory/inbox/wait", {"timeout_seconds": 0}),
                             ("/memory/wake/poll", {"timeout_seconds": 0})):
            refused = await inbox(client, actors["holder"], [seat, *blocked], path, **fields)
            assert refused["refused_addresses"] == blocked
        targets.append(f"{lane}@{data['host']}")
        for target in targets:
            message = await send(client, actors["reader"], target, thread_id=thread)
            refused = await inbox(client, actors["holder"], [target])
            assert refused["refused_addresses"] == [target]
            assert refused["messages"] == []
            for action in ("ack", "resolve"):
                response = await client.post(f"/memory/inbox/{message}/{action}",
                                             headers=actors["holder"],
                                             json={"reader_identity": target})
                assert_refusal(response, "inbox_party_required")
            response = await client.post("/memory/inbox/resolve-thread", headers=actors["holder"],
                                         json={"thread_id": thread, "listen_set": [target],
                                               "reader_identity": target})
            assert_refusal(response, "inbox_address_not_held")
            if kind != "inactive" and target != targets[-1]:
                listed = await inbox(client, actors["peer"], [target])
                assert [entry["id"] for entry in listed["messages"]] == [message]
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1 OR user_id = $2",
                              data["project"], machine)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", data["project"])


@pytest.mark.asyncio
async def test_qualified_alias_is_reserved_in_its_exact_normalized_form(secured_inbox):
    client, project, actors = secured_inbox
    data = claim_data(project)
    seat = await claim(client, actors["holder"], data)
    alias = f"{seat}@{data['host']}"
    await principal_service.add_alias(f"{project}-peer", alias.upper(), "test")
    message = await send(client, actors["reader"], alias)
    refused = await inbox(client, actors["holder"], [seat, alias])
    assert refused["refused_addresses"] == [alias]
    listed = await inbox(client, actors["peer"], [alias])
    assert [entry["id"] for entry in listed["messages"]] == [message]


@pytest.mark.asyncio
async def test_rightful_project_claim_and_inbox_survive_an_unrelated_seat_record(
    secured_inbox, db_pool, monkeypatch,
):
    client, project, actors = secured_inbox
    other = f"{project}-unrelated"
    data = claim_data(project)
    seat = data["preferred_seat"] = f"{project}-codex-2"
    stale = dict(claim_data(other), preferred_seat=seat)
    try:
        monkeypatch.setattr(settings, "inbox_authz_mode", "report")
        assert await claim(client, actors["peer"], stale) == seat
        await db_pool.execute(
            "UPDATE memories SET last_used_at = NOW() - INTERVAL '1 day' "
            "WHERE scope = 'seat' AND project = $1", other,
        )
        monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
        assert await claim(client, actors["holder"], data) == seat
        targets = [seat, f"{seat}@{data['host']}"]
        messages = [await send(client, actors["reader"], target) for target in targets]
        listed = await inbox(client, actors["holder"], targets)
        assert not listed["refused_addresses"]
        assert {entry["id"] for entry in listed["messages"]} == set(messages)
        losing_addresses = [*targets, f"{seat}@{stale['host']}"]
        refused = await inbox(client, actors["peer"], losing_addresses)
        assert refused["refused_addresses"] == losing_addresses
        assert refused["messages"] == []
        url = f"/memory/inbox/{messages[0]}/resolve"
        assert_refusal(await client.post(url, headers=actors["peer"],
                                         json={"reader_identity": seat}),
                       "inbox_party_required")
        resolved = await client.post(url, headers=actors["holder"], json={"reader_identity": seat})
        assert resolved.status_code == 200, resolved.text
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", other)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", other)


@pytest.mark.asyncio
@pytest.mark.parametrize("parked", [False, True])
async def test_ordinal_home_outlasts_a_foreign_project_claim(
    secured_inbox, db_pool, monkeypatch, parked,
):
    client, project, actors = secured_inbox
    longer = f"{project}-codex"
    seat = f"{project}-codex-2"
    incumbent = dict(claim_data(project), preferred_seat=seat)
    rival = dict(claim_data(longer), preferred_seat=seat)
    try:
        assert await claim(client, actors["holder"], incumbent) == seat
        if parked:
            message = await send(client, actors["reader"], seat)
        response = await client.post("/session/claim", headers=actors["peer"], json=rival)
        assert response.status_code == 200, response.text
        assert response.json()["seat"] != seat
        assert response.json()["refusal_code"] == "seat_home_mismatch"
        await client.post("/session/release", headers=actors["peer"], json={
            key: rival[key] for key in ("project", "session_key", "session_nonce")
        })
        monkeypatch.setattr(settings, "inbox_authz_mode", "report")
        assert await claim(client, actors["peer"], rival) == seat
        monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
        assert await claim(client, actors["holder"], incumbent) == seat
        if not parked:
            message = await send(client, actors["reader"], seat)
        listed = await inbox(client, actors["holder"], [seat])
        assert [entry["id"] for entry in listed["messages"]] == [message]
        refused = await inbox(client, actors["peer"], [seat])
        assert refused["refused_addresses"] == [seat]
        await db_pool.execute(
            "UPDATE memories SET last_used_at = NOW() - INTERVAL '1 day' "
            "WHERE key = $1 AND project = $2",
            f"seat/{seat}", project,
        )
        assert [entry["id"] for entry in (await inbox(client, actors["holder"], [seat]))["messages"]] == [message]
        assert (await inbox(client, actors["peer"], [seat]))["refused_addresses"] == [seat]
        assert [entry["id"] for entry in (await inbox(client, actors["admin"], [seat]))["messages"]] == [message]
    finally:
        await db_pool.execute("DELETE FROM memories WHERE project = $1", longer)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", longer)


@pytest.mark.asyncio
async def test_inbox_authz_report_is_admin_only_and_mode_is_public(secured_inbox):
    client, _, actors = secured_inbox
    path = "/admin/inbox-authz/report"
    response = await client.get(path, headers=actors["reader"])
    assert response.status_code == 403
    response = await client.get(path, headers=actors["admin"])
    assert response.status_code == 200, response.text
    counts = Counter((record["endpoint"], record["reason"], record["principal"])
                     for record in response.json()["recent"])
    assert all(count <= response.json()["recent_limit"] for count in counts.values())
    assert "counts" in response.json()
    response = await client.get("/health")
    assert response.json()["inbox_authz_mode"] == "enforce"


@pytest.mark.asyncio
async def test_report_flood_does_not_evict_other_principals_or_endpoints(
    secured_inbox, monkeypatch, caplog,
):
    client, project, actors = secured_inbox
    monkeypatch.setattr(settings, "inbox_authz_mode", "report")
    monkeypatch.setattr(inbox_authz, "_counts", Counter())
    monkeypatch.setattr(inbox_authz, "_recent",
                        defaultdict(lambda: deque(maxlen=inbox_authz.REPORT_LIMIT)))
    caplog.set_level("ERROR", logger=inbox_authz.__name__)
    target = f"{project}-unheld"
    await inbox(client, actors["holder"], [target])
    await inbox(client, actors["peer"], [target], "/memory/wake/poll", timeout_seconds=0)
    for _ in range(1000):
        await inbox(client, actors["peer"], [target])
    response = await client.get("/admin/inbox-authz/report", headers=actors["admin"])
    assert response.status_code == 200, response.text
    recent = Counter((record["endpoint"], record["principal"]) for record in response.json()["recent"])
    assert recent == {
        ("/memory/inbox", f"{project}-holder"): 1,
        ("/memory/wake/poll", f"{project}-peer"): 1,
        ("/memory/inbox", f"{project}-peer"): inbox_authz.REPORT_LIMIT,
    }


@pytest.mark.asyncio
async def test_protocol_records_require_their_dedicated_endpoints(secured_inbox):
    client, project, actors = secured_inbox
    payload = {"namespace": settings.primary_namespace, "scope": "death",
               "key": f"{project}-entry", "value": "sample"}
    response = await client.post("/memory/set", headers=actors["holder"], json=payload)
    assert_refusal(response, "protocol_scope_requires_endpoint")


@pytest.mark.asyncio
async def test_read_only_assistant_can_read_and_resolve_its_own_mail(secured_inbox):
    client, project, actors = secured_inbox
    target = f"{project}-reader"
    message = await send(client, actors["holder"], target)
    result = await inbox(client, actors["reader"], [target])
    assert [entry["id"] for entry in result["messages"]] == [message]
    response = await client.post(f"/memory/inbox/{message}/resolve",
                                 headers=actors["reader"],
                                 json={"reader_identity": target})
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/memory/inbox",
    "/memory/inbox/unread-summary",
    "/memory/wake/poll",
    "/memory/inbox/wait",
])
async def test_inbox_read_handlers_preserve_policy_refusals(secured_inbox, monkeypatch, path):
    from contextlib import asynccontextmanager

    from server.routers import memory

    @asynccontextmanager
    async def refuse(policy, *args, **kwargs):
        policy.refuse("inbox_address_not_held")
        yield

    client, project, actors = secured_inbox
    monkeypatch.setattr(memory, "inbox_read_scope", refuse)
    address = f"{project}-holder"
    response = await client.post(path, headers=actors["holder"],
                                 json={"listen_set": [address], "reader_identity": address,
                                       "timeout_seconds": 0})
    assert_refusal(response, "inbox_address_not_held")


async def test_watch_wait_checks_write_access_and_rechecks_credentials(secured_inbox, monkeypatch):
    from server.routers import memory
    from server.services.watch_claim import mint_nonce, watch_claim, watch_release, watch_status

    client, project, actors = secured_inbox
    seat = await claim(client, actors["holder"], claim_data(project))
    nonce = mint_nonce()
    await watch_claim(seat, nonce, "bridge", "/tmp/p", [seat],
                      seat_nonce=claim_data(project)["session_nonce"])
    data = {"listen_set": [seat], "reader_identity": seat, "watch_nonce": nonce,
            "timeout_seconds": 300}
    path = "/memory/inbox/wait"
    clock = 0
    last = None

    async def revoke(gen, delay):
        nonlocal clock, last
        assert clock == 0
        last = await watch_status(seat)
        await principal_service.deactivate_principal(f"{project}-holder")
        clock += 30

    monkeypatch.setattr(memory, "monotonic", lambda: clock)
    monkeypatch.setattr(memory.inbox_notify, "wait_for_change", revoke)
    try:
        before = await watch_status(seat)
        denied = await client.post(path, headers=actors["reader"], json=data)
        assert denied.status_code == 403
        assert await watch_status(seat) == before
        response = await client.post(
            path, headers={**actors["holder"], "X-Watch-Ack": "early"}, json=data)
        assert response.headers["X-Watch-Status"] == "renewed"
        assert response.json()["status_code"] == 401
        assert last and last != before
        assert await watch_status(seat) == last
    finally:
        await watch_release(seat, nonce)


@pytest.mark.asyncio
async def test_parked_seats_predict_assigned_claims(secured_inbox, db_pool, monkeypatch):
    client, project, actors = secured_inbox
    holder, peer = f"{project}-holder", f"{project}-peer"
    marked, unknown, other, own, blocked, clear = names = [
        f"{project}-codex-{i}" for i in range(2, 8)
    ]
    await db_pool.executemany(
        """INSERT INTO seat_claimants (namespace, project, seat, claimant, mail_blocked)
           VALUES ($1, $2, $3, $4, $5)""",
        [(settings.primary_namespace, project, seat, claimant, flag)
         for seat, claimant, flag in [(unknown, None, False), (other, peer, False),
                                      (own, holder, False), (blocked, holder, True),
                                      (clear, peer, False)]],
    )
    for target in (marked, marked + "@host", unknown, other + "@host", own, blocked):
        await send(client, actors["reader"], target)

    async def listing(**options):
        response = await client.post("/session/seats", headers=actors["reader"],
                                     json={"project": project, **options})
        assert response.status_code == 200, response.text
        return response.json()

    original = await listing()
    assert "parked" not in original
    assert await listing(include_parked=False) == original
    expected = {marked: None, unknown: None, other: peer, own: holder, blocked: holder}
    for mode in ("report", "enforce"):
        monkeypatch.setattr(settings, "inbox_authz_mode", mode)
        result = await listing(include_parked=True)
        assert result == dict(original, parked=[
            {"seat": seat, "claimant": claimant} for seat, claimant in expected.items()
        ])

    for seat in names:
        data = dict(claim_data(project), preferred_seat=seat, assigned_by="launcher",
                    session_key=seat + "-key", session_nonce=seat + "-nonce")
        response = await client.post("/session/claim", headers=actors["holder"], json=data)
        if any(row["seat"] == seat and row["claimant"] != holder for row in result["parked"]):
            assert response.status_code == 409, response.text
            assert "seat_claimant_required" in response.json()["detail"]
        else:
            assert response.status_code == 200, response.text
            assert response.json()["seat"] == seat


@pytest.mark.asyncio
async def test_parked_family_includes_custom_names_and_only_open_mail(
    secured_inbox, db_pool, monkeypatch,
):
    from server.services import project_alias

    client, project, actors = secured_inbox
    monkeypatch.setattr(settings, "lane_reservation_enabled", True)
    alias = project + "old"
    custom, legacy = project + "custom", alias + "-codex-2"
    await db_pool.execute(
        "INSERT INTO seat_claimants (namespace, project, seat, claimant) VALUES ($1,$2,$3,$4)",
        settings.primary_namespace, project, custom, project + "-holder",
    )
    for target in (custom, legacy, project + "other-codex-1", project + "-codex"):
        await send(client, actors["reader"], target)
    for action in ("archive", "resolve"):
        message = await send(client, actors["reader"], project + "-" + action)
        response = await client.post(f"/memory/inbox/{message}/{action}", headers=actors["admin"],
                                     json={"reader_identity": project + "-admin"})
        assert response.status_code == 200, response.text
    monkeypatch.setattr(project_alias, "_aliases", {alias: project})
    response = await client.post("/session/seats", headers=actors["reader"],
                                 json={"project": alias, "include_parked": True})
    assert response.json()["parked"] == [
        {"seat": custom, "claimant": project + "-holder"},
        {"seat": legacy, "claimant": None},
    ]


@pytest.mark.asyncio
async def test_dead_seat_sweep_unparks_assigned_claim(secured_inbox, db_pool, monkeypatch, caplog):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.services import cleanup_task

    client, project, actors = secured_inbox
    seat = project + "-codex-2"
    data = dict(claim_data(project), preferred_seat=seat, assigned_by="launcher")
    await send(client, actors["reader"], seat + "@host", from_=project + "-claude-3")
    await db_pool.execute("UPDATE memories SET created_at = now() - interval '72 hours' "
                          "WHERE scope = 'inbox' AND user_id = $1", seat + "@host")

    async def parked():
        response = await client.post("/session/seats", headers=actors["reader"],
                                     json={"project": project, "include_parked": True})
        return response.json()["parked"]

    assert await parked() == [{"seat": seat, "claimant": None}]
    refused = await client.post("/session/claim", headers=actors["peer"], json=data)
    assert refused.status_code == 409
    assert "seat_claimant_required" in refused.json()["detail"]
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(cleanup_task, "asyncio", SimpleNamespace(
        sleep=sleep, CancelledError=asyncio.CancelledError))
    with caplog.at_level("INFO", logger=cleanup_task.__name__):
        await cleanup_task.inbox_autoresolve_loop()
    assert sleep.await_args_list[0].args == (settings.inbox_autoresolve_interval_hours * 3600,)
    assert "Inbox dead-seat sweep resolved=1" in caplog.text
    assert await parked() == []
    assert await claim(client, actors["peer"], data) == seat


@pytest.mark.asyncio
async def test_dead_seat_sweep_boundaries(secured_inbox, db_pool, monkeypatch):
    from server.services import session_registry as registry

    _, project, _ = secured_inbox
    ns = settings.primary_namespace
    owner, role, custom = [project + suffix for suffix in ("-owner", "-role", "-custom")]
    monkeypatch.setattr(settings, "owner_principal_name", owner)
    live, grace, present, stale, dead, reused, released, breathing = [
        f"{project}-codex-{i}" for i in range(2, 10)]
    now = datetime.now(timezone.utc).isoformat()
    cert = dict(death_certified=True, death_certified_at=now,
                death_certified_nonce="old", session_nonce="old")
    expired = registry.SEAT_GRACE_SECONDS + 60
    await db_pool.executemany(
        """INSERT INTO memories (namespace, scope, user_id, project, key, value,
                                 metadata, created_at, last_used_at)
           VALUES ($1,'seat','global',$2,'seat/' || $3,'',$4,now() - interval '10 days',
                   now() - make_interval(secs => $5))""",
        [(ns, project, name, json.dumps(md), age) for name, md, age in [
            (live, {}, 0), (grace, {}, expired // 2), (present, {}, expired),
            (stale, {}, expired), (dead, cert, 0), (reused, dict(cert, session_nonce="new"), 0)]],
    )
    await db_pool.executemany(
        """INSERT INTO memories (namespace, scope, user_id, key, value, metadata)
           VALUES ($1,'presence',$2,'presence/' || $3,'',
                   CASE WHEN $4 THEN jsonb_build_object('released_at', now()) ELSE '{}' END)""",
        [(ns, project, name, name == released) for name in (present, breathing, released)],
    )
    protected = [project, project + "-codex", project + "-claude", role, owner,
                 "machine:host", "admin", project + "-peer"]
    await db_pool.executemany(
        "INSERT INTO seat_claimants (namespace, project, seat) VALUES ($1,$2,$3)",
        [(ns, project, name) for name in [*protected, custom]],
    )
    await db_pool.execute("INSERT INTO address_roles (role, holder) VALUES ($1,$2)", role, live)
    try:
        expected = {custom, stale + "@host", dead + "@host", released + "@host"}
        targets = [live, grace, present, reused, breathing,
                   *protected, project + "-other", "unknown-" + project + "-codex-3"]
        rows = [(name, {}, 96) for name in expected]
        rows.extend((name + "@host", {}, 96) for name in targets)
        rows.extend([(custom, {}, 71), (custom, {"archived": True}, 96),
                     (custom, {"status": "superseded"}, 96)])
        await db_pool.executemany(
            """INSERT INTO memories (namespace, scope, user_id, project, key, value,
                                     metadata, created_at)
               VALUES ($1,'inbox',$2,$3,$4,'',$5,now() - make_interval(hours => $6))""",
            [(ns, name, project, str(i), json.dumps({"from": live, **md}), age)
             for i, (name, md, age) in enumerate(rows)],
        )
        assert await registry.inbox_autoresolve_dead_seats(batch_size=2) == 2
        await registry.inbox_autoresolve_dead_seats()
        result = await db_pool.fetch(
            "SELECT user_id, metadata FROM memories WHERE project=$1 AND scope='inbox' ORDER BY id",
            project,
        )
        assert len(result) == len(rows)
        for row, (target, original, age) in zip(result, rows):
            md = json.loads(row["metadata"])
            assert md.pop("from") == live
            assert row["user_id"] == target
            if target in expected and not original and age == 96:
                assert md.pop("resolved_at")
                assert md == {"status": "resolved", "resolved_by": "system:dead-seat-sweep"}
            else:
                assert md == original, target
    finally:
        await db_pool.execute("DELETE FROM address_roles WHERE role=$1", role)


@pytest.mark.asyncio
async def test_dead_seat_sweep_requires_agent_sender(secured_inbox, db_pool, monkeypatch):
    from server.services.session_registry import inbox_autoresolve_dead_seats

    _, project, _ = secured_inbox
    ns = settings.primary_namespace
    await seat_claim(**claim_data(project))
    target = project + "-codex-2"
    sender = project + "-claude-3@host"
    owner, role, custom = [project + suffix for suffix in ("-owner", "-role", "-custom")]
    monkeypatch.setattr(settings, "owner_principal_name", owner)
    principal = project + "-peer"
    alias = project + "-codex-4"
    await principal_service.add_alias(principal, alias.upper(), "test")
    qualified = project + "-claude-3@other"
    await principal_service.add_alias(principal, qualified.upper(), "test")
    reserved = [owner, "admin", principal, alias, role, "machine:host", project, project + "-codex"]
    await db_pool.executemany(
        "INSERT INTO seat_claimants (namespace, project, seat) VALUES ($1,$2,$3)",
        [(ns, project, name) for name in [*reserved, custom]],
    )
    protected = [{"from": name} for name in [
        *reserved, "admin@host", qualified, project + "-unknown",
    ]]
    protected.extend([
        {}, {"from": sender, "relayed_from": owner},
        {"from": sender, "intent": "escalate"},
        {"from": sender, "intent": "authority-directive"},
    ])
    eligible = [{"from": sender, "relayed_from": None}, {"from": custom}]
    await db_pool.execute("INSERT INTO address_roles (role, holder) VALUES ($1,$2)", role, sender)
    try:
        await db_pool.executemany(
            """INSERT INTO memories (namespace, scope, user_id, project, key, value,
                                     metadata, created_at)
               VALUES ($1,'inbox',$2,$3,$4,'',$5,now() - interval '72 hours')""",
            [(ns, target, project, str(i), json.dumps(md))
             for i, md in enumerate(protected + eligible)],
        )
        count = await inbox_autoresolve_dead_seats()
        rows = await db_pool.fetch(
            "SELECT metadata FROM memories WHERE scope='inbox' AND user_id=$1 ORDER BY id", target,
        )
        assert [json.loads(row["metadata"]).get("status") for row in rows] == (
            [None] * len(protected) + ["resolved"] * len(eligible)
        )
        assert count == len(eligible)
    finally:
        await db_pool.execute("DELETE FROM address_roles WHERE role=$1", role)
