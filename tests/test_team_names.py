from uuid import uuid4

import pytest
import pytest_asyncio

from server.config import settings
from server.services import address_roles
from server.services.memory_service import INBOX_NAMESPACE, presence_update
from server.services.principal_service import create_principal


@pytest_asyncio.fixture
async def mailboxes(db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    prefix = f"team-{uuid4().hex[:8]}"
    names = {label: f"{prefix}-{label}" for label in ("bot", "lead", "research", "reader")}
    headers = {}
    try:
        for label in ("bot", "research", "reader"):
            _, token = await create_principal(names[label], "agent", read_namespaces=[INBOX_NAMESPACE])
            headers[label] = {"Authorization": f"Bearer {token}"}
        await address_roles.assign(names["lead"], names["bot"])
        yield names, headers
    finally:
        await db_pool.execute("DELETE FROM memories WHERE user_id LIKE $1", prefix + "%")
        await db_pool.execute("DELETE FROM address_roles WHERE role = $1", names["lead"])
        await db_pool.execute("DELETE FROM address_role_history WHERE role = $1", names["lead"])
        await db_pool.execute("DELETE FROM principals WHERE name LIKE $1", prefix + "%")
        await address_roles.refresh(force=True)


async def post(client, path, headers, **payload):
    response = await client.post(f"/memory/{path}", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("qualified", [False, True])
async def test_sender_display_on_mail_and_room_wakes(client, db_pool, mailboxes, monkeypatch, qualified):
    names, headers = mailboxes
    bot, lead, reader = (names[label] for label in ("bot", "lead", "reader"))
    suffix = "@example-host" if qualified else ""
    stored, shown = bot + suffix, lead + suffix
    sent = await post(client, "send", headers["bot"], to=reader, body="Mail", from_=stored)
    wake = await post(client, "wake", headers["bot"], to=reader, ref="huddle/example", from_=stored)
    mailbox = {"listen_set": [reader], "reader_identity": reader}
    get = {"scope": "inbox", "namespace": INBOX_NAMESPACE, "user_id": reader, "key": sent["id"]}

    unaliased = (await post(client, "inbox", headers["reader"], **mailbox))["messages"][0]
    assert (unaliased["from_"], unaliased["from_principal"]) == (stored, bot)
    assert "reply_address" not in unaliased
    assert "from_principal" not in (await post(client, "get", headers["reader"], **get))["memory"]

    monkeypatch.setattr(settings, "display_aliases", f" {bot.upper()} = {lead.upper()} , ")
    listing = await post(client, "inbox", headers["reader"], **mailbox)
    waited = await post(client, "inbox/wait", headers["reader"], **mailbox,
                        since="2000-01-01T00:00:00Z", timeout_seconds=1)
    polled = await post(client, "wake/poll", headers["reader"], **mailbox)
    fetched = await post(client, "get", headers["reader"], **get)
    for result in (listing["messages"][0], waited["messages"][0], waited["wakes"][0],
                   polled["wakes"][0], fetched["memory"]):
        assert (result["from_"], result["from_principal"]) == (shown, lead)
    assert listing["messages"][0]["reply_address"] == stored

    rows = await db_pool.fetch(
        "SELECT key, user_id, metadata->>'from' AS label, metadata->>'from_principal' AS principal "
        "FROM memories WHERE key = ANY($1::text[])", [sent["id"], *wake["ids"]],
    )
    assert len(rows) == 2
    for row in rows:
        assert (row["user_id"], row["label"], row["principal"]) == (reader, stored, bot)
    assert (await post(client, "get", headers["bot"], **get))["memory"]["from_principal"] == lead
    denied = await client.post("/memory/get", headers=headers["research"], json=get)
    assert denied.status_code == 403
    assert denied.json()["detail"] == {"code": "inbox_party_required"}


async def test_team_roster_and_receipt_keep_existing_routes(client, db_pool, mailboxes, monkeypatch):
    names, headers = mailboxes
    bot, lead, research, reader = (names[label] for label in ("bot", "lead", "research", "reader"))
    monkeypatch.setattr(settings, "display_aliases", f"{bot}={lead}")
    watcher = await client.get("/whoami", headers=headers["bot"])
    assert watcher.json()["inbox_address"] == watcher.json()["display_name"] == lead
    assert watcher.json()["name"] == watcher.json()["listen_set"][0] == bot

    for destination in (bot, f"{bot}@example-host", lead):
        sent = await post(client, "send", headers["reader"], to=destination, body=destination)
        shown = destination.replace(bot, lead)
        assert f"You just sent to '{shown}'" in sent["guidance"]
        assert sent.get("display_recipients", [destination]) == [shown]
        assert await db_pool.fetchval("SELECT user_id FROM memories WHERE key = $1", sent["id"]) == destination

    direct = await post(client, "inbox", headers["bot"],
                        listen_set=[bot, f"{bot}@example-host", lead], reader_identity=bot)
    assert {message["to"] for message in direct["messages"]} == {bot, f"{bot}@example-host", lead}
    await presence_update(identity=bot, project=bot, state="running")
    # A second role keeps its own directory address and displays the same holder.
    other_role = f"{lead}-backup"
    await address_roles.assign(other_role, bot)
    try:
        monkeypatch.setattr(settings, "team", f" {research.upper()} , {lead} ")
        roster = await post(client, "roster", headers["bot"])
        assert next(iter(roster)) == "team"
        team = roster["team"]
        assert [item["address"] for item in team] == [research, lead]
        assert [item["holder"] for item in team] == [research, lead]
        assert team[0]["last_mail_at"] is None and team[1]["last_mail_at"]
        assert {entry["address"] for entry in roster["directory"]}.isdisjoint({bot, lead, research})
        backup = next(entry for entry in roster["directory"] if entry["address"] == other_role)
        assert backup["holder"] == lead
        assert any(entry["identity"] == lead for entry in roster["entries"])
        assert await db_pool.fetchval("SELECT holder FROM address_roles WHERE role = $1", lead) == bot
        outsider = await post(client, "roster", headers["reader"])
        assert [entry["last_mail_at"] for entry in outsider["team"]] == [None, None]
        monkeypatch.setattr(settings, "team", "")
        without_team = await post(client, "roster", headers["bot"])
        assert "team" not in without_team
        assert any(entry["kind"] == "mailbox" and entry["address"] == lead
                   for entry in without_team["directory"])
    finally:
        await db_pool.execute("DELETE FROM address_roles WHERE role = $1", other_role)
        await db_pool.execute("DELETE FROM address_role_history WHERE role = $1", other_role)
