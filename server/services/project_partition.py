"""Resolve project memory partitions from the authenticated principal."""

import json
from dataclasses import dataclass
from enum import Enum

from fastapi import HTTPException
from pydantic import BaseModel

from server.config import settings
from server.db import get_pool

WORKING_SCOPE = "working"


class KeyFamily(Enum):
    WIP = "wip/"
    STARTUP = "startup/"
    HANDOFF = "handoff/"
    KNOWLEDGE = None


WORKING_FAMILIES = tuple(family for family in KeyFamily if family.value is not None)

# Phase 1 routes only wip/ to the writer. Startup and handoff are classified
# as working state for inventory and cutover, and use person routing today.
LEGACY_WRITER_FAMILY = KeyFamily.WIP


def classify_project_key(key: str | None) -> KeyFamily:
    normalized = (key or "").lower()
    return next(
        (family for family in WORKING_FAMILIES if normalized.startswith(family.value)),
        KeyFamily.KNOWLEDGE,
    )


def working_key_predicate(
    key_column: str = "key", *, families: tuple[KeyFamily, ...] = WORKING_FAMILIES,
    normalize: bool = True,
) -> str:
    """Build SQL for a trusted column expression and the classifier's prefixes."""
    # C case folding covers the ASCII prefixes independent of database locale.
    key = f'lower({key_column} COLLATE "C")' if normalize else key_column
    checks = " OR ".join(f"starts_with({key}, '{family.value}')" for family in families)
    return f"COALESCE(({checks}), FALSE)"


def reject_working_scope(scope: str | None) -> None:
    if (scope or "").lower() == WORKING_SCOPE:
        raise HTTPException(400, f"Scope '{WORKING_SCOPE}' is reserved for internal use.")


# Use the same person expression in the authenticated resolver and reports.
EFFECTIVE_PERSON_SQL = "COALESCE(person, name)"


def person_partitions_sql(person_expr: str) -> str:
    """Writer names for an effective person, including retired principals."""
    return f"SELECT name FROM principals WHERE {EFFECTIVE_PERSON_SQL} = {person_expr}"


LIVE_PROJECT_ROW = """(expires_at IS NULL OR expires_at > NOW())
    AND COALESCE(metadata->>'status', '') NOT IN ('superseded', 'deletion_requested')"""


def newest_project_row(preferred: str) -> str:
    """Sort live candidates by last write, then by partition."""
    return f"COALESCE(written_at, created_at) DESC, user_id = {preferred}::text DESC, user_id"


@dataclass(frozen=True)
class ProjectPartition:
    writer: str
    person: str
    readers: list[str]
    family: KeyFamily

    @property
    def writer_only(self) -> bool:
        return self.family is LEGACY_WRITER_FAMILY

    @property
    def destination(self) -> str:
        return self.writer if self.writer_only else self.person

    @property
    def write_partitions(self) -> list[str]:
        if self.writer_only or self.person == self.writer:
            return [self.destination]
        return [self.person, self.writer]

    def predicate(self, readers_param: str, writer_param: str) -> str:
        """Apply phase 1 routing over stored keys, which CRUD already normalizes."""
        # Keep the existing routing even for non-normalized keys inserted by
        # maintenance tools. Exact lookups already normalize before matching.
        writer_key = working_key_predicate(families=(LEGACY_WRITER_FAMILY,), normalize=False)
        return f"""CASE WHEN {writer_key}
                        THEN user_id = {writer_param}::text
                        ELSE user_id = ANY({readers_param}::text[])
                   END"""


async def project_partition(principal: dict | None, scope: str,
                            key: str | None = None) -> ProjectPartition | None:
    """Resolve the current principal and its legacy partitions in one snapshot."""
    if scope.lower() != "project" or settings.project_partition == "principal":
        return None
    if principal is None:
        raise HTTPException(401, "Project memory requires an authenticated principal.")
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            f"""
            WITH subject AS (
                SELECT name, {EFFECTIVE_PERSON_SQL} AS effective_person
                FROM principals WHERE id = $1 AND active
            )
            SELECT subject.*,
                   ARRAY({person_partitions_sql("subject.effective_person")}
                         AND name <> subject.effective_person) AS legacy
            FROM subject
            """,
            principal["id"],
        )
    if row is None:
        raise HTTPException(401, "Project memory requires an active principal.")
    person = row["effective_person"]
    return ProjectPartition(row["name"], person, [person, *row["legacy"]],
                            classify_project_key(key))


def implicit_project_mutation(
    partition: ProjectPartition | None, request: BaseModel, target_field: str,
) -> bool:
    """Classify omitted, self-named and person-named targets uniformly."""
    if partition is None:
        return False
    if target_field not in request.model_fields_set:
        return True
    target = getattr(request, target_field)
    return target is not None and target.lower() in (partition.writer, partition.person)


async def lock_project_write(conn, namespace: str, key: str, project: str | None,
                             user_id: str) -> None:
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        json.dumps([namespace, key, project, user_id]),
    )


async def project_mutation_targets(conn, partition: ProjectPartition, namespace: str,
                                   key: str, project: str | None) -> list[str]:
    """Select and lock the live copies the caller can target implicitly."""
    await lock_project_write(conn, namespace, key, project, partition.destination)
    rows = await conn.fetch(
        f"""
        SELECT user_id FROM memories
        WHERE namespace = $1 AND key = $2 AND scope = 'project'
          AND project IS NOT DISTINCT FROM $3
          AND user_id = ANY($4::text[])
          AND {LIVE_PROJECT_ROW}
        ORDER BY {newest_project_row("$5")}
        FOR UPDATE
        """,
        namespace, key, project, partition.write_partitions, partition.destination,
    )
    return [row["user_id"] for row in rows]
