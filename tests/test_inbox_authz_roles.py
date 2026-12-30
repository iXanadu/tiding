import asyncio

import pytest
import pytest_asyncio

from server.config import settings
from server.routers import memory
from server.services import address_roles
from tests.test_inbox_authz import assert_refusal, claim, claim_data, inbox, secured_inbox, send


@pytest_asyncio.fixture
async def role_mailbox(secured_inbox, db_pool):
    client, role, actors = secured_inbox
    holder = f"{role}-holder"
    assigned = await client.put(f"/admin/roles/{role}", headers=actors["admin"],
                                json={"holder": holder})
    assert assigned.status_code == 200, assigned.text
    try:
        yield client, role, actors
    finally:
        await db_pool.execute("DELETE FROM address_role_history WHERE role = $1", role)
        await db_pool.execute("DELETE FROM address_roles WHERE role = $1", role)
        await address_roles.refresh(force=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["report", "enforce"])
async def test_current_role_holder_can_read_and_handle_mail(role_mailbox, db_pool, monkeypatch, mode):
    client, role, actors = role_mailbox
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    holder = f"{role}-holder"
    qualified = f"{role}@test-host"
    message = await send(client, actors["reader"], role)
    qualified_message = await send(client, actors["reader"], qualified)

    listed = await inbox(client, actors["holder"], [holder, qualified])
    assert {entry["id"] for entry in listed["messages"]} == {message, qualified_message}
    assert not listed["refused_addresses"]
    since = "2020-01-01T00:00:00Z"
    waited = await inbox(client, actors["holder"], [holder], "/memory/inbox/wait",
                         since=since, timeout_seconds=0)
    assert [entry["id"] for entry in waited["messages"]] == [message]

    wake = await client.post("/memory/wake", headers=actors["reader"],
                             json={"to": role, "ref": f"test/{role}"})
    assert wake.status_code == 200, wake.text
    poll = await inbox(client, actors["holder"], [holder], "/memory/wake/poll", since=since)
    assert [entry["id"] for entry in poll["wakes"]] == wake.json()["ids"]

    get_mail = {"namespace": settings.primary_namespace, "scope": "inbox",
                "user_id": qualified, "key": qualified_message}
    response = await client.post("/memory/get", headers=actors["holder"], json=get_mail)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok"
    for action, message_id in (("ack", message), ("resolve", qualified_message)):
        response = await client.post(f"/memory/inbox/{message_id}/{action}",
                                     headers=actors["holder"], json={"reader_identity": holder})
        assert response.status_code == 200, response.text
    assert await db_pool.fetchval(
        "SELECT metadata->'recipient_read_principals'->>0 FROM memories WHERE key = $1", message,
    ) == holder
    assert await db_pool.fetchval(
        "SELECT metadata->>'resolved_by_principal' FROM memories WHERE key = $1", qualified_message,
    ) == holder

    report = await client.get("/admin/inbox-authz/report", headers=actors["admin"])
    assert report.status_code == 200, report.text
    assert not any(record["principal"] == holder for record in report.json()["recent"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "enforce"])
async def test_same_named_project_cannot_confer_role_mail(role_mailbox, monkeypatch, mode):
    client, role, actors = role_mailbox
    data = claim_data(role)
    seat = await claim(client, actors["peer"], data)
    qualified = f"{role}@{data['host']}"
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    messages = {await send(client, actors["reader"], address) for address in (role, qualified)}

    headers = {**actors["peer"], "X-Engram-Project": role, "X-Engram-Machine": data["host"]}
    listed = await inbox(client, headers, [seat, role, qualified], reader_identity=f"{role}-holder")
    if mode == "off":
        assert {entry["id"] for entry in listed["messages"]} == messages
        assert not listed["refused_addresses"]
    else:
        assert listed["messages"] == []
        assert listed["refused_addresses"] == [role, qualified]


@pytest.mark.asyncio
async def test_role_handover_refreshes_in_flight_wait(role_mailbox, monkeypatch):
    client, role, actors = role_mailbox
    clock = 100.0
    started, resume = asyncio.Event(), asyncio.Event()
    reads = []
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
    wait = asyncio.create_task(inbox(client, actors["holder"], [role], "/memory/inbox/wait",
                                     since="2020-01-01T00:00:00Z", timeout_seconds=31))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        successor = f"{role}-peer"
        assigned = await client.put(f"/admin/roles/{role}", headers=actors["admin"],
                                    json={"holder": successor})
        assert assigned.status_code == 200, assigned.text
        message = await send(client, actors["reader"], role)
        clock = 130.0
        resume.set()
        waited = await asyncio.wait_for(wait, timeout=5)
        assert waited["status"] == "timeout"
        assert waited["messages"] == []
        assert waited["refused_addresses"] == [role]
        assert reads == [[role], []]

        url = f"/memory/inbox/{message}/ack"
        denied = await client.post(url, headers=actors["holder"], json={"reader_identity": successor})
        assert_refusal(denied, "inbox_party_required")
        listed = await inbox(client, actors["peer"], [successor])
        assert [entry["id"] for entry in listed["messages"]] == [message]
    finally:
        if not wait.done():
            wait.cancel()
            await asyncio.gather(wait, return_exceptions=True)
