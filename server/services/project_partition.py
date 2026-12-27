"""Resolve project memory partitions from the authenticated principal."""

import json
from dataclasses import dataclass

from fastapi import HTTPException
from pydantic import BaseModel

from server.config import settings
from server.db import get_pool

_WIP_PREFIX = "wip/"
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
    key: str | None

    @property
    def is_wip(self) -> bool:
        return self.key is not None and self.key.startswith(_WIP_PREFIX)

    @property
    def destination(self) -> str:
        return self.writer if self.is_wip else self.person

    @property
    def write_partitions(self) -> list[str]:
        if self.is_wip or self.person == self.writer:
            return [self.destination]
        return [self.person, self.writer]

    def predicate(self, readers_param: str, writer_param: str) -> str:
        """Apply the same WIP rule to exact and multi-key queries."""
        return f"""CASE WHEN starts_with(key, '{_WIP_PREFIX}')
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
            """
            WITH subject AS (
                SELECT name, COALESCE(person, name) AS effective_person
                FROM principals WHERE id = $1 AND active
            )
            SELECT subject.*,
                   ARRAY(SELECT name FROM principals
                         WHERE COALESCE(person, name) = subject.effective_person
                           AND name <> subject.effective_person) AS legacy
            FROM subject
            """,
            principal["id"],
        )
    if row is None:
        raise HTTPException(401, "Project memory requires an active principal.")
    person = row["effective_person"]
    return ProjectPartition(row["name"], person, [person, *row["legacy"]],
                            key.lower() if key else None)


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
