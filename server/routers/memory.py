import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from time import monotonic

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from server.config import settings
from server.shutdown import shutting_down
from server.services import inbox_notify
from server.services.watch_claim import watch_beat
from server.standby import reject_scope
from server.dependencies import (
    check_namespace_access,
    check_namespaces_access,
    get_current_principal,
    resolve_read_namespaces,
)
from server.models import (
    ProjectInfoResponse,
    MemorySupersedeRequest,
    MemorySupersedeResponse,
    InboxAckRequest,
    InboxAckResponse,
    InboxBanner,
    InboxListRequest,
    InboxListResponse,
    InboxUnreadSender,
    InboxUnreadSummaryRequest,
    InboxUnreadSummaryResponse,
    InboxResolveRequest,
    InboxResolveThreadRequest,
    InboxResolveThreadResponse,
    InboxSendRequest,
    InboxSendResponse,
    InboxWaitRequest,
    InboxWaitResponse,
    WakePollRequest,
    WakeEvent,
    WakeRequest,
    WakeResponse,
    MemoryFlagDeletionRequest,
    MemoryFlagDeletionResponse,
    MemoryForgetRequest,
    MemoryForgetResponse,
    MemoryGetRequest,
    MemoryGetResponse,
    MemoryKeysRequest,
    MemoryKeysResponse,
    KeyEntry,
    MemorySearchRequest,
    MemorySearchResponse,
    MemorySetRequest,
    MemorySetResponse,
    PresenceUpdateRequest,
    PresenceUpdateResponse,
    RosterEntry,
    RosterRequest,
    RosterResponse,
)
from server.services.audit_service import audit
from server.services.display_names import display_address
from server.services import mail_signal
from server.services.principal_service import is_principal_credential_active
from server.services.identity import (
    ADMIN_FLEET,
    autocorrect_address,
    is_unqualified_admin,
    validate_listen_set,
)
from server.services.session_registry import SEAT_SCOPE, unknown_root_advisories
from server.services.inbox_guidance import (
    ack_guidance,
    archive_guidance,
    inbox_list_guidance,
    resolve_guidance,
    send_guidance,
)
from server.services import project_alias, role_mail
from server.db import get_pool
from server.request_logging import provenance_project
from server.services.request_log import record_lesson_reads
from server.services.project_partition import (
    implicit_project_mutation, project_partition, reject_working_scope,
)
from server.services.memory_service import (
    commit_watermark,
    compute_version,
    FORWARD_WINDOW_LIMIT,
    WATERMARK_CURSOR_SLACK,
    WAKE_SCOPE,
    wake_list_fresh,
    wake_send,
    INBOX_NAMESPACE,
    INBOX_SCOPE,
    HIDDEN_STATUSES,
    PRESENCE_SCOPE,
    ForgetDenied,
    OwnershipConflict,
    VersionConflict,
    inbox_ack,
    inbox_archive,
    inbox_banner,
    inbox_counts,
    inbox_unread_by_sender,
    inbox_list_page,
    inbox_resolve,
    inbox_resolve_thread,
    inbox_send,
    inbox_owner_message,
    memory_flag_deletion,
    memory_forget,
    memory_get,
    memory_keys,
    memory_search,
    memory_set,
    memory_supersede,
    supersede_stamp,
    partition_siblings,
    presence_farewell,
    presence_update,
    presence_watcher_beat,
    recipient_liveness,
    reply_seat_retarget,
    send_cost_facts,
    reply_thread_of,
    roster_directory,
    roster_list,
)

from server.services.inbox_authz import (
    Decision, decision, inbox_read_scope, session_report,
)
from server.services.delivery_cursor import (
    DeliveryCursorError,
    beginning_position,
    capture_delivery_snapshot,
    completed_position,
    decode_delivery_arm,
    decode_delivery_token,
    encode_delivery_arm,
    encode_delivery_token,
    http_cursor_error,
    listen_context,
)
from server.auth import invalid_token_detail, is_owner_relay  # noqa: E402
from server.config import settings as _relay_settings  # noqa: E402
from server.write_validation import TokenCheckedRoute, reject_raw_token

logger = logging.getLogger(__name__)

# Inbox, presence and seat rows have their own lifecycle endpoints (send/ack/
# resolve/archive; presence heartbeat; seat claim/release). The generic
# set/forget path must NOT reach them — otherwise a writer could overwrite a
# message body (wiping read_by / from_principal), delete mail outside its
# lifecycle, or hand itself an address the registry believes someone else holds.
# WAKE_SCOPE included (Band D 10a, amendment 5): wake rows are ephemeral
# WIRE, not memory — excluded from the generic paths by PREDICATE. Read
# paths reject the scope below; climb/sweep/stale-sweep already select
# scope='inbox' explicitly and structurally cannot touch it.
_RESERVED_SCOPES = {INBOX_SCOPE, PRESENCE_SCOPE, SEAT_SCOPE, WAKE_SCOPE}
_READ_REJECTED_SCOPES = {WAKE_SCOPE}

# ROOM-MENTION-1: an @-name anywhere in a room post — `@all`, `@PM@engram`,
# `@admin@hosta`, `@proj-claude-2`. Not an e-mail (no word char before @).
_ROOM_MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9][\w.@-]*)")
_ROOM_QUOTED_RE = re.compile(r"`[^`]*`|\"[^\"]*\"")


def _room_mentions(body: str) -> list[str]:
    """@-names in a room post, as the relay will read them. A name quoted in
    `backticks` or "double quotes" is a name being talked ABOUT and the relay
    ignores it, so it does not count here either. The owner's name counts:
    `@<owner> DECIDE:` / `COMPLETE:` lines are owner-only by contract and the
    only lines that page his phone (AB, 2026-10-14)."""
    return _ROOM_MENTION_RE.findall(_ROOM_QUOTED_RE.sub(" ", body or ""))


def _reject_wake_read(scope: str | None) -> None:
    if scope in _READ_REJECTED_SCOPES:
        raise HTTPException(
            status_code=400,
            detail="scope 'wake' is ephemeral wire (O6): never searchable, "
                   "never listable — observed only via the watcher poll and "
                   "/memory/inbox/wait.",
        )


def _reject_reserved_scope(scope: str | None) -> None:
    if scope in _RESERVED_SCOPES:
        raise HTTPException(
            status_code=400,
            detail=f"scope '{scope}' is managed by its own endpoints "
                   f"(inbox: /memory/send, presence: /memory/presence, "
                   f"seat: /session/claim) — "
                   f"not writable via /memory/set or /memory/forget.",
        )


def _check_protocol_write(scope: str, key: str, policy: Decision) -> None:
    if policy.checking and (scope or "").lower() in (
        _RESERVED_SCOPES | {"death", "lane_cursor"}
    ):
        policy.refuse("protocol_scope_requires_endpoint", key, site="protocol.write")

router = APIRouter(prefix="/memory", tags=["memory"], route_class=TokenCheckedRoute)


async def _probe_namespaces(principal, fallback_ns: str) -> list[str]:
    """Namespaces to probe for same-key siblings.

    The probe is advisory, so it must never make a request fail that would
    otherwise succeed: an anonymous caller (legacy no-auth mode) has no
    principal to resolve, and resolve_read_namespaces correctly refuses to
    guess for search — but here the honest fallback is simply the namespace
    the request itself named.
    """
    if principal is None:
        return [fallback_ns]
    return await resolve_read_namespaces(principal)


@router.post("/set", response_model=MemorySetResponse)
async def set_memory(req: MemorySetRequest, request: Request):
    logger.debug(f"SET ns={req.namespace} key={req.key} user_id={req.user_id} scope={req.scope}")
    reject_working_scope(req.scope)
    _reject_reserved_scope(req.scope)
    principal = get_current_principal(request)
    _check_protocol_write(req.scope, req.key, decision("/memory/set", principal))
    check_namespace_access(principal, req.namespace, "write")
    metadata = {}
    if principal:
        metadata["principal"] = principal["name"]
    machine = request.headers.get("x-engram-machine")
    if machine:
        metadata["machine"] = machine
    project = request.headers.get("x-engram-project")
    if project:
        metadata["project"] = project
    cwd = request.headers.get("x-engram-cwd")
    if cwd:
        metadata["cwd"] = cwd
    # MODEL-RECORD-1: which MODEL wrote this row. `principal` says who
    # authenticated and the provider says which harness drove — neither
    # answers what was thinking, and nothing did until now.
    #
    # Recorded PER ROW rather than on the session, because a session is not one
    # model: measured 2026-08-09, 45 of 237 transcripts on one box changed model
    # mid-session, one of them after 29 turns and then for 549 more. A
    # session-level stamp would have confidently misattributed whichever side of
    # that switch it missed, and a confident wrong provenance is worse than none.
    #
    # `model_source` is stored even when the model is unknown, so a reader can
    # always tell "we looked and there was nothing to read" from "nobody looked".
    model_source = request.headers.get("x-engram-model-source")
    if model_source:
        metadata["model_source"] = model_source
    model = request.headers.get("x-engram-model")
    if model:
        metadata["model"] = model
    owner = principal["name"] if principal else None
    partition = await project_partition(principal, req.scope, req.key)
    user_id = partition.destination if partition else req.user_id
    try:
        # MEM-6 auto-supersedes live twins during the write, so probe first.
        fork_warnings: list[str] = []
        if partition is None and req.scope == "project" and req.namespace.lower() in {
            n.lower() for n in await _probe_namespaces(principal, req.namespace)
        }:
            others = await partition_siblings(
                [req.namespace], req.key, req.project, exclude_user_id=user_id
            )
            fork_warnings = [
                f"'{req.key}' was also held in this project by writer '{w}'. "
                "This write superseded that row (MEM-6): it no longer ranks in "
                "search and is kept as history (include_superseded to read it)."
                for w, status in others if status not in HIDDEN_STATUSES
            ]
        key, created, version = await memory_set(
            namespace=req.namespace,
            key=req.key,
            value=req.value,
            scope=req.scope,
            user_id=user_id,
            project=req.project,
            tags=req.tags,
            tags_search=req.tags_search,
            expiration_days=req.expiration_days,
            metadata=metadata or None,
            owner=owner,
            if_match=req.if_match,
            actor_is_admin=bool(principal and principal.get("is_admin")),
            partition=partition,
        )
        # AUDIT-1: the write trail. Overwrites matter most — "created": false
        # is the overwrite that no backup window could reconstruct.
        await audit("memory.set", principal, {
            "namespace": req.namespace, "key": req.key, "scope": req.scope,
            "user_id": user_id, "project": req.project,
            "created": created,
        })
        banner = None
        if req.listen_set:
            try:
                listen_set = validate_listen_set(req.listen_set)
            except ValueError:
                listen_set = []
            if listen_set:
                policy = decision("/memory/set", principal)
                enforced = policy.mode == "enforce"
                async with inbox_read_scope(policy, listen_set) as (allowed, _, conn):
                    banner_dict = await inbox_banner(
                        listen_set=allowed,
                        reader_identity=req.reader_identity,
                        expand_addresses=not enforced,
                        scoped_reader=policy.name if enforced else None,
                        connection=conn,
                    )
                if banner_dict:
                    banner = InboxBanner(**banner_dict)
        # SEC-7 (warn, locked 2026-07-27): unknown request fields are almost
        # always a misspelled option. The write went through WITHOUT them —
        # say so, by name, instead of letting the caller debug a guard that
        # silently never runs.
        extras = sorted((req.model_extra or {}).keys())
        warning = (
            f"unknown fields ignored: {', '.join(extras)} — check spelling "
            f"(e.g. the concurrency guard is 'if_match')"
        ) if extras else None
        return MemorySetResponse(
            status="ok",
            key=key,
            namespace=req.namespace,
            created=created,
            user_id=user_id.lower() if user_id else user_id,
            version=version,
            partition_warnings=fork_warnings,
            # Positive confirmation that the guard ran. A client MUST treat
            # anything other than True as "not guarded" — on a server that
            # predates MEM-4 this field is simply absent, which is precisely
            # the case that would otherwise pass unguarded while looking safe.
            if_match_applied=req.if_match is not None,
            warning=warning,
            inbox_banner=banner,
        )
    except OwnershipConflict as e:
        # 409, and it NAMES the holder. A bare "denied" cannot be told apart
        # from a partition mistake, which is the failure this project has paid
        # for repeatedly — an answer that is technically correct and leaves the
        # caller unable to act on it. Knowing the owner is not a disclosure:
        # the row was already readable, and its writer is already shown on
        # every search result.
        await audit("memory.set.refused", principal, {
            "namespace": req.namespace, "key": req.key, "scope": req.scope,
            "project": req.project, "owner": e.current_owner,
            "attempted_by": e.attempted_by,
        })
        raise HTTPException(
            status_code=409,
            detail={
                "error": "ownership_conflict",
                "message": (
                    f"'{req.key}' in project '{req.project}' was written by "
                    f"'{e.current_owner}' and cannot be changed by "
                    f"'{e.attempted_by}'. Project memory is readable by every "
                    f"agent but writable only by its author — write your own "
                    f"key, or use scope=shared if this belongs to everyone."
                ),
                "owner": e.current_owner,
                "attempted_by": e.attempted_by,
            },
        )
    except VersionConflict as e:
        # 409 carries the CURRENT value so the caller can re-merge its section
        # immediately, without a second round trip to discover what it lost
        # the race to. This is the whole point of the guard: the losing write
        # is refused, not silently applied over someone else's edit.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "version_conflict",
                "message": (
                    "the stored value changed since you read it — re-read, "
                    "re-apply your change, and retry with the new version"
                ),
                "current_value": e.current_value,
                "current_version": e.current_version,
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("memory_set failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


def _principal_name(principal: dict | None) -> str | None:
    return principal.get("name") if principal else None


@router.post("/get", response_model=MemoryGetResponse)
async def get_memory(req: MemoryGetRequest, request: Request):
    reject_scope(req.scope)
    reject_working_scope(req.scope)
    _reject_wake_read(req.scope)
    logger.debug(f"GET ns={req.namespace} key={req.key} scope={req.scope} user_id={req.user_id}")
    principal = get_current_principal(request)
    check_namespace_access(principal, req.namespace, "read")
    policy = decision("/memory/get", principal)
    partition = await project_partition(principal, req.scope, req.key)
    try:
        await session_report(policy, request, seat_proof=req.scope == INBOX_SCOPE, project=req.project)
        item = await memory_get(
            namespace=req.namespace,
            key=req.key,
            scope=req.scope,
            user_id=req.user_id,
            project=req.project,
            authz=policy,
            partition=partition,
            role_credential=getattr(request.state, "principal_credential", None),
            role_address=req.user_id if "user_id" in req.model_fields_set else None,
        )
        if item:
            if req.scope == "shared" and not settings.standby_mode:
                await record_lesson_reads(_principal_name(principal), provenance_project(request),
                                          [req.key], "get")
            return MemoryGetResponse(status="ok", memory=item)
        # MEM-3 honesty: a partition miss must not read as the key not
        # existing. Same key under another writer in this project → say so,
        # with the exact call that works (measured 2026-08-10: three verbs
        # reported a cross-writer collision as a clean slate).
        warnings: list[str] = []
        if partition is None and req.scope == "project":
            principal = get_current_principal(request)
            readable = await _probe_namespaces(principal, req.namespace)
            others = await partition_siblings(
                readable, req.key, req.project, exclude_user_id=req.user_id
            )
            warnings = [
                f"'{req.key}' exists in this project under writer '{w}' — "
                f"your get resolved to partition '{req.user_id}'. Read theirs "
                f"with user_id='{w}'."
                for w, _ in others
            ]
        return MemoryGetResponse(status="not_found", partition_warnings=warnings)
    except HTTPException:
        raise
    except Exception:
        if settings.standby_mode:
            raise
        logger.exception("memory_get failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


def _snippet(item, max_lines: int):
    """Trim a search hit's value, and SAY SO in the value itself.

    Search is for finding; `memory_get` is for reading. A startup sweep of
    four searches returned the same 1,200-word handoff three times, which is
    a large slice of a context window spent re-reading text already in it.

    The marker is not decoration. A truncated value that looks whole is the
    same failure as every other one found this week — a partial answer
    presented as a complete one — so the trailing line states the omission and
    names the exact call that returns the rest.
    """
    value = getattr(item, "value", None)
    if not isinstance(value, str):
        return item
    lines = value.splitlines()
    if len(lines) <= max_lines:
        return item
    hidden = len(lines) - max_lines
    body = "\n".join(lines[:max_lines])
    key = getattr(item, "key", "<key>")
    # A project search spans every writer, but memory_get still resolves to the
    # CALLER's partition — so a bare hint is a dead end for any row the caller
    # did not write: it would return nothing, having just been advertised as
    # retrievable. Name the writer so the suggested call actually works.
    writer = getattr(item, "user_id", None)
    if getattr(item, "scope", None) == "project" and writer:
        call = f"memory_get(key={key!r}, user_id={writer!r})"
    else:
        call = f"memory_get(key={key!r})"
    return item.model_copy(update={
        "value": (
            f"{body}\n… [+{hidden} more line(s) — TRUNCATED for search. "
            f"Full text: {call}]"
        )
    })


@router.post("/search", response_model=MemorySearchResponse)
async def search_memory(req: MemorySearchRequest, request: Request):
    reject_scope(req.scope)
    reject_working_scope(req.scope)
    _reject_wake_read(req.scope)
    principal = get_current_principal(request)
    explicit = req.explicit_namespaces()
    if explicit is None:
        ns_list = await resolve_read_namespaces(principal)
        logger.debug(f"SEARCH ns=<resolved from principal:{principal.get('name') if principal else None}> count={len(ns_list)}")
    else:
        ns_list = explicit
        check_namespaces_access(principal, ns_list, "read")
    logger.debug(f"SEARCH ns={ns_list} query={req.query!r} user_id={req.user_id} scope={req.scope}")
    partition = await project_partition(principal, req.scope)
    try:
        results = await memory_search(
            namespaces=ns_list,
            query=req.query,
            scope=req.scope,
            user_id=req.user_id,
            project=req.project,
            limit=req.limit,
            include_superseded=req.include_superseded,
            partition=partition,
        )
        # REMOTE-AGENT-1: hand back the version a hit would need as if_match,
        # from the FULL value (a snippet would hash to the wrong version).
        for r in results:
            if r.version is None:
                r.version = compute_version(r.value)
        if req.scope == "shared" and not settings.standby_mode:
            await record_lesson_reads(
                _principal_name(principal), provenance_project(request),
                [r.key for r in results], "search")
        if req.snippet_lines:
            results = [_snippet(r, req.snippet_lines) for r in results]
        banner = None
        if req.listen_set and not settings.standby_mode:
            try:
                listen_set = validate_listen_set(req.listen_set)
            except ValueError:
                listen_set = []
            if listen_set:
                policy = decision("/memory/search", principal)
                enforced = policy.mode == "enforce"
                async with inbox_read_scope(policy, listen_set) as (allowed, _, conn):
                    banner_dict = await inbox_banner(
                        listen_set=allowed,
                        reader_identity=req.reader_identity,
                        expand_addresses=not enforced,
                        scoped_reader=policy.name if enforced else None,
                        connection=conn,
                    )
                if banner_dict:
                    banner = InboxBanner(**banner_dict)
        # SEC-9. An empty result and a wrong query were indistinguishable, and
        # it cost three separate incidents on 2026-08-02 — none permission
        # related. In each the query was well-formed, the caller authorised,
        # and the answer identical to "nothing matches": a read that omitted
        # `project`, a first read after a token swap where `user_id` defaulted
        # to the caller's own principal, and a peer searching a project it had
        # not written. Zero rows is an ABSENCE the caller cannot distinguish
        # from a FAILURE unless we say where we looked.
        partition_warnings: list[str] = []
        if not results:
            searched = [
                f"namespace(s)={', '.join(ns_list) if ns_list else '(none)'}",
                f"scope={req.scope}",
                f"user_id={partition.person if partition else req.user_id}",
            ]
            if req.project:
                searched.append(f"project={req.project}")
            partition_warnings.append(
                "0 hits. Searched " + " · ".join(searched) + ". An empty "
                "result means nothing matched IN THAT PARTITION — it is not "
                "evidence the knowledge does not exist. If the partition is "
                "not the one you meant, the query was fine and the scoping "
                "was not."
            )
        return MemorySearchResponse(
            status="ok", results=results, inbox_banner=banner,
            partition_warnings=partition_warnings,
        )
    except Exception as e:
        if settings.standby_mode:
            raise
        logger.exception("memory_search failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/keys", response_model=MemoryKeysResponse)
async def list_keys(req: MemoryKeysRequest, request: Request):
    reject_scope(req.scope)
    reject_working_scope(req.scope)
    _reject_wake_read(req.scope)
    """Deterministic key enumeration under a prefix (MEM-2).

    The verb between /memory/get (exact) and /memory/search (semantic):
    every key under a prefix, key-ordered, no embedding, with a `total` so a
    truncated listing can never pass as a complete one. Exists because
    semantic search cannot establish ABSENCE — "did a shut-down agent store
    anything?" previously took direct SQL. Namespace permissions are enforced
    exactly as search enforces them.
    """
    principal = get_current_principal(request)
    explicit = req.explicit_namespaces()
    if explicit is None:
        ns_list = await resolve_read_namespaces(principal)
    else:
        ns_list = explicit
        check_namespaces_access(principal, ns_list, "read")
    logger.debug(
        f"KEYS ns={ns_list} prefix={req.prefix!r} scope={req.scope} "
        f"user_id={req.user_id}"
    )
    partition = await project_partition(principal, req.scope)
    try:
        entries, total = await memory_keys(
            namespaces=ns_list,
            prefix=req.prefix,
            scope=req.scope,
            user_id=req.user_id,
            project=req.project,
            limit=req.limit,
            partition=partition,
        )
        return MemoryKeysResponse(
            status="ok",
            keys=[KeyEntry(**e) for e in entries],
            total=total,
        )
    except Exception:
        if settings.standby_mode:
            raise
        logger.exception("memory_keys failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/forget", response_model=MemoryForgetResponse)
async def forget_memory(req: MemoryForgetRequest, request: Request):
    logger.debug(f"FORGET ns={req.namespace} key={req.key} scope={req.scope} user_id={req.user_id}")
    reject_working_scope(req.scope)
    _reject_reserved_scope(req.scope)
    principal = get_current_principal(request)
    _check_protocol_write(req.scope, req.key, decision("/memory/forget", principal))
    check_namespace_access(principal, req.namespace, "write")
    partition = await project_partition(principal, req.scope, req.key)
    user_id = req.user_id
    implicit_target = implicit_project_mutation(partition, req, "user_id")
    if implicit_target:
        user_id = partition.destination
    try:
        try:
            deleted = False
            if user_id is not None:
                deleted = await memory_forget(
                    namespace=req.namespace,
                    key=req.key,
                    scope=req.scope,
                    user_id=user_id,
                    project=req.project,
                    actor_principal=(principal or {}).get("name"),
                    actor_is_admin=bool((principal or {}).get("is_admin")),
                    partition=partition if implicit_target else None,
                )
        except ForgetDenied as denied:
            # MEM-8: destruction is self-only. Refusals are audited — a
            # denied delete attempt is exactly the event the trail is for.
            await audit("memory.forget.denied", principal, {
                "namespace": req.namespace, "key": req.key,
                "scope": req.scope, "user_id": user_id,
                "project": req.project, "controller": denied.controller,
            })
            raise HTTPException(
                status_code=403,
                detail=(
                    f"'{req.key}' is controlled by '{denied.controller}' — "
                    f"only its controller or an admin can hard-delete it. "
                    f"To retire it, use memory/supersede (kept as history); "
                    f"to request true destruction, use memory/flag_deletion "
                    f"(hidden immediately, purged after admin review)."
                ),
            )
        status = "ok" if deleted else "not_found"
        forget_warnings: list[str] = []
        if partition is None and req.scope == "project":
            readable = await _probe_namespaces(principal, req.namespace)
            others = await partition_siblings(
                readable, req.key, req.project, exclude_user_id=user_id
            )
            if deleted:
                # The delete SUCCEEDING is the sharper trap: an agent probing
                # a shared key deletes ITS OWN row — possibly its own
                # correction — and gets plain success. Measured 2026-08-10:
                # a session used forget as a lookup and silently destroyed
                # its own mitigation. Say whose row died and whose survive.
                forget_warnings = [
                    f"Deleted YOUR row ('{user_id}') — '{req.key}' STILL "
                    f"exists in this project under writer '{w}'. If you meant "
                    f"to retire theirs, that is memory/supersede, and your "
                    f"deleted row may have been a correction worth restoring."
                    for w, _ in others
                ]
            else:
                forget_warnings = [
                    f"'{req.key}' exists in this project under writer '{w}', "
                    f"which this principal cannot delete. To retire a stale "
                    f"row you do not own, use memory/supersede (keeps it as "
                    f"history, hides it from default search)."
                    for w, _ in others
                ]
        # AUDIT-1: deletes are the rows the trail exists for — this exact
        # call was provable but undatable during the 2026-07-25 incident.
        # Misses are recorded too: an attempted delete of a key that is not
        # there is forensically interesting in its own right.
        await audit("memory.forget", principal, {
            "namespace": req.namespace, "key": req.key, "scope": req.scope,
            "user_id": user_id, "project": req.project,
            "deleted": deleted,
        })
        return MemoryForgetResponse(
            status=status, key=req.key, partition_warnings=forget_warnings
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("memory_forget failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/flag_deletion", response_model=MemoryFlagDeletionResponse)
async def flag_deletion(req: MemoryFlagDeletionRequest, request: Request):
    """MEM-8: request physical destruction of a row you may not delete.

    Permission is WRITE on the namespace — broader than forget (self-only),
    narrower than supersede (read): asking for destruction is a write-class
    act. The row is hidden from default reads at flag time (a flagged
    secret's exposure ends immediately) and an admin/librarian executes or
    rejects the request from the queue.
    """
    principal = get_current_principal(request)
    _check_protocol_write(req.scope, req.key, decision("/memory/flag-deletion", principal))
    check_namespace_access(principal, req.namespace, "write")
    partition = await project_partition(principal, req.scope, req.key)
    user_id = req.user_id
    implicit_target = implicit_project_mutation(partition, req, "user_id")
    if implicit_target:
        user_id = partition.destination
    try:
        row = None
        if user_id is not None:
            row = await memory_flag_deletion(
                namespace=req.namespace,
                key=req.key,
                scope=req.scope,
                user_id=user_id,
                project=req.project,
                actor_principal=(principal or {}).get("name"),
                reason=req.reason,
                partition=partition if implicit_target else None,
            )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await audit("memory.flag_deletion", principal, {
        "namespace": req.namespace, "key": req.key, "scope": req.scope,
        "user_id": row["user_id"] if row else user_id, "project": req.project,
        "reason": req.reason, "found": row is not None,
    })
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"no row '{req.key}' at scope={req.scope} "
                f"user_id='{user_id}' (rows already flagged for deletion "
                f"are not re-stamped — the queue holds the first reason)"
            ),
        )
    return MemoryFlagDeletionResponse(
        status="ok",
        key=row["key"],
        namespace=row["namespace"],
        guidance=(
            "The row is hidden from default reads NOW and queued for "
            "physical deletion pending admin review. Nothing is destroyed "
            "until the librarian executes the request."
        ),
    )


@router.post("/supersede", response_model=MemorySupersedeResponse)
async def supersede_memory(req: MemorySupersedeRequest, request: Request):
    """MEM-3: retire another writer's stale row without deleting it.

    Permission is READ on the row's namespace — deliberately not write/delete.
    OWN-1 still owns the VALUE; this stamps lifecycle metadata beside it, fully
    attributed, and default search stops returning the row. Scope is 'project'
    (default) or 'shared' (MEM-7: the shared lesson corpus is the curation
    target); personal scopes are not touchable by peers. The row is kept
    verbatim (audit trail); readers wanting history pass
    include_superseded=true.
    """
    principal = get_current_principal(request)
    # READ gate, checked against the caller's whole readable set — the row may
    # live in a namespace the caller reads but does not write (that is the
    # normal cross-provider case this exists for).
    check_namespace_access(principal, req.namespace, "read")
    ns_candidates = [req.namespace]
    partition = await project_partition(principal, req.scope, req.key)
    target_user_id = req.target_user_id
    implicit_target = implicit_project_mutation(partition, req, "target_user_id")
    if target_user_id is None and not implicit_target:
        raise HTTPException(422, detail=[{
            "type": "missing", "loc": ["body", "target_user_id"], "msg": "Field required",
        }])
    if implicit_target:
        target_user_id = partition.destination
    try:
        row = None
        if target_user_id is not None:
            row = await memory_supersede(
                namespaces=ns_candidates,
                key=req.key,
                project=req.project,
                target_user_id=target_user_id,
                actor_principal=(principal or {}).get("name"),
                reason=req.reason,
                replacement_key=req.replacement_key,
                scope=req.scope,
                partition=partition if implicit_target else None,
            )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    # AUDIT-1: a supersede is an edit to what readers will retrieve — exactly
    # the class of action the trail exists for.
    await audit("memory.supersede", principal, {
        "key": req.key, "scope": req.scope, "project": req.project,
        "target_user_id": row["user_id"] if row else target_user_id,
        "reason": req.reason, "replacement_key": req.replacement_key,
        "found": row is not None,
    })
    if row is None:
        where = (
            "in shared scope" if req.scope == "shared"
            else f"in project '{req.project}'"
        )
        # MEM-9: "already done" and "never existed" used to share one sentence.
        # Measured 2026-08-22 18:30Z: two seats retried a supersede the store
        # had ALREADY performed — stamped, attributed, replacement set — and
        # both read the 404 as "permission refused / row not found". The work
        # was done and the answer said it was not. Look before answering, and
        # if it was already retired, say so with the receipt.
        stamp = None
        if target_user_id is not None and not implicit_target:
            stamp = await supersede_stamp(
                namespaces=ns_candidates,
                key=req.key,
                project=req.project,
                target_user_id=target_user_id,
                scope=req.scope,
            )
        if stamp:
            history_hint = "" if partition else " Read it with include_superseded=true."
            who = stamp.get("superseded_by_principal") or "an unrecorded actor"
            when = stamp.get("superseded_at") or "an unrecorded time"
            extra = ""
            if stamp.get("superseded_by_key"):
                extra = f", replaced by '{stamp['superseded_by_key']}'"
            raise HTTPException(
                status_code=404,
                detail=(
                    f"'{req.key}' under writer '{target_user_id}' {where} "
                    f"was ALREADY superseded at {when} by {who}{extra} — so "
                    f"there is no live row to stamp. This is not a permission "
                    f"refusal and not a missing row: the retirement you asked "
                    f"for has already happened.{history_hint}"
                ),
            )
        raise HTTPException(
            status_code=404,
            detail=(
                f"no live row '{req.key}' under writer '{target_user_id}' "
                f"{where} within your readable namespaces "
                f"(already superseded rows are not re-stamped)"
            ),
        )
    return MemorySupersedeResponse(
        status="ok",
        key=row["key"],
        target_user_id=row["user_id"],
        namespace=row["namespace"],
        guidance=(
            "The row was kept as history." if partition else
            "The row is retired from default search but KEPT — readers can "
            "still reach it via include_superseded=true. Nothing was deleted."
        ),
    )


# --- Inbox endpoints ----------------------------------------------------

def _loose_address(address: str | None) -> str | None:
    """Reduce a reader identity to the address peers actually send to.

    Sessions are addressed loosely (``engram``) but label their outbound mail
    with the fully-qualified form (``engram@hosta``). A participant list must
    hold the loose form or a reply would be sent to an address nobody listens
    on. ``machine:<host>`` identities have no loose form and pass through.
    """
    if not address:
        return None
    address = address.strip().lower()
    if not address or address.startswith("machine:"):
        return address or None
    return address.split("@", 1)[0] or None


def _participant_set(recipients: list[str], sender: str | None) -> list[str]:
    """Everyone in a fan-out conversation: the recipients plus the sender.

    The sender is included because a group thread is only a group if replies
    reach the person who convened it — otherwise the convener is the one party
    who cannot hear the conversation they started.

    Order-preserving and de-duplicated: the list is shown to humans and
    iterated when fanning replies, so a stable, non-repeating order keeps a
    reply from being delivered twice to an address named two ways.
    """
    out: list[str] = []
    for addr in [*recipients, sender]:
        loose = _loose_address(addr)
        # REPLY-ADMIN-1 (2026-10-07): the loose form of `admin@<host>` is the
        # bare shared role, which the send path refuses (ADMIN-ADDR-1). A
        # group convened by an admin session stored bare `admin`, so every
        # participant's reply 409'd. Keep the host for admin.
        if loose and is_unqualified_admin(loose) and addr and "@" in addr:
            loose = addr.strip().lower()
        if loose and loose not in out:
            out.append(loose)
    return out


def _correct_recipients(raw_targets: list[str]) -> list[tuple[str, str | None]]:
    return [autocorrect_address(target) for target in raw_targets]


def _retired_recipient_addresses(corrected: list[tuple[str, str | None]]) -> list[str]:
    return [target for target, _ in corrected if target.startswith("#")]


def _sender_binding(principal, asserted_from):
    seat = (principal or {}).get("bound_seat")
    if not seat or is_owner_relay(principal):
        return {}, None
    warning = ("The supplied from_ was replaced with the sender's bound seat."
               if asserted_from is not None and asserted_from != seat else None)
    return {
        "from": seat,
        "from_principal": principal["name"],
        "from_project": principal["bound_project"],
        "from_parent_key_id": str(principal["parent_key_id"]),
        "from_child_key_id": str(principal["key_id"]),
        "from_seat": seat,
        "from_nonce": principal["bound_nonce"],
    }, warning


@router.post("/send", response_model=InboxSendResponse)
async def send_inbox(req: InboxSendRequest, request: Request):
    """Send an inbox message to a project, machine, #channel, or a list of
    recipients (ad-hoc fan-out: one message row per recipient)."""
    principal = get_current_principal(request)
    # MAIL IS NOT MEMORY — gated on READ, not write (2026-08-02).
    #
    # Writing memory deposits shared knowledge into a namespace. Sending mail
    # addresses a row to a RECIPIENT, who owns it. Gating the second on the
    # first was a conflation, and it made messaging structurally unavailable to
    # every principal that is not a shared-namespace writer: 4 of 7 could not
    # send at all, and one of them had consequently never written a row
    # anywhere. Nobody noticed, because the three that worked are the three in
    # daily use.
    #
    # Read is the honest prerequisite: you must be able to see a community to
    # message it. That is not a licence to rewrite what the community knows.
    #
    # Verified a NO-OP for every currently-active principal before shipping:
    # those that can send today all hold read as well, and those that cannot
    # (ha-system, moneymaker) hold no read here either, so they still cannot.
    # What it unblocks is SCOPED principals — a chat client that should read
    # projects and write only its owner's personal memories can now relay a
    # message without being handed write access to every shared row on the
    # fleet in order to do it.
    #
    # DELIBERATELY NOT CHANGED: POST /memory/presence. A heartbeat writes a row
    # ABOUT YOU into the namespace; it is not addressed to anyone, so the
    # argument above does not reach it. Relaxing an adjacent endpoint because
    # it sits nearby is how a scoped change becomes a hole.
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    raw_targets = req.to if isinstance(req.to, list) else [req.to]
    try:
        corrected = _correct_recipients(raw_targets)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    # Step 18 (#channels rip): '#'-addressed mail is refused at the door.
    # Broadcast channels were launch-time subscription lists (ENGRAM_CHANNELS)
    # that O2's project channels replaced; the last legitimate '#' letter
    # predates the rip by 12 days. Refusal, not silent drop — a deployed
    # writer that still targets '#' must fail LOUD (WIRE-1), and the guidance
    # must not pretend equivalence: #devagents was box-wide, and no single
    # project channel is its rename.
    _hash_targets = _retired_recipient_addresses(corrected)
    if _hash_targets:
        raise HTTPException(
            status_code=409,
            detail=(
                "#channels are retired (Step 18): broadcast channels were "
                "replaced by project channels. #devagents was box-wide and "
                "has NO one-project equivalent — address the specific "
                "project channel or lane you mean. Refused: "
                + ", ".join(_hash_targets[:8])
            ),
        )
    # PROJECT-RENAME-1: mail to a renamed project's old name is delivered to
    # its current name, and the sender is told — a correspondent that still
    # holds the old address (an external assistant, a runbook) keeps working
    # and learns the new one from its own receipt.
    await project_alias.refresh()
    rename_notes: list[str] = []
    _renamed: list[tuple[str, str | None]] = []
    for _t, _orig in corrected:
        _c = project_alias.canonical_address(_t)
        if _c != _t:
            rename_notes.append(
                f"'{display_address(_t)}' was renamed to '{display_address(_c)}' — delivered there. Use "
                f"'{display_address(_c)}' from now on.")
            logger.info("PROJECT-ALIAS-HIT (send): %r -> %r", _t, _c)
        if all(_c != _x for _x, _ in _renamed):  # old + new both named: once
            _renamed.append((_c, _orig))
    corrected = _renamed
    # REPLY-TARGET-1: a reply aimed at the parent sender's LANE goes to the
    # sender's own seat while that seat is live — otherwise every seat on the
    # lane is woken by mail meant for one. Dead/absent seat → lane, as before.
    reply_retarget_note: str | None = None
    if req.in_reply_to and len(corrected) == 1:
        try:
            _seat = await reply_seat_retarget(req.in_reply_to, corrected[0][0])
        except Exception:
            logger.exception("reply_seat_retarget failed (lane kept)")
            _seat = None
        if _seat:
            reply_retarget_note = (
                f"Reply delivered to {display_address(_seat)} (the sender's live seat), not "
                f"its lane {display_address(corrected[0][0])} — a lane wakes every seat on it."
            )
            corrected = [(_seat, None)]
    # ADMIN-ADDR-1: the BARE shared role is refused at the door — it cannot
    # say which machine it means. Same shape as the #channels rip above:
    # refusal, not a silent rewrite, because a sender who meant one box must
    # find out at send time rather than have the server guess a host for them.
    #
    # GATED (require_qualified_admin, default OFF). Deployed bridges route a
    # cross-project reply to `from_project` — the bare string for an admin
    # sender — so enforcing before the bridge sweep would refuse ordinary
    # replies fleet-wide. See the config note for the migration order.
    from server.config import settings as _admin_settings
    if _admin_settings.require_qualified_admin:
        _bare_admin = [t for t, _ in corrected if is_unqualified_admin(t)]
        if _bare_admin:
            raise HTTPException(
                status_code=409,
                detail=(
                    "'admin' is a shared role worn by a maintenance session on "
                    "EVERY box, so mail addressed to it bare is delivered to all "
                    "of them and no reader can tell which one you meant. Name the "
                    "machine axis: 'admin@<host>' for one box, or '"
                    + ADMIN_FLEET + "' for a deliberate "
                    "announcement to every admin session. Measured 2026-08-29: "
                    "149 of 200 messages in one admin inbox were on the bare "
                    "role, and a session began another box's work from one it "
                    "could not recognise as not-its-own. Refused: admin"
                ),
            )
    # ROOM-MENTION-1 (owner, 2026-10-14: "a huddle message without the
    # at-mention — this happens frequently"). An agent speaking into a room
    # replies to the owner on a `huddle/` thread; the relay then posts it only
    # if it @-names someone, and otherwise mails back a "NOT POSTED" letter.
    # That letter is NEW MAIL — an agent mid-turn never sees it and believes
    # it spoke (measured: admin@hostb posted twice into a room, both dropped,
    # while the owner asked where it was). Refuse here instead, so the
    # refusal lands in the SAME tool result. Only checks that an @-name is
    # present; the relay still validates the name against the room.
    # Exempt: the owner's own words and the relay's lifecycle letters.
    _room_owner = (_admin_settings.owner_principal_name or "").strip().lower()
    if (_room_owner
            and (req.thread_id or "").startswith("huddle/")
            and not req.huddle_lifecycle
            and ((principal or {}).get("name") or "").strip().lower() != _room_owner
            and [t.split("@", 1)[0] for t, _ in corrected] == [_room_owner]
            and not _room_mentions(req.body or "")):
        raise HTTPException(
            status_code=422,
            detail=(
                "NOT SENT — a room post must @-name who it is for, or the "
                "room relay drops it (it would wake every agent in the room). "
                "Use a FULL name as the room lists it (e.g. @PM@<project>, "
                "@admin@<host>, a seat name), the owner, or @all, then send "
                "again. A name you only mention goes in `backticks`. Your "
                "text was not posted: "
                + (req.body or "")[:200]
            ),
        )
    # HUD-1 — private multi-party threads. A fan-out is a GROUP, so record who
    # is in it and give every copy ONE thread id. Both are load-bearing:
    #
    #  * participants let `memory_reply` fan a reply back to the whole group
    #    instead of only the sender. Without it a 3-way send is really N
    #    parallel DMs with the sender as a human relay — the workaround this
    #    replaces.
    #  * a shared thread id makes those copies one conversation. Previously
    #    each fan-out row carried the caller's (often absent) thread_id, and
    #    reply fell back to the PARENT'S OWN id — which differs per recipient,
    #    so each participant's replies landed in a separate thread.
    #
    # Membership is fixed at SEND time, chosen from the live roster. That is
    # what makes ad-hoc huddles possible at all: `#channel` membership is
    # launch-time (a session's ENGRAM_CHANNELS is set before it starts), so a
    # room can never be formed around sessions that are already running. A
    # participant set needs no subscription — every session already listens on
    # its own address — so the group can be assembled after the fact.
    #
    # Deliberately only for genuine fan-out (>1 recipient): a 1:1 DM has no
    # group, and single-recipient sends stay byte-identical to before.
    # Band D 10d (flag-gated; ON only after 10c): the huddle-fanout LETTER
    # class is refused at the door. O6's measurement: 90.2% of all inbox
    # rows ever were this class. The triple below is precisely the relay's
    # fan-out write and nothing else — refusing more would break how agents
    # SPEAK into rooms (agent principal → owner, huddle thread: the ingest
    # leg), the owner's true DMs (no huddle thread), and self-sends.
    from server.config import settings as _settings
    _owner_name = (_settings.owner_principal_name or "").strip().lower()
    if (_settings.huddle_fanout_refusal_enabled
            and _owner_name  # unset = refusal disabled, whatever the flag
            # By NAME, not is_admin (audit hold): is_admin also matches the
            # janitor and any future admin principal — the refusal targets
            # the relay's owner-token writes and nothing else.
            and principal and (principal.get("name") or "").lower() == _owner_name
            and (req.thread_id or "").startswith("huddle/")
            # Lifecycle letters (kickoff/close/add-participant) are TRUE
            # correspondence and stay mail — the relay declares them.
            and not req.huddle_lifecycle):
        # Owner-recipient exemption, bare AND host-qualified (the same
        # split as the wake self-filter): the ingest/source leg lives.
        _blocked = [t for t, _ in corrected
                    if t.split("@", 1)[0] != _owner_name]
        if _blocked:
            raise HTTPException(
                status_code=409,
                detail=(
                    "huddle fan-out letters are retired (O6): a room "
                    "utterance is recorded ONCE in the room and delivered "
                    "as wakes — POST /memory/wake for the ping; the "
                    "transcript is the record. Refused recipients: "
                    + ", ".join(_blocked[:8])
                ),
            )
    is_fanout = len(corrected) > 1
    participants: list[str] | None = None
    thread_id = req.thread_id
    if not thread_id and req.in_reply_to:
        # REPLY-THREAD-1: a reply with no thread joins its parent's.
        try:
            thread_id = await reply_thread_of(req.in_reply_to)
        except Exception:
            logger.exception("reply_thread_of failed (sent unthreaded)")
    # A send with no self-asserted `from` label used to produce mail nobody
    # could REPLY to: memory_reply routes on the parent's from-address, so
    # the omission silently killed every reply loop (measured 2026-08-15 —
    # a surface DM'd label-less owner mail and both recipients had to break
    # threading and fresh-send to the owner instead). The server already
    # holds the verified truth, so default the label to the authenticated
    # principal's name; label and principal then agree, which is exactly the
    # state the render layer badges as verified. Anonymous mode (no
    # principal) keeps the old behavior — there is no truth to default to.
    binding, sender_warning = _sender_binding(principal, req.from_)
    sender_label = binding.get("from_seat") or (req.from_ or "").strip() or (principal or {}).get("name")
    # RELAY-1: relayed authorship is an ENVELOPE fact, honored only from an
    # admin principal (the owner-token path the relay uses). Anyone else
    # has it dropped and is told so — warn, never reject (ADDR-2 doctrine).
    # When honored and naming someone other than the sender itself, the
    # owner's `authority` does not transfer to the relayed words.
    is_admin_sender = bool(principal and principal.get("is_admin"))
    principal_name = ((principal or {}).get("name") or "").strip().lower()
    relayed_from = (req.relayed_from or "").strip().lower() or None
    relay_warning: str | None = None
    # OWNER-RELAY-1: an owner-relay principal (the emergency Telegram bot)
    # carries the OWNER's own words and nothing else. Every send is stamped
    # relayed_from=<owner> with authority kept, whatever the body claims, so
    # readers see "✓ VERIFIED OWNER (<bot>) [via relay]" — the same render as
    # the huddle relay carrying his words. It cannot speak as anyone else.
    owner_relay = is_owner_relay(principal)
    if owner_relay:
        _owner = (_admin_settings.owner_principal_name or "").strip().lower()
        if relayed_from and relayed_from != _owner:
            relay_warning = (
                f"relayed_from='{relayed_from}' replaced with '{_owner}': this "
                "principal relays the owner's words only.")
        relayed_from = _owner
        sender_label = (req.from_ or "").strip() or _owner
    if relayed_from and not is_admin_sender and not owner_relay:
        relay_warning = (
            f"relayed_from='{relayed_from}' IGNORED: only an owner-token "
            "(admin) sender may declare relayed authorship. Your message was "
            f"stored as sent by you ({principal_name or 'anonymous'})."
        )
        relayed_from = None
    authority = owner_relay or (is_admin_sender and (
        relayed_from is None or relayed_from == principal_name))
    if is_fanout:
        participants = _participant_set(
            [t for t, _ in corrected], sender=sender_label
        )
        thread_id = thread_id or f"inbox/{uuid.uuid4()}"
    # GROUP-FYI-1 (owner GO 2026-09-25): group mail is fyi by default; the
    # sender passes intent=action when someone must answer. Measured
    # 2026-09-24: of 1,648 group copies 20% drew a reply but 89% woke their
    # reader. Only an OMITTED intent changes — an explicit one always wins.
    # Exempt: the owner's own sends (his words wake) and the relay's huddle
    # lifecycle letters (a kickoff must reach a dormant participant).
    group_fyi_defaulted = False
    if (is_fanout and not (req.intent or "").strip()
            and not req.huddle_lifecycle
            and not (_owner_name and principal_name == _owner_name)):
        req.intent = "fyi"
        group_fyi_defaulted = True
    try:
        ids: list[str] = []
        policy = decision("/memory/send", principal)
        await session_report(policy, request)
        for to, _orig in corrected:
            msg_id = await inbox_send(
                to=to,
                body=req.body,
                subject=req.subject,
                from_=sender_label,
                thread_id=thread_id,
                participants=participants,
                supersedes=req.supersedes if not ids else None,  # supersede once
                authz=policy,
                sender_binding=binding,
                intent=req.intent,
                # Server-derived, unspoofable: taken from the authenticated principal
                # (request.state), NOT the request body — a client cannot assert
                # someone else's identity or forge owner authority (MSG-1/MSG-2).
                from_principal=(principal or {}).get("name"),
                authority=authority,
                relayed_from=relayed_from,
                machine=request.headers.get("x-engram-machine"),
                model=request.headers.get("x-engram-model"),
                model_source=request.headers.get("x-engram-model-source"),
                from_lane=req.from_lane,
                # O2: the sender's project, from the provenance header every
                # client already sends — the address a cross-project reply
                # targets (reply-to-channel). Header-derived so even
                # pre-sweep bridges stamp it; provenance, not proof.
                from_project=(
                    request.headers.get("x-engram-project") or ""
                ).strip().lower() or None,
                in_reply_to=req.in_reply_to,
                huddle_lifecycle=req.huddle_lifecycle,
            )
            ids.append(msg_id)
        first_to, first_corrected = corrected[0]
        recipients = [target for target, _ in corrected]
        shown_recipients = [display_address(target) for target in recipients]
        shown_to = shown_recipients[0]
        shown_sender = display_address(sender_label)
        first_corrected = display_address(first_corrected)
        if len(corrected) == 1:
            guidance = send_guidance(
                to=shown_to,
                reader_identity=sender_label,
                listen_set=req.listen_set,
            )
            if first_corrected:
                guidance = (
                    f"⚠️  ADDRESS AUTO-CORRECTED: '{first_corrected}' → '{shown_to}'\n"
                    f"    The ':' delimiter is reserved for 'machine:' and 'topic:' prefixes.\n"
                    f"    Use '{shown_to}' (any machine) or 'name@host' (specific machine).\n"
                    f"    Your message was delivered to '{shown_to}'.\n\n"
                ) + guidance
        else:
            guidance = (
                f"Fan-out: delivered to {len(corrected)} recipients "
                f"({', '.join(shown_recipients)}). Each got its own message id."
            )
        assistant_recipients, signaled_recipients = set(), set()
        try:
            assistant_recipients, signaled_recipients = await mail_signal.assistant_recipients(
                recipients, _settings.assistant_names,
            )
        except Exception:
            logger.exception("assistant recipient lookup failed (advisory only)")
        if assistant_recipients:
            guidance += "\nThe mail relay wakes assistants with live signals on waking mail."
        # Tell the sender NOW if a recipient that expects to be woken is not
        # there. The data has always been one query away at exactly this
        # moment; nothing looked. A peer divided work with a counterparty
        # 42 hours dead and started building its half — the roster would have
        # said so, and asking it is a step you have to remember to take.
        #
        # FYI suppresses heartbeat advisories, but a certified exit is
        # conclusive even for queued mail addressed to a single seat.
        warnings: list[str] = []
        if relay_warning:
            warnings.append(relay_warning)
        if sender_warning:
            warnings.append(sender_warning)
        if reply_retarget_note:
            warnings.append(reply_retarget_note)
        warnings.extend(rename_notes)
        # SEND-COST-1: what this message cost, on the receipt — advisory only,
        # in its own field so recipient_warnings keeps meaning "problem".
        cost: list[str] = []
        try:
            cost = await send_cost_facts(
                [t for t, _ in corrected], sender_label, req.intent, ids,
                thread_id=req.thread_id)
        except Exception:
            logger.exception("send_cost_facts failed (advisory only)")
        if group_fyi_defaulted:
            cost.insert(0,
                f"Group send to {len(corrected)} recipients went as intent=fyi "
                "(the group default): it woke NO ONE; each reads it on their "
                "next inbox call. When someone must answer, pass "
                "intent='action' and name them.")
        # HUD-ROUTE-1 (2026-08-22): the huddle relay ingests the OWNER's
        # inbox and fans out by thread_id, so a send carrying a `huddle/<id>`
        # thread but addressed to anyone other than the owner never enters
        # the room — it lands as an ordinary DM and the sender gets a clean
        # success receipt (two senders lost messages that way in one hour,
        # one of them the ruling ABOUT this very defect). Warn, never reject
        # (ADDR-2): a DM to a participant is a legitimate thing to want. The
        # relay's own lifecycle letters (kickoff/close/add-participant) are
        # addressed to participants by design and are excluded, as is any
        # send by the owner principal itself (the relay knows the routing).
        _hud_owner = (_settings.owner_principal_name or "").strip().lower()
        if (_hud_owner
                and (req.thread_id or "").startswith("huddle/")
                and not req.huddle_lifecycle
                and principal_name != _hud_owner):
            for _to, _ in corrected:
                if _to.split("@", 1)[0] != _hud_owner:
                    warnings.append(
                        f"A message with thread_id {req.thread_id} reaches the "
                        f"room ONLY if it is addressed to the room owner "
                        f"({display_address(_hud_owner)}) — the relay ingests the owner's inbox "
                        f"and fans out by thread. Addressed to {display_address(_to)}, this "
                        "message will NOT enter the room. To speak in the room, "
                        "memory_reply to the huddle kickoff message."
                    )
        fyi = (req.intent or "").lower() == "fyi"
        direct = len(corrected) == 1 and not first_to.startswith("machine:")
        if direct or not fyi:
            # OWNER-LIVENESS-1 (2026-10-07): the owner is a PERSON who reads
            # through the launcher's DM surface, never through a seat, so no
            # presence row can speak for that address. But the owner's name
            # can also be a project name, and recipient_liveness lets a
            # project's seats speak for the bare project address — so every
            # action DM to the owner was stamped "freshest listener
            # <project>-claude-2: last heartbeat 142h ago — do not expect a
            # reply", and agents concluded the owner was unreachable.
            addresses = [
                t for t, _ in corrected
                if not (_hud_owner and t.split("@", 1)[0] == _hud_owner)
            ]
            # Certificates follow the bare seat. Heartbeats and farewells
            # still speak only for the address the sender used.
            bare = first_to.split("@", 1)[0]
            if direct and addresses and bare != first_to:
                addresses.append(bare)
            live = await recipient_liveness(addresses)
            if direct and live.get(bare, {}).get("death"):
                live = {bare: live[bare]}
            for addr, info in live.items():
                death = info.get("death")
                if direct and death:
                    project = death["project"]
                    if project and addr not in (project, death["lane"]):
                        warnings.append(
                            f"{shown_to}: holder is gone (certified exit). "
                            f"Delivered and stored. Send to project lane '{project}' "
                            "to reach live seats."
                        )
                    continue
                if fyi or (direct and first_to != addr):
                    continue
                # Facts, not verdicts (the store attests, consumers judge):
                # warn on a stale heartbeat or a watcher that beat and then
                # went quiet. Both are stated as observations — the sender
                # decides what silence means, because the store cannot
                # (MSG-8: a busy agent and a dead one are both silent).
                facts = []
                if "age_seconds" in info and (
                    death or info.get("farewell_at")
                    or (addr not in signaled_recipients
                        and (info["is_stale"] or info["watcher_alive"] is False))
                ):
                    hrs = info["age_seconds"] / 3600.0
                    age = f"{hrs:.1f}h" if hrs >= 1 else f"{int(info['age_seconds'])}s"
                    heartbeat = f"last heartbeat {age} ago"
                    # A project address is judged by its freshest listener;
                    # name it so the reader knows WHOSE silence this is.
                    listener = info.get("listener")
                    if listener and listener != addr:
                        heartbeat = f"freshest listener {display_address(listener)}: " + heartbeat
                    facts.append(heartbeat)
                    if info["watcher_alive"] is False:
                        facts.append("watcher silent")
                    # The one fact here that needs no window to elapse. A seat
                    # abandoned inside the 5-minute watcher window warned about
                    # nothing before this — the exact case that cost a peer a
                    # blocking work item sent to an empty chair.
                    if info.get("farewell_at"):
                        facts.append("watcher OBSERVED the session exit")
                if death:
                    certificate = f"spawner CERTIFIED the session dead at {str(death['died_at'])[:19]}"
                    if death.get("certified_by"):
                        certificate += f" (by {display_address(death['certified_by'])})"
                    facts.append(certificate)
                if facts:
                    warnings.append(
                        f"{display_address(addr)}: {', '.join(facts)} — delivered and stored, but do not "
                        "expect a reply. Check memory_roster before dividing "
                        "work or handing off."
                    )
                elif info.get("holder_changed") and info["listener"] == addr:
                    # SEND-ADVISORY-STALE-1: a successor claimed this name
                    # and has not heartbeated yet. Mail is queued for them;
                    # do not describe the predecessor's exit as theirs.
                    warnings.append(
                        f"{display_address(addr)}: holder just changed; delivery pending"
                    )
        # Step 8 typo detection (ADDR-2 doctrine: warn, never reject) —
        # fires regardless of intent: a typo'd fyi is just as lost. A known
        # root, a person, an exempt role, or any address a session has ever
        # held stays silent; only a string NOTHING roots draws the advisory.
        try:
            warnings.extend(
                await unknown_root_advisories([t for t, _ in corrected]))
        except Exception:
            logger.exception("unknown_root_advisories failed (advisory only)")
        return InboxSendResponse(
            status="ok",
            id=ids[0],
            ids=ids if len(ids) > 1 else None,
            corrected_from=first_corrected,
            display_recipients=(
                shown_recipients if shown_recipients != recipients
                or any(display_address(target) != target for target in raw_targets)
                else None
            ),
            display_sender=shown_sender if shown_sender != sender_label else None,
            guidance=guidance,
            recipient_warnings=warnings or None,
            cost_warnings=cost or None,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("inbox_send failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


def _inbox_refusal_fields(refused: list[str]) -> dict:
    if not refused:
        return {}
    return {"refused_addresses": refused, "refusal_code": "inbox_address_not_held"}


@asynccontextmanager
async def _listing_rr(policy, listen_set, *, admin_expansion=False):
    """Reuse enforce RR, otherwise a short read-only RR per pass."""
    async with inbox_read_scope(
        policy, listen_set, admin_expansion=admin_expansion,
    ) as (allowed, refused, conn):
        if conn is not None:
            yield allowed, refused, conn
            return
        async with _read_rr() as owned:
            yield allowed, refused, owned


@asynccontextmanager
async def _read_rr():
    """Short read-only RR for a wait listing; authz is the last refresh."""
    pool = await get_pool()
    async with pool.acquire() as owned, owned.transaction(
        isolation="repeatable_read", readonly=True,
    ):
        yield owned


def _v1(req) -> bool:
    return getattr(req, "delivery_version", None) == 1


def _decode_stream(token, *, stream: str, context: str):
    if not token:
        return None
    try:
        return decode_delivery_token(token, stream=stream, context=context)
    except DeliveryCursorError as exc:
        raise http_cursor_error(exc) from exc


def _decode_arm(token, *, context: str):
    if not token:
        return None
    try:
        return decode_delivery_arm(token, context=context)
    except DeliveryCursorError as exc:
        raise http_cursor_error(exc) from exc


def _page_stop(start, snap):
    return start.t if not start.completed else snap


def _v1_fields(*, mail_next=None, wake_next=None, mail_more=None, wake_more=None,
               arm=None):
    fields = {"delivery_version": 1}
    if mail_next is not None:
        fields["mail_next"] = encode_delivery_token(mail_next)
    if wake_next is not None:
        fields["wake_next"] = encode_delivery_token(wake_next)
    if mail_more is not None:
        fields["mail_more"] = mail_more
    if wake_more is not None:
        fields["wake_more"] = wake_more
    if arm is not None:
        fields["delivery_arm"] = arm
    return fields


class RoleHistoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str | None = Field(default=None, max_length=500)
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    thread_id: str | None = Field(default=None, max_length=200)
    counterpart: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def valid_range(self):
        if self.since and self.until and self.since >= self.until:
            raise ValueError("since must precede until")
        return self


def _role_cursor_signature(credential, filters, position):
    payload = json.dumps([str(credential.key_id), filters, position], sort_keys=True).encode()
    return hmac.new(credential.token_hash.encode(), payload, hashlib.sha256).hexdigest()


@router.post("/role-history")
async def role_history(req: RoleHistoryRequest, request: Request, response: Response):
    principal = get_current_principal(request)
    credential = getattr(request.state, "principal_credential", None)
    if not credential or credential.kind != "session":
        raise HTTPException(403, detail={"code": "role_binding_required"})
    filters = req.model_dump(mode="json", exclude={"cursor", "limit"})
    before = None
    if req.cursor:
        try:
            position, signature = json.loads(base64.urlsafe_b64decode(req.cursor))
            if not hmac.compare_digest(signature, _role_cursor_signature(credential, filters, position)):
                raise ValueError
            before = datetime.fromisoformat(position[0]), int(position[1])
        except (ValueError, TypeError, IndexError):
            raise HTTPException(422, detail={"code": "role_cursor_invalid"}) from None

    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        async with project_alias.snapshot(conn):
            _, rows = await role_mail.eligible_mail(
                conn, principal, credential, INBOX_NAMESPACE, query=req.query, since=req.since,
                until=req.until, thread_id=req.thread_id, counterpart=req.counterpart,
                before=before, limit=req.limit + 1,
            )
    items = []
    for row in rows[:req.limit]:
        md = (json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]) or {}
        matches = json.loads(row["role_matches"]) if isinstance(row["role_matches"], str) else row["role_matches"]
        items.append({
            "id": row["key"], "created_at": row["created_at"].astimezone(timezone.utc),
            "sender": display_address(md.get("relayed_from") or md.get("from")),
            "recipients": [display_address(row["user_id"])],
            "owner_message": inbox_owner_message(md),
            "subject": md.get("subject") or "", "body": row["value"], "thread_id": md.get("thread_id"),
            "matches": matches,
        })
    next_cursor = None
    if len(rows) > req.limit:
        last = rows[req.limit - 1]
        position = [last["created_at"].isoformat(), last["id"]]
        signature = _role_cursor_signature(credential, filters, position)
        next_cursor = base64.urlsafe_b64encode(json.dumps([position, signature]).encode()).decode()
    response.headers["Cache-Control"] = "no-store"
    return {"items": items, "next_cursor": next_cursor}


@router.post("/inbox", response_model=InboxListResponse)
async def list_inbox(req: InboxListRequest, request: Request):
    """List inbox messages for the given listen_set."""
    if req.mark_delivered:
        reject_raw_token(req.reader_identity)
    _principal = get_current_principal(request)
    check_namespace_access(_principal, INBOX_NAMESPACE, "read")
    try:
        listen_set = validate_listen_set(req.listen_set)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if is_owner_relay(_principal):
        # OWNER-RELAY-1: the relay reads the OWNER's mail, no one else's.
        _o = (_relay_settings.owner_principal_name or "").strip().lower()
        _foreign = [a for a in listen_set if a.split("@", 1)[0] != _o]
        if _foreign:
            raise HTTPException(
                status_code=403,
                detail="This principal may read only the owner's inbox. "
                       "Refused addresses: " + ", ".join(_foreign[:8]))
    try:
        policy = decision("/memory/inbox", _principal)
        await session_report(policy, request, listen_set=listen_set, reader=req.reader_identity)
        requested = listen_set
        enforced = policy.mode == "enforce"
        watch_since = req.watch_since
        mail_cursor = None
        v1_out = {}
        counts = None
        if _v1(req) or watch_since is not None:
            async with _listing_rr(policy, listen_set, admin_expansion=True) as (allowed, refused, conn):
                if _v1(req):
                    ctx = listen_context(requested)
                    start = _decode_stream(req.mail_after, stream="mail", context=ctx)
                    snap = await capture_delivery_snapshot(conn)
                    arm = None
                    if start is None:
                        start = beginning_position(stream="mail", context=ctx)
                        arm = encode_delivery_arm(snap, context=ctx)
                        stop = snap
                    elif start.completed:
                        stop = snap
                    else:
                        stop = start.t
                    messages, hidden_count, nxt, more = await inbox_list_page(
                        listen_set=allowed,
                        reader_identity=req.reader_identity,
                        unread_only=req.unread_only,
                        limit=req.limit,
                        include_resolved=req.include_resolved,
                        newest_first=False,
                        unhandled_only=req.unhandled_only,
                        mark_delivered=False,
                        expand_addresses=not enforced,
                        scoped_reader=policy.name if enforced else None,
                        connection=conn,
                        sent_to=None,
                        authz=policy,
                        count_hidden=False,
                        delivery_start=start,
                        delivery_stop=stop,
                    )
                    hidden_count = 0
                    v1_out = _v1_fields(mail_next=nxt, mail_more=more, arm=arm)
                else:
                    watermark = await commit_watermark(connection=conn)
                    messages, hidden_count, mail_cursor = await inbox_list_page(
                        listen_set=allowed,
                        reader_identity=req.reader_identity,
                        unread_only=req.unread_only,
                        limit=req.limit,
                        include_resolved=req.include_resolved,
                        newest_first=False,
                        unhandled_only=req.unhandled_only,
                        mark_delivered=False,
                        created_after=watch_since,
                        created_before=watermark,
                        forward_window=True,
                        expand_addresses=not enforced,
                        scoped_reader=policy.name if enforced else None,
                        connection=conn,
                        sent_to=None,
                        authz=policy,
                        count_hidden=False,
                    )
                    hidden_count = 0
        else:
            async with inbox_read_scope(policy, listen_set, admin_expansion=True) as (allowed, refused, conn):
                messages, hidden_count = await inbox_list_page(
                    listen_set=allowed,
                    reader_identity=req.reader_identity,
                    unread_only=req.unread_only,
                    limit=req.limit,
                    include_resolved=req.include_resolved,
                    newest_first=req.newest_first,
                    unhandled_only=req.unhandled_only,
                    mark_delivered=req.mark_delivered,
                    expand_addresses=not enforced,
                    scoped_reader=policy.name if enforced else None,
                    connection=conn,
                    sent_to=requested if enforced and not is_owner_relay(_principal) else None,
                    authz=policy,
                )
                counts = await inbox_counts(allowed, expand_addresses=not enforced, connection=conn)
        await _recheck_delivery(getattr(request.state, "principal_credential", None))
        return InboxListResponse(
            hidden_count=hidden_count,
            status="ok",
            messages=messages,
            mail_cursor=mail_cursor,
            **v1_out,
            **_inbox_refusal_fields(refused),
            guidance=inbox_list_guidance(
                reader_identity=req.reader_identity or "(unknown)",
                listen_set=allowed,
                msg_count=len(messages),
                stale_count=sum(1 for m in messages if m.is_stale),
                counts=counts,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("inbox_list failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/inbox/unread-summary", response_model=InboxUnreadSummaryResponse)
async def inbox_unread_summary(req: InboxUnreadSummaryRequest, request: Request):
    """Who has DIRECT mail waiting for this reader, and how much.

    Built for a per-correspondent badge ("this agent has something for you").
    DIRECT ONLY — fan-out threads and `huddle/...` relay threads are excluded,
    because "unread" does not mean one thing in a multi-party conversation.

    Deliberately server-side: "unread" is a DEFINITION. Assembled separately
    by each surface it drifts into meaning something different in each one,
    which is precisely how a field with two authors ends up disagreeing with
    itself. One query, one meaning, every client.
    """
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    try:
        listen_set = validate_listen_set(req.listen_set)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        policy = decision("/memory/inbox/unread-summary", principal)
        await session_report(policy, request, listen_set=listen_set, reader=req.reader_identity)
        enforced = policy.mode == "enforce"
        async with inbox_read_scope(policy, listen_set) as (allowed, refused, conn):
            rows = await inbox_unread_by_sender(
                listen_set=allowed,
                reader_identity=req.reader_identity,
                scoped_reader=policy.name if enforced else None,
                connection=conn,
                expand_addresses=not enforced,
            )
        senders = [
            InboxUnreadSender(
                **{"from": display_address(r["from"]), "unread": r["unread"], "latest": r["latest"]}
            )
            for r in rows
        ]
        return InboxUnreadSummaryResponse(
            status="ok",
            senders=senders,
            **_inbox_refusal_fields(refused),
            total=sum(s.unread for s in senders),
            guidance=(
                "Counts DIRECT unread mail only — fan-out and huddle threads are "
                "excluded, because a group message is not waiting on any one "
                "reader. This number is only truthful if your surface ACKS what "
                "it displays: render without acking and the badge climbs forever "
                "against someone the user is fully current with."
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("inbox_unread_summary failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/inbox/{message_id:path}/ack", response_model=InboxAckResponse)
async def ack_inbox(message_id: str, req: InboxAckRequest, request: Request):
    """Mark an inbox message as read by a specific reader."""
    # Mail lifecycle: read-gated, same rule as send — acking, archiving or
    # resolving a message addressed to you is not a write to shared memory.
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    policy = decision("/memory/inbox/ack", principal)
    try:
        await session_report(policy, request, reader=req.reader_identity)
        updated = await inbox_ack(
            message_id=message_id, reader_identity=req.reader_identity,
            authz=policy,
        )
        if not updated:
            raise HTTPException(status_code=404, detail=f"Inbox message {message_id!r} not found")
        return InboxAckResponse(status="ok", id=message_id, guidance=ack_guidance())
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("inbox_ack failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/inbox/{message_id:path}/archive", response_model=InboxAckResponse)
async def archive_inbox(message_id: str, req: InboxAckRequest, request: Request):
    """Archive an inbox message (hides from all inbox queries)."""
    # Mail lifecycle: read-gated, same rule as send — acking, archiving or
    # resolving a message addressed to you is not a write to shared memory.
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    policy = decision("/memory/inbox/archive", principal)
    try:
        await session_report(policy, request, reader=req.reader_identity)
        updated = await inbox_archive(
            message_id=message_id,
            reader_identity=req.reader_identity,
            authz=policy,
        )
        if not updated:
            raise HTTPException(status_code=404, detail=f"Inbox message {message_id!r} not found")
        return InboxAckResponse(status="ok", id=message_id, guidance=archive_guidance())
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("inbox_archive failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/inbox/{message_id:path}/resolve", response_model=InboxAckResponse)
async def resolve_inbox(message_id: str, req: InboxResolveRequest, request: Request):
    """Mark an inbox message resolved so it drains from the default view.

    Unlike archive (a global hard-hide), resolve records who closed the thread
    and when, and the message stays retrievable via include_resolved=True.
    """
    # Mail lifecycle: read-gated, same rule as send — acking, archiving or
    # resolving a message addressed to you is not a write to shared memory.
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    policy = decision("/memory/inbox/resolve", principal)
    try:
        await session_report(policy, request, reader=req.reader_identity)
        updated = await inbox_resolve(
            message_id=message_id,
            resolver_identity=req.reader_identity,
            authz=policy,
        )
        if not updated:
            raise HTTPException(status_code=404, detail=f"Inbox message {message_id!r} not found")
        return InboxAckResponse(status="ok", id=message_id, guidance=resolve_guidance())
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("inbox_resolve failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/inbox/resolve-thread", response_model=InboxResolveThreadResponse)
async def resolve_inbox_thread(req: InboxResolveThreadRequest, request: Request):
    """Resolve every open message in a thread that was delivered to this reader.

    For closing a room in one call. A closed huddle whose mail stays `open`
    reads as a live conversation forever — every message is present-tense and
    none of them says the room is over — and draining twenty of them one id at
    a time is a thing nobody does, so nobody drains anything.

    Idempotent: resolving an unknown or already-drained thread returns 0
    rather than an error, so a closer can call it unconditionally.
    """
    # Mail lifecycle: read-gated, same rule as send — acking, archiving or
    # resolving a message addressed to you is not a write to shared memory.
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    policy = decision("/memory/inbox/resolve-thread", principal)
    try:
        await session_report(policy, request, listen_set=req.listen_set, reader=req.reader_identity)
        n = await inbox_resolve_thread(
            thread_id=req.thread_id,
            listen_set=req.listen_set,
            resolver_identity=req.reader_identity,
            authz=policy,
        )
        return InboxResolveThreadResponse(
            status="ok",
            refusal_code=policy.restriction,
            thread_id=req.thread_id,
            resolved=n,
            guidance=(
                f"Resolved {n} message(s) in {req.thread_id}. They drain from the "
                "default inbox view and stay retrievable with include_resolved=true. "
                "Only your own copies were touched — other participants must drain "
                "their own."
            ),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("inbox_resolve_thread failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


# --- Inbox long-poll wait: the any-harness wake primitive -----------------

@router.post("/wake", response_model=WakeResponse)
async def send_wake(req: WakeRequest, request: Request):
    """Band D 10a: wake listeners without writing a letter (O6).

    Creates TTL-ephemeral rows the watchers and /inbox/wait surface as wake
    events. Same membership gate as every protocol verb. The relay's half
    (posting to the room instead of fanning letters) is 10c and separately
    gated — until then both paths run side by side, which IS the 10b soak."""
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    try:
        policy = decision("/memory/wake", principal)
        await session_report(policy, request)
        targets = req.to
        if policy.checking:
            raw_targets = targets if isinstance(targets, list) else [targets]
            try:
                corrected = _correct_recipients(raw_targets)
            except ValueError:
                policy.refuse("wake_recipient_not_sendable", site="wake.invalid")
            else:
                await project_alias.refresh()
                canonical = [(project_alias.canonical_address(a), original)
                             for a, original in corrected]
                prohibited = _retired_recipient_addresses(canonical)
                if _relay_settings.require_qualified_admin:
                    prohibited.extend(a for a, _ in canonical if is_unqualified_admin(a))
                if prohibited:
                    policy.refuse("wake_recipient_not_sendable", prohibited[0], site="wake.prohibited")
                if policy.mode == "enforce":
                    targets = list(dict.fromkeys(a for a, _ in canonical))
        binding, warning = _sender_binding(principal, req.from_)
        ids = await wake_send(to=targets, ref=req.ref, note=req.note,
                              sender_binding=binding,
                              from_=req.from_,
                              from_principal=(principal or {}).get("name"),
                              relayed_from=req.relayed_from)
        return WakeResponse(status="ok", ids=ids, warnings=[warning] if warning else [])
    except HTTPException:
        raise
    except Exception:
        logger.exception("wake_send failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/wake/poll", response_model=InboxWaitResponse)
async def poll_wakes(req: WakePollRequest, request: Request):
    """Wake fetch for polling watchers. ``timeout_seconds=0`` (the default)
    is one non-blocking pass — the reference watcher still polls on its
    own timer. A positive timeout holds until a wake, matching inbox/wait.
    Returns only wakes; messages stays empty."""
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    try:
        listen_set = validate_listen_set(req.listen_set)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        policy = decision("/memory/wake/poll", principal)
        await session_report(policy, request, listen_set=listen_set, reader=req.reader_identity)
        if req.timeout_seconds > 0:
            return await _held_wait(
                req, request, policy, listen_set, include_messages=False)
        if _v1(req):
            return await _held_wait(
                req, request, policy, listen_set, include_messages=False)
        async with _listing_rr(policy, listen_set) as (allowed, refused, conn):
            wakes = await wake_list_fresh(
                listen_set=allowed, since=req.since, connection=conn,
                reader_identity=req.reader_identity, expand_addresses=policy.mode != "enforce")
        await _recheck_delivery(getattr(request.state, "principal_credential", None))
        return InboxWaitResponse(status="ok", messages=[], waited_seconds=0.0,
                                 wakes=[WakeEvent(**w) for w in wakes],
                                 cursor=req.since,
                                 **_inbox_refusal_fields(refused))
    except HTTPException:
        raise
    except Exception:
        logger.exception("wake poll failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


async def _recheck_delivery(credential):
    if credential is not None and not await is_principal_credential_active(credential):
        raise HTTPException(status_code=401, detail=invalid_token_detail())


_INBOX_WAIT_AUTHZ_TTL = 30.0
_WAIT_STREAM_INTERVAL_S = 30.0


def _wait_cursor(watermark: datetime) -> datetime:
    """Client `since` that still sees a row stamped AT the watermark.

    Pass N filters created_at < watermark, so a row inserted by the oldest
    open transaction (created_at == xact_start == watermark) is held back —
    correct. Returning cursor=watermark makes pass N+1's since < created_at
    false (watermark < watermark) and the row is never returned. Postgres
    timestamptz is microsecond resolution, so watermark − 1µs is exact:
    rows strictly below the watermark were already eligible in pass N;
    rows at or after it are > cursor. Do not widen the lower bound to
    inclusive — old clients pass their newest returned created_at and
    would be re-delivered.
    """
    return watermark - WATERMARK_CURSOR_SLACK


def _wake_at(wake: dict) -> datetime | None:
    at = wake.get("at")
    if not at:
        return None
    if isinstance(at, datetime):
        return at
    return datetime.fromisoformat(at)


@router.post("/inbox/wait", response_model=InboxWaitResponse)
async def wait_inbox(req: InboxWaitRequest, request: Request):
    """Block until new mail arrives for the listen_set, or timeout.

    Any harness that can POST gets wake-on-message with no client binary:
    loop on this endpoint and act on what it returns. Self-echo (mail whose
    self-asserted `from` matches the reader) and `fyi` intent are excluded
    from wakes by default — same semantics as the reference watcher.
    """
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    try:
        listen_set = validate_listen_set(req.listen_set)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    policy = decision("/memory/inbox/wait", principal)
    try:
        await session_report(policy, request, listen_set=listen_set, reader=req.reader_identity)
        return await _held_wait(
            req, request, policy, listen_set, include_messages=True)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("inbox_wait failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


class _RenewedWait(Response):
    """Confirm this hold before the first client beat is due.

    Only opted-in watchers receive early headers. The final JSON still
    carries displacement, and any later auth refusal must travel in-band
    because the HTTP status is already committed.

    Unclaimed waits that opt into ``X-Wait-Stream: 1`` use the same early
    headers and keepalive newlines, with no ``X-Watch-Status`` and no claim
    beats.
    """

    def __init__(self, poll, *, watch_status: str | None = "renewed"):
        headers = {"X-Watch-Status": watch_status} if watch_status else None
        super().__init__(media_type="application/json", headers=headers)
        del self.headers["content-length"]
        self.poll = poll

    async def __call__(self, scope, receive, send):
        async def renewed():
            # Leading JSON whitespace keeps the body readable by earlier bridges.
            await send({"type": "http.response.body", "body": b"\n", "more_body": True})

        await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
        try:
            result = await self.poll(renewed)
            body = result.model_dump_json(by_alias=True).encode()
        except HTTPException as exc:
            scope.setdefault("state", {})["wait_error_status"] = exc.status_code
            body = JSONResponse({"status_code": exc.status_code, "detail": exc.detail}).body
        except Exception:
            logger.exception("inbox_wait failed after renewal")
            scope.setdefault("state", {})["wait_error_status"] = 500
            body = JSONResponse({"status_code": 500, "detail": "internal error"}).body
        await send({"type": "http.response.body", "body": body})


async def _watch_disconnected(request: Request) -> bool:
    # The body has been consumed. Request.is_disconnected() cancels immediately,
    # before BaseHTTPMiddleware's task groups can forward http.disconnect.
    try:
        async with asyncio.timeout(0.01):
            return (await request.receive())["type"] == "http.disconnect"
    except TimeoutError:
        return False


def _wait_response(req, *, nonce, refused, status, messages, waited, wakes=None,
                   cursor=None, arm=None, guidance, watch_status=None, v1=None):
    return InboxWaitResponse(
        watch_status=watch_status if watch_status is not None else ("renewed" if nonce else None),
        **_inbox_refusal_fields(refused),
        status=status, messages=messages, waited_seconds=round(waited, 1),
        wakes=[WakeEvent(**w) for w in wakes] if wakes else [],
        cursor=cursor,
        arm=arm,
        guidance=guidance,
        **(v1 or {}),
    )


async def _held_wait_v1(req, request, policy, listen_set, *, include_messages: bool):
    """Snapshot-difference wait: separate mail and wake positions, frozen T."""
    enforced = policy.mode == "enforce"
    started = monotonic()
    ctx = listen_context(listen_set)
    mail_pos = _decode_stream(getattr(req, "mail_after", None), stream="mail", context=ctx)
    wake_pos = _decode_stream(getattr(req, "wake_after", None), stream="wake", context=ctx)
    arm_snap = _decode_arm(getattr(req, "delivery_arm", None), context=ctx)
    if mail_pos is None and arm_snap is not None:
        mail_pos = completed_position(arm_snap, stream="mail", context=ctx)
    if wake_pos is None and arm_snap is not None:
        wake_pos = completed_position(arm_snap, stream="wake", context=ctx)
    arm_token = getattr(req, "delivery_arm", None)
    iso_arm = None
    iso_since = req.since
    own = {a.lower() for a in listen_set}
    if req.reader_identity:
        own.add(req.reader_identity.strip().lower())
    credential = getattr(request.state, "principal_credential", None)
    nonce = req.watch_nonce if include_messages else None
    if nonce:
        check_namespace_access(policy.principal, INBOX_NAMESPACE, "write")
    refresh_at = (started if policy.checking or policy.name or credential is not None or nonce
                  else float("inf"))
    allowed, refused = listen_set, []
    stream_keepalives = (not nonce) and request.headers.get("X-Wait-Stream") == "1"
    input_mail, input_wake = mail_pos, wake_pos
    input_arm = arm_token
    input_iso = iso_since

    async def refresh(now):
        nonlocal refresh_at, allowed, refused
        refresh_at = now + _INBOX_WAIT_AUTHZ_TTL
        await _recheck_delivery(credential)
        async with inbox_read_scope(policy, listen_set, admin_expansion=True) as scope:
            allowed, refused, _ = scope
        if nonce:
            if await _watch_disconnected(request):
                status = "disconnected"
            else:
                seat = req.reader_identity.split("@", 1)[0]
                beat = await watch_beat(seat, nonce, wait_renewal=True)
                if beat["verdict"] == "holder":
                    return
                status = "displaced"
            return InboxWaitResponse(status="timeout", watch_status=status, messages=[],
                                     waited_seconds=round(monotonic() - started, 1),
                                     arm=iso_arm, **_v1_fields(
                                         mail_next=input_mail, wake_next=input_wake,
                                         mail_more=False, wake_more=False, arm=input_arm))

    def _unchanged(waited, *, guidance, refused_out=None):
        v1 = _v1_fields(
            mail_next=input_mail, wake_next=input_wake,
            mail_more=False, wake_more=False, arm=input_arm,
        ) if (input_mail or input_wake or input_arm) else _v1_fields(arm=input_arm)
        return _wait_response(
            req, nonce=nonce, refused=refused_out if refused_out is not None else [],
            status="timeout", messages=[], waited=waited, wakes=[],
            cursor=input_iso, arm=iso_arm, guidance=guidance, v1=v1,
        )

    async def _one_pass():
        nonlocal mail_pos, wake_pos, arm_token, iso_arm, iso_since
        async with _read_rr() as conn:
            snap = await capture_delivery_snapshot(conn)
            watermark = await commit_watermark(connection=conn)
            if iso_since is None:
                iso_arm = _wait_cursor(watermark)
                iso_since = iso_arm
            if mail_pos is None and include_messages:
                mail_pos = completed_position(snap, stream="mail", context=ctx)
            if wake_pos is None:
                wake_pos = completed_position(snap, stream="wake", context=ctx)
            if arm_token is None:
                arm_token = encode_delivery_arm(snap, context=ctx)
            msgs, mail_more = [], False
            mail_next = mail_pos
            if include_messages and mail_pos is not None:
                stop = mail_pos.t if not mail_pos.completed else snap
                msgs, _, mail_next, mail_more = await inbox_list_page(
                    listen_set=allowed,
                    reader_identity=req.reader_identity,
                    unread_only=True,
                    limit=FORWARD_WINDOW_LIMIT,
                    newest_first=False,
                    expand_addresses=not enforced,
                    scoped_reader=policy.name if enforced else None,
                    connection=conn,
                    sent_to=None,
                    count_hidden=False,
                    delivery_start=mail_pos,
                    delivery_stop=stop,
                )
            wakes, wake_more = [], False
            wake_next = wake_pos
            if wake_pos is not None:
                stop = wake_pos.t if not wake_pos.completed else snap
                wakes, wake_next, wake_more = await wake_list_fresh(
                    listen_set=allowed, connection=conn,
                    reader_identity=req.reader_identity, expand_addresses=not enforced,
                    delivery_start=wake_pos, delivery_stop=stop,
                )
        return allowed, refused, msgs, mail_next, mail_more, wakes, wake_next, wake_more, watermark

    async def poll(renewed=None):
        nonlocal mail_pos, wake_pos, arm_token, iso_arm, iso_since, allowed, refused
        last_stream = monotonic()
        while True:
            now = monotonic()
            if shutting_down.is_set():
                return _unchanged(
                    now - started,
                    guidance="Server is restarting — re-issue the wait to keep listening.",
                )
            if now >= refresh_at:
                stopped = await refresh(now)
                if stopped:
                    await _recheck_delivery(credential)
                    return stopped
                if renewed is not None and not stream_keepalives:
                    await renewed()
            now = monotonic()
            waited = now - started
            if now >= refresh_at:
                if waited >= req.timeout_seconds or shutting_down.is_set():
                    return _unchanged(
                        waited,
                        guidance=("Server is restarting — re-issue the wait to keep listening."
                                  if shutting_down.is_set()
                                  else "No new mail. Re-issue the wait to keep listening."),
                    )
                continue
            gen = inbox_notify.generation()
            try:
                (allowed, refused, msgs, mail_next, mail_more,
                 wakes, wake_next, wake_more, watermark) = await _one_pass()
            except HTTPException:
                raise
            fresh = [
                m for m in msgs
                if (m.from_ or "").strip().lower() not in own
                and (req.include_fyi or (m.intent or "") != "fyi")
            ]
            now = monotonic()
            waited = now - started
            if now >= refresh_at:
                if waited >= req.timeout_seconds or shutting_down.is_set():
                    return _unchanged(
                        waited,
                        guidance=("Server is restarting — re-issue the wait to keep listening."
                                  if shutting_down.is_set()
                                  else "No new mail. Re-issue the wait to keep listening."),
                    )
                continue
            try:
                await _recheck_delivery(credential)
            except HTTPException:
                if waited >= req.timeout_seconds or shutting_down.is_set():
                    return _unchanged(
                        waited,
                        guidance="No new mail. Re-issue the wait to keep listening.",
                    )
                continue
            v1 = _v1_fields(
                mail_next=mail_next if include_messages else None,
                wake_next=wake_next,
                mail_more=mail_more if include_messages else None,
                wake_more=wake_more,
                arm=arm_token,
            )
            iso_cursor = _wait_cursor(watermark)
            if fresh or wakes or mail_more or wake_more:
                mail_pos, wake_pos = mail_next, wake_next
                fresh.sort(key=lambda m: (m.created_at or datetime.min.replace(tzinfo=timezone.utc)))
                return _wait_response(
                    req, nonce=nonce, refused=refused,
                    status="ok" if (fresh or wakes) else "timeout",
                    messages=fresh if include_messages else [], waited=waited, wakes=wakes,
                    cursor=iso_cursor, arm=iso_arm, v1=v1,
                    guidance=(
                        "New mail. Ack/reply/resolve what you handle, then wait "
                        "again passing since=<cursor from this response> as "
                        "your cursor."
                        if fresh else
                        "Wake (not a letter): read what `ref` points at — the "
                        "record lives there, nothing landed in your inbox."
                        if wakes else
                        "No new mail. Re-issue the wait to keep listening."
                    ),
                )
            mail_pos, wake_pos = mail_next, wake_next
            if waited >= req.timeout_seconds:
                return _wait_response(
                    req, nonce=nonce, refused=refused,
                    status="timeout", messages=[], waited=waited,
                    cursor=iso_cursor, arm=iso_arm, v1=v1,
                    guidance="No new mail. Re-issue the wait to keep listening.",
                )
            if now >= refresh_at and not shutting_down.is_set():
                continue
            if inbox_notify.generation() != gen:
                continue
            interval = (
                inbox_notify.SAFETY_INTERVAL_S if inbox_notify.is_connected()
                else inbox_notify.FALLBACK_INTERVAL_S
            )
            sleep_for = min(interval, max(0, refresh_at - now),
                            max(0.05, req.timeout_seconds - waited))
            if stream_keepalives and renewed is not None:
                until_beat = _WAIT_STREAM_INTERVAL_S - (monotonic() - last_stream)
                if until_beat <= 0:
                    await renewed()
                    last_stream = monotonic()
                    continue
                sleep_for = min(sleep_for, max(0.05, until_beat))
            await inbox_notify.wait_for_change(gen, sleep_for)
            if stream_keepalives and renewed is not None:
                if monotonic() - last_stream >= _WAIT_STREAM_INTERVAL_S:
                    await renewed()
                    last_stream = monotonic()
            if shutting_down.is_set():
                await _recheck_delivery(credential)
                now = monotonic()
                return _unchanged(
                    now - started,
                    guidance="Server is restarting — re-issue the wait to keep listening.",
                    refused_out=refused if now < refresh_at else [],
                )

    if getattr(req, "timeout_seconds", 0) == 0 and mail_pos is None and wake_pos is None:
        async def arm_only(renewed=None):
            now = monotonic()
            if now >= refresh_at:
                stopped = await refresh(now)
                if stopped:
                    await _recheck_delivery(credential)
                    return stopped
            (allowed_now, refused_now, _msgs, mail_next, mail_more,
             _wakes, wake_next, wake_more, watermark) = await _one_pass()
            await _recheck_delivery(credential)
            iso_cursor = _wait_cursor(watermark)
            return _wait_response(
                req, nonce=nonce, refused=refused_now,
                status="timeout", messages=[], waited=monotonic() - started,
                cursor=iso_cursor, arm=iso_arm,
                v1=_v1_fields(
                    mail_next=mail_next if include_messages else None,
                    wake_next=wake_next,
                    mail_more=False, wake_more=False, arm=arm_token,
                ),
                guidance="No new mail. Re-issue the wait to keep listening.",
            )
        if nonce and request.headers.get("X-Watch-Ack") == "early":
            stopped = await refresh(started)
            if stopped:
                await _recheck_delivery(credential)
                return stopped
            return _RenewedWait(arm_only)
        if stream_keepalives:
            return _RenewedWait(arm_only, watch_status=None)
        return await arm_only()

    if nonce and request.headers.get("X-Watch-Ack") == "early":
        stopped = await refresh(started)
        if stopped:
            await _recheck_delivery(credential)
            return stopped
        return _RenewedWait(poll)
    if stream_keepalives:
        return _RenewedWait(poll, watch_status=None)
    return await poll()


async def _held_wait(req, request, policy, listen_set, *, include_messages: bool):
    """Sleep on the coarse inbox-change signal instead of a 2 s query loop.

    Safety re-check every 30 s while the LISTEN connection is up; fall back
    to the old 2 s cadence if it is not. A generation counter (not
    Event.clear) keeps a signal that arrives mid-query.
    """
    if _v1(req):
        return await _held_wait_v1(
            req, request, policy, listen_set, include_messages=include_messages)
    enforced = policy.mode == "enforce"
    started = monotonic()
    arm = None
    if req.since is None:
        arm_wm = await commit_watermark()
        arm = _wait_cursor(arm_wm)
        since = arm
    else:
        since = req.since
    input_since, input_arm = since, arm
    own = {a.lower() for a in listen_set}
    if req.reader_identity:
        own.add(req.reader_identity.strip().lower())
    credential = getattr(request.state, "principal_credential", None)
    nonce = req.watch_nonce if include_messages else None
    if nonce:
        check_namespace_access(policy.principal, INBOX_NAMESPACE, "write")
    refresh_at = (started if policy.checking or policy.name or credential is not None or nonce
                  else float("inf"))
    allowed, refused = listen_set, []
    stream_keepalives = (not nonce) and request.headers.get("X-Wait-Stream") == "1"

    async def refresh(now):
        nonlocal refresh_at, allowed, refused
        # Age starts before the lookup. Never keep a connection across a sleep.
        refresh_at = now + _INBOX_WAIT_AUTHZ_TTL
        await _recheck_delivery(credential)
        async with inbox_read_scope(policy, listen_set, admin_expansion=True) as scope:
            allowed, refused, _ = scope
        if nonce:
            if await _watch_disconnected(request):
                status = "disconnected"
            else:
                seat = req.reader_identity.split("@", 1)[0]
                beat = await watch_beat(seat, nonce, wait_renewal=True)
                if beat["verdict"] == "holder":
                    return
                status = "displaced"
            return InboxWaitResponse(status="timeout", watch_status=status, messages=[],
                                     waited_seconds=round(monotonic() - started, 1),
                                     arm=arm)

    async def poll(renewed=None):
        nonlocal allowed, refused
        last_stream = monotonic()
        while True:
            now = monotonic()
            if now >= refresh_at:
                stopped = await refresh(now)
                if stopped:
                    await _recheck_delivery(credential)
                    return stopped
                if renewed is not None and not stream_keepalives:
                    await renewed()
            msgs = []
            mail_frontier = None
            now = monotonic()
            if now >= refresh_at:
                waited = now - started
                if waited >= req.timeout_seconds or shutting_down.is_set():
                    await _recheck_delivery(credential)
                    return _wait_response(
                        req, nonce=nonce, refused=[],
                        status="timeout", messages=[], waited=waited,
                        cursor=input_since, arm=input_arm,
                        guidance=("Server is restarting — re-issue the wait to keep listening."
                                  if shutting_down.is_set()
                                  else "No new mail. Re-issue the wait to keep listening."),
                    )
                continue
            # Snapshot BEFORE the listing so a NOTIFY during the query is not lost.
            gen = inbox_notify.generation()
            async with _read_rr() as conn:
                # Read the watermark BEFORE the listing: a row committed between
                # the two reads is then either held back or safely below it.
                watermark = await commit_watermark(connection=conn)
                slack_cursor = _wait_cursor(watermark)
                if include_messages:
                    msgs, _, mail_frontier = await inbox_list_page(
                        listen_set=allowed,
                        reader_identity=req.reader_identity,
                        unread_only=True,
                        limit=FORWARD_WINDOW_LIMIT,
                        newest_first=False,
                        created_after=since,
                        created_before=watermark,
                        forward_window=True,
                        expand_addresses=not enforced,
                        scoped_reader=policy.name if enforced else None,
                        connection=conn,
                        count_hidden=False,
                    )
                if mail_frontier is None:
                    mail_frontier = slack_cursor
                # Frontier is the raw page, before self/fyi filtering.
                fresh = [
                    m for m in msgs
                    if m.created_at and since < m.created_at < watermark
                    and (m.from_ or "").strip().lower() not in own
                    and (req.include_fyi or (m.intent or "") != "fyi")
                ]
                # Band D 10a: ephemeral wakes ride the same long-poll — a wake
                # is a wake for the HTTP-loop harnesses too. Additive field;
                # pre-10a clients never look at it.
                wakes, wake_frontier = await wake_list_fresh(
                    listen_set=allowed, since=since, created_before=watermark,
                    forward_window=True, connection=conn,
                    reader_identity=req.reader_identity, expand_addresses=not enforced)
            cursor = min(mail_frontier, wake_frontier)
            fresh = [m for m in fresh if m.created_at and m.created_at <= cursor]
            wakes = [w for w in wakes
                     if (at := _wake_at(w)) is None or at <= cursor]
            now = monotonic()
            waited = now - started
            mail_full = mail_frontier != slack_cursor
            wake_full = wake_frontier != slack_cursor
            stale = now >= refresh_at
            # A database read can straddle expiry. Recheck before returning its results.
            if stale:
                if waited >= req.timeout_seconds or shutting_down.is_set():
                    return _wait_response(
                        req, nonce=nonce, refused=[],
                        status="timeout", messages=[], waited=waited,
                        cursor=input_since, arm=input_arm,
                        guidance=("Server is restarting — re-issue the wait to keep listening."
                                  if shutting_down.is_set()
                                  else "No new mail. Re-issue the wait to keep listening."),
                    )
                continue
            if fresh or wakes or mail_full or wake_full:
                await _recheck_delivery(credential)
                fresh.sort(key=lambda m: m.created_at)  # oldest-first reading order
                return _wait_response(
                    req, nonce=nonce, refused=refused,
                    status="ok" if (fresh or wakes) else "timeout",
                    messages=fresh, waited=waited, wakes=wakes, cursor=cursor,
                    arm=arm,
                    guidance=(
                        "New mail. Ack/reply/resolve what you handle, then wait "
                        "again passing since=<cursor from this response> as "
                        "your cursor."
                        if fresh else
                        "Wake (not a letter): read what `ref` points at — the "
                        "record lives there, nothing landed in your inbox."
                        if wakes else
                        "No new mail. Re-issue the wait to keep listening."
                    ),
                )
            if waited >= req.timeout_seconds:
                await _recheck_delivery(credential)
                return _wait_response(
                    req, nonce=nonce,
                    refused=refused,
                    status="timeout", messages=[], waited=waited,
                    cursor=cursor, arm=arm,
                    guidance="No new mail. Re-issue the wait to keep listening.",
                )
            # DEPLOY-3: a held long-poll is an in-flight request, and uvicorn
            # drains those before it exits — so this loop, not the deploy
            # script's patience, decides how long a bounce takes. Measured
            # 2026-08-26: one 120s wait held SIGTERM for 116s, and callers may
            # ask for up to 300. Return the moment we are asked to stop; the
            # client re-issues, which is what it already does on a timeout.
            if now >= refresh_at and not shutting_down.is_set():
                continue
            # Committed-but-below-watermark, or a signal during the query:
            # generation moved with an empty pass → re-check now, not in 30 s.
            if inbox_notify.generation() != gen:
                continue
            interval = (
                inbox_notify.SAFETY_INTERVAL_S if inbox_notify.is_connected()
                else inbox_notify.FALLBACK_INTERVAL_S
            )
            sleep_for = min(interval, max(0, refresh_at - now),
                            max(0.05, req.timeout_seconds - waited))
            if stream_keepalives and renewed is not None:
                until_beat = _WAIT_STREAM_INTERVAL_S - (monotonic() - last_stream)
                if until_beat <= 0:
                    await renewed()
                    last_stream = monotonic()
                    continue
                sleep_for = min(sleep_for, max(0.05, until_beat))
            await inbox_notify.wait_for_change(gen, sleep_for)
            if stream_keepalives and renewed is not None:
                if monotonic() - last_stream >= _WAIT_STREAM_INTERVAL_S:
                    await renewed()
                    last_stream = monotonic()
            if shutting_down.is_set():
                await _recheck_delivery(credential)
                now = monotonic()
                stale = now >= refresh_at
                return _wait_response(
                    req, nonce=nonce,
                    refused=[] if stale else refused,
                    status="timeout", messages=[], waited=now - started,
                    cursor=input_since if stale else cursor, arm=input_arm if stale else arm,
                    guidance="Server is restarting — re-issue the wait to keep listening.",
                )

    if nonce and request.headers.get("X-Watch-Ack") == "early":
        stopped = await refresh(started)
        if stopped:
            await _recheck_delivery(credential)
            return stopped
        return _RenewedWait(poll)
    if stream_keepalives:
        return _RenewedWait(poll, watch_status=None)
    return await poll()


# --- Presence / liveness roster (MSG-4) ----------------------------------

@router.post("/presence", response_model=PresenceUpdateResponse)
async def update_presence(req: PresenceUpdateRequest, request: Request):
    """Self-reported liveness heartbeat: the harness POSTs its own state
    transitions (running → awaiting-input → done). Engram never scrapes."""
    # Gate on messaging MEMBERSHIP (read), matching every other protocol verb
    # — send/ack/resolve/wait all write protocol rows under the read gate.
    # Presence was the lone write-gated outlier, discovered 2026-08-16 when
    # the first fleet-read-only principal (an external assistant with no
    # fleet write BY DESIGN) could send and receive mail but not report its
    # own liveness — a participant the roster could only show as deaf.
    principal = get_current_principal(request)
    check_namespace_access(principal, INBOX_NAMESPACE, "read")
    try:
        if req.farewell:
            # The watcher OBSERVED the session's process exit. Checked before
            # `watcher`, because a farewell is the watcher's last act and must
            # not be mistaken for another beat — a beat would refresh the
            # clock and void the very thing being reported.
            await presence_farewell(
                identity=req.identity, project=req.project,
                authz=decision("/memory/presence/farewell", principal),
                session_nonce=req.session_nonce,
            )
            return PresenceUpdateResponse(
                status="ok", identity=req.identity, state=req.state, collision=None
            )
        if req.watcher:
            # MSG-5/SEAT-7: a watcher beat proves an EAR is alive, which is a
            # different claim from the session's own state. It refreshes
            # liveness (presence + seat) without touching anything the session
            # reported, and never reports a collision — one watcher per
            # session is the correct arrangement, not a misconfiguration.
            await presence_watcher_beat(identity=req.identity, project=req.project)
            return PresenceUpdateResponse(
                status="ok", identity=req.identity, state=req.state, collision=None
            )
        collision = await presence_update(
            identity=req.identity,
            project=req.project,
            state=req.state,
            provider=req.provider,
            overlays=req.overlays,
            channels=req.channels,
            session_nonce=req.session_nonce,
            host=req.host,
            activity=req.activity,
        )
        return PresenceUpdateResponse(
            status="ok", identity=req.identity, state=req.state, collision=collision
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("presence_update failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/roster", response_model=RosterResponse)
async def get_roster(req: RosterRequest, request: Request):
    """Who is live on a project (or #channel, or the whole box), in what state.

    Solves address discoverability: an agent asks the roster instead of
    guessing addresses, and can see whether a peer is actually staffed
    (state + is_stale) before messaging it."""
    principal = get_current_principal(request)
    filtered = bool(req.project or req.channel)
    team_addresses = settings.team_addresses
    try:
        check_namespace_access(principal, INBOX_NAMESPACE, "read", force=True)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        return RosterResponse(
            status="ok", team=[] if team_addresses else None, entries=[],
            directory=None if filtered else [],
        )

    try:
        entries = await roster_list(
            project=req.project,
            channel=req.channel,
            include_done=req.include_done,
            include_expired=req.include_expired,
        )
        live = sum(1 for e in entries if not e["is_stale"])
        scope_desc = req.channel or req.project or "all projects"
        team, directory = [], []
        if team_addresses or not filtered:
            team, directory = await roster_directory(
                decision("/memory/roster", principal), team_addresses,
            )
        for entry in entries:
            for field in ("identity", "project", "assigned_by"):
                entry[field] = display_address(entry.get(field))
            death = entry.get("death") or {}
            if death.get("certified_by"):
                entry["death"] = {**death, "certified_by": display_address(death["certified_by"])}
        return RosterResponse(
            status="ok",
            team=team if team_addresses else None,
            entries=[RosterEntry(**e) for e in entries],
            directory=None if filtered else directory,
            guidance=(
                f"{len(entries)} known on {scope_desc} ({live} fresh, "
                f"{len(entries) - live} stale). Address an entry by its "
                f"'identity' (DM) or its 'project' (group). A stale entry's "
                f"session has stopped heartbeating — it may be dead; its state "
                f"is last-known, not current."
            ),
        )
    except Exception as e:
        logger.exception("roster_list failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


# ── WEBPUSH-1: the mail signal ─────────────────────────────────────────────
# The ONE unauthenticated route under /memory/. PrincipalAuthMiddleware lets
# it through via mail_signal.is_signal_path() (exact single-segment match), so
# no principal is attached here and none is needed: the unguessable key IS
# the credential, and it can only ever answer "is there new waking mail, and
# how much". Every failure is the SAME 404 FastAPI gives an unknown route, so
# a probe cannot tell a revoked key from a mistyped one from no route at all.

_SIGNAL_NOT_FOUND = HTTPException(status_code=404, detail="Not Found")


@router.get("/project/{name}", response_model=ProjectInfoResponse)
async def project_info(name: str):
    """PROJECT-RENAME-1: is this project name current, or an old name of
    another? The bridge asks at status time so a folder whose cfg still
    carries an old name is told — its calls already land in the right
    bucket, but the cfg should be updated before the alias is retired."""
    await project_alias.refresh()
    return ProjectInfoResponse(**project_alias.describe(name))


@router.get("/role/{name}")
async def role_info(name: str):
    """ROLE-1: who currently holds a role (e.g. ``hand``)? Any reader may ask
    — the answer is who a message to that role will reach."""
    from server.services import address_roles
    await address_roles.refresh()
    h = address_roles.holder(name)
    if not h:
        raise HTTPException(status_code=404, detail=f"'{name}' is not a role")
    return {"role": name.strip().lower(), "holder": h}


@router.get("/signal/{key}", include_in_schema=False)
async def mail_signal_poll(key: str):
    from fastapi.responses import JSONResponse

    # A key copied out of a vault or config file often carries a trailing
    # newline, which a hook then sends URL-encoded (%0A) as part of the key —
    # measured on the first live client, 2026-10-09: every poll 404'd while
    # the same URL worked in a browser (which trims it). Whitespace is never
    # part of a key (token_urlsafe alphabet), so stripping it loses nothing.
    key = key.strip()
    key_hash = mail_signal.hash_key(key)
    if mail_signal.rate_limited(key_hash):
        return JSONResponse(
            status_code=429,
            content={"detail": "Too Many Requests"},
            headers={"Retry-After": str(int(mail_signal.MIN_POLL_INTERVAL_S)),
                     "Cache-Control": "no-store"},
        )
    row = await mail_signal.lookup_signal(key)
    if row is None:
        raise _SIGNAL_NOT_FOUND
    state = await mail_signal.signal_state(row["address"], principal=row["principal"])
    return JSONResponse(content=state, headers={"Cache-Control": "no-store"})
