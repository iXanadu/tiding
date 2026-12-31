#!/usr/bin/env python3
"""Set up a release-check operator or run the provisioned release smoke check."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx

from release_smoke import CALL_TIMEOUT, PREFIX, reason, require


PRINCIPALS = "/admin/principals"
SMOKE = f"{PRINCIPALS}/smoke"
TOKEN = re.compile(r"engram_[A-Za-z0-9_-]{43}")
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def token_value(value):
    require(isinstance(value, str) and TOKEN.fullmatch(value), "invalid_machine_token")
    return value


@contextmanager
def credential_source(path, *, dir_fd=None, owner_keys=False):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        mode = stat.S_IMODE(info.st_mode)
        private = mode & ~0o600 == 0 if owner_keys else mode == 0o600
        require(stat.S_ISREG(info.st_mode) and private and info.st_uid == os.getuid(),
                "keys_file_requires_owned_regular_mode_0600_or_stricter" if owner_keys
                else "token_file_requires_owned_regular_mode_0600")
        yield source


def bearer_value(raw):
    token = raw.strip().decode("ascii")
    require(re.fullmatch(r"[!-~]+", token), "invalid_machine_token")
    return token


def read_owner_entry(path, label):
    require(label and label == label.strip() and not any(c in label for c in "=\r\n")
            and not label.startswith("#"), "invalid_owner_entry")
    entry = label.encode()
    token = None
    with credential_source(path, owner_keys=True) as source:
        for line in source:
            if not line.strip() or line.lstrip().startswith(b"#"):
                continue
            name, separator, value = line.partition(b"=")
            if separator and name.strip() == entry:
                require(token is None, "duplicate_owner_entry")
                token = bearer_value(value)
    require(token is not None, "missing_owner_entry")
    return token


def read_token(path, *, dir_fd=None):
    with credential_source(path, dir_fd=dir_fd) as source:
        return bearer_value(source.read(8192))


def open_private(path, *, dir_fd=None):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
    return os.fdopen(fd, "w", encoding="ascii")


def client_for(url, token):
    return httpx.Client(
        base_url=url, headers={"Authorization": f"Bearer {token}"},
        trust_env=False, timeout=CALL_TIMEOUT,
    )


def retire(client, path, name, *, missing_ok=False):
    try:
        response = client.delete(f"{path}/{name}")
        if missing_ok and response.status_code == 404:
            print(f"Already absent or inactive: {name}", flush=True)
        else:
            response.raise_for_status()
            require(response.json().get("active") is False, "retirement_unconfirmed")
            print(f"Retired: {name}", flush=True)
        return True
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Could not retire {name}: {reason(exc)}", file=sys.stderr, flush=True)
        return False


def setup_operator(args, url):
    name = args.operator.strip().lower()
    require(re.fullmatch(r"[a-z0-9._-]+", name) and name not in (".", "..")
            and not name.startswith(PREFIX),
            "invalid_operator_name")
    with client_for(url, read_owner_entry(args.owner_keys_file, args.owner_entry)) as owner:
        identity = owner.get("/whoami").raise_for_status().json()
        require(identity.get("is_admin") is True and identity.get("key_kind") == "machine",
                "owner_requires_admin_machine_credential")
        args.out.parent.mkdir(mode=0o700, exist_ok=True)
        directory = os.open(args.out.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            require(stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid(),
                    "output_parent_requires_owned_mode_0700")
            destination = args.out.name
            target = open_private(destination, dir_fd=directory)
            created = False
            create_pending = False
            verified = False
            try:
                with target:
                    os.fchmod(target.fileno(), 0o600)
                    create_pending = True
                    with owner.stream("POST", PRINCIPALS, json={
                        "name": name, "type": "agent", "is_admin": False,
                        "read_namespaces": [], "write_namespaces": [],
                    }) as response:
                        create_pending = response.status_code >= 500
                        response.raise_for_status()
                        created = True
                        response.read()
                        token = token_value(response.json()["raw_token"])
                    target.write(token + "\n")
                    target.flush()
                    os.fsync(target.fileno())
                owner.patch(f"{PRINCIPALS}/{name}", json={
                    "provision_smoke": True,
                }).raise_for_status()
                with client_for(url, read_token(destination, dir_fd=directory)) as operator:
                    actual = operator.get("/whoami").raise_for_status().json()
                expected = {
                    "name": name, "type": "agent", "active": True, "key_kind": "machine",
                    "is_admin": False, "is_key_admin": False, "assign_roles": False,
                    "read_namespaces": [], "write_namespaces": [], "provision_smoke": True,
                }
                require(all(actual.get(field) == value for field, value in expected.items()),
                        "operator_verification_failed")
                verified = True
            finally:
                if not verified:
                    try:
                        if created:
                            retire(owner, PRINCIPALS, name)
                        elif create_pending:
                            print(f"Create outcome unknown for {name}. Check the principal inventory.",
                                  file=sys.stderr)
                    finally:
                        os.unlink(destination, dir_fd=directory)
        finally:
            os.close(directory)

    fingerprint = hashlib.sha256(token.encode()).hexdigest()[:8]
    print(f"{name} {args.out} provision_smoke=true fingerprint={fingerprint}")
    return 0


def run_smoke(args, url):
    with client_for(url, read_token(args.operator_token_file)) as operator, TemporaryDirectory() as temp:
        path = Path(temp) / "credentials.json"
        names = [PREFIX + uuid4().hex for _ in range(2)]
        namespace = [args.namespace]
        code = 1
        cleaned = True
        try:
            with open_private(path) as target:
                os.fchmod(target.fileno(), 0o600)
                tokens = {}
                for role, name in zip(("writer", "sender"), names, strict=True):
                    response = operator.post(SMOKE, json={
                        "name": name, "type": "agent", "read_namespaces": namespace,
                        "write_namespaces": namespace if role == "writer" else [],
                    }).raise_for_status()
                    tokens[f"{role}_token"] = token_value(response.json()["raw_token"])
                json.dump(tokens, target)

            code = subprocess.run([
                sys.executable, str(Path(__file__).with_name("release_smoke.py")),
                str(url), "--namespace", args.namespace, "--credentials", str(path),
                "--provisioned",
            ], check=False).returncode
        except (Exception, KeyboardInterrupt) as exc:
            print(f"Run failed: {reason(exc)}", file=sys.stderr)
        finally:
            for name in names:
                cleaned = retire(operator, SMOKE, name, missing_ok=True) and cleaned
            path.unlink(missing_ok=True)
    return code if cleaned else 1


def interrupted(signum, frame):
    raise KeyboardInterrupt


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid command arguments. Use --help for usage.\n")


def main():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="Create an operator as the configured owner")
    setup.add_argument("--url", required=True)
    setup.add_argument("--owner-keys-file", required=True, type=Path)
    setup.add_argument("--owner-entry", required=True)
    setup.add_argument("--operator", required=True)
    setup.add_argument("--out", required=True, type=Path)
    run = commands.add_parser("run", help="Provision a pair, check the release and retire the pair")
    run.add_argument("--url", required=True)
    run.add_argument("--operator-token-file", required=True, type=Path)
    run.add_argument("--namespace", required=True)
    args = parser.parse_args()
    try:
        url = httpx.URL(args.url)
        require(url.scheme == "https" or (url.scheme == "http" and url.host in LOOPBACK),
                "https_required")
        require(url.host and not (url.username or url.password or url.query or url.fragment)
                and url.path in ("", "/"), "base_url_required")
        return setup_operator(args, url) if args.command == "setup" else run_smoke(args, url)
    except (Exception, KeyboardInterrupt) as exc:
        print(f"{args.command.capitalize()} failed: {reason(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    sys.exit(main())
