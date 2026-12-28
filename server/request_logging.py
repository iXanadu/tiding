"""OBS-REQLOG-1 middleware — records one row per request.

Registered outside auth, standby, seat_homes, and TrustedHost, deliberately.
The interesting requests for this trail are often the ones that never reach a
route: a rejected credential (401/403 from PrincipalAuthMiddleware) and a
forged Host header (400 from TrustedHost) are exactly the events an operator
needs to see, and an inner middleware would be short-circuited before it could
record them.

The ASGI scope shares request state with auth and the held wait, even
when they finish in a different task.
"""
import json
import logging
import time
from contextvars import ContextVar

from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from server.config import settings
from server.services.request_log import record_request, should_log
from server.services.mail_signal import redact_path
from server.token_format import contains_raw_token, redact_tokens
from server.write_validation import (
    RAW_TOKEN_REFUSAL,
    has_raw_token_query_or_provenance,
    is_write_request,
)

logger = logging.getLogger(__name__)

# nginx's status for "client closed the request"; the server did nothing wrong.
CLIENT_CLOSED_REQUEST = 499
# Shared with Starlette's outer error handler to suppress a send to a closed client.
HTTP_DISCONNECTED_SCOPE_KEY = "http_disconnected"

# Client-supplied, so bounded before it reaches the table — an unbounded
# header is a free write amplifier.
_MAX_PROVENANCE = 64

# Filled by the watch/presence operation from the seat row it already loaded.
# The request-log insert reads this; a probe SELECT is not allowed.
_seat_act_evidence: ContextVar[dict | None] = ContextVar("seat_act_evidence", default=None)
_request_actor: ContextVar[dict | None] = ContextVar("request_actor", default=None)


def caused_by_client_disconnect(exc: BaseException) -> bool:
    """Find ClientDisconnect in either exception chain, including explicit causes."""
    pending = [exc]
    seen = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        if isinstance(error, ClientDisconnect):
            return True
        seen.add(id(error))
        pending.extend(link for link in (error.__cause__, error.__context__) if link is not None)
    return False


def log_client_closed_request(request: Request) -> None:
    """One INFO line, no traceback — a hangup is not a server error."""
    path = redact_tokens(redact_path(request.url.path))
    parts = [request.method, path]
    principal = getattr(request.state, "principal", None)
    name = principal.get("name") if isinstance(principal, dict) else None
    if name:
        parts.append(f"principal={name}")
    logger.info("client closed request %s", " ".join(parts))


def provenance_project(request):
    """The caller's X-Engram-Project, clipped; None if it carries a raw token."""
    project = _clip(request.headers.get("x-engram-project"))
    return None if project and contains_raw_token(project) else project


def _clip(value):
    """Trim a provenance header to something safe to store; None stays None."""
    if not value:
        return None
    return value.strip()[:_MAX_PROVENANCE] or None


def bind_request_actor(principal: dict | None) -> None:
    """Remember the authenticated principal for seat-act evidence."""
    slot = _request_actor.get()
    if slot is None:
        slot = {}
        _request_actor.set(slot)
    slot.clear()
    if principal:
        slot["id"] = principal.get("id")
        slot["is_admin"] = bool(principal.get("is_admin"))


def report_observed_seat(
    seat: str | None,
    claimant_principal_id: str | None = None,
    metadata=None,
) -> None:
    """Stamp evidence from a seat row this operation already loaded.

    Never raises — observability must not fail the route. Refusals and
    no-match lookups must not call this. Mutates the request-scoped slot so
    BaseHTTPMiddleware's inner task is visible to the outer request-log insert.
    """
    try:
        if metadata is not None:
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            metadata = metadata or {}
            claimant_principal_id = (
                metadata.get("claimant_principal_id") or claimant_principal_id
            )
        safe = _safe_seat(seat)
        if not safe:
            return
        actor = _request_actor.get() or {}
        slot = _seat_act_evidence.get()
        if slot is None:
            slot = {}
            _seat_act_evidence.set(slot)
        slot.update({
            "seat": safe,
            "seat_source": "resolved",
            "seat_claimant_principal_id": claimant_principal_id,
            "actor_principal_id": actor.get("id"),
            "actor_is_admin": actor.get("is_admin") if "is_admin" in actor else None,
        })
    except Exception:
        logger.exception("seat-act evidence stamp failed")


def seat_act_evidence() -> dict | None:
    slot = _seat_act_evidence.get()
    if slot and slot.get("seat_source"):
        return slot
    return None


def _safe_seat(value: str | None) -> str | None:
    clipped = _clip(value)
    if not clipped:
        return None
    redacted = redact_tokens(clipped)
    if not isinstance(redacted, str) or contains_raw_token(redacted):
        return None
    return _clip(redacted)


def _logged_seat_fields(request, principal, header_seat: str | None) -> dict:
    observed = seat_act_evidence()
    if observed is not None:
        return {
            "seat": observed.get("seat"),
            "seat_source": observed.get("seat_source"),
            "seat_claimant_principal_id": observed.get("seat_claimant_principal_id"),
        }
    child = principal and principal.get("key_kind") == "session"
    # Session keys log the bound seat, never a client-supplied header
    # (same rule as bound_project).
    if child and principal.get("bound_seat"):
        return {
            "seat": _safe_seat(principal.get("bound_seat")),
            "seat_source": "header",
            "seat_claimant_principal_id": None,
        }
    header = _safe_seat(header_seat)
    if header:
        return {
            "seat": header,
            "seat_source": "header",
            "seat_claimant_principal_id": None,
        }
    return {
        "seat": None,
        "seat_source": None,
        "seat_claimant_principal_id": None,
    }


class RequestLogMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        request = Request(scope)
        _seat_act_evidence.set({})
        _request_actor.set({})
        path = scope["path"]
        log_path = redact_path(path)
        if (not settings.standby_mode and is_write_request(request.method, path)
                and (contains_raw_token(log_path) or has_raw_token_query_or_provenance(request))):
            refusal = JSONResponse({"detail": RAW_TOKEN_REFUSAL}, status_code=422)
            return await refusal(scope, receive, send)

        machine = request.headers.get("x-engram-machine")
        project = request.headers.get("x-engram-project")
        seat = request.headers.get("x-engram-seat")
        # Standby is a read-only replica, so it never inserts into request_log.
        write_log = (
            not settings.standby_mode
            and settings.request_log_enabled
            and should_log(path)
            and not any(contains_raw_token(value) for value in (log_path, machine, project, seat) if value)
        )

        started = time.perf_counter()
        finished = None
        status = 500
        response_complete = False
        disconnected = False

        # The app can keep working after a disconnect or the last byte.
        def finish():
            nonlocal finished
            if finished is None:
                finished = time.perf_counter()

        async def watched_receive() -> Message:
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                scope[HTTP_DISCONNECTED_SCOPE_KEY] = True
                # ASGI servers can also return this event after a completed response.
                if not response_complete:
                    disconnected = True
                finish()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal status, response_complete
            if scope.get(HTTP_DISCONNECTED_SCOPE_KEY):
                return
            try:
                await send(message)
            except OSError as exc:
                finish()
                # receive can observe the disconnect while this send is in flight.
                if disconnected and isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                    return
                raise
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                response_complete = True
                finish()

        try:
            try:
                await self.app(scope, watched_receive, guarded_send)
            except Exception as exc:
                if not caused_by_client_disconnect(exc):
                    status = 500
                    raise
                disconnected = True
                scope[HTTP_DISCONNECTED_SCOPE_KEY] = True
            else:
                status = getattr(request.state, "wait_error_status", status)
            if disconnected:
                status = CLIENT_CLOSED_REQUEST
                log_client_closed_request(request)
        finally:
            if write_log:
                finish()
                duration_ms = int((finished - started) * 1000)
                principal = getattr(request.state, "principal", None)
                observed = seat_act_evidence()
                seat_fields = _logged_seat_fields(request, principal, seat)
                actor_id = (
                    observed.get("actor_principal_id") if observed
                    else ((principal or {}).get("id") if principal else None)
                )
                actor_admin = (
                    observed.get("actor_is_admin") if observed
                    else (bool(principal.get("is_admin")) if principal else None)
                )
                await record_request(
                    principal=(principal or {}).get("name") if principal else None,
                    principal_key=getattr(request.state, "principal_key", None),
                    auth_source=getattr(request.state, "auth_source", None),
                    method=request.method,
                    # PATH ONLY — url.path excludes the query string by
                    # construction, so a value a client put in a URL cannot be
                    # recorded here. Do not switch this to str(request.url).
                    # WEBPUSH-1: a signal key lives in the path, so it is masked
                    # before it can land in the table.
                    path=redact_tokens(log_path),
                    status=status,
                    duration_ms=duration_ms,
                    # Same header PUBLIC-SURFACE-2 keys on. Set by the edge only,
                    # replaced (never merely appended) by proxy_set_header, so
                    # its presence means "came in from the internet".
                    via_public=bool(
                        settings.public_proxy_header
                        and request.headers.get(settings.public_proxy_header)
                    ),
                    # OBS-SESSION-1: provenance the bridge already sends on every
                    # call. Recorded, never trusted — a client can set these, so
                    # they answer "which box says it called" and are not evidence
                    # against a caller that lies. That is enough for the question
                    # they exist for: separating our own fleet's traffic by origin.
                    machine=_clip(machine),
                    project=(
                        principal.get("bound_project")
                        if principal and principal.get("key_kind") == "session"
                        else _clip(project)
                    ),
                    actor_principal_id=actor_id,
                    actor_is_admin=actor_admin,
                    **seat_fields,
                )
