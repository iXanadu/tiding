"""SEND-ADVISORY-STALE-1: a send must not describe the previous holder.

A seat whose number was reissued seconds earlier used to return the
predecessor's exit ("watcher OBSERVED the session exit … do not expect a
reply") and no wake, while a new session already held the name. Exit
evidence lived on the presence row keyed by NAME until the successor's
first heartbeat; a claim is the moment the name changes hands.
"""

import json
from datetime import datetime, timezone

import asyncpg
import pytest

from server.config import settings
from server.services.session_registry import death_certify


PROJECT = "staleadv1"
S1_KEY = "chair-key"
S1_NONCE = "occupant-s1"
S2_KEY = "chair-key"
S2_NONCE = "occupant-s2"


@pytest.fixture(autouse=True)
async def clear_rows(db_pool):
    async def wipe():
        async with db_pool.acquire() as conn:
            await conn.execute(
                """
                DELETE FROM memories
                WHERE (scope IN ('seat', 'death', 'lane_cursor') AND project = $1)
                   OR (scope = 'presence' AND user_id = $1)
                   OR (scope = 'inbox' AND user_id LIKE $2)
                """,
                PROJECT, PROJECT + "%",
            )

    await wipe()
    yield
    await wipe()


async def _claim(client, key, nonce, preferred=None):
    body = {
        "project": PROJECT, "provider": "claude",
        "session_key": key, "session_nonce": nonce,
    }
    if preferred:
        body["preferred_seat"] = preferred
    r = await client.post("/session/claim", json=body)
    assert r.status_code == 200, r.text
    return r.json()["seat"]


async def _beat(client, seat, nonce):
    r = await client.post("/memory/presence", json={
        "identity": seat, "project": PROJECT, "state": "running",
        "provider": "claude", "session_nonce": nonce,
    })
    assert r.status_code == 200, r.text


async def _farewell(client, seat, nonce=None):
    body = {
        "identity": seat, "project": PROJECT, "state": "running",
        "farewell": True,
    }
    if nonce:
        body["session_nonce"] = nonce
    r = await client.post("/memory/presence", json=body)
    assert r.status_code == 200, r.text


async def _send_action(client, seat):
    r = await client.post("/memory/send", json={
        "to": seat, "from_": "peer-claude-2", "intent": "action",
        "subject": "need a reply", "body": "are you the new holder?"})
    assert r.status_code == 200, r.text
    return r.json()


def _exit_warning(payload):
    warns = payload.get("recipient_warnings") or []
    return [w for w in warns
            if "do not expect a reply" in w
            or "OBSERVED the session exit" in w
            or "CERTIFIED the session dead" in w
            or "holder is gone" in w]


@pytest.mark.asyncio
async def test_farewell_without_successor_still_warns(client):
    """Control: an unreissued dead chair is still an honest no-reply."""
    seat = await _claim(client, S1_KEY, S1_NONCE)
    await _beat(client, seat, S1_NONCE)
    await _farewell(client, seat, S1_NONCE)
    payload = await _send_action(client, seat)
    assert _exit_warning(payload), payload


@pytest.mark.asyncio
async def test_send_after_reissue_does_not_report_predecessor_exit(client):
    """S1 holds X, exits, S2 claims X, send before S2 heartbeats.

    The receipt must not describe S1's observed exit, and must not tell the
    sender nobody will wake. The name has a new occupant; mail is pending.
    """
    seat = await _claim(client, S1_KEY, S1_NONCE)
    await _beat(client, seat, S1_NONCE)
    await _farewell(client, seat, S1_NONCE)

    # Newest-wins: same session_key, new nonce reissues the ordinal.
    asserted = await _claim(client, S2_KEY, S2_NONCE)
    assert asserted == seat

    payload = await _send_action(client, seat)
    assert not _exit_warning(payload), (
        "send described the previous holder's exit after the seat was "
        "reissued: " + repr(payload.get("recipient_warnings"))
    )
    warns = payload.get("recipient_warnings") or []
    assert any("holder just changed" in w for w in warns), (
        "send neither named the new holder nor said the holder just changed; "
        f"got {warns!r}"
    )
    cost = payload.get("cost_warnings") or []
    assert not any("Woke 0" in c for c in cost), (
        "send reported no wake for a seat that already has a successor: "
        f"{cost!r}"
    )


@pytest.mark.asyncio
async def test_exit_older_than_claim_is_ignored_even_if_still_on_the_row(
        client, db_pool):
    """Defense in depth: the advisory keys exit evidence by occupant.

    Even if farewell_at is still sitting on the name (a missed clear, a
    late write), a stamp older than the newest claim must not reach the
    sender.
    """
    seat = await _claim(client, S1_KEY, S1_NONCE)
    await _beat(client, seat, S1_NONCE)
    asserted = await _claim(client, S2_KEY, S2_NONCE)
    assert asserted == seat

    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE memories
            SET metadata = jsonb_set(
                    jsonb_set(COALESCE(metadata, '{}'::jsonb),
                              '{farewell_at}',
                              to_jsonb((NOW() - interval '30 seconds')::text),
                              true),
                    '{farewell_nonce}', to_jsonb($2::text), true)
            WHERE scope = 'presence' AND user_id = $1 AND key = $3
            """,
            PROJECT, S1_NONCE, f"presence/{seat}",
        )

    payload = await _send_action(client, seat)
    assert not _exit_warning(payload), payload


@pytest.mark.asyncio
async def test_predecessor_farewell_after_reissue_does_not_libel_successor(
        client):
    """A dying watcher's goodbye is about S1, not whoever holds the name now."""
    seat = await _claim(client, S1_KEY, S1_NONCE)
    await _beat(client, seat, S1_NONCE)
    asserted = await _claim(client, S2_KEY, S2_NONCE)
    assert asserted == seat
    await _farewell(client, seat, S1_NONCE)

    payload = await _send_action(client, seat)
    assert not _exit_warning(payload), payload


@pytest.mark.asyncio
async def test_farewell_merge_keeps_a_concurrent_sessions_write(
        client, db_pool, monkeypatch):
    """F1: farewell must not clobber a heartbeat that lands mid-write.

    presence_farewell still reads metadata to decide the occupant, then
    merges farewell keys in one UPDATE. A sessions change between that
    read and that write has to survive.
    """
    seat = await _claim(client, S1_KEY, S1_NONCE)
    await _beat(client, seat, S1_NONCE)
    key = f"presence/{seat}"
    original = asyncpg.Connection.fetchrow

    async def fetchrow(self, query, *args, **kwargs):
        row = await original(self, query, *args, **kwargs)
        sql = query if isinstance(query, str) else ""
        if (args and str(args[-1]) == key
                and "SELECT" in sql.upper() and "metadata" in sql):
            async with db_pool.acquire() as other:
                await other.execute(
                    """
                    UPDATE memories
                    SET metadata = jsonb_set(
                            COALESCE(metadata, '{}'::jsonb),
                            '{sessions}', $1::jsonb, true)
                    WHERE scope = 'presence' AND user_id = $2 AND key = $3
                    """,
                    json.dumps({"concurrent": {"last_seen": "now"}}),
                    PROJECT, key,
                )
        return row

    monkeypatch.setattr(asyncpg.Connection, "fetchrow", fetchrow)
    await _farewell(client, seat, S1_NONCE)

    async with db_pool.acquire() as conn:
        md = await conn.fetchval(
            "SELECT metadata FROM memories WHERE scope = 'presence' AND key = $1",
            key,
        )
    if isinstance(md, str):
        md = json.loads(md)
    assert md.get("farewell_at"), md
    assert md.get("farewell_nonce") == S1_NONCE, md
    assert "concurrent" in (md.get("sessions") or {}), md


async def _certify(seat):
    await death_certify(
        session_key=S1_KEY, session_nonce=S1_NONCE, seat=seat,
        lane=f"{PROJECT}-claude", project=PROJECT, provider="claude",
        host="hosta", died_at=datetime.now(timezone.utc), cause="stopped",
        graceful=True, certified_by="launcher",
    )


@pytest.mark.parametrize("intent,reply,beat", [
    ("action", False, True),
    ("fyi", True, True),
    ("fyi", False, False),
])
async def test_certified_holder_warning(client, db_pool, intent, reply, beat):
    seat = await _claim(client, S1_KEY, S1_NONCE, f"{PROJECT}-claude-3")
    if beat:
        await _beat(client, seat, S1_NONCE)
    await _certify(seat)
    target = f"{seat}@hosta" if reply else seat
    r = await client.post("/memory/send", json={
        "to": target, "from_": "peer-claude-2", "intent": intent,
        "body": "handoff", "in_reply_to": "inbox/parent" if reply else None,
    })
    assert r.status_code == 200, r.text
    payload = r.json()
    assert await db_pool.fetchval(
        "SELECT user_id FROM memories WHERE scope = 'inbox' AND key = $1",
        payload["id"],
    ) == target
    warnings = payload.get("recipient_warnings") or []
    assert len(warnings) == 1, warnings
    assert len(warnings[0].splitlines()) == 1
    assert f"{target}: holder is gone" in warnings[0]
    assert f"project lane '{PROJECT}'" in warnings[0]


@pytest.mark.parametrize("target", ["live", "successor", "project", "owner", "machine"])
async def test_no_dead_holder_warning(client, monkeypatch, target):
    seat = await _claim(client, S1_KEY, S1_NONCE, f"{PROJECT}-claude-3")
    await _beat(client, seat, S1_NONCE)
    if target != "live":
        await _certify(seat)
    if target == "successor":
        assert await _claim(client, S2_KEY, S2_NONCE, f"{PROJECT}-claude-3") == seat
        await _beat(client, seat, S2_NONCE)
    if target == "owner":
        monkeypatch.setattr(settings, "owner_principal_name", seat)
    to = {"project": PROJECT, "machine": "machine:hosta"}.get(target, seat)
    payload = await _send_action(client, to)
    assert not payload.get("recipient_warnings"), payload


@pytest.mark.asyncio
async def test_list_action_warns_for_certified_seat(client):
    seat = await _claim(client, S1_KEY, S1_NONCE, f"{PROJECT}-claude-3")
    await _beat(client, seat, S1_NONCE)
    await _certify(seat)

    payload = await _send_action(client, [seat, PROJECT])
    warnings = payload.get("recipient_warnings") or []
    assert any(w.startswith(f"{seat}:") and "spawner CERTIFIED the session dead at" in w
               and "(by launcher)" in w for w in warnings), warnings
    assert not any("holder is gone" in w for w in warnings)


@pytest.mark.asyncio
async def test_qualified_action_keeps_exact_address_farewell(client):
    target = f"{PROJECT}-claude-3@hosta"
    await _beat(client, target, S1_NONCE)
    await _farewell(client, target, S1_NONCE)
    payload = await _send_action(client, target)
    assert any(w.startswith(f"{target}:") and "OBSERVED the session exit" in w
               for w in _exit_warning(payload)), payload
