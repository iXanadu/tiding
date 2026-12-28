"""Seat registry (SEAT-3): sessions CLAIM addresses, they don't compute them.

The invariant under test is the one docs/messaging.md always asserted but
nothing enforced: two agents never share an identity. Before this, three Claude
sessions in one folder all computed the seat "<project>-claude" and silently
shared ack-state, unable to wake each other.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from server.services.inbox_authz import Decision
from server.services.memory_service import INBOX_NAMESPACE
from server.services.session_registry import (
    SEAT_GRACE_SECONDS,
    SEAT_LIVE_SECONDS,
    seat_claim,
)

PROJ = "seattest"


async def _clear(db_pool, project=PROJ):
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope = 'seat' AND project = $1", project
        )
        await conn.execute(
            "DELETE FROM memories WHERE scope = 'presence' AND user_id = $1",
            project,
        )
        await conn.execute(
            "DELETE FROM memories WHERE scope = 'inbox' AND user_id LIKE $1",
            f"{project}%",
        )


async def _age_seat(db_pool, seat, seconds, project=PROJ):
    """Backdate a seat's heartbeat so liveness/grace windows can be exercised."""
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE memories SET last_used_at = NOW() - ($1 || ' seconds')::interval
            WHERE scope = 'seat' AND project = $2 AND key = $3
            """,
            str(seconds), project, f"seat/{seat}",
        )


def _claim(client, key, **kw):
    body = {"session_key": key, "project": PROJ, "provider": "claude"}
    body.update(kw)
    return client.post("/session/claim", json=body)


@pytest.mark.asyncio
async def test_three_same_provider_sessions_get_three_addresses(client, db_pool):
    """Rob's case: orchestrator + tester + implementer, all Claude, one folder.

    Every one of them asks for the SAME preferred seat, exactly as a launcher
    computing "<project>-<provider>" would. They must not collide.
    """
    await _clear(db_pool)
    seats = []
    for key in ("orchestrator", "tester", "implementer"):
        r = await _claim(client, key, preferred_seat=f"{PROJ}-claude")
        assert r.status_code == 200
        seats.append(r.json()["seat"])

    assert seats == [f"{PROJ}-claude", f"{PROJ}-claude-2", f"{PROJ}-claude-3"]
    assert len(set(seats)) == 3
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_concurrent_claims_never_collide(client, db_pool):
    """Concurrent callers get distinct seats from the same candidate list.

    Report and enforce coordinate the mail check and write per candidate.
    The unique index handles concurrent inserts in off mode.
    """
    await _clear(db_pool)
    results = await asyncio.gather(
        *(_claim(client, f"racer-{i}") for i in range(10))
    )
    seats = [r.json()["seat"] for r in results]
    assert len(set(seats)) == 10, f"duplicate seat handed out: {seats}"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_reclaim_is_idempotent_so_a_restart_keeps_its_address(client, db_pool):
    """A bridge restart must not burn an ordinal or move a live session."""
    await _clear(db_pool)
    first = (await _claim(client, "steady")).json()
    again = (await _claim(client, "steady")).json()
    assert again["seat"] == first["seat"]
    assert again["is_new"] is False
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_respawn_takes_its_address_back_from_a_live_looking_holder(
    client, db_pool
):
    """NEWEST-WINS (SEAT-9, 2026-07-26). A DELIBERATE POLICY REVERSAL.

    This test previously asserted the opposite: a new nonce on a live-looking
    holder was separated onto its own ordinal and warned about, on the grounds
    that two processes sharing one key is the collision seats exist to prevent.

    That guard could not tell a rival session from a RESTART, because seconds
    after a process dies its seat row, presence row and watcher all still read
    fresh. So it fired on every respawn — the common case — and a launcher
    that injected a stable key and an explicit identity still got an address
    neither it nor its own watcher expected. On 2026-07-26 that sent a huddle
    invitation to two dead mailboxes: delivered, waking nobody.

    The class it defended against no longer arises: session_key derives from
    the tmux slot (or ppid + parent start time), and two LIVE workers cannot
    share a slot. The one case that does produce overlap — a launcher killing
    and relaunching with no wait — is a predecessor mid-teardown, which the
    one-way door below handles.
    """
    await _clear(db_pool)
    a = (await _claim(client, "shared-key", session_nonce="nonceA")).json()
    b = (await _claim(client, "shared-key", session_nonce="nonceB")).json()
    assert b["seat"] == a["seat"], "a respawn must get its own address back"
    assert b["is_new"] is False
    assert not b["warning"], "an ordinary respawn is not an alarm"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_displaced_process_can_never_reclaim_its_seat(client, db_pool):
    """THE ONE-WAY DOOR — what makes newest-wins safe instead of a race.

    Projalpha's grok path kills a tmux session and starts its replacement
    with ZERO wait, so the predecessor may still be exiting while the
    successor claims. Under naive newest-wins the dying process's final
    heartbeat would take the address back off the successor that had just
    been given it — a failure that strikes at random, which is worse than the
    predictable one it replaces.

    So displacement is permanent: the seat remembers who it was taken from.
    """
    await _clear(db_pool)
    old = (await _claim(client, "handover", session_nonce="dying")).json()
    new = (await _claim(client, "handover", session_nonce="successor")).json()
    assert new["seat"] == old["seat"]

    # The predecessor's last gasp, arriving after it already lost the seat.
    ghost = (await _claim(client, "handover", session_nonce="dying")).json()
    assert ghost["seat"] != old["seat"], (
        "a dying predecessor took the address back from its own successor"
    )
    assert ghost["warning"] and "displaced" in ghost["warning"]

    # And the successor still holds it, repeatedly.
    for _ in range(3):
        still = (await _claim(client, "handover", session_nonce="successor")).json()
        assert still["seat"] == old["seat"]
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_the_door_survives_several_restarts(client, db_pool):
    """The bound on remembered nonces must not let an old ghost back in.

    A long-lived seat accumulates displaced nonces across restarts. Within the
    bound, every one of them stays locked out — checked at the far end of a
    chain rather than only for the most recent predecessor.
    """
    await _clear(db_pool)
    first = (await _claim(client, "chain", session_nonce="gen0")).json()
    for gen in range(1, 5):
        nxt = (await _claim(client, "chain", session_nonce=f"gen{gen}")).json()
        assert nxt["seat"] == first["seat"]

    for gen in range(0, 4):
        ghost = (await _claim(client, "chain", session_nonce=f"gen{gen}")).json()
        assert ghost["seat"] != first["seat"], f"gen{gen} reclaimed the seat"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_same_key_new_nonce_after_death_is_a_restart_not_a_collision(
    client, db_pool
):
    """The mirror of the test above: once the holder is no longer live, the
    same key with a new process nonce is a genuine restart and keeps its seat.
    Distinguishing them by holder liveness is what lets R3 hold without
    reopening the duplicate-key hole."""
    await _clear(db_pool)
    a = (await _claim(client, "restarter", session_nonce="old")).json()
    await _age_seat(db_pool, a["seat"], SEAT_LIVE_SECONDS + 60)
    b = (await _claim(client, "restarter", session_nonce="new")).json()
    assert b["seat"] == a["seat"]
    assert not b["warning"]
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_admin_is_never_allocated_apart(client, db_pool):
    """Deliberate role-sharing is a feature. Maintenance sessions across boxes
    wear one 'admin' identity on purpose; the registry must not 'fix' it."""
    r1 = await client.post("/session/claim", json={
        "session_key": "adm-1", "project": "admin", "provider": "claude",
        "preferred_seat": "admin",
    })
    r2 = await client.post("/session/claim", json={
        "session_key": "adm-2", "project": "admin", "provider": "claude",
        "preferred_seat": "admin",
    })
    assert r1.json()["seat"] == "admin"
    assert r2.json()["seat"] == "admin"


@pytest.mark.asyncio
async def test_abandoned_seat_is_reclaimed_lowest_first(client, db_pool):
    """Past the grace window a seat returns to the pool, and allocation is
    low-water-mark so numbering stays tight instead of drifting upward."""
    await _clear(db_pool)
    a = (await _claim(client, "ghost")).json()
    await _age_seat(db_pool, a["seat"], SEAT_GRACE_SECONDS + 60)
    b = (await _claim(client, "successor", host="otherbox")).json()
    assert b["seat"] == a["seat"]
    assert b["reclaimed_from"] == "ghost"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_never_reclaim_a_seat_holding_undelivered_mail(client, db_pool):
    """R8 outranks R7: mail in flight for a dead session is preserved for its
    successor, never handed to a stranger who drew the same ordinal.

    Untidy numbering is a cosmetic cost; delivering someone else's mail is a
    correctness failure.
    """
    await _clear(db_pool)
    a = (await _claim(client, "ghost-with-mail")).json()
    seat = a["seat"]
    send = await client.post("/memory/send", json={
        "to": seat, "subject": "unread", "body": "for the dead session",
    })
    assert send.status_code == 200
    await _age_seat(db_pool, seat, SEAT_GRACE_SECONDS + 600)

    b = (await _claim(client, "successor-2", host="otherbox")).json()
    assert b["seat"] != seat, "reclaimed a seat that still held undelivered mail"
    await _clear(db_pool)



@pytest.mark.asyncio
async def test_stale_release_with_nonce_cannot_free_successor_seat(
    client, db_pool
):
    """SEAT-RELEASE-FENCE-1: delayed Stop from a displaced process must no-op.

    Claim protects with SEAT-9 newest-wins + superseded_nonces. Release used
    to DELETE by session_key alone, so a predecessor Stop arriving after the
    successor reclaimed the same key could wipe the live row and stamp
    presence.released_at. The fence: when session_nonce is supplied, delete
    only if it matches the row's current nonce.
    """
    await _clear(db_pool)
    a = (await _claim(client, "fence-key", session_nonce="process-A")).json()
    seat = a["seat"]
    b = (await _claim(client, "fence-key", session_nonce="process-B")).json()
    assert b["seat"] == seat

    # Heartbeat presence as the successor so we can prove a rejected stale
    # release does not stamp released_at on it.
    pres = await client.post("/memory/presence", json={
        "identity": seat, "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "process-B",
    })
    assert pres.status_code == 200

    stale = await client.post("/session/release", json={
        "session_key": "fence-key",
        "project": PROJ,
        "session_nonce": "process-A",
        "evidence": "performed",
    })
    assert stale.status_code == 200
    assert stale.json()["released"] is None, (
        "stale predecessor Stop freed the successor's seat"
    )

    async with db_pool.acquire() as conn:
        after = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE scope = 'seat' AND project = $1 AND key = $2
            """,
            PROJ, f"seat/{seat}",
        )
        after_pres = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE scope = 'presence' AND user_id = $1 AND key = $2
            """,
            PROJ, f"presence/{seat}",
        )
    assert after is not None, "successor seat row was deleted by stale release"
    seat_md = after["metadata"]
    if isinstance(seat_md, str):
        seat_md = json.loads(seat_md)
    pres_md = after_pres["metadata"] if after_pres else {}
    if isinstance(pres_md, str):
        pres_md = json.loads(pres_md)
    assert seat_md.get("session_nonce") == "process-B"
    assert after_pres is not None
    assert "released_at" not in (pres_md or {}), (
        "stale release stamped presence.released_at on the successor"
    )

    # Successor can still release itself with ITS nonce.
    own = await client.post("/session/release", json={
        "session_key": "fence-key",
        "project": PROJ,
        "session_nonce": "process-B",
        "evidence": "performed",
    })
    assert own.status_code == 200
    assert own.json()["released"] == seat
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_release_without_nonce_keeps_legacy_key_only_behavior(
    client, db_pool
):
    """WIRE-1: omitting session_nonce must still free by key (unmigrated callers)."""
    await _clear(db_pool)
    a = (await _claim(client, "legacy-rel", session_nonce="n1")).json()
    # Successor takes the seat under a new nonce — legacy Stop still wins
    # until callers migrate. That is deliberate compatibility, not a bug.
    b = (await _claim(client, "legacy-rel", session_nonce="n2")).json()
    assert b["seat"] == a["seat"]
    rel = await client.post("/session/release", json={
        "session_key": "legacy-rel", "project": PROJ, "evidence": "performed",
    })
    assert rel.json()["released"] == a["seat"]
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_presence_stamp_skips_when_successor_already_holds_seat(
    client, db_pool
):
    """SEAT-RELEASE-FENCE-1: DELETE→stamp gap must not poison a successor.

    A successful matching DELETE can still race: successor claims+heartbeats
    before the releaser's presence UPDATE. Stamp must no-op when the seat
    row is already back.
    """
    from server.services.session_registry import _stamp_presence_released

    await _clear(db_pool)
    a = (await _claim(client, "stamp-race", session_nonce="process-A")).json()
    seat = a["seat"]
    assert (await client.post("/memory/presence", json={
        "identity": seat, "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "process-A",
    })).status_code == 200

    # Simulate the gap after A's DELETE succeeded.
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope = 'seat' AND project = $1 AND key = $2",
            PROJ, f"seat/{seat}",
        )
        # Age the corpse presence so allocation does not park the name as
        # live-no-row — we need the successor on the SAME address string.
        await conn.execute(
            """
            UPDATE memories SET last_used_at = NOW() - ($1 || ' seconds')::interval
            WHERE scope = 'presence' AND user_id = $2 AND key = $3
            """,
            str(SEAT_LIVE_SECONDS + 60), PROJ, f"presence/{seat}",
        )

    b = (await _claim(client, "stamp-race", session_nonce="process-B")).json()
    assert b["seat"] == seat
    assert (await client.post("/memory/presence", json={
        "identity": seat, "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "process-B",
    })).status_code == 200

    async with db_pool.acquire() as conn:
        await _stamp_presence_released(conn, seat, PROJ)
        after_pres = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE scope = 'presence' AND user_id = $1 AND key = $2
            """,
            PROJ, f"presence/{seat}",
        )
    pres_md = after_pres["metadata"]
    if isinstance(pres_md, str):
        pres_md = json.loads(pres_md)
    assert "released_at" not in (pres_md or {}), (
        "presence stamp landed on a successor that already held the seat"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_fenced_release_does_not_stamp_foreign_presence(
    client, db_pool
):
    """B published presence on A's address before claiming — stamp must skip.

    NOT EXISTS seat alone is not enough: after A deletes, the name is free,
    but presence may already be B's. Presence stores nonces under
    metadata.sessions (not a top-level session_nonce).
    """
    await _clear(db_pool)
    a = (await _claim(client, "foreign-pres", session_nonce="process-A")).json()
    seat = a["seat"]
    # B heartbeats the address while A still holds the seat.
    assert (await client.post("/memory/presence", json={
        "identity": seat, "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "process-B",
    })).status_code == 200

    rel = await client.post("/session/release", json={
        "session_key": "foreign-pres",
        "project": PROJ,
        "session_nonce": "process-A",
        "evidence": "performed",
    })
    assert rel.status_code == 200
    assert rel.json()["released"] == seat

    async with db_pool.acquire() as conn:
        after_pres = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE scope = 'presence' AND user_id = $1 AND key = $2
            """,
            PROJ, f"presence/{seat}",
        )
        seat_gone = await conn.fetchrow(
            """
            SELECT 1 FROM memories
            WHERE scope = 'seat' AND project = $1 AND key = $2
            """,
            PROJ, f"seat/{seat}",
        )
    assert seat_gone is None
    pres_md = after_pres["metadata"]
    if isinstance(pres_md, str):
        pres_md = json.loads(pres_md)
    assert "released_at" not in (pres_md or {}), (
        "A's release stamped released_at onto B's presence"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_fenced_release_skips_stamp_on_nonce_less_presence(
    client, db_pool
):
    """Empty sessions + no top-level nonce is NOT attributable — skip stamp."""
    from server.services.session_registry import (
        SEAT_NAMESPACE,
        SEAT_SCOPE,
        SEAT_USER_ID,
        _stamp_presence_released,
    )
    from server.services.memory_service import PRESENCE_SCOPE

    await _clear(db_pool)
    a = (await _claim(client, "anon-pres", session_nonce="process-A")).json()
    seat = a["seat"]
    # Seed anonymous presence (no sessions map, no top-level nonce).
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id,
                                  project, tags, tags_search, metadata)
            VALUES ($1, $2, 'present', $3, $4, $5, '', '',
                    jsonb_build_object('kind', 'presence'))
            ON CONFLICT (namespace, key, scope, user_id, project) DO UPDATE
              SET metadata = EXCLUDED.metadata, last_used_at = NOW()
            """,
            SEAT_NAMESPACE, f"presence/{seat}", PRESENCE_SCOPE, PROJ, PROJ,
        )
        await conn.execute(
            "DELETE FROM memories WHERE scope = $1 AND project = $2 AND key = $3",
            SEAT_SCOPE, PROJ, f"seat/{seat}",
        )
        await _stamp_presence_released(
            conn, seat, PROJ, session_nonce="process-A",
        )
        after = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE scope = $1 AND user_id = $2 AND key = $3
            """,
            PRESENCE_SCOPE, PROJ, f"presence/{seat}",
        )
    md = after["metadata"]
    if isinstance(md, str):
        md = json.loads(md)
    assert "released_at" not in (md or {}), (
        "fenced stamp accepted completely nonce-less presence"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_fenced_stamp_rejects_sessions_a_with_toplevel_b(
    client, db_pool
):
    """sessions={A} plus top-level B is a contradiction — must not stamp."""
    from server.services.session_registry import (
        SEAT_NAMESPACE,
        SEAT_SCOPE,
        SEAT_USER_ID,
        _stamp_presence_released,
    )
    from server.services.memory_service import PRESENCE_SCOPE

    await _clear(db_pool)
    a = (await _claim(client, "mixed-pres", session_nonce="process-A")).json()
    seat = a["seat"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id,
                                  project, tags, tags_search, metadata)
            VALUES ($1, $2, 'present', $3, $4, $5, '', '',
                    jsonb_build_object(
                        'kind', 'presence',
                        'session_nonce', 'process-B',
                        'sessions', jsonb_build_object('process-A',
                            jsonb_build_object('state', 'running'))))
            ON CONFLICT (namespace, key, scope, user_id, project) DO UPDATE
              SET metadata = EXCLUDED.metadata, last_used_at = NOW()
            """,
            SEAT_NAMESPACE, f"presence/{seat}", PRESENCE_SCOPE, PROJ, PROJ,
        )
        await conn.execute(
            "DELETE FROM memories WHERE scope = $1 AND project = $2 AND key = $3",
            SEAT_SCOPE, PROJ, f"seat/{seat}",
        )
        await _stamp_presence_released(
            conn, seat, PROJ, session_nonce="process-A",
        )
        after = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE scope = $1 AND user_id = $2 AND key = $3
            """,
            PRESENCE_SCOPE, PROJ, f"presence/{seat}",
        )
    md = after["metadata"]
    if isinstance(md, str):
        md = json.loads(md)
    assert "released_at" not in (md or {}), (
        "stamped despite top-level session_nonce contradicting caller"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_fenced_release_stamps_when_presence_names_caller(
    client, db_pool
):
    """Positive membership still stamps — empty-reject must not block the owner."""
    await _clear(db_pool)
    a = (await _claim(client, "own-pres", session_nonce="process-A")).json()
    seat = a["seat"]
    assert (await client.post("/memory/presence", json={
        "identity": seat, "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "process-A",
    })).status_code == 200
    rel = await client.post("/session/release", json={
        "session_key": "own-pres", "project": PROJ,
        "session_nonce": "process-A", "evidence": "performed",
    })
    assert rel.json()["released"] == seat
    async with db_pool.acquire() as conn:
        after = await conn.fetchrow(
            """
            SELECT metadata FROM memories
            WHERE scope = 'presence' AND user_id = $1 AND key = $2
            """,
            PROJ, f"presence/{seat}",
        )
    md = after["metadata"]
    if isinstance(md, str):
        md = json.loads(md)
    assert "released_at" in (md or {}), (
        "fenced release failed to stamp presence that named the caller"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_release_frees_the_ordinal_immediately(client, db_pool):
    """The clean path — better than waiting out the grace period."""
    await _clear(db_pool)
    a = (await _claim(client, "tidy")).json()
    rel = await client.post("/session/release", json={
        "session_key": "tidy", "project": PROJ,
    })
    assert rel.json()["released"] == a["seat"]
    b = (await _claim(client, "newcomer")).json()
    assert b["seat"] == a["seat"]  # lowest free ordinal, reused at once
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_released_name_holding_mail_is_not_handed_to_the_next_session(
    client, db_pool
):
    """R8 on the FREE path, which nothing guarded until 2026-08-13.

    The takeover guard only runs when a seat ROW still exists, and
    ``seat_release`` DELETEs the row without consulting the inbox — so the
    clean-shutdown path a launcher drives on every despawn freed a name and let
    the next claimant INSERT into it and read a stranger's mail. Inbox rows key
    on the ADDRESS STRING, not on the seat row, so dropping the row moved
    nothing.
    """
    await _clear(db_pool)
    a = (await _claim(client, "departing")).json()
    seat = a["seat"]
    send = await client.post("/memory/send", json={
        "to": seat, "subject": "for the departing session", "body": "private",
    })
    assert send.status_code == 200

    rel = await client.post("/session/release", json={
        "session_key": "departing", "project": PROJ,
    })
    assert rel.json()["released"] == seat  # the name IS freed, as designed

    b = (await _claim(client, "stranger", host="otherbox")).json()
    assert b["seat"] != seat, (
        "a stranger was granted a released name that still held mail — "
        "they would read it, because acks and listing key on the address"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_mail_the_previous_holder_already_read_still_parks_the_name(
    client, db_pool
):
    """The guard must match what a NEWCOMER sees, not what the old holder saw.

    ACKS ARE PER-READER: ``inbox_list`` hides a message only from readers in its
    own ``read_by``. So a message the previous holder read and acked stays
    ``open`` and is fully visible to whoever is allocated that name next. The
    original predicate asked for ``read_by = []`` and reported such an address
    CLEAR — answering a question nobody was asking.
    """
    await _clear(db_pool)
    a = (await _claim(client, "reader")).json()
    seat = a["seat"]
    send = await client.post("/memory/send", json={
        "to": seat, "subject": "read then abandoned", "body": "still private",
    })
    msg_id = send.json()["id"]
    # The holder reads it — and then the session dies.
    ack = await client.post(f"/memory/inbox/{msg_id}/ack",
                            json={"reader_identity": seat})
    assert ack.status_code == 200
    await client.post("/session/release", json={
        "session_key": "reader", "project": PROJ,
    })

    b = (await _claim(client, "stranger-2", host="otherbox")).json()
    assert b["seat"] != seat, (
        "granted a name whose mail was merely ACKED by the dead holder — "
        "per-reader acks mean the newcomer still sees every one of those rows"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_parking_a_distinctive_preferred_name_is_loud(client, db_pool):
    """GRANT-1(a): exiling a session from its own name must not be silent.

    The field chain, twice live (2026-08-16 "two Beast Chats", 2026-08-17
    "AB vs AB-App"): a launcher injects a distinctive preferred seat, the name
    is parked, and the claim fell to a project-lane ordinal with warning:null.
    The grant must NAME the parked address, the reason, and what was granted.

    Since SEAT-DEAD-HOLDER-1 a launch-declared name whose holder is provably
    gone is no longer parked (next test), so this one parks on a holder that
    is NOT provably gone: idle past the live window, inside grace, no cert.
    """
    await _clear(db_pool)
    name = f"{PROJ}-app-claude"
    a = (await _claim(client, "app-session-1", preferred_seat=name)).json()
    assert a["seat"] == name and a["warning"] is None
    send = await client.post("/memory/send", json={
        "to": name, "subject": "work order", "body": "parked with the name",
    })
    assert send.status_code == 200
    async with db_pool.acquire() as conn:
        await conn.execute(
            "UPDATE memories SET last_used_at = NOW() - INTERVAL '1 hour' "
            "WHERE scope = 'seat' AND key = $1", f"seat/{name}")

    b = (await _claim(client, "app-session-2", preferred_seat=name)).json()
    assert b["seat"] != name  # the holder may still be alive: parking holds
    warning = b["warning"] or ""
    assert "preferred_seat_parked" in warning
    assert name in warning          # names the parked address
    assert b["seat"] in warning     # names what was granted instead
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_launch_declared_successor_inherits_a_gone_holders_name_and_mail(
    client, db_pool
):
    """SEAT-DEAD-HOLDER-1: the launcher restarting a chair is not a stranger.

    Measured 2026-10-05: the declared seat's holder was gone, its open mail
    parked the name, and the restart was exiled to an ordinal while three
    owner requests addressed to the declared name sat unread ~7h. When the
    launch names the seat and nothing holds it, grant it — mail included —
    and say so on the warning channel.
    """
    await _clear(db_pool)
    name = f"{PROJ}-app-claude"
    a = (await _claim(client, "app-session-1", preferred_seat=name)).json()
    assert a["seat"] == name
    send = await client.post("/memory/send", json={
        "to": name, "subject": "work order", "body": "for the chair",
    })
    assert send.status_code == 200
    await client.post("/session/release", json={
        "session_key": "app-session-1", "project": PROJ,
    })

    b = (await _claim(client, "app-session-2", preferred_seat=name)).json()
    assert b["seat"] == name
    assert "inherited_parked_mail" in (b["warning"] or "")
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_runtime_pick_does_not_inherit_parked_mail(client, db_pool):
    """The exemption is for LAUNCH declarations only. A mid-session
    memory_take_seat of someone else's parked name keeps R8."""
    await _clear(db_pool)
    name = f"{PROJ}-app-claude"
    await _claim(client, "app-session-1", preferred_seat=name)
    await client.post("/memory/send", json={
        "to": name, "subject": "work order", "body": "not yours",
    })
    await client.post("/session/release", json={
        "session_key": "app-session-1", "project": PROJ,
    })
    b = (await _claim(client, "picker", preferred_seat=name,
                      runtime_seat=True)).json()
    assert b["seat"] != name
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_base_name_preference_falling_to_ordinal_stays_quiet(
    client, db_pool
):
    """The base name is a convention, not an identity — no wolf-crying.

    Every launcher computes ``<project>-<provider>`` for every session, so a
    second session preferring the base and landing on ``-2`` is ordinary
    allocation (a colleague holds the base), not an exile. Warning on each
    such claim would bury the GRANT-1 signal under noise.
    """
    await _clear(db_pool)
    base = f"{PROJ}-claude"
    a = (await _claim(client, "first", preferred_seat=base)).json()
    assert a["seat"] == base
    b = (await _claim(client, "second", preferred_seat=base)).json()
    assert b["seat"] == f"{base}-2"
    assert b["warning"] is None
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_resolved_mail_does_not_park_a_name_forever(client, db_pool):
    """The guard protects what a newcomer would SEE, so it must let go too.

    Resolved mail has drained from the default view for every reader, so it
    cannot leak to the next holder — parking the name on it would be R8
    outranking R7 for no gain, and names would silently accrete.
    """
    await _clear(db_pool)
    a = (await _claim(client, "closer")).json()
    seat = a["seat"]
    send = await client.post("/memory/send", json={
        "to": seat, "subject": "loop closed", "body": "done",
    })
    msg_id = send.json()["id"]
    res = await client.post(f"/memory/inbox/{msg_id}/resolve",
                            json={"reader_identity": seat})
    assert res.status_code == 200
    await client.post("/session/release", json={
        "session_key": "closer", "project": PROJ,
    })

    b = (await _claim(client, "newcomer-3", host="otherbox")).json()
    assert b["seat"] == seat, (
        "resolved mail is invisible to a newcomer, so it must not park the name"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_no_role_alias_endpoint(client, db_pool):
    """A role is NOT an address (Rob, 2026-07-24). It is not unique or
    provider-stable — "engram-tester" for grok and for claude would collide,
    the exact bug seats kill. Roles are assigned in the huddle to whichever
    seats the owner picked; the addressing layer never carries them. The
    endpoint that briefly bound "<project>-<role>" as an address is gone."""
    r = await client.post("/session/alias", json={
        "session_key": "lead", "project": PROJ, "alias": "orchestrator",
    })
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_seat_rows_are_not_writable_through_the_generic_memory_path(client):
    """Registry rows have their own lifecycle. If /memory/set could reach them a
    writer could hand itself an address the registry believes someone else
    holds — the collision, laundered through the memory API."""
    r = await client.post("/memory/set", json={
        "namespace": "fleet", "key": "seat/hijack", "value": "mine",
        "scope": "seat", "user_id": "global",
    })
    assert r.status_code == 400
    assert "own endpoints" in r.json()["detail"]


@pytest.mark.asyncio
async def test_seats_endpoint_exports_the_number_not_a_threshold(client, db_pool):
    """The registry answers addressing questions, not liveness ones.

    Both `is_live` and `reclaimable` were removed 2026-08-01. Each was a
    threshold applied to `age_seconds` and nothing else, so exporting them sent
    the same bit twice — once as a fact, once as a verdict. The verdict half is
    what invited consumers to adopt our threshold as their policy.
    """
    await _clear(db_pool)
    a = (await _claim(client, "visible")).json()
    r = await client.post("/session/seats", json={"project": PROJ})
    entry = [s for s in r.json()["seats"] if s["seat"] == a["seat"]][0]
    assert "is_live" not in entry, "the registry is back to rendering verdicts"
    assert "reclaimable" not in entry, "our threshold is a consumer's policy again"
    assert entry["age_seconds"] is not None  # the fact a caller judges from
    assert entry["session_key"] == "visible"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_launcher_can_read_back_the_granted_seat(client, db_pool):
    """A launcher never calls /session/claim — the bridge inside the session
    does — so the granted seat must be readable by the one join a launcher
    owns: the session key it generated.

    Without this a launcher reconstructs the seat locally and misses SILENTLY
    whenever an ordinal was granted (Projalpha's provider-badge map keys on
    exactly such a reconstruction, and an unbadged row reads as a broken
    client). Requested by projalpha 2026-07-24, inside the deploy window.
    """
    await _clear(db_pool)
    # Two sessions want the same preferred seat; the second is granted -2.
    await _claim(client, "launcher-key-a", preferred_seat=f"{PROJ}-claude")
    second = (await _claim(
        client, "launcher-key-b", preferred_seat=f"{PROJ}-claude"
    )).json()
    assert second["seat"] == f"{PROJ}-claude-2"

    r = await client.post("/session/seats", json={"session_key": "launcher-key-b"})
    entries = r.json()["seats"]
    assert len(entries) == 1, "session_key must be a direct lookup, not a scan"
    assert entries[0]["seat"] == f"{PROJ}-claude-2"
    assert entries[0]["session_key"] == "launcher-key-b"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_readback_carries_provider_so_a_launcher_need_not_infer_it(
    client, db_pool
):
    """The readback is what lets a badge map key on the granted seat AND read
    the provider as a field, instead of parsing either off the address string —
    a "-2" tail is an ordinal, a "-grok" tail is a provider, and nothing in the
    string reliably tells them apart."""
    await _clear(db_pool)
    await _claim(client, "badged", provider="grok")
    r = await client.post("/session/seats", json={"session_key": "badged"})
    entry = r.json()["seats"][0]
    assert entry["provider"] == "grok"
    assert entry["seat"].startswith(f"{PROJ}-grok")
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_heartbeat_refreshes_the_seat_so_a_live_session_stays_live(
    client, db_pool
):
    """SEAT-8: the presence heartbeat must keep the seat row fresh.

    The seat and the presence row are two clocks on one session. The seat's
    was written once at claim time and never refreshed, so they disagreed in
    production: the roster reported a session fresh at 374s while its seat
    read past the backstop — at which point a newcomer could be granted an
    address a running session still held.

    2026-08-01: no signal is REQUIRED to hold an address (an address must
    outlive its owner being awake), but a heartbeat still pushes the backstop
    out, which is what this pins. The assertion moved from the removed
    `reclaimable` flag to the number consumers now judge from.
    """
    await _clear(db_pool)
    a = (await _claim(client, "beating")).json()
    # Age the seat past the backstop, as a long-quiet session's would.
    await _age_seat(db_pool, a["seat"], SEAT_GRACE_SECONDS + 600)

    listed = (await client.post("/session/seats",
                                json={"session_key": "beating"})).json()["seats"][0]
    assert listed["age_seconds"] >= SEAT_GRACE_SECONDS  # past the backstop

    # One heartbeat at that identity — exactly what a live session sends.
    beat = await client.post("/memory/presence", json={
        "identity": a["seat"], "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "n1",
    })
    assert beat.status_code == 200

    after = (await client.post("/session/seats",
                               json={"session_key": "beating"})).json()["seats"][0]
    assert after["age_seconds"] < SEAT_GRACE_SECONDS, (
        "a heartbeat must refresh the seat row — a session that is still "
        "speaking must never have its address reissued"
    )
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM memories WHERE scope='presence' AND user_id=$1", PROJ)
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_fresh_presence_vetoes_a_takeover_even_if_the_seat_looks_stale(
    client, db_pool
):
    """Defence in depth: if the two clocks ever drift again, presence wins.

    A seat aged past grace is normally reclaimable. But if something is
    independently heartbeating at that address it is ALIVE, and handing its
    address to a newcomer would put two sessions on one seat.
    """
    await _clear(db_pool)
    a = (await _claim(client, "quiet-but-alive")).json()
    await _age_seat(db_pool, a["seat"], SEAT_GRACE_SECONDS + 600)
    await client.post("/memory/presence", json={
        "identity": a["seat"], "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "n1",
    })
    # Re-age ONLY the seat row, simulating the two clocks disagreeing.
    await _age_seat(db_pool, a["seat"], SEAT_GRACE_SECONDS + 600)

    newcomer = (await _claim(client, "newcomer", host="otherbox")).json()
    assert newcomer["seat"] != a["seat"], (
        "a seat whose holder is independently heartbeating must not be reclaimed"
    )
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM memories WHERE scope='presence' AND user_id=$1", PROJ)
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_quiet_but_live_session_keeps_its_address(client, db_pool):
    """The steal that liveness-by-tool-activity makes possible.

    A session doing long uninterrupted work sends no heartbeats and is
    therefore indistinguishable from a dead one — and it is exactly the
    session you least want to disturb. Observed 2026-07-24: a live session
    quiet 4.8h during its own build, seat reading reclaimable while it was
    still listening.

    Takeover now needs the full grace window, which is set past any plausible
    quiet stretch rather than past a plausible pause. The old "same provider,
    same host, past the LIVE window" shortcut allowed this at ~10 minutes.
    """
    await _clear(db_pool)
    a = (await _claim(client, "heads-down")).json()
    # Quiet for hours — well past the old 2h grace and the old shortcut, but
    # inside the window a working session can plausibly occupy.
    await _age_seat(db_pool, a["seat"], 6 * 3600)

    # A newcomer matching provider AND host — what the shortcut used to admit.
    newcomer = (await _claim(client, "newcomer", host=None)).json()
    assert newcomer["seat"] != a["seat"], (
        "a session quiet for hours is not evidence of death; its address must hold"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_restart_with_a_stable_key_never_needs_reclamation(client, db_pool):
    """Why hardening reclamation is nearly free.

    Continuity is keyed on session_key and has NO age condition, so a launcher-
    spawned session restarting gets its own seat back however long it was
    away. Reclamation therefore only ever serves ordinal tidiness for a
    genuinely NEW session — which is why it can afford to be conservative.
    """
    await _clear(db_pool)
    a = (await _claim(client, "stable-key")).json()
    await _age_seat(db_pool, a["seat"], 30 * 24 * 3600)  # a month quiet
    back = (await _claim(client, "stable-key")).json()
    assert back["seat"] == a["seat"], "a stable key must reclaim its own seat at any age"
    assert back["is_new"] is False
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_split_key_does_not_burn_an_ordinal_on_every_claim(client, db_pool):
    """RUNAWAY (2026-07-26): identical input must not keep minting addresses.

    Once a duplicate-key split put two rows under one session_key, the
    continuity lookup — a bare fetchrow over a non-unique predicate — kept
    returning the OTHER process's row and never the row this process had just
    been handed. So every heartbeat fell through to allocation: -3, -4, -5, -6
    on byte-identical input. Live sessions changed address every beat.

    Newest-wins no longer PRODUCES a split, so the split is constructed
    directly here: rows left by an older build, or by the bug itself, still
    exist in live stores and must not send a session spinning.
    """
    await _clear(db_pool)
    a = (await _claim(client, "runaway", session_nonce="A")).json()
    dupe = f"{PROJ}-claude-2"
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories
                (namespace, key, value, scope, user_id, project,
                 tags, tags_search, search_text, embedding, metadata)
            SELECT namespace, $1, $2, scope, user_id, project,
                   tags, tags_search, $2, NULL,
                   jsonb_set(metadata, '{session_nonce}', '"B"')
            FROM memories
            WHERE scope = 'seat' AND project = $3 AND key = $4
            """,
            f"seat/{dupe}", dupe, PROJ, f"seat/{a['seat']}",
        )

    seats = [
        (await _claim(client, "runaway", session_nonce="B")).json()["seat"]
        for _ in range(5)
    ]
    assert set(seats) == {dupe}, (
        f"address moved on identical input — one process, five addresses: {seats}"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_session_owning_two_rows_gets_one_stable_address(client, db_pool):
    """OSCILLATION (2026-07-26): the state two live sessions were actually in.

    One process — one session_key, one nonce — owning two seat rows, because
    the split above had already happened. With no ORDER BY, whichever row came
    back was kept, so the address flipped between them from call to call and
    the session's bridge, watcher and replies each reported a different
    identity. The claim must be a pure function of its input, and the
    duplicate must be collapsed rather than left to flip again.
    """
    await _clear(db_pool)
    a = (await _claim(client, "osc", session_nonce="N")).json()
    dupe = f"{PROJ}-claude-2"
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories
                (namespace, key, value, scope, user_id, project,
                 tags, tags_search, search_text, embedding, metadata)
            SELECT namespace, $1, $2, scope, user_id, project,
                   tags, tags_search, $2, NULL, metadata
            FROM memories
            WHERE scope = 'seat' AND project = $3 AND key = $4
            """,
            f"seat/{dupe}", dupe, PROJ, f"seat/{a['seat']}",
        )

    seats = {
        (await _claim(client, "osc", session_nonce="N")).json()["seat"]
        for _ in range(6)
    }
    assert seats == {a["seat"]}, f"a live session's address oscillated: {seats}"

    async with db_pool.acquire() as conn:
        remaining = await conn.fetchval(
            "SELECT count(*) FROM memories WHERE scope = 'seat' AND project = $1",
            PROJ,
        )
    assert remaining == 1, "one session must end up holding exactly one seat"
    await _clear(db_pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, claimant, nonce, mail, keep", [
    ("enforce", None, "N", False, False),
    ("enforce", "peer", "N", False, True),
    ("enforce", "caller", "N", False, False),
    ("enforce", None, "N", True, True),
    ("enforce", "peer", "N", True, True),
    ("enforce", "caller", "N", True, True),
    ("enforce", None, "other", False, True),
    ("report", None, "N", False, False),
    ("report", "peer", "N", False, False),
    ("off", "peer", "N", False, False),
])
async def test_duplicate_retirement(db_pool, caplog, mode, claimant, nonce, mail, keep):
    await _clear(db_pool)
    owner = Decision("/session/claim", {"name": "caller"}, "enforce")
    held = await seat_claim("same", PROJ, "claude", session_nonce="N", authz=owner)
    prior = Decision("/session/claim", {"name": claimant}, "enforce") if claimant else None
    dupe = (await seat_claim("second", PROJ, "claude", session_nonce=nonce, authz=prior))["seat"]
    await db_pool.execute(
        "UPDATE memories SET metadata = metadata || $1::jsonb "
        "WHERE scope='seat' AND project=$2 AND key=$3",
        json.dumps({"session_key": "same"}), PROJ, f"seat/{dupe}",
    )
    if mail:
        await _mail(db_pool, dupe, "inbox/duplicate")

    caller = Decision("/session/claim", {"name": "caller"}, mode)
    result = await seat_claim("same", PROJ, "claude", session_nonce="N", authz=caller)
    assert result["seat"] == held["seat"]
    assert await db_pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM memories WHERE scope='seat' AND project=$1 AND key=$2)",
        PROJ, f"seat/{dupe}",
    ) == keep
    if mode == "report":
        assert ("seat_claimant_required" in caplog.text) == (claimant == "peer")
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_collapsing_duplicates_never_frees_a_seat_holding_mail(client, db_pool):
    """R8 outranks tidiness, in the new collapse path too.

    Deleting a duplicate seat row un-allocates that address, so a stranger
    could be granted it and read mail meant for someone else. A duplicate with
    undelivered mail is therefore left alone to age out normally.
    """
    await _clear(db_pool)
    a = (await _claim(client, "mailguard", session_nonce="N")).json()
    dupe = f"{PROJ}-claude-2"
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories
                (namespace, key, value, scope, user_id, project,
                 tags, tags_search, search_text, embedding, metadata)
            SELECT namespace, $1, $2, scope, user_id, project,
                   tags, tags_search, $2, NULL, metadata
            FROM memories
            WHERE scope = 'seat' AND project = $3 AND key = $4
            """,
            f"seat/{dupe}", dupe, PROJ, f"seat/{a['seat']}",
        )
        await conn.execute(
            """
            INSERT INTO memories
                (namespace, key, value, scope, user_id, project,
                 tags, tags_search, search_text, embedding, metadata)
            VALUES ($1, $2, 'held mail', 'inbox', $3, $4,
                    '', '', 'held mail', NULL, '{}'::jsonb)
            """,
            INBOX_NAMESPACE, f"inbox/{dupe}-pending", dupe, PROJ,
        )

    (await _claim(client, "mailguard", session_nonce="N")).json()

    async with db_pool.acquire() as conn:
        still_there = await conn.fetchval(
            "SELECT count(*) FROM memories WHERE scope = 'seat' AND project = $1 "
            "AND key = $2",
            PROJ, f"seat/{dupe}",
        )
    assert still_there == 1, "a duplicate holding undelivered mail must not be freed"
    await _clear(db_pool)


# --- ID-2: a runtime seat is REGISTERED, not fought over ---------------------

@pytest.mark.asyncio
async def test_a_runtime_seat_moves_the_registration(client, db_pool):
    """ID-2, the fix Projalpha asked for: REGISTER the runtime seat.

    memory_take_seat used to set the seat client-side while the registry kept
    the old record — so every heartbeat's continuity answer reverted the file
    the agent had just written. Two mechanisms answering "who is this
    session", the loser never told. Registering makes continuity return the
    seat the session is ACTUALLY on.
    """
    await _clear(db_pool)
    first = (await _claim(client, "cowork", session_nonce="N1")).json()
    assert first["seat"] == f"{PROJ}-claude"

    # the agent deliberately re-seats mid-session
    moved = (await _claim(
        client, "cowork", session_nonce="N1",
        preferred_seat=f"{PROJ}-audit", runtime_seat=True,
    )).json()
    assert moved["seat"] == f"{PROJ}-audit"
    assert moved["renamed_from"] == f"{PROJ}-claude"
    assert moved["warning"] is None

    # continuity now returns the runtime seat — this is the claim that used
    # to revert it (an ordinary heartbeat, runtime flag still set client-side)
    heartbeat = (await _claim(
        client, "cowork", session_nonce="N1",
        preferred_seat=f"{PROJ}-audit", runtime_seat=True,
    )).json()
    assert heartbeat["seat"] == f"{PROJ}-audit", (
        "the next heartbeat took the runtime seat back — the revert loop"
    )
    assert heartbeat["renamed_from"] is None

    # ...and survives a bridge restart that no longer knows it took one
    # (process memory dies; the flag lives on the row)
    restart = (await _claim(
        client, "cowork", session_nonce="N2",
        preferred_seat=f"{PROJ}-audit",
    )).json()
    assert restart["seat"] == f"{PROJ}-audit"

    # the old name was freed — a newcomer can have it
    fresh = (await _claim(client, "newcomer", session_nonce="X1")).json()
    assert fresh["seat"] == f"{PROJ}-claude"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_runtime_seat_held_by_another_session_is_refused_loudly(
    client, db_pool
):
    """The other consistent outcome: refusal must be an ERROR the session can
    act on, never a no-op — a silent split (bridge on one name, registry on
    another) is worse than either consistent outcome."""
    await _clear(db_pool)
    (await _claim(client, "holder", session_nonce="H1",
                  preferred_seat=f"{PROJ}-audit")).json()

    refused = (await _claim(
        client, "mover", session_nonce="M1",
        preferred_seat=f"{PROJ}-audit", runtime_seat=True,
    )).json()
    # "mover" had no prior row, so allocation grants it a DIFFERENT name
    # rather than the taken one
    assert refused["seat"] != f"{PROJ}-audit"

    # now mover holds a seat and tries to rename onto the taken name:
    # continuity refuses and says so
    still = (await _claim(
        client, "mover", session_nonce="M1",
        preferred_seat=f"{PROJ}-audit", runtime_seat=True,
    )).json()
    assert still["seat"] == refused["seat"], "must keep the registered seat"
    assert still["warning"] and f"{PROJ}-audit" in still["warning"], (
        "a refused rename with no warning is the silent no-op ID-2 forbids"
    )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_a_rename_never_frees_a_seat_holding_undelivered_mail(
    client, db_pool
):
    """R8 outranks tidiness on the rename path too: the old name keeps its
    row while mail addressed to it is undelivered, so a stranger can never be
    allocated an address with someone's unread mail on it."""
    await _clear(db_pool)
    old = (await _claim(client, "mailmove", session_nonce="R1")).json()["seat"]
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories
                (namespace, key, value, scope, user_id, project,
                 tags, tags_search, search_text, embedding, metadata)
            VALUES ($1, $2, 'queued', 'inbox', $3, $4,
                    '', '', 'queued', NULL, '{}'::jsonb)
            """,
            INBOX_NAMESPACE, "inbox/mailmove-pending", old, PROJ,
        )

    moved = (await _claim(
        client, "mailmove", session_nonce="R1",
        preferred_seat=f"{PROJ}-relabel", runtime_seat=True,
    )).json()
    assert moved["seat"] == f"{PROJ}-relabel"

    async with db_pool.acquire() as conn:
        kept = await conn.fetchval(
            "SELECT count(*) FROM memories WHERE scope = 'seat' "
            "AND project = $1 AND key = $2",
            PROJ, f"seat/{old}",
        )
    assert kept == 1, "old seat with undelivered mail must age out, not free"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_continuity_holds_even_when_the_seat_row_is_stale_past_grace(
    client, db_pool
):
    """SEAT-16's unverified claim, now measured: continuity has NO age gate.

    The claim path documents idempotency on session_key as unconditional —
    a one-way door, not a liveness window — but until this test nobody had
    proven that a row stale past the full 7d grace window still grants its
    key the same seat back. It must: grace exists for STRANGERS taking over
    an abandoned name, never for a returning key, and a returning session
    that lost its address because it was quiet too long would be the exact
    stolen-address failure the asymmetry rule forbids.
    """
    await _clear(db_pool)
    first = (await _claim(client, "longsleep", session_nonce="N1")).json()
    await _age_seat(db_pool, first["seat"], SEAT_GRACE_SECONDS * 2)

    back = (await _claim(client, "longsleep", session_nonce="N1")).json()
    assert back["seat"] == first["seat"], (
        "a stale-past-grace row must still grant its own key continuity"
    )
    assert back["is_new"] is False
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_seats_payload_marks_generated_keys_as_a_fact(client, db_pool):
    """SEAT-16: a consumer must be able to tell a process-derived key from a
    launcher-injected one when reading a seat back.

    A generated key (`auto-` prefix) names a harness PROCESS, so it changes
    on every revive of a revivable session — the docstring used to promise
    "the same guarantees" as an injected key, and a consumer inherited that
    assumption into an ordinal pileup (measured 2026-08-10). The payload now
    serves the minting as a fact; the verdict stays the consumer's.
    """
    await _clear(db_pool)
    await _claim(client, "auto-testhost-4242-mon-jan-1-00-00-00-2026")
    await _claim(client, "cursor-thread-abc123")

    r = await client.post("/session/seats", json={"project": PROJ})
    assert r.status_code == 200
    by_key = {s["session_key"]: s for s in r.json()["seats"]}

    generated = by_key["auto-testhost-4242-mon-jan-1-00-00-00-2026"]
    injected = by_key["cursor-thread-abc123"]
    assert generated["session_key_generated"] is True
    assert injected["session_key_generated"] is False
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_seats_serve_watcher_beat_in_the_rosters_vocabulary(
    client, db_pool
):
    """SEATS-1 (requested by Projalpha 2026-07-28): a picker for sessions on
    OTHER boxes needs per-seat wake-ability from the seats payload it already
    reads. Three-valued, exactly as the roster serves it: True = a watcher
    beat within the freshness window; False = one has beaten here and went
    quiet; None = no watcher has EVER beaten — and None is never coerced to
    False, because absent is not dead (the conflation that once let a live
    session's address be taken)."""
    await _clear(db_pool)
    from datetime import datetime, timedelta, timezone

    fresh = (await _claim(client, "eared", session_nonce="E1")).json()["seat"]
    quiet = (await _claim(client, "deafened", session_nonce="E2")).json()["seat"]
    never = (await _claim(client, "earless", session_nonce="E3")).json()["seat"]

    now = datetime.now(timezone.utc)
    async with db_pool.acquire() as conn:
        for seat, seen in (
            (fresh, now.isoformat()),
            (quiet, (now - timedelta(hours=3)).isoformat()),
        ):
            await conn.execute(
                """
                INSERT INTO memories
                    (namespace, key, value, scope, user_id, project,
                     tags, tags_search, search_text, embedding, metadata)
                VALUES ($1, $2, 'running', 'presence', $3, $3,
                        '', '', '', NULL, $4::jsonb)
                """,
                INBOX_NAMESPACE, f"presence/{seat}", PROJ,
                f'{{"watcher_last_seen": "{seen}"}}',
            )
        # `never` gets a presence row with NO watcher_last_seen at all
        await conn.execute(
            """
            INSERT INTO memories
                (namespace, key, value, scope, user_id, project,
                 tags, tags_search, search_text, embedding, metadata)
            VALUES ($1, $2, 'running', 'presence', $3, $3, '', '', '', NULL,
                    '{}'::jsonb)
            """,
            INBOX_NAMESPACE, f"presence/{never}", PROJ,
        )

    r = await client.post("/session/seats", json={"project": PROJ})
    assert r.status_code == 200
    by_seat = {s["seat"]: s for s in r.json()["seats"]}

    assert by_seat[fresh]["watcher_alive"] is True
    assert by_seat[fresh]["watcher_last_seen"] is not None
    assert by_seat[quiet]["watcher_alive"] is False
    assert by_seat[never]["watcher_alive"] is None, (
        "no beat ever must read None, not False — absent is not dead"
    )
    assert by_seat[never]["watcher_last_seen"] is None

    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope = 'presence' AND user_id = $1",
            PROJ,
        )
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_seat_without_presence_row_reads_watcher_none(client, db_pool):
    """A seat whose session never heartbeat presence at all (claimed via the
    registry, then silent) must read None/None — the join is LEFT, and a
    missing row is 'no basis', not 'dead'."""
    await _clear(db_pool)
    seat = (await _claim(client, "rowless", session_nonce="R1")).json()["seat"]
    r = await client.post("/session/seats", json={"project": PROJ})
    entry = {s["seat"]: s for s in r.json()["seats"]}[seat]
    assert entry["watcher_alive"] is None
    assert entry["watcher_last_seen"] is None
    await _clear(db_pool)


# --- LANE-1: lane-string reservation (docs/design/immortal-addresses.md) ----


@pytest.fixture
def lanes_on(monkeypatch):
    from server.config import settings
    monkeypatch.setattr(settings, "lane_reservation_enabled", True)


@pytest.mark.asyncio
async def test_flag_off_is_todays_behavior(client, db_pool):
    """Default OFF: the base string is granted exactly as before LANE-1.
    Migration order is drain -> new bridges -> reserve; until the flip this
    code must be invisible."""
    await _clear(db_pool)
    r = await _claim(client, "laneoff-1")
    assert r.json()["seat"] == f"{PROJ}-claude"
    assert r.json()["warning"] is None


@pytest.mark.asyncio
async def test_reserved_lane_is_never_minted(client, db_pool, lanes_on):
    """With reservation on, the lane string is skipped: first occupant gets
    <base>-2, and the lane remains an address with no seat row."""
    await _clear(db_pool)
    r = await _claim(client, "laneres-1")
    assert r.json()["seat"] == f"{PROJ}-claude-2"
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT 1 FROM memories WHERE scope='seat' AND project=$1 AND key=$2",
            PROJ, f"seat/{PROJ}-claude",
        )
    assert row is None


@pytest.mark.asyncio
async def test_old_bridge_preferring_the_lane_is_degraded_loud(
    client, db_pool, lanes_on
):
    """Gate-(e) safety net: an old bridge injecting the lane as its identity
    gets a WORKING allocated occupant plus an explicit lane_reserved notice —
    never silently unseated, never a spawn error (reviewer condition, v3)."""
    await _clear(db_pool)
    r = await _claim(client, "oldbridge-1", preferred_seat=f"{PROJ}-claude")
    body = r.json()
    assert body["seat"] == f"{PROJ}-claude-2"
    assert body["warning"] and "lane_reserved" in body["warning"]


@pytest.mark.asyncio
async def test_runtime_reseat_onto_a_lane_is_refused(client, db_pool, lanes_on):
    """memory_take_seat is exact-or-refused; a lane is never grantable. The
    session keeps its seat and gets an actionable refusal, not a redirect."""
    await _clear(db_pool)
    first = (await _claim(client, "rt-1")).json()["seat"]
    r = await _claim(client, "rt-1", preferred_seat=f"{PROJ}-grok",
                     runtime_seat=True)
    body = r.json()
    assert body["seat"] == first
    assert body["warning"] and "lane_reserved" in body["warning"]
    assert body.get("renamed_from") is None


@pytest.mark.asyncio
async def test_takeover_never_remints_a_lane_named_corpse(
    client, db_pool, lanes_on
):
    """A pre-reservation corpse still sitting on the lane string must not be
    taken over as an occupant seat — same defect through the other door. The
    newcomer allocates past it; the corpse ages out / is drained."""
    await _clear(db_pool)
    from server.config import settings
    monkeypatch_off = settings.lane_reservation_enabled
    settings.lane_reservation_enabled = False
    try:
        r0 = await _claim(client, "corpse-1")
        assert r0.json()["seat"] == f"{PROJ}-claude"
    finally:
        settings.lane_reservation_enabled = monkeypatch_off
    await _age_seat(db_pool, f"{PROJ}-claude", SEAT_GRACE_SECONDS + 3600)
    r = await _claim(client, "newcomer-1")
    body = r.json()
    assert body["seat"] == f"{PROJ}-claude-2"
    assert body["reclaimed_from"] is None


@pytest.mark.asyncio
async def test_admin_is_exempt_from_lanes(client, db_pool, lanes_on):
    """No admin-<provider> lanes, ever (SEAT-ADMIN-1): admin is one shared
    role and reservation must not touch it."""
    r = await client.post("/session/claim", json={
        "session_key": "adm-lane-1", "project": "admin", "provider": "claude",
        "preferred_seat": "admin",
    })
    assert r.json()["seat"] == "admin"


# --- LANE-4: death certificates + lane-cursor succession --------------------


async def _mail(db_pool, to, mid, read_by=None, project=PROJ):
    async with db_pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO memories (namespace, key, value, scope, user_id,
                tags, tags_search, search_text, embedding, metadata)
            VALUES ('fleet', $1, 'b', 'inbox', $2, '', '', 'b', NULL, $3::jsonb)
            ON CONFLICT DO NOTHING
            """,
            mid, to,
            __import__("json").dumps(
                {"kind": "inbox", "from": "peer@x", "subject": "s",
                 "status": "open", "archived": False,
                 "read_by": read_by or []}),
        )


async def _read_by(db_pool, mid):
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT metadata->'read_by' AS rb FROM memories WHERE key=$1", mid)
    import json as _j
    return _j.loads(row["rb"]) if row and row["rb"] else []


# Relative so it can never rot the way test_step14_sweep's fixed died_at did
# (a constant stops meaning "dead" once a relatively-aged seat outlives it), but
# computed ONCE per run, not per call: with an empty session_key the death
# endpoint keys idempotency on (seat, died_at), so two _cert calls in one test
# must present the SAME instant or the second one creates a second record.
_DIED_AT = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()


def _cert(client, **kw):
    body = {"session_key": "dead-1", "seat": f"{PROJ}-claude",
            "lane": f"{PROJ}-claude", "project": PROJ, "provider": "claude",
            "host": "hosta", "died_at": _DIED_AT,
            "cause": "stop"}
    body.update(kw)
    return client.post("/session/death", json=body)


async def _clear_lane4(db_pool):
    await _clear(db_pool)
    async with db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM memories WHERE scope IN ('death','lane_cursor') "
            "AND project = $1", PROJ)


@pytest.mark.asyncio
async def test_cert_is_idempotent_and_harvests_the_dead_readers_acks(
    client, db_pool
):
    await _clear_lane4(db_pool)
    # the dead occupant read lane+project mail; its own seat-DM must not
    # enter the cursor, nor machine: mail
    await _mail(db_pool, f"{PROJ}-claude", "inbox/l1",
                read_by=[f"{PROJ}-claude@hosta"])
    await _mail(db_pool, PROJ, "inbox/p1",
                read_by=[f"{PROJ}-claude@hosta"])
    await _mail(db_pool, f"{PROJ}-claude", "inbox/dm1",
                read_by=[f"{PROJ}-claude@hosta"])
    r = await _cert(client)
    body = r.json()
    assert r.status_code == 200 and body["created"] is True
    assert body["cursor_updated"] is True
    # dm1 is TO the dead seat and excluded; l1 was also TO the seat string
    # (pre-reservation lane==seat) — excluded the same way; p1 survives
    assert body["cursor_size"] == 1
    r2 = await _cert(client)
    assert r2.json()["created"] is False, "repeat POST is a no-op create"
    assert r2.json()["cursor_size"] == 1


@pytest.mark.asyncio
async def test_cert_accepted_while_presence_looks_live(client, db_pool):
    """PICK-REG-1b: the certificate wins over a still-beating heartbeat —
    a live-looking presence row is never a reason to reject."""
    await _clear_lane4(db_pool)
    await _claim(client, "victim-1")
    r = await _cert(client, session_key="victim-1")
    assert r.status_code == 200 and r.json()["created"] is True


@pytest.mark.asyncio
async def test_empty_seat_stores_cert_but_never_harvests(client, db_pool):
    """PM ruling: no seat → no reader identity → skip harvest entirely;
    do NOT match seat@% from an empty seat."""
    await _clear_lane4(db_pool)
    r = await _cert(client, seat="", session_key="k-empty")
    body = r.json()
    assert r.status_code == 200 and body["created"] is True
    assert body["cursor_updated"] is False and body["cursor_size"] == 0


@pytest.mark.asyncio
async def test_seat6_fallback_idempotency_key(client, db_pool):
    """Empty session_key (grok start path): (seat, died_at) is the key —
    and the cursor still updates."""
    await _clear_lane4(db_pool)
    await _mail(db_pool, PROJ, "inbox/p2",
                read_by=[f"{PROJ}-grok@hosta"])
    kw = dict(session_key="", seat=f"{PROJ}-grok", lane=f"{PROJ}-grok",
              provider="grok")
    r = await _cert(client, **kw)
    assert r.json()["created"] is True and r.json()["cursor_updated"] is True
    assert (await _cert(client, **kw)).json()["created"] is False


@pytest.mark.asyncio
async def test_both_keys_absent_is_422(client, db_pool):
    r = await _cert(client, session_key="", seat="")
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_first_occupant_seat_equals_lane_passes_while_flag_off(
    client, db_pool
):
    """PM amendment: pre-reservation the granted occupant IS the lane
    string — an honest cert must not be rejected. (With the flag on the
    same equality is the seat_for() trap and 422s.)"""
    await _clear_lane4(db_pool)
    r = await _cert(client, session_key="k-first")
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_lane_as_seat_rejected_only_under_reservation(
    client, db_pool, lanes_on
):
    r = await _cert(client, session_key="k-trap")
    assert r.status_code == 422
    assert "lane_as_seat" in r.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude", "unknown"])
async def test_successor_inherits_cursor_on_empty_lane(client, db_pool, provider):
    """Succession: predecessor certified dead, lane empty → the new
    occupant's read-state materializes the cursor (existing read semantics,
    recorded on the cursor row for forensics)."""
    await _clear_lane4(db_pool)
    await _mail(db_pool, PROJ, "inbox/p3",
                read_by=[f"{PROJ}-claude@hosta"])
    await _cert(client, session_key="old-1")
    # predecessor's seat row released (clean stop)
    await client.post("/session/release", json={
        "session_key": "old-1", "project": PROJ})
    r = await _claim(client, "new-1", host="hosta", provider=provider,
                     preferred_seat=f"{PROJ}-successor")
    seat = r.json()["seat"]
    rb = await _read_by(db_pool, "inbox/p3")
    assert f"{seat}@hosta" in rb, "successor inherited the lane cursor"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude", "unknown"])
async def test_live_colleague_blocks_inheritance(client, db_pool, provider):
    """Problem-1 rule: a live colleague on the lane means the new reader
    starts with EMPTY personal acks — inheriting would steal unread mail
    from a living session."""
    await _clear_lane4(db_pool)
    await _mail(db_pool, PROJ, "inbox/p4",
                read_by=[f"{PROJ}-claude-9@hosta"])
    # colleague occupies the lane with fresh presence
    c = await _claim(client, "alive-1", host="hosta", provider=provider,
                     preferred_seat=f"{PROJ}-colleague")
    alive_seat = c.json()["seat"]
    beat = await client.post("/memory/presence", json={
        "identity": alive_seat, "project": PROJ, "state": "running", "provider": provider})
    assert beat.status_code == 200
    await _cert(client, session_key="old-2", seat=f"{PROJ}-claude-9")
    r = await _claim(client, "new-2", host="hosta", preferred_seat=f"{PROJ}-successor")
    seat = r.json()["seat"]
    rb = await _read_by(db_pool, "inbox/p4")
    assert f"{seat}@hosta" not in rb, "live colleague must block inheritance"


async def _shift_one_with_mail(client, name):
    a = (await _claim(client, "shift-1", preferred_seat=name)).json()
    assert a["seat"] == name
    send = await client.post("/memory/send", json={
        "to": name, "subject": "for the next shift", "body": "handover",
    })
    assert send.status_code == 200


@pytest.mark.asyncio
async def test_shift_change_after_release_keeps_the_name_and_mail(
    client, db_pool
):
    """SEAT-DEAD-HOLDER-1, the owner's daily case: take a team down at end of
    shift and spin the next one up seconds later under the same names."""
    await _clear(db_pool)
    name = f"{PROJ}-pm-claude"
    await _shift_one_with_mail(client, name)
    await client.post("/session/release", json={
        "session_key": "shift-1", "project": PROJ,
    })
    b = (await _claim(client, "shift-2", preferred_seat=name)).json()
    assert b["seat"] == name, b
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_shift_change_after_death_certificate_keeps_the_name_and_mail(
    client, db_pool
):
    """Same, when the launcher certifies the stop instead of releasing:
    the row is seconds old and holds mail."""
    from datetime import datetime, timedelta, timezone
    await _clear(db_pool)
    name = f"{PROJ}-pm-claude"
    await _shift_one_with_mail(client, name)
    r = await client.post("/session/death", json={
        "session_key": "shift-1", "seat": name, "project": PROJ,
        "provider": "claude", "cause": "stop", "graceful": True,
        "died_at": (datetime.now(timezone.utc)
                    + timedelta(seconds=2)).isoformat(),
    })
    assert r.status_code == 200
    b = (await _claim(client, "shift-2", preferred_seat=name)).json()
    assert b["seat"] == name, b
    await _clear(db_pool)


ASSIGNMENT = {"preferred_seat": f"{PROJ}-claude-2", "assigned_by": "launcher"}


@pytest.mark.asyncio
async def test_held_assignment_refuses_without_renumbering(client, db_pool):
    await _clear(db_pool)
    await _claim(client, "holder-key-long", **ASSIGNMENT)
    denied = await _claim(client, "new", **ASSIGNMENT)
    assert denied.status_code == 409
    detail = denied.json()["detail"]
    assert detail["reason"] == "assigned_seat_held"
    assert detail["seat"] == ASSIGNMENT["preferred_seat"]
    assert detail["session_key_short"] == "holder-k"
    assert datetime.fromisoformat(detail["last_beat"]).tzinfo
    assert "holder-key-long" not in denied.text
    seats = (await client.post("/session/seats", json={"project": PROJ})).json()["seats"]
    assert [row["session_key"] for row in seats] == ["holder-key-long"]


@pytest.mark.asyncio
async def test_concurrent_claims_for_one_assigned_seat(client, db_pool):
    project = f"assigned-contention-{uuid4().hex[:8]}"
    seat = f"{project}-claude-2"
    try:
        responses = await asyncio.gather(*(
            _claim(client, f"racer-{i}", project=project, session_nonce=f"nonce-{i}",
                   preferred_seat=seat, assigned_by="launcher")
            for i in range(8)
        ))
        assert sorted(response.status_code for response in responses) == [200] + [409] * 7
        for response in responses:
            if response.status_code == 409:
                assert response.json()["detail"]["reason"] == "assigned_seat_held"

        holders = await db_pool.fetch(
            "SELECT key FROM memories WHERE scope = 'seat' AND project = $1", project,
        )
        assert [holder["key"] for holder in holders] == [f"seat/{seat}"]
    finally:
        await _clear(db_pool, project)


@pytest.mark.asyncio
async def test_assigned_restart_after_holder_expires(client, db_pool):
    await _clear(db_pool)
    seat = ASSIGNMENT["preferred_seat"]
    await _claim(client, "old", preferred_seat=seat)
    await _age_seat(db_pool, seat, SEAT_GRACE_SECONDS + 1)
    result = (await _claim(client, "new", **ASSIGNMENT)).json()
    assert result["seat"] == seat and result["reclaimed_from"] == "old"
    rows = (await client.post("/session/seats", json={"project": PROJ})).json()["seats"]
    assert rows[0]["assigned_by"] == "launcher"


@pytest.mark.asyncio
@pytest.mark.parametrize("assigned", [False, True])
async def test_assignment_overrides_other_continuity_row(client, db_pool, assigned):
    await _clear(db_pool)
    old = f"{PROJ}-claude-7"
    first = await _claim(client, "same", preferred_seat=old, session_nonce="before")
    assert first.json()["seat"] == old
    result = await _claim(client, "same", session_nonce="after", **ASSIGNMENT)
    assert result.json()["seat"] == ASSIGNMENT["preferred_seat"]
    seats = (await client.post("/session/seats", json={"project": PROJ})).json()["seats"]
    assert [row["seat"] for row in seats if row["session_key"] == "same"] == [
        ASSIGNMENT["preferred_seat"]
    ]
    stranger = await _claim(client, "stranger", preferred_seat=old,
                            assigned_by="launcher" if assigned else None)
    assert stranger.status_code == 200
    assert stranger.json()["seat"] == old


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, claimant, mail, keep", [
    ("enforce", None, False, False),
    ("enforce", "peer", False, True),
    ("enforce", "caller", False, False),
    ("enforce", None, True, True),
    ("enforce", "peer", True, True),
    ("enforce", "caller", True, True),
    ("report", None, False, False),
    ("report", "peer", False, False),
])
async def test_assigned_leftover_retirement(db_pool, caplog, mode, claimant, mail, keep):
    await _clear(db_pool)
    old = f"{PROJ}-claude-7"
    other = f"{PROJ}-claude-8"
    prior = Decision("/session/claim", {"name": claimant}, "enforce") if claimant else None
    await seat_claim("same", PROJ, "claude", session_nonce="before",
                     preferred_seat=old, authz=prior)
    await seat_claim("different", PROJ, "claude", preferred_seat=other)
    if mail:
        await _mail(db_pool, old, "inbox/leftover")

    caller = Decision("/session/claim", {"name": "caller"}, mode)
    result = await seat_claim("same", PROJ, "claude", session_nonce="after",
                              authz=caller, **ASSIGNMENT)
    assert result["seat"] == ASSIGNMENT["preferred_seat"]
    rows = await db_pool.fetch(
        "SELECT key, metadata->>'session_key' FROM memories WHERE scope='seat' AND project=$1",
        PROJ,
    )
    expected = {f"seat/{other}": "different", f"seat/{result['seat']}": "same"}
    if keep:
        expected[f"seat/{old}"] = "same"
    assert dict(rows) == expected
    if mode == "report":
        assert ("seat_claimant_required" in caplog.text) == (claimant == "peer")
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_crossed_assigned_reclaims(client, db_pool):
    await _clear(db_pool)
    seats = [f"{PROJ}-claude-7", ASSIGNMENT["preferred_seat"]]
    keys = ["restart-a", "restart-b"]
    for key, seat in zip(keys, seats):
        initial = await _claim(client, key, preferred_seat=seat, assigned_by="launcher")
        assert initial.json()["seat"] == seat

    for _ in range(50):
        for seat in seats:
            await _age_seat(db_pool, seat, SEAT_GRACE_SECONDS + 1)
        seats.reverse()
        results = await asyncio.gather(*(
            _claim(client, key, preferred_seat=seat, assigned_by="launcher")
            for key, seat in zip(keys, seats)
        ))
        assert [r.status_code for r in results] == [200, 200]
        assert [r.json()["seat"] for r in results] == seats
        rows = await db_pool.fetch(
            """
            SELECT metadata->>'session_key', key FROM memories
            WHERE scope = 'seat' AND project = $1 ORDER BY 1
            """,
            PROJ,
        )
        assert [tuple(row) for row in rows] == [
            (key, f"seat/{seat}") for key, seat in zip(keys, seats)
        ]
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_assignment_move_preserves_displacement(client, db_pool):
    await _clear(db_pool)
    await _claim(client, "same", preferred_seat=f"{PROJ}-claude-7", session_nonce="before")
    moved = await _claim(client, "same", session_nonce="after", **ASSIGNMENT)
    assert moved.json()["seat"] == ASSIGNMENT["preferred_seat"]
    stale = await _claim(client, "same", session_nonce="before", **ASSIGNMENT)
    assert stale.status_code == 409


@pytest.mark.asyncio
async def test_assigned_reconnect_visible_in_roster_and_register(client, db_pool):
    await _clear(db_pool)
    seat = ASSIGNMENT["preferred_seat"]
    await _claim(client, "same", session_nonce="before", **ASSIGNMENT)
    result = (await _claim(client, "same", session_nonce="after", **ASSIGNMENT)).json()
    assert result["seat"] == seat and not result["is_new"]
    await client.post("/memory/presence", json={
        "identity": seat, "project": PROJ, "state": "running",
        "provider": "claude", "session_nonce": "after",
    })
    roster = await client.post("/memory/roster", json={"project": PROJ})
    register = await client.get("/session/addresses", params={"project": PROJ})
    for response in (roster, register):
        assert response.json()["entries"][0]["assigned_by"] == "launcher"
    await _clear(db_pool)


@pytest.mark.asyncio
async def test_provider_metadata_and_delivery(client, db_pool):
    await _clear(db_pool)
    original = f"{PROJ}-claude"
    seat = f"{original}-2"
    for address, fields in [(original, {"provider": "claude"}), (seat, {})]:
        claim = await client.post("/session/claim", json={
            "session_key": address, "project": PROJ, **fields})
        assert claim.status_code == 200
        assert claim.json()["seat"] == address
        beat = await client.post("/memory/presence", json={
            "identity": address, "project": PROJ, "state": "running",
            "session_nonce": address, **fields})
        assert beat.status_code == 200

    reader = {"listen_set": [seat], "reader_identity": f"{seat}@host"}
    sent = await client.post("/memory/send", json={
        "to": seat, "from_": "peer", "subject": "probe", "body": "hello"})
    assert sent.status_code == 200
    wake = await client.post("/memory/wake", json={
        "to": seat, "from_": "peer", "ref": "huddle/probe"})
    assert wake.status_code == 200
    poll = await client.post("/memory/wake/poll", json={**reader, "timeout_seconds": 0})
    assert poll.json()["wakes"][0]["ref"] == "huddle/probe"
    inbox = await client.post("/memory/inbox", json=reader)
    assert inbox.json()["messages"][0]["body"] == "hello"

    roster = await client.post("/memory/roster", json={"project": PROJ})
    register = await client.get("/session/addresses", params={"project": PROJ})
    await db_pool.execute("DELETE FROM memories WHERE scope='wake' AND user_id=$1", seat)
    await _clear(db_pool)
    entries = {e["identity"]: e for e in roster.json()["entries"]}
    assert {name: e["provider"] for name, e in entries.items()} == {
        original: "claude", seat: "unknown"}
    assert entries[seat]["providers_seen"] == ["unknown"]
    assert {e["address"]: e["provider"] for e in register.json()["entries"]} == {
        original: "claude", seat: "unknown"}


@pytest.mark.asyncio
async def test_candidate_discovery_allows_same_project_release_before_claim_locks(
    client, db_pool, monkeypatch,
):
    from server.config import settings
    from server.services import session_registry

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    project = f"claim-plan-{uuid4().hex[:8]}"
    preferred = f"{project}-codex-2"
    occupied = await session_registry.seat_claim(
        "departing", project, "codex", session_nonce="old", preferred_seat=preferred,
    )
    assert occupied["seat"] == preferred
    response = await client.post("/memory/presence", json={
        "identity": preferred, "project": project, "state": "running",
        "provider": "codex", "session_nonce": "old",
    })
    assert response.status_code == 200, response.text
    found = asyncio.Event()
    resume = asyncio.Event()
    discover = session_registry._discover_allocation

    async def pause_after_read(conn, *args, **kwargs):
        snapshot = await discover(conn, *args, **kwargs)
        assert not conn.is_in_transaction()
        found.set()
        await resume.wait()
        return snapshot

    monkeypatch.setattr(session_registry, "_discover_allocation", pause_after_read)
    claimant = asyncio.create_task(session_registry.seat_claim(
        "arriving", project, "codex", session_nonce="new", preferred_seat=preferred,
    ))
    try:
        await asyncio.wait_for(found.wait(), timeout=3)
        assert await asyncio.wait_for(session_registry.seat_release(
            "departing", project, evidence="performed", session_nonce="old",
        ), timeout=3) == preferred
        resume.set()
        result = await asyncio.wait_for(claimant, timeout=3)
        assert result["seat"] == preferred
        assert result["is_new"]
        assert await db_pool.fetchval("""
            SELECT metadata->>'session_nonce' FROM memories
            WHERE scope = 'seat' AND project = $1 AND key = $2
        """, project, f"seat/{preferred}") == "new"
    finally:
        resume.set()
        if not claimant.done():
            claimant.cancel()
            await asyncio.gather(claimant, return_exceptions=True)
        await db_pool.execute("DELETE FROM memories WHERE project = $1", project)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", project)


@pytest.mark.asyncio
async def test_claim_rechecks_presence_added_after_candidate_discovery(client, db_pool, monkeypatch):
    from server.config import settings
    from server.services import session_registry

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    project = f"claim-beat-{uuid4().hex[:8]}"
    preferred = f"{project}-codex-2"
    planned = asyncio.Event()
    resume = asyncio.Event()
    discover = session_registry._discover_allocation

    async def pause_after_read(conn, *args, **kwargs):
        snapshot = await discover(conn, *args, **kwargs)
        planned.set()
        await resume.wait()
        return snapshot

    monkeypatch.setattr(session_registry, "_discover_allocation", pause_after_read)
    claimant = asyncio.create_task(session_registry.seat_claim(
        "arriving", project, "codex", session_nonce="new", preferred_seat=preferred,
    ))
    try:
        await asyncio.wait_for(planned.wait(), timeout=3)
        beat = await asyncio.wait_for(client.post("/memory/presence", json={
            "identity": preferred, "project": project, "state": "running",
            "provider": "codex", "session_nonce": "earlier",
        }), timeout=3)
        assert beat.status_code == 200, beat.text
        resume.set()
        result = await asyncio.wait_for(claimant, timeout=3)
        assert result["seat"] != preferred
        assert "heartbeating" in result["warning"]
        assert not await db_pool.fetchval("""
            SELECT EXISTS (SELECT 1 FROM memories WHERE scope = 'seat' AND key = $1)
        """, f"seat/{preferred}")
    finally:
        resume.set()
        if not claimant.done():
            claimant.cancel()
            await asyncio.gather(claimant, return_exceptions=True)
        await db_pool.execute("DELETE FROM memories WHERE project = $1 OR user_id = $1", project)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", project)


@pytest.mark.asyncio
async def test_assigned_candidate_rereads_root_removed_while_waiting(db_pool, monkeypatch):
    from server.config import settings
    from server.services import session_credentials, session_registry

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    project = f"root-race-{uuid4().hex[:8]}"
    assigned = f"{project}-codex-2"
    await db_pool.execute("""
        INSERT INTO memories (namespace, key, value, scope, user_id, project)
        VALUES ($1, 'project/' || $2, '', 'project-root', 'global', $2)
    """, INBOX_NAMESPACE, assigned)
    waiting = asyncio.Event()
    lock_project = session_credentials.lock_project
    discover = session_registry._discover_allocation
    observed_roots = set()

    async def observe_discovery(*args, **kwargs):
        hints = await discover(*args, **kwargs)
        observed_roots.update(hints.roots)
        return hints

    async def observe_lock_attempt(conn, name):
        waiting.set()
        await lock_project(conn, name)

    monkeypatch.setattr(session_credentials, "lock_project", observe_lock_attempt)
    monkeypatch.setattr(session_registry, "_discover_allocation", observe_discovery)
    claimant = None
    try:
        async with db_pool.acquire() as writer, writer.transaction():
            await lock_project(writer, project)
            claimant = asyncio.create_task(session_registry.seat_claim(
                "arriving", project, "codex", session_nonce="new",
                preferred_seat=assigned, assigned_by="launcher",
            ))
            await asyncio.wait_for(waiting.wait(), timeout=3)
            assert assigned in observed_roots
            await writer.execute("DELETE FROM memories WHERE scope = 'project-root' AND project = $1",
                                 assigned)
        result = await asyncio.wait_for(claimant, timeout=3)
        assert result["seat"] == assigned
        assert result["is_new"]
    finally:
        if claimant is not None and not claimant.done():
            claimant.cancel()
            await asyncio.gather(claimant, return_exceptions=True)
        await db_pool.execute("DELETE FROM memories WHERE project = ANY($1::text[])", [project, assigned])
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", project)


@pytest.mark.asyncio
async def test_off_claim_rereads_presence_after_waiting_on_seat_lock(db_pool, monkeypatch):
    from server.config import settings
    from server.services import inbox_authz, session_registry

    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "inbox_authz_mode", "off")
    project = f"beat-lock-{uuid4().hex[:8]}"
    preferred = f"{project}-codex-2"
    waiting = asyncio.Event()
    lock_names = inbox_authz.lock_names

    async def observe_lock_attempt(conn, kind, names, **kwargs):
        if kind == "seat" and preferred in names:
            waiting.set()
        await lock_names(conn, kind, names, **kwargs)

    monkeypatch.setattr(inbox_authz, "lock_names", observe_lock_attempt)
    claimant = None
    try:
        async with db_pool.acquire() as writer, writer.transaction():
            await lock_names(writer, "seat", [preferred])
            claimant = asyncio.create_task(session_registry.seat_claim(
                "arriving", project, "codex", session_nonce="new", preferred_seat=preferred,
            ))
            await asyncio.wait_for(waiting.wait(), timeout=3)
            await writer.execute("""
                INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
                VALUES ($1, 'presence/' || $2, '', 'presence', $3, $3,
                    jsonb_build_object('sessions', jsonb_build_object(
                        'foreign', jsonb_build_object('last_seen', clock_timestamp())
                    )))
            """, INBOX_NAMESPACE, preferred, project)
        result = await asyncio.wait_for(claimant, timeout=3)
        assert result["seat"] != preferred
        assert "heartbeating" in result["warning"]
    finally:
        if claimant is not None and not claimant.done():
            claimant.cancel()
            await asyncio.gather(claimant, return_exceptions=True)
        await db_pool.execute("DELETE FROM memories WHERE project = $1", project)
        await db_pool.execute("DELETE FROM seat_claimants WHERE project = $1", project)
