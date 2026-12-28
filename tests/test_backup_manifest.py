"""Exercise the backup script against two private, disposable databases."""

import asyncio
import os
import shutil
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from server.db import SCHEMA_SQL, _render_migrate_sql

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/backup-db.sh"


@pytest.fixture
async def databases(tmp_path, monkeypatch):
    host = os.getenv("ENGRAM_TEST_DB_HOST")
    port = os.getenv("ENGRAM_TEST_DB_PORT")
    user = os.getenv("ENGRAM_TEST_DB_USER")
    if (host, port, user) != ("localhost", "5433", "engram"):
        pytest.skip("requires the local disposable Postgres instance")
    if not (shutil.which("pg_dump") and shutil.which("pg_restore")):
        bindir = "/opt/homebrew/opt/postgresql@17/bin"
        if not (shutil.which("pg_dump", path=bindir) and shutil.which("pg_restore", path=bindir)):
            pytest.skip("requires pg_dump and pg_restore")
        monkeypatch.setenv("PATH", bindir, prepend=os.pathsep)
    for key, value in (("PGHOST", host), ("PGPORT", port), ("PGUSER", user)):
        monkeypatch.setenv(key, value)

    scratch = tmp_path / "scratch space"
    scratch.mkdir()
    monkeypatch.setenv("TMPDIR", str(scratch))
    source = f"engram_bm_{uuid4().hex}"
    target = source + "_restore"
    (tmp_path / "env").write_text(
        f"ENGRAM_DB_HOST={host}\nENGRAM_DB_PORT={port}\n"
        f"ENGRAM_DB_USER={user}\nENGRAM_DB_NAME={source}\n"
    )
    async with AsyncExitStack() as stack:
        admin = await asyncpg.connect(database="postgres")
        stack.push_async_callback(admin.close)
        for name in (source, target):
            await admin.execute(f"CREATE DATABASE {name}")
            stack.push_async_callback(admin.execute, f"DROP DATABASE {name}")
        writer = await asyncpg.connect(database=source)
        stack.push_async_callback(writer.close)
        await writer.execute(SCHEMA_SQL)
        await writer.execute(_render_migrate_sql())
        await writer.execute("""
            INSERT INTO memories(namespace, key, value, embedding)
            VALUES ('test', 'inbox/old', E'line\\nnext', array_fill(1::real, ARRAY[768])),
                   ('test', 'other', 'plain', NULL);
            INSERT INTO memories(namespace, key, scope, user_id, project, value, owner, metadata)
            VALUES ('test', 'wip/current', 'working', '["writer","pm",1]', 'example',
                    'working value', 'author', '{"status":"superseded"}');
            WITH p AS (INSERT INTO principals(name, type) VALUES ('old', 'agent') RETURNING id)
            INSERT INTO principal_aliases(principal_id, alias, source) SELECT id, 'old', 'test' FROM p;
        """)
        yield admin, writer, source, target
        assert not list(scratch.iterdir())


async def wait_for_dump_disconnect(admin, source, writer_pid):
    async with asyncio.timeout(5):
        while await admin.fetchval(
            "SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname=$1 AND pid<>$2)",
            source, writer_pid,
        ):
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("outcome", ["restore", "cancel_dump", "terminate_script"])
async def test_backup_manifest(databases, tmp_path, outcome):
    admin, writer, source, target = databases
    sessions = "SELECT pid FROM pg_stat_activity WHERE datname=$1 AND pid<>$2"
    args = (source, writer.get_server_pid())
    async with writer.transaction():
        # pg_dump requests ACCESS SHARE after acquiring its snapshot.
        await writer.execute("LOCK TABLE memories IN ACCESS EXCLUSIVE MODE")
        backup = await asyncio.create_subprocess_exec(
            "/bin/bash", SCRIPT, "--env-file", tmp_path / "env", "--out-dir", tmp_path,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(10):
                while not (pid := await admin.fetchval(
                    sessions + " AND application_name='pg_dump' AND wait_event_type='Lock'", *args
                )):
                    assert backup.returncode is None
                    await asyncio.sleep(0.02)
            (private,) = Path(os.environ["TMPDIR"]).iterdir()
            assert private.is_dir() and private.stat().st_mode & 0o077 == 0
            if outcome == "cancel_dump":
                assert await admin.fetchval("SELECT pg_cancel_backend($1)", pid)
            elif outcome == "terminate_script":
                backup.terminate()
                await asyncio.wait_for(backup.wait(), 5)
                await wait_for_dump_disconnect(admin, *args)
            else:
                await writer.execute("""
                    DELETE FROM memories WHERE key='inbox/old';
                    DELETE FROM principals WHERE name='old';
                    INSERT INTO memories(namespace, key, value, embedding)
                    SELECT 'test', 'inbox/' || i, 'new', array_fill(1::real, ARRAY[768])
                    FROM generate_series(1, 2) i;
                    WITH p AS (INSERT INTO principals(name, type)
                               VALUES ('a','agent'), ('b','agent') RETURNING id, name)
                    INSERT INTO principal_aliases(principal_id, alias, source)
                    SELECT id, name, 'test' FROM p;
                """)
        except BaseException:
            if backup.returncode is None:
                backup.kill()
            await backup.wait()
            raise

    stdout, _ = await asyncio.wait_for(backup.communicate(), 30)
    await wait_for_dump_disconnect(admin, *args)
    if outcome != "restore":
        assert backup.returncode == (143 if outcome == "terminate_script" else 1)
        assert not list(tmp_path.glob("*.dump"))
        return

    assert backup.returncode == 0
    dump = Path(stdout.decode().splitlines()[-1])
    restore = await asyncio.create_subprocess_exec(
        "/bin/bash", SCRIPT.with_name("restore-db.sh"), "--env-file", tmp_path / "env",
        "--file", dump, "--into", target,
    )
    assert await restore.wait() == 0
    restored = await asyncpg.connect(database=target)
    try:
        counts = await restored.fetchrow("""
            SELECT count(*) AS memories_total,
                   count(*) FILTER (WHERE key LIKE 'inbox/%') AS memories_inbox,
                   count(embedding) AS memories_embedded,
                   (SELECT count(*) FROM principals) AS principals,
                   (SELECT count(*) FROM principal_aliases) AS principal_aliases
            FROM memories
        """)
        working = await restored.fetchrow("""
            SELECT value, user_id, project, owner, metadata->>'status' AS status
            FROM memories WHERE scope = 'working' AND key = 'wip/current'
        """)
        assert tuple(working) == (
            "working value", '["writer","pm",1]', "example", "author", "superseded",
        )
    finally:
        await restored.close()
    lines = dump.with_suffix(".manifest").read_text().splitlines()
    manifest = dict(line.split("=", 1) for line in lines if not line.startswith("#"))
    assert manifest == {
        "dump_file": dump.name,
        "captured_utc": dump.stem.removeprefix("engram-"),
        "source_db": f"{source}@localhost:5433",
        **{key: str(value) for key, value in counts.items()},
    }


@pytest.mark.parametrize("failure", ["unrecognized_columns", "truncated_copy"])
async def test_count_failure_keeps_dump_without_manifest(databases, tmp_path, monkeypatch, failure):
    admin, writer, source, _ = databases
    if failure == "unrecognized_columns":
        await writer.execute("ALTER TABLE memories RENAME embedding TO old_embedding")
    else:
        wrapper = tmp_path / "pg_restore"
        wrapper.write_text("""#!/bin/bash
PATH=${PATH#*:}
if [[ $1 != --data-only ]]; then exec pg_restore "$@"; fi
pg_restore "$@" | awk '{ print } /^COPY / && ++blocks == 3 { exit }'
""")
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    old = tmp_path / "engram-old.dump"
    old.touch()
    os.utime(old, (1, 1))
    old.with_suffix(".manifest").touch()
    backup = await asyncio.create_subprocess_exec(
        "/bin/bash", SCRIPT, "--env-file", tmp_path / "env", "--out-dir", tmp_path,
        "--keep", "1", stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await asyncio.wait_for(backup.communicate(), 30)
    assert backup.returncode == 0
    dump = Path(stdout.decode().splitlines()[-1])
    assert list(tmp_path.glob("*.dump")) == [dump]
    assert not list(tmp_path.glob("*.manifest"))
    await wait_for_dump_disconnect(admin, source, writer.get_server_pid())


async def failed_backup(tmp_path, code):
    out = tmp_path / "backups"
    backup = await asyncio.create_subprocess_exec(
        "/bin/bash", SCRIPT, "--env-file", tmp_path / "env", "--out-dir", out,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await asyncio.wait_for(backup.communicate(), 5)
    assert backup.returncode == code
    assert not list(out.iterdir())
    return stderr.decode()


@pytest.mark.parametrize(("listing", "code", "diagnostic"), [
    ("exit 1", 1, "unreadable"),
    ("echo 'TABLE DATA public other'", 1, "no 'memories'"),
    ("kill -TERM $PPID; exec sleep 10", 143, None),
    ("kill -INT $PPID; exec sleep 10", 129, None),
])
async def test_backup_list_failure(databases, tmp_path, monkeypatch, listing, code, diagnostic):
    wrapper = tmp_path / "pg_restore"
    wrapper.write_text(f'#!/bin/bash\n[[ $1 == --list ]] || exit 2\n{listing}\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    stderr = await failed_backup(tmp_path, code)
    if diagnostic:
        assert diagnostic in stderr


async def test_backup_scratch_creation_failure(databases, tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path / "missing"))
    stderr = await failed_backup(tmp_path, 1)
    assert "cannot create backup scratch directory" in stderr
    assert "dumping " not in stderr
