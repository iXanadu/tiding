"""Resolve project memory partitions from the authenticated principal."""

from dataclasses import dataclass

from fastapi import HTTPException

from server.config import settings
from server.db import get_pool

_WIP_PREFIX = "wip/"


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


async def project_mutation_target(partition: ProjectPartition, namespace: str,
                                  project: str | None) -> str:
    """Resolve a single-row lifecycle operation within the caller's partition."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        target = await conn.fetchval(
            f"""
            SELECT user_id FROM memories
            WHERE namespace = $1 AND key = $2 AND scope = 'project'
              AND project IS NOT DISTINCT FROM $3
              AND {partition.predicate("$4", "$5")}
              AND (expires_at IS NULL OR expires_at > NOW())
            ORDER BY created_at DESC, user_id = $6 DESC, user_id
            LIMIT 1
            """,
            namespace.lower(), partition.key, project.lower() if project else project,
            partition.readers, partition.writer, partition.destination,
        )
    return target or partition.destination
