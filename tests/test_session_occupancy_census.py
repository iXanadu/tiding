"""Exercise the census CLI and queries against the current server schema."""

from collections import Counter
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID

import asyncpg
import pytest
import pytest_asyncio

from acceptance._pg_guard import pg_port_error
from conftest import TEST_DB_NAME, _ensure_test_db_exists
from server.config import settings
from server.db import SCHEMA_SQL, _render_migrate_sql


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "session-occupancy-census.py"
SPEC = importlib.util.spec_from_file_location("session_occupancy_census", SCRIPT)
census = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(census)

NS = "sample"
ALICE = UUID(int=1)
BOB = UUID(int=2)
PARENT = UUID(int=3)
INACTIVE_PARENT = UUID(int=4)
CONFIDENTIAL = "fixture text that must never be reported"
TABLES = ("memories", "principals", "principal_keys", "seat_claimants",
          "seat_homes", "project_aliases", "audit_log")


@pytest_asyncio.fixture(scope="module")
async def database():
    assert not (error := pg_port_error(settings, missing_port="Set ENGRAM_TEST_DB_PORT")), error
    with pytest.MonkeyPatch.context() as monkeypatch:
        for field in ("host", "port", "user", "password"):
            value = getattr(settings, f"test_db_{field}")
            if value is not None:
                monkeypatch.setattr(settings, f"db_{field}", value)
        await _ensure_test_db_exists()

        conn = await asyncpg.connect(
            host=settings.db_host, port=settings.db_port, user=settings.db_user,
            password=settings.db_password or None, database=TEST_DB_NAME,
        )
        try:
            async with conn.transaction():
                await conn.execute(SCHEMA_SQL)
                await conn.execute(_render_migrate_sql())
            yield conn
        finally:
            await conn.close()


@pytest_asyncio.fixture(scope="module")
async def evidence(database):
    conn = database
    refs = {}
    await conn.execute(
        "INSERT INTO principals (id,name,type) VALUES ($1,'alice','agent'), ($2,'bob','agent')",
        ALICE, BOB,
    )
    await conn.execute(
        """INSERT INTO principal_keys (id, principal_id, name, token_hash, active)
           VALUES ($1,$2,'host',$3,true), ($4,$2,'old-host',$3,false)""",
        PARENT, ALICE, CONFIDENTIAL, INACTIVE_PARENT,
    )
    await conn.execute("""
        INSERT INTO project_aliases (old_name, new_name)
        VALUES ('old','middle'), ('middle','current'), ('loop-a','loop-b'), ('loop-b','loop-a')
    """)

    async def memory(label, scope, key, project, metadata=None, user="global", namespace=NS):
        record_id = await conn.fetchval("""
            INSERT INTO memories (namespace, key, value, scope, user_id, project, metadata)
            VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb) RETURNING id
        """, namespace, key, CONFIDENTIAL, scope, user, project, json.dumps(metadata))
        refs[label] = "memories", record_id

    async def seat(label, project="current", *, address=None, slot=None, nonce="incarnation",
                   holder=str(ALICE), **extra):
        await memory(label, "seat", f"seat/{address or label}", project, {
            "session_key": label if slot is None else slot, "session_nonce": nonce,
            "claimant_principal_id": holder, **extra,
        })

    async def child(label, number, slot, *, address=None, nonce="incarnation",
                    active=True, claimed=True):
        child_id = UUID(int=number)
        await conn.execute("""
            INSERT INTO principal_keys
                (id, principal_id, name, token_hash, active, kind, parent_key_id,
                 bound_project, bound_session_key, bound_seat, bound_nonce, claimed_at)
            VALUES ($1,$2,$3,$4,$5,'session',$6,'current',$7,$8,$9,
                    CASE WHEN $10 THEN now() END)
        """, child_id, ALICE, label, CONFIDENTIAL, active, PARENT, slot,
            address or (slot if claimed else None), nonce, claimed)
        refs[label] = "principal_keys", str(child_id)
        return str(child_id)

    await seat("clean")
    await seat("stamp", death_certified=True, death_certified_nonce="incarnation",
               death_certified_at="2025-01-01", superseded_nonces=["earlier", "earlier"])
    await seat("stamp-old", nonce=None, death_certified=True)
    await seat("old-seat", "old", address="alias-seat", slot="alias-slot",
               superseded_nonces=["shared-history"])
    await seat("new-seat", address="alias-seat", slot="alias-slot",
               superseded_nonces=["shared-history"])
    await seat("extra-slot", "old", slot="alias-slot")
    await seat("loop", "loop-a", superseded_nonces=["stranded"])
    await seat("missing-project", None)
    await seat("parked-projection", slot="", nonce=None)
    await seat("incomplete-slot", slot="", nonce="uncertain")
    await seat("name-only", holder=None, claimant_principal="alice")
    await seat("unknown", holder=None)
    await seat("unknown-name", holder=None, claimant_principal="former-holder")
    await seat("bad-holder", holder="malformed")
    await seat("conflict", claimant_principal="bob")
    await seat("parent-missing", session_parent_key_id="malformed")
    await seat("parent-inactive", session_parent_key_id=str(INACTIVE_PARENT))
    await seat("parent-only", session_parent_key_id=str(PARENT))
    await seat("child-missing", session_parent_key_id=str(PARENT),
               session_credential_id="malformed")
    inactive = await child("inactive-key", 21, "inactive", active=False)
    await seat("inactive", session_parent_key_id=str(PARENT), session_credential_id=inactive)
    wrong = await child("wrong-key", 22, "mismatch", nonce="old-incarnation")
    await seat("mismatch", session_parent_key_id=str(PARENT), session_credential_id=wrong)
    eligible = await child("eligible-key", 23, "eligible")
    await seat("eligible", session_parent_key_id=str(PARENT), session_credential_id=eligible)
    excluded = await child("excluded-key", 24, "excluded")
    await seat("excluded", session_parent_key_id=str(PARENT), session_credential_id=excluded)
    pending = await child("pending-key", 25, "pending", address="pending", claimed=False)
    await seat("pending", session_parent_key_id=str(PARENT), session_credential_id=pending)
    await child("orphan-key", 26, "orphan")
    await child("inactive-orphan-key", 27, "inactive-orphan", active=False)

    claimants = (
        ("mailed", "current"), ("mailed", "elsewhere"), ("flat", "current"),
        ("unattributed", "current"), ("archived", "current"), ("closed", "current"),
    )
    for address, project in claimants:
        await conn.execute(
            "INSERT INTO seat_claimants (namespace,seat,project,claimant) VALUES ($1,$2,$3,'alice')",
            NS, address, project,
        )
        refs[f"{address}/{project}"] = "seat_claimants", [project, address]
    await conn.execute("INSERT INTO seat_homes (namespace,seat,project) VALUES ($1,'flat','current'), ($1,'mailed','elsewhere')", NS)
    await memory("open-mail", "inbox", "inbox/open", "current", {}, user="mailed")
    await memory("flat-mail", "inbox", "inbox/flat", None, {}, user="flat")
    await memory("unknown-mail", "inbox", "inbox/unknown", None, {}, user="unattributed")
    await memory("archived-mail", "inbox", "inbox/archived", "current",
                 {"archived": True}, user="archived")
    await memory("closed-mail", "inbox", "inbox/closed", "current",
                 {"status": "resolved"}, user="closed")

    await memory("presence-current", "presence", "presence/clean", "elsewhere",
                 {"sessions": {"incarnation": {}, "stray": {}}}, user="current")
    await memory("presence-only", "presence", "presence/clean", "current",
                 {"sessions": {"orphan": {}}}, user="elsewhere")
    await memory("presence-malformed", "presence", "presence/unknown", None,
                 {"sessions": ["broken"]}, user="current")
    await memory("certificate", "death", "death/stamp", "current", {
        "seat": "stamp", "session_key": "stamp", "session_nonce": "incarnation",
        "died_at": "2025-01-01", "certified_by": "alice",
    })
    await memory("certificate-legacy", "death", "death/old-seat|time", "current", {
        "seat": "old-seat",
    })
    await memory("other-namespace", "seat", "seat/clean", "current", namespace="other")
    return refs


def cli(*args):
    env = os.environ.copy()
    for key in ("HOST", "PORT", "USER", "PASSWORD", "NAME"):
        value = TEST_DB_NAME if key == "NAME" else str(getattr(settings, f"db_{key.lower()}"))
        env[f"TIDING_DB_{key}"] = value
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env,
                          capture_output=True, text=True, timeout=20)


async def contents(conn):
    return {
        table: await conn.fetchval(f"""
            SELECT jsonb_build_object('count', count(*),
                   'rows', jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t))) FROM {table} t
        """) for table in TABLES
    }


def parse_text_rows(output):
    _, _, body = output.partition("Evidence rows (")
    decoder = json.JSONDecoder()
    result = []
    for line in body.splitlines()[1:]:
        row = {}
        while line.strip():
            key, _, value = line.strip().partition("=")
            row[key], end = decoder.raw_decode(value)
            line = value[end:]
        result.append(row)
    return result


async def test_census_categories_and_rows(database, evidence):
    before = await contents(database)
    opts = ("--namespace", NS, "--session-keys", "on", "--session-keys-scope",
            "alice/host#eligible,alice/host#inactive,alice/host#mismatch,alice/host#pending,"
            "alice/old-host,alice/host#parent-only,alice/host#child-missing")
    json_run = cli(*opts, "--json")
    text_run = cli(*opts)
    assert json_run.returncode == text_run.returncode == 0, (json_run.stderr, text_run.stderr)
    report = json.loads(json_run.stdout)
    assert CONFIDENTIAL not in json_run.stdout + text_run.stdout
    assert await contents(database) == before
    assert parse_text_rows(text_run.stdout) == report["rows"]

    expected = {
        "clean": "held",
        "stamp": "held",
        "stamp-old": "held",
        "old-seat": "quarantine",
        "new-seat": "quarantine",
        "extra-slot": "quarantine",
        "loop": "quarantine_activation_blocked",
        "missing-project": "quarantine_activation_blocked",
        "parked-projection": "parked_projection_only",
        "incomplete-slot": "quarantine_activation_blocked",
        "name-only": "quarantine",
        "unknown": "quarantine",
        "unknown-name": "quarantine",
        "bad-holder": "quarantine",
        "conflict": "quarantine",
        "parent-missing": "held_binding_review",
        "parent-inactive": "held_binding_review",
        "parent-only": "held_binding_review",
        "child-missing": "held_binding_review",
        "inactive": "held_binding_review",
        "mismatch": "quarantine",
        "eligible": "held",
        "excluded": "held_out_of_scope",
        "pending": "quarantine",
        "pending-key": "pending_no_ownership",
        "wrong-key": "binding_review",
        "orphan-key": "binding_review",
        "inactive-orphan-key": "binding_review",
        "mailed/current": "mailbox_fence_only",
        "mailed/elsewhere": "history_only",
        "flat/current": "mailbox_fence_only",
        "unattributed/current": "history_only",
        "archived/current": "history_only",
        "closed/current": "history_only",
        "presence-current": "observation_only",
        "presence-only": "observation_only",
        "presence-malformed": "observation_only",
        "certificate": "diagnostic_only",
        "certificate-legacy": "diagnostic_only",
    }
    refs = {(table, tuple(ref) if isinstance(ref, list) else ref): label
            for label, (table, ref) in evidence.items()}
    rows = {
        refs[row["table"], tuple(row["ref"]) if isinstance(row["ref"], list) else row["ref"]]: row
        for row in report["rows"]
    }
    assert len(report["rows"]) == len(rows) == len(expected) == 39
    assert {label: row["disposition"] for label, row in rows.items()} == expected
    assert report["disposition_counts"] == dict(Counter(expected.values()))
    assert all(row["namespace"] == NS for row in rows.values())
    assert rows["clean"]["holder"] == rows["name-only"]["holder"] == str(ALICE)
    assert rows["unknown"]["holder"] is None
    assert rows["conflict"]["holder"] == rows["unknown-name"]["holder"] == "unresolved"
    assert rows["mailed/current"]["project"] == "current"
    assert rows["mailed/current"]["seat"] == rows["mailed/elsewhere"]["seat"] == "mailed"
    assert rows["eligible"]["selector_match"] is True
    assert rows["excluded"]["selector_match"] is False
    assert rows["certificate"]["holder"] == str(ALICE)

    categories = {
        "active_claimed_without_exact_projection": "wrong-key orphan-key",
        "active_pending_child": "pending-key",
        "alias_collapsed_seat": "old-seat new-seat",
        "alias_collapsed_slot": "old-seat new-seat extra-slot",
        "alias_cycle": "loop",
        "alias_unresolved": "loop",
        "binding_mismatch_or_holder_unresolved": "mismatch",
        "child_absent_or_malformed": "child-missing",
        "claimant_only": "mailed/current mailed/elsewhere flat/current unattributed/current archived/current closed/current",
        "claimant_only_parked_by_mail": "mailed/current flat/current",
        "diagnostic_death_certificate": "certificate certificate-legacy",
        "duplicate_held_seat": "old-seat new-seat",
        "duplicate_held_slot": "old-seat new-seat extra-slot",
        "exact_active_claimed_child": "eligible excluded",
        "exact_inactive_child": "inactive",
        "exact_nonce_death_stamp": "stamp",
        "heartbeat_nonces": "presence-current presence-only",
        "heartbeat_nonces_without_projection": "presence-current presence-only",
        "holder_id_resolves": "clean stamp stamp-old old-seat new-seat extra-slot loop missing-project parked-projection incomplete-slot parent-missing parent-inactive parent-only child-missing inactive mismatch eligible excluded pending",
        "holder_id_unresolved_or_conflicting": "bad-holder conflict",
        "holder_name_unresolved": "unknown-name",
        "legacy_certificate_matches_current_tuple": "certificate",
        "legacy_certificate_requires_recovery": "certificate-legacy",
        "legacy_death_certificate": "certificate certificate-legacy",
        "legacy_death_stamp": "stamp stamp-old",
        "legacy_death_stamp_requires_recovery": "stamp-old",
        "missing_stored_project": "missing-project",
        "name_only_holder_resolves": "name-only",
        "no_current_slot_recorded": "parked-projection incomplete-slot",
        "nonce_missing": "stamp-old parked-projection",
        "orphan_claimed_child": "wrong-key orphan-key inactive-orphan-key",
        "out_of_scope_bound_generation": "excluded",
        "parent_absent_or_malformed": "parent-missing",
        "parent_inactive": "parent-inactive",
        "parent_marker_only": "parent-inactive parent-only",
        "presence": "presence-current presence-only presence-malformed",
        "presence_only": "presence-only",
        "referenced_pending_child": "pending",
        "shared_nonce_reservation": "old-seat new-seat extra-slot",
        "shared_stored_slot": "old-seat extra-slot",
        "superseded_nonces": "stamp old-seat new-seat loop",
        "trusted_death_certificate": "",
        "unbound": "clean stamp stamp-old old-seat new-seat extra-slot loop missing-project parked-projection incomplete-slot name-only unknown unknown-name bad-holder conflict",
        "unbounded_nonce_history": "loop missing-project incomplete-slot",
        "unknown_holder": "unknown",
    }
    assert len(categories) == 45
    # Assert both inclusion and exclusion for each category, even zero-count categories.
    assert report["counts"] == {category: len(labels.split()) for category, labels in categories.items()}
    for category, labels in categories.items():
        assert {label for label, row in rows.items() if category in row["categories"]} == set(labels.split()), category
    assert report["group_counts"] == {
        "duplicate_held_seat": 1, "duplicate_held_slot": 1, "alias_collapsed_seat": 1,
        "alias_collapsed_slot": 1, "alias_cycle_projects": 1, "shared_stored_slot": 1,
        "alias_unresolved_projects": 1, "shared_nonce_reservation": 2,
    }
    assert report["nonce_counts"] == {
        "heartbeat_nonce_count": 3, "unmatched_heartbeat_nonce_count": 2,
        "superseded_nonce_count": 4,
    }


async def test_proposed_alias_and_policy(database, evidence):
    snapshot = await census.fetch_snapshot(database, NS, 12_000, 900)
    policy = settings.model_copy(update={"session_keys": "off"})
    result = census.report(snapshot, NS, policy, {"middle": "", "loop-b": "current"})
    assert result["group_counts"]["alias_collapsed_slot"] == 0
    assert result["group_counts"]["duplicate_held_slot"] == 1
    assert result["counts"]["alias_cycle"] == 0
    assert result["counts"]["out_of_scope_bound_generation"] == 9
    assert result["group_counts"]["alias_collapsed_seat"] == 0
    assert await database.fetchval("SELECT new_name FROM project_aliases WHERE old_name = 'middle'") == "current"


async def test_snapshot_uses_read_only_repeatable_read(database):
    checks = []

    class ObserveFetch:
        transaction = database.transaction
        execute = database.execute

        async def fetch(self, sql, *args):
            assert database.is_in_transaction()
            assert await database.fetchval("SHOW transaction_read_only") == "on"
            assert await database.fetchval("SHOW transaction_isolation") == "repeatable read"
            assert await database.fetchval("SHOW statement_timeout") == "1234ms"
            assert await database.fetchval("SHOW lock_timeout") == "987ms"
            with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
                async with database.transaction():
                    await database.execute("DELETE FROM memories WHERE false")
            checks.append(sql)
            return await database.fetch(sql, *args)

    await census.fetch_snapshot(ObserveFetch(), NS, 1234, 987)
    assert len(checks) == 7
    assert checks[:4] == list(census.SNAPSHOT.values())
    assert not database.is_in_transaction()


@pytest.mark.parametrize("option", ("--statement-timeout-ms", "--lock-timeout-ms"))
@pytest.mark.parametrize("timeout", ("0", "-1"))
def test_rejects_nonpositive_timeouts(option, timeout):
    result = cli(option, timeout)
    assert result.returncode == 3
    assert option in result.stderr
    assert result.stdout == ""
