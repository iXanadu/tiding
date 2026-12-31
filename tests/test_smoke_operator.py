import asyncio
import hashlib
import json
import os
from pathlib import Path
import shlex
import socket
import stat
import sys
from datetime import datetime, timezone
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from starlette.responses import JSONResponse

from server.config import settings
from server.services import principal_service as ps
from test_release_smoke import serve
from test_smoke_provision import bearer, harness

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
PRINCIPALS = "/admin/principals"
SMOKE = f"{PRINCIPALS}/smoke"

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def operator_cli(harness, monkeypatch, tmp_path):
    from server.main import app

    keys = tmp_path / "fixture.keys"
    keys.touch(mode=0o600)
    label = "release.owner"
    keys.write_text(f"\n  # {label}=ignored\nreleaseXowner=wrong\n"
                    f"{label}.backup=unused\n{label} = {harness.owner_token}\n")
    tmp_path.chmod(0o700)
    name = f"{harness.prefix}-operator"
    harness.names.append(name)

    class OperatorCLI:
        credential = tmp_path / "config" / "operator"
        tokens = [harness.owner_token]
        fault = None
        names = []
        retired = []
        credential_modes = []
        commands = []

        async def dispatch(self, scope, receive, send):
            path = scope.get("path")
            if path == "/health":
                for file in tmp_path.glob("tmp*/credentials.json"):
                    self.credential_modes.append((
                        stat.S_IMODE(file.stat().st_mode),
                        stat.S_IMODE(file.parent.stat().st_mode),
                    ))
            if scope.get("method") == "DELETE" and path.startswith(SMOKE + "/"):
                self.retired.append(path.rsplit("/", 1)[-1])
                if self.fault == "retire" and len(self.retired) == 1:
                    response = JSONResponse({"detail": self.tokens[-1]}, status_code=503)
                    await response(scope, receive, send)
                    return

            output = send

            async def observe(message):
                if (message["type"] == "http.response.body" and message.get("body")
                        and path in (PRINCIPALS, SMOKE)):
                    data = json.loads(message["body"])
                    if "raw_token" in data:
                        self.tokens.append(data["raw_token"])
                        if path == SMOKE:
                            child = data["principal"]["name"]
                            self.names.append(child)
                            harness.smokes.append(child)
                await send(message)

            # Replace the response after FastAPI processed the request. Keeping
            # the create status for setup also exercises a lost response body.
            async def inject(message):
                if message["type"] == "http.response.start":
                    status = message["status"]
                    if path != PRINCIPALS:
                        status = 503
                    message = {
                        **message, "status": status,
                        "headers": [(b"content-type", b"application/json")],
                    }
                elif message["type"] == "http.response.body" and message.get("body"):
                    message = {**message, "body": json.dumps({
                        "detail": self.tokens[-1],
                    }).encode()}
                await output(message)

            if (self.fault == "create" and path == PRINCIPALS
                    or self.fault == "grant" and path == f"{PRINCIPALS}/{name}"
                    and scope["method"] == "PATCH"
                    or self.fault == "verify" and path == "/whoami" and len(self.tokens) == 2
                    or self.fault == "writer" and path == SMOKE
                    or self.fault == "sender" and path == SMOKE and self.names
                    or self.fault == "check" and path == "/health"):
                send = inject
            await app(scope, receive, observe)

        async def command(self, *args):
            launch = [sys.executable]
            if self.fault == "write":
                launch.extend(["-c", """
from pathlib import Path
import resource
import runpy
import signal
import sys

signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (16, 16))
script = sys.argv[1]
sys.path.insert(0, str(Path(script).parent))
sys.argv = sys.argv[1:]
runpy.run_path(script, run_name="__main__")
"""])
            command = [*launch, str(SCRIPTS / "smoke_operator.py"), *args, "--url", self.url]
            self.commands.append(command)
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "TMPDIR": str(tmp_path)},
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), 40)
            for token in self.tokens:
                assert token.encode() not in stdout + stderr, "credential in console output"
            return process.returncode, stdout.decode(), stderr.decode()

        async def setup(self):
            return await self.command("setup", "--owner-keys-file", str(keys), "--owner-entry", label,
                                      "--operator", name, "--out", str(self.credential))

        async def run(self):
            return await self.command("run", "--operator-token-file", str(self.credential),
                                      "--namespace", settings.primary_namespace)

    cli = OperatorCLI()
    cli.name = name
    cli.keys = keys
    cli.label = label

    async def application(scope, receive, send):
        await cli.dispatch(scope, receive, send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        cli.url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        async with serve(application, listener, monkeypatch):
            yield cli


@pytest.mark.parametrize("fault", ["unsafe-input", "missing-entry", "duplicate-entry", "unsafe-parent", "existing",
    "create", "write", "grant", "verify"])
async def test_setup_rolls_back(operator_cli, db_pool, fault):
    cli = operator_cli
    cli.fault = fault
    if fault == "unsafe-input":
        cli.keys.chmod(0o640)
    if fault == "missing-entry":
        cli.keys.write_text(f"{cli.label}.backup=unused\n")
    if fault == "duplicate-entry":
        with cli.keys.open("a") as keys:
            keys.write(f"{cli.label}=duplicate\n")
    if fault in ("unsafe-parent", "existing"):
        cli.credential.parent.mkdir(mode=0o755 if fault == "unsafe-parent" else 0o700)
    if fault == "existing":
        cli.credential.write_text("existing file\n")
        cli.credential.chmod(0o600)

    code, _, err = await cli.setup()
    assert code == 1 and "Setup failed:" in err
    if fault in ("missing-entry", "duplicate-entry"):
        assert fault.replace("-entry", "_owner_entry") in err
    if fault == "existing":
        assert cli.credential.read_text() == "existing file\n"
    else:
        assert not cli.credential.exists()
    row = await db_pool.fetchrow("SELECT active FROM principals WHERE name = $1", cli.name)
    if fault in ("create", "write", "grant", "verify"):
        assert row is not None and row["active"] is False
    else:
        assert row is None


async def test_setup_accepts_existing_admin_machine_token(operator_cli, harness, monkeypatch):
    cli = operator_cli
    name = f"{harness.prefix}-legacy-owner"
    token = f"legacy-{uuid4().hex}"
    await ps.create_principal(name=name, type="agent", is_admin=True, token=token)
    harness.names.append(name)
    monkeypatch.setattr(settings, "owner_principal_name", name)
    cli.tokens.append(token)
    cli.keys.write_text(f"unrelated=unused\n{cli.label}={token}\n")
    cli.keys.chmod(0o400)
    code, _, stderr = await cli.setup()
    assert code == 0 and not stderr


@pytest.mark.parametrize("fault", [None, "unsafe-input", "writer", "sender", "write", "check", "retire"])
async def test_run_passes_through_smoke_and_cleans_up(operator_cli, db_pool, tmp_path, fault):
    cli = operator_cli
    code, stdout, stderr = await cli.setup()
    assert code == 0 and not stderr
    assert stat.S_IMODE(cli.credential.stat().st_mode) == 0o600
    assert stat.S_IMODE(cli.credential.parent.stat().st_mode) == 0o700
    fingerprint = hashlib.sha256(cli.credential.read_bytes().strip()).hexdigest()[:8]
    assert stdout == f"{cli.name} {cli.credential} provision_smoke=true fingerprint={fingerprint}\n"
    setup_stdout = stdout
    cli.fault = fault
    if fault == "unsafe-input":
        cli.credential.chmod(0o644)
    code, stdout, stderr = await cli.run()
    assert code == (3 if fault is None else 1)
    if fault == "unsafe-input":
        assert not cli.names and not cli.retired
    else:
        assert len(cli.retired) == 2 and set(cli.names) <= set(cli.retired)
    assert not list(tmp_path.glob("tmp*/credentials.json"))
    active = await db_pool.fetch(
        "SELECT name FROM principals WHERE name = ANY($1::text[]) AND active", cli.names,
    )
    assert [row["name"] for row in active] == (cli.retired[:1] if fault == "retire" else [])
    for name in cli.names:
        if fault == "retire" and name == cli.retired[0]:
            assert f"Could not retire {name}" in stderr
        else:
            assert f"Retired: {name}" in stdout
    if fault is None:
        assert cli.credential_modes == [(0o600, 0o700)]
        records = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
        assert [(row["path"], row["status"]) for row in records[:-1]] == [
            ("P3", "PASS"), ("P5", "PASS"), ("P4", "NOT RUN (phase B)"),
            ("P1", "NOT RUN (phase B)"), ("P8", "NOT RUN (phase B)"), ("cleanup", "PASS"),
        ]
        assert records[-1] == {"exit_code": 3, "result": "PARTIAL"}
        print(f"$ {shlex.join(cli.commands[0])}")
        print(setup_stdout, end="")
        print("exit=0")
        print(f"$ {shlex.join(cli.commands[1])}")
        print(stdout, end="")
        print("exit=3")


@pytest.mark.parametrize("key_mode", ["off", "on"])
async def test_provision_only_operator_permissions(operator_cli, harness, monkeypatch, key_mode):
    cli = operator_cli
    code, _, _ = await cli.setup()
    assert code == 0
    monkeypatch.setattr(settings, "session_keys", key_mode)
    monkeypatch.setattr(settings, "session_keys_scope", "")
    name = f"release-smoke-{uuid4().hex}"
    harness.smokes.append(name)
    target = f"{PRINCIPALS}/{cli.name}"
    session = {"project": cli.name, "session_key": uuid4().hex, "session_nonce": uuid4().hex}
    headers = bearer(cli.credential.read_text().strip())
    async with AsyncClient(base_url=cli.url, headers=headers, trust_env=False) as limited:
        who = (await limited.get("/whoami")).json()
        assert who["provision_smoke"] and who["read_namespaces"] == who["write_namespaces"] == []
        created = await limited.post(SMOKE, json={"name": name, "type": "agent"})
        assert created.status_code == 201
        assert (await limited.delete(f"{SMOKE}/{name}")).status_code == 200

        forbidden = [
            ("DELETE", f"{PRINCIPALS}/{harness.admin['name']}", None),
            ("POST", PRINCIPALS, {"name": f"{cli.name}-ordinary", "type": "agent"}),
            ("POST", f"{target}/keys", {"name": "extra"}),
            ("POST", "/memory/send", {"to": harness.owner["name"], "body": "hello"}),
            ("POST", "/memory/inbox", {"listen_set": [cli.name], "reader_identity": cli.name}),
            ("POST", "/session/claim", {**session, "provider": "smoke"}),
            ("POST", "/session/credentials", session),
            ("POST", "/session/seats", {"project": cli.name}),
            ("GET", "/session/role-capabilities", None),
            ("POST", "/session/death", {
                **session, "provider": "smoke", "died_at": datetime.now(timezone.utc).isoformat(),
            }),
        ]
        harness.names.append(f"{cli.name}-ordinary")
        for field in ("provision_smoke", "is_admin", "is_key_admin", "assign_roles"):
            forbidden.extend([
                ("PATCH", target, {field: True}),
                ("PATCH", target, {field: False}),
                ("PATCH", f"{PRINCIPALS}/{harness.admin['name']}", {field: True}),
            ])
        for ns in (settings.primary_namespace, "other-example"):
            forbidden.extend([
                ("POST", "/memory/search", {"namespace": ns, "query": "test"}),
                ("POST", "/memory/set", {"namespace": ns, "key": cli.name, "value": "test"}),
            ])
        for method, path, body in forbidden:
            reply = await limited.request(method, path, json=body)
            assert reply.status_code == 403, (method, path, reply.status_code)
