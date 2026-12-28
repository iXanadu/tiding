import asyncio
from argparse import Namespace
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from datetime import datetime, timezone
from uuid import uuid4

import bcrypt
import httpx
import pytest
import pytest_asyncio
import uvicorn

from server.config import settings
from server.services import principal_service as principals
from server.token_format import redact_tokens

pytestmark = pytest.mark.asyncio


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def refusal(response, code):
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == code


async def post(client, path, token, **body):
    return await client.post(path, headers=auth(token), json=body)


@pytest_asyncio.fixture
async def setup(client, db_pool, monkeypatch):
    monkeypatch.setattr(settings, "require_auth", True)
    monkeypatch.setattr(settings, "session_keys", "on")
    monkeypatch.setattr(settings, "inbox_authz_mode", "enforce")
    monkeypatch.setattr(settings, "request_log_enabled", False)

    async def fast_hash(token):
        return bcrypt.hashpw(principals._bcrypt_input(token), bcrypt.gensalt(rounds=4)).decode()

    monkeypatch.setattr(principals, "_hash_token", fast_hash)
    project = f"role-mail-{uuid4().hex[:8]}"

    for person_label in ("example-person", "another-person"):
        await principals.create_principal(f"{project}-{person_label}", "human")

    async def principal(label, *, person="example-person", admin=False):
        name = f"{project}-{label}"
        _, token = await principals.create_principal(
            name, "agent", is_admin=admin,
            read_namespaces=[settings.primary_namespace],
            write_namespaces=[settings.primary_namespace],
        )
        await db_pool.execute("UPDATE principals SET person = $2 WHERE name = $1", name, f"{project}-{person}")
        return name, token

    owner_name, admin = await principal("admin", admin=True)
    monkeypatch.setattr(settings, "owner_principal_name", owner_name)
    name, launcher = await principal("launcher")
    changed = await client.patch(
        f"/admin/principals/{name}", headers=auth(admin), json={"assign_roles": True},
    )
    assert changed.status_code == 200
    assert changed.json().get("assign_roles") is True

    class Case:
        async def grant(self, http, label, *, person="example-person", target=None, role="pm"):
            _, parent = await principal(label, person=person)
            fields = dict(project=target or project, session_key=label, session_nonce=uuid4().hex)
            pending = await post(http, "/session/credentials", parent, **fields)
            assert pending.status_code == 200
            key = pending.json()
            response = await post(
                http, "/session/claim", launcher, **fields, provider=label.replace("-", ""),
                holder_key_name=key["key_name"], assigned_role=role,
            )
            assert response.status_code == 200
            assert response.json().get("assigned_role") == role
            return parent, key["raw_token"], response.json()["seat"], fields

        async def finish(self, http, occupancy, *, mode="certified"):
            parent, _, seat, fields = occupancy
            if mode == "release":
                return await post(http, "/session/release", parent, **fields)
            if mode == "wrong-nonce":
                fields = {**fields, "session_nonce": uuid4().hex}
            died = "2000-01-01T00:00:00Z" if mode == "stale" else datetime.now(timezone.utc).isoformat()
            return await post(http, "/session/death", parent, **fields, seat=seat, provider="example", died_at=died)

    case = Case()
    case.project = project
    case.admin = admin
    case.principal = principal
    case.launcher = launcher
    yield case

    prefix = project + "%"
    async with db_pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "DELETE FROM role_mail_legacy_evidence WHERE occupancy_id IN "
            "(SELECT id FROM role_mail_occupancies WHERE project LIKE $1)", prefix,
        )
        await conn.execute("DELETE FROM role_mail_occupancies WHERE project LIKE $1", prefix)
        await conn.execute(
            """
            DELETE FROM memories WHERE project LIKE $1
                OR (scope = 'inbox' AND (user_id LIKE $1 OR metadata->>'from_principal' LIKE $1))
            """,
            prefix,
        )
        await conn.execute("DELETE FROM seat_claimants WHERE project LIKE $1", prefix)
        await conn.execute("DELETE FROM seat_homes WHERE project LIKE $1", prefix)
        await conn.execute("DELETE FROM project_aliases WHERE old_name LIKE $1 OR new_name LIKE $1", prefix)
        await conn.execute(
            """
            DELETE FROM audit_log WHERE detail::jsonb->>'project' LIKE $1 OR
                principal_id IN (SELECT id FROM principals WHERE name LIKE $1) OR
                target_principal_id IN (SELECT id FROM principals WHERE name LIKE $1)
            """,
            prefix,
        )
        await conn.execute("DELETE FROM principals WHERE name LIKE $1", prefix)


async def send(client, sender, recipient, subject):
    response = await post(client, "/memory/send", sender, to=recipient, subject=subject, body=subject)
    assert response.status_code == 200
    return response.json()["id"]


async def transcript(client, case, db_pool, successor):
    old = await case.grant(client, "old")
    await send(client, case.admin, old[2], "received sample")
    await send(client, old[1], "example-peer", "sent sample")
    assert (await case.finish(client, old)).status_code == 200
    _, reader, reader_seat, _ = await case.grant(client, successor)
    summary_args = {"listen_set": [reader_seat], "reader_identity": reader_seat}
    unread = await post(client, "/memory/inbox/unread-summary", reader, **summary_args)
    assert unread.status_code == 200
    query = """
        SELECT key, last_used_at, metadata->'read_by' AS read_by
        FROM memories WHERE scope = 'inbox' AND value IN ('received sample', 'sent sample')
        ORDER BY key
    """
    before = await db_pool.fetch(query)
    wake_query = "SELECT count(*) FROM memories WHERE namespace = $1 AND scope = 'wake'"
    wakes_before = await db_pool.fetchval(wake_query, settings.primary_namespace)
    page = await post(client, "/memory/role-history", reader, query="sample", limit=1)
    assert page.status_code == 200
    data = page.json()
    assert len(data["items"]) == 1
    assert data["next_cursor"]
    next_page = await post(
        client, "/memory/role-history", reader, query="sample", limit=1, cursor=data["next_cursor"],
    )
    assert next_page.status_code == 200
    items = data["items"] + next_page.json()["items"]
    assert {item["subject"] for item in items} == {"sent sample", "received sample"}
    assert {match["direction"] for item in items for match in item["matches"]} == {"to", "from"}
    item = next(item for item in items if item["subject"] == "received sample")
    fetched = await post(
        client, "/memory/get", reader, scope="inbox", namespace=settings.primary_namespace, key=item["id"],
    )
    assert fetched.status_code == 200
    assert fetched.json()["memory"]["value"] == "received sample"
    assert fetched.json()["memory"]["owner_message"] is True
    for action in ("ack", "archive", "resolve"):
        denied = await post(client, f"/memory/inbox/{item['id']}/{action}", reader, reader_identity=old[2])
        refusal(denied, "inbox_party_required")
    listing = await post(client, "/memory/inbox", reader, listen_set=[old[2]], reader_identity=old[2])
    assert old[2] in listing.json()["refused_addresses"]
    assert before == await db_pool.fetch(query)
    assert wakes_before == await db_pool.fetchval(wake_query, settings.primary_namespace)
    after = await post(client, "/memory/inbox/unread-summary", reader, **summary_args)
    assert after.status_code == 200
    assert after.json()["total"] == unread.json()["total"]
    return reader


@pytest.mark.parametrize("successor", ["claude-code", "codex", "cursor", "grok"])
async def test_cross_harness_transcript(client, setup, db_pool, successor):
    await transcript(client, setup, db_pool, successor)


@pytest.mark.parametrize("mode", ["live", "release", "stale", "wrong-nonce", "head-only"])
async def test_predecessor_requires_exact_certificate(client, setup, db_pool, mode):
    old = await setup.grant(client, "old", role="product")
    message_id = await send(client, setup.admin, old[2], "private predecessor")
    if mode == "head-only":
        # A mutable legacy death head is not a pinned proof.
        await db_pool.execute(
            """
            INSERT INTO memories (namespace, key, scope, user_id, project, value, metadata)
            VALUES ($1, $2, 'death', 'global', $3, '', jsonb_build_object(
                'session_key', $4::text, 'session_nonce', $5::text, 'seat', $6::text, 'died_at', now()))
            """,
            settings.primary_namespace, "death/old", setup.project, "old", old[3]["session_nonce"], old[2],
        )
    elif mode != "live":
        await setup.finish(client, old, mode=mode)
    _, reader, _, _ = await setup.grant(client, "next", role="product")
    response = await post(client, "/memory/role-history", reader, query="private predecessor")
    assert response.status_code == 200
    assert response.json()["items"] == []
    fetched = await post(
        client, "/memory/get", reader, scope="inbox", namespace=settings.primary_namespace, key=message_id,
    )
    refusal(fetched, "inbox_party_required")


@pytest.mark.parametrize("boundary", ["person", "project", "role", "worker"])
async def test_role_boundaries(client, setup, boundary):
    old = await setup.grant(client, "old")
    message_id = await send(client, setup.admin, old[2], "private predecessor")
    assert (await setup.finish(client, old)).status_code == 200
    choices = {
        "person": {"person": "another-person"},
        "project": {"target": setup.project + "-other"},
        "role": {"role": "senior_staff"},
        "worker": {"role": "worker"},
    }
    _, reader, _, _ = await setup.grant(client, "next", **choices[boundary])
    response = await post(client, "/memory/role-history", reader, query="private predecessor")
    if boundary == "worker":
        refusal(response, "role_history_disabled")
    else:
        assert response.status_code == 200
        assert response.json()["items"] == []
    fetched = await post(
        client, "/memory/get", reader, scope="inbox", namespace=settings.primary_namespace, key=message_id,
    )
    refusal(fetched, "role_history_disabled" if boundary == "worker" else "inbox_party_required")


@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
async def test_role_assignment_requires_machine_permission(client, setup, monkeypatch, mode):
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    parent, child, _, fields = await setup.grant(client, "old")
    for token in (parent, child, setup.admin):
        result = await post(client, "/session/claim", token, **fields,
                            assigned_role="pm", holder_key_name="untrusted")
        refusal(result, "role_assignment_required")

    permission = await client.patch(
        f"/admin/principals/{setup.project}-old", headers=auth(setup.admin), json={"assign_roles": True},
    )
    assert permission.status_code == 200
    result = await post(client, "/session/claim", child, **fields,
                        assigned_role="pm", holder_key_name="untrusted")
    refusal(result, "role_assignment_required")


@pytest.mark.parametrize("mode", ["enforce", "report", "off"])
async def test_permitted_role_grant_and_history(client, setup, monkeypatch, mode):
    monkeypatch.setattr(settings, "inbox_authz_mode", mode)
    old = await setup.grant(client, "old")
    message_id = await send(client, setup.admin, old[2], "role grant sample")
    assert (await setup.finish(client, old)).status_code == 200
    _, reader, _, _ = await setup.grant(client, "next")
    history = await post(client, "/memory/role-history", reader, query="role grant sample")
    assert history.status_code == 200
    assert [item["id"] for item in history.json()["items"]] == [message_id]


async def test_unassigned_claim_has_no_role(client, setup):
    _, parent = await setup.principal("legacy")
    legacy = await post(client, "/session/claim", parent, project=setup.project,
                        session_key="legacy", session_nonce="legacy-nonce")
    assert legacy.status_code == 200
    assert "assigned_role" not in legacy.json()
    reader = legacy.json()["raw_token"]
    history = await post(client, "/memory/role-history", reader)
    refusal(history, "role_binding_required")


def bridge_python():
    failures = []
    candidates = []
    pyenv = shutil.which("pyenv")
    if pyenv:
        try:
            result = subprocess.run(
                [pyenv, "which", "python"], env={**os.environ, "PYENV_VERSION": "cc-memory-3.12"},
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            failures.append("could not resolve cc-memory-3.12")
        else:
            if result.returncode == 0 and result.stdout.strip():
                candidates.append(("cc-memory-3.12", result.stdout.strip()))
            else:
                failures.append("cc-memory-3.12 is unavailable")
    else:
        failures.append("pyenv is unavailable")

    candidates.append(("current interpreter", sys.executable))
    for label, python in candidates:
        try:
            probe = subprocess.run(
                [python, "-I", "-c", "import mcp; from mcp.server.mcpserver import MCPServer"],
                env={"PATH": os.environ.get("PATH", os.defpath)}, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            failures.append(f"could not probe {label}")
            continue
        if probe.returncode == 0:
            return python
        failures.append(f"{label} cannot import the bridge's MCP package")

    reason = "Live MCP test requires a working bridge interpreter. " + ", ".join(failures)
    if os.environ.get("CI", "").strip().lower() not in {"", "0", "false", "no"}:
        pytest.fail(reason)
    pytest.skip(reason)


async def test_bridge_interpreter_probe_is_required_in_ci(monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1))
    with pytest.raises(pytest.fail.Exception, match="current interpreter cannot import"):
        bridge_python()


async def test_local_http_transcript(setup, db_pool, tmp_path):
    from server.main import app

    python = bridge_python()
    bridge_source = Path(__file__).resolve().parents[1] / "integrations" / "claude-code" / "src"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_level="critical"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                reader = await transcript(client, setup, db_pool, "local")
                # Exercise the registered MCP tool in the bridge interpreter.
                # Pass the disposable bearer through stdin, never argv or output.
                bridge = await asyncio.create_subprocess_exec(
                    python, "-c", """
import asyncio
import json
import os
import sys

os.environ["MEMORY_API_TOKEN"] = sys.stdin.read()
from engram_mcp import server

async def main():
    try:
        result = await server.mcp.call_tool("memory_role_history", {"query": "sample"})
        if result.is_error:
            raise RuntimeError("role history tool returned an error")
        data = result.structured_content or json.loads(result.content[0].text)
        print(json.dumps(data))
    finally:
        await server._client.close()

asyncio.run(main())
""",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, cwd=tmp_path,
                    env={
                        "PATH": os.environ.get("PATH", os.defpath),
                        "PYTHONPATH": str(bridge_source),
                        "MEMORY_API_URL": str(client.base_url),
                        "ENGRAM_STANDBY_API_URL": "",
                    },
                )
                try:
                    stdout, stderr = await asyncio.wait_for(bridge.communicate(reader.encode()), timeout=30)
                finally:
                    if bridge.returncode is None:
                        bridge.kill()
                        await bridge.wait()
                assert bridge.returncode == 0, redact_tokens(stderr.decode(errors="replace"))
                items = json.loads(stdout)["items"]
                assert {item["subject"] for item in items} == {"received sample", "sent sample"}
                assert {match["direction"] for item in items for match in item["matches"]} == {"to", "from"}
        finally:
            server.should_exit = True
            await task


async def test_pinned_death_survives_a_replaced_head(client, setup, db_pool):
    old = await setup.grant(client, "old")
    await send(client, setup.admin, old[2], "certified message")
    assert (await setup.finish(client, old)).status_code == 200
    await db_pool.execute(
        """
        UPDATE memories SET metadata = metadata || jsonb_build_object('session_nonce', 'replacement')
        WHERE scope = 'death' AND project = $1 AND key = 'death/old'
        """,
        setup.project,
    )
    _, reader, _, _ = await setup.grant(client, "next")
    result = await post(client, "/memory/role-history", reader, query="certified message")
    assert result.status_code == 200
    assert len(result.json()["items"]) == 1

async def test_history_follows_an_approved_project_alias(client, setup):
    from server.services import project_alias

    old = await setup.grant(client, "old")
    await send(client, setup.admin, old[2], "before rename")
    assert (await setup.finish(client, old)).status_code == 200
    renamed = setup.project + "-renamed"
    await project_alias.relabel([setup.project], renamed, dry_run=False)
    try:
        _, reader, _, _ = await setup.grant(client, "next", target=renamed)
        result = await post(client, "/memory/role-history", reader, query="before rename")
        assert result.status_code == 200
        assert len(result.json()["items"]) == 1
        await project_alias.reverse(setup.project, renamed)
        result = await post(client, "/memory/role-history", reader, query="before rename")
        assert result.status_code == 200
        assert result.json()["items"] == []
    finally:
        await project_alias.refresh(force=True)


async def test_certification_after_release_attaches_to_durable_occupancy(client, setup):
    old = await setup.grant(client, "old")
    await send(client, setup.admin, old[2], "mail before release")
    assert (await setup.finish(client, old, mode="release")).status_code == 200
    assert (await setup.finish(client, old)).status_code == 200
    _, reader, _, _ = await setup.grant(client, "next")
    result = await post(client, "/memory/role-history", reader, query="mail before release")
    assert result.status_code == 200
    assert len(result.json()["items"]) == 1

@pytest.mark.parametrize("certified", [True, False], ids=["certified-group", "flagged-row"])
async def test_legacy_history_requires_approved_backfill(client, setup, db_pool, tmp_path, certified):
    _, parent = await setup.principal("legacy")
    fields = {"project": setup.project, "session_key": "legacy", "session_nonce": uuid4().hex}
    claim = await post(client, "/session/claim", parent, provider="example", **fields)
    assert claim.status_code == 200
    seat = claim.json()["seat"]
    grant_time = await db_pool.fetchval(
        "SELECT created_at FROM memories WHERE scope = 'seat' AND project = $1 AND key = $2",
        setup.project, "seat/" + seat,
    )
    message_id = await send(client, setup.admin, seat, "legacy message")
    envelope_id = await db_pool.fetchval(
        "SELECT id FROM memories WHERE scope = 'inbox' AND key = $1", message_id,
    )
    died_at = datetime.now(timezone.utc).isoformat()
    death = await post(client, "/session/death", parent, **fields, seat=seat,
                       provider="example", died_at=died_at)
    assert death.status_code == 200
    certificate = await db_pool.fetchval(
        "SELECT id FROM memories WHERE project = $1 AND scope = 'death' AND key = 'death/legacy'",
        setup.project,
    )
    _, reader, _, _ = await setup.grant(client, "next")
    before = await post(client, "/memory/role-history", reader, query="legacy message")
    assert before.status_code == 200
    assert before.json()["items"] == []

    entry = {
        "id": str(uuid4()), "project": setup.project, "seat": seat, "session_key": fields["session_key"],
        "nonce": fields["session_nonce"], "person": f"{setup.project}-example-person", "role": "pm",
        "granted_at": grant_time.isoformat(), "certificate_id": certificate,
        "certificate_revision": died_at, "certified": certified, "evidence_ref": "example-launch-record",
        "messages": [{"row_id": envelope_id, "direction": "to", "evidence_ref": "example-delivery"}],
    }
    manifest = tmp_path / "approved.json"
    manifest.write_text(json.dumps([entry]))
    source = Path(__file__).resolve().parents[1] / "scripts" / "role-mail-backfill.py"
    spec = importlib.util.spec_from_file_location("role_mail_backfill", source)
    backfill = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backfill)
    args = Namespace(manifest=manifest, apply=None, approval=None, operator=None)
    assert await backfill.run(args) == 0
    assert not await db_pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM role_mail_occupancies WHERE id = $1::text::uuid)", entry["id"],
    )
    args.apply = sha256(manifest.read_bytes()).hexdigest()
    args.approval = tmp_path / "owner-approval.json"
    args.operator = "example-operator"
    kind = "certified" if certified else "flagged"
    decision = sha256(f"{args.apply}:{kind}:{entry['id']}".encode()).hexdigest()[:8]
    approval = {
        "reference": "example-approved-ref", "digest_prefix": args.apply[:8],
        "manifest_sha256": args.apply, "decisions": {decision: "no"},
    }
    args.approval.write_text(json.dumps(approval))
    assert await backfill.run(args) == 0
    assert not await db_pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM role_mail_occupancies WHERE id = $1::text::uuid)", entry["id"],
    )
    approval["decisions"][decision] = "yes"
    args.approval.write_text(json.dumps(approval))
    assert await backfill.run(args) == 0
    assert await backfill.run(args) == 0
    audit_rows = await db_pool.fetchval(
        "SELECT count(*) FROM audit_log WHERE action = 'role_mail.backfill' "
        "AND detail::jsonb->>'occupancy' = $1", entry["id"],
    )
    assert audit_rows == 1
    assert await db_pool.fetchval(
        "SELECT detail::jsonb->>'approval_decision' FROM audit_log WHERE action = 'role_mail.backfill' "
        "AND detail::jsonb->>'occupancy' = $1", entry["id"],
    ) == decision
    after = await post(client, "/memory/role-history", reader, query="legacy message")
    assert [item["id"] for item in after.json()["items"]] == [message_id]


async def test_numbered_launcher_grant_retries_and_child_renewal(client, setup):
    _, parent = await setup.principal("numbered")
    slot = {"project": setup.project, "session_key": "registered-slot", "session_nonce": uuid4().hex}
    pending = await post(client, "/session/credentials", parent, **slot)
    assert pending.status_code == 200
    preferred = f"{setup.project}-example-2"
    grant = {
        **slot, "provider": "example", "host": "example-host",
        "preferred_seat": preferred, "assigned_by": "launcher", "runtime_seat": False,
        "assigned_role": "pm", "holder_key_name": pending.json()["key_name"],
    }
    for _ in range(2):
        response = await post(client, "/session/claim", setup.launcher, **grant)
        assert response.status_code == 200
        assert response.json()["seat"] == preferred
        assert response.json()["assigned_role"] == "pm"
        assert "raw_token" not in response.json()
    renewal = await post(client, "/session/claim", pending.json()["raw_token"], **slot, provider="example")
    assert renewal.status_code == 200
    assert renewal.json()["seat"] == preferred
    assert "assigned_role" not in renewal.json()


async def test_stale_role_head_cannot_stamp_replacement_mail(client, setup, db_pool):
    old = await setup.grant(client, "old")
    prior = await send(client, setup.admin, old[2], "previous occupancy")
    assert (await setup.finish(client, old)).status_code == 200
    _, reader, _, _ = await setup.grant(client, "next")
    old_head = await db_pool.fetchval(
        "SELECT role_occupancy_id FROM seat_claimants WHERE project = $1 AND seat = $2",
        setup.project, old[2],
    )
    async with db_pool.acquire() as conn, conn.transaction():
        await conn.execute(
            """
            UPDATE memories SET metadata = metadata || jsonb_build_object(
                'session_nonce', 'replacement', 'session_key', 'replacement')
            WHERE scope = 'seat' AND project = $1 AND key = 'seat/' || $2
            """,
            setup.project, old[2],
        )
        # Simulate the on-disk head left by a pre-role trigger during rollback.
        await conn.execute(
            "UPDATE seat_claimants SET role_occupancy_id = $1 WHERE project = $2 AND seat = $3",
            old_head, setup.project, old[2],
        )

    later = await send(client, setup.admin, old[2], "replacement occupancy")
    assert await db_pool.fetchval(
        "SELECT metadata->>'recipient_role_occupancy_id' FROM memories WHERE scope = 'inbox' AND key = $1",
        later,
    ) is None
    assert await db_pool.fetchval(
        "SELECT role_occupancy_id FROM seat_claimants WHERE project = $1 AND seat = $2",
        setup.project, old[2],
    ) is None
    history = await post(client, "/memory/role-history", reader)
    assert history.status_code == 200
    assert [item["id"] for item in history.json()["items"]] == [prior]


async def test_sender_stamp_requires_current_durable_head(client, setup, db_pool):
    old = await setup.grant(client, "old", role="product")
    other = await setup.grant(client, "other", role="product")
    await db_pool.execute(
        """
        UPDATE seat_claimants AS target SET role_occupancy_id = source.role_occupancy_id
        FROM seat_claimants AS source
        WHERE target.project = $1 AND target.seat = $2 AND source.project = $1 AND source.seat = $3
        """,
        setup.project, other[2], old[2],
    )
    message = await send(client, other[1], "example-peer", "sender without matching head")
    assert await db_pool.fetchval(
        "SELECT metadata->>'sender_role_occupancy_id' FROM memories WHERE scope = 'inbox' AND key = $1",
        message,
    ) is None
    assert await db_pool.fetchval(
        "SELECT role_occupancy_id FROM seat_claimants WHERE project = $1 AND seat = $2",
        setup.project, other[2],
    ) is None


async def test_boot_reconciliation_skips_locked_claimant(client, setup, db_pool, monkeypatch):
    from server import db
    from server.services import inbox_notify

    _, _, seat, _ = await setup.grant(client, "held")
    await db_pool.execute(
        "UPDATE seat_claimants SET role_occupancy_id = $1 WHERE project = $2 AND seat = $3",
        uuid4(), setup.project, seat,
    )

    reconcile = db.reconcile_role_mail_heads
    deferred_count = None

    async def reconcile_with_lock(conn):
        nonlocal deferred_count
        # Acquire the competing lock at the schema/reconciliation boundary.
        # This acquisition would wait if boot still held its DDL locks.
        async with asyncio.timeout(1), db_pool.acquire() as locker, locker.transaction():
            head = await locker.fetchval(
                "SELECT role_occupancy_id FROM seat_claimants WHERE project = $1 AND seat = $2 FOR UPDATE",
                setup.project, seat,
            )
            assert head is not None
            cleared, deferred_count = await reconcile(conn)
            still_held = await locker.fetchval(
                "SELECT role_occupancy_id FROM seat_claimants WHERE project = $1 AND seat = $2",
                setup.project, seat,
            )
            assert still_held == head
            return cleared, deferred_count

    async def no_listener():
        pass

    monkeypatch.setattr(db, "reconcile_role_mail_heads", reconcile_with_lock)
    monkeypatch.setattr(inbox_notify, "start_listener", no_listener)
    monkeypatch.setattr(db, "pool", db_pool)
    started = await asyncio.wait_for(db.init_pool(), timeout=10)
    try:
        assert deferred_count is not None and deferred_count >= 1
        async with db_pool.acquire() as conn, conn.transaction():
            assert (await reconcile(conn))[0] >= 1
            assert await conn.fetchval(
                "SELECT role_occupancy_id FROM seat_claimants WHERE project = $1 AND seat = $2",
                setup.project, seat,
            ) is None
    finally:
        db.pool = db_pool
        await started.close()


async def test_boot_counts_stale_heads_after_reconciliation_lock_timeout(client, setup, db_pool, monkeypatch, caplog):
    from server import db
    from server.services import inbox_notify

    _, _, seat, _ = await setup.grant(client, "held")
    head = uuid4()
    await db_pool.execute(
        "UPDATE seat_claimants SET role_occupancy_id = $1 WHERE project = $2 AND seat = $3",
        head, setup.project, seat,
    )
    reconcile = db.reconcile_role_mail_heads

    async def reconcile_with_table_lock(conn):
        await locker.execute("LOCK TABLE seat_claimants IN ACCESS EXCLUSIVE MODE")
        return await reconcile(conn)

    async def no_listener():
        pass

    monkeypatch.setattr(db, "reconcile_role_mail_heads", reconcile_with_table_lock)
    monkeypatch.setattr(db, "_role_mail_backlog_task", None)
    monkeypatch.setattr(inbox_notify, "start_listener", no_listener)
    monkeypatch.setattr(db, "pool", db_pool)
    started = None
    try:
        async with db_pool.acquire() as locker, locker.transaction():
            started = await asyncio.wait_for(db.init_pool(), timeout=5)
            task = db._role_mail_backlog_task
            assert task is not None and not task.done()
            assert await locker.fetchval(
                "SELECT role_occupancy_id FROM seat_claimants WHERE project = $1 AND seat = $2",
                setup.project, seat,
            ) == head
            expected = await locker.fetchval(
                f"""
                SELECT count(*) FROM seat_claimants h
                WHERE h.role_occupancy_id IS NOT NULL AND NOT {db.CURRENT_ROLE_MAIL_HEAD}
                """,
            )
            assert expected >= 1
        await asyncio.wait_for(task, timeout=1)
        assert f"Role mail reconciliation backlog after lock timeout: {expected} stale heads" in caplog.text
    finally:
        if started is not None:
            await db.close_pool()
        db.pool = db_pool
