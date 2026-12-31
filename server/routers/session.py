"""Seat registry endpoints — sessions claim addresses, they don't compute them.

The registry is deliberately a separate surface from ``/memory/presence``:
presence answers "is anyone home at this address", the registry answers "whose
address is this". Conflating them is what let two sessions upsert one presence
row and silently share an identity.

See docs/design/session-registry.md.
"""

import json
import logging
import re
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from server.config import settings
from server.services.smoke_gate import deny_smoke_mutation
from server.services.inbox_authz import decision, session_report
from server.services import project_alias, role_mail, session_credentials, watch_progress
from server.dependencies import check_namespace_access, get_current_principal
from server.models import (
    AddressEntry,
    AddressRegisterResponse,
    DeathCertRequest,
    DeathCertResponse,
    ProjectRegistryEntry,
    ProjectRegistryResponse,
    SeatClaimRequest,
    SessionCredentialRequest,
    SessionCredentialResponse,
    SeatClaimResponse,
    SeatEntry,
    SeatListRequest,
    SeatListResponse,
    SeatReleaseRequest,
    SeatReleaseResponse,
)
from server.services.mail_signal import redact_path
from server.services.session_registry import (
    SEAT_NAMESPACE,
    address_register,
    death_certify,
    is_reserved_lane,
    parked_seats,
    project_registry,
    seat_claim,
    seat_list,
    seat_release,
)
from server.token_format import (
    PRINCIPAL_TOKEN_PREFIX,
    SESSION_TOKEN_PREFIX,
    SIGNAL_KEY_PREFIX,
    contains_raw_token,
    redact_tokens,
)
from server.write_validation import TokenCheckedRoute

logger = logging.getLogger(__name__)

_BODY_FIELDS = ("session_key", "project", "preferred_seat", "assigned_by", "runtime_seat")
_SAFE_CODE = re.compile(r"^[a-z0-9_]{1,64}$")
_SAFE_FIELD = re.compile(r"^[a-z0-9][a-z0-9._#/@-]{0,63}$")
_TOKEN_PREFIXES = (PRINCIPAL_TOKEN_PREFIX, SESSION_TOKEN_PREFIX, SIGNAL_KEY_PREFIX)


def _raise_site(exc: BaseException) -> str:
    site = "unknown"
    tb = exc.__traceback__
    while tb is not None:
        path = tb.tb_frame.f_code.co_filename.replace("\\", "/")
        if "/server/" in path:
            site = f"{path.rsplit('/', 1)[-1]}:{tb.tb_lineno}"
        tb = tb.tb_next
    return site


def _loggable_field(value) -> bool:
    return (
        isinstance(value, str)
        and _SAFE_FIELD.fullmatch(value)
        and not any(prefix in value for prefix in _TOKEN_PREFIXES)
        and not contains_raw_token(value)
    )


def _log_value(key, value) -> str:
    if key == "runtime_seat":
        return json.dumps(value) if isinstance(value, bool) else "<omitted>"
    if _loggable_field(value):
        return json.dumps(value)
    return "<omitted>"


def _refusal_code(detail) -> str:
    if isinstance(detail, dict):
        code = detail.get("code")
        if isinstance(code, str) and _SAFE_CODE.fullmatch(code):
            return code
    return "<omitted>"


def _request_fields(request: Request) -> list[str]:
    raw = getattr(request, "_body", None)
    if raw is None:
        return []
    try:
        payload = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        payload = {}
    if not isinstance(payload, dict):
        return []
    return [
        f"{key}={_log_value(key, payload[key])}"
        for key in _BODY_FIELDS
        if payload.get(key) is not None
    ]


def _log_client_refusal(request: Request, exc: HTTPException) -> None:
    principal = getattr(request.state, "principal", None)
    code = _refusal_code(exc.detail)
    path = redact_tokens(redact_path(request.url.path))
    parts = [
        f"{request.method} {path} {exc.status_code}",
        f"code={code}",
        f"site={_raise_site(exc)}",
    ]
    if isinstance(principal, dict) and principal.get("name"):
        name = principal["name"]
        if not _loggable_field(name):
            name = "<omitted>"
        parts.append(f"principal={name}")
    key_name = getattr(request.state, "principal_key", None)
    if key_name:
        if not _loggable_field(key_name):
            key_name = "<omitted>"
        parts.append(f"principal_key={key_name}")
    if code != "raw_token_refused":
        parts.extend(_request_fields(request))
    logger.warning("session refusal %s", " ".join(parts))


class SessionRoute(TokenCheckedRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_session_request(request: Request):
            try:
                return await handle(request)
            except HTTPException as exc:
                if 400 <= exc.status_code <= 499:
                    _log_client_refusal(request, exc)
                raise

        return handle_session_request


router = APIRouter(
    prefix="/session", tags=["session"], route_class=SessionRoute,
    dependencies=[Depends(deny_smoke_mutation)],
)
read_router = APIRouter(prefix="/session", tags=["session"], route_class=SessionRoute)


@router.get("/role-capabilities")
async def role_capabilities():
    supported = settings.session_keys == "on" and not settings.standby_mode
    return {"role_claim_grant": supported, "role_history": supported}


@router.post("/credentials", response_model=SessionCredentialResponse)
async def issue_session_credential(req: SessionCredentialRequest, request: Request, response: Response):
    result = await session_credentials.issue(
        getattr(request.state, "principal_credential", None), get_current_principal(request),
        SEAT_NAMESPACE, req.project, req.session_key, req.session_nonce,
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/claim", response_model=SeatClaimResponse, response_model_exclude_unset=True)
async def claim_seat(req: SeatClaimRequest, request: Request, response: Response):
    """Allocate (or re-confirm) this session's unique inbox address.

    Idempotent on ``session_key`` — a bridge restart re-claims the same seat
    rather than burning an ordinal, so a running session's address never moves
    underneath it or its watcher.
    """
    principal = get_current_principal(request)
    check_namespace_access(principal, SEAT_NAMESPACE, "write")
    credential = getattr(request.state, "principal_credential", None)
    role_grant = None
    if {"assigned_role", "holder_key_name"} & req.model_fields_set:
        principal, credential, role_grant = await role_mail.holder_for_grant(
            principal, credential, req.assigned_role, req.holder_key_name, req.session_nonce, req.runtime_seat,
        )
    policy = decision("/session/claim", principal, session_key=req.session_key)
    await session_report(policy, request, seat_proof=False, project=req.project)
    try:
        result = await seat_claim(
            session_key=req.session_key,
            project=req.project,
            provider=req.provider,
            session_nonce=req.session_nonce,
            host=req.host,
            preferred_seat=req.preferred_seat,
            assigned_by=req.assigned_by,
            runtime_seat=req.runtime_seat,
            authz=policy,
            principal=principal,
            credential=credential,
            role_grant=role_grant,
        )
    except session_credentials.MintQuotaExceeded as exc:
        raise await session_credentials.audit_quota(exc) from None
    except HTTPException:
        raise
    except ValueError as e:
        # Exhausted ordinals is a caller problem (a session_key that changes
        # every claim), not a server fault — 409 so it is actionable.
        raise HTTPException(status_code=409, detail=str(e))
    except Exception:
        logger.exception("seat_claim failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")

    seat = result["seat"]
    guidance = (
        f"You hold seat '{seat}'. Listen on it AND on your project group "
        f"address '{req.project}' (group mail still reaches you). "
        f"Your watcher MUST resolve the same seat — if it was armed before "
        f"this claim it will pick the seat up from the seat file on its next "
        f"poll. This seat is your whole address; roles (tester, orchestrator) "
        f"are assigned in the huddle, not encoded here."
    )
    if result.get("renamed_from"):
        guidance = (
            f"Registration MOVED from '{result['renamed_from']}' to '{seat}' "
            f"(runtime seat). Continuity now returns '{seat}'.\n\n" + guidance
        )
    if result.get("warning"):
        guidance = f"⛔ {result['warning']}\n\n{guidance}"
    if "raw_token" in result:
        response.headers["Cache-Control"] = "no-store"
    return SeatClaimResponse(
        **({"raw_token": result["raw_token"]} if "raw_token" in result else {}),
        **({"assigned_role": result["assigned_role"]} if "assigned_role" in result else {}),
        status="ok",
        refusal_code=policy.restriction,
        seat=seat,
        is_new=result.get("is_new", False),
        reclaimed_from=result.get("reclaimed_from"),
        warning=result.get("warning"),
        renamed_from=result.get("renamed_from"),
        guidance=guidance,
    )


@router.post("/release", response_model=SeatReleaseResponse)
async def release_seat(req: SeatReleaseRequest, request: Request):
    """Free this session's seat immediately.

    The clean path: an explicit release returns the ordinal now, so the next
    session gets a tight number instead of waiting out the grace period.
    """
    principal = get_current_principal(request)
    check_namespace_access(principal, SEAT_NAMESPACE, "write")
    policy = decision("/session/release", principal)
    await session_report(policy, request, seat_proof=False, project=req.project)
    if principal and principal.get("key_kind") == "session" and (
        req.session_key != principal["bound_session_key"]
        or project_alias.canonical(req.project) != principal["bound_project"]
    ):
        raise session_credentials.refusal("session_key_child_ceiling")
    try:
        released = await seat_release(
            req.session_key,
            req.project,
            req.evidence,
            session_nonce=req.session_nonce,
            authz=policy,
            credential=getattr(request.state, "principal_credential", None),
            actor=(principal or {}).get("name"),
            granted_seat=req.seat.strip().lower() if req.seat is not None else None,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("seat_release failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")
    return SeatReleaseResponse(status="ok", released=released)


@router.post("/death", response_model=DeathCertResponse)
async def certify_death(req: DeathCertRequest, request: Request):
    """LANE-4: a spawner certifies an occupant's death (testimony intake).

    Accepted even while the presence row looks live — a heartbeat can
    outlive a kill, never observe one. Rejections are for MALFORMED certs
    only: both idempotency keys absent, or (reservation on) a seat that is
    the lane string — the spawner-side seat_for() fallback trap, which
    would certify that the LANE died. Pre-reservation that same equality is
    an honest first occupant and passes (PM amendment, 2026-08-14).

    Not admin-gated, and no stricter than the rest of /session/* (PM ack):
    the middleware's posture decides who gets here at all. A certificate is
    testimony and testimony carries a name — so the certifier is RECORDED
    (principal name when authenticated, else the middleware's auth_source,
    e.g. legacy/loopback), never silently absent.
    """
    principal = get_current_principal(request)
    # The principal is a dict from the middleware, not an object — the first
    # live cert (2026-08-14, death/claude-ab-hosta) recorded a whole dict
    # repr in certified_by because getattr() silently missed. Name only.
    if isinstance(principal, dict):
        certifier = principal.get("name")
    else:
        certifier = getattr(principal, "name", None)
    certifier = (
        certifier
        or (str(principal) if principal else None)
        or getattr(request.state, "auth_source", "anonymous")
    )
    if not req.session_key and not req.seat:
        raise HTTPException(
            status_code=422,
            detail="no idempotency key: session_key is empty and seat is "
                   "empty — send at least one (SEAT-6 fallback is "
                   "seat+died_at)",
        )
    if req.seat and is_reserved_lane(req.seat, req.project):
        raise HTTPException(
            status_code=422,
            detail=f"lane_as_seat: {req.seat!r} is this project's lane, not "
                   f"an occupant — a spawner-side seat_for() fallback filled "
                   f"in the mailbox where the granted seat belongs. Send the "
                   f"granted occupant seat or empty.",
        )
    policy = decision("/session/death", principal)
    await session_report(policy, request, seat_proof=False, project=req.project)
    if principal and principal.get("key_kind") == "session" and (
        not principal["bound_seat"] or req.seat != principal["bound_seat"]
        or (req.session_key and req.session_key != principal["bound_session_key"])
        or project_alias.canonical(req.project) != principal["bound_project"]
    ):
        raise session_credentials.refusal("session_key_child_ceiling")
    try:
        result = await death_certify(
            session_key=req.session_key,
            seat=req.seat,
            lane=req.lane,
            project=req.project,
            provider=req.provider,
            host=req.host,
            session_nonce=req.session_nonce,
            died_at=req.died_at,
            cause=req.cause,
            graceful=req.graceful,
            certified_by=certifier,
            authz=policy,
            credential=getattr(request.state, "principal_credential", None),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("death_certify failed")
        raise HTTPException(status_code=500, detail="death intake failed")
    return DeathCertResponse(status="ok", **result)


@router.get("/addresses", response_model=AddressRegisterResponse)
async def list_addresses(request: Request, project: str | None = None):
    """ADDR-REG: every name the store is holding, and why — the owner's view.

    The register /session/seats is not: seats serves allocated rows; this
    additionally explains each name (undrained mail count, death evidence,
    the allocator's own skip reason) and synthesizes names that have NO seat
    row but are parked by open mail (the R8 class invisible everywhere else).
    Fleet-wide by default; ``?project=`` narrows. Facts plus the allocator's
    own policy — see AddressEntry for the contract's honesty rules.
    """
    check_namespace_access(get_current_principal(request), SEAT_NAMESPACE, "read")
    try:
        policy = decision("/session/addresses", get_current_principal(request))
        entries = await address_register(project, policy)
    except Exception:
        logger.exception("address_register failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")
    return AddressRegisterResponse(
        status="ok",
        refusal_code=policy.restriction,
        generated_at=datetime.now(timezone.utc).isoformat(),
        entries=[AddressEntry(**e) for e in entries],
    )


@router.get("/projects", response_model=ProjectRegistryResponse)
async def list_projects(request: Request):
    """Step 8: every project root the store knows — registered (claim-path
    census) plus observed-only (seat rows predating the registry). The
    address tree's verifiable root: what a sender checks a destination
    against, and where dormant projects stay visible."""
    check_namespace_access(get_current_principal(request), SEAT_NAMESPACE, "read")
    try:
        projects = await project_registry()
    except Exception:
        logger.exception("project_registry failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")
    return ProjectRegistryResponse(
        status="ok",
        generated_at=datetime.now(timezone.utc).isoformat(),
        projects=[ProjectRegistryEntry(**p) for p in projects],
    )


@read_router.post("/seats", response_model=SeatListResponse)
async def list_seats(req: SeatListRequest, request: Request):
    """Who holds which address. The registry's read side.

    With a project and ``include_parked``, launchers can skip names whose
    open mail would be refused to anyone except the listed claimant.
    A null claimant means no non-admin can inherit the mail.

    Pass ``session_key`` for a launcher's direct lookup — "what address did the
    session I spawned actually get?" — so a launcher reads the granted seat
    instead of reconstructing it and silently missing when an ordinal was
    granted. The seat is the whole address: there are no role aliases (a role
    is not unique or provider-stable, so it is never an address — it lives in
    the huddle/orchestration layer).
    """
    check_namespace_access(get_current_principal(request), SEAT_NAMESPACE, "read")
    try:
        policy = decision("/session/seats", get_current_principal(request))
        seats = await seat_list(req.project, req.session_key, policy)
        parked = await parked_seats(req.project) if req.include_parked else None
    except Exception:
        logger.exception("seat_list failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")
    return SeatListResponse(
        status="ok", refusal_code=policy.restriction, parked=parked, seats=[SeatEntry(**s) for s in seats],
    )


# ─── Watch-claim: one seat, one watch (docs/design/watch-claim.md v2) ────────
# Sensing only. These endpoints never gate delivery (a mute holder must not
# lock out a working deliverer — review kill K2), and a watcher that cannot
# reach them runs UNCLAIMED and loudly UNHELD (kill K3) — the repair crew
# hears each other while the store is sick.

from pydantic import AwareDatetime, BaseModel as _BM, Field as _F, StrictBool, model_validator  # local: models.py additions ride next pass

from server.watch_protocol import Revision, Subscription, WatchCommitRequest, WatchFence, WatchFilters

from server.services.watch_claim import (  # noqa: E402
    watch_beat as _watch_beat,
    watch_claim as _watch_claim,
    watch_release as _watch_release,
    watch_status as _watch_status,
)


class WatchClaimRequest(_BM):
    seat: str = _F(max_length=200)
    nonce: str = _F(min_length=8, max_length=64)
    armed_by: str = _F(default="agent", max_length=20)
    project_dir: str = _F(default="", max_length=4096)
    listen_set: list[str] = _F(default_factory=list, max_length=32)
    host: str | None = _F(default=None, max_length=200)
    # WATCH-CLAIM-4(b): the seat register's per-process session_nonce of
    # the session this watcher serves (bridge-spawned watchers get it from
    # their bridge). Lets the claim follow the seat; optional.
    seat_nonce: str | None = _F(default=None, max_length=64)

    progress_version: Literal[1] | None = None
    attempt: UUID | None = None
    reader_identity: str | None = _F(default=None, max_length=200)
    project: str | None = _F(default=None, min_length=1, max_length=200)
    filters: WatchFilters | None = None

    @model_validator(mode="after")
    def complete_progress_claim(self):
        if self.progress_version is not None and (
            self.attempt is None or not self.reader_identity or not self.project or self.filters is None
        ):
            raise ValueError("progress claims require attempt, reader_identity, project and filters")
        return self


class WatchBeatRequest(_BM):
    seat: str = _F(max_length=200)
    nonce: str = _F(min_length=8, max_length=64)
    # K2 delivery-liveness: the newest mail created_at this watcher has
    # actually EMITTED. A holder that beats but never advances this while
    # mail waits becomes displaceable — beating proves existence, this
    # proves delivery.
    fetched_through: str | None = _F(default=None, max_length=64)
    reader_attached: StrictBool | None = None
    reader_observed_at: AwareDatetime | None = None

    subscription: Subscription | None = None
    epoch: UUID | None = None
    expected_revision: Revision | None = None

    def fence(self):
        if all(value is None for value in (self.subscription, self.epoch, self.expected_revision)):
            return None
        if self.subscription is None or self.epoch is None:
            raise HTTPException(422, detail={"code": "watch_fence_incomplete"})
        return WatchFence.model_validate(self, from_attributes=True)


@router.post("/watch/claim")
async def watch_claim_endpoint(req: WatchClaimRequest, request: Request):
    principal = get_current_principal(request)
    check_namespace_access(principal, SEAT_NAMESPACE, "write")
    await session_report(decision("/session/watch/claim", principal), request,
                         reader=req.seat, listen_set=req.listen_set or ())
    try:
        progress = req if req.progress_version is not None else None
        caller = watch_progress.identity(request) if progress else None
        return await _watch_claim(
            seat=req.seat, nonce=req.nonce, armed_by=req.armed_by,
            project_dir=req.project_dir, listen_set=req.listen_set,
            host=req.host, seat_nonce=req.seat_nonce, progress=progress, progress_caller=caller,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("watch_claim failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/watch/beat")
async def watch_beat_endpoint(req: WatchBeatRequest, request: Request):
    principal = get_current_principal(request)
    check_namespace_access(principal, SEAT_NAMESPACE, "write")
    await session_report(decision("/session/watch/beat", principal), request,
                         reader=req.seat)
    try:
        fence = req.fence()
        if fence:
            if fence.expected_revision is None:
                raise HTTPException(422, detail={"code": "watch_fence_incomplete"})
            return await watch_progress.beat(fence, watch_progress.identity(request), req)
        return await _watch_beat(
            seat=req.seat, nonce=req.nonce, fetched_through=req.fetched_through,
            reader_attached=req.reader_attached, reader_observed_at=req.reader_observed_at,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("watch_beat failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/watch/release")
async def watch_release_endpoint(req: WatchBeatRequest, request: Request):
    principal = get_current_principal(request)
    check_namespace_access(principal, SEAT_NAMESPACE, "write")
    await session_report(decision("/session/watch/release", principal), request,
                         reader=req.seat)
    try:
        fence = req.fence()
        if fence:
            return await watch_progress.release(fence, watch_progress.identity(request, need_read=False))
        return await _watch_release(seat=req.seat, nonce=req.nonce)
    except HTTPException:
        raise
    except Exception:
        logger.exception("watch_release failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.post("/watch/commit")
async def watch_commit_endpoint(req: WatchCommitRequest, request: Request):
    try:
        return await watch_progress.commit(req, watch_progress.identity(request))
    except HTTPException:
        raise
    except Exception as exc:
        watch_progress.record_commit_failure(exc)
        logger.exception("watch_commit failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")


@router.get("/watch/status")
async def watch_status_endpoint(seat: str, request: Request, capabilities: bool = False):
    check_namespace_access(get_current_principal(request), SEAT_NAMESPACE, "read")
    try:
        # WATCH-ADMIN-SEAT-1: a shared role's coverage is per box; every
        # bridge stamps its box on X-Engram-Machine (client.py), so the
        # asking box is known without a bridge sweep.
        status = await _watch_status(seat=seat, host=request.headers.get("x-engram-machine"))
        if capabilities:
            status["watch_progress_version"] = watch_progress.WATCH_PROGRESS_VERSION
        return status
    except Exception:
        logger.exception("watch_status failed")
        raise HTTPException(status_code=500, detail="internal error — see server logs")
