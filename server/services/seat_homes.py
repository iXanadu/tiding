"""Project ownership of flat seat names."""

import asyncio
import json
import logging
import re
import time
from collections import defaultdict

from fastapi import HTTPException

from server.config import settings
from server.db import get_pool
from server.services import project_alias

logger = logging.getLogger(__name__)
_RETRY_BUSY_LOG_INTERVAL_S = 60
_monotonic = time.monotonic

LANE_PROVIDERS = {"claude", "grok", "codex", "cursor", "gpt"}
PROVIDER_TOKEN = re.compile(r"[a-z0-9]+")
_ORDINAL = re.compile(r"[0-9]+")
_mode = "off"
_alias_revision = 0
_transition_lock = asyncio.Lock()


def lane_provider(provider: str) -> str:
    """Undeclared sessions keep the historical Claude mailbox and seat sequence."""
    return "claude" if provider == "unknown" else provider


_KNOWN_PROJECTS_SQL = """
SELECT project FROM memories
WHERE namespace = $1 AND scope IN ('project-root', 'seat')
UNION SELECT project FROM seat_homes WHERE namespace = $1
UNION SELECT old_name FROM project_aliases
UNION SELECT new_name FROM project_aliases
"""


async def known_projects(conn) -> set[str]:
    rows = await conn.fetch(_KNOWN_PROJECTS_SQL, settings.primary_namespace)
    return {row["project"] for row in rows if row["project"]}


def spelled_project(seat: str, projects: set[str] | None = None) -> str | None:
    stem, _, suffix = seat.rpartition("-")
    if _ORDINAL.fullmatch(suffix) and suffix.lstrip("0") not in ("", "1"):
        stem, _, suffix = stem.rpartition("-")
        # Only numbered seats can carry a launcher role. Unknown stems
        # retain their full spelling so they cannot become first-grant roles.
        if projects and suffix in LANE_PROVIDERS:
            prefix = stem
            while prefix:
                if prefix in projects:
                    return prefix
                prefix = prefix.rpartition("-")[0]
    return stem if stem and suffix in LANE_PROVIDERS else None


async def stored_homes(conn, names) -> dict[str, str | None]:
    rows = await conn.fetch(
        """
        SELECT seat, project FROM seat_homes
        WHERE namespace = $1 AND seat = ANY($2::text[])
        """,
        settings.primary_namespace, list(names),
    )
    return {row["seat"]: row["project"] for row in rows}


def home_refusal(
    name: str, project: str, homes: dict[str, str | None], projects: set[str],
) -> str | None:
    if name in homes and homes[name] is None:
        return "seat_home_contested"
    home = homes.get(name) or spelled_project(name, projects)
    if home is not None and project_alias.canonical(home) != project_alias.canonical(project):
        return "seat_home_mismatch"
    return None


async def record_grant(conn, seat: str, project: str, projects: set[str] | None) -> None:
    from server.services.inbox_authz import PRINCIPAL_ADDRESSES_SQL

    if "@" in seat or seat.startswith("machine:"):
        return
    stem = spelled_project(seat)
    if stem:
        family = project_alias.family(project)
        if (not _ORDINAL.fullmatch(seat.rpartition("-")[2]) or stem in family
                or not any(stem.startswith(member + "-") for member in family)):
            return
        if projects is None:
            # Off mode has no claim snapshot. Check the longest prefix in
            # the insert so a permissive grant cannot pin a foreign name.
            await conn.execute(
                f"""
                INSERT INTO seat_homes (namespace, seat, project)
                SELECT $1, $2, $3
                WHERE NOT EXISTS (SELECT 1 FROM ({PRINCIPAL_ADDRESSES_SQL}) names WHERE address = $2)
                  AND (SELECT project FROM ({_KNOWN_PROJECTS_SQL}) known
                       WHERE starts_with($4, project || '-') OR project = $4
                       ORDER BY length(project) DESC LIMIT 1) = ANY($5::text[])
                ON CONFLICT DO NOTHING
                """,
                settings.primary_namespace, seat, project, stem, family,
            )
            return
        if spelled_project(seat, projects) not in family:
            return
    elif projects is None:
        return
    await conn.execute(
        f"""
        INSERT INTO seat_homes (namespace, seat, project)
        SELECT $1, $2, $3
        WHERE NOT EXISTS (SELECT 1 FROM ({PRINCIPAL_ADDRESSES_SQL}) names WHERE address = $2)
        ON CONFLICT DO NOTHING
        """,
        settings.primary_namespace, seat, project,
    )


def _snapshot(row) -> dict:
    return {"project": row["project"], "created_at": row["created_at"].isoformat(),
            "claimant": row["claimant"]}


async def _merge_family(conn, seat, canonical, rows, histories):
    survivor, *removed = rows
    history = histories.get(survivor["project"])
    blocked = any(row["mail_blocked"] for row in histories.values())
    namespace = settings.primary_namespace
    if removed:
        await conn.executemany(
            """
            INSERT INTO seat_merge_snapshots (namespace, seat, removed, survivor, history)
            VALUES ($1, $2, $3::jsonb, $4::jsonb, $5::jsonb)
            """,
            [
                (namespace, seat, json.dumps(_snapshot(row)), json.dumps(_snapshot(survivor)),
                 json.dumps(dict(histories[row["project"]])) if row["project"] in histories else None)
                for row in removed
            ],
        )
        await conn.execute("DELETE FROM memories WHERE id = ANY($1::bigint[])",
                           [row["id"] for row in removed])
    await conn.execute(
        """
        INSERT INTO seat_claimants (namespace, seat, project, claimant, host, mail_blocked)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (namespace, seat, project) DO UPDATE
        SET claimant = EXCLUDED.claimant, host = EXCLUDED.host, mail_blocked = EXCLUDED.mail_blocked,
            role_occupancy_id = CASE WHEN $7 THEN NULL ELSE seat_claimants.role_occupancy_id END
        """,
        namespace, seat, canonical, history["claimant"] if history else None,
        history["host"] if history else None, blocked, bool(removed or survivor["project"] != canonical),
    )
    await conn.execute(
        """
        DELETE FROM seat_claimants WHERE namespace = $1 AND seat = $2
          AND project = ANY($3::text[]) AND project <> $4
        """,
        namespace, seat, list(histories), canonical,
    )
    if survivor["project"] != canonical:
        await conn.execute("UPDATE memories SET project = $2 WHERE id = $1",
                           survivor["id"], canonical)


async def _prepare_name(conn, seat: str, *, try_lock=False) -> bool:
    from server.services.inbox_authz import lock_names, principal_addresses

    namespace = settings.primary_namespace
    async with conn.transaction():
        if not await lock_names(conn, "seat", [seat], try_lock=try_lock):
            return False
        records = await conn.fetch(
            """
            SELECT id, project, created_at, metadata->>'claimant_principal' AS claimant
            FROM memories WHERE namespace = $1 AND scope = 'seat' AND key = $2
              AND project IS NOT NULL
            ORDER BY created_at, id
            """,
            namespace, f"seat/{seat}",
        )
        histories = await conn.fetch(
            """
            SELECT project, claimant, host, mail_blocked FROM seat_claimants
            WHERE namespace = $1 AND seat = $2
            """,
            namespace, seat,
        )
        by_family = defaultdict(list)
        for row in records:
            by_family[project_alias.canonical(row["project"])].append(row)
        history_by_family = defaultdict(dict)
        for row in histories:
            history_by_family[project_alias.canonical(row["project"])][row["project"]] = row
        for canonical, rows in by_family.items():
            retained = history_by_family[canonical]
            if len(rows) > 1 or (set(retained) | {rows[0]["project"]}) - {canonical}:
                await _merge_family(conn, seat, canonical, rows, retained)
        if spelled_project(seat) or "@" in seat or seat.startswith("machine:"):
            return True
        if await principal_addresses(conn, [seat]):
            return True
        projects = set(by_family) | set(history_by_family)
        if projects:
            await conn.execute(
                """
                INSERT INTO seat_homes (namespace, seat, project) VALUES ($1, $2, $3)
                ON CONFLICT DO NOTHING
                """,
                namespace, seat, next(iter(projects)) if len(projects) == 1 else None,
            )
    return True


async def retry_skipped_seats(seats: list[tuple[str, float]]) -> None:
    """Retry skipped seats with try-lock only. Cancelled on lifespan shutdown."""
    pending = list(seats)
    last_busy_log = {seat: skipped_at for seat, skipped_at in pending}
    while pending:
        still = []
        pool = await get_pool()
        for seat, skipped_at in pending:
            async with pool.acquire() as conn:
                if not await _prepare_name(conn, seat, try_lock=True):
                    now = _monotonic()
                    if now - last_busy_log[seat] >= _RETRY_BUSY_LOG_INTERVAL_S:
                        logger.warning(
                            "startup seat-home retry still busy: %s (%ss)",
                            seat, int(now - skipped_at),
                        )
                        last_busy_log[seat] = now
                    still.append((seat, skipped_at))
                else:
                    logger.info(
                        "startup seat-home retry prepared: %s after %ss",
                        seat, int(_monotonic() - skipped_at),
                    )
        pending = still
        if pending:
            await asyncio.sleep(1)


async def prepare_mode(*, startup=False) -> list[tuple[str, float]]:
    global _mode, _alias_revision
    if settings.standby_mode:
        return []
    mode = settings.inbox_authz_mode
    if mode == "off":
        _mode = "off"
        return []
    if not startup and mode == _mode and _alias_revision == project_alias.revision():
        return []
    async with _transition_lock:
        mode = settings.inbox_authz_mode
        if mode == "off":
            _mode = "off"
            return []
        if not startup and mode == _mode and _alias_revision == project_alias.revision():
            return []
        await project_alias.refresh(force=True)
        revision = project_alias.revision()
        pool = await get_pool()
        async with pool.acquire() as conn:
            names = await conn.fetch(
                """
                SELECT substr(key, 6) AS seat FROM memories
                WHERE namespace = $1 AND scope = 'seat' AND project IS NOT NULL
                UNION
                SELECT seat FROM seat_claimants WHERE namespace = $1
                ORDER BY seat
                """,
                settings.primary_namespace,
            )
            skipped = []
            for row in names:
                if startup:
                    if not await _prepare_name(conn, row["seat"], try_lock=True):
                        skipped_at = _monotonic()
                        logger.warning(
                            "startup seat-home skip (busy advisory lock): %s",
                            row["seat"],
                        )
                        skipped.append((row["seat"], skipped_at))
                else:
                    await _prepare_name(conn, row["seat"])
        _mode, _alias_revision = mode, revision
        return skipped


class SeatHomeTransitionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            await prepare_mode()
        await self.app(scope, receive, send)


async def report() -> dict:
    if settings.inbox_authz_mode == "off":
        return {}
    from server.services.inbox_authz import principal_addresses

    pool = await get_pool()
    async with pool.acquire() as conn:
        homes = await conn.fetch(
            "SELECT seat, project FROM seat_homes WHERE namespace = $1 ORDER BY seat",
            settings.primary_namespace,
        )
        snapshots = await conn.fetch(
            """
            SELECT seat, removed, survivor, history FROM seat_merge_snapshots
            WHERE namespace = $1 ORDER BY id
            """,
            settings.primary_namespace,
        )
        registrations = await conn.fetch(
            """
            SELECT substr(key, 6) AS seat, project FROM memories
            WHERE namespace = $1 AND scope = 'seat' AND project IS NOT NULL
            ORDER BY key, project
            """,
            settings.primary_namespace,
        )
        reserved = await principal_addresses(conn, [row["seat"] for row in registrations])
        projects = await known_projects(conn)
    stored = {row["seat"]: row["project"] for row in homes}
    return {
        "home_refused_seats": [
            {**dict(row), "reason": reason}
            for row in registrations if row["seat"] not in reserved
            if (reason := home_refusal(row["seat"], row["project"], stored, projects))
        ],
        "seat_homes": [dict(row) for row in homes if not spelled_project(row["seat"])],
        "pinned_role_homes": [dict(row) for row in homes if spelled_project(row["seat"])],
        "contested_seats": [row["seat"] for row in homes if row["project"] is None],
        "seat_merge_snapshots": [
            {"seat": row["seat"], **{key: json.loads(row[key]) if row[key] else None
                                     for key in ("removed", "survivor", "history")}}
            for row in snapshots
        ],
    }


async def change_home(seat: str, project: str | None, actor: dict) -> None:
    from server.services.audit_service import write_audit
    from server.services.inbox_authz import lock_names, principal_addresses

    if settings.inbox_authz_mode == "off":
        raise HTTPException(409, detail={"code": "seat_homes_disabled"})
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        from server.services.principal_service import lock_address_spelling
        await lock_names(conn, "seat", [seat])
        await lock_address_spelling(conn, seat)
        if project:
            await lock_address_spelling(conn, project)
        if "@" in seat or seat.startswith("machine:") or await principal_addresses(conn, [seat]):
            raise HTTPException(409, detail={"code": "seat_home_not_mutable"})
        namespace = settings.primary_namespace
        stem = spelled_project(seat)
        homes = await stored_homes(conn, [seat]) if stem or project is None else {}
        if stem:
            if seat not in homes:
                raise HTTPException(409, detail={"code": "seat_home_not_mutable"})
            if project is not None:
                family = project_alias.family(project)
                if not any(stem == name or stem.startswith(name + "-") for name in family):
                    raise HTTPException(409, detail={"code": "seat_home_invalid_prefix"})
        if project is None:
            if seat in homes and homes[seat] is None:
                raise HTTPException(409, detail={"code": "seat_home_contested"})
            await conn.execute("DELETE FROM seat_homes WHERE namespace = $1 AND seat = $2",
                               namespace, seat)
        else:
            project = project_alias.canonical(project)
            await conn.execute(
                """
                INSERT INTO seat_homes (namespace, seat, project) VALUES ($1, $2, $3)
                ON CONFLICT (namespace, seat) DO UPDATE SET project = EXCLUDED.project
                """,
                namespace, seat, project,
            )
        await write_audit(conn, "seat_home_changed", actor, {"seat": seat, "project": project}, None)
