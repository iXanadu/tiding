"""Deny-by-default allowlist for smoke-marked principals."""

from contextvars import ContextVar, Token

from server.models import MAX_ADDR

ALLOWED_MUTATIONS = frozenset({"claim", "release", "watch_claim"})

_request_principal: ContextVar[dict | None] = ContextVar(
    "engram_request_principal", default=None,
)


def bind_request_principal(principal) -> Token:
    return _request_principal.set(principal)


def reset_request_principal(token: Token) -> None:
    _request_principal.reset(token)


def request_principal():
    return _request_principal.get()


def blocks_alias_expansion(principal=None) -> bool:
    from server.services.principal_service import is_smoke_marked
    return is_smoke_marked(principal if principal is not None else request_principal())


def refuse_mutation(
    principal,
    mutation,
    *,
    project=None,
    seat=None,
    session_key=None,
    nonce=None,
    listen_set=None,
):
    """Refuse a marked principal unless this is an allowed exact-seat mutation."""
    from server.services import project_alias
    from server.services.principal_service import is_smoke_marked, smoke_binding
    from server.services.session_credentials import refusal

    if not is_smoke_marked(principal):
        return None
    if mutation not in ALLOWED_MUTATIONS:
        raise refusal("smoke_session_restricted")
    binding = smoke_binding(principal)
    if mutation in {"claim", "release", "watch_claim"}:
        token = (nonce or "").strip() if isinstance(nonce, str) else ""
        if not token or len(token) > MAX_ADDR:
            raise refusal("session_key_nonce_required", 422)
    if mutation == "claim" and seat != binding["seat"]:
        raise refusal("smoke_session_restricted")
    if project is not None:
        resolved = project_alias.canonical(project)
        if resolved != project or resolved != binding["project"]:
            raise refusal("smoke_session_restricted")
    if session_key is not None and session_key != binding["session_key"]:
        raise refusal("smoke_session_restricted")
    if seat is not None and seat != binding["seat"]:
        raise refusal("smoke_session_restricted")
    if listen_set:
        allowed = {binding["seat"], binding["project"], (principal or {}).get("name")}
        if any((item or "").strip().lower() not in allowed for item in listen_set):
            raise refusal("smoke_session_restricted")
    return binding
