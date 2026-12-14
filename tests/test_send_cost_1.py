"""SEND-COST-1 — the send receipt says what the message cost.

Owner, 2026-09-22: a PM "might be helpful if they understood the cost —
message sent to 7 agents". And the overnight RETC PM sent 89 follow-ups to
workers who had not yet answered the previous one, with nothing telling it so.

Receipt facts, never a block: how many live agents the message wakes, and
whether a seat recipient has acted since the sender's previous message.
"""

import asyncio

import pytest

PFX = "sc1test"
LANE = f"{PFX}-codex"


async def _clean(db_pool):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope IN ('inbox','presence')"
            " AND (user_id LIKE $1 OR key LIKE $2)",
            f"{PFX}%", f"presence/{PFX}%",
        )


async def _beat(client, seat, activity=True):
    r = await client.post("/memory/presence", json={
        "identity": seat, "project": PFX, "state": "running",
        "provider": "codex", "session_nonce": f"n-{seat}", "activity": activity,
    })
    assert r.status_code == 200, r.text


async def _send(client, to, intent="action", sender=f"{PFX}-codex-2@hosta"):
    r = await client.post("/memory/send", json={
        "to": to, "subject": "s", "body": "b", "from_": sender, "intent": intent,
    })
    assert r.status_code == 200, r.text
    return r.json().get("cost_warnings") or []


@pytest.mark.asyncio
async def test_a_lane_send_says_how_many_agents_it_woke(client, db_pool):
    await _clean(db_pool)
    for n in (2, 3, 4, 5):
        await _beat(client, f"{PFX}-codex-{n}")
    cost = await _send(client, LANE)
    # the sender (codex-2) is not counted
    assert any(c.startswith("Woke 3 agents") for c in cost), cost
    await _clean(db_pool)


@pytest.mark.asyncio
async def test_fyi_wakes_nobody_and_says_so(client, db_pool):
    await _clean(db_pool)
    await _beat(client, f"{PFX}-codex-3")
    cost = await _send(client, f"{PFX}-codex-3", intent="fyi")
    assert cost == ["Woke 0 agents (fyi) — delivered for their next turn."]
    await _clean(db_pool)


@pytest.mark.asyncio
async def test_a_followup_before_the_reader_acted_is_flagged(client, db_pool):
    await _clean(db_pool)
    worker = f"{PFX}-codex-3"
    await _beat(client, worker)
    await asyncio.sleep(0.05)
    first = await _send(client, worker)
    assert not any("has not acted" in c for c in first), first
    second = await _send(client, worker)
    assert any(f"{worker} has not acted since your previous message" in c
               for c in second), second
    # A keep-alive timer beat is not the agent acting.
    await _beat(client, worker, activity=False)
    third = await _send(client, worker)
    assert any("has not acted" in c for c in third), third
    # The worker actually does something → the flag clears.
    await asyncio.sleep(0.05)
    await _beat(client, worker)
    fourth = await _send(client, worker)
    assert not any("has not acted" in c for c in fourth), fourth
    await _clean(db_pool)


@pytest.mark.asyncio
async def test_a_room_post_does_not_claim_to_have_woken_nobody(client, db_pool, monkeypatch):
    """A room post goes to the owner; the relay wakes members by @-name,
    invisible to the store. "Woke 0 agents" there was false (peer audit)."""
    from server.config import settings
    monkeypatch.setattr(settings, "owner_principal_name", f"{PFX}owner")
    await _clean(db_pool)
    r = await client.post("/memory/send", json={
        "to": f"{PFX}owner", "subject": "s", "body": "@x hi",
        "from_": f"{PFX}-codex-2@hosta", "thread_id": "huddle/abc",
    })
    assert r.status_code == 200, r.text
    cost = r.json().get("cost_warnings") or []
    assert cost and cost[0].startswith("Room post"), cost
    assert not any(c.startswith("Woke") for c in cost), cost
    await _clean(db_pool)


@pytest.mark.asyncio
@pytest.mark.parametrize(("to", "expected"), [
    (f"{LANE}-3", f"Woke 1 agent: {LANE}-3."),
    (PFX, f"Woke 2 agents: {LANE}-3, {LANE}-4."),
    ([f"{LANE}-4", f"{LANE}-3"], f"Woke 2 agents: {LANE}-3, {LANE}-4."),
])
async def test_ordinary_receipt(client, db_pool, to, expected):
    await _clean(db_pool)
    for n in (3, 4):
        await _beat(client, f"{LANE}-{n}")
    assert await _send(client, to) == [expected]
    await _clean(db_pool)


@pytest.mark.asyncio
async def test_channel_receipt(db_pool):
    from server.services.memory_service import send_cost_facts

    # The router refuses retired channels before receipt generation.
    assert await send_cost_facts([f"#{PFX}"], None, "action", []) == ["Woke 0 agents."]


@pytest.fixture
async def admin_watches(client, db_pool):
    from server.services.watch_claim import WATCH_EXPIRY_SECONDS, mint_nonce, watch_claim

    async def clean():
        await _clean(db_pool)
        await db_pool.execute(
            "DELETE FROM memories WHERE (scope='watch' AND key LIKE 'watch/admin@sc1test%')"
            " OR (scope='inbox' AND metadata->>'from'=$1)",
            f"{LANE}-2@hosta",
        )

    await clean()
    try:
        await _beat(client, "admin", activity=False)
        for host in ("sc1testa", "sc1testb"):
            result = await watch_claim("admin", mint_nonce(), "bridge", "/m",
                                       ["admin", f"admin@{host}"])
            assert result["verdict"] == "granted"
        await db_pool.execute(
            """UPDATE memories SET metadata = jsonb_set(metadata, '{last_beat}',
                   to_jsonb(now() - make_interval(secs => $1)))
               WHERE scope='watch' AND key='watch/admin@sc1testb'""",
            WATCH_EXPIRY_SECONDS + 1,
        )
        yield
    finally:
        await clean()


@pytest.mark.asyncio
@pytest.mark.parametrize(("to", "expected"), [
    ("admin@sc1testa", ["Woke 1 agent: admin@sc1testa."]),
    ("admin@sc1testc", ["Woke 0 agents.", "admin@sc1testc queued — no live watcher."]),
    (["admin@sc1testb", "admin@sc1testa"], [
        "Woke 1 agent: admin@sc1testa.", "admin@sc1testb queued — no live watcher.",
    ]),
])
async def test_shared_role_receipt(client, admin_watches, to, expected):
    assert await _send(client, to) == expected
