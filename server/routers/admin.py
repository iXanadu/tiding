import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from server.config import settings
from server.dependencies import admin_or_open, require_admin
from server.routers.principals import require_owner_for_protected_name
from server.services.smoke_gate import deny_smoke_mutation
from server.services.audit_service import audit
from server.models import (
    BulkDeleteRequest,
    BulkDeleteResponse,
    CleanupResponse,
    ClimbResponse,
    SweepResponse,
    DeletionQueueItem,
    DeletionQueueResponse,
    DeletionRejectRequest,
    DeletionRejectResponse,
    EstateTransferRequest,
    EstateTransferResponse,
    MailSignalIssueRequest,
    MailSignalIssueResponse,
    MailSignalListResponse,
    MailSignalRevokeResponse,
    MailSignalRow,
    MemoryListResponse,
    MemoryStatsResponse,
    MemoryUpdateRequest,
    MemoryUpdateResponse,
    ProjectAliasRow,
    ProjectRelabelRequest,
    ProjectRelabelResponse,
    ProjectRelabelReverseRequest,
    RoleAssignRequest,
    RoleRow,
)
from server.services.memory_service import (
    deletion_queue_list,
    deletion_queue_reject,
    estate_transfer,
)
from server.services.principal_service import get_principal
from server.services.project_partition import reject_working_scope
from server.services import inbox_authz, mail_signal, seat_homes, watch_progress
from server.services import address_roles, project_alias
from server.services.admin_service import (
    bulk_delete,
    cleanup_expired,
    get_stats,
    list_machines,
    list_memories,
    update_memory,
)
from server.write_validation import TokenCheckedRoute

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin", tags=["admin"], route_class=TokenCheckedRoute,
    dependencies=[Depends(deny_smoke_mutation)],
)


@router.get("/inbox-authz/report")
async def inbox_authz_report(_caller=Depends(require_admin)):
    return {
        **inbox_authz.report_snapshot(),
        **await seat_homes.report(),
        "mail_blocked_seats": await inbox_authz.report_mail_blocked_seats(),
        "watch_progress": await watch_progress.outage_report(),
    }


@router.put("/inbox-authz/seat-homes/{seat}")
async def update_seat_home(seat: str, project: str | None = Query(None),
                           caller=Depends(require_admin)):
    seat = seat.strip().lower()
    if not seat:
        raise HTTPException(422, detail="seat must be non-empty")
    if project is not None:
        try:
            project = project_alias.validate_project_name(project)
        except ValueError as exc:
            raise HTTPException(422, detail=str(exc)) from exc
    await seat_homes.change_home(seat, project, caller)
    return {"status": "ok"}


@router.get("/memories", response_model=MemoryListResponse)
async def list_memories_endpoint(
    namespace: str | None = Query(None, description="Namespace(s) to list, comma-separated for multiple"),
    scope: str | None = Query(None),
    user_id: str | None = Query(None),
    key_prefix: str | None = Query(None),
    search: str | None = Query(None),
    machine: str | None = Query(None, description="Filter by metadata.machine"),
    created_after: datetime | None = Query(None),
    created_before: datetime | None = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    sort_by: str = Query("key"),
    sort_order: str = Query("asc"),
    include_value: bool = Query(False),
    value_max_length: int = Query(200, ge=1, le=10000),
    _caller=Depends(admin_or_open),
):
    reject_working_scope(scope)
    ns_list = [ns.strip() for ns in namespace.split(",") if ns.strip()] if namespace else None
    logger.debug(f"LIST ns={ns_list} scope={scope} prefix={key_prefix} search={search}")
    try:
        total, items = await list_memories(
            namespaces=ns_list,
            scope=scope,
            user_id=user_id,
            key_prefix=key_prefix,
            search=search,
            machine=machine,
            created_after=created_after,
            created_before=created_before,
            offset=offset,
            limit=limit,
            sort_by=sort_by,
            sort_order=sort_order,
            include_value=include_value,
            value_max_length=value_max_length,
        )
        return MemoryListResponse(
            status="ok", total=total, offset=offset, limit=limit, items=items
        )
    except Exception as e:
        logger.exception("list_memories failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.get("/machines")
async def list_machines_endpoint(_caller=Depends(admin_or_open)):
    machines = await list_machines()
    return {"machines": machines}


@router.patch("/memories", response_model=MemoryUpdateResponse)
async def update_memory_endpoint(
    req: MemoryUpdateRequest,
    _caller=Depends(admin_or_open),
):
    reject_working_scope(req.scope)
    reject_working_scope(req.new_scope)
    logger.debug(f"UPDATE ns={req.namespace} key={req.key} scope={req.scope}")
    # A non-admin principal that reaches this surface (enrichment mode) must
    # hold write access to BOTH the source namespace and any move target —
    # new_namespace previously escaped every write check (2026-07-21 audit).
    from server.dependencies import check_namespace_access
    check_namespace_access(_caller, req.namespace, "write", force=True)
    if req.new_namespace and req.new_namespace != req.namespace:
        check_namespace_access(_caller, req.new_namespace, "write", force=True)
    try:
        updated = await update_memory(
            namespace=req.namespace,
            key=req.key,
            scope=req.scope,
            user_id=req.user_id,
            new_namespace=req.new_namespace,
            new_scope=req.new_scope,
            new_user_id=req.new_user_id,
            new_key=req.new_key,
            new_tags=req.new_tags,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Memory not found or no changes")
        return MemoryUpdateResponse(status="ok")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("update_memory failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.get("/stats", response_model=MemoryStatsResponse)
async def stats_endpoint(
    namespace: str | None = Query(None),
    by_scope: bool = Query(False),
    _caller=Depends(admin_or_open),
):
    logger.debug(f"STATS ns={namespace} by_scope={by_scope}")
    try:
        stats = await get_stats(namespace=namespace, by_scope=by_scope)
        return MemoryStatsResponse(status="ok", stats=stats)
    except Exception as e:
        logger.exception("get_stats failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


# A prefix is "broad" when it does not identify a specific record — it names a
# CLASS. `inbox/` matches every message ever sent; `inbox/<uuid>` matches one.
# The 2026-07-23 incident was exactly this distinction going unnoticed, so the
# rule is deliberately crude and errs toward asking: a prefix that is empty,
# very short, or ends at a path separator gets the extra gate.
_BROAD_MIN_LEN = 12


def _is_broad(req) -> bool:
    p = (req.key_prefix or "").strip()
    if len(p) < _BROAD_MIN_LEN:
        return True
    if p.endswith(("/", ":", "-", "_")):
        return True
    return False


def _blast_label(req) -> str:
    """The exact string a caller must echo back to run a broad delete.

    Deliberately built from the request itself so it cannot be guessed from the
    docs alone — you have to have read the refusal for THIS call, which means
    you have seen the match count it carried.
    """
    return f"{req.namespace}:{req.key_prefix}"


@router.post("/bulk-delete", response_model=BulkDeleteResponse)
async def bulk_delete_endpoint(
    req: BulkDeleteRequest,
    _caller=Depends(admin_or_open),
):
    reject_working_scope(req.scope)
    logger.debug(
        f"BULK DELETE ns={req.namespace} prefix={req.key_prefix} dry_run={req.dry_run}"
    )
    try:
        matched, sample = await bulk_delete(
            namespace=req.namespace,
            key_prefix=req.key_prefix,
            scope=req.scope,
            user_id=req.user_id,
            older_than_days=req.older_than_days,
            dry_run=True,
        )

        if req.dry_run:
            return BulkDeleteResponse(
                status="ok",
                deleted_count=0,
                matched_count=matched,
                dry_run=True,
                sample_keys=sample,
                guidance=(
                    f"DRY RUN — nothing was deleted. {matched} row(s) MATCH this "
                    f"predicate and WOULD be destroyed.\n"
                    f"Re-send with \"dry_run\": false to actually delete."
                    + (
                        f"\nThis prefix is broad: you must also send "
                        f'"i_understand_this_deletes": "{_blast_label(req)}".'
                        if _is_broad(req) else ""
                    )
                ),
            )

        # A broad predicate must be named, not stumbled into. Checked AFTER the
        # match count so the refusal can tell the caller what they nearly did.
        if _is_broad(req):
            expected = _blast_label(req)
            if (req.i_understand_this_deletes or "").strip() != expected:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"REFUSED: this predicate matches {matched} row(s) — a whole "
                        f"class of keys, not a specific one. To proceed, re-send with "
                        f'"i_understand_this_deletes": "{expected}". '
                        f"Prefer deleting exact keys one at a time."
                    ),
                )

        deleted, sample = await bulk_delete(
            namespace=req.namespace,
            key_prefix=req.key_prefix,
            scope=req.scope,
            user_id=req.user_id,
            older_than_days=req.older_than_days,
        )
        logger.warning(
            f"BULK DELETE EXECUTED ns={req.namespace} prefix={req.key_prefix} "
            f"deleted={deleted}"
        )
        # AUDIT-1: the largest-blast-radius write in the API. Executed
        # deletes only — dry runs destroy nothing and would bury the trail.
        await audit("admin.bulk_delete", _caller, {
            "namespace": req.namespace, "key_prefix": req.key_prefix,
            "scope": req.scope, "user_id": req.user_id,
            "older_than_days": req.older_than_days, "deleted": deleted,
        })
        return BulkDeleteResponse(
            status="ok",
            deleted_count=deleted,
            matched_count=deleted,
            dry_run=False,
            sample_keys=sample,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("bulk_delete failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/estate/transfer", response_model=EstateTransferResponse)
async def estate_transfer_endpoint(
    req: EstateTransferRequest,
    _caller=Depends(admin_or_open),
):
    """MEM-8: reassign a departed principal's destruction rights to an heir.

    Sets `custodian` on the rows the departed principal controls; `owner` is
    NEVER touched — attribution is immutable, a transferred row reads
    owner=<author>, custodian=<heir>. Correction needed no transfer
    (supersede is already open to successors); this moves only the right to
    destroy, deliberately, once, on the operator's word.
    """
    await require_owner_for_protected_name(req.from_principal, _caller)
    await require_owner_for_protected_name(req.to_principal, _caller)
    heir = await get_principal(req.to_principal.strip().lower())
    if heir is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"to_principal '{req.to_principal}' is not a known principal "
                f"— an estate cannot be transferred to a name that cannot "
                f"authenticate (typos here would strand destruction rights)."
            ),
        )
    try:
        rows = await estate_transfer(
            from_principal=req.from_principal,
            to_principal=req.to_principal,
            namespace=req.namespace,
            project=req.project,
            dry_run=req.dry_run,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not req.dry_run:
        logger.warning(
            f"ESTATE TRANSFER {req.from_principal} -> {req.to_principal} "
            f"ns={req.namespace} project={req.project} rows={rows}"
        )
        await audit("admin.estate_transfer", _caller, {
            "from_principal": req.from_principal,
            "to_principal": req.to_principal,
            "namespace": req.namespace, "project": req.project,
            "rows": rows,
        })
    return EstateTransferResponse(
        status="ok",
        from_principal=req.from_principal,
        to_principal=req.to_principal,
        rows=rows,
        dry_run=req.dry_run,
        guidance=(
            f"DRY RUN — {rows} row(s) would change custodian; re-send with "
            f'"dry_run": false to execute.'
            if req.dry_run else
            f"{rows} row(s) now carry custodian='{req.to_principal}'. "
            f"owner (authorship) is unchanged on every one."
        ),
    )


@router.get("/deletion-queue", response_model=DeletionQueueResponse)
async def deletion_queue_endpoint(
    limit: int = Query(200, ge=1, le=1000),
    _caller=Depends(admin_or_open),
):
    """MEM-8: rows flagged for physical destruction, awaiting review.

    Execute one by deleting it via /memory/forget (admin bypasses the
    controller gate); decline one via /admin/deletion-queue/reject, which
    restores its prior lifecycle status.
    """
    items = await deletion_queue_list(limit=limit)
    return DeletionQueueResponse(
        status="ok", items=[DeletionQueueItem(**i) for i in items]
    )


@router.post("/deletion-queue/reject", response_model=DeletionRejectResponse)
async def deletion_queue_reject_endpoint(
    req: DeletionRejectRequest,
    _caller=Depends(admin_or_open),
):
    reject_working_scope(req.scope)
    try:
        row = await deletion_queue_reject(
            namespace=req.namespace,
            key=req.key,
            scope=req.scope,
            user_id=req.user_id,
            project=req.project,
            actor_principal=(_caller or {}).get("name"),
            reason=req.reason,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"no deletion-flagged row '{req.key}' at that partition",
        )
    await audit("admin.deletion_queue.reject", _caller, {
        "namespace": req.namespace, "key": req.key, "scope": req.scope,
        "user_id": req.user_id, "project": req.project, "reason": req.reason,
    })
    return DeletionRejectResponse(status="ok", key=req.key)


@router.post("/inbox/climb", response_model=ClimbResponse)
async def climb_endpoint(_caller=Depends(admin_or_open)):
    """Step 13: run one climb pass — unhandled asks rise one level toward
    the project root on death evidence (incarnations) or dormancy-while-
    ancestor-active (lanes). Explicit and idempotent; the sweep cron is the
    intended caller. Never climbs on a guess: handled=UNKNOWN holds."""
    from server.services.session_registry import climb_pass
    try:
        result = await climb_pass()
        if result["climbed"]:
            logger.info("climb pass moved %d ask(s): %s",
                        len(result["climbed"]), result["climbed"])
        return ClimbResponse(status="ok", **result)
    except Exception:
        logger.exception("climb_pass failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/inbox/sweep", response_model=SweepResponse)
async def sweep_endpoint(_caller=Depends(admin_or_open)):
    """Step 14: epoch expiry for deep chatter (O5). Chatter only, deep only;
    asks are never swept (climb owns them); root mail never swept. Resolved
    with resolved_by=system:epoch-sweep — reversible, never hard-hidden."""
    from server.services.session_registry import sweep_pass
    try:
        result = await sweep_pass(principal=(_caller or {}).get("name"))
        if result["swept"]:
            logger.info("epoch sweep resolved %d row(s)", len(result["swept"]))
        return SweepResponse(status="ok", **result)
    except Exception:
        logger.exception("sweep_pass failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.get("/inbox/unanswered")
async def unanswered_endpoint(
    min_age_hours: float = Query(4.0, ge=0, le=8760),
    limit: int = Query(100, ge=1, le=1000),
    _caller=Depends(admin_or_open),
):
    """ADDR-2 / the store's half: ASK-class mail NOBODY HAS EVER READ.

    Built for Projalpha to poll. The split is deliberate and is the 2026-07-27
    ratified one: engram says WHAT HAS NOT BEEN READ (a fact it owns), AB says
    WHETHER ANYONE IS HOME (a verdict only the spawner can make, because it
    performs the turns — a heartbeat outlives an exit and never observes one).
    Neither half is actionable alone. Together they are: an idle agent plus an
    unread ask is a nudge; a dead address plus an unread ask is an escalation.

    Returns facts only. No gating, no rerouting, no refusal to deliver — mail
    to an address with nobody home is still valid mail, and a store that
    second-guesses delivery on a signal that lies in both directions would
    drop real work.
    """
    from server.services.memory_service import unanswered_asks
    try:
        rows = await unanswered_asks(min_age_hours=min_age_hours, limit=limit)
        return {"status": "ok", "count": len(rows),
                "min_age_hours": min_age_hours, "unanswered": rows}
    except Exception:
        logger.exception("unanswered_asks failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/cleanup", response_model=CleanupResponse)
async def cleanup_endpoint(
    batch_size: int = Query(None, ge=1, le=10000),
    _caller=Depends(admin_or_open),
):
    logger.debug("CLEANUP triggered manually")
    try:
        size = batch_size or settings.cleanup_batch_size
        deleted = await cleanup_expired(batch_size=size)
        return CleanupResponse(status="ok", deleted_count=deleted)
    except Exception as e:
        logger.exception("cleanup_expired failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


# ── WEBPUSH-1: the mail signal ─────────────────────────────────────────────
# Issue/list/revoke live under /admin on purpose: the public edge never
# forwards /admin, so a cloud agent can neither mint nor re-point its own
# signal. The operator issues one on the owner's word and hands the URL over
# by hand — never by engram mail, which every fleet reader can read.


@router.post("/signal", response_model=MailSignalIssueResponse)
async def issue_mail_signal(
    req: MailSignalIssueRequest,
    caller=Depends(admin_or_open),
):
    address = req.address.strip().lower()
    principal_name = (req.principal or address).strip().lower()
    await require_owner_for_protected_name(address.partition("@")[0], caller)
    await require_owner_for_protected_name(principal_name, caller)
    principal = await get_principal(principal_name)
    if principal is None or not principal.get("active"):
        raise HTTPException(
            status_code=422,
            detail=(
                f"principal '{principal_name}' is not an active principal — a "
                f"signal is tied to a login so that deactivating the login "
                f"kills the signal. Mint the principal first, or pass "
                f"'principal' explicitly."
            ),
        )
    row, raw_key = await mail_signal.issue_signal(
        address=address,
        principal=principal_name,
        issued_by=(caller or {}).get("name") if caller else None,
        authorize_existing=lambda name, conn: require_owner_for_protected_name(
            name, caller, conn=conn,
        ),
    )
    await audit(
        "mail_signal.issue", caller,
        {"address": address, "principal": principal_name, "signal_id": row["id"]},
    )
    logger.info("MAIL SIGNAL issued address=%s principal=%s id=%s",
                address, principal_name, row["id"])
    return MailSignalIssueResponse(
        status="ok",
        signal=MailSignalRow(**row),
        path=mail_signal.SIGNAL_PATH_PREFIX + raw_key,
        note=(
            "Shown once — only its hash is stored. Hand the full URL "
            "(public base + path) to the owner to paste into the agent; do "
            "NOT send it by engram mail. Any earlier signal for this address "
            "is now revoked."
        ),
    )


@router.get("/signal", response_model=MailSignalListResponse)
async def list_mail_signals(
    include_revoked: bool = Query(False),
    _caller=Depends(admin_or_open),
):
    rows = await mail_signal.list_signals(include_revoked=include_revoked)
    return MailSignalListResponse(
        status="ok", signals=[MailSignalRow(**r) for r in rows])


@router.delete("/signal/{address}", response_model=MailSignalRevokeResponse)
async def revoke_mail_signal(
    address: str,
    caller=Depends(admin_or_open),
):
    await require_owner_for_protected_name(address.partition("@")[0], caller)
    revoked = await mail_signal.revoke_signal(
        address,
        authorize_existing=lambda name, conn: require_owner_for_protected_name(
            name, caller, conn=conn,
        ),
    )
    await audit("mail_signal.revoke", caller,
                {"address": address.strip().lower(), "revoked": revoked})
    logger.info("MAIL SIGNAL revoked address=%s count=%s", address, revoked)
    return MailSignalRevokeResponse(
        status="ok", address=address.strip().lower(), revoked=revoked)


# --- PROJECT-RENAME-1: relabel a renamed project ---------------------------

@router.get("/projects/aliases", response_model=list[ProjectAliasRow])
async def list_project_aliases(caller=Depends(admin_or_open)):
    return [ProjectAliasRow(**r) for r in await project_alias.list_aliases()]


@router.post("/projects/relabel", response_model=ProjectRelabelResponse)
async def relabel_project(req: ProjectRelabelRequest,
                          caller=Depends(admin_or_open)):
    """Merge one or more old project names into the current one.

    DRY RUN BY DEFAULT: the response lists every row count and every
    same-key collision (and the archive key it would get) without moving
    anything. Re-send with dry_run=false to do it.
    """
    actor = (caller or {}).get("name") if caller else None
    try:
        result = await project_alias.relabel(
            req.sources, req.target, dry_run=req.dry_run, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not req.dry_run:
        await audit("admin.project_relabel", caller, {
            "sources": [a["old_name"] for a in result["aliases"]],
            "target": result["target"], "moved": result["moved"],
            "renamed": len(result["renamed"]),
        })
    return ProjectRelabelResponse(
        **result,
        guidance=(
            "DRY RUN: nothing moved. Re-send with dry_run=false to apply."
            if req.dry_run else
            "Done. The old names are now aliases: memory calls and mail to "
            "them reach the target. Point each folder's cfg at the target "
            "when convenient. Undo one source with POST "
            "/admin/projects/relabel/reverse."
        ),
    )


@router.post("/projects/relabel/reverse")
async def reverse_project_relabel(req: ProjectRelabelReverseRequest,
                                  caller=Depends(admin_or_open)):
    actor = (caller or {}).get("name") if caller else None
    try:
        result = await project_alias.reverse(req.source, req.target, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await audit("admin.project_relabel_reverse", caller, result)
    return {"status": "ok", **result}


# --- ROLE-1: owner-assigned roles ------------------------------------------

@router.get("/roles", response_model=list[RoleRow])
async def list_roles(caller=Depends(admin_or_open)):
    return [RoleRow(**r) for r in await address_roles.list_roles()]


@router.put("/roles/{role}")
async def assign_role(role: str, req: RoleAssignRequest,
                      caller=Depends(admin_or_open)):
    """Give a role to an agent — the first assignment or a handover. The new
    holder hears the role's mailbox at once, including mail still open from
    the previous holder's tenure."""
    actor = (caller or {}).get("name") if caller else None
    try:
        result = await address_roles.assign(role, req.holder, actor=actor)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if result["changed"]:
        await audit("admin.role_assign", caller, {
            "role": result["role"], "holder": result["holder"],
            "previous": result["previous"]})
    return {"status": "ok", **result}


@router.delete("/roles/{role}")
async def retire_role(role: str, caller=Depends(admin_or_open)):
    actor = (caller or {}).get("name") if caller else None
    if not await address_roles.unassign(role, actor=actor):
        raise HTTPException(status_code=404, detail=f"no role '{role}'")
    await audit("admin.role_retire", caller, {"role": role})
    return {"status": "ok", "role": role, "retired": True}


@router.get("/roles/{role}/history", response_model=list[RoleRow])
async def role_history(role: str, caller=Depends(admin_or_open)):
    return [RoleRow(**r) for r in await address_roles.history(role)]
