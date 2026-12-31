"""Watch-claim: one seat, one watch, enforced at the store (v2 design).

Design of record: docs/design/watch-claim.md v2 (adversarially reviewed
2026-08-20 by projalpha-app-grok-2 — verdict on v1 was "do not build as
written", and this module implements the corrected protocol).

The problem, measured before this existed: the same seat, the same sender,
the identical ask — 50 minutes to answer without a watcher, under 2 minutes
with one. Watcher arming was an agent-performed startup ritual, and one day
(2026-08-20) produced its complete failure catalog: never armed,
believed-armed-never-ran (a ps check matched a NEIGHBOR's watcher),
armed-then-died, armed-twice (double wakes), and armed-but-listening-on-the-
wrong-addresses (a seat-addressed DM could never wake it while every
liveness probe passed).

What this module enforces:
- A watch on a seat is a single-holder claim, granted by the store.
- The claim lives by beats and dies by silence (EXPIRY); recovery costs no
  model turns — a dead holder's slot is simply taken by the next arrival.
- Beat and steal are ONE compare-and-swap statement on a RANDOM nonce.
  The dual-holder race the reviewer found in v1 (a stalled holder's
  in-flight beat refreshing a row a successor just stole) cannot happen:
  a beat that does not match the current nonce updates nothing and returns
  `displaced`. A pid is never a nonce — pid reuse inside the expiry window
  would reincarnate a ghost.
- The claim records the holder's PROJECT_DIR and LISTEN_SET, and a claim
  whose listen set omits the seat it names is refused as `partial` — a
  partial watch is not a watch. This is F10, found in the wild: a bare
  watcher held "coverage" for a seat it was not listening for, printed an
  estate survey LISTING that seat, and said nothing.

What this module deliberately does NOT do:
- It never gates DELIVERY. AB's user-turn injection (D2) is delivery, not
  sensing, and proceeds regardless of who holds the watch. A mute holder
  must not lock out a working deliverer (review kill K2); delivery-liveness
  displacement is step 5 of the build order, layered on top.
- It never blocks a watcher from RUNNING. When this API is unreachable, a
  manually launched watcher runs UNCLAIMED and loudly UNHELD (review kill
  K3 — the repair crew hears each other while the store is sick). The
  register simply never shows an unheld seat as covered.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timezone

from server.db import get_pool
from server.services import watch_progress
from server.services.memory_service import (
    INBOX_NAMESPACE,
    SEAT_EXEMPT_IDENTITIES,
    SEAT_SCOPE,
    short_watch_host as _short_host,
    watch_host_of as _host_of,
    watch_claim_is_fresh,
    watch_coverage,
    WATCH_EXPIRY_SECONDS as _WATCH_EXPIRY_SECONDS,
    WATCH_SCOPE as _WATCH_SCOPE,
    WATCH_USER_ID as _WATCH_USER_ID,
)

logger = logging.getLogger(__name__)

def _stamp_granted(seat: str, claimant_id: str | None) -> None:
    from server.request_logging import report_observed_seat
    report_observed_seat(seat, claimant_id)


WATCH_NAMESPACE = INBOX_NAMESPACE
# WATCH-RENDER-1: these three now LIVE in memory_service (one layer below,
# beside the seat/presence/death constants) because the roster has to read a
# seat's claim state and cannot import this module without a cycle. Re-exported
# here so every existing caller and import site is unchanged — one definition,
# two names for it. Do not re-declare them here.
WATCH_SCOPE = _WATCH_SCOPE
WATCH_USER_ID = _WATCH_USER_ID
WATCH_EXPIRY_SECONDS = _WATCH_EXPIRY_SECONDS

# K2 / delivery-liveness: how long mail may sit unfetched by a BEATING
# holder before that holder is displaceable. Generous on purpose — this
# branch exists for the mute-monopoly case, not for racing a slow poll.
MUTE_GRACE_SECONDS = 600
# And how far back the mute check looks. Bounds the query and stops ancient
# never-fetched mail (predecessor estates) from making every holder
# permanently displaceable on day one.
MUTE_LOOKBACK_SECONDS = 6 * 3600


async def _coalesce_shared_claim_key(conn, seat: str, key: str, *, reuse_progress=False) -> str:
    """Reuse a pre-normalization FQDN-suffixed watch key so a short-host
    claim does not INSERT a second row for the same box."""
    if seat not in SEAT_EXEMPT_IDENTITIES or "@" not in key:
        return key
    short = _short_host(key.split("@", 1)[1])
    if not short:
        return key
    rows = await conn.fetch(
        "SELECT key FROM memories WHERE namespace=$1 AND scope=$2 AND user_id=$3 "
        "AND (key=$4 OR key LIKE $5) ORDER BY key",
        WATCH_NAMESPACE, WATCH_SCOPE, WATCH_USER_ID,
        f"watch/{seat}@{short}",
        f"watch/{seat}@{short}.%",
    )
    if not rows:
        if not reuse_progress:
            return key
        return await conn.fetchval(
            """
            SELECT binding->>'key' FROM watch_progress
            WHERE binding @> jsonb_build_object('namespace', $1::text, 'seat', $2::text, 'host', $3::text)
            ORDER BY updated_at DESC, subscription LIMIT 1
            """,
            WATCH_NAMESPACE, seat, short,
        ) or key
    keys = [r["key"] for r in rows]
    if key in keys:
        return key
    return keys[0]


def _claim_key(seat: str, listen_set: list[str] | None,
               host: str | None = None) -> str:
    """`watch/<seat>` for a seat; `watch/<seat>@<host>` for a shared role
    (SEAT_EXEMPT_IDENTITIES), so each box holds its own claim. A shared-role
    claimant whose box cannot be read falls back to the fleet-wide key —
    the pre-fix behaviour, never worse than it."""
    if seat in SEAT_EXEMPT_IDENTITIES:
        h = _host_of(seat, listen_set, host)
        if h:
            return f"watch/{seat}@{h}"
    return f"watch/{seat}"


def watch_key_clause(seat_sql: str, exempt_param: int) -> str:
    """SQL matching a seat's claim row(s) by key. A shared role's rows are
    `watch/<seat>` (pre-fix, still beaten by watchers that claimed before the
    deploy) and `watch/<seat>@<host>`. Beat and release still CAS on the
    random nonce, so widening the key match cannot touch another box's row."""
    return (f"(key = 'watch/' || {seat_sql} OR ({seat_sql} = ANY(${exempt_param}) "
            f"AND key LIKE 'watch/' || {seat_sql} || '@%'))")


def mint_nonce() -> str:
    """Random, never derived from pid — pid reuse inside the expiry window
    reincarnates a dead holder's identity (same ghost class as seat nonces)."""
    return secrets.token_hex(16)


def _row_meta(seat: str, nonce: str, armed_by: str, project_dir: str,
              listen_set: list[str], host: str | None,
              seat_nonce: str | None = None) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "kind": "watch",
        "seat": seat,
        "nonce": nonce,
        "armed_by": armed_by,          # bridge | ab | agent — provenance, never authority
        "project_dir": project_dir,    # F10/P2: the tree this watcher actually polls for
        "listen_set": listen_set,      # F10/P2: what it actually wakes on
        "host": host,
        # WATCH-CLAIM-4(b): the seat register's per-process nonce of the
        # session this watcher serves (the bridge hands it to the watcher it
        # spawns). Lets the claim FOLLOW THE SEAT — see watch_claim.
        "seat_nonce": seat_nonce,
        "claimed_at": now,
        "last_beat": now,
    }


async def watch_claim(
    seat: str,
    nonce: str,
    armed_by: str,
    project_dir: str,
    listen_set: list[str],
    host: str | None = None,
    seat_nonce: str | None = None,
    *, progress=None, progress_caller=None,
) -> dict:
    """Claim the watch for ``seat``. Returns a verdict dict, never raises
    for protocol outcomes.

    Verdicts:
      granted            — you hold the watch; start polling.
      held               — a live holder exists; RE-CLAIM ON A TIMER, do not
                           exit forever (v1's exit-forever meant mail died
                           with whichever process claimed first — kill K1).
      unseated-refused   — no current seat occupancy matches the seat nonce.
      partial-refused    — your listen_set does not contain the seat you are
                           claiming for. You would hold coverage for an
                           address you cannot hear (F10). Fix the listen set;
                           do not retry as-is.

    WATCH-CLAIM-4(b) — THE CLAIM FOLLOWS THE SEAT. A claim is keyed by seat
    NAME, and names are re-granted: a successor on a re-granted ordinal, or
    the same session's bridge restarted, inherited the corpse's claim for as
    long as the corpse kept beating (≤ EXPIRY, ~150s of deafness per
    restart; measured 2026-08-21 14:01Z). The seat REGISTER is the authority
    on who occupies a name: its row carries the occupant's per-process
    ``session_nonce`` (SEAT-9 newest-wins refreshes it on every re-claim).
    So a claimant that presents the seat's CURRENT nonce is the occupant's
    watcher, and any incumbent watch that does not carry that nonce serves a
    process the register no longer seats — stealable at once, beats or no
    beats. Shared roles in SEAT_EXEMPT_IDENTITIES do not have seat rows
    and keep their existing per-host watch behavior.
    """
    seat = (seat or "").strip().lower()
    if not seat:
        return {"verdict": "partial-refused", "reason": "empty seat"}
    normalized = [a.strip().lower() for a in (listen_set or []) if a and a.strip()]
    bare = [a.split("@", 1)[0] for a in normalized]
    if seat not in normalized and seat not in bare:
        return {
            "verdict": "partial-refused",
            "reason": (
                f"listen_set does not include the seat '{seat}' — a partial "
                "watch is not a watch (F10: a seat-addressed DM would never "
                "wake this watcher while the register showed it covered)"
            ),
            "listen_set": normalized,
        }

    seat_nonce = (seat_nonce or "").strip() or None
    meta = _row_meta(seat, nonce, armed_by, project_dir, normalized, host,
                     seat_nonce)
    key = _claim_key(seat, normalized, host)
    occupant_claimant_id = None
    staged = None
    result = None
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        key = await _coalesce_shared_claim_key(
            conn, seat, key, reuse_progress=progress is not None)
        grant = {}
        if progress is not None:
            binding, current_grant = await watch_progress.claim_binding(
                conn, progress, progress_caller, seat, key, normalized, seat_nonce,
            )
            if binding is None:
                return {
                    "verdict": "unseated-refused",
                    "code": "watch_claim_unseated",
                    "reason": "Take or be granted a seat before claiming its watch.",
                }
            if current_grant is not None:
                grant["seat_granted_at"] = current_grant.isoformat()
                occupant_claimant_id = binding["principal"]
        elif seat not in SEAT_EXEMPT_IDENTITIES:
            # The bridge supplies the occupant's nonce, even when the
            # request has no session credential. Lock the occupancy until
            # the claim is decided so release/reseat cannot race the grant.
            occupancy = await conn.fetchrow(
                """
                SELECT COALESCE(metadata->>'granted_at', metadata->>'claimed_at')
                       AS granted_at,
                       metadata->>'claimant_principal_id' AS claimant_id
                FROM memories
                WHERE namespace=$1 AND scope=$2 AND user_id='global'
                  AND key=$3 AND metadata->>'session_nonce'=$4
                  AND NULLIF(metadata->>'session_key', '') IS NOT NULL
                FOR SHARE
                """,
                WATCH_NAMESPACE, SEAT_SCOPE, f"seat/{seat}", seat_nonce,
            )
            if occupancy is None:
                result = {
                    "verdict": "unseated-refused",
                    "code": "watch_claim_unseated",
                    "reason": "Take or be granted a seat before claiming its watch.",
                }
            else:
                occupant_claimant_id = occupancy["claimant_id"]
                if occupancy["granted_at"]:
                    grant["seat_granted_at"] = occupancy["granted_at"]
        if result is None:
            # Try the free-slot insert first; the 5-tuple unique key settles
            # same-instant races (one INSERT wins, the loser falls through).
            inserted = await conn.fetchval(
                """
                INSERT INTO memories (namespace, key, value, scope, user_id,
                                      project, tags, tags_search, metadata)
                VALUES ($1, $2, 'watch', $3, $4, '', '', '', $5::jsonb)
                ON CONFLICT (namespace, key, scope, user_id, project) DO NOTHING
                RETURNING 1
                """,
                WATCH_NAMESPACE, key, WATCH_SCOPE, WATCH_USER_ID, json.dumps(meta),
            )
            if inserted:
                staged = (seat, occupant_claimant_id)
                result = {"verdict": "granted", "seat": seat, "key": key,
                          "expiry_seconds": WATCH_EXPIRY_SECONDS, **grant}
            else:
                predecessor = None
                if progress is not None:
                    watch = await watch_progress.lock_watch(conn, key)
                    resumed = await watch_progress.retry_grant(
                        conn, watch, binding, current_grant, nonce, seat_nonce, progress.attempt,
                    )
                    if resumed is not None:
                        return {"verdict": "granted", "seat": seat, "key": key, **grant, **resumed}
                    if await watch_progress.can_replace_predecessor(
                            conn, watch, binding, current_grant, seat_nonce,
                            progress.predecessor_nonce):
                        predecessor = progress.predecessor_nonce
                # Occupied. Replace only on one of the conditions below in a
                # single CAS statement,
                # so a concurrent steal and a stalled holder's late beat cannot both
                # win (P1).
                #
                # The second branch is K2, the review's monopoly kill: a holder that
                # BEATS but does not FETCH looked exactly like coverage tonight
                # (huddle-fast, DM-deaf) and under a naive exclusive claim it would
                # LOCK OUT the working watcher. Here it is displaceable once mail
                # addressed to its own recorded listen_set has been waiting longer
                # than MUTE_GRACE while its fetched_through never advanced past it.
                # A holder that never reports fetched_through at all gets the benefit
                # of the doubt only until mail outwaits the grace against its
                # claimed_at.
                # Read the incumbent's watermark BEFORE the CAS. A stale read here is
                # harmless — it only widens the successor's catch-up window; the CAS
                # below still decides who wins.
                prior = await conn.fetchrow(
                    "SELECT metadata FROM memories WHERE namespace=$1 AND key=$2 "
                    "AND scope=$3 AND user_id=$4",
                    WATCH_NAMESPACE, key, WATCH_SCOPE, WATCH_USER_ID,
                )
                prior_md = prior["metadata"] if prior else None
                if isinstance(prior_md, str):
                    prior_md = json.loads(prior_md)
                prior_md = prior_md or {}
                stole = await conn.fetchval(
                    """
                    UPDATE memories w
                    SET metadata = $5::jsonb, last_used_at = NOW()
                    WHERE w.namespace = $1 AND w.key = $2 AND w.scope = $3
                      AND w.user_id = $4
                      AND (
                        (w.metadata->>'last_beat')::timestamptz
                            < NOW() - make_interval(secs => $6)
                        OR w.metadata->>'nonce' = $11::text
                        -- WATCH-CLAIM-4(b) claim-follows-seat: the claimant IS the
                        -- register's current occupant (its nonce matches the seat
                        -- row) and the incumbent watch does not carry that nonce.
                        OR ($9::text IS NOT NULL
                            AND w.metadata->>'seat_nonce' IS DISTINCT FROM $9::text
                            AND EXISTS (
                              SELECT 1 FROM memories s
                              WHERE s.namespace = $1 AND s.scope = 'seat'
                                AND s.user_id = 'global'
                                AND s.key = 'seat/' || $10::text
                                AND s.metadata->>'session_nonce' = $9::text))
                        OR EXISTS (
                          SELECT 1 FROM memories m
                          WHERE m.namespace = $1 AND m.scope = 'inbox'
                            AND m.user_id = ANY(
                                SELECT jsonb_array_elements_text(w.metadata->'listen_set'))
                            AND COALESCE((m.metadata->>'archived')::bool, false) = false
                            AND m.created_at < NOW() - make_interval(secs => $7)
                            AND m.created_at > GREATEST(
                                COALESCE((w.metadata->>'fetched_through')::timestamptz,
                                         (w.metadata->>'claimed_at')::timestamptz),
                                NOW() - make_interval(secs => $8))
                        )
                      )
                    RETURNING 1
                    """,
                    WATCH_NAMESPACE, key, WATCH_SCOPE, WATCH_USER_ID, json.dumps(meta),
                    WATCH_EXPIRY_SECONDS, MUTE_GRACE_SECONDS, MUTE_LOOKBACK_SECONDS,
                    seat_nonce, seat, predecessor,
                )
                if stole:
                    staged = (seat, occupant_claimant_id)
                    reason = "expired-or-mute"
                    if predecessor:
                        reason = "supervisor-restart"
                    elif seat_nonce and prior_md.get("seat_nonce") != seat_nonce:
                        reason = "claim-follows-seat"
                    result = {
                        "verdict": "granted", "seat": seat, "key": key, "stolen": True,
                        **grant,
                        "displaced_reason": reason,
                        "expiry_seconds": WATCH_EXPIRY_SECONDS,
                        "catch_up_after": (prior_md.get("fetched_through")
                                           or prior_md.get("claimed_at")),
                    }
                else:
                    row = await conn.fetchrow(
                        """
                        SELECT metadata,
                               EXTRACT(EPOCH FROM (
                                   (metadata->>'last_beat')::timestamptz
                                   + make_interval(secs => $5) - NOW()
                               )) AS stealable_in
                        FROM memories
                        WHERE namespace=$1 AND key=$2 AND scope=$3 AND user_id=$4
                        """,
                        WATCH_NAMESPACE, key, WATCH_SCOPE, WATCH_USER_ID,
                        WATCH_EXPIRY_SECONDS,
                    )
                    held = row["metadata"] if row else None
                    if isinstance(held, str):
                        held = json.loads(held)
                    held = held or {}
                    stealable_in = row["stealable_in"] if row else None
                    try:
                        remaining = float(stealable_in) if stealable_in is not None else None
                    except (TypeError, ValueError):
                        remaining = None
                    if remaining is None:
                        retry_after = WATCH_EXPIRY_SECONDS
                    elif progress is not None:
                        # The incumbent is fenced by the claim CAS. Retry at
                        # the lease boundary, with enough margin for rounding
                        # and a one-second floor if the holder is still live.
                        retry_after = max(1.0, min(float(WATCH_EXPIRY_SECONDS), remaining + 0.1))
                    else:
                        retry_after = max(5.0, min(float(WATCH_EXPIRY_SECONDS), remaining + 2.0))
                    result = {
                        "verdict": "held",
                        "seat": seat,
                        "key": key,
                        "holder_armed_by": held.get("armed_by"),
                        "holder_since": held.get("claimed_at"),
                        "holder_last_beat": held.get("last_beat"),
                        "retry_after_seconds": round(retry_after, 1),
                    }
        if progress is not None and result["verdict"] == "granted":
            result.update(await watch_progress.open_grant(
                conn, binding, current_grant, progress.attempt, progress.filters.include_existing,
                result,
            ))
    if staged:
        _stamp_granted(*staged)
    return result


async def watch_beat(seat: str, nonce: str,
                     fetched_through: str | None = None, *,
                     wait_renewal: bool = False,
                     reader_attached: bool | None = None,
                     reader_observed_at: datetime | None = None) -> dict:
    """One beat. Returns ``holder`` or ``displaced`` — never ambiguity.

    The beat is a CAS on the nonce: if this process no longer holds the
    watch, the UPDATE matches nothing and the verdict says so. The caller's
    contract (stated here because callers read docstrings, not designs):
    on `displaced` — exit, then re-claim on a timer if you still want the
    watch. On a LOST RESPONSE (timeout, 5xx) — treat as holder-unknown and
    STOP EMITTING until a beat succeeds; emitting while unsure is how two
    watchers deliver the same mail twice.

    A held wait may extend a live claim only. An explicit beat can still
    reassert an expired but unstolen claim after FIFO reattachment.

    Seat-act evidence comes from this UPDATE's RETURNING (joined to the seat
    row the watch is bound to). No extra round trip.
    """
    seat = (seat or "").strip().lower()
    pool = await get_pool()
    async with pool.acquire() as conn:
        beat = await conn.fetchrow(
            """
            UPDATE memories
            SET metadata = metadata
                    || jsonb_build_object('last_beat', NOW()::text)
                    || CASE WHEN $6::text IS NULL THEN '{}'::jsonb
                            ELSE jsonb_build_object('fetched_through', $6::text)
                       END
                    || CASE WHEN $10::boolean IS NULL THEN '{}'::jsonb
                            ELSE jsonb_build_object(
                                'reader_attached', $10::boolean,
                                'reader_observed_at', LEAST($11::timestamptz, NOW())
                            )
                       END,
                last_used_at = CASE WHEN $8 THEN last_used_at ELSE NOW() END
            WHERE namespace = $1 AND scope = $3 AND user_id = $4
              AND """ + watch_key_clause("$2", 7) + """
              AND metadata->>'nonce' = $5
              AND metadata->>'epoch' IS NULL
              AND (NOT $8 OR (metadata->>'last_beat')::timestamptz
                             >= NOW() - make_interval(secs => $9))
            RETURNING COALESCE(memories.metadata->>'seat', $2) AS canonical_seat,
              (SELECT s.metadata->>'claimant_principal_id'
               FROM memories s
               WHERE s.namespace = memories.namespace AND s.scope = 'seat'
                 AND s.user_id = 'global'
                 AND s.key = 'seat/' || COALESCE(memories.metadata->>'seat', $2)
                 AND s.metadata->>'session_nonce' = memories.metadata->>'seat_nonce'
               LIMIT 1) AS claimant_id
            """,
            WATCH_NAMESPACE, seat, WATCH_SCOPE, WATCH_USER_ID, nonce,
            fetched_through, sorted(SEAT_EXEMPT_IDENTITIES),
            wait_renewal, WATCH_EXPIRY_SECONDS, reader_attached, reader_observed_at,
        )
    if beat:
        if beat["claimant_id"] is not None:
            _stamp_granted(beat["canonical_seat"] or seat, beat["claimant_id"])
        return {"verdict": "holder", "seat": seat}
    return {"verdict": "displaced", "seat": seat}


async def watch_release(seat: str, nonce: str) -> dict:
    """Graceful exit: free the slot iff we still hold it (same CAS rule —
    releasing a watch someone else now holds would free THEIR claim)."""
    seat = (seat or "").strip().lower()
    pool = await get_pool()
    async with pool.acquire() as conn:
        released = await conn.fetchrow(
            """
            DELETE FROM memories
            WHERE namespace = $1 AND scope = $3 AND user_id = $4
              AND """ + watch_key_clause("$2", 6) + """
              AND metadata->>'nonce' = $5
              AND metadata->>'epoch' IS NULL
            RETURNING COALESCE(memories.metadata->>'seat', $2) AS canonical_seat,
              (SELECT s.metadata->>'claimant_principal_id'
               FROM memories s
               WHERE s.namespace = memories.namespace AND s.scope = 'seat'
                 AND s.user_id = 'global'
                 AND s.key = 'seat/' || COALESCE(memories.metadata->>'seat', $2)
                 AND s.metadata->>'session_nonce' = memories.metadata->>'seat_nonce'
               LIMIT 1) AS claimant_id
            """,
            WATCH_NAMESPACE, seat, WATCH_SCOPE, WATCH_USER_ID, nonce,
            sorted(SEAT_EXEMPT_IDENTITIES),
        )
    if released:
        if released["claimant_id"] is not None:
            _stamp_granted(released["canonical_seat"] or seat, released["claimant_id"])
        return {"verdict": "released", "seat": seat}
    return {"verdict": "not-holder", "seat": seat}


async def watch_status(seat: str, host: str | None = None) -> dict:
    """What the register can honestly say about a seat's watch.

    Coverage is per box for a shared role when the caller names a host
    (directly or via X-Engram-Machine). A hostless call reports the best
    coverage of any holder. A claim with a live beat but no fresh reader
    observation is unknown.

    Seat-act evidence is taken from the existing holder-seat lookup
    (``_holder_session_key``) when that lookup resolves a seat row. If it
    does not — no seat_nonce, or the register has moved on — the request is
    blind. Status does not add a seat probe.
    """
    seat = (seat or "").strip().lower()
    base, _, qualified_host = seat.partition("@")
    if base in SEAT_EXEMPT_IDENTITIES:
        seat, host = base, qualified_host or host
    h = _short_host(host)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT key, metadata
            FROM memories
            WHERE namespace=$1 AND scope=$3 AND user_id=$4
              AND """ + watch_key_clause("$2", 5) + """
            """,
            WATCH_NAMESPACE, seat, WATCH_SCOPE, WATCH_USER_ID,
            sorted(SEAT_EXEMPT_IDENTITIES),
        )
    now = datetime.now(timezone.utc)
    parsed = []
    for r in rows:
        md = r["metadata"]
        if isinstance(md, str):
            md = json.loads(md)
        md = md or {}
        k = r["key"]
        row_host = (k.split("@", 1)[1] if "@" in k
                    else _host_of(seat, md.get("listen_set"), md.get("host")))
        parsed.append((_short_host(row_host), watch_coverage(md, now), md))
    rank = {"covered": 2, "unknown": 1, "uncovered": 0}
    elsewhere = {}
    if seat in SEAT_EXEMPT_IDENTITIES and h:
        mine = [p for p in parsed if p[0] == h]
        for row_host, state, md in sorted(parsed, key=lambda p: rank[p[1]]):
            if row_host != h and watch_claim_is_fresh(md, now):
                elsewhere[row_host or "unknown"] = state
    else:
        mine = parsed
    other_claims = {
        "held_elsewhere": sorted(elsewhere),
        "held_elsewhere_coverage": dict(sorted(elsewhere.items())),
    } if elsewhere else {}
    if not mine:
        return {"state": watch_coverage(None, now), "seat": seat, **other_claims}
    row_host, state, md = max(mine, key=lambda p: (rank[p[1]], p[2].get("last_beat") or ""))
    out = {
        "state": state,
        "seat": seat,
        "armed_by": md.get("armed_by"),
        "listen_set": md.get("listen_set"),
        "project_dir": md.get("project_dir"),
        "last_beat": md.get("last_beat"),
        "reader_attached": md.get("reader_attached"),
        "reader_observed_at": md.get("reader_observed_at"),
        "session_key": await _holder_session_key(seat, md.get("seat_nonce")),
    }
    if seat in SEAT_EXEMPT_IDENTITIES:
        out["host"] = row_host
    return {**out, **other_claims}


async def _holder_session_key(seat: str, seat_nonce: str | None) -> str | None:
    """WORKER-MAIL-CLAIM-KEY-1: the session_key of the seat-register row this
    claim was armed for, matched on the claim's seat_nonce. None when the
    claim carries no seat_nonce or the register has moved to another process,
    so a caller binding on it reads "unverified", never a stale occupant."""
    if not seat_nonce:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT metadata->>'session_key' AS session_key,
                   metadata->>'claimant_principal_id' AS claimant_id
            FROM memories
            WHERE namespace = $1 AND scope = $2 AND key = $3
              AND metadata->>'session_nonce' = $4
            ORDER BY last_used_at DESC LIMIT 1
            """,
            WATCH_NAMESPACE, SEAT_SCOPE, "seat/" + seat, seat_nonce,
        )
    if row is None:
        return None
    _stamp_granted(seat, row["claimant_id"])
    return row["session_key"]
