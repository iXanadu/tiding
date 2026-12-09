from fastapi import HTTPException, Request
from fastapi.routing import APIRoute

from server.token_format import contains_raw_token

RAW_TOKEN_REFUSAL = {
    "code": "raw_token_refused",
    "message": "Store a reference to where the token lives instead of the raw token.",
}

_READ_POST_PATHS = frozenset({
    "/memory/get",
    "/memory/search",
    "/memory/keys",
    "/memory/inbox",  # Its optional delivery stamp checks the reader separately.
    "/memory/inbox/unread-summary",
    "/memory/inbox/wait",
    "/memory/wake/poll",
    "/memory/roster",
    "/session/seats",
})
_PROVENANCE_HEADERS = (
    "x-engram-machine",
    "x-engram-project",
    "x-engram-cwd",
    "x-engram-model",
    "x-engram-model-source",
)


def is_write_request(method: str, path: str) -> bool:
    if method == "POST":
        return path.rstrip("/") not in _READ_POST_PATHS
    return method in {"PUT", "PATCH", "DELETE"}


def has_raw_token_metadata(request: Request) -> bool:
    if contains_raw_token(request.scope["path"]):
        return True
    if any(
        contains_raw_token(name) or contains_raw_token(value)
        for name, value in request.query_params.multi_items()
    ):
        return True
    return any(
        contains_raw_token(value)
        for header in _PROVENANCE_HEADERS
        for value in request.headers.getlist(header)
    )


def reject_raw_token(value: str | None) -> None:
    if value is not None and contains_raw_token(value):
        raise HTTPException(status_code=422, detail=RAW_TOKEN_REFUSAL)


class TokenCheckedRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()
        if self.body_field is None or not any(
            is_write_request(method, self.path) for method in self.methods
        ):
            return handle

        async def checked(request: Request):
            # Check the decoded input before FastAPI validation can echo it
            # or a model validator can normalize and log it.
            body = await request.body()
            if body:
                try:
                    payload = await request.json()
                except (ValueError, RecursionError):
                    payload = body.decode(errors="replace")
                pending = [payload]
                while pending:
                    value = pending.pop()
                    if isinstance(value, str):
                        reject_raw_token(value)
                    elif isinstance(value, dict):
                        pending.extend(value)
                        pending.extend(value.values())
                    elif isinstance(value, list):
                        pending.extend(value)
            return await handle(request)

        return checked
