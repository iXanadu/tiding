import asyncio
import logging
from contextlib import asynccontextmanager
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from server.auth import PrincipalAuthMiddleware
from server.config import settings
from server.shutdown import install_signal_hook
from server.db import close_pool, init_pool
from server.embeddings import close_client, init_client
from server.routers import (
    admin,
    dashboard,
    health,
    identity,
    memory,
    principals,
    session,
)
from server.services import address_roles, project_alias, seat_homes
from server.services.inbox_authz import decision as inbox_decision
from server.services.display_names import validate_display_aliases
from server.services.cleanup_task import (
    expiration_cleanup_loop,
    inbox_autoresolve_loop,
    inbox_janitor_loop,
    request_log_prune_loop,
    seat_sweep_loop,
    smoke_expiry_sweep_loop,
)
from server.services.seat_act_check import seat_act_check_loop
from server.standby import StandbyMiddleware, standby_lifespan
from server.token_format import contains_raw_token, redact_tokens

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper()),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def timestamp_uvicorn_handlers() -> None:
    """OBS-1: put a date on every uvicorn log line.

    basicConfig above only covers loggers that PROPAGATE to root. Uvicorn
    installs its own handlers (uvicorn, uvicorn.access, uvicorn.error) with
    propagate=False and formatters that carry no %(asctime)s — so the access
    log grew to 840k+ lines of which not one could be placed in time. That
    turned a one-lookup question ("when was /memory/forget called?") into
    unanswerable forensics during a reported data loss: the log proved the
    call happened and could not say when.

    Prepends %(asctime)s to each uvicorn handler's EXISTING formatter rather
    than replacing it — uvicorn's AccessFormatter subclass interpolates
    %(client_addr)s / %(status_code)s and colorizes; swapping it for a plain
    Formatter would trade the timestamp gap for a formatting regression.
    Mutating _style._fmt is stooping to a private attribute, but it is the
    documented shape of logging.Formatter since 3.2 and the alternative is
    shipping a parallel uvicorn log-config file that must be kept in sync
    with the launchd invocation on every box.

    Idempotent (skips handlers already stamped), and safe when uvicorn has
    not configured logging at all (test client, plain import): no handlers,
    no work.
    """
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        for handler in logging.getLogger(name).handlers:
            fmt = handler.formatter
            style = getattr(fmt, "_style", None)
            if style is None or "%(asctime)s" in style._fmt:
                continue
            style._fmt = "%(asctime)s " + style._fmt
            fmt._fmt = style._fmt
            if not fmt.datefmt:
                fmt.datefmt = "%Y-%m-%d %H:%M:%S %z"


class _RedactSignalKey(logging.Filter):
    """WEBPUSH-1: keep mail-signal keys out of uvicorn's access log.

    uvicorn.access records carry the request path (with query) as args[2] of
    (client_addr, method, full_path, http_version, status_code). The key is
    the credential for a login-free route, so it is masked here the same way
    the request_log middleware masks it. Drop URLs containing canonical
    credentials elsewhere and redact other token-shaped values in place.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        from server.services.mail_signal import redact_path
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            redacted = redact_path(args[2])
            decoded = unquote(redacted)
            if contains_raw_token(decoded):
                return False
            safe_url = redact_tokens(redacted)
            # Drop a URL if encoding prevents complete redaction in its
            # original representation.
            if redact_tokens(decoded) != unquote(safe_url):
                return False
            if safe_url != args[2]:
                record.args = args[:2] + (safe_url,) + args[3:]
        return True


def redact_signal_keys_in_access_log() -> None:
    """Idempotent: attach the filter to uvicorn.access once."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _RedactSignalKey) for f in access.filters):
        access.addFilter(_RedactSignalKey())


async def _bootstrap_admin():
    """Auto-create _bootstrap admin principal when require_auth=true and no admins exist.

    Uses ENGRAM_API_TOKEN as the raw token. A collision creates nothing and
    logs the recovery; startup goes on, since existing principals still work.
    """
    if not settings.require_auth or not settings.api_token:
        return

    from server.services.principal_service import (
        AliasConflictError,
        TokenConflictError,
        create_principal,
        list_principals,
    )

    admins = await list_principals(type=None, active_only=True)
    if any(p["is_admin"] for p in admins):
        return

    logger.warning(
        "require_auth=true but no admin principals exist. "
        "Auto-creating '_bootstrap' admin from ENGRAM_API_TOKEN."
    )
    import asyncpg
    try:
        await create_principal(
            name="_bootstrap",
            type="agent",
            is_admin=True,
            token=settings.api_token,
            read_namespaces=["*"],
            write_namespaces=["*"],
        )
    except asyncpg.UniqueViolationError:
        # BOOTSTRAP-COLLISION-1: reaching here means no active admin exists,
        # so the existing '_bootstrap' is retired or not an admin.
        logger.error(
            "No active admin, and a principal named '_bootstrap' already exists "
            "(retired or not an admin), so no admin was created. To recover: "
            "rename that row (UPDATE principals SET name = '_bootstrap-retired' "
            "WHERE name = '_bootstrap'), set a new ENGRAM_API_TOKEN, and restart."
        )
        return
    except AliasConflictError:
        logger.error(
            "No active admin, and a principal alias reserves '_bootstrap', "
            "so no admin was created. Retire that alias or restore an admin principal."
        )
        return
    except TokenConflictError:
        logger.error(
            "No active admin, and ENGRAM_API_TOKEN is already a key of an existing "
            "principal, so no admin was created. To recover: set a new "
            "ENGRAM_API_TOKEN and restart."
        )
        return
    logger.warning(
        "_bootstrap admin created. Use its token (ENGRAM_API_TOKEN) to create "
        "real principals, then deactivate _bootstrap."
    )


def check_bind_security(host: str, require_auth: bool, api_token: str,
                        allow_insecure_bind: bool) -> None:
    """SEC-1 secure-by-default gate. Refuse to serve a network-reachable,
    unauthenticated memory store unless the operator explicitly opts out.

    Loopback binds are always fine (tokenless local use is the personal
    default). A non-loopback bind requires EITHER auth configured
    (require_auth or an api_token) OR the explicit trusted-network opt-out
    ENGRAM_ALLOW_INSECURE_BIND=true (e.g. a Tailscale-only LAN).
    """
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if loopback or require_auth or api_token or allow_insecure_bind:
        return
    raise RuntimeError(
        f"REFUSING TO START: ENGRAM_HOST={host!r} exposes an UNAUTHENTICATED "
        "memory store beyond this machine. An open engram on a reachable "
        "network lets anyone read and write your agents' memory.\n"
        "Pick ONE:\n"
        "  1. Bind loopback (default):        ENGRAM_HOST=127.0.0.1\n"
        "  2. Turn on auth:                   ENGRAM_REQUIRE_AUTH=true (+ principal tokens)\n"
        "     or set a shared token:          ENGRAM_API_TOKEN=<token>\n"
        "  3. Trusted private network ONLY:   ENGRAM_ALLOW_INSECURE_BIND=true\n"
        "     (e.g. Tailscale/WireGuard — never on a public interface)"
    )


async def _project_alias_refresh_loop():
    while True:
        await asyncio.sleep(project_alias.CACHE_TTL_SECONDS)
        try:
            await project_alias.refresh(force=True)
            await address_roles.refresh(force=True)
        except Exception:
            logger.exception("alias/role refresh failed (cache kept)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # First, so even the startup lines below carry a date. Runs here rather
    # than at import because uvicorn configures its logging before loading
    # the app — at lifespan time its handlers exist and can be stamped.
    timestamp_uvicorn_handlers()
    redact_signal_keys_in_access_log()
    logger.info("Starting engram service")
    if settings.standby_mode:
        async with standby_lifespan(app):
            yield
        return
    check_bind_security(settings.host, settings.require_auth,
                        settings.api_token, settings.allow_insecure_bind)
    if settings.require_auth:
        logger.info("Principal-based authentication ENFORCED (require_auth=true)")
    elif settings.api_token:
        logger.info("API token authentication ENABLED")
    else:
        logger.info("API token authentication DISABLED (set ENGRAM_API_TOKEN to enable)")
    if settings.warn_unauthed:
        logger.info("WARN MODE: unauthenticated requests will be logged")
    await init_pool()
    skipped_homes = await seat_homes.prepare_mode(startup=True)
    await init_client()
    logger.info("Database pool and embedding client ready")

    await _bootstrap_admin()

    # DEPLOY-3: raise the stop flag from the SIGNAL, not from lifespan
    # shutdown — uvicorn drains in-flight requests first, so a hook here
    # would fire after the long-polls it needs to release.
    install_signal_hook()

    background_tasks = [
        asyncio.create_task(seat_sweep_loop()),
        asyncio.create_task(smoke_expiry_sweep_loop()),
    ]
    if skipped_homes:
        background_tasks.append(
            asyncio.create_task(seat_homes.retry_skipped_seats(skipped_homes))
        )
    if settings.cleanup_enabled:
        background_tasks.append(asyncio.create_task(expiration_cleanup_loop()))
    if settings.inbox_autoresolve_enabled:
        background_tasks.append(asyncio.create_task(inbox_autoresolve_loop()))
    if settings.inbox_janitor_enabled:
        background_tasks.append(asyncio.create_task(inbox_janitor_loop()))
    if settings.request_log_enabled:
        background_tasks.append(asyncio.create_task(request_log_prune_loop()))
    background_tasks.append(asyncio.create_task(seat_act_check_loop()))
    # PROJECT-RENAME-1: request validators read the alias map from cache.
    await project_alias.refresh(force=True)
    await address_roles.refresh(force=True)
    await validate_display_aliases()
    background_tasks.append(asyncio.create_task(_project_alias_refresh_loop()))
    yield
    logger.info("Shutting down")
    for task in background_tasks:
        task.cancel()
    for task in background_tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    await close_client()
    await close_pool()


app = FastAPI(
    title="engram",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(PrincipalAuthMiddleware)
app.add_middleware(seat_homes.SeatHomeTransitionMiddleware)
# Operator config, empty by default (ENGRAM_CORS_ORIGINS). Was hardcoded to
# https://claude.ai for an integration that never shipped — see config.py.
# Registered only when an origin is actually configured, so the default server
# advertises no cross-origin permission at all rather than an empty allowlist.
if settings.cors_origins_list():
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list(),
        allow_methods=["*"],
        allow_headers=["*"],
    )
app.add_middleware(StandbyMiddleware)
# Anti-DNS-rebinding: reject forged Host headers before routing. CORS does not
# stop rebinding (the malicious page becomes same-origin); a Host allowlist
# does. Starlette's TrustedHostMiddleware runs outermost (added last).
from starlette.middleware.trustedhost import TrustedHostMiddleware  # noqa: E402

app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts_list()
)

# Keep request logging and disconnect handling outside all other user
# middleware so auth, standby, and rejected hosts share the same handling.
from server.request_logging import (  # noqa: E402
    HTTP_DISCONNECTED_SCOPE_KEY,
    RequestLogMiddleware,
    caused_by_client_disconnect,
)

app.add_middleware(RequestLogMiddleware)


async def _discard_error_response(scope, receive, send):
    """ServerErrorMiddleware still propagates the exception for traceback logging."""


@app.exception_handler(500)
async def server_error_response(request: Request, exc: Exception):
    if request.scope.get(HTTP_DISCONNECTED_SCOPE_KEY):
        return _discard_error_response
    return PlainTextResponse("Internal Server Error", status_code=500)


@app.exception_handler(RequestValidationError)
async def redact_validation_error(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": redact_tokens(jsonable_encoder(exc.errors()))},
    )


@app.exception_handler(StarletteHTTPException)
async def report_session_ceiling(request: Request, exc: StarletteHTTPException):
    # FastAPI wraps body-read failures in a 400 before ExceptionMiddleware
    # handles it. Let request logging classify the original disconnect.
    if caused_by_client_disconnect(exc):
        raise exc
    if isinstance(exc.detail, dict) and exc.detail.get("code") == "session_key_child_ceiling":
        route = request.scope["route"]
        policy = inbox_decision(route.path, getattr(request.state, "principal", None))
        policy.observe_session("session_child_ceiling")
    if exc.status_code == 422:
        exc = StarletteHTTPException(422, redact_tokens(exc.detail), exc.headers)
    return await http_exception_handler(request, exc)


app.include_router(memory.router)
app.include_router(memory.presence_router)
app.include_router(session.router)
app.include_router(session.read_router)
app.include_router(admin.router)
# Resolve the ordinary DELETE /principals/{name}/aliases before smoke retirement.
app.include_router(principals.router)
app.include_router(principals.smoke_router)
app.include_router(identity.router)
app.include_router(health.router)
app.include_router(dashboard.router)

# Pinned, locally-built dashboard assets (Alpine + compiled Tailwind) —
# no CDN at runtime (2026-07-21 audit). Built by scripts/build-dashboard-assets.sh.
from pathlib import Path  # noqa: E402

from fastapi.staticfiles import StaticFiles  # noqa: E402

app.mount(
    "/static",
    StaticFiles(directory=Path(__file__).resolve().parent / "static"),
    name="static",
)


if __name__ == "__main__":
    # Prefer `python -m server` (see server/__main__.py) so guard-input equals
    # the real bind. This fallback keeps `python server/main.py` working.
    import uvicorn

    uvicorn.run(
        "server.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level,
    )
