"""Shared normalization and source inventory for spelling cutover rehearsals."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import defaultdict
from typing import Any

from pydantic import ValidationError

# One checked-in trim/alphabet/grammar set. SQL function body and audit
# inline expressions are generated from these, not restated.
WHITESPACE = (
    "\u0009\u000a\u000b\u000c\u000d\u001c\u001d\u001e\u001f\u0020"
    "\u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
UPPERCASE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
LOWERCASE = "abcdefghijklmnopqrstuvwxyz"
GRAMMAR = r"^[a-z0-9._+:-]+(@[a-z0-9._+:-]+)?$"
ASCII_CLASS = r"^[[:ascii:]]*$"
_SPELLING_SEPARATOR = "@"
_EXACT_HOST_MARKER = "."
_GRAMMAR_RE = re.compile(GRAMMAR)

DEFAULT_STATEMENT_TIMEOUT_MS = int(os.environ.get("ENGRAM_SPELLING_AUDIT_STATEMENT_TIMEOUT_MS", "60000"))
DEFAULT_LOCK_TIMEOUT_MS = int(os.environ.get("ENGRAM_SPELLING_AUDIT_LOCK_TIMEOUT_MS", "5000"))


DEFAULT_AUDIT_TIMEOUT_MS = int(os.environ.get("ENGRAM_SPELLING_AUDIT_TIMEOUT_MS", "120000"))


class InvalidAuditTimeout(ValueError):
    """Timeouts must be positive. The operator command exits 3."""

    exit_code = 3


def sql_unicode_literal(text: str) -> str:
    """PostgreSQL U&'...' literal for the exact code points in `text`."""
    return "U&'" + "".join(f"\\{ord(ch):04X}" for ch in text) + "'"


def sql_string(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


WHITESPACE_SQL = sql_unicode_literal(WHITESPACE)


def fold_sql(
    expr: str,
    *,
    ws: str = "ws",
    uppercase: str = "uppercase",
    lowercase: str = "lowercase",
) -> str:
    """Trim + ASCII A–Z translate, bytewise C collation.

    Default identifiers match the audit constants CTE. Pass SQL literals
    (WHITESPACE_SQL / quoted alphabet) for the normalizer body.
    """
    return (
        f"translate(btrim({expr}, {ws}), {uppercase}, {lowercase}) COLLATE \"C\""
    )


def grammar_mismatch_sql(expr: str) -> str:
    return f"{expr} !~ '{GRAMMAR}'"


def audit_invalid_sql(*, full_key: str = "f.full_key", kind: str = "kind") -> str:
    return (
        f"({grammar_mismatch_sql(full_key)}"
        f" OR ({kind} IN ('canonical', 'role') AND strpos({full_key}, '@') > 0))"
    )


def spelling_family_key_sql(full_key: str, *, invalid: str | None = None) -> str:
    """Project a normalized spelling, with an optional preflight invalid flag."""
    separator = sql_string(_SPELLING_SEPARATOR)
    marker = sql_string(_EXACT_HOST_MARKER)
    invalid_case = f"WHEN {invalid} THEN NULL " if invalid is not None else ""
    return (
        f'CASE {invalid_case}'
        f'WHEN strpos(split_part({full_key}, {separator}, 2), {marker}) > 0 THEN {full_key} '
        f'ELSE split_part({full_key}, {separator}, 1) END COLLATE "C"'
    )


PREFLIGHT_FAMILY_KEY_SQL = spelling_family_key_sql("r.full_key", invalid="r.invalid")


AUDIT_CONSTANTS_SQL = (
    f"SELECT {WHITESPACE_SQL} AS ws, "
    f"{sql_string(UPPERCASE)} AS uppercase, "
    f"{sql_string(LOWERCASE)} AS lowercase"
)
AUDIT_FOLD_RAW = fold_sql("raw")
AUDIT_FOLD_HOLDER = fold_sql("raw_holder")
LITERAL_FOLD_SQL = fold_sql(
    "$1",
    ws=WHITESPACE_SQL,
    uppercase=sql_string(UPPERCASE),
    lowercase=sql_string(LOWERCASE),
)

NORMALIZE_SPELLING_BODY = f"""
SELECT CASE
    WHEN folded COLLATE "C" ~ '{ASCII_CLASS}'
     AND folded COLLATE "C" ~ '{GRAMMAR}'
    THEN folded
    ELSE NULL
END
FROM (
    SELECT {fold_sql(
        'value',
        ws=WHITESPACE_SQL,
        uppercase=sql_string(UPPERCASE),
        lowercase=sql_string(LOWERCASE),
    )} AS folded
) s
""".strip()

NORMALIZE_SPELLING_SQL = f"""
CREATE OR REPLACE FUNCTION normalize_spelling(value text)
RETURNS text
LANGUAGE sql
STRICT
IMMUTABLE
PARALLEL SAFE
SET search_path TO pg_catalog
AS $normalize_spelling$
{NORMALIZE_SPELLING_BODY}
$normalize_spelling$;
""".strip()

SPELLING_FAMILY_KEY_SQL = f"""
CREATE OR REPLACE FUNCTION spelling_family_key(value text)
RETURNS text
LANGUAGE sql
STRICT
IMMUTABLE
PARALLEL SAFE
SET search_path TO pg_catalog
AS $family$
SELECT {spelling_family_key_sql("value")}
$family$;
""".strip()

AUDIT_SQL = f"""
WITH constants AS (
    {AUDIT_CONSTANTS_SQL}
), source_rows(
    kind, row_ref, namespace, project, raw, raw_holder, stamped_id, source, host, blocked, provider, lane
) AS (
    SELECT 'canonical',
           'principals.id=' || p.id::text,
           NULL::text, NULL::text, p.name, p.name, p.id::text,
           NULL::text, NULL::text, false, NULL::text, NULL::text FROM principals p
    UNION ALL
    SELECT 'alias',
           'principal_aliases.id=' || a.id::text,
           NULL, NULL, a.alias, NULL, a.principal_id::text,
           a.source, NULL, false, NULL, NULL FROM principal_aliases a
    UNION ALL
    SELECT 'role',
           'address_roles.role=' || r.role,
           NULL, NULL, r.role, r.holder, NULL, NULL, NULL, false, NULL, NULL
    FROM address_roles r
    UNION ALL
    SELECT 'live-seat',
           'memories.id=' || m.id::text,
           m.namespace, m.project, substr(m.key, 6),
           m.metadata->>'claimant_principal', m.metadata->>'claimant_principal_id',
           NULL, m.metadata->>'host',
           COALESCE(m.metadata->>'inherited_mail_blocked' = 'true', false),
           m.metadata->>'provider', m.metadata->>'lane'
    FROM memories m WHERE m.scope = 'seat' AND m.key LIKE 'seat/%'
    UNION ALL
    SELECT 'malformed-seat',
           'memories.id=' || m.id::text,
           m.namespace, m.project, m.key,
           m.metadata->>'claimant_principal', m.metadata->>'claimant_principal_id',
           NULL, m.metadata->>'host',
           COALESCE(m.metadata->>'inherited_mail_blocked' = 'true', false),
           m.metadata->>'provider', m.metadata->>'lane'
    FROM memories m WHERE m.scope = 'seat' AND m.key NOT LIKE 'seat/%'
    UNION ALL
    SELECT 'durable-seat',
           jsonb_build_array(h.namespace, h.project, h.seat)::text,
           h.namespace, h.project, h.seat, h.claimant, NULL, NULL, h.host, h.mail_blocked, NULL, NULL
    FROM seat_claimants h
), folded AS (
    SELECT s.*,
           {AUDIT_FOLD_RAW} AS full_key,
           {AUDIT_FOLD_HOLDER} AS holder_key
    FROM source_rows s CROSS JOIN constants
), canonical_by_key AS (
    SELECT full_key, count(*) AS owners, min(stamped_id) AS id
    FROM folded WHERE kind = 'canonical' GROUP BY full_key
), resolved AS (
    SELECT f.*, split_part(f.full_key, '@', 1) AS bare,
           COALESCE(p.id::text, CASE WHEN c.owners = 1 THEN c.id END) AS owner_id,
           {audit_invalid_sql()} AS invalid,
           ((stamped_id IS NOT NULL AND p.id IS NULL)
               OR (raw_holder IS NOT NULL AND holder_key <> ''
                   AND (c.owners IS DISTINCT FROM 1 OR
                        (p.id IS NOT NULL AND p.id::text IS DISTINCT FROM c.id)))
               OR (kind = 'role' AND (holder_key IS NULL OR holder_key = '')))
               AS holder_problem
    FROM folded f
    LEFT JOIN principals p ON p.id::text = f.stamped_id
    LEFT JOIN canonical_by_key c ON c.full_key = f.holder_key
), keyed AS (
    SELECT r.*, {PREFLIGHT_FAMILY_KEY_SQL} AS family_key
    FROM resolved r
), families AS (
    SELECT family_key, count(DISTINCT owner_id) AS owner_count,
           count(*) FILTER (WHERE owner_id IS NULL
                            AND stamped_id IS NULL
                            AND raw_holder IS NULL) AS null_holders,
           count(*) FILTER (WHERE owner_id IS NULL
                            AND (stamped_id IS NOT NULL
                                 OR raw_holder IS NOT NULL)) AS unresolved_holders
    FROM keyed WHERE NOT invalid AND kind <> 'malformed-seat' GROUP BY family_key
), duplicate_rows AS (
    SELECT kind, full_key, source, NULL::text AS namespace, NULL::text AS project
    FROM resolved
    WHERE kind IN ('canonical', 'alias', 'role')
    GROUP BY kind, full_key, source HAVING count(*) > 1
)
SELECT r.kind, r.row_ref, r.namespace, r.project, r.raw, r.full_key, r.bare, r.family_key,
       r.raw_holder, r.stamped_id, r.owner_id, r.source, r.host, r.blocked, r.provider, r.lane,
       r.invalid, r.holder_problem,
       r.raw <> r.full_key AS raw_variant,
       d.kind IS NOT NULL AS normalized_duplicate,
       COALESCE(f.owner_count, 0) AS family_owners,
       COALESCE(f.null_holders, 0) AS family_null_holders,
       COALESCE(f.unresolved_holders, 0) AS family_unresolved_holders,
       COALESCE(f.owner_count > 0 AND f.unresolved_holders > 0, false)
           AS family_mixed_holders,
       count(*) OVER (PARTITION BY r.kind) AS kind_total
FROM keyed r LEFT JOIN families f USING (family_key)
LEFT JOIN duplicate_rows d ON d.kind = r.kind AND d.full_key = r.full_key
                           AND d.source IS NOT DISTINCT FROM r.source
ORDER BY r.invalid DESC, r.holder_problem DESC, family_owners DESC,
         family_mixed_holders DESC, family_unresolved_holders DESC,
         normalized_duplicate DESC, r.family_key, r.kind, r.raw, r.row_ref
"""


def audit_fold_values_sql(count: int) -> str:
    """Push `count` (raw, kind) rows through the preflight expressions."""
    values = ", ".join(
        f"(${i}::text, ${i + count}::text)" for i in range(1, count + 1)
    )
    folded = f"({AUDIT_FOLD_RAW})"
    return f"""
    WITH constants AS (
        {AUDIT_CONSTANTS_SQL}
    ), inputs(raw, kind) AS (
        VALUES {values}
    ), resolved AS (
        SELECT raw, kind, {AUDIT_FOLD_RAW} AS full_key,
               {audit_invalid_sql(full_key=folded, kind="kind")} AS invalid
        FROM inputs CROSS JOIN constants
    )
    SELECT r.*, {PREFLIGHT_FAMILY_KEY_SQL} AS family_key
    FROM resolved r
    """


def fold_spelling(value: str | bytes | None) -> str | None:
    """Trim + ASCII A–Z translate only (the audit/preflight expression)."""
    text = decode_spelling_input(value)
    if text is None:
        return None
    return text.strip(WHITESPACE).translate(str.maketrans(UPPERCASE, LOWERCASE))


def normalize_spelling(value: str | bytes | None) -> str | None:
    """Return the normalized full spelling, or None when the input is malformed."""
    folded = fold_spelling(value)
    if folded is None:
        return None
    if not folded.isascii() or _GRAMMAR_RE.fullmatch(folded) is None:
        return None
    return folded


def spelling_family_key(full_key: str | None) -> str | None:
    """Return the family key of an already normalized spelling."""
    if full_key is None:
        return None
    local, _, host = full_key.partition(_SPELLING_SEPARATOR)
    return full_key if _EXACT_HOST_MARKER in host else local


def decode_spelling_input(value: str | bytes | None) -> str | None:
    """Accept text, or UTF-8 bytes; refuse undecodable bytes."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return None


def sql_text_param(value: str | bytes | None) -> str | None:
    """Value to bind as PostgreSQL text: decoded UTF-8, or None if refused."""
    return decode_spelling_input(value)


def validate_timeouts(
    statement_timeout_ms: int, lock_timeout_ms: int, audit_timeout_ms: int,
) -> None:
    for name, value in (
        ("statement_timeout_ms", statement_timeout_ms),
        ("lock_timeout_ms", lock_timeout_ms),
        ("audit_timeout_ms", audit_timeout_ms),
    ):
        if int(value) <= 0:
            raise InvalidAuditTimeout(f"{name} must be positive, got {value}")


async def run_audit(
    conn: Any,
    *,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
    audit_timeout_ms: int = DEFAULT_AUDIT_TIMEOUT_MS,
) -> dict:
    """Fetch the inventory in one bounded REPEATABLE READ READ ONLY snapshot."""
    validate_timeouts(statement_timeout_ms, lock_timeout_ms, audit_timeout_ms)
    async with asyncio.timeout(audit_timeout_ms / 1000):
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute(
                "SELECT set_config('statement_timeout', $1, true)", f"{statement_timeout_ms}ms",
            )
            await conn.execute(
                "SELECT set_config('lock_timeout', $1, true)", f"{lock_timeout_ms}ms",
            )
            isolation, read_only, statement_timeout, lock_timeout = await conn.fetchrow(
                "SELECT current_setting('transaction_isolation'), "
                "current_setting('transaction_read_only'), "
                "current_setting('statement_timeout'), "
                "current_setting('lock_timeout')"
            )
            report = await audit_snapshot(conn)
    report["transaction"] = {
        "isolation": isolation,
        "read_only": read_only == "on",
        "statement_timeout": statement_timeout,
        "lock_timeout": lock_timeout,
        "statement_timeout_ms": statement_timeout_ms,
        "lock_timeout_ms": lock_timeout_ms,
        "audit_timeout_ms": audit_timeout_ms,
    }
    return report


async def audit_snapshot(conn) -> dict:
    """Use the caller's snapshot, including after the cutover table locks."""
    from server.services.spelling_impact import routing_impact

    rows = await conn.fetch(AUDIT_SQL)
    report = summarize_audit(rows)
    report["routing_impact"] = await routing_impact(conn, rows)
    return report


def source_policy_message(kind: str, raw: str | None) -> str | None:
    """Return the live validator's rejection message, or None if it accepts."""
    from server.models import AliasCreate, PrincipalCreate, SeatClaimRequest
    from server.services.address_roles import _norm, refuse_role_name_spelling

    try:
        if kind == "canonical":
            PrincipalCreate.model_validate({"name": raw if raw is not None else "", "type": "agent"})
        elif kind == "alias":
            AliasCreate.model_validate({"alias": raw if raw is not None else "", "source": "audit"})
        elif kind == "role":
            refuse_role_name_spelling(_norm(raw if raw is not None else ""))
        elif kind in ("live-seat", "durable-seat", "malformed-seat"):
            SeatClaimRequest.model_validate({
                "session_key": "audit",
                "project": "audit",
                "preferred_seat": raw,
            })
        else:
            return None
    except ValidationError as exc:
        return "; ".join(error["msg"] for error in exc.errors())
    except ValueError as exc:
        return str(exc)
    return None


def source_policy_violation(kind: str, raw: str | None) -> bool:
    return source_policy_message(kind, raw) is not None


def summarize_audit(rows) -> dict:
    """Counts and families from the design audit. Spellings and ids only."""
    evidence = [_evidence(row) for row in rows]
    live_durable_rows = _annotate_seat_collisions(evidence)
    multi: dict[str, dict] = {}
    mixed: dict[str, dict] = {}
    unresolved: dict[str, dict] = {}
    nulls: dict[str, dict] = {}
    duplicates: list[dict] = []
    holder_problems: list[dict] = []
    hostless: list[dict] = []
    out_of_grammar: list[dict] = []
    malformed_seats: list[dict] = []
    source_policy: list[dict] = []
    ambiguous_live: list[dict] = []
    kind_totals: dict[str, int] = {}

    for item in evidence:
        kind_totals[item["kind"]] = item["kind_total"]
        if item["invalid"]:
            out_of_grammar.append(item)
        if item["kind"] == "malformed-seat":
            malformed_seats.append(item)
        if item["source_policy_violation"]:
            source_policy.append(item)
        if item["normalized_duplicate"]:
            duplicates.append(item)
        if item["holder_problem"]:
            holder_problems.append(item)
        if item["hostless"]:
            hostless.append(item)
        if item["ambiguous_live_seat"]:
            ambiguous_live.append(item)
        if item["invalid"] or item["malformed_seat_key"]:
            continue
        if item["family_owners"] > 1:
            _add_family_row(multi, item, owners=item["family_owners"])
        if item["family_mixed_holders"]:
            _add_family_row(mixed, item)
        if item["family_unresolved_holders"] > 0:
            _add_family_row(unresolved, item)
        if item["family_null_holders"] > 0:
            _add_family_row(nulls, item)

    return {
        "counts": {
            "rows": len(evidence),
            "out_of_grammar": len(out_of_grammar),
            "null_holder_families": len(nulls),
            "unresolved_holder_families": len(unresolved),
            "mixed_holder_families": len(mixed),
            "multi_owner_families": len(multi),
            "normalized_duplicate_rows": len(duplicates),
            "holder_problem_rows": len(holder_problems),
            "hostless_claimants": len(hostless),
            "malformed_seat_rows": len(malformed_seats),
            "source_policy_rows": len(source_policy),
            "live_durable_seat_rows": len(live_durable_rows),
            "ambiguous_live_seat_rows": len(ambiguous_live),
            "by_kind": kind_totals,
        },
        "families": {
            "multi_owner": _family_list(multi),
            "mixed_holders": _family_list(mixed),
            "unresolved_holders": _family_list(unresolved),
            "null_holders": _family_list(nulls),
        },
        "normalized_duplicates": duplicates,
        "holder_problems": holder_problems,
        "hostless_claimants": hostless,
        "malformed_seats": malformed_seats,
        "source_policy": source_policy,
        "live_durable_seats": live_durable_rows,
        "ambiguous_live_seats": ambiguous_live,
        "out_of_grammar": out_of_grammar,
        "rows": evidence,
    }


def format_audit_text(report: dict) -> str:
    counts = report["counts"]
    families = report["families"]
    txn = report.get("transaction") or {}
    lines = [
        "Spelling audit"
        + (
            f" (isolation={txn.get('isolation')}, read_only={txn.get('read_only')}"
            f", statement_timeout={txn.get('statement_timeout')}"
            f", lock_timeout={txn['lock_timeout']}"
            f", audit_timeout_ms={txn['audit_timeout_ms']})"
            if txn else ""
        ),
        "counts:",
        f"  rows: {counts['rows']}",
        f"  out_of_grammar: {counts['out_of_grammar']}",
        f"  null_holder_families: {counts['null_holder_families']}",
        f"  unresolved_holder_families: {counts['unresolved_holder_families']}",
        f"  mixed_holder_families: {counts['mixed_holder_families']}",
        f"  multi_owner_families: {counts['multi_owner_families']}",
        f"  normalized_duplicate_rows: {counts['normalized_duplicate_rows']}",
        f"  holder_problem_rows: {counts['holder_problem_rows']}",
        f"  hostless_claimants: {counts['hostless_claimants']}",
        f"  malformed_seat_rows: {counts['malformed_seat_rows']}",
        f"  source_policy_rows: {counts['source_policy_rows']}",
        f"  live_durable_seat_rows: {counts['live_durable_seat_rows']}",
        f"  ambiguous_live_seat_rows: {counts['ambiguous_live_seat_rows']}",
    ]
    for kind, total in sorted(counts.get("by_kind", {}).items()):
        lines.append(f"  kind.{kind}: {total}")
    _emit_row_section(lines, "rows", report["rows"])
    _emit_families(lines, "multi-owner families", families["multi_owner"])
    _emit_families(lines, "mixed-holder families", families["mixed_holders"])
    _emit_families(lines, "unresolved-holder families", families["unresolved_holders"])
    _emit_families(lines, "null-holder families", families["null_holders"])
    _emit_row_section(lines, "normalized duplicates", report["normalized_duplicates"])
    _emit_row_section(lines, "holder disagreements", report["holder_problems"])
    _emit_row_section(lines, "hostless claimants", report["hostless_claimants"])
    _emit_row_section(lines, "malformed seats", report["malformed_seats"])
    _emit_row_section(lines, "source-policy violations", report["source_policy"])
    _emit_row_section(lines, "live and durable seat rows", report["live_durable_seats"])
    _emit_row_section(lines, "ambiguous live seats", report.get("ambiguous_live_seats") or [])
    _emit_row_section(lines, "out-of-grammar values", report["out_of_grammar"])
    if impact := report.get("routing_impact"):
        lines.append("routing impact " + _json_line(impact["counts"]))
        lines.append(f"  namespace={_format_field(impact['namespace'])}")
        for route in impact["addresses"]:
            lines.append(
                f"  address={_format_field(route['address'])}"
                f" normalized_address={_format_field(route['normalized_address'])}"
                f" registry_owners={_json_line(route['registry_owners'])}"
                f" registry_blockers={_json_line(route['registry_blockers'])}"
                f" CURRENT={_json_line(route['current'])} PROPOSED={_json_line(route['proposed'])}"
                f" CHANGED={_json_line(route['changed'])} reason={_format_field(route['reason'])}"
                f" open_mail={route['open_mail']} signals={_json_line(route['signals'])}"
                f" sources={_json_line(route['sources'])} project_routes={_json_line(route['project_routes'])}"
            )
    return "\n".join(lines) + "\n"


def _json_line(value) -> str:
    return json.dumps(value, ensure_ascii=True).replace("\x7f", r"\u007f")


def _evidence(row) -> dict:
    kind = row["kind"]
    host = row["host"]
    owner_id = row["owner_id"]
    stamped_id = row["stamped_id"]
    unresolved = owner_id is None and (
        stamped_id is not None or row["raw_holder"] is not None
    )
    if owner_id is not None:
        owner = owner_id
    elif unresolved:
        owner = "unresolved"
    else:
        owner = None
    message = source_policy_message(kind, row["raw"])
    return {
        "kind": kind,
        "row_ref": row["row_ref"],
        "namespace": row["namespace"],
        "project": row["project"],
        "spelling": row["raw"],
        "full_key": row["full_key"],
        "bare": row["bare"],
        "family_key": row["family_key"],
        "holder_spelling": row["raw_holder"],
        "stamped_id": stamped_id,
        "owner_id": owner_id,
        "owner": owner,
        "owning_principal": stamped_id if kind == "alias" else None,
        "source": row["source"],
        "host": host,
        "blocked": bool(row["blocked"]),
        "invalid": bool(row["invalid"]),
        "holder_problem": bool(row["holder_problem"]),
        "raw_variant": bool(row["raw_variant"]),
        "normalized_duplicate": bool(row["normalized_duplicate"]),
        "family_owners": int(row["family_owners"] or 0),
        "family_null_holders": int(row["family_null_holders"] or 0),
        "family_unresolved_holders": int(row["family_unresolved_holders"] or 0),
        "family_mixed_holders": bool(row["family_mixed_holders"]),
        "kind_total": int(row["kind_total"]),
        "hostless": kind in ("live-seat", "durable-seat", "malformed-seat") and host is None,
        "malformed_seat_key": kind == "malformed-seat",
        "source_policy_violation": message is not None,
        "source_policy_message": message,
        "duplicate_seat_route": False,
        "ambiguous_live_seat": False,
    }


def _add_family_row(store: dict, item: dict, *, owners: int | None = None) -> None:
    family = store.setdefault(item["family_key"], {
        "family_key": item["family_key"],
        "owner_count": item["family_owners"],
        "null_holders": item["family_null_holders"],
        "unresolved_holders": item["family_unresolved_holders"],
        "mixed": item["family_mixed_holders"],
        "spellings": [],
    })
    if owners is not None:
        family["owner_count"] = owners
    if item not in family["spellings"]:
        family["spellings"].append(item)


def _family_list(store: dict) -> list[dict]:
    return [store[key] for key in sorted(store)]


def _emit_families(lines: list[str], title: str, families: list[dict]) -> None:
    lines.append(f"{title} ({len(families)}):")
    if not families:
        lines.append("  (none)")
        return
    for family in families:
        lines.append(
            f"  {_format_field(family['family_key'])} owners={family.get('owner_count')} "
            f"null_holders={family.get('null_holders')} "
            f"unresolved_holders={family.get('unresolved_holders')} "
            f"mixed={family.get('mixed')}"
        )
        for item in family["spellings"]:
            lines.append("    " + _row_line(item))


def _emit_row_section(lines: list[str], title: str, rows: list[dict]) -> None:
    lines.append(f"{title} ({len(rows)}):")
    if not rows:
        lines.append("  (none)")
        return
    for item in rows:
        lines.append("  " + _row_line(item))


def _row_line(item: dict) -> str:
    fields = (
        "kind", "row_ref", "namespace", "project", "spelling", "full_key", "bare", "family_key",
        "holder_spelling", "stamped_id", "owner_id", "owner", "owning_principal",
        "source", "host", "blocked", "invalid", "holder_problem", "raw_variant",
        "normalized_duplicate", "family_owners", "family_null_holders",
        "family_unresolved_holders", "family_mixed_holders", "kind_total",
        "hostless", "malformed_seat_key", "source_policy_violation",
        "source_policy_message", "duplicate_seat_route",
        "ambiguous_live_seat",
    )
    return " ".join(
        f"{name}={_format_field(item[name])}" for name in fields if name in item
    )


_ESCAPE_ORDINALS = (
    set(range(0x00, 0x20)) | {0x7F} | set(range(0x80, 0xA0)) | {0x2028, 0x2029}
)


def _annotate_seat_collisions(evidence: list[dict]) -> list[dict]:
    """Mark seat collisions and return raw rows that share an exact live/durable key."""
    by_fold: dict[tuple, list[dict]] = defaultdict(list)
    by_raw: dict[tuple, list[dict]] = defaultdict(list)
    for item in evidence:
        if item["kind"] not in ("live-seat", "durable-seat"):
            continue
        by_raw[(item["namespace"], item["project"], item["spelling"])].append(item)
        if not item["invalid"]:
            by_fold[(item["namespace"], item["project"], item["full_key"])].append(item)
    for group in by_fold.values():
        if len({item["spelling"] for item in group}) > 1:
            for item in group:
                item["normalized_duplicate"] = True
                item["duplicate_seat_route"] = True
    paired_rows = []
    raw_fields = ("kind", "row_ref", "namespace", "project", "spelling", "holder_spelling", "blocked")
    for group in by_raw.values():
        lives = [item for item in group if item["kind"] == "live-seat"]
        if len(lives) > 1 and not lives[0]["invalid"]:
            for item in lives:
                item["ambiguous_live_seat"] = True
        if lives and any(item["kind"] == "durable-seat" for item in group):
            paired_rows.extend({field: item[field] for field in raw_fields} for item in group)
    return paired_rows


def _format_field(value) -> str:
    if value is None or isinstance(value, (bool, int)):
        return str(value)
    text = str(value)
    chars = ['"']
    for char in text:
        ordinal = ord(char)
        if char == '"' or char == "\\":
            chars.append(f"\\{char}")
        elif char == "\n":
            chars.append("\\n")
        elif char == "\r":
            chars.append("\\r")
        elif char == "\t":
            chars.append("\\t")
        elif ordinal in _ESCAPE_ORDINALS:
            chars.append(f"\\u{ordinal:04x}")
        else:
            chars.append(char)
    chars.append('"')
    return "".join(chars)
