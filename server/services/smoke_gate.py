"""Request policy for release-check principals."""

from contextvars import ContextVar, Token

from fastapi import Request

_request_principal: ContextVar[dict | None] = ContextVar(
    "request_principal", default=None,
)


def bind_request_principal(principal) -> Token:
    return _request_principal.set(principal)


def reset_request_principal(token: Token) -> None:
    _request_principal.reset(token)


def blocks_alias_expansion(principal=None) -> bool:
    from server.services.principal_service import is_smoke_marked
    return is_smoke_marked(principal if principal is not None else _request_principal.get())


def refuse_mutation(principal) -> None:
    from server.services.principal_service import is_smoke_marked
    from server.services.session_credentials import refusal

    if is_smoke_marked(principal):
        raise refusal("smoke_session_restricted")


async def deny_smoke_mutation(request: Request) -> None:
    from server.dependencies import get_current_principal

    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        refuse_mutation(get_current_principal(request))
