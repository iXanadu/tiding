import pytest

from server.services.spelling import audit_snapshot
from server.services.spelling_cutover import (
    CutoverBlocked,
    cutover_reviews,
    require_cutover_dispositions,
)
from tests.spelling_fixture import install_fixture
from tests.test_spelling import audit_fixture_conn  # noqa: F401


async def test_cutover_stops_on_unresolved_inventory(audit_fixture_conn):
    conn = audit_fixture_conn
    await install_fixture(conn)
    async with conn.transaction():
        report = await audit_snapshot(conn)
        reviews = cutover_reviews(report)
        with pytest.raises(CutoverBlocked) as refused:
            await require_cutover_dispositions(
                conn, {family.key: family.review_digest for family in reviews},
            )
        families = {family.key: family for family in refused.value.unresolved}
        assert "multiple-owners" in families["k"].blockers
        assert "normalized-duplicate" in families["alice"].blockers
        assert "unresolved-holder" in families["ghostpair"].blockers
        assert "malformed-spelling" in families["invalid:'\u212a'"].blockers
        assert "nullblocked" not in families


async def test_cutover_requires_exact_current_dispositions(audit_fixture_conn):
    conn = audit_fixture_conn
    await conn.execute("""
        INSERT INTO principals (name, type) VALUES ('admin', 'human'), ('external', 'human');
        INSERT INTO principal_aliases (principal_id, alias, source)
        SELECT id, 'admin@example.com', 'external' FROM principals WHERE name = 'external';
    """)
    async with conn.transaction():
        with pytest.raises(CutoverBlocked) as refused:
            await require_cutover_dispositions(conn, {})
        assert refused.value.unresolved == []
        assert refused.value.unapproved == ["admin@example.com"]
        report = await audit_snapshot(conn)
        reviews = cutover_reviews(report)
        approved = {family.key: family.review_digest for family in reviews}
        await require_cutover_dispositions(conn, approved)

        await conn.execute("UPDATE principals SET active = false WHERE name = 'external'")
        with pytest.raises(CutoverBlocked) as stale:
            await require_cutover_dispositions(conn, approved)
        assert stale.value.unapproved == ["admin@example.com"]
