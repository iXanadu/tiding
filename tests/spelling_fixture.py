"""Prod-shaped synthetic spelling inventory from the accepted design.

Contested `k` family (K, k, qualified variants), same-source ASCII variants,
Kelvin / fullwidth K / long s (including Kelvin in a host suffix), tabs and
Unicode whitespace, a hostless live/durable pair, a NULL-only blocked marker,
mixed and unresolved holders. Values are empty; spellings only.
"""

from __future__ import annotations

from uuid import UUID

from server.services.spelling import WHITESPACE

KELVIN = "\u212a"
FULLWIDTH_K = "\uff2b"
LONG_S = "\u017f"

ID_K = UUID("00000000-0000-4000-8000-000000000001")
ID_K_UPPER = UUID("00000000-0000-4000-8000-000000000002")
ID_HOSTLESS = UUID("00000000-0000-4000-8000-000000000003")
ID_KELVIN = UUID("00000000-0000-4000-8000-000000000004")
ID_PLUS = UUID("00000000-0000-4000-8000-000000000005")
ID_EMPTY = UUID("00000000-0000-4000-8000-000000000006")

NS = "fleet"
PROJECT = "spelling-fixture"
USER = "fixture"
USER_TWIN = "fixture-2"
SENTINEL = "SPELLING-FIXTURE-SENTINEL-VALUE"

# Expected audit counts for a database that holds only this fixture.
HOSTED_BLOCKED_SEAT = "hosted-blocked"
HOSTED_BLOCKED_HOST = "box.example.com"

MALFORMED_SEAT_KEY = "not-a-seat-key"
NEWLINE_ALIAS = "k\nedge"
NEL_ALIAS = "k\u0085edge"
LINE_SEP_ALIAS = "k\u2028edge"
PARA_SEP_ALIAS = "k\u2029edge"
DEL_ALIAS = "k\x7fedge"
PLUS_CANONICAL = "plus+tag"
EMPTY_CANONICAL = ""
EMPTY_ALIAS = ""
PUNCT_ROLE = "-punct-role"
LONG_ROLE = "a" * 129
CASE_SEAT = "casechair"
GHOST_PAIR_SEAT = "ghostpair"
NULL_CONTROL_SEAT = "nullcontrol"
NULL_BLOCKED_SEAT = "nullblocked"
TWIN_SEAT = "twinseat"
PADDED_ROLE = " Role-Name "

EXPECTED_COUNTS = {
    "out_of_grammar": 11,
    "null_holder_families": 3,
    "unresolved_holder_families": 7,
    "mixed_holder_families": 1,
    "multi_owner_families": 1,
    "normalized_duplicate_rows": 7,
    "malformed_seat_rows": 1,
    "source_policy_rows": 12,
    "ambiguous_live_seat_rows": 2,
}


def parity_cases() -> list[tuple[object, str | None, str | None]]:
    """(input, normalized full spelling, family key)."""
    cases: list[tuple[object, str | None, str | None]] = [
        (None, None, None),
        ("", None, None),
        ("   ", None, None),
        ("k", "k", "k"),
        ("K", "k", "k"),
        ("K@BOX", "k@box", "k"),
        ("\tK@BOX.Example.COM\xa0", "k@box.example.com", "k@box.example.com"),
        ("k@host.example.com", "k@host.example.com", "k@host.example.com"),
        ("K@HOST.EXAMPLE.COM", "k@host.example.com", "k@host.example.com"),
        ("Chair@Host.Example.COM", "chair@host.example.com", "chair@host.example.com"),
        ("Chair@Host", "chair@host", "chair"),
        ("Chair.Team@Host", "chair.team@host", "chair.team"),
        ("engram-claude-2", "engram-claude-2", "engram-claude-2"),
        ("name_1.2+tag:x-y", "name_1.2+tag:x-y", "name_1.2+tag:x-y"),
        ("chair@", None, None),
        ("@host", None, None),
        ("a@b@c", None, None),
        ("chair@@host.example.com", None, None),
        (KELVIN, None, None),
        (f"{KELVIN}@host.example.com", None, None),
        (f"chair@host{KELVIN}.example.com", None, None),
        (FULLWIDTH_K, None, None),
        (LONG_S, None, None),
        ("\u200bchair", None, None),
        ("chair\u200b", None, None),
        ("\ufeffchair", None, None),
        (b"K", "k", "k"),
        (b"\xff", None, None),
        ("chair @host.example.com", None, None),
        ("chair@ host.example.com", None, None),
        ("k\t@host.example.com", None, None),
    ]
    for char in WHITESPACE:
        cases.append((f"{char}chair{char}", "chair", "chair"))
        cases.append((f"chair{char}@host.example.com", None, None))
        cases.append((f"chair@{char}host.example.com", None, None))
    return cases


async def install_fixture(conn) -> None:
    ids = [ID_K, ID_K_UPPER, ID_HOSTLESS, ID_KELVIN, ID_PLUS, ID_EMPTY]
    await conn.execute("DELETE FROM seat_claimants WHERE project = $1", PROJECT)
    await conn.execute("DELETE FROM memories WHERE project = $1", PROJECT)
    await conn.execute(
        "DELETE FROM address_roles WHERE role = ANY($1::text[])",
        ["fixture-role", PUNCT_ROLE, LONG_ROLE, PADDED_ROLE],
    )
    await conn.execute(
        "DELETE FROM principal_aliases WHERE principal_id = ANY($1::uuid[])", ids
    )
    await conn.execute("DELETE FROM principals WHERE id = ANY($1::uuid[])", ids)
    await conn.execute(
        """
        INSERT INTO principals (id, name, type, active)
        VALUES
            ($1, 'k', 'agent', true),
            ($2, 'K', 'agent', true),
            ($3, 'hostless', 'agent', true),
            ($4, $5, 'agent', true),
            ($6, $7, 'agent', true),
            ($8, $9, 'agent', true)
        """,
        ID_K,
        ID_K_UPPER,
        ID_HOSTLESS,
        ID_KELVIN,
        KELVIN,
        ID_PLUS,
        PLUS_CANONICAL,
        ID_EMPTY,
        EMPTY_CANONICAL,
    )
    await conn.execute(
        """
        INSERT INTO principal_aliases (principal_id, alias, source)
        VALUES
            ($1, 'k@box', 'bridge'),
            ($1, 'k@host.example.com', 'bridge'),
            ($2, 'K@other.example.com', 'bridge'),
            ($1, 'Alice', 'signal'),
            ($1, 'alice', 'signal'),
            ($1, $3, 'whitespace'),
            ($2, $4, 'nbsp'),
            ($1, $5, 'legacy'),
            ($1, $6, 'legacy'),
            ($1, $7, 'legacy'),
            ($1, $8, 'newline'),
            ($1, $9, 'nel'),
            ($1, $10, 'line-sep'),
            ($1, $11, 'para-sep'),
            ($1, $12, 'empty'),
            ($1, $13, 'del')
        """,
        ID_K,
        ID_K_UPPER,
        " \tk\t ",
        "\u00a0K\u00a0",
        FULLWIDTH_K,
        LONG_S,
        f"ok@host{KELVIN}.example",
        NEWLINE_ALIAS,
        NEL_ALIAS,
        LINE_SEP_ALIAS,
        PARA_SEP_ALIAS,
        EMPTY_ALIAS,
        DEL_ALIAS,
    )
    await conn.execute(
        """
        INSERT INTO address_roles (role, holder)
        VALUES
            ('fixture-role', 'nobody-holder'),
            ($1, 'nobody-holder'),
            ($2, 'nobody-holder'),
            ($3, 'nobody-holder')
        """,
        PUNCT_ROLE,
        LONG_ROLE,
        PADDED_ROLE,
    )
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, scope, user_id, project, value, metadata)
        VALUES
            ($1, 'seat/hostless-chair', 'seat', $2, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, 'seat/blocked-null', 'seat', $2, $3, $6,
             jsonb_build_object('inherited_mail_blocked', 'true')),
            ($1, 'seat/mixchair', 'seat', $2, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, 'seat/ghost-seat', 'seat', $2, $3, $6,
             jsonb_build_object('claimant_principal', 'ghost-holder')),
            ($1, 'seat/CHAIR', 'seat', $2, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, 'seat/casechair', 'seat', $2, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, 'seat/ghostpair', 'seat', $2, $3, $6,
             jsonb_build_object('claimant_principal', 'ghost-a')),
            ($1, 'seat/nullcontrol', 'seat', $2, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, 'seat/nullblocked', 'seat', $2, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, 'seat/twinseat', 'seat', $2, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, 'seat/twinseat', 'seat', $7, $3, $6,
             jsonb_build_object(
                 'claimant_principal', 'hostless',
                 'claimant_principal_id', $4::text
             )),
            ($1, $5, 'seat', $2, $3, $6, '{}'::jsonb)
        """,
        NS,
        USER,
        PROJECT,
        str(ID_HOSTLESS),
        MALFORMED_SEAT_KEY,
        SENTINEL,
        USER_TWIN,
    )
    await conn.execute(
        """
        UPDATE seat_claimants
        SET claimant = 'ghost-holder'
        WHERE namespace = $1 AND seat = 'mixchair' AND project = $2
        """,
        NS,
        PROJECT,
    )
    await conn.execute(
        """
        UPDATE seat_claimants
        SET claimant = 'HOSTLESS'
        WHERE namespace = $1 AND seat = 'casechair' AND project = $2
        """,
        NS,
        PROJECT,
    )
    await conn.execute(
        """
        UPDATE seat_claimants
        SET claimant = 'ghost-b'
        WHERE namespace = $1 AND seat = 'ghostpair' AND project = $2
        """,
        NS,
        PROJECT,
    )
    await conn.execute(
        """
        UPDATE seat_claimants
        SET claimant = NULL, mail_blocked = (seat = $3)
        WHERE namespace = $1 AND project = $2 AND seat IN ($3, $4)
        """,
        NS,
        PROJECT,
        NULL_BLOCKED_SEAT,
        NULL_CONTROL_SEAT,
    )
    await conn.execute(
        """
        INSERT INTO seat_claimants (namespace, seat, project, claimant, host, mail_blocked)
        VALUES
            ($1, $2, $3, 'hostless', $4, true),
            ($1, 'chair', $3, 'hostless', NULL, false)
        """,
        NS,
        HOSTED_BLOCKED_SEAT,
        PROJECT,
        HOSTED_BLOCKED_HOST,
    )


async def snapshot_inventory(conn) -> dict:
    tables = (
        "principals",
        "principal_aliases",
        "address_roles",
        "memories",
        "seat_claimants",
    )
    out = {}
    for table in tables:
        rows = await conn.fetch(f"SELECT * FROM {table} ORDER BY 1")
        out[table] = {
            "count": len(rows),
            "rows": [tuple(row.values()) for row in rows],
        }
    return out
