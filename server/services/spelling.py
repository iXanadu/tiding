"""Principal spelling normalizer and read-only audit SQL.

Off the request path: no caller in this package imports these helpers yet.
The SQL function body is checked in so tests can install it on a disposable
database; production schema does not install it in this phase.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Any

from pydantic import ValidationError

from server.models import AliasCreate, PrincipalCreate, SeatClaimRequest
from server.services.address_roles import _norm, refuse_role_name_spelling
from server.services.inbox_authz import (
    Decision,
    held_addresses,
    inherited_mail_blocked,
    unique_hold_candidate,
)
from server.services import seat_homes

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
_GRAMMAR_RE = re.compile(GRAMMAR)

DEFAULT_STATEMENT_TIMEOUT_MS = int(os.environ.get("ENGRAM_SPELLING_AUDIT_STATEMENT_TIMEOUT_MS", "60000"))
DEFAULT_LOCK_TIMEOUT_MS = int(os.environ.get("ENGRAM_SPELLING_AUDIT_LOCK_TIMEOUT_MS", "5000"))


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

AUDIT_SQL = f"""
WITH constants AS (
    {AUDIT_CONSTANTS_SQL}
), source_rows(
    kind, row_ref, namespace, project, raw, raw_holder, stamped_id, source, host, blocked
) AS (
    SELECT 'canonical',
           'principals.id=' || p.id::text,
           NULL::text, NULL::text, p.name, p.name, p.id::text,
           NULL::text, NULL::text, false FROM principals p
    UNION ALL
    SELECT 'alias',
           'principal_aliases.id=' || a.id::text,
           NULL, NULL, a.alias, NULL, a.principal_id::text,
           a.source, NULL, false FROM principal_aliases a
    UNION ALL
    SELECT 'role',
           'address_roles.role=' || r.role,
           NULL, NULL, r.role, r.holder, NULL, NULL, NULL, false
    FROM address_roles r
    UNION ALL
    SELECT 'live-seat',
           'memories.id=' || m.id::text,
           m.namespace, m.project, substr(m.key, 6),
           m.metadata->>'claimant_principal', m.metadata->>'claimant_principal_id',
           NULL, m.metadata->>'host',
           COALESCE(m.metadata->>'inherited_mail_blocked' = 'true', false)
    FROM memories m WHERE m.scope = 'seat' AND m.key LIKE 'seat/%'
    UNION ALL
    SELECT 'malformed-seat',
           'memories.id=' || m.id::text,
           m.namespace, m.project, m.key,
           m.metadata->>'claimant_principal', m.metadata->>'claimant_principal_id',
           NULL, m.metadata->>'host',
           COALESCE(m.metadata->>'inherited_mail_blocked' = 'true', false)
    FROM memories m WHERE m.scope = 'seat' AND m.key NOT LIKE 'seat/%'
    UNION ALL
    SELECT 'durable-seat',
           jsonb_build_array(h.namespace, h.project, h.seat)::text,
           h.namespace, h.project, h.seat, h.claimant, NULL, NULL, h.host, h.mail_blocked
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
), families AS (
    SELECT bare, count(DISTINCT owner_id) AS owner_count,
           count(*) FILTER (WHERE owner_id IS NULL
                            AND stamped_id IS NULL
                            AND raw_holder IS NULL) AS null_holders,
           count(*) FILTER (WHERE owner_id IS NULL
                            AND (stamped_id IS NOT NULL
                                 OR raw_holder IS NOT NULL)) AS unresolved_holders
    FROM resolved WHERE NOT invalid AND kind <> 'malformed-seat' GROUP BY bare
), duplicate_rows AS (
    SELECT kind, full_key, source, NULL::text AS namespace, NULL::text AS project
    FROM resolved
    WHERE kind IN ('canonical', 'alias', 'role')
    GROUP BY kind, full_key, source HAVING count(*) > 1
)
SELECT r.kind, r.row_ref, r.namespace, r.project, r.raw, r.full_key, r.bare,
       r.raw_holder, r.stamped_id, r.owner_id, r.source, r.host, r.blocked,
       r.invalid, r.holder_problem,
       r.raw <> r.full_key AS raw_variant,
       d.kind IS NOT NULL AS normalized_duplicate,
       COALESCE(f.owner_count, 0) AS family_owners,
       COALESCE(f.null_holders, 0) AS family_null_holders,
       COALESCE(f.unresolved_holders, 0) AS family_unresolved_holders,
       COALESCE(f.owner_count > 0 AND f.unresolved_holders > 0, false)
           AS family_mixed_holders,
       count(*) OVER (PARTITION BY r.kind) AS kind_total
FROM resolved r LEFT JOIN families f USING (bare)
LEFT JOIN duplicate_rows d ON d.kind = r.kind AND d.full_key = r.full_key
                           AND d.source IS NOT DISTINCT FROM r.source
ORDER BY r.invalid DESC, r.holder_problem DESC, family_owners DESC,
         family_mixed_holders DESC, family_unresolved_holders DESC,
         normalized_duplicate DESC, r.bare, r.kind, r.raw
"""


def audit_fold_values_sql(count: int) -> str:
    """Push `count` (raw, kind) rows through the audit fold and invalid predicate."""
    values = ", ".join(
        f"(${i}::text, ${i + count}::text)" for i in range(1, count + 1)
    )
    folded = f"({AUDIT_FOLD_RAW})"
    return f"""
    WITH constants AS (
        {AUDIT_CONSTANTS_SQL}
    ), inputs(raw, kind) AS (
        VALUES {values}
    )
    SELECT raw, kind, {AUDIT_FOLD_RAW} AS full_key,
           {audit_invalid_sql(full_key=folded, kind="kind")} AS invalid
    FROM inputs CROSS JOIN constants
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


def reservation_key(value: str | bytes | None) -> str | None:
    """Bare family key: split_part(normalize_spelling(value), '@', 1)."""
    full = normalize_spelling(value)
    if full is None:
        return None
    return full.partition("@")[0]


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


def validate_timeouts(statement_timeout_ms: int, lock_timeout_ms: int) -> None:
    for name, value in (
        ("statement_timeout_ms", statement_timeout_ms),
        ("lock_timeout_ms", lock_timeout_ms),
    ):
        if int(value) <= 0:
            raise InvalidAuditTimeout(f"{name} must be positive, got {value}")


async def apply_audit_timeouts(
    conn: Any,
    *,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
) -> None:
    validate_timeouts(statement_timeout_ms, lock_timeout_ms)
    await conn.execute("SELECT set_config('statement_timeout', $1, false)", f"{int(statement_timeout_ms)}ms")
    await conn.execute("SELECT set_config('lock_timeout', $1, false)", f"{int(lock_timeout_ms)}ms")


async def run_audit(
    conn: Any,
    *,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
) -> dict:
    """Fetch the design audit in REPEATABLE READ READ ONLY, then aggregate."""
    validate_timeouts(statement_timeout_ms, lock_timeout_ms)
    await apply_audit_timeouts(
        conn,
        statement_timeout_ms=statement_timeout_ms,
        lock_timeout_ms=lock_timeout_ms,
    )
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        isolation, read_only, statement_timeout, lock_timeout = await conn.fetchrow(
            "SELECT current_setting('transaction_isolation'), "
            "current_setting('transaction_read_only'), "
            "current_setting('statement_timeout'), "
            "current_setting('lock_timeout')"
        )
        fetched = await conn.fetch(AUDIT_SQL)
        raw_rows = list(fetched)
        rows = [dict(row) for row in raw_rows]
        report = summarize_audit(rows)
        await attach_impact_inventory(conn, report)
    report["transaction"] = {
        "isolation": isolation,
        "read_only": read_only == "on",
        "statement_timeout": statement_timeout,
        "lock_timeout": lock_timeout,
        "statement_timeout_ms": int(statement_timeout_ms),
        "lock_timeout_ms": int(lock_timeout_ms),
    }
    return report


def source_policy_message(kind: str, raw: str | None) -> str | None:
    """Return the live validator's rejection message, or None if it accepts."""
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
    _annotate_seat_collisions(evidence)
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
    seat_precedence: list[dict] = []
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
        if item["seat_precedence"]:
            seat_precedence.append(item)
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
            "seat_precedence_rows": len(seat_precedence),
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
        "seat_precedence": seat_precedence,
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
            f", lock_timeout={txn.get('lock_timeout')})"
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
        f"  seat_precedence_rows: {counts['seat_precedence_rows']}",
        f"  ambiguous_live_seat_rows: {counts['ambiguous_live_seat_rows']}",
        f"  access_change_rows: {counts.get('access_change_rows', 0)}",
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
    _emit_row_section(lines, "seat-precedence conflicts", report["seat_precedence"])
    _emit_row_section(lines, "ambiguous live seats", report.get("ambiguous_live_seats") or [])
    _emit_row_section(lines, "out-of-grammar values", report["out_of_grammar"])
    impact = report.get("impact") or {}
    lines.append(f"impact access_changes ({len(impact.get('access_changes') or [])}):")
    if not impact.get("access_changes"):
        lines.append("  (none)")
    else:
        for change in impact["access_changes"]:
            lines.append(
                "  "
                + " ".join(
                    f"{name}={_format_field(change.get(name))}"
                    for name in (
                        "spelling", "kind", "caller", "current_eligibility",
                        "proposed_eligibility", "current_holders", "proposed_holders",
                    )
                    if name in change
                )
            )
    _emit_row_section(lines, "open mail", impact.get("open_mail") or [])
    _emit_row_section(lines, "project roots", impact.get("project_roots") or [])
    _emit_row_section(lines, "lanes", impact.get("lanes") or [])
    _emit_row_section(lines, "signals", impact.get("signals") or [])
    return "\n".join(lines) + "\n"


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
        "seat_precedence": False,
        "ambiguous_live_seat": False,
        "current_eligibility": None,
        "proposed_eligibility": None,
        "current_holders": [],
        "proposed_holders": [],
        "access_change": False,
    }


def _add_family_row(store: dict, item: dict, *, owners: int | None = None) -> None:
    family = store.setdefault(item["bare"], {
        "bare": item["bare"],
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
            f"  {family['bare']} owners={family.get('owner_count')} "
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
        "kind", "row_ref", "namespace", "project", "spelling", "full_key", "bare",
        "holder_spelling", "stamped_id", "owner_id", "owner", "owning_principal",
        "source", "host", "blocked", "invalid", "holder_problem", "raw_variant",
        "normalized_duplicate", "family_owners", "family_null_holders",
        "family_unresolved_holders", "family_mixed_holders", "kind_total",
        "hostless", "malformed_seat_key", "source_policy_violation",
        "source_policy_message", "duplicate_seat_route", "seat_precedence",
        "ambiguous_live_seat", "current_eligibility", "proposed_eligibility",
        "access_change",
    )
    return " ".join(
        f"{name}={_format_field(item[name])}" for name in fields if name in item
    )


_ESCAPE_ORDINALS = (
    set(range(0x00, 0x20)) | {0x7F} | set(range(0x80, 0xA0)) | {0x2028, 0x2029}
)


def _annotate_seat_collisions(evidence: list[dict]) -> None:
    by_fold: dict[tuple, list[dict]] = defaultdict(list)
    by_raw: dict[tuple, list[dict]] = defaultdict(list)
    for item in evidence:
        if item["kind"] not in ("live-seat", "durable-seat") or item["invalid"]:
            continue
        by_fold[(item["namespace"], item["project"], item["full_key"])].append(item)
        by_raw[(item["namespace"], item["project"], item["spelling"])].append(item)
    for group in by_fold.values():
        if len({item["spelling"] for item in group}) > 1:
            for item in group:
                item["normalized_duplicate"] = True
                item["duplicate_seat_route"] = True
    for group in by_raw.values():
        lives = [item for item in group if item["kind"] == "live-seat"]
        durables = [item for item in group if item["kind"] == "durable-seat"]
        if len(lives) > 1:
            for item in lives:
                item["ambiguous_live_seat"] = True
        if not lives or not durables:
            continue
        if any(
            inherited_mail_blocked(
                durable["holder_spelling"],
                live["holder_spelling"],
                durable["blocked"],
            )
            and durable["holder_spelling"] is not None
            for live in lives
            for durable in durables
        ):
            for item in group:
                item["seat_precedence"] = True


def _fold_claimant(raw: str | None) -> str | None:
    if raw is None:
        return None
    return fold_spelling(raw)


def _eligibility(row, caller: str) -> str:
    if row is None:
        return "ambiguous"
    if row["claimant"] != caller:
        return "none"
    if row["mail_blocked"]:
        return "blocked"
    return "held"


async def attach_impact_inventory(conn: Any, report: dict) -> None:
    """Current routing from inbox_authz; proposed from the new fold + the same helpers."""
    evidence = report["rows"]
    seat_items = [
        item for item in evidence
        if item["kind"] in ("live-seat", "durable-seat") and not item["invalid"]
    ]
    callers = sorted({
        item["spelling"] for item in evidence
        if item["kind"] == "canonical" and item["spelling"]
    } | {
        item["holder_spelling"] for item in seat_items if item["holder_spelling"]
    })
    addresses = sorted({
        address
        for item in seat_items
        for address in (
            item["spelling"],
            item["full_key"],
            item["bare"],
            f"{item['spelling']}@{item['host']}" if item["host"] else None,
        )
        if address
    })
    current_holds: dict[str, set[str]] = {}
    for caller in callers:
        policy = Decision(
            endpoint="spelling-audit",
            principal={"name": caller, "is_admin": False},
            mode="report",
        )
        current_holds[caller] = await held_addresses(conn, policy, addresses)

    by_raw: dict[tuple, list[dict]] = defaultdict(list)
    for item in seat_items:
        by_raw[(item["namespace"], item["project"], item["spelling"])].append(item)

    access_changes = []
    for item in seat_items:
        group = by_raw[(item["namespace"], item["project"], item["spelling"])]
        lives = [row for row in group if row["kind"] == "live-seat"]
        durables = [row for row in group if row["kind"] == "durable-seat"]
        current_rows = []
        for live in lives:
            durable = durables[0] if durables else None
            current_rows.append({
                "active": True,
                "claimant": live["holder_spelling"],
                "mail_blocked": inherited_mail_blocked(
                    durable["holder_spelling"] if durable else None,
                    live["holder_spelling"],
                    durable["blocked"] if durable else False,
                ),
                "host": live["host"],
                "project": live["project"],
            })
        if not lives:
            for durable in durables:
                current_rows.append({
                    "active": False,
                    "claimant": durable["holder_spelling"],
                    "mail_blocked": bool(durable["blocked"]),
                    "host": durable["host"],
                    "project": durable["project"],
                })
        proposed_rows = []
        for live in lives:
            durable = durables[0] if durables else None
            proposed_rows.append({
                "active": True,
                "claimant": _fold_claimant(live["holder_spelling"]),
                "mail_blocked": inherited_mail_blocked(
                    _fold_claimant(durable["holder_spelling"]) if durable else None,
                    _fold_claimant(live["holder_spelling"]),
                    durable["blocked"] if durable else False,
                ),
                "host": live["host"],
                "project": live["project"],
            })
        if not lives:
            for durable in durables:
                proposed_rows.append({
                    "active": False,
                    "claimant": _fold_claimant(durable["holder_spelling"]),
                    "mail_blocked": bool(durable["blocked"]),
                    "host": durable["host"],
                    "project": durable["project"],
                })
        current_row = unique_hold_candidate(current_rows)
        proposed_row = unique_hold_candidate(proposed_rows)
        current_holders = sorted(
            name for name, held in current_holds.items()
            if item["spelling"] in held or item["full_key"] in held
        )
        proposed_holders = [
            name for name in callers
            if _eligibility(proposed_row, _fold_claimant(name)) == "held"
        ]
        caller = item["holder_spelling"]
        if item["ambiguous_live_seat"]:
            current_el = "ambiguous"
            proposed_el = "ambiguous"
        else:
            current_el = _eligibility(current_row, caller)
            proposed_el = _eligibility(proposed_row, _fold_claimant(caller))
        item["current_eligibility"] = current_el
        item["proposed_eligibility"] = proposed_el
        item["current_holders"] = current_holders
        item["proposed_holders"] = sorted(set(proposed_holders))
        item["access_change"] = (
            current_el != proposed_el
            or set(current_holders) != set(proposed_holders)
        )
        if item["access_change"]:
            access_changes.append({
                "spelling": item["spelling"],
                "kind": item["kind"],
                "caller": caller,
                "current_eligibility": item["current_eligibility"],
                "proposed_eligibility": item["proposed_eligibility"],
                "current_holders": item["current_holders"],
                "proposed_holders": item["proposed_holders"],
            })

    affected = sorted({
        item["spelling"] for item in seat_items if item["spelling"]
    } | {
        item["bare"] for item in seat_items if item["bare"]
    } | {
        item["full_key"] for item in seat_items if item["full_key"]
    })
    open_mail = []
    if affected:
        mail_rows = await conn.fetch(
            """
            SELECT id::text AS id, user_id, key, scope, project
            FROM memories
            WHERE scope IN ('inbox', 'wake')
              AND (
                    user_id = ANY($1::text[])
                 OR split_part(user_id, '@', 1) = ANY($1::text[])
              )
            ORDER BY user_id, key
            """,
            affected,
        )
        open_mail = [dict(row) for row in mail_rows]
    projects = sorted({item["project"] for item in seat_items if item["project"]})
    lanes = sorted({
        f"{item['project']}-{seat_homes.lane_provider(item.get('source') or 'unknown')}"
        for item in seat_items
        if item["project"]
    })
    signals = [
        item for item in evidence
        if item["kind"] == "alias" and item["source"] == "signal"
    ]
    report["impact"] = {
        "access_changes": access_changes,
        "open_mail": open_mail,
        "project_roots": [{"project": name} for name in projects],
        "lanes": [{"lane": name} for name in lanes],
        "signals": signals,
    }
    report["counts"]["access_change_rows"] = len(access_changes)
    report["counts"]["open_mail_rows"] = len(open_mail)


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
