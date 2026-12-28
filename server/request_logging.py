"""OBS-REQLOG-1 middleware — records one row per request.

Registered outside auth, standby, seat_homes, and TrustedHost, deliberately.
The interesting requests for this trail are often the ones that never reach a
route: a rejected credential (401/403 from PrincipalAuthMiddleware) and a
forged Host header (400 from TrustedHost) are exactly the events an operator
needs to see, and an inner middleware would be short-circuited before it could
record them.

ClientDisconnectMiddleware is added after this one so it runs outermost among
user middleware: a hangup in auth or standby never becomes a 500.

The ASGI scope shares request state with auth and the held wait, even
when they finish in a different task.
"""
import asyncio
import logging
import time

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
# Set on the ASGI scope when receive yields http.disconnect. Request logging
# reads it so a hangup is one 499 row, not a 500 from the exception path.
HTTP_DISCONNECTED_SCOPE_KEY = "http_disconnected"

# Client-supplied, so bounded before it reaches the table — an unbounded
# header is a free write amplifier.
_MAX_PROVENANCE = 64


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


class RequestLogMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        request = Request(scope)
        path = scope["path"]
        log_path = redact_path(path)
        if (not settings.standby_mode and is_write_request(request.method, path)
                and (contains_raw_token(log_path) or has_raw_token_query_or_provenance(request))):
            refusal = JSONResponse({"detail": RAW_TOKEN_REFUSAL}, status_code=422)
            return await refusal(scope, receive, send)

        machine = request.headers.get("x-engram-machine")
        project = request.headers.get("x-engram-project")
        seat = request.headers.get("x-engram-seat")
        # Standby is exempt from request_log INSERT: that replica is read-only
        # (see tests/test_standby.py: a standby request must not write
        # request_log). record_request would be a write. Disconnects in
        # standby still become 499-shaped at ClientDisconnectMiddleware
        # (no send, one INFO line); they simply have no trail row.
        if (settings.standby_mode or not settings.request_log_enabled
                or not should_log(path)
                or any(contains_raw_token(value) for value in (log_path, machine, project, seat) if value)):
            return await self.app(scope, receive, send)

        started = time.perf_counter()
        finished = None
        status = 500
        cancelled = False

        # The app can keep working after a disconnect or the last byte.
        def finish():
            nonlocal finished
            if finished is None:
                finished = time.perf_counter()

        async def logged_receive() -> Message:
            message = await receive()
            if message["type"] == "http.disconnect":
                finish()
            return message

        async def logged_send(message: Message) -> None:
            nonlocal status
            try:
                await send(message)
            except OSError:
                finish()
                raise
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                finish()

        try:
            await self.app(scope, logged_receive, logged_send)
            status = getattr(request.state, "wait_error_status", status)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            if not scope.get(HTTP_DISCONNECTED_SCOPE_KEY):
                status = 500
            raise
        finally:
            finish()
            if (
                not cancelled
                and scope.get(HTTP_DISCONNECTED_SCOPE_KEY)
                and status >= 400
            ):
                status = CLIENT_CLOSED_REQUEST
            duration_ms = int((finished - started) * 1000)
            principal = getattr(request.state, "principal", None)
            child = principal and principal.get("key_kind") == "session"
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
                project=principal.get("bound_project") if child else _clip(project),
                seat=principal.get("bound_seat") if child else _clip(seat),
            )


class ClientDisconnectMiddleware:
    """CLIENT-DISCONNECT-500-1: one place that owns a hangup.

    Pure ASGI, added last so it sits outside auth, standby, seat_homes, and
    request logging. It watches ``receive`` for ``http.disconnect``. After
    that, ClientDisconnect or any other exception (including FastAPI's 400
    from a mid-body read on a non-write route) is one outcome: no further
    send, one INFO line, no traceback. CancelledError still propagates.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        disconnected = False
        forwarded_start = False

        async def watched_receive() -> Message:
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                disconnected = True
                scope[HTTP_DISCONNECTED_SCOPE_KEY] = True
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal forwarded_start
            # Hang up before any response: do not send 400/499/500 into a
            # closed socket. A stream that already started (inbox wait) must
            # still finish; swallowing there would truncate the body.
            if (
                not forwarded_start
                and (disconnected or scope.get(HTTP_DISCONNECTED_SCOPE_KEY))
            ):
                return
            if message["type"] == "http.response.start":
                forwarded_start = True
            await send(message)

        try:
            await self.app(scope, watched_receive, guarded_send)
        except asyncio.CancelledError:
            raise
        except ClientDisconnect:
            disconnected = True
            scope[HTTP_DISCONNECTED_SCOPE_KEY] = True
        except Exception:
            if disconnected or scope.get(HTTP_DISCONNECTED_SCOPE_KEY):
                disconnected = True
            else:
                raise
        if disconnected and not forwarded_start:
            log_client_closed_request(Request(scope))
