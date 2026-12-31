"""Seat registry — allocating session addresses instead of computing them.

Every session used to COMPUTE its own inbox address from data that is not
unique (the project folder, optionally suffixed with the provider). Three Claude
sessions in one folder therefore collapsed onto one identity: shared ack-state,
mutual self-echo drop, unable to wake each other. ``docs/messaging.md`` has
always stated the invariant — "two agents never share an identity; they share
subscriptions" — but nothing enforced it; collisions were detected after the
fact and handed to a human to fix.

This module makes the invariant true by construction: a session CLAIMS a seat
and the server hands back one nobody else holds.

Why the server and not the launcher: a launcher can only dedupe the sessions it
launched. A hand-started terminal session is invisible to it, so two launchers —
or a launcher and a human — can hand out the same seat. engram is the only party
that sees every session regardless of who spawned it.

Rows reuse the memories table exactly as inbox and presence do — zero schema
migration:

    namespace = <primary>          (SEAT_NAMESPACE)
    scope     = 'seat'
    user_id   = 'global'
    project   = <bare project name>
    key       = 'seat/<seat>'      — one row per allocated address
    metadata  = {session_key, session_nonce, provider, host, ...}

``last_used_at`` is the claim heartbeat. Seat rows carry NO embedding (the
column is nullable and a seat is never semantically searched), so a claim is a
pure registry write — cheap enough to refresh on the existing presence beat.

See docs/design/session-registry.md for the full design, including the four
holes this implementation closes.
"""

import json
import logging
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import HTTPException

from server.services import role_mail
from server.config import settings
from server.services.display_names import display_address
from server.db import get_pool
from server.models import MAX_ADDR
from server.dependencies import check_namespace_access
from server.services import project_alias, seat_homes, session_credentials, watch_claim
from server.services.inbox_authz import (
    PRINCIPAL_ADDRESSES_SQL, Decision, lock_names, lock_seat_candidate, seat_attempt,
)
from server.services.memory_service import (
    ASK_INTENTS,
    DEATH_SCOPE,
    INBOX_NAMESPACE,
    INBOX_OPEN,
    INBOX_RESOLVED,
    INBOX_SCOPE,
    INBOX_STALE_AFTER_HOURS,
    PRESENCE_SCOPE,
    SEAT_EXEMPT_IDENTITIES,
    fold_shared_watches,
    SEAT_SCOPE,
    SEAT_USER_ID,
    WATCH_EXPIRY_SECONDS,
    WATCH_SCOPE,
    WATCH_USER_ID,
    _mark_handled,
    _row_to_inbox_message,
    _watcher_state,
)

logger = logging.getLogger(__name__)

SEAT_NAMESPACE = INBOX_NAMESPACE

# Step 8 (build-plan): the project REGISTRY — the address tree's verifiable
# root. A project registers itself on first contact (every session claims,
# so the claim path is the census); projects that predate the registry are
# listed from their seat rows meanwhile and register organically on their
# next claim. Dormancy shares the seat-grace clock deliberately (see
# PROJECT_DORMANT_SECONDS below, after SEAT_GRACE_SECONDS is defined).
PROJECT_REGISTRY_SCOPE = "project-root"

# A seat whose holder beat within this window is LIVE — never reassigned to a
# DIFFERENT session_key. It no longer gates same-key restarts: that used to be
# the window separating "duplicate key" from "genuine restart", and it could
# not do the job, because seconds after a process dies its seat row, its
# presence row and its watcher all still read fresh. See seat_claim.
# Matches the presence staleness threshold so "stale on the roster" and "no
# longer live in the registry" mean the same thing to a reader.
SEAT_LIVE_SECONDS = 600

# A BACKSTOP for deaths nobody reported. INTERNAL TO ALLOCATION — never
# exported (see seat_list).
#
# We asked "what should renew this lease?" and the question was wrong. Renewal
# would have to come from some liveness signal — a heartbeat, a watcher beat —
# and the moment address tenure depends on one, HOLDING AN ADDRESS BECOMES A
# FUNCTION OF BEING AWAKE. That is the entanglement this codebase spent
# 2026-08-01 removing, and it fails the rule that sorted everything else:
# a mailbox does not require its owner to be conscious. So there is no defined
# renewer, by decision (Projalpha's argument, adopted 2026-08-01).
#
# What actually returns an address, in order:
#   1. EXPLICIT RELEASE on stop — the normal path, live on both providers.
#   2. A goodbye from a dying session — covers hand-launched sessions that no
#      orchestrator ever spawned and therefore nobody can certify dead.
#   3. This backstop, for the remainder: power cut, SIGKILL, machine death.
# The ladder of abandoned `-grok-N` ordinals that originally justified a tight
# window was fixed at its source (release on stop), so (3) is now the rare
# residue rather than the main mechanism.
#
# WHY SO LONG — the asymmetry sets the number, not a guess at how long a
# session lives. A FALSE reclaim is SILENT and takes a working session's
# address out from under it. A LATE reclaim parks one name in a namespace with
# effectively unlimited names, and is VISIBLE the moment an ordinal appears.
# Those costs are nowhere close, so this is tuned to make a false reclaim
# implausible, not to reclaim promptly. Measured before lengthening: one seat
# row per project against MAX_SEAT_ORDINAL=64 — no exhaustion pressure exists
# to trade against.
#
# Reclamation also buys almost nothing to begin with: a session restarting with
# a stable session_key gets its own seat back through the continuity check,
# which has no age condition at all. So this serves exactly one purpose —
# letting a genuinely NEW session reuse an abandoned ordinal to keep numbering
# tight. That is cosmetic, and cosmetics do not outrank a stolen address.
#
# What it risks is not cosmetic. Liveness is inferred from heartbeats, and
# heartbeats only fire on tool calls, so a session doing long uninterrupted
# work looks identical to a dead one — and it is precisely the session you
# least want to disturb. Observed 2026-07-24: a live session, quiet 4.8h while
# running its own build, with its seat reading reclaimable while it was still
# listening. Reclaiming it would have handed its address to a newcomer.
#
# So the window is set past any plausible quiet stretch rather than past a
# plausible pause — and the 2026-08-01 lengthening goes further, because the
# earlier framing ("until a better liveness signal exists") was still looking
# for a renewer. There isn't going to be one. Untidier ordinals, no stolen
# addresses, and the untidiness is bounded by explicit release doing the real
# work.
SEAT_GRACE_SECONDS = 604800  # 7d (was 24h until 2026-08-01)

# One clock, two questions: a project none of whose sessions could still
# hold a seat is dormant by the same rule that frees the seats.
PROJECT_DORMANT_SECONDS = SEAT_GRACE_SECONDS

# Refuse rather than allocate unbounded. A project needing >64 concurrent
# sessions is a misconfiguration (usually a session_key that changes every
# call), and silently minting seat -517 would hide it.
MAX_SEAT_ORDINAL = 64

# How many displaced process nonces a seat remembers (SEAT-9, the one-way
# door). Only needs to outlast a dying predecessor's final heartbeats, so a
# handful is ample; the bound keeps a long-lived seat's metadata from growing
# without limit across many restarts.
MAX_SUPERSEDED_NONCES = 8

# The bridge's generated-key marker (SEAT-16). A session key with this prefix
# was DERIVED from the harness process (pid + start time) because no launcher
# injected one — it names a process, not a stable session handle, so it does
# NOT survive a harness respawn. Served as a FACT (``session_key_generated``)
# on the seats payload so a consumer can weigh continuity claims correctly;
# the verdict — whether to trust such a key across a revive — stays the
# consumer's, per the facts-not-verdicts rule. Mirrors AUTO_KEY_PREFIX in the
# bridge's identity.py; injected keys must never use it.
GENERATED_KEY_PREFIX = "auto-"

# LANE-1 (docs/design/immortal-addresses.md). Providers whose
# `<project>-<provider>` string is an implicit LANE — the immortal mailbox for
# "whoever is/next is the <provider> on <project>". When reservation is on
# (settings.lane_reservation_enabled, default OFF until migration gate (e)),
# the allocator never mints an occupant seat equal to a lane: the lane string
# is an address, occupants are always distinguishable from it (reviewer
# condition, v3: "occupants are NEVER the bare lane string").
#
# Server-side reservation can only enforce lanes the server can DERIVE —
# implicit provider lanes. Repo-declared groups (`groups=` in .engram.cfg)
# live client-side today; they join this predicate if/when groups are
# registered server-side. Admin raw-row writes (PATCH /admin/memories) sit
# outside the allocator by design and are the operator's own hands.
LANE_PROVIDERS = seat_homes.LANE_PROVIDERS


def is_reserved_root(seat: str, project: str) -> bool:
    """True when ``seat`` IS the bare project string and reservation is on.

    Step 9 / O4: bare ``{proj}`` is the channel — the immortal root — and
    never grantable as a seat. Allocation never yields it (seat_candidates
    starts at the lane base), but the runtime/preferred path only
    lane-checked, so ``memory_take_seat(name="<project>")`` could still
    squat the root — the exact ``seat/engram`` cursor-corpse class the
    outcomes review measured. Cross-project roots are caught against the
    Step-8 registry at claim time (async, see seat_claim).
    """
    from server.config import settings
    if not settings.lane_reservation_enabled:
        return False
    if project in SEAT_EXEMPT_IDENTITIES:
        return False
    return seat == project


def allocation_decision(*, root: bool, lane: bool, age: float | None,
                        holds_mail: bool, presence_fresh: bool,
                        last_used_at=None,
                        live_at_address: bool = False,
                        certified_dead: bool = False) -> dict:
    """THE skip ladder — the single copy (ADDR-REG-1).

    Consulted by BOTH seat_claim (which gathers facts per candidate and
    performs the actions) and the register's ``_allocation`` (which maps its
    batch-read columns onto the same facts). Two copies of this ORDER is how
    the register starts lying about what the allocator would do; the
    fact-gathering necessarily differs (point-reads vs batch), the decision
    must not.

    Ladder: root -> lane -> (no row: mail parks, LIVE-NO-ROW parks, else
    free) -> live -> grace -> mail -> fresh presence -> free.

    ALLOC-LIVENESS-1 (2026-08-23). Until this rung existed the no-row branch
    was not a weaker ladder, it was NO ladder: `live-holder`, `grace-window`
    and `presence-fresh` all sit BELOW it and are unreachable without a row,
    so deleting a live session's row handed its address to the next claimant
    with only `holds_mail` in the way. Nothing had ever deleted a live
    session's row before, so the hole was invisible — and the one surviving
    lock was anti-correlated with good behaviour, since a session that
    drains its inbox to zero (which the wrapup rules instruct) holds no mail.

    `live_at_address` is computed by the CALLER and passed in, exactly as
    `presence_fresh` is, because ADDR-REG-1 requires this ladder stay ONE
    copy shared by the allocator and the register. A liveness check added
    beside this function instead of inside it is how the register starts
    lying about what the allocator would do.
    """
    if root:
        return {"would_skip": True, "reason": "reserved-root",
                "grace_expires_at": None}
    if lane:
        return {"would_skip": True, "reason": "reserved-lane",
                "grace_expires_at": None}
    # SEAT-13. A certificate is TESTIMONY and it outranks a heartbeat —
    # "a heartbeat can outlive a kill; it can never observe one" is this
    # codebase's own rule, stated in DeathCertRequest and applied everywhere
    # EXCEPT here, which is why a clean exit still waited out the backstop.
    #
    # Placed above `live-holder` deliberately: at 120s a cleanly-exited chair
    # answers `live-holder`, not `grace-window` (measured 2026-09-22 — and it
    # corrected the author, who had told the owner otherwise). Both of those
    # rungs read `age`, and `age` is time since `last_used_at`, the field a
    # WATCHER refreshes. So a dead session looks alive for ten minutes on its
    # own watcher's dying beats. A rung below those two would never fire for
    # the case it exists to serve.
    #
    # `and not holds_mail` is the whole safety story: this can only ever free
    # a name with nothing waiting in it. A certified-dead chair still holding
    # mail falls through and parks exactly as before, so a successor can never
    # inherit a corpse's inbox (AB's SEAT-RECYCLE-1, and the silent mail sink
    # measured the same day).
    if certified_dead and not holds_mail:
        return {"would_skip": False, "reason": None, "grace_expires_at": None}
    if age is None:
        if holds_mail:
            return {"would_skip": True, "reason": "mail-parked",
                    "grace_expires_at": None}
        # A DISTINCT reason, deliberately not folded into `live-holder`:
        # this one means "no seat row, but something is answering here",
        # which should only ever happen after a release that was wrong.
        # When it fires, a release inferred a death that had not happened —
        # and we want to be able to find out which one.
        if live_at_address:
            return {"would_skip": True, "reason": "live-no-row",
                    "grace_expires_at": None}
        return {"would_skip": False, "reason": None, "grace_expires_at": None}
    if age < SEAT_LIVE_SECONDS:
        return {"would_skip": True, "reason": "live-holder",
                "grace_expires_at": None}
    if age < SEAT_GRACE_SECONDS:
        expires = (last_used_at + timedelta(seconds=SEAT_GRACE_SECONDS)
                   if last_used_at else None)
        return {"would_skip": True, "reason": "grace-window",
                "grace_expires_at":
                    expires.isoformat() if expires else None}
    if holds_mail:
        return {"would_skip": True, "reason": "mail-parked",
                "grace_expires_at": None}
    if presence_fresh:
        return {"would_skip": True, "reason": "presence-fresh",
                "grace_expires_at": None}
    return {"would_skip": False, "reason": None, "grace_expires_at": None}


# GRANT-1(a)'s loud-park texts, keyed by the ladder's own reason strings so
# the warning a claimant reads and the reason the register serves can never
# say different things about the same skip.
_PARKED_REASON_TEXT = {
    "live-holder": "a live session currently holds it",
    "grace-window": "its previous holder is inside the reclaim grace window",
    "mail-parked": (
        "it holds open mail a new holder would see (R8 parks a used name "
        "rather than hand it to a stranger); drain the open rows on that "
        "address (read them, then resolve/archive) and the next claim can "
        "take the name"
    ),
    "presence-fresh": "a session is actively heartbeating at it",
    "live-no-row": (
        "it holds no seat row, but a session is still heartbeating at that "
        "address — which means a release inferred a death that had not "
        "happened. The name is NOT free; report this rather than working "
        "around it, because something released a live session's address"
    ),
    "reserved-root": "it is a project root (channel), never a seat",
    "reserved-lane": "it is a lane (immortal mailbox), never a seat",
}


_KNOWN_ROOTS = """
    namespace = $1 AND scope IN ('project-root', 'seat') AND project IS NOT NULL
"""


async def _fetch_known_roots(conn, candidates=None) -> set[str]:
    """Roots include both registered projects and projects observed via seats."""
    filters = "AND project = ANY($2::text[])" if candidates is not None else ""
    args = (SEAT_NAMESPACE, candidates) if candidates is not None else (SEAT_NAMESPACE,)
    rows = await conn.fetch(
        f"SELECT DISTINCT project FROM memories WHERE {_KNOWN_ROOTS} {filters}", *args,
    )
    return {row["project"] for row in rows} - SEAT_EXEMPT_IDENTITIES


def is_reserved_lane(seat: str, project: str) -> bool:
    """True when ``seat`` is a lane string for ``project`` and reservation is on.

    Admin stays exempt end-to-end: `admin` is one deliberately-shared role
    (SEAT_EXEMPT_IDENTITIES) and never grows provider lanes — a
    provider-suffixed admin lane would detach maintenance sessions from the
    role again (SEAT-ADMIN-1).
    """
    from server.config import settings
    if not settings.lane_reservation_enabled:
        return False
    if project in SEAT_EXEMPT_IDENTITIES:
        return False
    return any(seat == f"{project}-{p}" for p in LANE_PROVIDERS)


def seat_candidates(project: str, provider: str, preferred: str | None = None):
    """Yield candidate seats, lowest ordinal first (low-water-mark allocation).

    Lowest-first matters: after churn, numbering stays tight instead of drifting
    upward forever, so ``proj-claude-2`` means "the second live session" rather
    than "the 47th session this project ever had".
    """
    base = f"{project}-{provider}"
    if preferred and preferred != base:
        yield preferred
    yield base
    for n in range(2, MAX_SEAT_ORDINAL + 1):
        yield f"{base}-{n}"


@dataclass(frozen=True)
class _ClaimIntent:
    preferred: str | None
    assigned: str | None
    deliberate: bool
    lane_notice: str | None

    def candidate_names(self, project: str, provider: str) -> tuple[str, ...]:
        if self.assigned is not None:
            return (self.assigned,)
        return tuple(seat_candidates(project, provider, self.preferred))


def _claim_intent(project, provider, preferred, assigned_by, runtime_seat):
    if assigned_by:
        if not preferred or is_reserved_lane(preferred, project) or is_reserved_root(preferred, project):
            raise ValueError("assignment requires a claimable seat")
        return _ClaimIntent(preferred, preferred, False, None)
    if not preferred or runtime_seat:
        return _ClaimIntent(preferred, None, runtime_seat, None)
    if is_reserved_lane(preferred, project):
        notice = (
            f"lane_reserved: {preferred!r} is a lane (immortal mailbox for "
            f"this project's {provider} sessions), not a claimable seat; "
            f"allocated an occupant seat instead. Mail to the lane still "
            f"reaches this session — new bridges listen on the lane and are "
            f"addressed at their occupant seat."
        )
        return _ClaimIntent(None, None, False, notice)
    if is_reserved_root(preferred, project):
        notice = (
            f"root_reserved: {preferred!r} is this project's channel (the "
            f"immortal root), not a claimable seat; allocated an occupant "
            f"seat instead. Mail to the channel still reaches this session."
        )
        return _ClaimIntent(None, None, False, notice)
    return _ClaimIntent(preferred, None, False, None)


_NOTE_CLAIM_PROJECT = """
    INSERT INTO memories (namespace, key, value, scope, user_id, project, last_used_at, metadata)
    VALUES ($1, 'project/' || $2, 'project-root', 'project-root', $3, $2, NOW(),
            jsonb_build_object('kind', 'project-root'))
    ON CONFLICT (namespace, key, scope, user_id, project)
      DO UPDATE SET last_used_at = NOW()
"""


@dataclass(frozen=True)
class _ClaimInventory:
    roots: set[str]
    children: set[UUID]


async def _discover_allocation(conn, candidates, project, nonce, session_key) -> _ClaimInventory:
    """Read candidate roots and potentially displaced children before claim locks."""
    rows = await conn.fetch(
        f"""
        WITH census AS ({_NOTE_CLAIM_PROJECT}),
        continuation AS MATERIALIZED (
            SELECT 1 FROM memories
            WHERE namespace = $1 AND scope = 'seat' AND user_id = $3 AND project = $2
              AND metadata->>'session_key' = $4 AND metadata->>'session_nonce' = $5
            LIMIT 1
        )
        SELECT DISTINCT project AS root, NULL::uuid AS child FROM memories
        WHERE {_KNOWN_ROOTS} AND project = ANY($6::text[])
          AND NOT EXISTS (SELECT 1 FROM continuation)
        UNION ALL
        SELECT NULL, (metadata->>'session_credential_id')::uuid FROM memories
        WHERE namespace = $1 AND scope = 'seat' AND user_id = $3 AND project = $2
          AND metadata->>'session_credential_id' IS NOT NULL
          AND (metadata->>'session_key' = $4 OR key = ANY(
              ARRAY(SELECT 'seat/' || name FROM unnest($6::text[]) AS name)
          ))
        """,
        SEAT_NAMESPACE, project, SEAT_USER_ID, session_key, nonce, candidates,
    )
    return _ClaimInventory(
        {row["root"] for row in rows if row["root"] is not None} - SEAT_EXEMPT_IDENTITIES,
        {row["child"] for row in rows if row["child"] is not None},
    )


def _md(row) -> dict:
    md = row["metadata"] if row else None
    if isinstance(md, str):
        return json.loads(md)
    return md or {}


def _seat_ordinal(seat: str, base: str) -> int:
    """Sort position for a seat name: the base seat is 1, ``<base>-N`` is N.

    Used to give the continuity lookup a TOTAL ORDER. Lexicographic ordering
    will not do — ``x-claude-10`` sorts before ``x-claude-2`` as text, so a
    session's address would depend on how many siblings it happened to have.
    """
    if seat == base:
        return 1
    if seat.startswith(f"{base}-"):
        suffix = seat[len(base) + 1:]
        if suffix.isdigit():
            return int(suffix)
    return MAX_SEAT_ORDINAL + 1


def _with_park_warning(warning: str | None, preferred: str | None,
                       granted: str, parked_reason: str | None) -> str | None:
    """Compose the GRANT-1(a) advisory onto an existing claim warning.

    Fires only when an explicitly-preferred name was passed over AND the
    grant landed elsewhere — a fallback that reached the preferred name after
    all (or a claim with no preference) stays silent. Additive: rides the
    warning channel every claim consumer already renders.
    """
    if not (preferred and parked_reason and granted != preferred):
        return warning
    park = (
        f"preferred_seat_parked: {preferred!r} was requested but not granted "
        f"— {parked_reason}. Granted {granted!r} instead."
    )
    return f"{warning}; {park}" if warning else park


def _join_warnings(*warnings: str | None) -> str | None:
    return "; ".join(warning for warning in warnings if warning) or None


def _open_mail_filter(namespace, scope, state):
    return f"""
        namespace = {namespace} AND scope = {scope}
        AND COALESCE((metadata->>'archived')::bool, false) = false
        AND COALESCE(metadata->>'status', {state}) = {state}
    """


_OPEN_MAIL = _open_mail_filter("$1", "$2", "$4")


async def _address_holds_mail(conn, seat: str) -> bool:
    """Would a NEW holder of this address see mail that was not meant for it?

    The hard guard on handing an address to a stranger. Mail for a session that
    died must be preserved for whoever next holds the address, never shown to a
    stranger who happens to be allocated the same ordinal. Correctness (R8)
    outranks tidy numbering (R7), so mail parks the seat indefinitely.

    THE PREDICATE MUST MATCH WHAT A NEW HOLDER ACTUALLY SEES, and the earlier
    one did not. It asked for open mail with ``read_by = []`` — "never read by
    anyone" — which is a strictly narrower set than "visible to a newcomer",
    because ACKS ARE PER-READER: ``inbox_list`` hides a message only from
    readers present in its own ``read_by`` (memory_service.py, the
    ``NOT read_by ? reader_identity`` clause). A message the PREVIOUS holder
    read and acked stays ``open`` and is therefore fully visible to the next
    session allocated that name, while the old predicate reported the address
    clear. So the guard answered a question nobody was asking.

    What a newcomer sees is: not archived (a global hard-hide), and still
    ``open`` (resolved/superseded mail has drained from the default view). That
    is exactly this query, and it is the set the guard has to protect.
    """
    row = await conn.fetchrow(
        f"SELECT 1 FROM memories WHERE {_OPEN_MAIL} AND user_id = $3 LIMIT 1",
        INBOX_NAMESPACE, INBOX_SCOPE, seat, INBOX_OPEN,
    )
    return row is not None


async def _superseded_address_holds_mail(conn, seat: str) -> bool:
    """Park a superseded seat when open mail targets its bare or qualified address."""
    row = await conn.fetchrow(
        f"""
        SELECT 1 FROM memories WHERE {_OPEN_MAIL}
          AND (user_id = $3 OR starts_with(user_id, $3 || '@'))
        LIMIT 1
        """,
        INBOX_NAMESPACE, INBOX_SCOPE, seat, INBOX_OPEN,
    )
    return row is not None


async def _presence_is_fresh(conn, seat: str, project: str) -> bool:
    """Is a session independently heartbeating at this address right now?

    The seat row and the presence row are two clocks on the same session, and
    they disagreed in production: the roster reported a session fresh at 374
    seconds while its seat read not-live and reclaimable, because the seat's
    timestamp was written once at claim time and never refreshed. Reclaiming
    on the seat clock alone would therefore hand a running session's address
    to a newcomer — the collision seats exist to prevent, arriving through
    reclamation instead of allocation.

    So takeover consults BOTH: presence is the signal that the holder is
    actually alive, and a fresh one vetoes reclamation outright. Defence in
    depth alongside the heartbeat now refreshing the seat directly — that fix
    keeps the clocks together, this one is what holds if they ever drift
    again.
    """
    row = await conn.fetchrow(
        """
        SELECT last_used_at FROM memories
        WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND key = $4
        """,
        SEAT_NAMESPACE, PRESENCE_SCOPE, project, f"presence/{seat}",
    )
    if row is None:
        return False
    age = (datetime.now(timezone.utc) - row["last_used_at"]).total_seconds()
    return age < SEAT_LIVE_SECONDS


def _cert_is_for_this_occupant(row, *, exact_nonce: bool = False) -> bool:
    """SEAT-13 + REG-DEATH-1: is the death certificate about the session
    sitting here NOW, or about a predecessor who shared its name?

    ⚠️ THE FLAG ALONE IS NOT SAFE, and a test caught me using it that way.
    `death_certify` stamps the seat row whenever a cert names that seat —
    including a LATE cert for a previous incarnation, because launcher-derived
    session keys survive respawns. Freeing on the flag alone re-creates the
    defect recorded on the orchestrator side as SEAT-RECYCLE-1: a
    certificate written
    against a NAME burying the name's next occupant. That is the failure this
    whole change exists to avoid, and I walked straight into it.

    So the cert must POSTDATE the row it is about. A chair created after the
    death it is accused of is a successor, and the cert is inert testimony
    about somebody else. Rows stamped before this field existed carry no time
    and are treated as uncertified — the conservative reading, and the one
    that cannot evict anybody.

    ⚠️ SEAT-13b — AND POSTDATING IS NOT ENOUGH EITHER. The rule above only
    rejects a cert for a PREDECESSOR. It cannot see the opposite case, which
    is worse: a certificate filed by a DIFFERENT PROCESS about a session that
    is still sitting here. Such a cert postdates the row by construction, so
    it sails through and frees an occupied chair.

    This is not hypothetical. Measured 2026-09-22, in production: a throwaway
    probe inherited its parent's environment, resolved to that parent's seat,
    and on exit filed a death certificate naming a LIVE session. With the
    time rule alone, that session's chair was free for the taking while it
    was sitting in it — the exact failure this whole change exists to
    prevent, reintroduced by the fix for it.

    The session_key cannot distinguish them: it is STABLE across respawns by
    design (EXIT-NOTICE-2), so it names a chair, never an occupant. The
    process nonce does name the occupant. So when BOTH sides carry one, they
    must MATCH — a cert from some other process is testimony about somebody
    else, whatever its timestamp says.

    When either side lacks a nonce we fall back to the time rule alone. That
    is deliberate and it is a known, narrower hole: an older bridge files
    nonce-less certs, and refusing them outright would break the very
    restart case SEAT-13 exists to fix. The fallback is no worse than the
    behaviour that shipped; the match is strictly better where it applies.
    """
    if row is None:
        return False
    md = _md(row)
    if not md.get("death_certified"):
        return False

    # The occupant test, when both sides can name an incarnation. Checked
    # BEFORE the clock: a mismatch is disqualifying at any timestamp, and
    # that is the whole point — the bad cert's timestamp always looks good.
    cert_nonce = (md.get("death_certified_nonce") or "").strip()
    row_nonce = (md.get("session_nonce") or "").strip()
    if row_nonce and (cert_nonce or exact_nonce) and cert_nonce != row_nonce:
        return False

    stamped = md.get("death_certified_at")
    created = row["created_at"] if "created_at" in row.keys() else None
    if not stamped or created is None:
        return False
    try:
        died = datetime.fromisoformat(stamped)
    except (TypeError, ValueError):
        return False
    if died.tzinfo is None:
        died = died.replace(tzinfo=timezone.utc)
    return died >= created


async def _breathing_at(conn, seats, project: str,
                        exclude_nonce: str | None = None) -> set[str]:
    """ALLOC-LIVENESS-1: which of these addresses is SOMEONE ELSE breathing at,
    with no clean release behind it? One query for the whole candidate list,
    never one per candidate.

    ⚠️ NAME MEANS WHAT IT SAYS: this answers "is something answering here",
    NOT "is something answering here with no seat row". It knows nothing about
    seat rows. The no-row part is the CALLER's context — the ladder consults it
    only on the branch where a row is absent. An earlier name
    (`_live_without_row`) implied a check this does not perform, which is how a
    future caller would use it for a question it cannot answer.

    ⚠️ `exclude_nonce` IS LOAD-BEARING, and the full suite is what found it.
    A session may beat presence at its declared name BEFORE its seat is
    granted. Counting its own heartbeat as "someone is here" would refuse a
    session its own address and push it to an ordinal — locking it out of the
    name it is actively answering to. Presence is a nonce map, so the
    claimant's own nonce is excluded and only a DIFFERENT live session parks
    the name.

    With no nonce to exclude, any fresh session parks the name. That is the
    conservative reading and it is the right one: a claimant that cannot
    identify itself cannot be told apart from a stranger, and §1 says hold.

    Batched on purpose. The no-row branch is the COMMON case in allocation —
    most candidates are free — so a per-candidate query would put a round trip
    on the hot path. Bounded at MAX_SEAT_ORDINAL+1 keys, one indexed
    `key = ANY(...)` lookup, once per allocation.

    Measured 2026-08-23 against real data (41/26/3 presence rows, 64
    candidates): median 0.10 ms, p95 0.135 ms. Honest cost note, correcting
    the design's estimate: this is +1 query per allocation against today, not
    a saving — today the no-row branch pays ZERO presence queries, which is
    exactly why the hole existed.

    A CLEAN RELEASE IS NOT LIVENESS. `released_at` stamped at or after the last
    beat means the holder said it was done, so the name is genuinely free and
    the next session gets the tight number (`seat_release`'s long-standing
    promise). If the session kept beating AFTER the stamp, the beat wins and it
    reads live again — correct, because something is demonstrably answering.
    """
    if not seats:
        return set()
    rows = await conn.fetch(
        """
        SELECT substr(key, 10) AS seat, last_used_at, metadata
        FROM memories
        WHERE namespace = $1 AND scope = $2 AND user_id = $3
          AND key = ANY($4::text[])
          AND last_used_at >= NOW() - make_interval(secs => $5)
        """,
        SEAT_NAMESPACE, PRESENCE_SCOPE, project,
        [f"presence/{s}" for s in seats], SEAT_LIVE_SECONDS,
    )
    return _breathing_seats(rows, datetime.now(timezone.utc), exclude_nonce)


def _breathing_seats(rows, now, exclude_nonce: str | None = None) -> set[str]:
    out: set[str] = set()
    for r in rows:
        md = r["metadata"]
        if isinstance(md, str):
            md = json.loads(md)
        md = md or {}
        released = md.get("released_at")
        if released:
            try:
                if datetime.fromisoformat(released) >= r["last_used_at"]:
                    continue          # said its own goodbye; name is free
            except (TypeError, ValueError):
                pass                  # unparseable stamp is not a release
        # A later watcher beat can still invalidate an address-wide release
        # stamp. Keep the original nonce timestamps for that allocation check.
        sessions = (md.get("retired_sessions") or {}) | (md.get("sessions") or {})
        if not sessions:
            # Legacy row with no nonce map: fall back to row freshness, minus
            # the claimant when we cannot tell them apart at all.
            if exclude_nonce is None:
                out.add(r["seat"])
            continue
        for nonce, info in sessions.items():
            if exclude_nonce is not None and nonce == exclude_nonce:
                continue              # that is the claimant itself
            try:
                seen = datetime.fromisoformat(info.get("last_seen"))
            except (TypeError, ValueError):
                continue
            if (now - seen).total_seconds() < SEAT_LIVE_SECONDS:
                out.add(r["seat"])
                break
    return out


async def inbox_autoresolve_dead_seats(batch_size: int = 1000) -> int:
    """Resolve old seat-to-seat mail only where it blocks reuse of the recipient."""
    from server.config import settings

    if batch_size <= 0:
        return 0
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
        mail = await conn.fetch(
            f"""
            WITH reserved AS ({PRINCIPAL_ADDRESSES_SQL}), old AS (
                SELECT id, created_at, split_part(user_id, '@', 1) AS seat,
                       split_part(lower(trim(metadata->>'from')), '@', 1) AS sender
                FROM memories WHERE {_OPEN_MAIL}
                  AND created_at <= now() - make_interval(hours => $3)
                  AND NOT EXISTS (
                      SELECT FROM reserved WHERE address = lower(trim(metadata->>'from'))
                  )
                  AND metadata->>'relayed_from' IS NULL
                  AND COALESCE(metadata->>'intent', '') NOT IN ('escalate', 'authority-directive')
            ), addresses AS (
                SELECT seat FROM old UNION SELECT sender FROM old
            ), eligible AS (
                SELECT seat, seat IN (
                    SELECT seat FROM seat_claimants WHERE namespace = $1
                ) AS claimed
                FROM addresses a
                WHERE seat <> '' AND NOT starts_with(seat, 'machine:')
                  AND NOT (seat = ANY($5::text[]))
                  AND NOT EXISTS (SELECT FROM address_roles WHERE role = a.seat)
                  AND NOT EXISTS (SELECT FROM reserved WHERE address = a.seat)
            )
            SELECT old.*, r.claimed, s.claimed AS sender_claimed
            FROM old
            JOIN eligible r ON r.seat = old.seat
            JOIN eligible s ON s.seat = old.sender
            ORDER BY created_at, id
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, INBOX_STALE_AFTER_HOURS, INBOX_OPEN,
            [*SEAT_EXEMPT_IDENTITIES, settings.owner_principal_name.strip().lower()],
        )
        if not mail:
            return 0
        roots = await seat_homes.known_projects(conn)
        addresses = {(r["seat"], r["claimed"]) for r in mail}
        addresses.update((r["sender"], r["sender_claimed"]) for r in mail)
        agents = set()
        for seat, claimed in addresses:
            node = _parse_tree_node(seat, roots)
            if (node and node[0] == "incarnation") or (not node and claimed):
                agents.add(seat)
        mail = [r for r in mail if r["sender"] in agents]
        candidates = {r["seat"] for r in mail if r["seat"] in agents}
        if not candidates:
            return 0

        holders = await conn.fetch(
            """
            SELECT substr(key, 6) AS seat, project, created_at, last_used_at, metadata
            FROM memories WHERE namespace = $1 AND scope = $2 AND key = ANY($3)
            """,
            SEAT_NAMESPACE, SEAT_SCOPE, [f"seat/{s}" for s in candidates],
        )
        presence = await conn.fetch(
            """
            SELECT substr(key, 10) AS seat, user_id AS project, last_used_at, metadata
            FROM memories WHERE namespace = $1 AND scope = $2 AND key = ANY($3)
              AND last_used_at >= now() - make_interval(secs => $4)
            """,
            SEAT_NAMESPACE, PRESENCE_SCOPE, [f"presence/{s}" for s in candidates],
            SEAT_LIVE_SECONDS,
        )
        # Ask the allocator what it would do with an empty inbox. A live
        # holder in ANY project protects the entire flat address.
        now = datetime.now(timezone.utc)
        fresh = {(r["seat"], r["project"]) for r in presence}
        seated = {(r["seat"], r["project"]) for r in holders}
        unseated = (r for r in presence if (r["seat"], r["project"]) not in seated)
        candidates -= _breathing_seats(unseated, now)
        for row in holders:
            decision = allocation_decision(
                root=False, lane=False, holds_mail=False,
                age=(now - row["last_used_at"]).total_seconds(),
                presence_fresh=(row["seat"], row["project"]) in fresh,
                certified_dead=_cert_is_for_this_occupant(
                    row, exact_nonce=settings.inbox_authz_mode == "enforce"),
            )
            if decision["would_skip"]:
                candidates.discard(row["seat"])

        ids = [r["id"] for r in mail if r["seat"] in candidates][:batch_size]
        if not ids:
            return 0
        result = await conn.execute(
            """
            UPDATE memories SET metadata = COALESCE(metadata, '{}'::jsonb)
                || jsonb_build_object('status', $2::text, 'resolved_at', now(),
                                      'resolved_by', 'system:dead-seat-sweep')
            WHERE id = ANY($1)
            """,
            ids, INBOX_RESOLVED,
        )
        return int(result.split()[-1])


async def _claim_home_refusal(
    conn, seat: str, project: str, projects: set[str] | None = None,
) -> str | None:
    if "@" in seat or seat.startswith("machine:"):
        return "seat_address_collision"
    row = await conn.fetchrow(
        f"""
        SELECT candidate.reserved, h.seat, h.project
        FROM (SELECT EXISTS (
            SELECT 1 FROM ({PRINCIPAL_ADDRESSES_SQL}) names WHERE address = $2
        ) AS reserved) candidate
        LEFT JOIN seat_homes h ON h.namespace = $1 AND h.seat = $2
        """,
        SEAT_NAMESPACE, seat,
    )
    if row["reserved"]:
        return "seat_address_collision"
    if projects is None:
        projects = await seat_homes.known_projects(conn)
    homes = {seat: row["project"]} if row["seat"] else {}
    return seat_homes.home_refusal(seat, project, homes, projects)


def _known_root_blocks(
    seat: str, project: str, roots: set[str], checking: bool, projects: set[str],
) -> bool:
    if seat not in roots:
        return False
    spelled = seat_homes.spelled_project(seat, projects) if checking else None
    return spelled is None or project_alias.canonical(spelled) != project


async def _seat_mail_history(conn, seat: str, project: str):
    rows = await conn.fetch(
        """
        SELECT claimant, mail_blocked FROM seat_claimants
        WHERE namespace = $1 AND seat = $2 AND project = ANY($3::text[])
        """,
        SEAT_NAMESPACE, seat, project_alias.family(project),
    )
    if len(rows) == 1:
        return rows[0]
    if rows:
        return {"claimant": None, "mail_blocked": True}
    return None


async def _inheritance_claimants(
    conn, family: list[str], seat: str | None = None, *, bare_has_mail=False,
) -> dict[str, str | None]:
    """Map open-mail names to the only non-admin who can inherit each.

    A report-mode block preserves the prior claimant for their return.
    Conflicting family histories cannot establish a single claimant.
    """
    rows = await conn.fetch(
        f"""
        WITH mail AS (
            SELECT $3::text AS seat
            WHERE $3::text IS NOT NULL AND ($6 OR EXISTS (
                SELECT FROM memories WHERE {_OPEN_MAIL}
                  AND (user_id = $3 OR starts_with(user_id, $3 || '@'))
            ))
            UNION ALL
            SELECT DISTINCT split_part(user_id, '@', 1)
            FROM memories WHERE $3::text IS NULL AND {_OPEN_MAIL}
        )
        SELECT m.seat, CASE WHEN count(*) = 1 THEN min(h.claimant) END AS claimant
        FROM mail m
        LEFT JOIN seat_claimants h ON h.namespace = $1 AND h.seat = m.seat
                                  AND h.project = ANY($5::text[])
        WHERE $3::text IS NOT NULL OR h.seat IS NOT NULL OR EXISTS (
            SELECT FROM unnest($5::text[]) AS member
            WHERE starts_with(m.seat, member || '-')
        )
        GROUP BY m.seat
        """,
        INBOX_NAMESPACE, INBOX_SCOPE, seat, INBOX_OPEN, family, bare_has_mail,
    )
    return {row["seat"]: row["claimant"] for row in rows}


async def parked_seats(project: str | None) -> list[dict]:
    if not project or not project.strip():
        return []
    project = project.strip().lower()
    family = project_alias.family(project)
    pool = await get_pool()
    async with pool.acquire() as conn:
        claimants = await _inheritance_claimants(conn, family)
    return [
        {"seat": seat, "claimant": claimants[seat]}
        for seat in sorted(claimants)
        if seat not in family and not any(is_reserved_lane(seat, member) for member in family)
    ]


async def _inheritance_would_be_refused(conn, seat: str, project: str, authz: Decision,
                                        *, bare_has_mail=False) -> bool:
    if authz.admin:
        return False
    claimants = await _inheritance_claimants(
        conn, project_alias.family(project), seat, bare_has_mail=bare_has_mail,
    )
    return seat in claimants and (not authz.name or claimants[seat] != authz.name)


async def _try_insert(conn, seat: str, project: str, meta: dict, *, checking=False) -> bool:
    """Atomically claim a free seat. True if we got it.

    ``ON CONFLICT DO NOTHING`` against the existing
    ``UNIQUE NULLS NOT DISTINCT (namespace, key, scope, user_id, project)``
    serializes claims within the project.
    """
    # The checked path can wait on a flat-name lock after its transaction starts.
    # Record insertion order, rather than the order in which transactions started.
    created_column = ", created_at" if checking else ""
    created_value = ", clock_timestamp()" if checking else ""
    row = await conn.fetchrow(
        f"""
        INSERT INTO memories
            (namespace, key, value, scope, user_id, project,
             tags, tags_search, search_text, embedding, metadata{created_column})
        VALUES ($1, $2, $3, $4, $5, $6, '', '', $3, NULL, $7::jsonb{created_value})
        ON CONFLICT (namespace, key, scope, user_id, project) DO NOTHING
        RETURNING key
        """,
        SEAT_NAMESPACE, f"seat/{seat}", seat, SEAT_SCOPE, SEAT_USER_ID,
        project, json.dumps(meta),
    )
    return row is not None


async def _try_takeover(conn, seat: str, project: str, meta: dict,
                        older_than: datetime, child_id: str | None) -> bool:
    """Take over an abandoned seat. True if we got it.

    The ``last_used_at`` guard in the WHERE clause is what makes this safe under
    concurrency: if the previous holder heartbeats between our read and our
    write, the UPDATE matches zero rows and we move on rather than evicting a
    live session.
    """
    row = await conn.fetchrow(
        """
        UPDATE memories
        SET metadata = $1::jsonb, last_used_at = NOW()
        WHERE namespace = $2 AND scope = $3 AND user_id = $4 AND project = $5
          AND key = $6 AND last_used_at < $7
          AND metadata->>'session_credential_id' IS NOT DISTINCT FROM $8
        RETURNING key
        """,
        json.dumps(meta), SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
        project, f"seat/{seat}", older_than, child_id,
    )
    return row is not None


async def _supersede_presence_exit(
    conn, seat: str, project: str, session_nonce: str | None,
) -> None:
    """Void predecessor exit evidence on this name (SEND-ADVISORY-STALE-1).

    ``farewell_at`` is stamped on ``presence/<seat>``, keyed by NAME. A new
    claim is the occupant change; waiting for the successor's first heartbeat
    left a send-time advisory describing the previous holder. Drop the stamp
    unless it already names THIS incarnation (same-nonce refresh after its
    own goodbye keeps the fact).
    """
    nonce = (session_nonce or "").strip() or None
    await conn.execute(
        """
        UPDATE memories
        SET metadata = COALESCE(metadata, '{}'::jsonb)
                       - 'farewell_at' - 'farewell_nonce'
        WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND key = $4
          AND (
                $5::text IS NULL
                OR COALESCE(metadata->>'farewell_nonce', '') = ''
                OR metadata->>'farewell_nonce' IS DISTINCT FROM $5
              )
        """,
        SEAT_NAMESPACE, PRESENCE_SCOPE, project, f"presence/{seat}", nonce,
    )


def _meta(session_key: str, session_nonce: str | None, provider: str,
          host: str | None, superseded: list[str] | None = None,
          runtime: bool = False, preferred: str | None = None,
          claimant: str | None = None, inherited_mail_blocked: bool = False,
          assigned_by: str | None = None, granted_at: str | None = None,
          claimant_principal_id: str | None = None) -> dict:
    return {
        "kind": "seat",
        **({"granted_at": granted_at} if granted_at else {}),
        **({"assigned_by": assigned_by} if assigned_by else {}),
        **({"claimant_principal": claimant} if claimant else {}),
        **({"claimant_principal_id": claimant_principal_id} if claimant_principal_id else {}),
        **({"inherited_mail_blocked": True} if inherited_mail_blocked else {}),
        "session_key": session_key,
        "session_nonce": session_nonce,
        "provider": provider,
        "host": host,
        # ADDR-REG: the name this claim ASKED for, recorded on the granted row
        # so the register can serve "wanted projalpha-app-grok, got grok-6"
        # instead of losing the request the moment the claim response scrolls
        # by. None on rows written before the field existed means UNRECORDED —
        # a consumer must never render it as "no preference".
        "preferred_seat": preferred,
        "claimed_at": datetime.now(timezone.utc).isoformat(),
        # THE ONE-WAY DOOR (SEAT-9). Nonces that have been displaced from this
        # seat. A claim bearing one of these never gets the seat back — see
        # seat_claim for why a dying predecessor makes that necessary.
        "superseded_nonces": list(superseded or [])[-MAX_SUPERSEDED_NONCES:],
        # ID-2: this seat name was chosen DELIBERATELY at runtime
        # (memory_take_seat), not allocated. Continuity must prefer it over
        # any lower-ordinal row the same session still holds — the seat the
        # session is ACTUALLY on is the fact continuity exists to return.
        "runtime": runtime,
    }


_CLAIM_ROWS = """
    SELECT key, metadata, last_used_at{created} FROM memories
    WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND project = $4
      AND metadata->>'session_key' = $5
"""


async def _claim_rows(conn, project: str, session_key: str, *, checking: bool, lock=False):
    query = _CLAIM_ROWS.format(created=", created_at" if checking else "")
    if lock:
        query += " ORDER BY key FOR UPDATE"
    return await conn.fetch(query, SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, session_key)


async def _claim_occupancy(conn, project, session_key, binding_project, *, checking):
    """View the slot credential and its occupancy in one statement."""
    query = _CLAIM_ROWS.format(created=", created_at" if checking else "")
    child_query = session_credentials._SLOT_CHILD.format(project="$6", slot="$5")
    rows = await conn.fetch(
        f"""
        SELECT occupants.*, child.id AS child_id, child.parent_key_id, child.principal_id,
               child.bound_seat, child.bound_nonce, child.bound_session_key
        FROM (VALUES (1)) AS slot(anchor)
        LEFT JOIN LATERAL ({child_query} LIMIT 1) child ON true
        LEFT JOIN LATERAL ({query}) occupants ON true
        """,
        SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, session_key, binding_project,
    )
    first = rows[0]
    child = None
    if first["child_id"] is not None:
        child = {
            field: first[field] for field in
            ("parent_key_id", "principal_id", "bound_seat", "bound_nonce", "bound_session_key")
        }
        child["id"] = first["child_id"]
    return child, [row for row in rows if row["key"] is not None]


async def _lock_session_occupancy(conn, project, session_key, rows, extra_seats=()):
    seats = [row["key"].removeprefix("seat/") for row in rows]
    await lock_names(conn, "seat", [*seats, *extra_seats])
    return await _claim_rows(conn, project, session_key, checking=True, lock=True)


def _occupancy_children(rows):
    return {
        UUID(child)
        for row in rows
        if (child := _md(row).get("session_credential_id")) is not None
    }


async def _prelock_occupancy_children(conn, ids):
    if ids:
        await conn.fetch(
            "SELECT id FROM principal_keys WHERE id = ANY($1::uuid[]) ORDER BY id FOR NO KEY UPDATE",
            sorted(ids),
        )


def _session_occupancy_live(row, cutoff):
    return row["last_used_at"] > cutoff and not _cert_is_for_this_occupant(row, exact_nonce=True)


def _supersede_nonce_history(rows, bound, successor_nonce):
    # Read the other rows oldest first and give the bound predecessor priority.
    others = sorted(
        (row for row in rows if row["key"] != bound["key"]),
        key=lambda row: (row["last_used_at"], row["key"]),
    )
    history = []
    for row in [*others, bound]:
        meta = _md(row)
        history.extend(meta.get("superseded_nonces") or [])
        if meta.get("session_nonce"):
            history.append(meta["session_nonce"])
    newest_first = dict.fromkeys(nonce for nonce in reversed(history) if nonce != successor_nonce)
    return list(reversed(newest_first))


async def _retire_session_occupancy(conn, row, project, session_key, displaced):
    """Park a superseded name with open mail. Delete its row otherwise."""
    old = row["key"].removeprefix("seat/")
    if await _superseded_address_holds_mail(conn, old):
        await conn.execute(
            """
            UPDATE memories
            SET metadata = (metadata - ARRAY['session_credential_id', 'session_parent_key_id',
                                             'session_key', 'granted_at', 'claimed_at'])
                || jsonb_build_object('superseded_nonces', $7::jsonb)
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND project = $4 AND key = $5 AND metadata->>'session_key' = $6
            """,
            SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, row["key"], session_key,
            json.dumps(displaced[-MAX_SUPERSEDED_NONCES:]),
        )
    else:
        await conn.execute(
            """
            DELETE FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND project = $4 AND key = $5 AND metadata->>'session_key' = $6
            """,
            SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, row["key"], session_key,
        )


def _check_session_successor(meta, principal, parent_id, nonce):
    if (meta.get("session_parent_key_id") not in (None, str(parent_id))
            or meta.get("claimant_principal") not in (None, principal["name"])
            or nonce in (meta.get("superseded_nonces") or [])):
        raise session_credentials.refusal("session_key_occupancy_held", 409)


async def prepare_session_mint(conn, parent, principal, project, session_key, nonce):
    child = await session_credentials.slot_claimed_child(conn, project, session_key)
    if child and (nonce is None or child["parent_key_id"] != parent["id"]
                  or child["principal_id"] != parent["principal_id"]):
        raise session_credentials.refusal("session_key_occupancy_held", 409)
    rows = await _claim_rows(conn, project, session_key, checking=True)
    if rows:
        rows = await _lock_session_occupancy(conn, project, session_key, rows)
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=SEAT_LIVE_SECONDS)
    takeover = None
    for row in rows:
        meta = _md(row)
        if nonce is not None or meta.get("session_parent_key_id"):
            _check_session_successor(meta, principal, parent["id"], nonce)
        if (nonce is not None and nonce != meta.get("session_nonce")
                and _session_occupancy_live(row, cutoff)):
            raise session_credentials.refusal("session_key_occupancy_held", 409)
        if child:
            if (row["key"] == f"seat/{child['bound_seat']}"
                    and meta.get("session_credential_id") == str(child["id"])
                    and meta.get("session_nonce") == child["bound_nonce"]):
                takeover = row
        elif (takeover is None and nonce is not None and nonce != meta.get("session_nonce")
              and meta.get("session_parent_key_id") == str(parent["id"])):
            takeover = row
    if child and (takeover is None or nonce == child["bound_nonce"]):
        raise session_credentials.refusal("session_key_occupancy_held", 409)
    if takeover is None:
        return

    # Advance the nonce at mint so a delayed beat cannot block the matching
    # child claim between transactions.
    meta = _md(takeover)
    superseded = [*(meta.get("superseded_nonces") or []), meta["session_nonce"]]
    if child:
        await session_credentials.set_revocation_actor(conn, principal["name"], "stale_takeover")
    else:
        await session_credentials.audit_stale_takeover(conn, principal, takeover["key"].removeprefix("seat/"))
    await conn.execute(
        """
        UPDATE memories
        SET metadata = (metadata - ARRAY['session_credential_id', 'granted_at', 'claimed_at',
                                         'death_certified', 'death_certified_at', 'death_certified_nonce'])
            || jsonb_build_object('session_nonce', $6::text, 'superseded_nonces', $7::jsonb)
        WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND project = $4 AND key = $5
        """,
        SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, takeover["key"], nonce,
        json.dumps(superseded[-MAX_SUPERSEDED_NONCES:]),
    )


async def _seat_holder(conn, project: str, seat: str):
    return await conn.fetchrow(
        """
        SELECT metadata, last_used_at, created_at FROM memories
        WHERE namespace = $1 AND scope = $2 AND user_id = $3
          AND project = $4 AND key = $5
        """,
        SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, f"seat/{seat}",
    )


_LOCKED_CANDIDATE_FACTS = f"""
    WITH root AS MATERIALIZED (
        SELECT EXISTS (SELECT 1 FROM memories WHERE {_KNOWN_ROOTS} AND project = $4) AS present
    )
    SELECT occupant.metadata, occupant.last_used_at, occupant.created_at,
           presence.last_used_at AS presence_at, presence.metadata AS presence_meta,
           root.present AS root,
           CASE WHEN root.present AND $9 THEN false ELSE
               EXISTS (SELECT 1 FROM memories
                       WHERE {_open_mail_filter("$6", "$7", "$8")} AND user_id = $4)
           END AS holds_mail
    FROM root
    LEFT JOIN memories occupant
      ON NOT (root.present AND $9)
     AND occupant.namespace = $1 AND occupant.scope = 'seat' AND occupant.user_id = $3
     AND occupant.project = $2 AND occupant.key = 'seat/' || $4
    LEFT JOIN memories presence
      ON NOT (root.present AND $9)
     AND presence.namespace = $1 AND presence.scope = $5 AND presence.user_id = $2
     AND presence.key = 'presence/' || $4
"""


async def _locked_candidate_facts(conn, seat, project, nonce, *, probe_root_first):
    facts = await conn.fetch(
        _LOCKED_CANDIDATE_FACTS, SEAT_NAMESPACE, project, SEAT_USER_ID, seat,
        PRESENCE_SCOPE, INBOX_NAMESPACE, INBOX_SCOPE, INBOX_OPEN, probe_root_first,
    )
    first = facts[0]
    occupant = first if first["created_at"] is not None else None
    now = datetime.now(timezone.utc)
    fresh = [
        {"seat": seat, "last_used_at": row["presence_at"], "metadata": row["presence_meta"]}
        for row in facts
        if row["presence_at"] is not None
        and (now - row["presence_at"]).total_seconds() < SEAT_LIVE_SECONDS
    ]
    breathing = bool(_breathing_seats(fresh, now, nonce))
    return occupant, first["root"] and seat not in SEAT_EXEMPT_IDENTITIES, first["holds_mail"], breathing, bool(fresh)



def _assignment_conflict(seat: str, row) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "reason": "assigned_seat_held",
        "seat": seat,
        "session_key_short": (_md(row).get("session_key") or "")[:8] or None,
        "last_beat": row["last_used_at"].isoformat() if row else None,
    })


class _ClaimPlanChanged(Exception):
    """A newly bound child requires a fresh credential lock plan."""


def _require_prelocked(rows, credential_ids):
    if _occupancy_children(rows) - credential_ids:
        raise _ClaimPlanChanged


async def seat_claim(
    session_key: str,
    project: str,
    provider: str,
    session_nonce: str | None = None,
    host: str | None = None,
    preferred_seat: str | None = None,
    runtime_seat: bool = False,
    authz: Decision | None = None,
    assigned_by: str | None = None,
    principal: dict | None = None,
    credential=None,
    role_grant=None,
) -> dict:
    for _ in range(2):
        try:
            return await _seat_claim(
                session_key, project, provider, session_nonce, host, preferred_seat,
                runtime_seat, authz, assigned_by, principal, credential, role_grant,
            )
        except _ClaimPlanChanged:
            continue
    raise session_credentials.refusal("session_key_occupancy_held", 409)


async def _seat_claim(
    session_key: str,
    project: str,
    provider: str,
    session_nonce: str | None = None,
    host: str | None = None,
    preferred_seat: str | None = None,
    runtime_seat: bool = False,
    authz: Decision | None = None,
    assigned_by: str | None = None,
    principal: dict | None = None,
    credential=None,
    role_grant=None,
) -> dict:
    """Allocate (or re-confirm) this session's unique inbox address.

    Idempotent on ``session_key``: a bridge restart or a harness respawn
    re-claims the SAME seat instead of burning an ordinal, so a session's
    address never changes underneath it or its watcher.

    That idempotency is now unconditional (SEAT-9, newest-wins) and is
    protected by a one-way door rather than by a liveness window — a process
    displaced from a seat can never take it back. Both rules are explained at
    the point of decision below.

    ``runtime_seat=True`` (ID-2) declares that ``preferred_seat`` was chosen
    DELIBERATELY mid-session (memory_take_seat), not resolved from launch
    config — so continuity must MOVE the registration to it rather than
    answer with the seat it already holds. Without this, the registry and the
    tool fought: take_seat moved the bridge, the next heartbeat's claim
    returned the old seat, and the bridge reverted the file the agent had
    just written — two mechanisms answering "who is this session", the loser
    never told. Registering was Projalpha's call and the right one: a silent
    split is worse than either consistent outcome, and after registration
    continuity returns the seat the session is ACTUALLY on. If the requested
    name is unavailable the claim REFUSES loudly (seat + warning) instead of
    quietly keeping the old name — the caller reverts to the granted seat and
    surfaces the refusal, so both outcomes are consistent and told.

    Returns ``{seat, is_new, reclaimed_from, warning, renamed_from}``.
    """
    project = (project or "").strip().lower()
    requested_project = project
    preferred = (preferred_seat or "").strip().lower() or None
    checking = bool(authz and authz.checking)
    if checking:
        if not seat_homes.PROVIDER_TOKEN.fullmatch(provider or ""):
            authz.refuse("provider-not-single-token", preferred, site="claim.provider")
        project = project_alias.canonical(project)
    provider = (provider or "").strip().lower() or "unknown"
    lane_provider = seat_homes.lane_provider(provider)
    protect_bindings = settings.session_keys == "on"
    keys_enabled = settings.session_keys_enabled_for(principal, session_key)
    binding = keys_enabled and credential is not None
    # The directory needs the stable principal ID even for claims that do not
    # attest ownership for inbox authorization.
    claimant_principal_id = (principal or (authz.principal if authz else None) or {}).get("id")
    if credential is not None and credential.kind == "session" and not keys_enabled:
        raise session_credentials.refusal("session_keys_disabled")
    from server.services.smoke_gate import refuse_mutation
    smoke = refuse_mutation(
        principal, "claim",
        project=requested_project, seat=preferred,
        session_key=(session_key or "").strip().lower(),
        nonce=session_nonce,
    )
    if keys_enabled:
        project = project_alias.canonical(project)
    if smoke is not None:
        if role_grant or runtime_seat or assigned_by:
            raise session_credentials.refusal("smoke_session_restricted")
        if (provider or "").strip().lower() != "smoke":
            raise session_credentials.refusal("smoke_session_restricted")
        session_nonce = (session_nonce or "").strip()
    if binding:
        session_nonce = (session_nonce or "").strip()
        if not session_nonce or len(session_nonce) > MAX_ADDR:
            raise session_credentials.refusal("session_key_nonce_required", 422)
        if principal["is_admin"]:
            raise session_credentials.refusal("session_key_privileged_principal")

    # Deliberate role-sharing stays shared. ``admin`` is one identity worn by
    # maintenance sessions on several boxes on purpose; allocating them apart
    # would "fix" something that is not broken.
    if role_grant and not binding:
        raise session_credentials.refusal("role_holder_invalid")
    if preferred in SEAT_EXEMPT_IDENTITIES or project in SEAT_EXEMPT_IDENTITIES:
        if binding:
            raise session_credentials.refusal("session_key_unbindable_seat", 409)
        return {
            "seat": preferred or project,
            "is_new": False,
            "reclaimed_from": None,
            "warning": None,
        }

    intent = _claim_intent(project, provider, preferred, assigned_by, runtime_seat)
    preferred, assigned_seat, runtime_seat = intent.preferred, intent.assigned, intent.deliberate
    candidates = intent.candidate_names(project, lane_provider)
    if smoke is not None:
        preferred = assigned_seat = smoke["seat"]
        runtime_seat = False
        candidates = [smoke["seat"]]
    locks_claim = bool(checking or assigned_seat or protect_bindings)

    now = datetime.now(timezone.utc)
    live_cutoff = now - timedelta(seconds=SEAT_LIVE_SECONDS)
    grace_cutoff = now - timedelta(seconds=SEAT_GRACE_SECONDS)

    pool = await get_pool()
    async with pool.acquire() as conn, AsyncExitStack() as transaction:
        # Census is best-effort and finishes before any claim lock is held.
        inventory = _ClaimInventory(set(), set())
        try:
            bound_refresh = binding and credential.kind == "session" and principal.get("bound_seat")
            if smoke is not None:
                inventory = _ClaimInventory(set(), set())
            elif not bound_refresh:
                inventory = await _discover_allocation(
                    conn, candidates, project, session_nonce, session_key,
                )
            else:
                await conn.execute(_NOTE_CLAIM_PROJECT, SEAT_NAMESPACE, project, SEAT_USER_ID)
        except Exception:
            pass
        # Turning session keys off can leave a bound projection in place.
        locks_claim = locks_claim or bool(inventory.children)
        if locks_claim:
            await transaction.enter_async_context(conn.transaction())
            if role_grant:
                await project_alias.lock_role_project_rewrite(conn)
                await transaction.enter_async_context(project_alias.snapshot(conn))
                if project_alias.canonical(project) != project:
                    raise session_credentials.refusal("role_project_changed", 409)
            if protect_bindings:
                binding_project = project_alias.canonical(project)
                await session_credentials.lock_project(conn, binding_project)
            await lock_names(conn, "session", [json.dumps([project, session_key])])
        if smoke is not None:
            await lock_names(conn, "seat", [smoke["seat"]])
            occupied_rows = await conn.fetch(
                """
                SELECT project, metadata FROM memories
                WHERE namespace = $1 AND scope = 'seat' AND user_id = 'global'
                  AND key = $2
                FOR UPDATE
                """,
                SEAT_NAMESPACE, f"seat/{smoke['seat']}",
            )
            caller = (principal or {}).get("name")
            for occupied in occupied_rows:
                meta = occupied["metadata"] or {}
                if isinstance(meta, str):
                    meta = json.loads(meta)
                same = (
                    occupied["project"] == smoke["project"]
                    and meta.get("session_key") == session_key
                    and meta.get("session_nonce") == session_nonce
                    and meta.get("claimant_principal") == caller
                    and caller
                )
                if not same:
                    raise session_credentials.refusal("smoke_seat_collision", 409)
        key = None
        if binding:
            key = await session_credentials.lock_principal(conn, credential, principal, SEAT_NAMESPACE)
            if role_grant:
                person = await role_mail.verify_grant(
                    conn, role_grant, principal, key, SEAT_NAMESPACE, project, session_key, session_nonce,
                )
            await session_credentials.set_revocation_actor(conn, principal["name"], "displaced")
            if key["kind"] == "session":
                bound_nonce = key["bound_nonce"]
                if ((project, session_key) != (key["bound_project"], key["bound_session_key"])
                        or (bound_nonce != session_nonce and (assigned_by or bound_nonce is not None))):
                    raise session_credentials.refusal("session_key_binding_mismatch")
                if key["claimed_at"] is not None:
                    result = await _refresh_bound_claim(
                        conn, key, project, session_nonce, preferred,
                        runtime_seat or bool(assigned_seat), authz,
                    )
                    if role_grant:
                        result["assigned_role"] = role_grant.role
                    return result
        claimed_child = None
        takeover_seat = None
        superseded_row = None
        displaced = []
        if protect_bindings:
            claimed_child, held_rows = await _claim_occupancy(
                conn, project, session_key, binding_project, checking=checking or keys_enabled,
            )
            if claimed_child:
                if (key is None or key["kind"] != "machine"
                        or claimed_child["parent_key_id"] != key["id"]
                        or claimed_child["principal_id"] != key["principal_id"]):
                    raise session_credentials.refusal("session_key_occupancy_held", 409)
                if claimed_child["bound_nonce"] == session_nonce:
                    result = await _refresh_bound_claim(
                        conn, claimed_child, project, session_nonce, preferred,
                        runtime_seat or bool(assigned_seat), authz,
                    )
                    if authz:
                        authz.observe_session("session_credential_missing")
                    return result
        projects = await seat_homes.known_projects(conn) if checking else None
        exact_nonce = bool(authz and authz.mode == "enforce")
        # Root reservation is a hard gate even in report mode.
        root_projects = projects if exact_nonce else set()
        # 1. Continuity: do I already hold a seat in this project?
        #
        # session_key means CONTINUITY, (key, nonce) means IDENTITY. A claim
        # bearing a known key but a different nonce while the holder is still
        # LIVE is not a restart — it is two processes sharing one key, which is
        # the very collision this registry exists to prevent. Blessing it would
        # reintroduce the bug with the server's endorsement, so that case falls
        # through to allocation and is reported.
        #
        # This lookup MUST consider every row sharing the key, in a stable
        # order. It used to be a bare ``fetchrow`` with no ORDER BY over a
        # predicate that is not unique, which meant a session with more than one
        # seat row got an ARBITRARY one of them — a different one from call to
        # call, as UPDATEs moved tuples around the heap. That produced two
        # distinct live failures (2026-07-26, reproduced on a scratch project):
        #
        #   RUNAWAY (nonce differs): the lookup kept finding the predecessor's
        #   row and never the row this process had just been given, so EVERY
        #   heartbeat fell through to allocation and burned a fresh ordinal —
        #   -3, -4, -5 … on identical input.
        #
        #   OSCILLATION (nonce matches): with two rows carrying one key and one
        #   nonce, whichever row came back was kept — so a running session's
        #   address flipped between them mid-session, and its bridge, its
        #   watcher and its replies each reported a different identity.
        #
        # So: read them all, prefer the row THIS PROCESS holds, and otherwise
        # take the lowest ordinal. Same input, same seat, always.
        if not protect_bindings:
            held_rows = await _claim_rows(conn, project, session_key, checking=checking or keys_enabled)
        if (protect_bindings and not binding
                and any(_md(row).get("session_parent_key_id") for row in held_rows)):
            raise session_credentials.refusal("session_key_occupancy_held", 409)
        credential_ids = inventory.children | _occupancy_children(held_rows)
        if claimed_child:
            credential_ids.add(claimed_child["id"])
        if key:
            credential_ids.add(key["id"])
        if credential_ids and not locks_claim:
            raise _ClaimPlanChanged
        await _prelock_occupancy_children(conn, credential_ids - ({key["id"]} if key else set()))
        if binding:
            if held_rows:
                held_rows = await _lock_session_occupancy(
                    conn, project, session_key, held_rows,
                    [preferred] if preferred and (runtime_seat or assigned_seat) else (),
                )
                _require_prelocked(held_rows, credential_ids)
            parent_id = key["parent_key_id"] if key["kind"] == "session" else key["id"]
            live_cutoff = datetime.now(timezone.utc) - timedelta(seconds=SEAT_LIVE_SECONDS)
            for row in held_rows:
                meta = _md(row)
                _check_session_successor(meta, principal, parent_id, session_nonce)
                prior_nonce = meta.get("session_nonce")
                row_seat = row["key"].removeprefix("seat/")
                if meta.get("session_parent_key_id") and not claimed_child:
                    takeover_seat = row_seat
                if (meta.get("session_credential_id") and prior_nonce == session_nonce) or (
                    _session_occupancy_live(row, live_cutoff) and (
                        prior_nonce != session_nonce
                        or (runtime_seat and preferred != row_seat)
                        or (assigned_seat and assigned_seat != row_seat)
                    )
                ):
                    raise session_credentials.refusal("session_key_occupancy_held", 409)
            if claimed_child:
                takeover_seat = claimed_child["bound_seat"]
                if not any(row["key"] == f"seat/{takeover_seat}"
                           and _md(row).get("session_credential_id") == str(claimed_child["id"])
                           for row in held_rows):
                    raise session_credentials.refusal("session_key_occupancy_held", 409)
                await session_credentials.set_revocation_actor(conn, principal["name"], "stale_takeover")
            if takeover_seat and preferred and (runtime_seat or assigned_seat) and preferred != takeover_seat:
                # A launcher slot key names the slot, not a launch. Only a parent
                # machine key with an assigned seat, a new nonce, an aged bound
                # child row, and a free assignment may supersede. Runtime reseats
                # and every other mismatch keep session_key_reseat_forbidden.
                bound = next((row for row in held_rows if row["key"] == f"seat/{takeover_seat}"), None)
                bound_meta = _md(bound) if bound else {}
                credential_id = bound_meta.get("session_credential_id")
                if not (
                    key["kind"] == "machine"
                    and assigned_seat
                    and bound is not None
                    and bound_meta.get("session_nonce") != session_nonce
                    and credential_id
                    and claimed_child
                    and str(claimed_child["id"]) == str(credential_id)
                    and bound["last_used_at"] < live_cutoff
                ):
                    raise session_credentials.refusal("session_key_reseat_forbidden", 409)
                # _lock_session_occupancy already holds the flat destination lock.
                destination_exists = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM memories
                        WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND key = $4
                    )
                    """,
                    SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, f"seat/{assigned_seat}",
                )
                if destination_exists:
                    raise session_credentials.refusal("session_key_reseat_forbidden", 409)
                await conn.execute(
                    """
                    UPDATE principal_keys
                    SET active = false
                    WHERE id = $1 AND kind = 'session' AND active
                    """,
                    claimed_child["id"],
                )
                displaced = _supersede_nonce_history(held_rows, bound, session_nonce)
                superseded_row = bound
                # Retirement handles qualified mail before removing the old binding.
                held_rows = [row for row in held_rows if row["key"] != bound["key"]]
                takeover_seat = None

        async def finish_binding(result):
            if superseded_row is not None:
                await _retire_session_occupancy(conn, superseded_row, project, session_key, displaced)
            if key is None:
                return result
            child = key
            if key["kind"] == "machine":
                child, result["raw_token"] = await session_credentials.mint_pending(
                    conn, key, principal, SEAT_NAMESPACE, project, session_key,
                )
            await session_credentials.bind(conn, child, principal, SEAT_NAMESPACE, result["seat"], session_nonce)
            if role_grant:
                await role_mail.record_grant(
                    conn, role_grant, person, principal, child, SEAT_NAMESPACE, project,
                    result["seat"], session_nonce,
                )
                result["assigned_role"] = role_grant.role
            return result

        previous = []
        target = f"seat/{assigned_seat}" if assigned_seat else None
        if assigned_seat and smoke is None:
            # Only the assigned name can reconnect. Keep the other names locked
            # with the target and retire them only if the assignment succeeds.
            previous = [row for row in held_rows if row["key"] != target]
            held_rows = [row for row in held_rows if row["key"] == target]
        previous_names = [row["key"].removeprefix("seat/") for row in previous]
        if assigned_seat and not checking:
            # Crossed restarts share seat names but hold different session locks.
            # Use the same lock order as checking-mode seat_attempt before writing.
            await lock_names(conn, "seat", [assigned_seat, *previous_names])
        if superseded_row is None:
            for row in previous:
                prior = _md(row)
                displaced.extend(prior.get("superseded_nonces") or [])
                old_nonce = prior.get("session_nonce")
                if session_nonce and old_nonce and old_nonce != session_nonce:
                    displaced.append(old_nonce)

        async def finish_grant(seat, moved_from):
            await _supersede_presence_exit(conn, seat, project, session_nonce)
            for row in moved_from:
                old = row["key"].removeprefix("seat/")
                if checking and assigned_seat:
                    reason = await _claim_home_refusal(conn, old, project)
                    if reason and authz.refuse(reason, old, site="claim.leftover_home", partial=True):
                        continue
                    claimant = _md(row).get("claimant_principal")
                    if not authz.admin and claimant is not None and claimant != authz.name:
                        if authz.refuse(
                            "seat_claimant_required", old,
                            site="claim.finish_grant", partial=True,
                        ):
                            continue
                # ID-2 / R8: a name with undelivered mail ages out in place.
                if await _address_holds_mail(conn, old):
                    continue
                await conn.execute(
                    """
                    DELETE FROM memories
                    WHERE namespace = $1 AND scope = $2 AND user_id = $3
                      AND project = $4 AND key = $5 AND metadata->>'session_key' = $6
                    """,
                    SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, row["key"], session_key,
                )

        # A lane_reserved notice (set above) rides the same warning channel
        # every claim consumer already renders — no new field, degraded-loud.
        warning = intent.lane_notice
        if held_rows:
            held_names = [row["key"].removeprefix("seat/") for row in held_rows]
            if runtime_seat and preferred:
                held_names.append(preferred)
            async with seat_attempt(conn, authz, held_names + previous_names) as keep:
                if checking:
                    refreshed = await _claim_rows(conn, project, session_key, checking=True)
                    _require_prelocked(refreshed, credential_ids)
                    held_rows = []
                    for row in refreshed:
                        if assigned_seat and row["key"] != target:
                            continue
                        name = row["key"].removeprefix("seat/")
                        reason = await _claim_home_refusal(conn, name, project, projects)
                        if reason and authz.refuse(reason, name, site="claim.held_home", partial=True):
                            continue
                        held_rows.append(row)
                if takeover_seat:
                    held_rows = [row for row in held_rows if row["key"] == f"seat/{takeover_seat}"]
                    if not held_rows:
                        raise session_credentials.refusal("session_key_occupancy_held", 409)
                if held_rows:
                        base = f"{project}-{lane_provider}"
                        # A runtime-taken seat outranks any allocated row this session
                        # still holds (ID-2): _seat_ordinal sorts non-base names LAST, so
                        # without this a renamed session's next claim would find its old
                        # ordinal first and hand the old name back — the revert loop this
                        # flag exists to end.
                        ordered = sorted(
                            held_rows,
                            key=lambda r: (not _md(r).get("runtime"),
                                           _seat_ordinal(r["key"].removeprefix("seat/"), base),
                                           r["key"]),
                        )
                        mine = [
                            r for r in ordered
                            if session_nonce and _md(r).get("session_nonce") == session_nonce
                        ]
                        held = mine[0] if mine else ordered[0]
                        held_md = _md(held)
                        held_nonce = held_md.get("session_nonce")
                        held_seat = held["key"].removeprefix("seat/")
                        claimant = held_md.get("claimant_principal")
                        # A legacy row can only be attested by its live occupant, using
                        # both stored credentials. Provider and naming patterns prove nothing.
                        legacy_attested = (
                            not claimant and bool(session_nonce) and held_nonce == session_nonce
                            and held["last_used_at"] > live_cutoff
                            and not _cert_is_for_this_occupant(held, exact_nonce=exact_nonce)
                        )
                        caller = (
                            principal["name"] if (smoke or binding)
                            else (authz.name if checking else None)
                        )
                        owns_held = bool(caller and (claimant == caller or legacy_attested))
                        if authz and authz.checking and not authz.admin and not owns_held:
                            authz.refuse("seat_claimant_required", held_seat, site="claim.continuity")
                        held_mail_block = checking and bool(held_md.get("inherited_mail_blocked"))
                        if checking:
                            history = await _seat_mail_history(conn, held_seat, project)
                            if history and (history["mail_blocked"] or
                                            (not claimant and history["claimant"] not in (None, caller))):
                                held_mail_block = True
                        superseded = displaced + list(held_md.get("superseded_nonces") or [])
                        same_process = (
                            bool(mine)
                            or not session_nonce
                            or not held_nonce
                            or held_nonce == session_nonce
                        )

                        # THE ONE-WAY DOOR. A nonce displaced from this seat NEVER regains
                        # it. This is what makes newest-wins safe rather than a race.
                        #
                        # A launcher restarting a session does not wait for the old process
                        # to finish dying — Projalpha's grok path kills a tmux session and
                        # starts the replacement with zero wait, so the predecessor may
                        # still be exiting while the successor claims. Without this, the
                        # dying process's LAST heartbeat would take the address back off
                        # the successor that had just been given it: a failure that strikes
                        # at random, which is worse than the predictable one it replaces.
                        #
                        # With the door, the dying tail is harmless by construction rather
                        # than by timing. It falls through to allocation, gets an ordinal
                        # it will never use, and that row ages out.
                        door_closed = (
                            bool(session_nonce) and not mine and session_nonce in superseded
                        )

                        if door_closed:
                            warning = (
                                f"seat {held['key'].removeprefix('seat/')!r} was already "
                                f"handed to a newer process for session_key "
                                f"{session_key!r}; this process was displaced and cannot "
                                f"reclaim it. Allocating a separate seat."
                            )
                        else:
                            # NEWEST-WINS. A claim on a known session_key is the same
                            # LOGICAL session returning, so it gets its address back —
                            # whether or not the previous holder still looks live.
                            #
                            # This deliberately replaces the older rule, which treated a
                            # new nonce on a live-looking holder as two rival sessions and
                            # exiled the newcomer to an ordinal. That guard defended
                            # against a launcher handing one key to two concurrent
                            # workers — a class the key scheme now prevents by
                            # construction, since session_key derives from the tmux slot
                            # (or ppid + parent start time) and two live workers cannot
                            # share a slot except while one is tearing down. It was
                            # charging a certain, frequent, user-visible breakage on every
                            # respawn to defend a case that can no longer arise, and it
                            # sent a huddle invitation to two dead mailboxes on
                            # 2026-07-26 to prove it.
                            seat = held["key"].removeprefix("seat/")
                            if not same_process and held_nonce:
                                superseded.append(held_nonce)
                            held_runtime = bool(held_md.get("runtime"))
                            if legacy_attested and caller:
                                held_md["claimant_principal"] = caller
                                if held_mail_block:
                                    held_md["inherited_mail_blocked"] = True
                                await conn.execute(
                                    """
                                    UPDATE memories
                                    SET metadata = $5::jsonb
                                    WHERE namespace = $1 AND scope = $2
                                      AND project = $3 AND key = $4
                                    """,
                                    SEAT_NAMESPACE, SEAT_SCOPE, project, held["key"],
                                    json.dumps(held_md),
                                )
                                logger.info("seat_claimant_recorded seat=%r principal=%r",
                                            held_seat, caller)

                            # ID-2 RE-SEAT: a runtime-declared name that differs from the
                            # held seat MOVES the registration instead of losing to it.
                            # Same-process only — a successor inheriting a key does not
                            # inherit its predecessor's in-flight rename request.
                            if (runtime_seat and preferred and preferred != seat
                                    and same_process):
                                # LANE-1 + Step 9: a deliberate rename onto a lane OR a
                                # known project ROOT is REFUSED loudly (exact-or-refused
                                # already governs take_seat; reserved strings are never
                                # grantable, whatever their row state). Roots checked
                                # against the full known set — registered or observed —
                                # per the audit amendment.
                                if (is_reserved_lane(preferred, project)
                                        or is_reserved_root(preferred, project)
                                        or _known_root_blocks(
                                            preferred, project, await _fetch_known_roots(conn), checking,
                                            root_projects,
                                        )):
                                    # Prefixes are shipped strings (WIRE-1: deployed
                                    # readers may match them) — lanes keep the exact
                                    # prefix that shipped; roots get their own.
                                    if is_reserved_lane(preferred, project):
                                        prefix, kind = ("lane_reserved",
                                                        "a lane (immortal mailbox)")
                                    else:
                                        prefix, kind = ("root_reserved",
                                                        "a project root (channel)")
                                    keep()
                                    return {"seat": seat, "is_new": False,
                                            "reclaimed_from": None,
                                            "warning": (
                                                f"{prefix}: {preferred!r} is {kind}, "
                                                f"not a takeable seat; still registered "
                                                f"as {seat!r}. Pick a different name, "
                                                f"or keep this one."
                                            ),
                                            "renamed_from": None}
                                # The taken name IS the ask — record it, or the move
                                # erases the row's grant-time preference and the register
                                # reads a deliberate rename as UNRECORDED (measured live
                                # 2026-08-18: projalpha-app-grok's moved row lost it).
                                new_meta = _meta(session_key, session_nonce, provider,
                                                 host, superseded, runtime=True,
                                                 preferred=preferred, claimant=caller,
                                                 claimant_principal_id=claimant_principal_id)
                                blocked = False
                                report_mail_block = False
                                if authz and authz.checking:
                                    reason = await _claim_home_refusal(conn, preferred, project, projects)
                                    if reason:
                                        blocked = authz.refuse(
                                            reason, preferred,
                                            site="claim.rename_home", partial=True,
                                        )
                                    if await _inheritance_would_be_refused(conn, preferred, project, authz):
                                        refuse_inheritance = authz.refuse(
                                            "seat_claimant_required", preferred,
                                            site="claim.rename_inheritance", partial=True,
                                        )
                                        blocked |= refuse_inheritance
                                        report_mail_block = not refuse_inheritance
                                        if report_mail_block:
                                            new_meta["inherited_mail_blocked"] = True
                                moved = not blocked and await _try_insert(
                                    conn, preferred, project, new_meta, checking=checking,
                                )
                                if not moved and not blocked:
                                    # The name exists. Ours already (a prior re-seat, a
                                    # race with our own heartbeat) → refresh it and treat
                                    # as moved. Anyone else's → refuse; never evict for a
                                    # rename, whatever its age — allocation's reclaim
                                    # rules exist for allocation, and a deliberate rename
                                    # can simply pick another name.
                                    other = await conn.fetchrow(
                                        """
                                        SELECT metadata FROM memories
                                        WHERE namespace = $1 AND scope = $2 AND user_id = $3
                                          AND project = $4 AND key = $5
                                        """,
                                        SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
                                        project, f"seat/{preferred}",
                                    )
                                    if (other is not None and _md(other).get("session_key") == session_key
                                            and not (keys_enabled and _md(other).get("session_credential_id"))):
                                        if (authz and authz.checking and not authz.admin
                                                and _md(other).get("claimant_principal") != caller):
                                            authz.refuse(
                                                "seat_claimant_required", preferred,
                                                site="claim.rename_claimant",
                                            )
                                        _require_prelocked([other], credential_ids)
                                        await conn.execute(
                                            """
                                            UPDATE memories
                                            SET metadata = $1::jsonb, last_used_at = NOW()
                                            WHERE namespace = $2 AND scope = $3
                                              AND user_id = $4 AND project = $5 AND key = $6
                                            """,
                                            json.dumps(new_meta),
                                            SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
                                            project, f"seat/{preferred}",
                                        )
                                        moved = True
                                if moved:
                                    await seat_homes.record_grant(conn, preferred, project, projects)
                                    await finish_grant(preferred, [held])
                                    if report_mail_block:
                                        authz.record_seat_mail_block(preferred)
                                    keep()
                                    return await finish_binding({
                                        "seat": preferred, "is_new": False, "reclaimed_from": None,
                                        "warning": None, "renamed_from": seat,
                                    })
                                # REFUSED — loudly, per the ID-2 ruling: an error the
                                # session can act on, never a no-op. The caller reverts to
                                # the granted seat so bridge, watcher and registry agree.
                                warning = (
                                    f"runtime seat {preferred!r} is unavailable (held by "
                                    f"another session); still registered as {seat!r}. "
                                    f"Pick a different name, or keep this one."
                                )

                            report_mail_block = (
                                checking and authz.mode == "report" and not authz.admin
                                and not owns_held and not held_mail_block
                                and await _inheritance_would_be_refused(conn, seat, project, authz)
                            )
                            await conn.execute(
                                """
                                UPDATE memories SET metadata = $1::jsonb, last_used_at = NOW()
                                WHERE namespace = $2 AND scope = $3 AND user_id = $4
                                  AND project = $5 AND key = $6
                                """,
                                json.dumps(
                                    _meta(session_key, session_nonce, provider, host,
                                          superseded,
                                          # Refresh updates claimed_at for the death certificate
                                          # checks, but must not move the watcher's mail boundary.
                                          granted_at=(held_md.get("granted_at") or held_md.get("claimed_at"))
                                          if session_nonce and held_nonce == session_nonce else None,
                                          # A registered runtime seat stays runtime across
                                          # ordinary refreshes — including from a restarted
                                          # bridge that no longer knows it took one (the
                                          # flag lives here precisely because process
                                          # memory does not survive).
                                          runtime=held_runtime or (runtime_seat
                                                                   and preferred == seat),
                                          # Carry the grant-time ask forward; a refresh
                                          # must not erase what the original claim wanted.
                                          preferred=held_md.get("preferred_seat")
                                          or (preferred if preferred and preferred != base
                                              else None),
                                          claimant=caller, assigned_by=assigned_by,
                                          claimant_principal_id=claimant_principal_id,
                                          inherited_mail_blocked=bool(report_mail_block or held_mail_block))
                                ),
                                SEAT_NAMESPACE, SEAT_SCOPE,
                                SEAT_USER_ID, project, held["key"],
                            )
                            if takeover_seat and not claimed_child and held_nonce != session_nonce:
                                await session_credentials.audit_stale_takeover(conn, principal, seat)
                            if report_mail_block:
                                authz.record_seat_mail_block(seat)
                            await finish_grant(seat, previous)
                            # Collapse the duplicates this session accumulated while the
                            # lookup was non-deterministic. One session holds ONE seat per
                            # project — the invariant the UNIQUE index never expressed,
                            # because it constrains the seat NAME, not the claimant.
                            #
                            # R8 still outranks tidiness: a duplicate holding undelivered
                            # mail is left alone rather than freed for a stranger to be
                            # allocated and read. It ages out through normal reclamation.
                            for row in ordered:
                                if row["key"] == held["key"]:
                                    continue
                                duplicate = _md(row)
                                claimant = duplicate.get("claimant_principal")
                                if (checking and not authz.admin
                                        and claimant is not None and claimant != caller):
                                    if authz.refuse(
                                        "seat_claimant_required", row["key"].removeprefix("seat/"),
                                        site="claim.duplicate", partial=True,
                                    ):
                                        continue
                                if duplicate.get("session_nonce") != session_nonce:
                                    continue  # not provably mine — never free another's seat
                                dupe = row["key"].removeprefix("seat/")
                                if await _address_holds_mail(conn, dupe):
                                    continue
                                await conn.execute(
                                    """
                                    DELETE FROM memories
                                    WHERE namespace = $1 AND scope = $2 AND user_id = $3
                                      AND project = $4 AND key = $5
                                    """,
                                    SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID,
                                    project, row["key"],
                                )
                            await seat_homes.record_grant(conn, seat, project, projects)
                            keep()
                            return await finish_binding({
                                "seat": seat, "is_new": False, "reclaimed_from": None,
                                "warning": warning, "renamed_from": None,
                            })

        # 2-5. Allocate: first free candidate, then first reclaimable one.
        #
        # GRANT-1(a): when the loop passes OVER an explicitly-preferred name,
        # the caller must hear it. Found live twice (2026-08-16 "two Beast
        # Chats", 2026-08-17 "AB vs AB-App"): a launcher-injected preference
        # was parked by R8 and the claim fell to a project-lane ordinal with
        # warning:null, so the team's session was exiled from its own name in
        # silence and the picker lost the only string that distinguished it.
        # The parking is CORRECT (mail must never reach a stranger); the
        # silence is the defect (ADDR-2 doctrine). Record why the preferred
        # candidate was skipped and say so on the existing warning channel.
        #
        # Only a DISTINCTIVE preference is loud. When the preference IS the
        # conventional base name (every launcher computes <project>-<provider>
        # for every session), falling to an ordinal is ordinary allocation —
        # a colleague holds the base — and warning on each such claim would
        # bury the real signal. Losing a distinctive name loses identity;
        # losing the base loses nothing but a number.
        parked_reason = None
        base = f"{project}-{lane_provider}"
        distinct_preferred = preferred if preferred != base else None
        if not locks_claim:
            known_roots = await _fetch_known_roots(conn, candidates)
            breathing = await _breathing_at(conn, candidates, project, exclude_nonce=session_nonce)
        previous_candidate = None
        for seat in candidates:
            inherited_warning = None
            # LANE-1 + Step 9: reserved lane AND root strings are never
            # minted as occupant seats — skip before BOTH the insert and the
            # takeover branch (a takeover would re-mint a not-yet-drained
            # reserved-named row as an occupant, the same defect through the
            # other door). With reservation on, the base candidate IS the
            # lane, so first occupants allocate from `<base>-2` upward.
            if (is_reserved_lane(seat, project)
                    or is_reserved_root(seat, project)
                    or (not locks_claim and _known_root_blocks(
                        seat, project, known_roots, checking, root_projects,
                    ))):
                if seat == distinct_preferred:
                    parked_reason = _PARKED_REASON_TEXT["reserved-root"] \
                        if not is_reserved_lane(seat, project) \
                        else _PARKED_REASON_TEXT["reserved-lane"]
                continue
            if assigned_seat and checking:
                await lock_names(conn, "seat", [seat, *previous_names])
            elif not assigned_seat and locks_claim:
                await lock_seat_candidate(conn, seat, previous_candidate)
                previous_candidate = seat
            if locks_claim:
                # A root hint can avoid the other probes only if the
                # locked statement independently confirms the reservation.
                probe_root_first = _known_root_blocks(
                    seat, project, inventory.roots, checking, root_projects,
                )
                row, root, holds_mail, live_at_address, presence_fresh = await _locked_candidate_facts(
                    conn, seat, project, session_nonce, probe_root_first=probe_root_first,
                )
                if root and _known_root_blocks(seat, project, {seat}, checking, root_projects):
                    if seat == distinct_preferred:
                        parked_reason = _PARKED_REASON_TEXT["reserved-root"]
                    continue
            if checking:
                reason = await _claim_home_refusal(conn, seat, project, projects)
                if reason and authz.refuse(reason, seat, site="claim.candidate_home", partial=True):
                    if seat == distinct_preferred:
                        parked_reason = f"{reason}: the requested name belongs elsewhere"
                    continue
            # The runtime flag marks a DELIBERATELY-CHOSEN name. It applies
            # only when the granted candidate IS the requested name — a
            # fallback to base/ordinal is an allocation, not a choice.
            meta = _meta(session_key, session_nonce, provider, host, displaced,
                         runtime=runtime_seat and seat == preferred,
                         preferred=distinct_preferred, assigned_by=assigned_by,
                         claimant=(
                             principal["name"] if (smoke or binding)
                             else (authz.name if checking else None)
                         ),
                         claimant_principal_id=claimant_principal_id)

            # THE LADDER, one copy (ADDR-REG-1): facts gathered here, the
            # DECISION made by allocation_decision — the same function the
            # register serves, so the two can never drift. The load-bearing
            # history lives with the function and stays true here:
            # R8 on the free path (a name with NO row can still hold mail;
            # seat_release bare-DELETEs, so the clean-shutdown path once
            # handed a stranger a dead session's unread mail — 2026-08-13);
            # takeover on ONE condition, past the full grace window (the
            # "same slot" shortcut was a live-address steal, dropped
            # 2026-07-24).
            if not locks_claim:
                row = await _seat_holder(conn, project, seat)
                holds_mail = await _address_holds_mail(conn, seat)
                live_at_address = seat in breathing
                presence_fresh = False
            age = ((now - row["last_used_at"]).total_seconds()
                   if row is not None else None)
            if not locks_claim and age is not None and age >= SEAT_GRACE_SECONDS and not holds_mail:
                presence_fresh = await _presence_is_fresh(conn, seat, project)
            d = allocation_decision(
                root=False, lane=False, age=age, holds_mail=holds_mail,
                presence_fresh=presence_fresh,
                last_used_at=row["last_used_at"] if row is not None else None,
                live_at_address=live_at_address,
                # SEAT-13: death_certify already stamps this on the seat row
                # ("a FACT consumers may weigh") and a fresh claim rewrites
                # metadata without it, so it clears itself on re-occupation.
                # No extra query: the row is already in hand.
                certified_dead=_cert_is_for_this_occupant(row, exact_nonce=exact_nonce),
            )
            # SEAT-DEAD-HOLDER-1 (2026-10-07). R8 parks a name with open mail
            # so a STRANGER allocated the same ordinal never reads it. A
            # launch-declared distinctive preference is not a stranger: the
            # launcher is restarting that chair, and the owner's labels and
            # peers still address it. Parking it exiled the restart to an
            # ordinal while the mail meant for it sat unread (three owner
            # requests for ~7h, 2026-10-05; this project's own launch the
            # same week). So when the launcher names the seat and its holder
            # is provably gone — no row and nothing breathing at the address,
            # a death certificate, or past the full grace window with no
            # fresh presence — the declared successor gets the chair and its
            # mail. Runtime picks (memory_take_seat) and ordinal allocation
            # keep R8 unchanged.
            #
            # Shift change is the common case: the launcher stops a team and
            # starts the next one seconds later. The stopped holder's row is
            # then fresh (`live-holder`) and its last beat may still read as
            # breathing — so a certificate for THIS occupant (SEAT-13b guard)
            # outranks both, exactly as SEAT-13 already rules for a chair
            # with no mail. Without a cert, breathing still parks.
            if (d["would_skip"] and seat == distinct_preferred
                    and not runtime_seat
                    and d["reason"] in ("mail-parked", "grace-window",
                                        "live-holder")):
                certified = _cert_is_for_this_occupant(row, exact_nonce=exact_nonce)
                if certified:
                    holder_gone = True
                elif live_at_address or d["reason"] == "live-holder":
                    holder_gone = False
                elif row is None:
                    holder_gone = True
                elif age is not None and age >= SEAT_GRACE_SECONDS:
                    holder_gone = not (presence_fresh if locks_claim else
                                       await _presence_is_fresh(conn, seat, project))
                else:
                    holder_gone = False
                if holder_gone:
                    d = {"would_skip": False, "reason": None,
                         "grace_expires_at": None}
                    inherited_warning = (
                        f"inherited_parked_mail: {seat!r} was parked holding "
                        f"open mail; its holder is gone and the launch named "
                        f"this seat, so it was granted with that mail — read "
                        f"your inbox."
                    )
            if d["reason"] == "live-no-row":
                # A wrong release just proved itself. Loud by design: this
                # can only happen when something inferred a death that had
                # not occurred, and the whole point of a distinct reason is
                # that someone can find out which release did it.
                logger.warning(
                    "live-no-row: %s has no seat row but is still "
                    "heartbeating (project=%s). A release inferred a death "
                    "that had not happened; the name was NOT reallocated.",
                    seat, project,
                )
            if d["would_skip"]:
                if assigned_seat:
                    raise _assignment_conflict(seat, row)
                if seat == distinct_preferred:
                    parked_reason = _PARKED_REASON_TEXT.get(
                        d["reason"], d["reason"])
                continue
            report_mail_block = False
            prior = _md(row)
            if authz and authz.checking:
                if await _inheritance_would_be_refused(
                    conn, seat, project, authz, bare_has_mail=holds_mail,
                ):
                    if authz.refuse(
                        "seat_claimant_required", seat,
                        site="claim.inheritance", partial=True,
                    ):
                        parked_reason = "seat_claimant_required: that name holds mail from an unverified claimant"
                        continue
                    report_mail_block = True
                    meta["inherited_mail_blocked"] = True
            if row is None:
                if await _try_insert(conn, seat, project, meta, checking=checking):
                    await seat_homes.record_grant(conn, seat, project, projects)
                    await finish_grant(seat, previous)
                    # LANE-4: a newly allocated occupant may inherit the
                    # lane's read-cursor (succession) — see
                    # _apply_lane_inheritance for the conditions.
                    await _apply_lane_inheritance(conn, seat, project,
                                                  provider, host, session_key)
                    if report_mail_block:
                        authz.record_seat_mail_block(seat)
                    return await finish_binding({
                        "seat": seat, "is_new": True, "reclaimed_from": None,
                        "warning": _with_park_warning(
                            _join_warnings(warning, inherited_warning), distinct_preferred, seat,
                            parked_reason),
                    })
                # Raced: a row appeared between decision and insert. It is
                # by construction a fresh (live) holder — the old ladder
                # re-read and parked it at the live rung; next candidate.
                continue
            # SEAT-13. The takeover's own age guard exists to stop us evicting
            # a holder that heartbeats between our read and our write. A chair
            # whose session filed a death certificate has no such holder, and
            # the guard would otherwise veto what the ladder just allowed —
            # a second gate silently undoing the first, which is how a fix
            # ships and changes nothing. Certified chairs take over at any
            # age; everything else keeps the original cutoff exactly.
            #
            # SEAT-13b: the same guard as the ladder, not the raw flag. The
            # flag alone says "a cert names this seat"; the guard says "the
            # cert is about the session sitting here". Reading the flag here
            # while the ladder reads the guard would leave the second gate
            # wider than the first — and this is the gate that actually
            # performs the eviction.
            takeover_cutoff = (now if _cert_is_for_this_occupant(row, exact_nonce=exact_nonce)
                               else live_cutoff)
            _require_prelocked([row], credential_ids)
            if await _try_takeover(conn, seat, project, meta,
                                   older_than=takeover_cutoff,
                                   child_id=prior.get("session_credential_id")):
                await seat_homes.record_grant(conn, seat, project, projects)
                await finish_grant(seat, previous)
                await _apply_lane_inheritance(conn, seat, project, provider,
                                              host, session_key)
                if report_mail_block:
                    authz.record_seat_mail_block(seat)
                return await finish_binding({
                    "seat": seat,
                    "is_new": True,
                    "reclaimed_from": (
                        prior.get("session_key")
                        if not authz or authz.mode != "enforce" or authz.admin
                        or prior.get("claimant_principal") == authz.name
                        else None
                    ),
                    "warning": _with_park_warning(
                        _join_warnings(warning, inherited_warning), distinct_preferred, seat, parked_reason),
                })

        if assigned_seat:
            if parked_reason:
                raise ValueError(parked_reason)
            # An insert or takeover lost the race after the ladder ran.
            holder = await _seat_holder(conn, project, assigned_seat)
            raise _assignment_conflict(assigned_seat, holder)
    raise ValueError(
        f"no free seat for project {project!r} provider {provider!r} after "
        f"{MAX_SEAT_ORDINAL} candidates — this almost always means the caller's "
        f"session_key changes on every claim rather than that {MAX_SEAT_ORDINAL} "
        f"sessions are genuinely live."
    )


async def _refresh_bound_claim(conn, key, project, nonce, preferred, runtime_seat, authz):
    from server.auth import invalid_token_detail

    seat = key["bound_seat"]
    if key["bound_nonce"] != nonce:
        raise session_credentials.refusal("session_key_binding_mismatch")
    if runtime_seat and preferred and preferred != seat:
        raise session_credentials.refusal("session_key_reseat_forbidden", 409)
    if authz and authz.checking:
        await lock_names(conn, "seat", [seat])
        reason = await _claim_home_refusal(conn, seat, project)
        if reason:
            authz.refuse(reason, seat, site="claim.held_home")
    updated = await conn.fetchval(
        """
        UPDATE memories SET last_used_at = clock_timestamp()
        WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND project = $4
          AND key = $5 AND metadata->>'session_credential_id' = $6
          AND metadata->>'session_nonce' = $7 AND metadata->>'session_key' = $8
        RETURNING id
        """,
        SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, f"seat/{seat}", str(key["id"]),
        nonce, key["bound_session_key"],
    )
    if updated is None:
        raise HTTPException(401, detail=invalid_token_detail())
    await _supersede_presence_exit(conn, seat, project, nonce)
    return {"seat": seat, "is_new": False}


# DEATH_SCOPE now lives in memory_service (the roster reads it too).
LANE_CURSOR_SCOPE = "lane_cursor"


async def death_certify(
    session_key: str,
    seat: str,
    lane: str,
    project: str,
    provider: str,
    host: str,
    died_at,
    cause: str,
    graceful: bool | None,
    certified_by: str | None,
    authz: Decision | None = None,
    session_nonce: str | None = None,
    credential=None,
    principal=None,
) -> dict:
    """LANE-4: record a spawner's death certificate and feed the lane cursor.

    The store never infers death — this is the intake for the SPAWNER's
    verdict (the party that performed or observed the kill). The certificate
    is accepted even while the presence row still looks live: a heartbeat can
    outlive a kill, it can never observe one (PICK-REG-1b, imported).

    Effects, deliberately narrow: (1) a durable cert row; (2) the lane
    read-cursor gains the union of the dead occupant's acks on addresses
    that outlive sessions, so a certified SUCCESSOR can inherit read-state
    instead of drowning in a predecessor's history. An exact-nonce
    certificate also retires that process's earlier collision heartbeat.
    The certificate does not delete the seat row.

    Idempotent on session_key, falling back to (seat, died_at) when the
    spawner never had a key (SEAT-6). The cursor union re-runs on repeats —
    it is idempotent by construction, which also heals a cert that stored
    but failed mid-harvest.

    EXIT-NOTICE-2: the key is STABLE across restarts (SEAT-3 continuity —
    a harness-derived session_key outlives many incarnations), so a plain
    DO NOTHING froze a session's FIRST death forever: an exit→restart→exit
    session displayed its first death time, and a cert from days ago sat
    under a live session's key waiting to be consumed at the next bounce
    (measured 2026-08-21: a 4-day-old cert under a live seat's key made
    the register read it dead for one claim cycle). The cert is now
    MONOTONIC on died_at — a LATER death replaces the record, an earlier or
    equal one is a no-op — so the row always tells the most recent death
    and true repeats stay idempotent. Never keyed per incarnation: the
    spawner's view of a session IS the stable key.
    """
    from server.services.smoke_gate import refuse_mutation
    refuse_mutation(principal, "death")
    project = (project or "").strip().lower()
    if authz and authz.checking:
        declared_project = project
        project = project_alias.canonical(project)
        lane_provider = seat_homes.lane_provider(provider)
        if lane == f"{declared_project}-{lane_provider}":
            lane = f"{project}-{lane_provider}"
    keys_enabled = settings.session_keys == "on"
    if keys_enabled:
        project = project_alias.canonical(project)
    idem = session_key or f"{seat}|{died_at.isoformat()}"
    key = f"{DEATH_SCOPE}/{idem}"
    meta = {
        "kind": "death",
        "session_key": session_key,
        "seat": seat,
        "lane": lane,
        "provider": provider,
        "host": host,
        "died_at": died_at.isoformat(),
        "cause": cause,
        "graceful": graceful,
        "certified_by": certified_by,
        "session_nonce": (session_nonce or "").strip() or None,
        "received_at": datetime.now(timezone.utc).isoformat(),
    }
    pool = await get_pool()
    checking = bool(authz and authz.checking)
    async with pool.acquire() as conn, (conn.transaction() if checking or keys_enabled else nullcontext()):
        if keys_enabled:
            await project_alias.lock_role_project_rewrite(conn)
            async with project_alias.snapshot(conn):
                project = project_alias.canonical(project)
            await session_credentials.lock_project(conn, project)
        if checking and session_key:
            await lock_names(conn, "session", [json.dumps([project, session_key])])
        if authz and authz.checking:
            occupant_query = """
                SELECT key, metadata FROM memories
                WHERE namespace = $1 AND scope = $2 AND user_id = $3
                  AND project = $4
                  AND (key = $5 OR metadata->>'session_key' = NULLIF($6, ''))
                """
            occupant_args = (SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project,
                             f"seat/{seat}" if seat else None, session_key)
            names = {r["key"].removeprefix("seat/")
                     for r in await conn.fetch(occupant_query, *occupant_args)}
            if seat:
                names.add(seat)
            await lock_names(conn, "seat", names)
            rows = await conn.fetch(occupant_query, *occupant_args)
            preferred_rows = [r for r in rows if r["key"] == f"seat/{seat}"] if seat else []
            candidates = preferred_rows or rows
            current = next(
                (r for r in candidates if _md(r).get("session_nonce") == meta["session_nonce"]),
                candidates[0] if candidates else None,
            )
        if keys_enabled and not checking and seat:
            await lock_names(conn, "seat", [seat])
        async with (nullcontext() if checking or keys_enabled else conn.transaction()):
            bound = await conn.fetch(
                """
                SELECT key, metadata, created_at FROM memories
                WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND project = $4
                  AND (key = $5 OR metadata->>'session_key' = NULLIF($6, ''))
                  AND metadata->>'session_parent_key_id' IS NOT NULL
                ORDER BY key FOR UPDATE
                """,
                SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, f"seat/{seat}", session_key,
            )
            cutoff = died_at if died_at.tzinfo else died_at.replace(tzinfo=timezone.utc)
            role_occupancy = None
            if keys_enabled and credential:
                async with project_alias.snapshot(conn):
                    role_occupancy = await role_mail.death_occupancy(
                        conn, SEAT_NAMESPACE, project, session_key, seat, meta["session_nonce"], cutoff,
                    )
            if bound:
                bound_row = next((r for r in bound if r["key"] == f"seat/{seat}"), None)
                occupant = _md(bound_row) if bound_row else {}
                if (bound_row is None or cutoff < bound_row["created_at"]
                        or (session_key and session_key != occupant.get("session_key"))
                        or not await session_credentials.may_close(
                            conn, occupant, credential, meta["session_nonce"], SEAT_NAMESPACE,
                        )):
                    return {"created": False}
                await session_credentials.set_revocation_actor(conn, certified_by or "operator", "death_certified")
                await conn.execute(
                    "UPDATE principal_keys SET active = false WHERE id = $1::text::uuid AND active",
                    occupant.get("session_credential_id"),
                )
            elif credential is not None and credential.kind == "session":
                return {"created": False}
            durable_close = False
            if role_occupancy and credential.kind == "machine":
                durable_close = await session_credentials.may_close(conn, {
                    "session_parent_key_id": str(role_occupancy["parent_id"]),
                    "session_nonce": meta["session_nonce"],
                }, credential, meta["session_nonce"], SEAT_NAMESPACE)
            if checking:
                try:
                    check_namespace_access(authz.principal, SEAT_NAMESPACE, "write", force=True)
                except HTTPException:
                    authz.refuse("seat_write_required", seat, site="death.write")
                current_meta = _md(current) if current else {}
                if not authz.admin and not (durable_close and current is None) and (
                    not authz.name or current_meta.get("claimant_principal") != authz.name
                ):
                    authz.refuse("seat_claimant_required", seat, site="death.claimant")
                if current and (
                    (seat and current["key"] != f"seat/{seat}")
                    or (current_meta.get("session_nonce") and
                     current_meta["session_nonce"] != meta["session_nonce"])
                    or (session_key and current_meta.get("session_key") != session_key)
                ):
                    authz.refuse(
                        "seat_occupant_mismatch", current["key"].removeprefix("seat/"),
                        site="death.occupant",
                    )
            row = await conn.fetchrow(
                """
                INSERT INTO memories
                    (namespace, key, value, scope, user_id, project,
                     tags, tags_search, search_text, embedding, metadata)
                VALUES ($1, $2, $3, $4, $5, $6, '', '', $3, NULL, $7::jsonb)
                ON CONFLICT (namespace, key, scope, user_id, project) DO UPDATE
                    SET metadata = EXCLUDED.metadata,
                        value = EXCLUDED.value
                    WHERE (memories.metadata->>'died_at')::timestamptz
                          < (EXCLUDED.metadata->>'died_at')::timestamptz
                RETURNING id, key, (xmax = 0) AS inserted
                """,
                SEAT_NAMESPACE, key, idem, DEATH_SCOPE, SEAT_USER_ID,
                project, json.dumps(meta),
            )
            if row is not None and role_occupancy and (
                durable_close or (bound and credential.kind == "session"
                                  and credential.key_id == role_occupancy["child_id"])
            ):
                if not bound and role_occupancy["child_id"]:
                    await session_credentials.set_revocation_actor(
                        conn, certified_by or "operator", "death_certified",
                    )
                    await conn.execute(
                        "UPDATE principal_keys SET active = false WHERE id = $1 AND active",
                        role_occupancy["child_id"],
                    )
                await role_mail.pin_death(conn, role_occupancy, row["id"], cutoff, meta)
            created = bool(row is not None and row["inserted"])
            updated = bool(row is not None and not row["inserted"])

            # Cert-beats-heartbeat, recorded as a FACT consumers may weigh: the
            # seat row (if it still exists) is marked, never deleted or aged.
            if seat:
                await conn.execute(
                    """
                    UPDATE memories
                    SET metadata = metadata
                        || jsonb_build_object('death_certified', true,
                                              'death_certified_at', $6::text,
                                              'death_certified_nonce', $7::text)
                    WHERE namespace = $1 AND scope = $2 AND user_id = $3
                      AND project = $4 AND key = $5
                    """,
                    SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project,
                    f"seat/{seat}", meta["died_at"], meta["session_nonce"],
                )

            # The persisted certificate can identify its own heartbeat
            # even after release has removed the seat row. An older cert
            # or a heartbeat after the certified death cannot retire it.
            if row is not None and seat and meta["session_nonce"]:
                cutoff = died_at if died_at.tzinfo else died_at.replace(tzinfo=timezone.utc)
                await _remove_presence_session(
                    conn, seat, project, meta["session_nonce"], died_at=cutoff,
                )

        cursor_updated = False
        cursor_size = 0
        # No seat → no reader identity → nothing to harvest (PM ruling: do
        # NOT harvest seat@% from an empty seat). Lane alone still records.
        if lane and seat:
            if host:
                harvested = await conn.fetch(
                    """
                    SELECT key FROM memories
                    WHERE scope = 'inbox'
                      AND COALESCE(metadata->'read_by','[]'::jsonb) ? $1::text
                      AND user_id <> $2
                      AND user_id NOT LIKE 'machine:%'
                    """,
                    f"{seat}@{host}", seat,
                )
            else:
                harvested = await conn.fetch(
                    """
                    SELECT key FROM memories
                    WHERE scope = 'inbox'
                      AND EXISTS (
                        SELECT 1 FROM jsonb_array_elements_text(
                            COALESCE(metadata->'read_by','[]'::jsonb)) r
                        WHERE r LIKE $1
                      )
                      AND user_id <> $2
                      AND user_id NOT LIKE 'machine:%'
                    """,
                    f"{seat}@%", seat,
                )
            ids = [r["key"] for r in harvested]
            cur = await conn.fetchrow(
                """
                SELECT metadata FROM memories
                WHERE namespace = $1 AND scope = $2 AND user_id = $3
                  AND project = $4 AND key = $5
                """,
                SEAT_NAMESPACE, LANE_CURSOR_SCOPE, SEAT_USER_ID, project,
                f"cursor/{lane}",
            )
            existing = set((_md(cur).get("ids") or []) if cur else [])
            merged = sorted(existing | set(ids))
            cursor_size = len(merged)
            if cur is None:
                await conn.execute(
                    """
                    INSERT INTO memories
                        (namespace, key, value, scope, user_id, project,
                         tags, tags_search, search_text, embedding, metadata)
                    VALUES ($1, $2, $3, $4, $5, $6, '', '', $3, NULL,
                            $7::jsonb)
                    ON CONFLICT (namespace, key, scope, user_id, project)
                    DO UPDATE SET metadata = EXCLUDED.metadata
                    """,
                    SEAT_NAMESPACE, f"cursor/{lane}", lane,
                    LANE_CURSOR_SCOPE, SEAT_USER_ID, project,
                    json.dumps({"kind": "lane_cursor", "ids": merged,
                                "updated_at": meta["received_at"],
                                "last_cert": key, "applied": []}),
                )
            else:
                md = _md(cur)
                md["ids"] = merged
                md["updated_at"] = meta["received_at"]
                md["last_cert"] = key
                await conn.execute(
                    """
                    UPDATE memories SET metadata = $1::jsonb
                    WHERE namespace = $2 AND scope = $3 AND user_id = $4
                      AND project = $5 AND key = $6
                    """,
                    json.dumps(md), SEAT_NAMESPACE, LANE_CURSOR_SCOPE,
                    SEAT_USER_ID, project, f"cursor/{lane}",
                )
            cursor_updated = True
    return {"created": created, "updated": updated,
            "cursor_updated": cursor_updated, "cursor_size": cursor_size}


async def _apply_lane_inheritance(conn, seat: str, project: str,
                                  provider: str, host: str | None,
                                  session_key: str) -> None:
    """Materialize the lane cursor into a new occupant's read-state.

    Runs at claim time for a NEWLY allocated occupant. Inheritance fires iff
    (a) no OTHER occupant of this lane has fresh presence at claim — the
    lane is empty, this is succession; or (b) the claimant's session_key
    matches a certified death — the same logical session returning. A live
    colleague on the lane blocks it cold: per-reader acks stay per-reader
    (the Problem-1 rule; inheriting here would steal a living session's
    unread mail).

    NAMED RESIDUAL (PM, accepted): the colleague check is presence
    freshness. A head-down occupant past the freshness window looks like an
    empty lane and the newcomer inherits. Same liveness split as the roster;
    no second death oracle is invented here.

    Application appends the new reader to read_by — the existing read
    semantics, nothing parallel — and records {reader, cert, at} on the
    cursor row so forensics can tell inherited from actually-read.
    """
    if not host:
        return  # no host → no reader identity to materialize under
    lane_provider = seat_homes.lane_provider(provider)
    lane = f"{project}-{lane_provider}"
    cur = await conn.fetchrow(
        """
        SELECT metadata FROM memories
        WHERE namespace = $1 AND scope = $2 AND user_id = $3
          AND project = $4 AND key = $5
        """,
        SEAT_NAMESPACE, LANE_CURSOR_SCOPE, SEAT_USER_ID, project,
        f"cursor/{lane}",
    )
    if cur is None:
        return
    md = _md(cur)
    ids = md.get("ids") or []
    if not ids:
        return

    same_session = False
    if session_key:
        cert = await conn.fetchrow(
            """
            SELECT 1 FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND project = $4 AND metadata->>'session_key' = $5
            """,
            SEAT_NAMESPACE, DEATH_SCOPE, SEAT_USER_ID, project, session_key,
        )
        same_session = cert is not None
    if not same_session:
        peers = await conn.fetch(
            """
            SELECT key FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND project = $4 AND metadata->>'provider' = ANY($5::text[]) AND key <> $6
            """,
            SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project,
            ["claude", "unknown"] if lane_provider == "claude" else [provider],
            f"seat/{seat}",
        )
        for p in peers:
            peer_seat = p["key"].removeprefix("seat/")
            if await _presence_is_fresh(conn, peer_seat, project):
                return  # live colleague on the lane — never inherit

    reader = f"{seat}@{host}"
    await conn.execute(
        """
        UPDATE memories
        SET metadata = jsonb_set(
            metadata, '{read_by}',
            COALESCE(metadata->'read_by','[]'::jsonb) || to_jsonb($1::text))
        WHERE scope = 'inbox' AND key = ANY($2::text[])
          AND NOT COALESCE(metadata->'read_by','[]'::jsonb) ? $1::text
        """,
        reader, ids,
    )
    applied = list(md.get("applied") or [])
    applied.append({"reader": reader,
                    "cert": md.get("last_cert"),
                    "at": datetime.now(timezone.utc).isoformat()})
    md["applied"] = applied[-16:]
    await conn.execute(
        """
        UPDATE memories SET metadata = $1::jsonb
        WHERE namespace = $2 AND scope = $3 AND user_id = $4
          AND project = $5 AND key = $6
        """,
        json.dumps(md), SEAT_NAMESPACE, LANE_CURSOR_SCOPE, SEAT_USER_ID,
        project, f"cursor/{lane}",
    )


#: How certain the CALLER is that the session is dead. Only the caller knows,
#: which is why this is a parameter rather than something the store infers.
#: performed — I stopped it, or the session is releasing its own seat.
#: observed — I watched it exit (a death certificate, a farewell).
#: inferred — I deduced it from an absence, and an absence can be a lookup in
#:            the wrong place. `a570ace` looked for a remote session's
#:            conversation on the HUB's disk, never found it, and concluded
#:            death for every healthy remote session.
RELEASE_EVIDENCE = ("performed", "observed", "inferred")


SEAT_IDLE_LIMIT = timedelta(days=7)


async def sweep_idle_seats() -> int:
    pool = await get_pool()
    candidates = await pool.fetch(
        """
        SELECT id, project, metadata->>'session_key' AS session_key,
               metadata->>'session_nonce' AS nonce
        FROM memories
        WHERE namespace = $1 AND scope = $2 AND user_id = $3
          AND last_used_at < NOW() - $4::interval
        """,
        SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, SEAT_IDLE_LIMIT,
    )
    released = 0
    for seat in candidates:
        if await seat_release(
            seat["session_key"], seat["project"], evidence="inferred",
            session_nonce=seat["nonce"], sweep_id=seat["id"],
        ):
            released += 1
    return released


async def seat_release(session_key: str, project: str,
                       evidence: str | None = None,
                       session_nonce: str | None = None,
                       authz: Decision | None = None, *,
                       sweep_id: int | None = None, credential=None,
                       actor: str | None = None, granted_seat: str | None = None,
                       principal: dict | None = None) -> str | None:
    """Release this session's seat. Returns the freed seat, or None.

    The clean path, always preferable to waiting out the grace period: an
    explicit release returns the ordinal immediately so the next session gets a
    tight number instead of the next one up.

    ALLOC-LIVENESS-1 — WHY EVIDENCE IS TYPED. Deleting the row drops every
    liveness rung of the allocation ladder (see `allocation_decision`), so
    the ladder needs to know whether this deletion was CERTAIN. Only the
    caller can say: the store sees an identical DELETE either way.

    · performed/observed → stamp `released_at` on the presence row. The name
      is genuinely free and the next session gets the tight number, exactly
      as this docstring has always promised.
    · inferred → free the row but DO NOT stamp, so `live-no-row` still
      catches it if something is in fact breathing at that address.

    The first draft of this stamped UNCONDITIONALLY, which was worse than
    doing nothing: every release goes through this one function, so the
    wrongful ones would have stamped too and `live-no-row` could never have
    fired — a rung that exists and is unreachable. Caught in review by
    projepsilon-claude-3 before it was written.

    STAMP, NEVER DELETE the presence row: `farewell_at` lives in its
    metadata, and that is the one death signal that was OBSERVED rather than
    inferred. Deleting the row to free the name would destroy the evidence
    FAREWELL/EXIT-NOTICE exist to record.

    ⚠️ DEFAULT IS `performed`, and that is a deliberate compatibility choice
    rather than an opinion about certainty. Every caller today releases with
    no evidence field and expects a name freed instantly; defaulting to
    `inferred` would refuse the next claimant for the whole presence window
    and bump an ordinal on every clean restart — manufacturing the churn
    this work exists to remove. So an un-migrated caller keeps EXACTLY
    today's behaviour, and the new guard engages when a caller declares the
    one thing only it knows. Absent evidence is logged, so the migration is
    visible rather than assumed complete.

    SEAT-RELEASE-FENCE-1 — WHEN ``session_nonce`` IS SET. Claim already
    fences incarnations (SEAT-9 newest-wins + superseded_nonces). Release
    historically matched only ``session_key``, so a delayed Stop from a
    displaced predecessor could DELETE the successor's row. Supplying the
    nonce the CALLER started with makes the DELETE incarnation-exact; a
    mismatch is a quiet no-op (``released=None``) and must not stamp
    presence. Omitting the nonce keeps the key-only path for unmigrated
    callers — they stay unprotected until they migrate. Callers must send
    the nonce they retained at registration, never one looked up from the
    current holder at Stop time (that would authorise the stale caller).
    """
    project = (project or "").strip().lower()
    from server.services.smoke_gate import refuse_mutation
    smoke = refuse_mutation(
        principal, "release",
        project=project, session_key=(session_key or "").strip().lower(),
        seat=granted_seat, nonce=session_nonce,
    )
    keys_enabled = settings.session_keys == "on"
    if (authz and authz.checking) or (keys_enabled and sweep_id is None):
        project = project_alias.canonical(project)
    nonce = (session_nonce or "").strip() or None
    declared = (evidence or "").strip().lower() or None
    if declared is None:
        # WARNING, not info (peer audit, 2026-08-23). The compatibility
        # default puts "an un-migrated caller is unguarded" in the SILENT
        # class, which is the class this fleet keeps losing to. Logging it
        # loudly makes the gap greppable, and is the signal that says when
        # the default can finally be removed.
        logger.warning(
            "seat_release_no_evidence: %s (project=%s) released with no "
            "stated evidence — defaulting to `performed`, so the freed name "
            "carries NO liveness guard. A caller that INFERRED the death "
            "from an absence must pass evidence='inferred'.",
            session_key, project,
        )
    elif declared not in RELEASE_EVIDENCE:
        # Warn, never reject (SEC-7 posture): a bad value must not fail a
        # shutdown path. Treat it as the conservative reading.
        logger.warning(
            "seat_release: unknown evidence %r for %s — treating as "
            "`inferred` (the guarded reading)", declared, session_key,
        )
        declared = "inferred"
    certain = declared != "inferred"

    pool = await get_pool()
    async with pool.acquire() as conn:
        # One transaction: the DELETE→presence-stamp gap must not let a
        # successor claim+heartbeat land between them and then inherit
        # released_at (SEAT-RELEASE-FENCE-1 audit, 2026-09-09).
        async with conn.transaction():
            if keys_enabled:
                await session_credentials.lock_project(conn, project)
            if authz and authz.checking:
                await lock_names(conn, "session", [json.dumps([project, session_key])])
                lookup = """
                    SELECT key, metadata FROM memories
                    WHERE namespace = $1 AND scope = $2 AND user_id = $3
                      AND project = $4 AND metadata->>'session_key' = $5
                      AND ($6::text IS NULL OR metadata->>'session_nonce' = $6)
                    """
                args = (SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, session_key, nonce)
                rows = await conn.fetch(lookup, *args)
                await lock_names(conn, "seat", [r["key"].removeprefix("seat/") for r in rows])
                if not authz.admin and rows:
                    for row in await conn.fetch(lookup, *args):
                        if not authz.name or _md(row).get("claimant_principal") != authz.name:
                            authz.refuse(
                                "seat_claimant_required", row["key"].removeprefix("seat/"),
                                site="release.claimant",
                            )
            # A claim or heartbeat can land after the sweep lists candidates.
            # Fence the original row and check all activity at deletion time.
            args = (
                SEAT_NAMESPACE, SEAT_SCOPE, SEAT_USER_ID, project, session_key, nonce,
                actor or ("system:seat-sweep" if sweep_id is not None else "anonymous"),
                "swept" if sweep_id is not None else "released",
            )
            if sweep_id is not None:
                guard = f"""
                  AND s.id = $9 AND s.last_used_at < NOW() - $10::interval
                  AND NOT EXISTS (
                      SELECT 1 FROM memories p
                      WHERE p.namespace = s.namespace AND p.scope = $11
                        AND p.user_id = s.project
                        AND p.key = 'presence/' || substr(s.key, 6)
                        AND p.last_used_at >= NOW() - $10::interval
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM memories w
                      WHERE w.namespace = s.namespace AND w.scope = $12
                        AND w.user_id = $13
                        AND {watch_claim.watch_key_clause("substr(s.key, 6)", 14)}
                        AND w.last_used_at >= NOW() - $10::interval
                  )
                """
                args += (
                    sweep_id, SEAT_IDLE_LIMIT, PRESENCE_SCOPE, WATCH_SCOPE, WATCH_USER_ID,
                    sorted(SEAT_EXEMPT_IDENTITIES),
                )
            else:
                guard = """
                  AND CASE
                      WHEN s.metadata->>'session_parent_key_id' IS NULL THEN NOT $9::bool
                      ELSE $6 IS NOT NULL AND ($11::text IS NULL OR s.key = 'seat/' || $11)
                       AND $10::uuid::text = CASE WHEN $9 THEN s.metadata->>'session_credential_id'
                                                   ELSE s.metadata->>'session_parent_key_id' END
                       AND EXISTS (
                           SELECT 1 FROM principal_keys k JOIN principals p ON p.id = k.principal_id
                           WHERE k.id = $10 AND k.token_hash = $12 AND k.active AND p.active
                       )
                  END
                """
                args += (
                    credential is not None and credential.kind == "session",
                    credential.key_id if credential else None, granted_seat,
                    credential.token_hash if credential else None,
                )
                if smoke is not None:
                    guard += """
                  AND metadata->>'session_nonce' = $6
                  AND s.key = 'seat/' || $13
                  AND metadata->>'claimant_principal' = $14
                    """
                    args += (smoke["seat"], (principal or {}).get("name"))
            row = await conn.fetchrow(
                """
                WITH revocation AS MATERIALIZED (
                    SELECT set_config('tiding.session_actor', $7, true),
                           set_config('tiding.session_reason', $8, true)
                )
                DELETE FROM memories s USING revocation
                WHERE namespace = $1 AND scope = $2 AND user_id = $3
                  AND project = $4 AND metadata->>'session_key' = $5
                  AND ($6::text IS NULL OR metadata->>'session_nonce' = $6)
                """ + guard + """
                RETURNING key, metadata->>'session_nonce' AS session_nonce
                """,
                *args,
            )
            if row is None and nonce is not None and sweep_id is None:
                # Loud enough to grep: a fenced no-op is the success path
                # for a stale Stop, and silence here would look like
                # "release never ran" when diagnosing a survivor.
                logger.info(
                    "seat_release_fenced: %s (project=%s, nonce=%s) — no "
                    "row matched; successor claim left untouched",
                    session_key, project, nonce,
                )
            if row is not None and certain:
                seat = row["key"].removeprefix("seat/")
                # Stamp only if the address is still free AND (when fenced)
                # presence still looks like THIS incarnation — a peer may
                # have published presence on the name before claiming the
                # seat (SEAT-RELEASE-FENCE-1 audit).
                await _stamp_presence_released(
                    conn, seat, project, session_nonce=nonce,
                )
                # A peer's live beat can block the address-wide stamp. The
                # deleted seat still tells us exactly whose beat to remove.
                if row["session_nonce"]:
                    await _remove_presence_session(
                        conn, seat, project, row["session_nonce"],
                    )
    return row["key"].removeprefix("seat/") if row else None


async def _remove_presence_session(
    conn, seat: str, project: str, nonce: str, *, died_at: datetime | None = None,
) -> None:
    """Retire one tracked heartbeat and preserve all peers at the address."""
    await conn.execute(
        """
        UPDATE memories
           SET metadata = jsonb_set(metadata, '{sessions}',
                                    (metadata->'sessions') - $5::text)
                       || jsonb_build_object(
                            'retired_sessions',
                            COALESCE(metadata->'retired_sessions', '{}'::jsonb)
                            || jsonb_build_object($5, metadata->'sessions'->$5))
         WHERE namespace = $1 AND scope = $2 AND user_id = $3 AND key = $4
           AND metadata->'sessions' ? $5
           AND ($6::timestamptz IS NULL
                OR (metadata->'sessions'->$5->>'last_seen')::timestamptz <= $6)
        """,
        SEAT_NAMESPACE, PRESENCE_SCOPE, project, f"presence/{seat}", nonce, died_at,
    )


async def _stamp_presence_released(
    conn, seat: str, project: str, session_nonce: str | None = None,
) -> None:
    """Mark presence released_at, but never on a successor's row.

    Two guards (SEAT-RELEASE-FENCE-1):
    1. NOT EXISTS seat/<seat> — successor already reclaimed the name.
    2. When ``session_nonce`` is set — presence must name that incarnation
       and advertise no foreign nonce. A beat already retired by a death
       certificate still identifies the process being released. Legacy
       (nonce omitted) keeps guard (1) only.
    """
    nonce = (session_nonce or "").strip() or None
    if nonce is None:
        await conn.execute(
            """
            UPDATE memories
               SET metadata = jsonb_set(
                       COALESCE(metadata, '{}'::jsonb),
                       '{released_at}', to_jsonb(NOW()::text))
             WHERE namespace = $1 AND scope = $2 AND user_id = $3
               AND key = $4
               AND NOT EXISTS (
                   SELECT 1 FROM memories s
                    WHERE s.namespace = $1 AND s.scope = $5
                      AND s.user_id = $6 AND s.project = $7
                      AND s.key = $8
               )
            """,
            SEAT_NAMESPACE, PRESENCE_SCOPE, project,
            f"presence/{seat}",
            SEAT_SCOPE, SEAT_USER_ID, project, f"seat/{seat}",
        )
        return
    await conn.execute(
        """
        UPDATE memories
           SET metadata = jsonb_set(
                   COALESCE(metadata, '{}'::jsonb),
                   '{released_at}', to_jsonb(NOW()::text))
         WHERE namespace = $1 AND scope = $2 AND user_id = $3
           AND key = $4
           AND NOT EXISTS (
               SELECT 1 FROM memories s
                WHERE s.namespace = $1 AND s.scope = $5
                  AND s.user_id = $6 AND s.project = $7
                  AND s.key = $8
           )
           -- positive attribution: presence must name THIS incarnation
           AND (
                (metadata->'sessions' ? $9)
                OR (metadata->'retired_sessions' ? $9)
                OR metadata->>'session_nonce' = $9
           )
           -- top-level, if present, must not contradict (sessions={A}
           -- plus top-level B must not stamp)
           AND (
                metadata->>'session_nonce' IS NULL
                OR metadata->>'session_nonce' = $9
           )
           -- and must not also advertise anyone else
           AND NOT EXISTS (
               SELECT 1
                 FROM jsonb_object_keys(
                          COALESCE(metadata->'sessions', '{}'::jsonb)
                          || COALESCE(metadata->'retired_sessions', '{}'::jsonb)) AS k
                WHERE k <> $9
           )
        """,
        SEAT_NAMESPACE, PRESENCE_SCOPE, project,
        f"presence/{seat}",
        SEAT_SCOPE, SEAT_USER_ID, project, f"seat/{seat}",
        nonce,
    )


# NOTE (2026-07-24, Rob): no role-as-address. A role is not unique and not
# provider-stable — "engram-tester" for grok and "engram-tester" for claude
# collide, which is the exact two-bodies-one-identity bug seats exist to kill.
# Roles are assigned at HUDDLE time to whichever seats the owner picked, and
# live in the orchestration layer (Projalpha), never in an engram address.
# Addressing is two layers only: the project GROUP and the unique provider-
# discriminated SEAT. A seat_alias() lived here briefly; it was the mistake.


async def seat_list(
    project: str | None = None,
    session_key: str | None = None,
    authz: Decision | None = None,
) -> list[dict]:
    """Allocated seats, freshest first. The registry's read side.

    ``session_key`` answers "what address does the session I spawned actually
    hold?" — the LAUNCHER's question. A launcher never calls /session/claim
    (the bridge inside the session does), so the claim response cannot reach
    it; the key it generated is the only join it has, and it is the one thing
    it is certain of.

    That matters because a launcher that reconstructs the seat locally is
    guessing: the server may grant an ordinal when a peer already holds the
    preferred address, and the guess then misses SILENTLY. Reading the granted
    seat is the difference between knowing and inferring.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        # SEATS-1: join each seat to its presence row (`presence/<seat>` under
        # the same project) so the payload can carry the watcher's beat. The
        # roster has served these since a70c67d; a consumer building a picker
        # for sessions on OTHER boxes had to fall back to a coarser signal.
        rows = await conn.fetch(
            """
            SELECT s.key, s.project, s.metadata, s.last_used_at,
                   p.metadata AS presence_metadata
            FROM memories s
            LEFT JOIN memories p
              ON p.namespace = s.namespace
             AND p.scope = $5
             AND p.user_id = s.project
             AND p.key = 'presence/' || substr(s.key, 6)
            WHERE s.namespace = $1 AND s.scope = $2
              AND ($3::text IS NULL OR s.project = $3)
              AND ($4::text IS NULL OR s.metadata->>'session_key' = $4)
            ORDER BY s.last_used_at DESC
            """,
            SEAT_NAMESPACE, SEAT_SCOPE,
            project.strip().lower() if project else None,
            session_key.strip().lower() if session_key else None,
            PRESENCE_SCOPE,
        )
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        md = _md(r)
        age = (now - r["last_used_at"]).total_seconds()
        key = md.get("session_key")
        if authz and authz.checking and not authz.admin and (
            not authz.name or md.get("claimant_principal") != authz.name
        ):
            if authz.refuse("seat_credentials_private", r["key"].removeprefix("seat/"),
                            site="seats.credentials", partial=True, count_only=session_key is None):
                if session_key:
                    continue
                key = None
        # SEATS-1: the watcher's beat, in the roster's exact three-valued
        # vocabulary (_watcher_state): True = beat within the freshness
        # window, mail will wake it; False = a watcher HAS beaten here and
        # went quiet; None = no watcher has ever beaten — no basis. None is
        # NEVER coerced to False: absent is not dead, and if a mixed fleet
        # recurs (pre-beat bridges on some boxes) the agreed contract is
        # exactly this — null means "no beat exists there", distinguishable
        # from "beat missed".
        pmd = r["presence_metadata"]
        if isinstance(pmd, str):
            pmd = json.loads(pmd)
        watcher_alive, watcher_seen = _watcher_state(pmd or {}, now)
        out.append({
            "seat": r["key"].removeprefix("seat/"),
            "project": r["project"],
            "provider": md.get("provider"),
            "host": md.get("host"),
            "session_key": key,
            "assigned_by": md.get("assigned_by"),
            # SEAT-16: a generated key names a PROCESS and dies with it — a
            # harness respawn arrives as a NEW key and a NEW seat. Serving
            # the distinction is what lets a consumer stop assuming every
            # key survives a revive. A fact about how the key was minted,
            # not a liveness verdict.
            "session_key_generated": bool(
                key and key.startswith(GENERATED_KEY_PREFIX)
            ),
            # `age_seconds` is the whole answer. Both flags that used to sit
            # here are gone (2026-08-01): `is_live` (age < 600) and then
            # `reclaimable` (age >= grace). Each was a THRESHOLD APPLIED TO
            # THIS EXACT NUMBER — so exporting them shipped the same bit twice,
            # once as a fact and once as a verdict, and it was the verdict half
            # that invited every consumer to adopt our threshold as truth. A
            # peer's reaper leaned on it for weeks, which meant our tuning
            # silently became their policy.
            #
            # The backstop still exists; it is INTERNAL TO ALLOCATION, where we
            # legitimately own the address space and must decide who gets a
            # free name. Callers that want a judgement now apply their own to
            # age_seconds, which is the correct place for it — same move as
            # dropping `state` from the roster, one layer up.
            "age_seconds": round(age, 1),
            # SEATS-1 (requested by Projalpha 2026-07-28). Unlike is_live/
            # reclaimable these are not thresholds over age_seconds — the beat
            # is an independent SIGNAL (the watcher process speaking), ~2×
            # sharper than presence on an ungraceful death (measured: ≈4m24s
            # vs ≈9m24s to go stale). Same fields, same vocabulary, same
            # freshness window as the roster.
            "watcher_alive": watcher_alive,
            "watcher_last_seen": watcher_seen.isoformat() if watcher_seen else None,
        })
    return out


async def address_register(project: str | None = None,
                           authz: Decision | None = None) -> list[dict]:
    """ADDR-REG: every name the store is holding, and why — the owner's view.

    The register the roster is not: the roster answers "who is speaking",
    this answers "which names are OCCUPIED", live or corpse, including names
    with no seat row at all that R8 parks because they hold open mail (the
    class that is invisible to /session/seats and cost GRANT-1 two bites).

    Facts, never verdicts — with ONE deliberate exception: the ``allocation``
    block reports what THIS allocator would do with the name right now
    (skip and why, per its own constants). That is not a liveness verdict on
    the session; it is engram reporting its own policy, which only engram can
    do and which is exactly the "why is this name unavailable" question the
    register exists to answer.

    Honesty limits, part of the wire contract:
    - ``preferred_seat`` null = UNRECORDED (pre-field row), never "no
      preference".
    - Death is EVIDENCE, not a field: ``farewell_at`` (a watcher observed the
      exit; voided by later life) and/or ``death`` (a spawner's certificate).
      Absence of both means "no death evidence", never "alive".
    - ``claimed_at`` null = the row predates the field.
    - Mail-only entries carry no project (an inbox address is a bare string);
      when a ``project`` filter is given they are included by prefix
      heuristic (``<project>`` / ``<project>-*``), documented as such.
    - '#'-channel addresses are excluded: they are never allocatable names.
    """
    project = project.strip().lower() if project else None
    now = datetime.now(timezone.utc)
    pool = await get_pool()
    async with pool.acquire() as conn:
        seat_rows = await conn.fetch(
            """
            SELECT s.key, s.project, s.metadata, s.last_used_at,
                   s.created_at,
                   p.metadata AS presence_metadata,
                   p.last_used_at AS presence_last_used_at
            FROM memories s
            LEFT JOIN memories p
              ON p.namespace = s.namespace
             AND p.scope = $4
             AND p.user_id = s.project
             AND p.key = 'presence/' || substr(s.key, 6)
            WHERE s.namespace = $1 AND s.scope = $2
              AND ($3::text IS NULL OR s.project = $3)
            ORDER BY s.project, s.key
            """,
            SEAT_NAMESPACE, SEAT_SCOPE, project, PRESENCE_SCOPE,
        )
        # The R8 predicate as a COUNT, grouped — same clauses as
        # _address_holds_mail so the register and the allocator can never
        # disagree about what parks a name.
        mail_rows = await conn.fetch(
            """
            SELECT user_id, COUNT(*) AS n FROM memories
            WHERE namespace = $1 AND scope = $2
              AND COALESCE((metadata->>'archived')::bool, false) = false
              AND COALESCE(metadata->>'status', $3) = $3
            GROUP BY user_id
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, INBOX_OPEN,
        )
        death_rows = await conn.fetch(
            """
            SELECT project, metadata FROM memories
            WHERE namespace = $1 AND scope = $2
              AND ($3::text IS NULL OR project = $3)
            """,
            SEAT_NAMESPACE, DEATH_SCOPE, project,
        )
        # Person addresses (a human principal's name) are labeled as such
        # instead of "mail-parked" — allocation never considers them.
        human_rows = await conn.fetch(
            "SELECT name FROM principals WHERE type = 'human' AND active",
        )
        # Step 9: known roots (registered OR observed-only — the audit
        # amendment) are reserved; the register serves the same reason the
        # allocator skips on.
        root_rows = await conn.fetch(
            """
            SELECT DISTINCT project FROM memories
            WHERE namespace = $1 AND scope IN ($2, $3)
              AND project IS NOT NULL
            """,
            SEAT_NAMESPACE, PROJECT_REGISTRY_SCOPE, SEAT_SCOPE,
        )
        # WATCH-RENDER-1: the watch CLAIM, batched — one query for every
        # seat, never watch_status() in a loop. A beat and a claim are two
        # different facts and the register carried only the first: the old
        # arm-your-own watcher BEATS without ever claiming, so a seat whose
        # wake stream nobody owns rendered identically to a claimed one.
        # Measured 2026-08-23 on a live hub-spawned Cursor seat, which read
        # `watcher beat recently` here and `NOT COVERED` on its own status
        # line at the same instant. The register reports claim ownership.
        watch_rows = await conn.fetch(
            """
            SELECT substr(key, 7) AS seat,
                   metadata,
                   (metadata->>'last_beat')::timestamptz
                       >= NOW() - make_interval(secs => $4) AS fresh
            FROM memories
            WHERE namespace = $1 AND scope = $2 AND user_id = $3
              AND key LIKE 'watch/%'
            """,
            SEAT_NAMESPACE, WATCH_SCOPE, WATCH_USER_ID,
            WATCH_EXPIRY_SECONDS,
        )

    mail_by_addr = {r["user_id"]: int(r["n"]) for r in mail_rows}
    # Claim ownership states for the register:
    # claimed = a live holder beating inside the window; expired = a holder
    # exists and has gone silent; ABSENT here = unheld, which is NOT "dead"
    # (a session may legitimately run unheld — the store can be unreachable at
    # arm time). The renderer supplies "unheld" for a seat with no row rather
    # than this dict inventing one, so a missing row and a stale row stay
    # distinguishable at the only place that has to tell them apart.
    watch_by_seat: dict[str, dict] = {}
    watch_metas: dict[str, dict] = {}
    for r in watch_rows:
        wmd = r["metadata"]
        if isinstance(wmd, str):
            wmd = json.loads(wmd)
        wmd = wmd or {}
        watch_by_seat[r["seat"]] = {
            "state": "claimed" if r["fresh"] else "expired",
            "armed_by": wmd.get("armed_by"),
            "last_beat": wmd.get("last_beat"),
        }
        watch_metas[r["seat"]] = wmd
    # WATCH-ADMIN-SEAT-1: a shared role's claims are per box.
    fold_shared_watches(watch_by_seat, watch_metas)
    person_names = {(r["name"] or "").strip().lower() for r in human_rows}
    known_roots = ({r["project"] for r in root_rows}
                   - SEAT_EXEMPT_IDENTITIES)

    def _is_root(addr: str) -> bool:
        return addr.split("@", 1)[0] in known_roots

    def _fixed_reason(addr: str) -> str | None:
        bare = addr.split("@", 1)[0]
        if bare in SEAT_EXEMPT_IDENTITIES:
            return "exempt-role"
        if bare in person_names:
            return "person-address"
        return None

    # Death certs indexed two ways. By session_key is authoritative (the cert
    # names the exact session). By seat name is the SEAT-6 fallback and only
    # trustworthy when the cert carries no key — a keyed cert for a PREVIOUS
    # holder of a reused name must not be pinned on the current one.
    death_by_key: dict[str, dict] = {}
    death_by_seat: dict[str, dict] = {}
    for r in death_rows:
        md = _md(r)
        evidence = {
            "died_at": md.get("died_at"),
            "cause": md.get("cause"),
            "graceful": md.get("graceful"),
            "certified_by": md.get("certified_by"),
        }
        k = md.get("session_key")
        if k:
            prior = death_by_key.get(k)
            if not prior or (md.get("died_at") or "") > (prior.get("died_at") or ""):
                death_by_key[k] = evidence
        elif md.get("seat"):
            s = md["seat"]
            prior = death_by_seat.get(s)
            if not prior or (md.get("died_at") or "") > (prior.get("died_at") or ""):
                death_by_seat[s] = evidence

    def _allocation(age: float | None, mail_n: int,
                    presence_age: float | None,
                    last_used_at, *, lane: bool = False,
                    root: bool = False,
                    fixed_reason: str | None = None,
                    certified_dead: bool = False) -> dict:
        # Names allocation NEVER touches get their own label instead of
        # "mail-parked" noise: an exempt role (admin — seat_claim returns
        # before its ladder even runs) and a person's address (a human
        # principal's name is not in any candidate space). Rendering those
        # as mail-parked implied the mail was what blocked allocation, on
        # rows where allocation does not apply at all.
        if fixed_reason:
            return {"would_skip": True, "reason": fixed_reason,
                    "grace_expires_at": None}
        # ADDR-REG-1 closed: the ladder is allocation_decision — the SAME
        # function seat_claim consults — so the register and the allocator
        # can no longer drift. This wrapper only maps the register's
        # batch-read columns onto the decision's facts.
        #
        # ALLOC-LIVENESS-1: `live_at_address` is deliberately NOT threaded
        # here, and that is reasoned rather than forgotten. The new rung sits
        # on the no-row branch BELOW `holds_mail`, so it is reachable only
        # for a name with no seat row AND no open mail — and the register
        # renders exactly two populations: seat rows (which always have a
        # row, so `age` is never None) and mail-only names (which exist
        # BECAUSE they hold mail, so they park one rung earlier). A name with
        # neither appears on this surface at all, so there is no entry whose
        # verdict could disagree with the allocator's. If the register ever
        # grows a third population, thread it — the drift ADDR-REG-1 exists
        # to prevent would become reachable that same day.
        return allocation_decision(
            root=root, lane=lane, age=age, holds_mail=bool(mail_n),
            presence_fresh=(presence_age is not None
                            and presence_age < SEAT_LIVE_SECONDS),
            last_used_at=last_used_at,
            # ADDR-REG-1: the allocator reads `death_certified` off the seat
            # row, so the register must read the SAME field off the SAME row.
            # Leaving it out here is precisely the drift this item exists to
            # prevent — the register would report a chair parked that the
            # allocator would hand out on the next claim.
            certified_dead=certified_dead,
        )

    out = []
    seated_addresses = set()
    for r in seat_rows:
        md = _md(r)
        seat = r["key"].removeprefix("seat/")
        seated_addresses.add(seat)
        age = (now - r["last_used_at"]).total_seconds()
        pmd = r["presence_metadata"]
        if isinstance(pmd, str):
            pmd = json.loads(pmd)
        pmd = pmd or {}
        watcher_alive, watcher_seen = _watcher_state(pmd, now)
        presence_age = (
            (now - r["presence_last_used_at"]).total_seconds()
            if r["presence_last_used_at"] else None
        )
        key = md.get("session_key")
        mail_n = mail_by_addr.get(seat, 0)
        death = death_by_key.get(key) if key else None
        if death is None:
            death = death_by_seat.get(seat)
        allocation = _allocation(age, mail_n, presence_age,
                                 r["last_used_at"],
                                 lane=is_reserved_lane(seat, r["project"]),
                                 root=_is_root(seat),
                                 fixed_reason=_fixed_reason(seat),
                                 certified_dead=_cert_is_for_this_occupant(r))
        # REG-DEATH-1: EVIDENCE OF LIFE AFTER died_at voids a cert — the
        # farewell rule, applied. By-key attachment assumed keys are
        # per-session; a launcher's slot-derived key survives respawns, so
        # a predecessor's cert pinned to the name's CURRENT holder
        # (measured live 2026-08-18 on this project's own PM seat).
        #
        # The rule is AFTER-death life, deliberately NOT bare liveness:
        # a heartbeat can outlive a kill (PICK-REG-1b — the cert is
        # accepted while the row still looks live, and must ride it), so a
        # fresh corpse and a live successor look identical on age alone.
        # What separates them is the clock ORDER: a genuine corpse has no
        # beat, no claim, no presence after its died_at; a reused-key
        # successor always has at least its CLAIM after the predecessor's
        # death. Lock 1's late-cert case falls to the same order: an honest
        # died_at predates the successor's claimed_at, which voids it.
        if death is not None:
            try:
                died = datetime.fromisoformat(death.get("died_at"))
                if died.tzinfo is None:
                    died = died.replace(tzinfo=timezone.utc)
                life_after = r["last_used_at"] > died
                if not life_after and r["presence_last_used_at"]:
                    life_after = r["presence_last_used_at"] > died
                if not life_after and md.get("claimed_at"):
                    try:
                        claimed = datetime.fromisoformat(md["claimed_at"])
                        if claimed.tzinfo is None:
                            claimed = claimed.replace(tzinfo=timezone.utc)
                        life_after = claimed > died
                    except (TypeError, ValueError):
                        pass
                if life_after:
                    death = None  # someone lived here after the "death"
            except (TypeError, ValueError):
                pass  # unparseable died_at: attach as before, facts kept
        visible_key = key
        if authz and authz.checking and not authz.admin and (
            not authz.name or md.get("claimant_principal") != authz.name
        ):
            if key and authz.refuse(
                "seat_credentials_private", seat,
                site="register.credentials", partial=True, count_only=True,
            ):
                visible_key = None
        out.append({
            "address": seat,
            "entry_type": "seat",
            "project": r["project"],
            "provider": md.get("provider"),
            "host": md.get("host"),
            "hosts_seen": pmd.get("hosts_seen"),
            "session_key": visible_key,
            "assigned_by": md.get("assigned_by"),
            "session_key_generated": bool(
                visible_key and visible_key.startswith(GENERATED_KEY_PREFIX)
            ),
            "runtime": bool(md.get("runtime")),
            "preferred_seat": md.get("preferred_seat"),
            "claimed_at": md.get("claimed_at"),
            "last_spoke_at": r["last_used_at"].isoformat(),
            "age_seconds": round(age, 1),
            "watcher_alive": watcher_alive,
            "watcher_last_seen": (
                watcher_seen.isoformat() if watcher_seen else None
            ),
            # WATCH-RENDER-1: does a watcher OWN this seat's wake stream —
            # a different fact from `watcher_alive`, which only says one
            # beat. Absent row = "unheld", supplied here rather than by the
            # batch dict so the default lives in exactly one place.
            "watch": watch_by_seat.get(seat, {"state": "unheld"}),
            "farewell_at": pmd.get("farewell_at"),
            "death_certified": bool(md.get("death_certified")),
            "death": death,
            "undrained_mail_count": mail_n,
            "allocation": allocation,
        })

    # Names with NO seat row that still hold open mail — R8 parks these
    # (release frees the row, never the mail), and nothing served them until
    # now. '#'-channels are group surfaces, never allocatable names: skip.
    for addr, n in sorted(mail_by_addr.items()):
        if addr in seated_addresses or addr.startswith("#"):
            continue
        if project is not None:
            bare = addr.split("@", 1)[0]
            if bare != project and not bare.startswith(f"{project}-"):
                continue
        out.append({
            "address": addr,
            "entry_type": "mail-only",
            "project": None,
            "provider": None,
            "host": None,
            "hosts_seen": None,
            "session_key": None,
            "session_key_generated": False,
            "runtime": False,
            "preferred_seat": None,
            "claimed_at": None,
            "last_spoke_at": None,
            "age_seconds": None,
            "watcher_alive": None,
            "watcher_last_seen": None,
            "farewell_at": None,
            "death_certified": False,
            "death": death_by_seat.get(addr),
            "undrained_mail_count": n,
            "allocation": _allocation(None, n, None, None,
                                      root=_is_root(addr),
                                      fixed_reason=_fixed_reason(addr)),
        })
    return out


async def project_registry() -> list[dict]:
    """Step 8: every project the store knows — the address tree's roots.

    Two sources, merged: REGISTERED roots (the claim-path census) and
    projects only OBSERVED via seat rows (they predate the registry; they
    register organically on their next claim and are listed meanwhile so
    "every known project" is true from day one, no backfill migration).
    ``dormant`` mirrors the allocator's own clock: no activity within the
    seat-grace window. Facts plus that one policy field, allocator-style.
    """
    now = datetime.now(timezone.utc)
    pool = await get_pool()
    async with pool.acquire() as conn:
        reg_rows = await conn.fetch(
            """
            SELECT project, created_at, COALESCE(last_used_at, created_at) AS la
            FROM memories WHERE namespace = $1 AND scope = $2
            """,
            SEAT_NAMESPACE, PROJECT_REGISTRY_SCOPE,
        )
        seat_rows = await conn.fetch(
            """
            SELECT project, MIN(created_at) AS first_seen,
                   MAX(COALESCE(last_used_at, created_at)) AS la
            FROM memories WHERE namespace = $1 AND scope = $2
              AND project IS NOT NULL
            GROUP BY project
            """,
            SEAT_NAMESPACE, SEAT_SCOPE,
        )
    merged: dict[str, dict] = {}
    for r in seat_rows:
        merged[r["project"]] = {
            "project": r["project"],
            "first_seen": r["first_seen"],
            "last_active": r["la"],
            "registered": False,
        }
    for r in reg_rows:
        e = merged.setdefault(r["project"], {
            "project": r["project"], "first_seen": r["created_at"],
            "last_active": r["la"], "registered": True,
        })
        e["registered"] = True
        if r["created_at"] and (not e["first_seen"]
                                or r["created_at"] < e["first_seen"]):
            e["first_seen"] = r["created_at"]
        if r["la"] and (not e["last_active"] or r["la"] > e["last_active"]):
            e["last_active"] = r["la"]
    out = []
    for e in sorted(merged.values(),
                    key=lambda x: x["last_active"] or x["first_seen"] or now,
                    reverse=True):
        la = e["last_active"]
        out.append({
            "project": e["project"],
            "first_seen": e["first_seen"].isoformat() if e["first_seen"] else None,
            "last_active": la.isoformat() if la else None,
            "registered": e["registered"],
            "dormant": bool(la and (now - la).total_seconds()
                            > PROJECT_DORMANT_SECONDS),
        })
    return out


async def unknown_root_advisories(addrs: list[str]) -> list[str]:
    """Step 8 typo detection, ADDR-2 doctrine: WARN, never reject.

    A destination whose root is no known project, that names no person or
    exempt role, and behind which no seat or presence row exists, is
    probably a typo — the send still succeeds (queued mail is a feature and
    a not-yet-started project is legitimate), but the sender is told that
    nothing has ever listened there, because from the sender's side "never
    existed" and "slow to answer" are otherwise one picture.
    """
    candidates = []
    for a in addrs:
        a = (a or "").strip().lower()
        if not a or a.startswith("#"):
            continue
        candidates.append(a)
    if not candidates:
        return []
    pool = await get_pool()
    async with pool.acquire() as conn:
        projects = await _fetch_known_roots(conn)
        persons = {
            (r["name"] or "").strip().lower() for r in await conn.fetch(
                "SELECT name FROM principals WHERE type = 'human' AND active",
            )
        }
        known_addrs = {
            r["key"].split("/", 1)[1] for r in await conn.fetch(
                """
                SELECT key FROM memories
                WHERE namespace = $1 AND scope IN ($2, $3)
                  AND key = ANY($4::text[])
                """,
                SEAT_NAMESPACE, SEAT_SCOPE, PRESENCE_SCOPE,
                [f"seat/{a}" for a in candidates]
                + [f"presence/{a}" for a in candidates],
            )
        }
    out = []
    for a in candidates:
        bare = a.split("@", 1)[0]
        # A BARE name is a root declaration — O1 makes mailing a channel
        # that has never existed legitimate by design (seeding a project
        # before any session runs), so it must stay silent even when
        # unknown. Only a SUFFIXED name ASSERTS an existing root, and an
        # assertion nothing backs is what a typo looks like.
        if "-" not in bare:
            continue
        if bare in SEAT_EXEMPT_IDENTITIES or bare in persons:
            continue
        if a in known_addrs:
            continue
        if any(bare == p or bare.startswith(p + "-") for p in projects):
            continue
        out.append(
            f"{display_address(a)}: no registered project roots this address, no session has "
            f"ever held it, and nothing is listening there. Delivered and "
            f"stored — but if this is a typo, it will queue forever. Known "
            f"roots are served by GET /session/projects."
        )
    return out


# Step 13 (climb): how long a LANE must have been silent — across the lane
# row, every incarnation under it, and their presence — before an unhandled
# ask climbs to the project root. Lock 2: dormancy is a WINDOW, not a
# snapshot; a lane empty for two minutes between occupants is succession,
# not abandonment. 3× the live window, same style as the collision window's
# 2.5× — one existing clock multiplied for margin, no new number invented.
CLIMB_LANE_DWELL_SECONDS = SEAT_LIVE_SECONDS * 3


def _parse_tree_node(addr: str, roots: set[str]) -> tuple[str, str, str] | None:
    """Parse an address against the O4 grammar using KNOWN roots.

    Returns (kind, root, parent_address) — kind ∈ {"root", "lane",
    "incarnation"} — or None when no known root grammars the string (a
    role-named seat, a person, a channel: not tree-shaped, never climbed).
    Longest root wins, so 'projalpha-app-grok' parses under
    'projalpha-app' when that root exists, not under 'projalpha'.
    """
    bare = addr.split("@", 1)[0]
    root = max((r for r in roots
                if bare == r or bare.startswith(r + "-")),
               key=len, default=None)
    if root is None:
        return None
    if bare == root:
        return ("root", root, "")
    rest = bare[len(root) + 1:]
    if rest in LANE_PROVIDERS:
        return ("lane", root, root)
    head, dash, ordinal = rest.rpartition("-")
    if head in LANE_PROVIDERS and ordinal.isdigit():
        return ("incarnation", root, f"{root}-{head}")
    return None


async def climb_pass() -> dict:
    """Step 13: unHANDLED asks rise to the nearest living ancestor (O5's
    one exception to depth-is-ephemeral).

    Run by the scheduled janitor and on demand by admins. Per pass, per
    row: at most ONE level up,
    recorded in metadata so history survives. The row keeps its id, so
    threads and in_reply_to answers keep working at the new address, and
    the Step-12 discriminator keeps judging the climbed row.

    Who climbs: open, ASK-class letters whose Step-12 verdict is FALSE.
    True never climbs; UNKNOWN never climbs — the store does not act on a
    guess. Exempt roles never climb (Lock 3). Rows not shaped by the O4
    grammar (role seats, persons, channels) never climb.

    When: an INCARNATION climbs on death evidence for its holder — a cert
    surviving REG-DEATH-1's later-life voiding (Lock 1: a live-holder or
    presence-fresh row voids; a row that spoke after died_at voids), or a
    farewell the register has not voided. A goodbye alone is nothing (T5).
    A LANE climbs when the whole lane subtree has been silent longer than
    CLIMB_LANE_DWELL_SECONDS while the project shows fresh presence
    elsewhere — dormancy-while-ancestor-active; a fully quiet project
    climbs nothing, because quiet is not dead.
    """
    now = datetime.now(timezone.utc)
    climbed: list[dict] = []
    skipped = {"handled": 0, "unknown": 0, "not_tree": 0, "root": 0,
               "exempt": 0, "holder_alive": 0, "no_evidence": 0,
               "lane_active": 0, "project_quiet": 0}
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, key, value, user_id, metadata, created_at FROM memories
            WHERE namespace = $1 AND scope = $2
              AND COALESCE((metadata->>'archived')::bool, false) = false
              AND COALESCE(metadata->>'status', $3) = $3
              AND lower(COALESCE(metadata->>'intent', '')) = ANY($4::text[])
              AND COALESCE(metadata->>'thread_id', '') NOT LIKE 'huddle/%'
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, INBOX_OPEN, list(ASK_INTENTS),
        )
        if not rows:
            return {"climbed": [], "skipped": skipped}
        messages = [_row_to_inbox_message(dict(r)) for r in rows]
        await _mark_handled(conn, messages)
        roots = await _fetch_known_roots(conn)
    register = {e["address"]: e for e in await address_register(None)}
    # Project-level freshness: any register entry under the root that a
    # live session is beating (the ancestor-active half of Lock 2).
    def project_fresh(root: str) -> bool:
        for a, e in register.items():
            node = _parse_tree_node(a, roots)
            if node and node[1] == root and e["allocation"].get(
                    "reason") in ("live-holder", "presence-fresh"):
                return True
        return False

    def lane_subtree_quiet_since(lane: str, root: str) -> float | None:
        """Newest activity age across the lane and its incarnations;
        None when the subtree has no register entries at all."""
        ages = []
        for a, e in register.items():
            node = _parse_tree_node(a, roots)
            in_subtree = (a == lane) or (node is not None
                                         and node[2] == lane)
            if in_subtree and e.get("age_seconds") is not None:
                ages.append(e["age_seconds"])
        return min(ages) if ages else None

    async with pool.acquire() as conn:
        for row, m in zip(rows, messages, strict=True):
            if m.handled is True:
                skipped["handled"] += 1
                continue
            if m.handled is None:
                skipped["unknown"] += 1
                continue
            bare = m.to.split("@", 1)[0]
            if bare in SEAT_EXEMPT_IDENTITIES:
                skipped["exempt"] += 1
                continue
            node = _parse_tree_node(m.to, roots)
            if node is None:
                skipped["not_tree"] += 1
                continue
            kind, root, parent = node
            if kind == "root":
                skipped["root"] += 1
                continue
            reason = None
            if kind == "incarnation":
                entry = register.get(bare)
                if entry is None:
                    # No register entry at all: nothing has ever held the
                    # name — no death evidence exists either. Hold.
                    skipped["no_evidence"] += 1
                    continue
                if entry["allocation"].get("reason") in (
                        "live-holder", "presence-fresh"):
                    skipped["holder_alive"] += 1
                    continue
                # Death evidence AFTER REG-DEATH-1 voiding (the register
                # already applied it), or an unvoided farewell.
                if entry.get("death"):
                    reason = "holder-death-certified"
                elif entry.get("farewell_at"):
                    reason = "holder-farewell-observed"
                else:
                    skipped["no_evidence"] += 1
                    continue
            else:  # lane
                if not project_fresh(root):
                    skipped["project_quiet"] += 1
                    continue
                newest = lane_subtree_quiet_since(bare, root)
                if newest is not None and newest < CLIMB_LANE_DWELL_SECONDS:
                    skipped["lane_active"] += 1
                    continue
                reason = "lane-dormant-while-project-active"
            # PostgreSQL rechecks the snapshot predicate after a competing update.
            updated = await conn.fetchval(
                """
                UPDATE memories
                SET user_id = $1,
                    metadata = metadata || jsonb_build_object(
                        'climbed_from', $2::text,
                        'climbed_at', $3::text,
                        'climb_reason', $4::text)
                WHERE id = $5 AND user_id = $2
                  AND metadata IS NOT DISTINCT FROM $6::jsonb
                RETURNING id
                """,
                parent, m.to, now.isoformat(), reason, row["id"], row["metadata"],
            )
            if updated is None:
                continue
            climbed.append({"id": m.id, "from": m.to, "to": parent,
                            "reason": reason})
    return {"climbed": climbed, "skipped": skipped}


# Step 14 (sweep tuning): how old DEEP chatter may grow before its epoch is
# spent — O5's own 72h figure, not a new number. Applies only below a
# project root and never to ask-class mail.
DEEP_CHATTER_EPOCH_SECONDS = 259200  # 72h


async def sweep_pass(principal: str | None = None) -> dict:
    """Step 14: epoch expiry for deep CHATTER (O5 — depth is fragility).

    Chatter only, deep only: open letters that are NOT ask-class, addressed
    below a project root (lane / incarnation per the O4 grammar). Asks are
    NEVER swept — they belong to climb whatever their age; handled asks are
    their parties' to resolve, not the janitor's. Root-level mail is never
    swept (durability lives at the root). huddle/* threads are Band D's.

    Expiry, either condition: the addressed INCARNATION has death evidence
    (the epoch ended — chatter to a dead process is spent by definition), or
    the row is older than DEEP_CHATTER_EPOCH_SECONDS. Mechanism: resolved
    with resolved_by="system:epoch-sweep" — drains from default views,
    retrievable via include_resolved, reversible; never archive's hard hide.
    """
    now = datetime.now(timezone.utc)
    swept: list[dict] = []
    skipped = {"ask": 0, "root": 0, "not_tree": 0, "fresh": 0, "exempt": 0}
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, key, user_id, created_at, metadata FROM memories
            WHERE namespace = $1 AND scope = $2
              AND COALESCE((metadata->>'archived')::bool, false) = false
              AND COALESCE(metadata->>'status', $3) = $3
              AND COALESCE(metadata->>'thread_id', '') NOT LIKE 'huddle/%'
            """,
            INBOX_NAMESPACE, INBOX_SCOPE, INBOX_OPEN,
        )
        if not rows:
            return {"swept": [], "skipped": skipped}
        roots = await _fetch_known_roots(conn)
    register = {e["address"]: e for e in await address_register(None)}
    async with pool.acquire() as conn:
        for r in rows:
            md = _md({"metadata": r["metadata"]})
            if (md.get("intent") or "").strip().lower() in ASK_INTENTS:
                skipped["ask"] += 1
                continue
            to = r["user_id"]
            bare = to.split("@", 1)[0]
            if bare in SEAT_EXEMPT_IDENTITIES:
                skipped["exempt"] += 1
                continue
            node = _parse_tree_node(to, roots)
            if node is None:
                skipped["not_tree"] += 1
                continue
            kind, _root, _parent = node
            if kind == "root":
                skipped["root"] += 1
                continue
            age = (now - r["created_at"]).total_seconds()
            entry = register.get(bare)
            epoch_dead = bool(kind == "incarnation" and entry
                              and entry.get("death"))
            if not epoch_dead and age < DEEP_CHATTER_EPOCH_SECONDS:
                skipped["fresh"] += 1
                continue
            reason = ("incarnation-dead" if epoch_dead
                      else "older-than-epoch")
            updated = await conn.fetchval(
                """
                UPDATE memories
                SET metadata = COALESCE(metadata, '{}'::jsonb)
                    || jsonb_build_object(
                        'status', $1::text,
                        'resolved_at', $2::text,
                        'resolved_by', 'system:epoch-sweep',
                        'resolved_by_principal', $4::text,
                        'sweep_reason', $3::text)
                WHERE id = $5 AND user_id = $6
                  AND metadata IS NOT DISTINCT FROM $7::jsonb
                RETURNING id
                """,
                INBOX_RESOLVED, now.isoformat(), reason, principal,
                r["id"], to, r["metadata"],
            )
            if updated is None:
                continue
            swept.append({"id": r["key"], "to": to, "reason": reason})
    return {"swept": swept, "skipped": skipped}
