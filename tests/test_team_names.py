from uuid import uuid4

import pytest
import pytest_asyncio

from server.config import settings
from server.services import address_roles, display_names
from server.services.memory_service import INBOX_NAMESPACE, presence_update
from server.services.principal_service import create_principal


@pytest_asyncio.fixture
async def mailboxes(db_pool, monkeypatch):
    monkeypatch.setattr(display_names, "_validated", ("", {}))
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
    await display_names.validate_display_aliases()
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
    await display_names.validate_display_aliases()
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
    assert {message["to"] for message in direct["messages"]} == {lead, f"{lead}@example-host"}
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


async def test_self_mail_responses_show_only_display_names(client, db_pool, mailboxes, monkeypatch):
    names, headers = mailboxes
    bot, lead = names["bot"], names["lead"]
    stored_seat, shown_seat = f"{bot}-2@example-host", f"{lead}-2@example-host"
    monkeypatch.setattr(settings, "display_aliases", f"{bot}={lead}")
    await display_names.validate_display_aliases()
    mailbox = {"listen_set": [bot], "reader_identity": f"{bot}-3@example-host"}
    empty = await post(client, "inbox", headers["bot"], **mailbox)
    assert f"You are listening as '{lead}-3@example-host' on: ['{lead}'" in empty["guidance"]

    sent = await post(client, "send", headers["bot"], to=bot, from_=stored_seat,
                      from_lane=bot, body="Self mail")
    wake = await post(client, "wake", headers["bot"], to=bot,
                      ref="huddle/example", from_=stored_seat)
    await db_pool.execute(
        "UPDATE memories SET metadata = metadata || jsonb_build_object("
        "'from_seat', $2::text, 'from_project', $3::text, 'from_child_key_id', 'example-key') "
        "WHERE key = ANY($1::text[])", [sent["id"], *wake["ids"]], stored_seat, bot,
    )
    listing = await post(client, "inbox", headers["bot"], **mailbox)
    waited = await post(client, "inbox/wait", headers["bot"], **mailbox,
                        since="2000-01-01T00:00:00Z", timeout_seconds=1)
    fetched = await post(client, "get", headers["bot"], scope="inbox",
                         namespace=INBOX_NAMESPACE, user_id=bot, key=sent["id"])
    polled = await post(client, "wake/poll", headers["bot"], **mailbox)

    def check_fields(value, path=()):
        if isinstance(value, dict):
            for field, child in value.items():
                if field not in {"reply_address", "listen_set"}:
                    check_fields(child, (*path, field))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                check_fields(child, (*path, index))
        elif isinstance(value, str):
            assert bot not in value, path

    for response in (listing, waited, fetched, polled):
        check_fields(response)
    for mail in (listing["messages"][0], waited["messages"][0]):
        assert mail["from_lane"] == mail["from_project"] == mail["to"] == lead
        assert mail["from_seat"] == mail["from_"] == shown_seat
        assert mail["reply_address"] == stored_seat
    for event in (waited["wakes"][0], polled["wakes"][0]):
        assert event["to"] == event["from_project"] == lead
        assert event["from_seat"] == shown_seat
    assert fetched["memory"]["user_id"] == lead
    assert fetched["memory"]["from_seat"] == shown_seat
    whoami = (await client.get("/whoami", headers=headers["bot"])).json()
    assert whoami["listen_set"][0] == bot


@pytest.mark.parametrize("collision", ["principal", "foreign role", "own role"])
async def test_startup_display_alias_collision_guard(client, db_pool, mailboxes, monkeypatch,
                                                     caplog, collision):
    names, headers = mailboxes
    bot, lead, research = (names[label] for label in ("bot", "lead", "research"))
    stored = research if collision == "foreign role" else bot
    shown = research if collision == "principal" else lead
    monkeypatch.setattr(settings, "display_aliases", f"{stored}={shown}")
    await display_names.validate_display_aliases()

    expected = shown if collision == "own role" else stored
    label = "research" if collision == "foreign role" else "bot"
    for _ in range(2):
        response = await client.get("/whoami", headers=headers[label])
        assert response.json()["inbox_address"] == expected
    warnings = [record for record in caplog.records if record.name == display_names.__name__]
    assert len(warnings) == (0 if collision == "own role" else 1)


async def test_assistant_team_fallback_preserves_order_and_explicit_team(client, mailboxes, monkeypatch):
    names, headers = mailboxes
    bot, research = names["bot"], names["research"]
    monkeypatch.setenv("ENGRAM_ASSISTANT_PRINCIPALS", f" {research.upper()}, ,{bot}, {research}")
    monkeypatch.setattr(settings, "assistant_principals", type(settings)().assistant_principals)
    monkeypatch.setattr(settings, "team", "")
    roster = await post(client, "roster", headers["reader"])
    assert [item["address"] for item in roster["team"]] == [research, bot]

    monkeypatch.setattr(settings, "team", names["lead"])
    roster = await post(client, "roster", headers["reader"])
    assert [item["address"] for item in roster["team"]] == [names["lead"]]


async def test_assistant_signal_send_and_reply(client, db_pool, mailboxes, monkeypatch):
    from server.services.mail_signal import issue_signal, revoke_signal

    names, headers = mailboxes
    bot, lead, reader = (names[label] for label in ("bot", "lead", "reader"))
    await issue_signal(bot, bot, None)
    try:
        monkeypatch.setattr(settings, "assistant_principals", "")
        unclassified = await post(client, "send", headers["reader"], to=bot, body="Hello")
        assert unclassified["cost_warnings"] == ["Woke 0 agents."]
        assert "mail relay wakes assistants" not in unclassified["guidance"]

        monkeypatch.setattr(settings, "assistant_principals", bot)
        sent = await post(client, "send", headers["reader"], to=lead, body="Action", intent="action")
        assert sent["cost_warnings"] == ["Woke 0 agents.", f"Assistant relay: {bot}."]
        assert "mail relay wakes assistants" in sent["guidance"]

        fyi = await post(client, "send", headers["reader"], to=bot, body="FYI", intent="fyi")
        assert fyi["cost_warnings"] == ["Woke 0 agents (fyi) — delivered for their next turn."]

        parent = await post(client, "send", headers["bot"], to=reader, body="Question")
        reply = await post(client, "send", headers["reader"], to=bot, body="Answer",
                           in_reply_to=parent["id"], intent="action")
        assert reply["cost_warnings"] == ["Woke 0 agents.", f"Assistant relay: {bot}."]

        await revoke_signal(bot)
        revoked = await post(client, "send", headers["reader"], to=bot, body="Action", intent="action")
        assert revoked["cost_warnings"] == ["Woke 0 agents."]
    finally:
        await db_pool.execute("DELETE FROM mail_signal WHERE address = $1", bot)


@pytest.mark.parametrize("route,signal,assistant,warn_bot,warn_peer", [
    ("direct", "live", True, False, False),
    ("role", "live", True, False, False),
    ("reply", "live", True, False, False),
    ("fanout", "live", True, False, True),
    ("direct", "revoked", True, True, False),
    ("direct", "missing", True, True, False),
    ("direct", "live", False, True, False),
    ("peer", "live", True, False, True),
])
async def test_assistant_send_advisories(
    client, db_pool, mailboxes, monkeypatch, route, signal, assistant, warn_bot, warn_peer,
):
    from server.services.mail_signal import issue_signal, revoke_signal

    names, headers = mailboxes
    bot, lead, research = (names[label] for label in ("bot", "lead", "research"))
    monkeypatch.setattr(settings, "assistant_principals", bot if assistant else "")
    for name in (bot, lead, research):
        await presence_update(identity=name, project=name, state="running")
    await db_pool.execute(
        "UPDATE memories SET last_used_at = NOW() - INTERVAL '1 hour' "
        "WHERE scope = 'presence' AND user_id = ANY($1::text[])",
        [bot, lead, research],
    )
    target = {"role": lead, "fanout": [bot, research], "peer": research}.get(route, bot)
    try:
        if signal != "missing":
            await issue_signal(bot, bot, None)
        if signal == "revoked":
            await revoke_signal(bot)

        payload = {}
        if route == "reply":
            parent = await post(client, "send", headers["bot"], to=names["reader"], body="Question")
            payload["in_reply_to"] = parent["id"]
        sent = await post(client, "send", headers["reader"], to=target, body="Please reply",
                          intent="action", **payload)

        assert ("mail relay wakes assistants" in sent["guidance"]) == (assistant and route != "peer")
        stale_addresses = {
            warning.split(":", 1)[0] for warning in sent.get("recipient_warnings") or []
            if "do not expect a reply" in warning
        }
        expected = {bot} if warn_bot else set()
        if warn_peer:
            expected.add(research)
        assert stale_addresses == expected
    finally:
        await db_pool.execute("DELETE FROM mail_signal WHERE address = $1", bot)


async def test_assistant_old_presence_has_no_seat_status(client, db_pool, mailboxes, monkeypatch):
    names, headers = mailboxes
    bot, reader = names["bot"], names["reader"]
    for name in bot, reader:
        await presence_update(identity=name, project=name, state="running",
                              session_nonce="first")
        await presence_update(identity=name, project=name, state="running",
                              session_nonce="second")
        await db_pool.execute(
            "UPDATE memories SET last_used_at = NOW() - INTERVAL '1 hour', "
            "metadata = metadata || jsonb_build_object('farewell_at', NOW()) "
            "WHERE key = $1 AND user_id = $2", f"presence/{name}", name,
        )
    monkeypatch.setattr(settings, "assistant_principals", bot)
    roster = await post(client, "roster", headers["reader"])
    entries = {entry["identity"]: entry for entry in roster["entries"]}
    assert entries[bot]["state"] == "assistant"
    assert not entries[bot]["is_stale"]
    assert not entries[bot]["collision"]
    assert entries[bot].get("farewell_at") is None
    assert entries[reader]["state"] == "running"
    assert entries[reader]["is_stale"]
    assert entries[reader]["collision"]
    assert entries[reader]["farewell_at"]
