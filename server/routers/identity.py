"""Caller-scoped identity endpoints.

These let a client discover its own principal record and capabilities
without an admin token. The token in the Authorization header is the
only input — the server returns who that token represents and what
namespaces it can read/write.
"""

import logging

from fastapi import APIRouter, Depends

from server.dependencies import require_principal
from server.models import WHOAMI_FIELDS, NamespacesResponse, WhoamiResponse
from server.services.admin_service import list_namespaces
from server.services.display_names import display_address
from server.services.inbox_authz import expand_principal_listen_set
from server.services.project_alias import expand_listen_set

logger = logging.getLogger(__name__)

router = APIRouter(tags=["identity"])


@router.get("/whoami", response_model=WhoamiResponse, response_model_exclude_unset=True)
async def whoami(principal: dict = Depends(require_principal)):
    identity = dict(principal)
    if identity["key_kind"] == "session":
        address = identity["bound_seat"]
        if address is None:
            identity.pop("parent_key_name", None)
            identity.pop("bound_seat", None)
    else:
        address = identity["name"].strip().lower()
    from server.services.principal_service import is_smoke_marked
    listen_set = [address] if address else []
    if address and not is_smoke_marked(identity):
        listen_set = [address] + await expand_listen_set([address])
    listen_set = expand_principal_listen_set(principal, listen_set)
    shown_name = display_address(identity["name"])
    payload = {key: identity[key] for key in WHOAMI_FIELDS if key in identity}
    return WhoamiResponse(
        **payload, inbox_address=display_address(address), listen_set=listen_set,
        display_name=shown_name if shown_name != identity["name"] else None,
    )


@router.get("/namespaces", response_model=NamespacesResponse)
async def namespaces(principal: dict = Depends(require_principal)):
    read_perms = principal.get("read_namespaces") or []
    write_perms = principal.get("write_namespaces") or []

    if "*" in read_perms or "*" in write_perms:
        all_ns = await list_namespaces()
    else:
        all_ns = None

    read = all_ns if "*" in read_perms else list(read_perms)
    write = all_ns if "*" in write_perms else list(write_perms)
    return NamespacesResponse(status="ok", read=read, write=write)
