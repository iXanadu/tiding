#!/usr/bin/env python3
"""Measure role-mail release readiness on synthetic loopback PostgreSQL only.

Run from a checkout with the server's Python environment. The script owns a
unique database, detached worktrees and loopback subprocesses, and removes them.
Use --beat-interval only for a labelled smoke run. The default matches the
bridge's 200-second presence cadence.
"""
import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import statistics
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

import asyncpg
import httpx

from health_usable import health_usable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from acceptance.driver import bridge_python

BASELINE = "05140e2"
NS = "fleet"
PROJECT = "rehearsal"
DB = {"host": "localhost", "port": 5433, "user": "engram", "password": ""}
INDEXES = {
    "role_mail_inbox_recipient": "recipient_role_occupancy_id",
    "role_mail_inbox_sent_occupancy": "sender_role_occupancy_id",
}
SERVER = """
import time
import asyncpg
import uvicorn
from server import db, main
from server.config import settings

original = main.init_pool
execute = asyncpg.Connection.execute
phase_sql = {db.SCHEMA_SQL: "schema_ms", db._render_migrate_sql(): "migration_sql_ms"}
timings = {}

async def timed_execute(connection, query, *args, **kwargs):
    phase = phase_sql.get(query)
    start = time.perf_counter()
    result = await execute(connection, query, *args, **kwargs)
    if phase:
        timings[phase] = 1000 * (time.perf_counter() - start)
    return result

async def measured():
    asyncpg.Connection.execute = timed_execute
    probe = await asyncpg.connect(dsn=settings.dsn)
    try:
        before = await probe.fetchval("SELECT pg_current_wal_lsn()::text")
        start = time.perf_counter()
        pool = await original()
        timings["migration_ms"] = 1000 * (time.perf_counter() - start)
        timings["migration_wal_bytes"] = int(await probe.fetchval(
            "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), $1::text::pg_lsn)", before))
        print("REHEARSAL_MIGRATION", __import__("json").dumps(timings), flush=True)
        return pool
    finally:
        asyncpg.Connection.execute = execute
        await probe.close()

main.init_pool = measured
uvicorn.run(main.app, host="127.0.0.1", port=int(__import__("sys").argv[1]),
            access_log=False, timeout_graceful_shutdown=3)
"""
BRIDGE = """
import asyncio, json, os, sys
from engram_mcp.client import MemoryClient
async def run():
    token, method, fields = json.load(sys.stdin)
    client = MemoryClient(os.environ["MEMORY_API_URL"], token)
    try:
        reply = await getattr(client, method)(**fields)
        print(json.dumps(reply))
    finally:
        await client.close()
asyncio.run(run())
"""
WATCHER = """
import os, sys
os.environ["MEMORY_API_TOKEN"] = sys.stdin.readline().strip()
from engram_mcp.inbox_wait import main
main()
"""


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True).strip()


@asynccontextmanager
async def connection(name, phase):
    conn = await asyncpg.connect(
        database=name, server_settings={"application_name": f"role-mail-rehearsal:{phase}"}, **DB,
    )
    try:
        yield conn
    finally:
        await conn.close()


@asynccontextmanager
async def database():
    name = "_".join(("engram", "test", "role", "release", uuid4().hex[:12]))
    async with connection("postgres", "create") as admin:
        if await admin.fetchval("SHOW port") != "5433":
            raise RuntimeError("Rehearsal requires the localhost test instance on port 5433")
        await admin.execute(f'CREATE DATABASE "{name}"')
    try:
        yield name
    finally:
        async with connection("postgres", "drop") as admin:
            await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def free_port(port):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        return sock.getsockname()[1]


def environment(**extra):
    return {"PATH": os.environ.get("PATH", os.defpath), "HF_HUB_OFFLINE": "1", **extra}


async def terminate(process):
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 10)
        except TimeoutError:
            process.kill()
            await process.wait()


class App:
    def __init__(self, db, port, directory, seats_dir, bridge_interpreter):
        self.directory = directory
        self.seats_dir = seats_dir
        self.bridge_interpreter = bridge_interpreter
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.token = "engram_" + secrets.token_urlsafe(32)
        self.db = db
        self.http = httpx.AsyncClient(base_url=self.url, timeout=20, trust_env=False)
        self.process = None
        self.migration_finished = asyncio.Event()

    async def boot(self, tree):
        await self.stop()
        self.migration_finished.clear()
        log_path = self.directory / f"server-{uuid4().hex}.log"
        env = environment(
            ENGRAM_DB_HOST=DB["host"], ENGRAM_DB_PORT="5433", ENGRAM_DB_USER=DB["user"],
            ENGRAM_DB_PASSWORD="", ENGRAM_DB_NAME=self.db, ENGRAM_DB_POOL_MAX_SIZE="4",
            ENGRAM_REQUIRE_AUTH="true", ENGRAM_API_TOKEN=self.token,
            ENGRAM_HOST="127.0.0.1", ENGRAM_STANDBY_MODE="false",
            ENGRAM_SESSION_KEYS="on", ENGRAM_SESSION_KEY_MINTS_PER_MINUTE="180",
            ENGRAM_INBOX_AUTHZ_MODE="enforce", ENGRAM_CLEANUP_ENABLED="false",
            ENGRAM_INBOX_JANITOR_ENABLED="false", ENGRAM_INBOX_AUTORESOLVE_ENABLED="false",
            ENGRAM_REQUEST_LOG_ENABLED="false",
        )
        start = perf_counter()
        with log_path.open("w") as log:
            self.process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", SERVER, str(self.port), cwd=tree, env=env, stdout=log, stderr=log,
            )
        async with asyncio.timeout(90):
            while True:
                if "REHEARSAL_MIGRATION " in log_path.read_text():
                    self.migration_finished.set()
                if self.process.returncode is not None:
                    raise RuntimeError("Server exited before health became ready")
                try:
                    response = await self.http.get("/health")
                    if health_usable(response.status_code, response.json()):
                        break
                except (httpx.TransportError, ValueError):
                    pass
                await asyncio.sleep(0.1)
        lines = log_path.read_text().splitlines()
        timings = next(json.loads(line.partition(" ")[2]) for line in lines
                       if line.startswith("REHEARSAL_MIGRATION "))
        return {
            "health": response.json(), "ready_ms": 1000 * (perf_counter() - start), **timings,
            "index_warning": any("Role mail index" in line and "is invalid" in line for line in lines),
            "reconciled_heads": next(
                (int(line.split("Role mail reconciliation cleared ")[1].split()[0])
                 for line in lines if "Role mail reconciliation cleared " in line), 0,
            ),
            "deferred_heads": next(
                (int(line.rsplit(" deferred ", 1)[1]) for line in lines
                 if "Role mail reconciliation cleared " in line and " deferred " in line), 0,
            ),
        }

    async def stop(self):
        if self.process:
            await terminate(self.process)
            self.process = None

    async def close(self):
        await self.stop()
        await self.http.aclose()

    async def request(self, method, path, token=None, status=200, **kwargs):
        response = await self.http.request(
            method, path, headers={"Authorization": f"Bearer {token or self.token}"}, **kwargs,
        )
        if response.status_code != status:
            detail = response.json().get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
            raise RuntimeError(f"{method} {path}: expected {status}, got {response.status_code} ({code})")
        return response.json()

    def bridge_env(self, tree):
        return environment(
            PYTHONPATH=str(tree / "integrations/claude-code/src"),
            MEMORY_API_URL=self.url, ENGRAM_STANDBY_API_URL="", PYTHONUNBUFFERED="1",
            ENGRAM_SEATS_DIR=str(self.seats_dir),
        )

    async def bridge(self, tree, token, method, **fields):
        proc = await asyncio.create_subprocess_exec(
            self.bridge_interpreter, "-c", BRIDGE, cwd=self.directory, env=self.bridge_env(tree),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate(json.dumps([token, method, fields]).encode()), 25,
            )
        finally:
            await terminate(proc)
        if proc.returncode:
            raise RuntimeError(f"Bridge method {method} failed")
        return json.loads(stdout)

    async def principal(self, name, admin=False):
        data = await self.request("POST", "/admin/principals", json={
            "name": name, "type": "agent", "is_admin": admin,
            "read_namespaces": [NS], "write_namespaces": [NS],
        })
        return data["raw_token"]


class Watch:
    def __init__(self, app, tree, seat, token, nonce):
        self.app, self.tree, self.seat, self.token, self.nonce = app, tree, seat, token, nonce
        self.process = None

    async def start(self):
        env = {**self.app.bridge_env(self.tree), "ENGRAM_SEAT_NONCE": self.nonce}
        self.process = await asyncio.create_subprocess_exec(
            self.app.bridge_interpreter, "-c", WATCHER, "--project-dir", str(self.app.directory),
            "--identity", self.seat, "--address", self.seat, "--claim", "--follow",
            "--poll-interval", "2", cwd=self.app.directory, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        self.process.stdin.write((self.token + "\n").encode())
        await self.process.stdin.drain()
        self.process.stdin.close()
        async with asyncio.timeout(25):
            while not await self.claim():
                if self.process.returncode is not None:
                    raise RuntimeError("Rehearsal watcher exited before holding its claim")
                await asyncio.sleep(0.1)

    async def claim(self):
        status = await self.app.request("GET", "/session/watch/status", self.token, params={"seat": self.seat})
        if not status.get("last_beat"):
            return None
        async with connection(self.app.db, "watch-claim") as conn:
            return await conn.fetchval(
                "SELECT metadata->>'nonce' FROM memories WHERE namespace = $1 AND scope = 'watch' AND key = $2",
                NS, f"watch/{self.seat}",
            )

    async def wake(self, label):
        start = perf_counter()
        message = await self.app.bridge(
            self.tree, self.app.token, "inbox_send", to=self.seat, body=label, subject=label, intent="action",
        )
        async with asyncio.timeout(25):
            while line := await self.process.stdout.readline():
                if label.encode() in line or message["id"].encode() in line:
                    return 1000 * (perf_counter() - start)
        raise RuntimeError("Watcher exited before expected wake")

    async def close(self):
        if self.process:
            await terminate(self.process)


async def seed(conn, messages, total):
    await conn.execute(
        """
        INSERT INTO principals (name, type, read_namespaces, write_namespaces)
        SELECT 'fixture-' || i, 'agent', ARRAY[$1], ARRAY[$1]
        FROM generate_series(1, 26 - (SELECT count(*)::int FROM principals)) AS s(i)
        """, NS,
    )
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, scope, user_id, project, value, metadata, created_at)
        SELECT $1, 'inbox/fixture-' || i, 'inbox', 'fixture-seat-' || (i % 503), NULL,
            repeat('Synthetic release discussion with a review decision. ', 1 + (i % 5)),
            jsonb_build_object('kind', 'inbox', 'from', 'fixture-' || (i % 25 + 1),
              'from_principal', 'fixture-' || (i % 25 + 1),
              'subject', 'Synthetic status ' || (i % 71), 'thread_id', 'fixture-thread-' || (i % 8500),
              'status', CASE WHEN i % 9 = 0 THEN 'open' ELSE 'resolved' END,
              'archived', i % 17 = 0, 'intent', CASE WHEN i % 7 = 0 THEN 'action' ELSE 'fyi' END,
              'read_by', CASE WHEN i % 9 = 0 THEN '[]'::jsonb
                              ELSE jsonb_build_array('fixture-seat-' || (i % 503)) END),
            now() - (i % 120) * interval '1 day'
        FROM generate_series(1, $2::int) s(i)
        """, NS, messages,
    )
    await conn.execute(
        """
        INSERT INTO seat_claimants (namespace, seat, project, claimant, host)
        SELECT $1, 'fixture-seat-' || i, $2, 'fixture-' || (i % 25 + 1), 'example-host'
        FROM generate_series(0, 502) s(i)
        """, NS, PROJECT,
    )
    await seed_seats(conn, 0, 26)
    existing = await conn.fetchval("SELECT count(*) FROM memories")
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, scope, user_id, value, metadata)
        SELECT $1, 'fixture-memory-' || i, 'shared', 'global',
               'Synthetic release reference number ' || i, jsonb_build_object('kind', 'fixture')
        FROM generate_series(1, $2::int) s(i)
        """, NS, total - existing,
    )
    await conn.execute("ANALYZE memories; ANALYZE seat_claimants")


async def seed_seats(conn, first, last):
    await conn.execute(
        """
        INSERT INTO memories (namespace, key, scope, user_id, project, value, metadata)
        SELECT $1, 'seat/fixture-seat-' || i, 'seat', 'global', $2, 'synthetic seat',
               jsonb_build_object('kind', 'seat', 'session_key', 'fixture-' || i,
                 'session_nonce', 'fixture-incarnation-' || i,
                 'claimant_principal', 'fixture-' || (i % 25 + 1), 'host', 'example-host')
        FROM generate_series($3::int, $4::int) s(i)
        """, NS, PROJECT, first, last,
    )


async def counts(conn):
    tables = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
    return {row[0]: await conn.fetchval('SELECT count(*) FROM public."' + row[0].replace('"', '""') + '"')
            for row in tables}


async def wal_delta(conn, start):
    return int(await conn.fetchval(
        "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), $1::text::pg_lsn)", str(start),
    ))


async def probe_insert(conn):
    start = perf_counter()
    await conn.execute(
        "INSERT INTO memories (namespace, key, value) VALUES ($1, $2, 'synthetic insert probe')",
        NS, f"rehearsal-probe-{uuid4().hex}",
    )
    return 1000 * (perf_counter() - start)


async def sample_inserts(name, action, *, index_pid=None, until=None):
    probe = await asyncpg.connect(database=name, **DB)
    values = []
    observed_locks = []
    done = asyncio.Event()

    async def sample():
        while not done.is_set() and not (until and until.is_set()):
            if index_pid:
                modes = await probe.fetch(
                    "SELECT DISTINCT mode FROM pg_locks WHERE pid = $1 "
                    "AND relation = 'public.memories'::regclass AND granted", index_pid,
                )
                if modes:
                    observed_locks.append((perf_counter(), [row["mode"] for row in modes]))
            values.append(await probe_insert(probe))
            await asyncio.sleep(0.005)

    task = asyncio.create_task(sample())
    try:
        result = await action()
    finally:
        done.set()
        await task
        await probe.close()
    metrics = {"probes": len(values), "max_insert_ms": max(values, default=0)}
    if observed_locks:
        metrics["observed_lock_span_ms"] = 1000 * (observed_locks[-1][0] - observed_locks[0][0])
        metrics["lock_modes"] = sorted({mode for _, modes in observed_locks for mode in modes})
    return result, metrics


async def index_rehearsal(conn, name, sql_path, results):
    script = sql_path.read_text()
    precheck, tail = script.split("$$;", 1)
    builds = [command.strip() for command in tail.split(";") if command.strip()]
    await conn.execute(precheck + "$$;")
    for (index, field), command in zip(INDEXES.items(), builds, strict=True):
        contender = await asyncpg.connect(database=name, **DB)
        try:
            # Model one original startup CREATE INDEX in isolation so its stall
            # can be attributed, rather than held across the whole startup txn.
            transaction = conn.transaction()
            await transaction.start()
            start = perf_counter()
            try:
                await conn.execute("LOCK TABLE memories IN SHARE MODE")
                stalled = asyncio.create_task(probe_insert(contender))
                await conn.execute(
                    f"CREATE INDEX {index} ON memories (namespace, (metadata->>'{field}')) "
                    f"WHERE scope = 'inbox' AND metadata->>'{field}' IS NOT NULL",
                )
            finally:
                await transaction.rollback()
            blocking = {"lock_ms": 1000 * (perf_counter() - start), "insert_ms": await stalled}
        finally:
            await contender.close()

        async def build():
            start = perf_counter()
            await conn.execute(command)
            return 1000 * (perf_counter() - start)

        start_lsn = await conn.fetchval("SELECT pg_current_wal_lsn()::text")
        elapsed, probes = await sample_inserts(name, build, index_pid=conn.get_server_pid())
        results[index] = {
            "original_startup_index_probe": blocking, "concurrent_elapsed_ms": elapsed,
            "concurrent_write_probe": probes, "concurrent_wal_bytes": await wal_delta(conn, start_lsn),
        }
    oids = await conn.fetch("SELECT indexrelid, indisvalid FROM pg_index JOIN pg_class ON oid = indexrelid "
                           "WHERE relname = ANY($1::text[]) ORDER BY indexrelid", list(INDEXES))
    for command in builds:
        await conn.execute(command)
    again = await conn.fetch("SELECT indexrelid, indisvalid FROM pg_index JOIN pg_class ON oid = indexrelid "
                            "WHERE relname = ANY($1::text[]) ORDER BY indexrelid", list(INDEXES))
    if oids != again or len(oids) != len(INDEXES) or not all(row["indisvalid"] for row in again):
        raise RuntimeError("Out-of-band indexes did not survive idempotence check")


def fields(slot):
    return {"session_key": slot, "session_nonce": uuid4().hex, "project": PROJECT, "provider": "example"}


async def force_overlap(app, conn, active):
    """Hold a seat row until the real renewal is observed waiting on it."""
    observer = await asyncpg.connect(database=app.db, **DB)
    transaction = conn.transaction()
    await transaction.start()
    renew = None
    try:
        await conn.fetchval(
            "SELECT id FROM memories WHERE namespace = $1 AND scope = 'seat' "
            "AND key = 'seat/' || $2 AND project = $3 FOR UPDATE", NS, active["seat"], PROJECT,
        )
        renew = asyncio.create_task(app.request(
            "POST", "/session/claim", active["token"], json=active["fields"],
        ))
        async with asyncio.timeout(10):
            while not await observer.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND $1 = ANY(pg_blocking_pids(pid)))",
                conn.get_server_pid(),
            ):
                if renew.done():
                    await renew
                    raise RuntimeError("Renewal finished without overlapping the seat write")
                await asyncio.sleep(0.01)
        start = perf_counter()
        await conn.execute(
            "UPDATE memories SET metadata = metadata || jsonb_build_object('rehearsal_beat_at', clock_timestamp()) "
            "WHERE namespace = $1 AND scope = 'seat' AND key = 'seat/' || $2 AND project = $3",
            NS, active["seat"], PROJECT,
        )
        beat_ms = 1000 * (perf_counter() - start)
    finally:
        await transaction.rollback()
        await observer.close()
    result = await asyncio.wait_for(renew, 15)
    if result["seat"] != active["seat"]:
        raise RuntimeError("Overlapping renewal changed seats")
    return {"renewal_wait_observed": True, "beat_ms_while_renewal_waited": beat_ms}


async def benchmark(app, machine, active, cadence, rounds, *, candidate_worker=None):
    targets = [f"fixture-seat-{number}" for number in range(39)] + [active["seat"]]
    if candidate_worker:
        targets[0] = candidate_worker
    costs, claims = [], 0
    schedule = perf_counter()
    async with asyncpg.create_pool(database=app.db, min_size=4, max_size=8, **DB) as pool:
        async def beat(seat):
            start = perf_counter()
            async with pool.acquire() as worker:
                result = await worker.execute(
                    """
                    UPDATE memories SET metadata = metadata || jsonb_build_object('rehearsal_beat_at', clock_timestamp())
                    WHERE namespace = $1 AND scope = 'seat' AND key = 'seat/' || $2 AND project = $3
                    """, NS, seat, PROJECT,
                )
            if result != "UPDATE 1":
                raise RuntimeError("Benchmark beat missed its seat")
            costs.append(1000 * (perf_counter() - start))

        for index in range(rounds):
            await asyncio.sleep(max(0, schedule + index * cadence - perf_counter()))
            # One exact renewal shares a seat row with a beat. A parallel
            # fresh claim exercises the allocation and durable claimant path.
            await asyncio.wait_for(asyncio.gather(
                *(beat(seat) for seat in targets),
                app.request("POST", "/session/claim", active["token"], json=active["fields"]),
                app.request("POST", "/session/claim", machine, json=fields(f"concurrent-{uuid4().hex[:8]}")),
            ), 30)
            claims += 2
    ordered = sorted(costs)
    return {
        "samples": len(costs), "claims": claims, "cadence_s": cadence, "pool_connections": 8,
        "role_bearing_targets": int(bool(candidate_worker)), "deadlocks": 0,
        "p50_ms": statistics.median(ordered),
        "p95_ms": ordered[(95 * len(ordered) + 99) // 100 - 1],
        "p99_ms": ordered[(99 * len(ordered) + 99) // 100 - 1],
    }


async def role_path(app, launcher, machine):
    async def grant(slot, role, ordinal):
        claim = fields(slot)
        preferred = f"{PROJECT}-example-{ordinal}"
        pending = await app.request("POST", "/session/credentials", machine, json=claim)
        response = await app.request("POST", "/session/claim", launcher, json={
            **claim, "preferred_seat": preferred, "assigned_by": "launcher",
            "assigned_role": role, "holder_key_name": pending["key_name"],
        })
        if response.get("assigned_role") != role or response["seat"] != preferred:
            raise RuntimeError("Launcher did not receive the accepted role echo")
        return claim, response["seat"], pending["raw_token"]

    predecessor, seat, _ = await grant("role-first", "pm", 90)
    sent = await app.request("POST", "/memory/send", json={"to": seat, "body": "Synthetic PM handoff"})
    await app.request("POST", "/session/death", machine, json={
        **predecessor, "seat": seat, "died_at": datetime.now(timezone.utc).isoformat(),
    })
    _, _, successor = await grant("role-next", "pm", 91)
    history = await app.request("POST", "/memory/role-history", successor, json={})
    if [item["body"] for item in history["items"]] != ["Synthetic PM handoff"]:
        raise RuntimeError("Wrong PM predecessor history")
    worker_fields, worker_seat, worker = await grant("role-worker", "worker", 92)
    denied = await app.request("POST", "/memory/role-history", worker, status=403, json={})
    if denied["detail"]["code"] != "role_history_disabled":
        raise RuntimeError("Wrong worker refusal")
    return (
        {"seat": worker_seat, "fields": worker_fields, "token": worker},
        {"seat": seat, "prior_message": sent["id"], "successor": successor},
    )


async def role_head(conn, seat):
    return await conn.fetchval(
        "SELECT role_occupancy_id FROM seat_claimants WHERE namespace = $1 AND project = $2 AND seat = $3",
        NS, PROJECT, seat,
    )


async def rollback_turnover(app, conn, machine, turnover):
    prior = await role_head(conn, turnover["seat"])
    if prior is None:
        raise RuntimeError("Missing original role head before turnover")
    reused = await app.request("POST", "/session/claim", machine, json={
        **fields("rollback-turnover"),
        "preferred_seat": turnover["seat"], "assigned_by": "launcher",
    })
    if reused["seat"] != turnover["seat"] or "assigned_role" in reused:
        raise RuntimeError("Rollback did not reuse the exact address as an ordinary claim")
    if await role_head(conn, turnover["seat"]) != prior:
        raise RuntimeError("Rollback did not preserve the legacy head fixture")


async def verify_turnover(app, conn, turnover):
    if await role_head(conn, turnover["seat"]) is not None:
        raise RuntimeError("Forward reconciliation kept an outdated role head")
    sent = await app.request("POST", "/memory/send", json={
        "to": turnover["seat"], "body": "Synthetic mail to the replacement",
    })
    stamped = await conn.fetchval(
        "SELECT metadata->>'recipient_role_occupancy_id' FROM memories "
        "WHERE namespace = $1 AND scope = 'inbox' AND key = $2",
        NS, sent["id"],
    )
    if stamped is not None:
        raise RuntimeError("Replacement mail acquired an outdated role stamp")
    history = await app.request("POST", "/memory/role-history", turnover["successor"], json={})
    if [item["id"] for item in history["items"]] != [turnover["prior_message"]]:
        raise RuntimeError("Expected the original stamped transcript only")


def worktree(stack, directory, ref):
    tree = directory / ref[:7]
    git("worktree", "add", "--detach", str(tree), ref)
    stack.callback(git, "worktree", "remove", "--force", str(tree))
    return tree


async def beat_report(report, label, app, machine, active, args, *, candidate_worker=None):
    report[label] = await benchmark(
        app, machine, active, args.beat_interval, args.rounds, candidate_worker=candidate_worker,
    )
    async with connection(app.db, f"{label}-count") as conn:
        report[label]["database_seat_rows"] = await conn.fetchval(
            "SELECT count(*) FROM memories WHERE scope = 'seat'",
        )


async def run(args, report):
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    async with AsyncExitStack() as stack:
        directory = Path(stack.enter_context(TemporaryDirectory(prefix="role-mail-rehearsal-")))
        baseline = worktree(stack, directory, git("rev-parse", BASELINE))
        candidate_ref = git("rev-parse", args.candidate) if args.candidate != "WORKTREE" else "worktree-smoke"
        candidate = ROOT if args.candidate == "WORKTREE" else worktree(stack, directory, candidate_ref)
        report.update(baseline=git("rev-parse", BASELINE), candidate=candidate_ref)
        name = await stack.enter_async_context(database())
        port = free_port(args.port)
        seats_dir = directory / "seats"
        seats_dir.mkdir(mode=0o700)
        app = App(name, port, directory, seats_dir, bridge_python())
        stack.push_async_callback(app.close)
        report.update(port=port, scratch_database=name, phase="baseline_boot")
        print("Booting baseline", file=sys.stderr, flush=True)
        report["old_boot"] = await app.boot(baseline)
        machine = await app.principal("rehearsal-machine")
        launcher = await app.principal("rehearsal-launcher")
        report["phase"] = "seed"
        async with connection(name, "seed") as conn:
            await seed(conn, args.inbox_rows, args.rows)
            report["seed_counts"] = await counts(conn)

        async def start_watch(tree, slot):
            claim = fields(slot)
            granted = await app.bridge(tree, machine, "session_claim", **claim)
            if "assigned_role" in granted or "raw_token" not in granted:
                raise RuntimeError("Expected an ordinary session-bound claim")
            watch = Watch(app, tree, granted["seat"], granted["raw_token"], claim["session_nonce"])
            stack.push_async_callback(watch.close)
            await watch.start()
            return watch, {"token": granted["raw_token"], "seat": granted["seat"], "fields": claim}

        report["phase"] = "baseline_bridge"
        print("Exercising baseline bridge and watcher", file=sys.stderr, flush=True)
        original, active = await start_watch(baseline, "continuity")
        first_claim = await original.claim()
        report["initial_wake_ms"] = await original.wake("initial-wake")
        report["phase"] = "baseline_beats"
        async with connection(name, "baseline-overlap") as conn:
            await seed_seats(conn, 27, 38)
            report["old_lock_overlap"] = await force_overlap(app, conn, active)
        await beat_report(report, "old_beats", app, machine, active, args)

        report["phase"] = "index_builds"
        print("Measuring inbox index builds", file=sys.stderr, flush=True)
        report["index_builds"] = {}
        async with connection(name, "index-builds") as conn:
            await index_rehearsal(conn, name, candidate / "scripts/role-mail-indexes.sql", report["index_builds"])
            report["before_migration"] = await counts(conn)

        report["phase"] = "upgrade"
        print("Booting candidate and probing migration", file=sys.stderr, flush=True)
        await app.stop()
        app.migration_finished.clear()
        report["candidate_boot"], report["migration_insert_probe"] = await sample_inserts(
            name, lambda: app.boot(candidate), until=app.migration_finished,
        )
        if not report["migration_insert_probe"]["probes"]:
            raise RuntimeError("No live INSERT samples were collected during candidate startup")
        async with connection(name, "after-migration") as conn:
            report["after_migration"] = await counts(conn)
        if await original.claim() != first_claim:
            raise RuntimeError("Original watcher claim changed during upgrade")
        report["upgrade_wake_ms"] = await original.wake("upgrade-wake")

        report["phase"] = "candidate_bridges_and_role"
        for tree, label in ((candidate, "current"), (baseline, "old")):
            watch, _ = await start_watch(tree, label + "-bridge")
            report[label + "_bridge_wake_ms"] = await watch.wake(label + "-bridge-wake")
            await watch.close()
        await app.request("PATCH", "/admin/principals/rehearsal-launcher", json={"assign_roles": True})
        worker, turnover = await role_path(app, launcher, machine)
        report["role_path"] = "accepted echo, certified history and exact worker refusal"

        report["phase"] = "candidate_beats"
        async with connection(name, "candidate-overlap") as conn:
            report["candidate_lock_overlap"] = await force_overlap(app, conn, worker)
        await beat_report(report, "candidate_beats", app, machine, active, args, candidate_worker=worker["seat"])

        # Leave the earlier envelope open during the concurrent claims so
        # the allocator parks its original address until the turnover step.
        await app.request(
            "POST", f"/memory/inbox/{turnover['prior_message']}/resolve",
            json={"reader_identity": turnover["seat"]},
        )
        async with connection(name, "pre-rollback") as conn:
            if await role_head(conn, turnover["seat"]) is None:
                raise RuntimeError("Role head disappeared before rollback")

        report["phase"] = "rollback"
        print("Exercising rollback and return to candidate", file=sys.stderr, flush=True)
        report["rollback_boot"] = await app.boot(baseline)
        if await original.claim() != first_claim:
            raise RuntimeError("Original watcher claim changed during rollback")
        report["rollback_wake_ms"] = await original.wake("rollback-wake")
        async with connection(name, "rollback-turnover") as conn:
            await rollback_turnover(app, conn, machine, turnover)

        report["phase"] = "forward"
        report["forward_boot"] = await app.boot(candidate)
        if await original.claim() != first_claim:
            raise RuntimeError("Original watcher claim changed during return to candidate")
        report["forward_wake_ms"] = await original.wake("forward-wake")
        async with connection(name, "verify-turnover") as conn:
            await verify_turnover(app, conn, turnover)
        report["rollback_turnover"] = "ordinary replacement held the address, prior transcript retained"
        report["phase"] = "cleanup"
    report["phase"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--port", type=int, default=8930, help="loopback port, 0 selects a free port")
    parser.add_argument("--rows", type=int, default=217000)
    parser.add_argument("--inbox-rows", type=int, default=142000)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--beat-interval", type=float, default=200)
    args = parser.parse_args()
    if args.rows < args.inbox_rows + 100 or args.inbox_rows < 1 or args.rounds < 2 or args.beat_interval < 0:
        parser.error("invalid row counts or beat schedule")
    report = {"phase": "setup"}
    try:
        asyncio.run(run(args, report))
    except BaseException as exc:
        report["error"] = {"type": type(exc).__name__, "message": str(exc)}
        raise
    finally:
        print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
