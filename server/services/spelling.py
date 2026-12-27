"""Principal spelling normalizer and read-only audit SQL.

Off the request path: no caller in this package imports these helpers yet.
The SQL function body is checked in so tests can install it on a disposable
database; production schema does not install it in this phase.
"""

from __future__ import annotations

import re
from typing import Any

# Exact trim set from the design audit query's `ws` literal: Unicode WSpace
# plus the four extra C0 separators Python's str.strip() also removes.
# Zero-width space (U+200B) and BOM (U+FEFF) are outside this set.
WHITESPACE = (
    "\u0009\u000a\u000b\u000c\u000d\u001c\u001d\u001e\u001f\u0020"
    "\u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
UPPERCASE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
LOWERCASE = "abcdefghijklmnopqrstuvwxyz"
GRAMMAR = r"^[a-z0-9._+:-]+(@[a-z0-9._+:-]+)?$"
_GRAMMAR_RE = re.compile(GRAMMAR)

# PostgreSQL U& escapes matching the design audit SQL, kept as one literal.
WHITESPACE_SQL = (
    r"U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0\1680'"
    r" || U&'\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'"
    r" || U&'\2028\2029\202F\205F\3000'"
)

# Immutable SQL function body. Installed only inside tests, never by schema.
NORMALIZE_SPELLING_BODY = f"""
SELECT CASE
    WHEN folded COLLATE "C" ~ '^[[:ascii:]]*$'
     AND folded COLLATE "C" ~ '{GRAMMAR}'
    THEN folded
    ELSE NULL
END
FROM (
    SELECT translate(
        btrim(value, {WHITESPACE_SQL}),
        '{UPPERCASE}',
        '{LOWERCASE}'
    ) AS folded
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

# Design PM-preflight query without BEGIN/COMMIT. The operator command wraps
# it in REPEATABLE READ READ ONLY. Do not add columns that carry memory values.
AUDIT_SQL = r"""
WITH constants AS (
    SELECT U&'\0009\000A\000B\000C\000D\001C\001D\001E\001F\0020\0085\00A0\1680'
           || U&'\2000\2001\2002\2003\2004\2005\2006\2007\2008\2009\200A'
           || U&'\2028\2029\202F\205F\3000' AS ws,
           'ABCDEFGHIJKLMNOPQRSTUVWXYZ' AS uppercase,
           'abcdefghijklmnopqrstuvwxyz' AS lowercase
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
           translate(btrim(raw, ws), uppercase, lowercase) COLLATE "C" AS full_key,
           translate(btrim(raw_holder, ws), uppercase, lowercase) COLLATE "C" AS holder_key
    FROM source_rows s CROSS JOIN constants
), canonical_by_key AS (
    SELECT full_key, count(*) AS owners, min(stamped_id) AS id
    FROM folded WHERE kind = 'canonical' GROUP BY full_key
), resolved AS (
    SELECT f.*, split_part(f.full_key, '@', 1) AS bare,
           COALESCE(p.id::text, CASE WHEN c.owners = 1 THEN c.id END) AS owner_id,
           (f.full_key !~ '^[a-z0-9._+:-]+(@[a-z0-9._+:-]+)?$'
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
SELECT r.kind, r.ref, r.raw, r.full_key, r.bare, r.raw_holder, r.owner_id,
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
         normalized_duplicate DESC, r.bare, r.kind, r.ref
"""


def fold_spelling(value: str | bytes | None) -> str | None:
    """Trim + ASCII A–Z translate only (the audit/preflight expression)."""
    text = _as_text(value)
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


def _as_text(value: str | bytes | None) -> str | None:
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


async def run_audit(conn: Any) -> dict:
    """Run the design audit SQL in REPEATABLE READ READ ONLY."""
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        isolation, read_only = await conn.fetchrow(
            "SELECT current_setting('transaction_isolation'), "
            "current_setting('transaction_read_only')"
        )
        rows = await conn.fetch(AUDIT_SQL)
        report = summarize_audit(rows)
        report["transaction"] = {
            "isolation": isolation,
            "read_only": read_only == "on",
        }
        return report


def summarize_audit(rows) -> dict:
    """Counts and families from the design audit. Spellings only, no memory values."""
    multi: dict[str, dict] = {}
    mixed: dict[str, dict] = {}
    unresolved: dict[str, dict] = {}
    nulls: dict[str, dict] = {}
    out_of_grammar: list[dict] = []
    kind_totals: dict[str, int] = {}

    for row in rows:
        kind = row["kind"]
        kind_totals[kind] = int(row["kind_total"])
        spelling = row["raw"]
        bare = row["bare"]
        if row["invalid"]:
            out_of_grammar.append({
                "kind": kind,
                "spelling": spelling,
                "full_key": row["full_key"],
            })
            continue
        if int(row["family_owners"] or 0) > 1:
            _add_spelling(multi, bare, spelling, kind, owners=int(row["family_owners"]))
        if row["family_mixed_holders"]:
            _add_spelling(mixed, bare, spelling, kind)
        if int(row["family_unresolved_holders"] or 0) > 0:
            _add_spelling(unresolved, bare, spelling, kind)
        if int(row["family_null_holders"] or 0) > 0:
            _add_spelling(nulls, bare, spelling, kind)

    return {
        "counts": {
            "rows": len(rows),
            "out_of_grammar": len(out_of_grammar),
            "null_holder_families": len(nulls),
            "unresolved_holder_families": len(unresolved),
            "mixed_holder_families": len(mixed),
            "multi_owner_families": len(multi),
            "by_kind": kind_totals,
        },
        "families": {
            "multi_owner": _family_list(multi),
            "mixed_holders": _family_list(mixed),
            "unresolved_holders": _family_list(unresolved),
            "null_holders": _family_list(nulls),
            "out_of_grammar": out_of_grammar,
        },
    }


def format_audit_text(report: dict) -> str:
    counts = report["counts"]
    families = report["families"]
    txn = report.get("transaction") or {}
    lines = [
        "Spelling audit"
        + (
            f" (isolation={txn.get('isolation')}, read_only={txn.get('read_only')})"
            if txn else ""
        ),
        "counts:",
        f"  rows: {counts['rows']}",
        f"  out_of_grammar: {counts['out_of_grammar']}",
        f"  null_holder_families: {counts['null_holder_families']}",
        f"  unresolved_holder_families: {counts['unresolved_holder_families']}",
        f"  mixed_holder_families: {counts['mixed_holder_families']}",
        f"  multi_owner_families: {counts['multi_owner_families']}",
    ]
    for kind, total in sorted(counts.get("by_kind", {}).items()):
        lines.append(f"  kind.{kind}: {total}")
    _emit_families(lines, "multi-owner families", families["multi_owner"])
    _emit_families(lines, "mixed-holder families", families["mixed_holders"])
    _emit_families(lines, "unresolved-holder families", families["unresolved_holders"])
    _emit_families(lines, "null-holder families", families["null_holders"])
    lines.append(f"out-of-grammar values ({len(families['out_of_grammar'])}):")
    if not families["out_of_grammar"]:
        lines.append("  (none)")
    else:
        for item in families["out_of_grammar"]:
            lines.append(f"  {item['kind']}: {item['spelling']}")
    return "\n".join(lines) + "\n"


def _add_spelling(store: dict, bare: str, spelling: str, kind: str, *, owners: int | None = None) -> dict:
    item = store.setdefault(bare, {"bare": bare, "spellings": [], "kinds": []})
    if owners is not None:
        item["owner_count"] = owners
    pair = {"kind": kind, "spelling": spelling}
    if pair not in item["spellings"]:
        item["spellings"].append(pair)
    return item


def _family_list(store: dict) -> list[dict]:
    return [store[key] for key in sorted(store)]


def _emit_families(lines: list[str], title: str, families: list[dict]) -> None:
    lines.append(f"{title} ({len(families)}):")
    if not families:
        lines.append("  (none)")
        return
    for family in families:
        spellings = ", ".join(
            f"{item['kind']}={item['spelling']}" for item in family["spellings"]
        )
        owners = family.get("owner_count")
        extra = f" owners={owners}" if owners is not None else ""
        lines.append(f"  {family['bare']}{extra}: {spellings}")
