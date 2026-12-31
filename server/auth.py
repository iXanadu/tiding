"""Principal-aware authentication middleware.

Two modes controlled by ENGRAM_REQUIRE_AUTH:

  false (default) — Enrichment mode:
    - If Bearer token matches a principal → request.state.principal = principal_dict
    - If Bearer token matches ENGRAM_API_TOKEN → request.state.principal = None (legacy compat)
    - If no token + no ENGRAM_API_TOKEN → anonymous, request.state.principal = None
    - If no token + ENGRAM_API_TOKEN set → 401

  true — Enforcement mode:
    - Bearer token MUST match a principal → request.state.principal = principal_dict
    - No token or unrecognized token → 401
    - Exempt paths: /health, /dashboard*, /bridge, /memory/signal/<key>
"""

import logging

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from server.config import settings
from server.request_logging import bind_request_actor
from server.services.mail_signal import is_signal_path, redact_path
from server.services.principal_service import get_principal_by_token
from server.token_format import SESSION_TOKEN_PREFIX, redact_tokens

logger = logging.getLogger(__name__)

# OWNER-RELAY-1: the only routes an owner-relay principal may call.
_RELAY_EXACT = {("POST", "/memory/inbox"), ("POST", "/memory/send"),
                ("POST", "/memory/roster"), ("GET", "/health")}
_RELAY_INBOX_ACTIONS = ("/ack", "/resolve")

_SERVICE_SENDER_EXACT = {
    ("POST", "/memory/send"),
    ("POST", "/memory/wake"),
    ("POST", "/session/seats"),
    ("GET", "/whoami"),
    ("GET", "/health"),
}


def owner_relay_names() -> set[str]:
    """Names of principals that relay the owner's words (config). Empty when
    no owner is configured: a relay for nobody is no relay."""
    if not (settings.owner_principal_name or "").strip():
        return set()
    return {n.strip().lower()
            for n in (settings.owner_relay_principals or "").split(",")
            if n.strip()}


def is_owner_relay(principal: dict | None) -> bool:
    return bool(principal) and (
        (principal.get("name") or "").strip().lower() in owner_relay_names())


def _relay_route_allowed(method: str, path: str) -> bool:
    if (method, path) in _RELAY_EXACT:
        return True
    return (method == "POST" and path.startswith("/memory/inbox/")
            and path.endswith(_RELAY_INBOX_ACTIONS))


def invalid_token_detail() -> str:
    return "Invalid or inactive token." if settings.require_auth else "Invalid API token."


def _smoke_provision_route(request: Request) -> bool:
    path = request.url.path.rstrip("/")
    if request.method == "POST" and path == "/admin/principals/smoke":
        return True
    prefix = "/admin/principals/smoke/"
    return (
        request.method == "DELETE"
        and path.startswith(prefix)
        and path[len(prefix):] not in ("", "aliases")
        and "/" not in path[len(prefix):]
    )


class PrincipalAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # Always allow exempt paths without auth (/static: the dashboard's
        # own vendored JS/CSS — public by nature, no data behind it)
        path = request.url.path
        auth_header = request.headers.get("authorization", "")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else None
        if (
            path == "/health"
            or path.startswith("/dashboard")
            or path == "/bridge"
            or path.startswith("/static/")
            # WEBPUSH-1: exactly /memory/signal/<one segment>, GET only. The
            # key in the path is the credential; anything else under
            # /memory/ — including /memory/signal itself — still needs a
            # bearer token.
            or (request.method == "GET" and is_signal_path(path))
        ):
            if token and token.startswith(SESSION_TOKEN_PREFIX):
                principal = await get_principal_by_token(token)
                if principal is None:
                    return self._reject(request, invalid_token_detail())
                return await self._accept_principal(request, call_next, principal)
            if (token and (request.method, path) not in _SERVICE_SENDER_EXACT
                    and settings.service_sender_names):
                try:
                    principal = await get_principal_by_token(token, record_usage=False)
                except Exception as exc:
                    logger.warning("SERVICE-SENDER lookup failed on auth-exempt route (%s)",
                                   type(exc).__name__)
                    principal = None
                if principal:
                    refused = self._fence_service_sender(request, principal)
                    if refused is not None:
                        return refused
            request.state.principal = None
            request.state.auth_source = "anonymous"
            return await call_next(request)

        if settings.require_auth:
            return await self._enforce(request, call_next, token)
        else:
            return await self._enrich(request, call_next, token)

    async def _enforce(self, request: Request, call_next, token: str | None):
        """Enforcement mode: require a valid principal token."""
        if not token:
            return self._reject(request, "Authentication required. Provide a Bearer token.")

        # Try principal lookup
        principal = await get_principal_by_token(
            token, record_usage=not _smoke_provision_route(request),
        )
        if principal:
            return await self._accept_principal(request, call_next, principal)

        return self._reject(request, invalid_token_detail())

    async def _enrich(self, request: Request, call_next, token: str | None):
        """Enrichment mode: identify principal if possible, fall back to legacy token check."""
        if not token:
            if settings.api_token:
                # Legacy behavior: api_token set but no Bearer header → 401
                return self._reject(
                    request,
                    "Authentication required. Set Authorization: Bearer <token> header.",
                )
            # No token configured, no token provided → anonymous
            if settings.warn_unauthed:
                self._warn_unauthed(request, "no token provided")
            request.state.principal = None
            request.state.auth_source = "anonymous"
            return await call_next(request)

        # Try principal lookup first
        principal = await get_principal_by_token(
            token, record_usage=not _smoke_provision_route(request),
        )
        if principal:
            return await self._accept_principal(request, call_next, principal)

        # Fall back to legacy ENGRAM_API_TOKEN comparison
        if settings.api_token and token == settings.api_token and not token.startswith(SESSION_TOKEN_PREFIX):
            if settings.warn_unauthed:
                self._warn_unauthed(request, "legacy API token (no principal)")
            request.state.principal = None
            request.state.auth_source = "legacy"
            return await call_next(request)

        return self._reject(request, invalid_token_detail())

    async def _accept_principal(self, request, call_next, principal):
        request.state.principal_credential = principal.pop("_credential")
        request.state.principal = principal
        request.state.principal_key = principal["key_name"]
        request.state.auth_source = "principal"
        bind_request_actor(principal)
        refused = (self._refuse_admin_on_public(request, principal)
                   or self._fence_owner_relay(request, principal)
                   or self._fence_service_sender(request, principal)
                   or self._fence_provision_only(request, principal))
        if refused is not None:
            return refused
        from server.services.smoke_gate import bind_request_principal, reset_request_principal
        token = bind_request_principal(principal)
        try:
            return await call_next(request)
        finally:
            reset_request_principal(token)

    def _refuse_admin_on_public(self, request: Request, principal: dict | None):
        """PUBLIC-SURFACE-2: an admin credential must not work from the open
        internet, even though the edge already hides /admin.

        check_namespace_access() short-circuits on is_admin by design, so an
        admin token pasted into any externally-hosted surface would carry
        unrestricted fleet-wide reach behind one bearer string. This is
        defence-in-depth at the layer where the operator cannot see what holds
        the token — not a response to a live incident.

        The marker is a header the public edge sets. SAFE AGAINST FORGERY BY
        CONSTRUCTION: presence of the header only ever REMOVES privilege, so a
        client that forges it merely denies itself. That is also why the app
        half can ship before the edge half — absent the header this is inert,
        which is exactly today's behaviour.
        """
        if not principal or not principal.get("is_admin"):
            return None
        header = settings.public_proxy_header
        if not header or not request.headers.get(header):
            return None
        client = request.client.host if request.client else "unknown"
        logger.warning(
            "ADMIN REFUSED ON PUBLIC SURFACE: principal=%s from %s on %s %s",
            principal.get("name"), client, request.method, redact_tokens(redact_path(request.url.path)),
        )
        return JSONResponse(
            status_code=403,
            content={"detail": "Admin credentials are not accepted on the "
                               "public surface. Use a scoped principal."},
        )

    def _fence_owner_relay(self, request: Request, principal: dict | None):
        """OWNER-RELAY-1: an owner-relay principal (the emergency Telegram
        bot) reaches the owner's mail and nothing else. Its namespace grant
        would otherwise read the whole store; the route fence is what makes
        a leaked bot token cost the owner's mail, not the fleet's memory."""
        if not is_owner_relay(principal):
            return None
        route = (request.method, request.url.path.rstrip("/"))
        if _relay_route_allowed(request.method, request.url.path):
            return None
        keys_enabled = settings.session_keys_enabled_for(principal)
        if route == ("POST", "/session/credentials") or (keys_enabled and route == ("POST", "/session/claim")):
            code = "session_key_privileged_principal" if keys_enabled else "session_keys_disabled"
            return JSONResponse(status_code=403, content={"detail": {"code": code}})
        logger.warning("OWNER-RELAY refused: principal=%s %s %s",
                       principal.get("name"), request.method,
                       redact_tokens(redact_path(request.url.path)))
        return JSONResponse(
            status_code=403,
            content={"detail": "This principal relays the owner's mail only: "
                               "inbox read/send/ack/resolve and the roster."},
        )

    def _fence_service_sender(self, request: Request, principal: dict) -> JSONResponse | None:
        if principal["name"].strip().lower() not in settings.service_sender_names:
            return None
        if (request.method, request.url.path) in _SERVICE_SENDER_EXACT:
            return None
        logger.warning("SERVICE-SENDER refused: principal=%s %s %s",
                       principal["name"], request.method, redact_tokens(redact_path(request.url.path)))
        return JSONResponse(
            status_code=403, content={"detail": "Route forbidden by the service-sender rule."},
        )

    def _fence_provision_only(self, request: Request, principal: dict) -> JSONResponse | None:
        if not principal.get("provision_smoke") or any(principal.get(field) for field in (
            "is_admin", "is_key_admin", "assign_roles", "read_namespaces", "write_namespaces",
        )):
            return None
        if _smoke_provision_route(request) or (
            request.method == "GET" and request.url.path.rstrip("/") == "/whoami"
        ):
            return None
        return JSONResponse(
            status_code=403,
            content={"detail": "This principal can only provision release-check principals."},
        )

    def _warn_unauthed(self, request: Request, reason: str) -> None:
        client = request.client.host if request.client else "unknown"
        logger.warning(
            "UNAUTHED REQUEST: %s %s from %s — %s",
            request.method,
            redact_tokens(redact_path(request.url.path)),
            client,
            reason,
        )

    def _reject(self, request: Request, detail: str) -> JSONResponse:
        client = request.client.host if request.client else "unknown"
        logger.warning(
            "AUTH FAILED: %s from %s on %s %s",
            detail,
            client,
            request.method,
            redact_tokens(redact_path(request.url.path)),
        )
        return JSONResponse(status_code=401, content={"detail": detail})
