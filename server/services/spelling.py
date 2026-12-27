"""Principal spelling normalizer and read-only audit SQL.

Off the request path: no caller in this package imports these helpers yet.
The SQL function body is checked in so tests can install it on a disposable
database; production schema does not install it in this phase.
"""

from __future__ import annotations

import os
import re
from typing import Any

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


def sql_unicode_literal(text: str) -> str:
    """PostgreSQL U&'...' literal for the exact code points in `text`."""
    return "U&'" + "".join(f"\\{ord(ch):04X}" for ch in text) + "'"


WHITESPACE_SQL = sql_unicode_literal(WHITESPACE)


def fold_sql(expr: str) -> str:
    """Audit/normalizer trim+translate, bytewise C collation."""
    return (
        f"translate(btrim({expr}, {WHITESPACE_SQL}), "
        f"'{UPPERCASE}', '{LOWERCASE}') COLLATE \"C\""
    )


# Same expression the audit CTE applies to `raw` / `raw_holder` via `ws`.
AUDIT_FOLD_RAW = 'translate(btrim(raw, ws), uppercase, lowercase) COLLATE "C"'
AUDIT_FOLD_HOLDER = (
    'translate(btrim(raw_holder, ws), uppercase, lowercase) COLLATE "C"'
)
PREFLIGHT_FOLD_SQL = f"SELECT {fold_sql('$1')}"

NORMALIZE_SPELLING_BODY = f"""
SELECT CASE
    WHEN folded COLLATE "C" ~ '{ASCII_CLASS}'
     AND folded COLLATE "C" ~ '{GRAMMAR}'
    THEN folded
    ELSE NULL
END
FROM (
    SELECT {fold_sql('value')} AS folded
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
    SELECT {WHITESPACE_SQL} AS ws,
           '{UPPERCASE}' AS uppercase,
           '{LOWERCASE}' AS lowercase
), source_rows(kind, ref, raw, raw_holder, stamped_id, source, host, blocked) AS (
    SELECT 'canonical', p.id::text, p.name, p.name, p.id::text,
           NULL::text, NULL::text, false FROM principals p
    UNION ALL
    SELECT 'alias', a.id::text, a.alias, NULL, a.principal_id::text,
           a.source, NULL, false FROM principal_aliases a
    UNION ALL
    SELECT 'role', r.role, r.role, r.holder, NULL, NULL, NULL, false
    FROM address_roles r
    UNION ALL
    SELECT 'live-seat', m.id::text, substr(m.key, 6),
           m.metadata->>'claimant_principal', m.metadata->>'claimant_principal_id',
           NULL, m.metadata->>'host',
           COALESCE(m.metadata->>'inherited_mail_blocked' = 'true', false)
    FROM memories m WHERE m.scope = 'seat' AND m.key LIKE 'seat/%'
    UNION ALL
    SELECT 'durable-seat', jsonb_build_array(h.namespace, h.project, h.seat)::text,
           h.seat, h.claimant, NULL, NULL, h.host, h.mail_blocked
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
           (f.full_key !~ '{GRAMMAR}'
               OR (kind IN ('canonical', 'role') AND strpos(f.full_key, '@') > 0))
               AS invalid,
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
    FROM resolved WHERE NOT invalid GROUP BY bare
), duplicate_rows AS (
    SELECT kind, full_key, source FROM resolved
    WHERE kind IN ('canonical', 'alias', 'role')
    GROUP BY kind, full_key, source HAVING count(*) > 1
)
SELECT r.kind, r.raw, r.full_key, r.bare, r.raw_holder,
       r.source, r.host, r.blocked, r.invalid, r.holder_problem,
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


async def apply_audit_timeouts(
    conn: Any,
    *,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
) -> None:
    await conn.execute("SELECT set_config('statement_timeout', $1, false)", f"{int(statement_timeout_ms)}ms")
    await conn.execute("SELECT set_config('lock_timeout', $1, false)", f"{int(lock_timeout_ms)}ms")


async def run_audit(
    conn: Any,
    *,
    statement_timeout_ms: int = DEFAULT_STATEMENT_TIMEOUT_MS,
    lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
) -> dict:
    """Fetch the design audit in REPEATABLE READ READ ONLY, then aggregate."""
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
        rows = [dict(row) for row in fetched]
    report = summarize_audit(rows)
    report["transaction"] = {
        "isolation": isolation,
        "read_only": read_only == "on",
        "statement_timeout": statement_timeout,
        "lock_timeout": lock_timeout,
    }
    return report


def summarize_audit(rows) -> dict:
    """Counts and families from the design audit. Spellings only, no memory values."""
    evidence = [_evidence(row) for row in rows]
    multi: dict[str, dict] = {}
    mixed: dict[str, dict] = {}
    unresolved: dict[str, dict] = {}
    nulls: dict[str, dict] = {}
    duplicates: list[dict] = []
    holder_problems: list[dict] = []
    hostless: list[dict] = []
    out_of_grammar: list[dict] = []
    kind_totals: dict[str, int] = {}

    for item in evidence:
        kind_totals[item["kind"]] = item["kind_total"]
        if item["invalid"]:
            out_of_grammar.append(item)
        if item["normalized_duplicate"]:
            duplicates.append(item)
        if item["holder_problem"]:
            holder_problems.append(item)
        if item["hostless"]:
            hostless.append(item)
        if item["invalid"]:
            continue
        bare = item["bare"]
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
    ]
    for kind, total in sorted(counts.get("by_kind", {}).items()):
        lines.append(f"  kind.{kind}: {total}")
    _emit_families(lines, "multi-owner families", families["multi_owner"])
    _emit_families(lines, "mixed-holder families", families["mixed_holders"])
    _emit_families(lines, "unresolved-holder families", families["unresolved_holders"])
    _emit_families(lines, "null-holder families", families["null_holders"])
    _emit_row_section(lines, "normalized duplicates", report["normalized_duplicates"])
    _emit_row_section(lines, "holder disagreements", report["holder_problems"])
    _emit_row_section(lines, "hostless claimants", report["hostless_claimants"])
    _emit_row_section(lines, "out-of-grammar values", report["out_of_grammar"])
    return "\n".join(lines) + "\n"


def _evidence(row) -> dict:
    kind = row["kind"]
    host = row["host"]
    return {
        "kind": kind,
        "spelling": row["raw"],
        "full_key": row["full_key"],
        "bare": row["bare"],
        "holder_spelling": row["raw_holder"],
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
        "hostless": kind in ("live-seat", "durable-seat") and host is None,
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
    pair = {
        "kind": item["kind"],
        "spelling": item["spelling"],
        "full_key": item["full_key"],
        "holder_spelling": item["holder_spelling"],
        "host": item["host"],
        "blocked": item["blocked"],
        "source": item["source"],
    }
    if pair not in family["spellings"]:
        family["spellings"].append(pair)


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
            lines.append("    " + _row_line(item, kind=item["kind"]))


def _emit_row_section(lines: list[str], title: str, rows: list[dict]) -> None:
    lines.append(f"{title} ({len(rows)}):")
    if not rows:
        lines.append("  (none)")
        return
    for item in rows:
        lines.append("  " + _row_line(item, kind=item["kind"]))


def _row_line(item: dict, *, kind: str) -> str:
    parts = [
        f"kind={kind}",
        f"spelling={item.get('spelling')}",
        f"full_key={item.get('full_key')}",
    ]
    if item.get("bare") is not None:
        parts.append(f"bare={item['bare']}")
    if item.get("holder_spelling") is not None:
        parts.append(f"holder={item['holder_spelling']}")
    if item.get("source") is not None:
        parts.append(f"source={item['source']}")
    if "host" in item:
        parts.append(f"host={item['host']}")
    if "blocked" in item:
        parts.append(f"blocked={item['blocked']}")
    return " ".join(parts)
