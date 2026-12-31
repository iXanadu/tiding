"""Server-held delivery state, fenced by the live watch and its seat grant."""

import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

import asyncpg
from fastapi import HTTPException

from server.auth import invalid_token_detail
from server.db import get_pool
from server.dependencies import check_namespace_access, get_current_principal
from server.services import inbox_authz, project_alias
from server.services.delivery_cursor import (
    beginning_position,
    capture_delivery_snapshot,
    completed_position,
    encode_delivery_arm,
    encode_delivery_token,
    listen_context,
)
from server.services.identity import admin_listen_expansion, validate_address, validate_listen_set
from server.services.memory_service import (
    INBOX_NAMESPACE,
    SEAT_EXEMPT_IDENTITIES,
    SEAT_SCOPE,
    WATCH_EXPIRY_SECONDS,
    WATCH_SCOPE,
    WATCH_USER_ID,
    short_watch_host,
    watch_claim_is_fresh,
)
from server.services.principal_service import PrincipalCredential, credential_active_on
from server.shutdown import shutting_down

WATCH_PROGRESS_VERSION = 1
_commit_db_errors = 0

_SEAT_MATCH = "namespace=$1 AND scope=$2 AND user_id='global' AND key=$3 AND project=$4"
_WATCH_MATCH = "namespace=$1 AND scope=$2 AND user_id=$3 AND key=$4 AND project=''"
_GRANT = "COALESCE(metadata->>'granted_at', metadata->>'claimed_at')::timestamptz"


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _obj(value):
    return json.loads(value) if isinstance(value, str) else value


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _conflict(code="watch_displaced", **extra):
    detail = {"code": code, **{key: value for key, value in extra.items() if value is not None}}
    return HTTPException(409, detail=detail)


def _lease_lost(md, *, live):
    if live:
        holder = (md or {}).get("armed_by") or (md or {}).get("nonce")
        return _conflict("watch_displaced", holder=holder)
    return _conflict("watch_lease_expired")


@dataclass(frozen=True)
class WatchCaller:
    principal: dict
    credential: PrincipalCredential
    host: str | None


def identity(request, *, need_read=True):
    principal = get_current_principal(request)
    credential = getattr(request.state, "principal_credential", None)
    if not principal or not credential:
        raise HTTPException(401, detail=invalid_token_detail())
    check_namespace_access(principal, INBOX_NAMESPACE, "write", force=True)
    if need_read:
        check_namespace_access(principal, INBOX_NAMESPACE, "read", force=True)
    return WatchCaller(principal, credential, short_watch_host(request.headers.get("x-engram-machine")))


async def _credential(conn, caller, *, need_read=True):
    principal = caller.principal
    current = await conn.fetchrow(
        "SELECT name, is_admin, read_namespaces, write_namespaces FROM principals WHERE id=$1 AND active",
        UUID(principal["id"]),
    )
    if (not current or current["name"] != principal["name"]
            or current["is_admin"] != principal["is_admin"]
            or not await credential_active_on(conn, caller.credential)):
        raise HTTPException(401, detail=invalid_token_detail())
    check_namespace_access(dict(current), INBOX_NAMESPACE, "write", force=True)
    if need_read:
        check_namespace_access(dict(current), INBOX_NAMESPACE, "read", force=True)


async def authorized_listen(conn, caller, addresses):
    principal = caller.principal
    policy = inbox_authz.Decision("watch-progress", principal, "enforce")
    expanded = inbox_authz.expand_principal_listen_set(principal, addresses)
    aliases = principal.get("listen_aliases") or ()
    expanded += [
        principal["name"] + sep + host
        for base, sep, host in (address.partition("@") for address in addresses)
        if base in aliases
    ]
    expanded += admin_listen_expansion(addresses)
    async with project_alias.snapshot(conn):
        expanded += await project_alias.expand_listen_set(expanded, connection=conn)
        expanded = list(dict.fromkeys(expanded))
        held = await inbox_authz.held_addresses(
            conn, policy, expanded, bound_only=caller.credential.kind == "session",
        )
    if set(addresses) - held:
        raise HTTPException(403, detail={"code": "inbox_address_not_held"})
    return [address for address in expanded if address in held]


async def _occupancy(conn, seat, project):
    return await conn.fetchrow(
        f"SELECT metadata, {_GRANT} AS grant FROM memories WHERE {_SEAT_MATCH} FOR SHARE",
        INBOX_NAMESPACE, SEAT_SCOPE, f"seat/{seat}", project,
    )


def _occupies(row, principal, seat, project, nonce):
    if row is None or row["grant"] is None:
        return False
    md = _obj(row["metadata"])
    return (
        bool(nonce and md.get("session_key"))
        and nonce == md.get("session_nonce")
        and principal["id"] == md.get("claimant_principal_id")
        and (principal["key_kind"] != "session" or (
            principal["bound_seat"] == seat
            and principal["bound_project"] == project
            and principal["bound_nonce"] == nonce
            and principal["bound_session_key"] == md["session_key"]
            and str(principal["key_id"]) == md.get("session_credential_id")
        ))
    )


async def claim_binding(conn, req, caller, seat, key, listen, seat_nonce):
    try:
        reader = validate_address(req.reader_identity)
        addresses = list(dict.fromkeys(validate_listen_set(listen)))
        project = project_alias.validate_project_name(req.project)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    async with project_alias.snapshot(conn):
        project = project_alias.canonical(project)
    host = short_watch_host(reader.partition("@")[2])
    if reader.partition("@")[0] != seat or not host:
        raise HTTPException(422, detail={"code": "watch_reader_mismatch"})

    principal = caller.principal
    shared = seat in SEAT_EXEMPT_IDENTITIES
    occupancy = None if shared else await _occupancy(conn, seat, project)
    if shared:
        if (host == "fleet" or "@" not in key or host != short_watch_host(key.partition("@")[2])
                or caller.host not in (None, host) or caller.credential.kind == "session"):
            raise HTTPException(403, detail={"code": "watch_shared_host_required"})
        session_key, grant = None, None
    else:
        if not _occupies(occupancy, principal, seat, project, seat_nonce):
            return None, None
        md = _obj(occupancy["metadata"])
        if short_watch_host(md.get("host")) != host:
            raise HTTPException(403, detail={"code": "watch_reader_mismatch"})
        session_key, grant = _digest(md["session_key"]), occupancy["grant"]

    await _credential(conn, caller)
    await authorized_listen(conn, caller, addresses)
    binding = {
        "namespace": INBOX_NAMESPACE, "principal": principal["id"], "project": project,
        "seat": seat, "key": key, "host": host, "reader": reader, "session": session_key,
        "listen_set": addresses, "filters": req.filters.model_dump(exclude={"include_existing"}),
    }
    return binding, grant


def state(row):
    return {
        "subscription": row["subscription"], "epoch": str(row["epoch"]),
        "revision": row["revision"], "delivery_arm": row["arm"],
        "mail_next": row["mail_next"], "wake_next": row["wake_next"],
        "mail_more": row["mail_more"], "wake_more": row["wake_more"],
        "bootstrap_phase": _obj(row["bootstrap"])["phase"],
        "expiry_seconds": WATCH_EXPIRY_SECONDS,
    }


async def lock_watch(conn, key):
    return await conn.fetchrow(
        f"SELECT id, metadata FROM memories WHERE {_WATCH_MATCH} FOR UPDATE",
        INBOX_NAMESPACE, WATCH_SCOPE, WATCH_USER_ID, key,
    )


async def retry_grant(conn, watch, binding, grant, nonce, seat_nonce, attempt):
    md = _obj(watch["metadata"]) if watch else {}
    if (not md.get("subscription") or md.get("nonce") != nonce
            or md.get("seat_nonce") != seat_nonce
            or not watch_claim_is_fresh(md, datetime.now(timezone.utc))):
        return None
    row = await conn.fetchrow(
        "SELECT * FROM watch_progress WHERE subscription=$1 FOR UPDATE", md["subscription"],
    )
    if (row and row["attempt"] == attempt and str(row["epoch"]) == md.get("epoch")
            and row["current_grant"] == grant
            and _same_binding(row, binding)):
        await renew(conn, watch["id"])
        return state(row)
    return None


def _same_binding(row, binding):
    return {k: v for k, v in _obj(row["binding"]).items() if k != "grant"} == binding


async def can_replace_predecessor(conn, watch, binding, grant, seat_nonce, predecessor_nonce):
    """Require both the old watch nonce and the same registered session."""
    md = _obj(watch["metadata"]) if watch else {}
    if (not predecessor_nonce or grant is None or not md.get("subscription")
            or md.get("nonce") != predecessor_nonce or md.get("seat_nonce") != seat_nonce):
        return False
    row = await conn.fetchrow(
        "SELECT * FROM watch_progress WHERE subscription=$1 FOR UPDATE", md["subscription"],
    )
    return bool(row and str(row["epoch"]) == md.get("epoch")
                and row["current_grant"] == grant and _same_binding(row, binding))


async def open_grant(conn, binding, grant, attempt, include_existing, verdict):
    row = await conn.fetchrow(
        """
        SELECT * FROM watch_progress
        WHERE binding - 'grant' = $1::jsonb AND current_grant IS NOT DISTINCT FROM $2
        FOR UPDATE
        """,
        _json(binding), grant,
    )
    epoch = uuid4()
    if row:
        row = await conn.fetchrow(
            """
            UPDATE watch_progress SET epoch=$2, attempt=$3, offers='{}', updated_at=NOW()
            WHERE subscription=$1 RETURNING *
            """,
            row["subscription"], epoch, attempt,
        )
    else:
        original = grant.isoformat() if grant else "shared"
        payload = _json({**binding, "grant": original})
        subscription = _digest(payload)
        context = listen_context(binding["listen_set"])
        snap = await capture_delivery_snapshot(conn)
        bootstrap = {
            "phase": "history" if include_existing else "pending",
            "next": encode_delivery_token(beginning_position(stream="mail", context=context)),
            "catch_up_after": verdict.get("catch_up_after"),
            "addresses": {}, "directive_count": 0, "authority_count": 0,
        }
        row = await conn.fetchrow(
            """
            INSERT INTO watch_progress (
                subscription, binding, current_grant, arm, mail_next, wake_next,
                mail_more, wake_more, bootstrap, revision, epoch, attempt, offers, updated_at
            ) VALUES ($1,$2,$3,$4,$5,$6,false,false,$7,0,$8,$9,'{}',NOW()) RETURNING *
            """,
            subscription, payload, grant, encode_delivery_arm(snap, context=context),
            encode_delivery_token(completed_position(snap, stream="mail", context=context)),
            encode_delivery_token(completed_position(snap, stream="wake", context=context)),
            _json(bootstrap), epoch, attempt,
        )
    await conn.execute(
        f"""UPDATE memories
            SET metadata=metadata || jsonb_build_object(
                'subscription', $5::text, 'epoch', $6::text, 'last_beat', clock_timestamp()::text
            )
            WHERE {_WATCH_MATCH}""",
        INBOX_NAMESPACE, WATCH_SCOPE, WATCH_USER_ID, binding["key"],
        row["subscription"], str(epoch),
    )
    return state(row)


@asynccontextmanager
async def fenced(fence, caller, *, release=False, reconcile=False):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        binding = _obj(await conn.fetchval(
            "SELECT binding FROM watch_progress WHERE subscription=$1", fence.subscription,
        ))
        if (not binding or binding["namespace"] != INBOX_NAMESPACE
                or binding["seat"] != fence.seat or binding["principal"] != caller.principal["id"]):
            raise _conflict()

        occupancy = None
        if binding["grant"] == "shared":
            if caller.host not in (None, binding["host"]):
                raise _conflict()
        else:
            occupancy = await _occupancy(conn, fence.seat, binding["project"])
        watch = await lock_watch(conn, binding["key"])
        md = _obj(watch["metadata"]) if watch else {}
        same = (
            md.get("nonce") == fence.nonce
            and md.get("epoch") == str(fence.epoch)
            and md.get("subscription") == fence.subscription
        )
        live = bool(watch and watch_claim_is_fresh(md, datetime.now(timezone.utc)))
        if not same or (not release and not live):
            raise _lease_lost(md, live=live and not same)
        if occupancy is None and binding["grant"] != "shared":
            raise _lease_lost(md, live=False)
        if occupancy:
            if not _occupies(occupancy, caller.principal, fence.seat, binding["project"], md.get("seat_nonce")):
                raise _lease_lost(md, live=True)
            seat_meta = _obj(occupancy["metadata"])
            if (binding["host"] != short_watch_host(seat_meta.get("host"))
                    or binding["session"] != _digest(seat_meta["session_key"])):
                raise _lease_lost(md, live=True)
        row = await conn.fetchrow(
            "SELECT * FROM watch_progress WHERE subscription=$1 FOR UPDATE", fence.subscription,
        )
        if (not row or row["epoch"] != fence.epoch
                or (occupancy and row["current_grant"] != occupancy["grant"])):
            raise _conflict()
        await _credential(conn, caller, need_read=not release)
        allowed = None
        if not release:
            if not reconcile and row["revision"] != fence.expected_revision:
                raise _conflict("watch_revision_conflict")
            allowed = await authorized_listen(conn, caller, binding["listen_set"])
        yield conn, watch["id"], row, allowed


async def renew(conn, watch_id, beat=None):
    fields = {}
    if beat and beat.fetched_through is not None:
        try:
            fetched = datetime.fromisoformat(beat.fetched_through)
            if fetched.tzinfo is None:
                raise ValueError("missing timezone")
        except ValueError as exc:
            raise HTTPException(422, detail={"code": "watch_fetched_through_invalid"}) from exc
        fields["fetched_through"] = fetched.isoformat()
    if beat and beat.reader_attached is not None:
        now = datetime.now(timezone.utc)
        fields.update(
            reader_attached=beat.reader_attached,
            reader_observed_at=min(beat.reader_observed_at or now, now).isoformat(),
        )
    await conn.execute(
        """
        UPDATE memories
        SET metadata=metadata || $2::jsonb || jsonb_build_object('last_beat', clock_timestamp()::text),
            last_used_at=CASE WHEN $3 THEN NOW() ELSE last_used_at END
        WHERE id=$1
        """,
        watch_id, _json(fields), beat is not None,
    )


async def beat(fence, caller, req=None):
    async with fenced(fence, caller) as (conn, watch_id, _, _):
        await renew(conn, watch_id, req)
    return {"verdict": "holder", "seat": fence.seat}


async def release(fence, caller):
    async with fenced(fence, caller, release=True) as (conn, watch_id, _, _):
        await conn.execute("DELETE FROM memories WHERE id=$1", watch_id)
    return {"verdict": "released", "seat": fence.seat}


async def load_fetch(fence, caller):
    async with fenced(fence, caller) as (_, _, row, allowed):
        return row, allowed


async def register_offers(fence, caller, seq, pages, read_addresses, highwater):
    async with fenced(fence, caller) as (conn, watch_id, row, allowed):
        if allowed != read_addresses:
            raise HTTPException(403, detail={"code": "watch_listen_changed"})
        if shutting_down.is_set():
            return False
        offers = _obj(row["offers"])
        now = datetime.now(timezone.utc).isoformat()
        for stream, page in pages.items():
            slot = offers.get(stream, {})
            prior_seq = slot.get("highwater", 0)
            prior_page = slot.get("page")
            if seq <= prior_seq or (
                highwater[stream] != prior_seq and (not prior_page or prior_page.get("start") != page["start"])
            ):
                raise _conflict("watch_fetch_stale")
            first_offer = row["updated_at"].isoformat() if prior_page else now
            offers[stream] = {
                "highwater": seq, "seq": seq, "page": page,
                "first_offered_at": slot.get("first_offered_at", first_offer),
            }
        await conn.execute(
            "UPDATE watch_progress SET offers=$2, updated_at=NOW() WHERE subscription=$1",
            fence.subscription, _json(offers),
        )
        await renew(conn, watch_id)
    return True


async def commit(req, caller):
    async with fenced(req, caller, reconcile=True) as (conn, _, row, _):
        operation = req.model_dump(mode="json")
        if row["revision"] == req.expected_revision + 1 and _obj(row["last_commit"]) == operation:
            return state(row)
        if row["revision"] != req.expected_revision:
            raise _conflict("watch_revision_conflict")
        if (_obj(row["last_commit"]) or {}).get("op_uuid") == str(req.op_uuid):
            raise _conflict("watch_commit_reused")
        offers = _obj(row["offers"])
        positions = dict(row)
        for stream, seq in req.accepted.items():
            slot = offers.get(stream, {})
            if slot.get("seq") != seq:
                raise _conflict("watch_offer_conflict")
            page = slot["page"]
            if stream == "bootstrap":
                positions["bootstrap"] = _json(page["bootstrap"])
            else:
                positions[f"{stream}_next"] = page["next"]
                positions[f"{stream}_more"] = page["more"]
            offers[stream] = {"highwater": seq}
        # A split commit invalidates old-revision offers but retains the
        # uncommitted frontier and outage age of omitted streams.
        for slot in offers.values():
            slot.pop("seq", None)
        row = await conn.fetchrow(
            """
            UPDATE watch_progress
            SET mail_next=$2, wake_next=$3, mail_more=$4, wake_more=$5, bootstrap=$6,
                offers=$7, revision=revision+1, last_commit=$8, updated_at=NOW()
            WHERE subscription=$1 RETURNING *
            """,
            req.subscription, positions["mail_next"], positions["wake_next"],
            positions["mail_more"], positions["wake_more"], positions["bootstrap"],
            _json(offers), _json(operation),
        )
        return state(row)


def record_commit_failure(exc):
    """Count database failures served by this primary process."""
    global _commit_db_errors
    if isinstance(exc, (asyncpg.PostgresError, asyncpg.InterfaceError, OSError)):
        _commit_db_errors += 1


async def outage_report():
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT binding->>'reader' AS reader, binding->>'project' AS project
        FROM watch_progress
        WHERE EXISTS (
            SELECT 1 FROM jsonb_each(offers) AS stream(name, slot)
            WHERE slot ? 'page'
              AND COALESCE((slot->>'first_offered_at')::timestamptz, updated_at)
                    < NOW() - interval '60 seconds'
        )
        ORDER BY project, reader, subscription
        """,
    )
    return {
        "overdue_subscriptions": len(rows),
        "subscriptions": [dict(row) for row in rows],
        "commit_db_errors": _commit_db_errors,
    }


async def carry_grant(conn, seat, project, old_meta, new_meta):
    old_grant = old_meta.get("granted_at") or old_meta.get("claimed_at")
    new_grant = new_meta.get("granted_at") or new_meta.get("claimed_at")
    if not old_grant or not new_grant or old_grant == new_grant:
        return
    await conn.execute(
        """
        UPDATE watch_progress SET current_grant=$1::text::timestamptz, updated_at=NOW()
        WHERE current_grant=$2::text::timestamptz
          AND binding @> $3::jsonb
        """,
        new_grant, old_grant, _json({
            "namespace": INBOX_NAMESPACE, "key": f"watch/{seat}", "project": project,
            "principal": new_meta["claimant_principal_id"], "session": _digest(new_meta["session_key"]),
        }),
    )


async def sweep_retired_grants(limit=100):
    pool = await get_pool()
    async with pool.acquire() as conn:
        candidates = await conn.fetch(
            f"""
            SELECT subscription, binding, current_grant FROM watch_progress p
            WHERE current_grant IS NOT NULL AND binding->>'namespace'=$1
              AND NOT EXISTS (
                  SELECT 1 FROM memories
                  WHERE namespace=$1 AND scope=$2 AND user_id='global'
                    AND project=p.binding->>'project' AND key='seat/' || (p.binding->>'seat')
                    AND NULLIF(metadata->>'session_key', '') IS NOT NULL
                    AND {_GRANT} = p.current_grant
              )
            ORDER BY updated_at, subscription LIMIT $3
            """,
            INBOX_NAMESPACE, SEAT_SCOPE, limit,
        )
        deleted = 0
        for candidate in candidates:
            binding = _obj(candidate["binding"])
            grant = candidate["current_grant"]
            async with conn.transaction():
                occupancy = await _occupancy(conn, binding["seat"], binding["project"])
                if occupancy and occupancy["grant"] == grant:
                    continue
                await lock_watch(conn, binding["key"])
                # A rotation after candidate selection may have moved current_grant.
                deleted += await conn.fetchval(
                    """
                    WITH deleted AS (
                        DELETE FROM watch_progress WHERE subscription=$1 AND current_grant=$2
                        RETURNING 1
                    ) SELECT count(*) FROM deleted
                    """,
                    candidate["subscription"], grant,
                )
        return deleted
