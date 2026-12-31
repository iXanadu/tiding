"""Principal CRUD and delegated key management."""

import json
import logging
from typing import Annotated

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError

from server.auth import owner_relay_names
from server.config import settings
from server.dependencies import admin_or_open, get_current_principal, require_admin
from server.models import (
    PRINCIPAL_KEY_NAME_PATTERN,
    AliasCreate,
    AliasResponse,
    PrincipalCreate,
    PrincipalCreateResponse,
    PrincipalKeyCreate,
    PrincipalKeyListResponse,
    PrincipalKeyResponse,
    PrincipalKeyTokenResponse,
    PrincipalListResponse,
    PrincipalPersonUpdate,
    PrincipalResponse,
    PrincipalUpdate,
    SmokePrincipalCreate,
    TokenResponse,
)
from server.services import principal_service as ps
from server.services import principal_rename
from server.services.audit_service import audit
from server.write_validation import TokenCheckedRoute

logger = logging.getLogger(__name__)


class PrincipalRoute(TokenCheckedRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_principal_request(request):
            try:
                return await handle(request)
            except RequestValidationError as exc:
                raise HTTPException(
                    status_code=422, detail=[
                        {"msg": error["msg"], "type": error["type"]} for error in exc.errors()
                    ],
                ) from None
            except (ps.KeyConflictError, ps.TokenConflictError, ps.SmokeConflictError) as exc:
                raise HTTPException(status_code=409, detail=str(exc) or "Principal already exists.") from None
            except ps.KeyTargetForbidden:
                raise HTTPException(status_code=403, detail="Admin access required.") from None
            except ps.OwnerRequired:
                raise HTTPException(status_code=403, detail=OWNER_REQUIRED) from None
            except ps.SmokeFrozenError:
                raise HTTPException(status_code=403, detail="Smoke principals cannot be mutated.") from None
            except ps.KeyNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from None

        return handle_principal_request


def _unique_json_object(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"Duplicate JSON field: {key}")
        seen[key] = value
    return seen


_SMOKE_CREATE_FIELDS = frozenset({
    "name", "type", "read_namespaces", "write_namespaces",
    "is_admin", "is_key_admin", "assign_roles",
})


def _smoke_holder_or_raise(request: Request) -> dict:
    if not settings.require_auth:
        raise HTTPException(status_code=403, detail="Smoke provisioning requires enforced authentication.")
    principal = get_current_principal(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="Authentication required.")
    if (
        getattr(request.state, "auth_source", None) != "principal"
        or principal.get("key_kind") != "machine"
        or getattr(request.state, "principal_credential", None) is None
        or request.state.principal_credential.kind != "machine"
    ):
        raise HTTPException(status_code=403, detail="Smoke provisioning requires a machine credential.")
    if not principal.get("provision_smoke"):
        raise HTTPException(status_code=403, detail="Smoke provisioning is not granted.")
    return principal


class SmokeRoute(PrincipalRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handle_smoke_request(request):
            _smoke_holder_or_raise(request)
            if request.query_params:
                raise HTTPException(status_code=422, detail="Query parameters are not allowed.")
            raw = await request.body()
            if request.method == "DELETE" and raw.strip():
                raise HTTPException(status_code=422, detail="Request body is not allowed.")
            if request.method == "POST":
                try:
                    payload = json.loads(raw, object_pairs_hook=_unique_json_object)
                except json.JSONDecodeError:
                    raise HTTPException(status_code=422, detail="Malformed JSON.") from None
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from None
                if not isinstance(payload, dict):
                    raise HTTPException(status_code=422, detail="JSON object required.")
                extra = sorted(set(payload) - _SMOKE_CREATE_FIELDS)
                if extra:
                    raise HTTPException(status_code=422, detail=f"Unknown fields: {extra}")
                for field in ("is_admin", "is_key_admin", "assign_roles"):
                    if field in payload and payload[field] is not False:
                        raise HTTPException(
                            status_code=422, detail=f"{field} must be false",
                        )
            return await handle(request)

        return handle_smoke_request


router = APIRouter(prefix="/admin/principals", tags=["principals"], route_class=PrincipalRoute)
smoke_router = APIRouter(route_class=SmokeRoute)
KeyPath = Annotated[str, Path(pattern=PRINCIPAL_KEY_NAME_PATTERN)]
OWNER_REQUIRED = "This operation requires the configured owner."


def _protected_principals():
    owner = (settings.owner_principal_name or "").strip().lower()
    return owner, {owner} | owner_relay_names() if owner else set()


def _require_owner_for_protected_principal(name, caller):
    owner, protected = _protected_principals()
    caller_name = ((caller or {}).get("name") or "").strip().lower()
    if name.strip().lower() in protected and caller_name != owner:
        raise HTTPException(status_code=403, detail=OWNER_REQUIRED)


async def require_owner_for_protected_name(name, caller, *, conn=None):
    owner, protected = _protected_principals()
    if not protected or ((caller or {}).get("name") or "").strip().lower() == owner:
        return
    _require_owner_for_protected_principal(name, caller)
    aliases = await ps.protected_alias_targets(name.strip().lower(), protected, conn=conn)
    if aliases:
        _require_owner_for_protected_principal(next(iter(aliases)), caller)


async def _mutation_target(name, caller):
    _, protected = _protected_principals()
    canonical = name.strip().lower()
    if canonical in protected:
        _require_owner_for_protected_principal(canonical, caller)
        return canonical

    aliases = await ps.protected_alias_targets(canonical, protected)
    if not aliases or await ps.get_principal(name) is not None:
        return name
    target = next(iter(aliases))
    _require_owner_for_protected_principal(target, caller)
    if len(aliases) > 1:
        raise HTTPException(status_code=409, detail="Principal alias is ambiguous.")
    return target


async def _key_target(name):
    principal = await ps.get_principal(name)
    if principal is None:
        raise HTTPException(status_code=404, detail="Principal not found.")
    return principal


async def require_smoke_holder(request: Request) -> dict:
    return _smoke_holder_or_raise(request)


@smoke_router.post("/smoke", response_model=PrincipalCreateResponse, status_code=201)
async def create_smoke_principal(
    req: SmokePrincipalCreate,
    request: Request,
    response: Response,
    caller=Depends(require_smoke_holder),
):
    await require_owner_for_protected_name(req.name, caller)
    try:
        principal, raw_token = await ps.create_smoke_principal(
            req, caller, request.state.principal_credential,
        )
    except ps.AliasConflictError:
        raise HTTPException(status_code=409, detail={"code": "principal_alias_conflict"}) from None
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=409, detail="Principal already exists.") from None
    response.headers["Cache-Control"] = "no-store"
    return PrincipalCreateResponse(
        status="ok",
        principal=PrincipalResponse(**principal),
        raw_token=raw_token,
    )


@smoke_router.delete("/smoke/{name}")
async def retire_smoke_principal(
    name: str,
    request: Request,
    caller=Depends(require_smoke_holder),
):
    if not ps.SMOKE_NAME_RE.fullmatch(name):
        raise HTTPException(status_code=422, detail="Invalid smoke principal name.")
    result = await ps.retire_smoke_principal(name, caller, request.state.principal_credential)
    if result is None:
        raise HTTPException(status_code=404, detail="Principal not found.")
    return {"status": "ok", "name": name, "active": False}


router.include_router(smoke_router)


@router.post("", response_model=PrincipalCreateResponse)
async def create_principal(
    req: PrincipalCreate,
    response: Response,
    _caller=Depends(admin_or_open),
):
    await require_owner_for_protected_name(req.name, _caller)
    logger.info("CREATE principal name=%s type=%s", req.name, req.type)
    try:
        principal, raw_token = await ps.create_principal(
            name=req.name,
            type=req.type,
            is_admin=req.is_admin,
            password=req.password,
            token=req.token,
            actor=_caller,
            read_namespaces=req.read_namespaces,
            write_namespaces=req.write_namespaces,
        )
    except ps.AliasConflictError:
        raise HTTPException(status_code=409, detail={"code": "principal_alias_conflict"}) from None
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=409, detail="Principal already exists.") from None
    response.headers["Cache-Control"] = "no-store"
    return PrincipalCreateResponse(
        status="ok",
        principal=PrincipalResponse(**principal),
        raw_token=raw_token,
    )


@router.get("", response_model=PrincipalListResponse)
async def list_principals(
    type: str | None = Query(None),
    active_only: bool = Query(True),
    _caller=Depends(admin_or_open),
):
    principals = await ps.list_principals(type=type, active_only=active_only)
    return PrincipalListResponse(
        status="ok",
        principals=[PrincipalResponse(**p) for p in principals],
    )


@router.get("/{name}", response_model=PrincipalResponse)
async def get_principal(
    name: str,
    _caller=Depends(admin_or_open),
):
    principal = await ps.get_principal(name)
    if not principal:
        raise HTTPException(status_code=404, detail=f"Principal '{name}' not found.")
    return PrincipalResponse(**principal)


@router.patch("/{name}", response_model=PrincipalResponse)
async def update_principal(
    name: str,
    req: PrincipalUpdate,
    _caller=Depends(admin_or_open),
):
    if req.assign_roles is not None and not (_caller and _caller.get("is_admin")):
        raise HTTPException(403, detail={"code": "role_permission_admin_required"})
    name = await _mutation_target(name, _caller)
    updated = await ps.update_principal(
        name=name,
        is_admin=req.is_admin,
        is_key_admin=req.is_key_admin,
        assign_roles=req.assign_roles,
        password=req.password,
        read_namespaces=req.read_namespaces,
        write_namespaces=req.write_namespaces,
        active=req.active,
        provision_smoke=req.provision_smoke,
        actor=_caller,
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"Principal '{name}' not found.")
    # AUDIT-2. Record WHICH fields moved, never their values — an audit row
    # that leaks a token is worse than no audit row.
    await audit(
        action="principal.update",
        principal=_caller,
        detail={
            "target": name,
            "fields": sorted(
                f for f, v in (
                    ("is_admin", req.is_admin), ("is_key_admin", req.is_key_admin),
                    ("password", req.password),
                    ("read_namespaces", req.read_namespaces),
                    ("write_namespaces", req.write_namespaces), ("active", req.active),
                    ("provision_smoke", req.provision_smoke),
                ) if v is not None
            ),
        },
        target_principal_id=updated.get("id"),
    )
    return PrincipalResponse(**updated)


@router.put("/{name}/person", response_model=PrincipalResponse, dependencies=[Depends(admin_or_open)])
async def set_principal_person(name: str, req: PrincipalPersonUpdate, caller=Depends(require_admin)):
    name = await _mutation_target(name.strip().lower(), caller)
    try:
        updated = await ps.set_person(name, req.person, caller)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if updated is None:
        raise HTTPException(404, f"Principal '{name}' not found.")
    return PrincipalResponse(**updated)


@router.delete("/{name}")
async def deactivate_principal(
    name: str,
    _caller=Depends(admin_or_open),
):
    name = await _mutation_target(name, _caller)
    result = await ps.deactivate_principal(name, _caller)
    if not result:
        raise HTTPException(status_code=404, detail=f"Principal '{name}' not found or already inactive.")
    await audit(
        action="principal.deactivate",
        principal=_caller,
        detail={"target": name},
    )
    return {"status": "ok", "name": name, "active": False}


@router.post("/{name}/rename")
async def rename_principal(name: str, caller=Depends(require_admin)):
    raise HTTPException(status_code=409, detail={"code": principal_rename.RENAME_UNAVAILABLE})


async def _key_admin_or_open(request: Request, name: str):
    caller = get_current_principal(request)
    if (not settings.require_auth or not caller or caller.get("is_admin")
            or not caller.get("is_key_admin") or caller.get("key_kind") == "session"):
        return admin_or_open(request)
    await require_owner_for_protected_name(name, None)
    return caller


@router.post("/{name}/token", response_model=TokenResponse)
async def regenerate_token(
    name: str,
    response: Response,
    _caller=Depends(_key_admin_or_open),
):
    name = await _mutation_target(name, _caller)
    _, raw = await ps.rotate_key(await _key_target(name), "default", _caller)
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(status="ok", principal_name=name, raw_token=raw)


@router.get("/{name}/keys", response_model=PrincipalKeyListResponse)
async def list_keys(name: str, caller=Depends(_key_admin_or_open)):
    keys = await ps.list_keys(await _key_target(name), caller)
    return PrincipalKeyListResponse(status="ok", keys=keys)


@router.post("/{name}/keys", response_model=PrincipalKeyTokenResponse)
async def issue_key(name: str, req: PrincipalKeyCreate, response: Response,
                    caller=Depends(_key_admin_or_open)):
    name = await _mutation_target(name, caller)
    if req.name == "default":
        raise HTTPException(status_code=422, detail="The default key name is reserved.")
    key, raw = await ps.issue_key(await _key_target(name), req.name, caller)
    response.headers["Cache-Control"] = "no-store"
    return PrincipalKeyTokenResponse(status="ok", principal_name=name, key=key, raw_token=raw)


@router.post("/{name}/keys/{key_name}/rotate", response_model=PrincipalKeyTokenResponse)
async def rotate_key(name: str, key_name: KeyPath, response: Response,
                     caller=Depends(_key_admin_or_open)):
    name = await _mutation_target(name, caller)
    if key_name == "default":
        raise HTTPException(status_code=422, detail="Rotate the default key via /token.")
    key, raw = await ps.rotate_key(await _key_target(name), key_name, caller)
    response.headers["Cache-Control"] = "no-store"
    return PrincipalKeyTokenResponse(status="ok", principal_name=name, key=key, raw_token=raw)


@router.delete("/{name}/keys/{key_name}", response_model=PrincipalKeyResponse)
async def revoke_key(name: str, key_name: KeyPath, caller=Depends(_key_admin_or_open)):
    name = await _mutation_target(name, caller)
    key = await ps.revoke_key(await _key_target(name), key_name, caller)
    return PrincipalKeyResponse(**key)


@router.post("/{name}/aliases", response_model=AliasResponse)
async def add_alias(
    name: str,
    req: AliasCreate,
    _caller=Depends(admin_or_open),
):
    target = await _mutation_target(name, _caller)
    _require_owner_for_protected_principal(req.alias.lower(), _caller)
    owner, protected = _protected_principals()
    is_owner = (_caller or {}).get("name") == owner
    try:
        alias = await ps.add_alias(
            target, req.alias, req.source,
            reserved_principals=() if is_owner else protected,
            allow_reassignment=False,
            protected_alias_overrides=protected if is_owner else (),
        )
    except ps.ProtectedAliasError:
        raise HTTPException(status_code=403, detail=OWNER_REQUIRED) from None
    except ps.AliasConflictError:
        raise HTTPException(status_code=409, detail={"code": "principal_alias_conflict"}) from None
    if not alias:
        raise HTTPException(status_code=404, detail=f"Principal '{name}' not found.")
    return AliasResponse(**alias)


@router.get("/{name}/aliases")
async def list_aliases(
    name: str,
    _caller=Depends(admin_or_open),
):
    principal = await ps.get_principal(name)
    if not principal:
        raise HTTPException(status_code=404, detail=f"Principal '{name}' not found.")
    aliases = await ps.list_aliases(name)
    return {"status": "ok", "aliases": [AliasResponse(**a) for a in aliases]}


@router.delete("/{name}/aliases")
async def remove_alias(
    name: str,
    req: AliasCreate,
    _caller=Depends(admin_or_open),
):
    name = await _mutation_target(name, _caller)
    removed = await ps.remove_alias(req.alias, req.source, principal_name=name)
    if not removed:
        raise HTTPException(status_code=404, detail=f"Alias not found.")
    return {"status": "ok", "alias": req.alias, "source": req.source}
