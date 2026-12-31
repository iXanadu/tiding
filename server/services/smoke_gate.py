"""Deny-by-default allowlist for smoke-marked principals."""

from server.models import MAX_ADDR

ALLOWED_MUTATIONS = frozenset({"claim", "release", "watch_claim"})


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
