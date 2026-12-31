#!/usr/bin/env python3
"""Collect live release evidence from disposable Engram identities."""

import argparse
import asyncio
import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4

import httpx

PREFIX = "release-smoke-"
CALL_TIMEOUT = 15
WAKE_TIMEOUT = 45
RESTART_TIMEOUT = 120


class SmokeFailure(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise SmokeFailure(reason)


def credentials(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)) as source:
        info = os.fstat(source.fileno())
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600,
                "credentials_require_regular_mode_0600")
        data = json.loads(source.read(8192))
    require(isinstance(data, dict) and set(data) == {"writer_token", "sender_token"},
            "invalid_credentials_file")
    tokens = tuple(data[key] for key in ("writer_token", "sender_token"))
    require(all(isinstance(token, str) and re.fullmatch(r"engram_[A-Za-z0-9_-]+", token)
                for token in tokens) and tokens[0] != tokens[1], "invalid_credentials_file")
    return tokens


def emit(path, ok, sha, started, *, status=None, **details):
    now = datetime.now(timezone.utc)
    print(json.dumps({"path": path, "status": status or ("PASS" if ok else "FAIL"),
                      "sha": sha, "timestamp_utc": now.isoformat(),
                      "latency_ms": round((monotonic() - started) * 1000, 1),
                      **details}), flush=True)


def reason(exc):
    if isinstance(exc, SmokeFailure):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        return f"http_{exc.response.status_code}"
    return type(exc).__name__


async def call(client, path, payload=None, *, missing_ok=False):
    async with asyncio.timeout(CALL_TIMEOUT):
        response = await (client.get(path) if payload is None else client.post(path, json=payload))
        if missing_ok and response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()


SEAT_PATHS = ("P4", "P1", "P8")


def emit_phase_b(sha, reported):
    for path in SEAT_PATHS:
        if path not in reported:
            emit(path, False, sha, monotonic(), status="NOT RUN (phase B)")
            reported.add(path)


class Smoke:
    def __init__(self, writer, sender, namespace, *, provisioned=False):
        self.writer = writer
        self.sender = sender
        self.namespace = namespace
        self.provisioned = provisioned
        self.project = PREFIX + uuid4().hex
        self.seat = f"{self.project}-smoke-2"
        self.session = {"project": self.project, "session_key": self.project,
                        "session_nonce": uuid4().hex}
        self.reader = {"listen_set": [self.seat], "reader_identity": self.seat}
        self.memory = {"namespace": namespace, "scope": "user", "key": self.project}
        self.credential_names = set()
        self.sha = None
        self.claim_attempted = False
        self.claimed = False
        self.store_attempted = False
        self.threads = {}
        self.cursor = None
        self.wake_passed = False

    async def health(self):
        health = await call(self.writer, "/health")
        require(re.fullmatch(r"[0-9a-f]{7,64}(?:-(?:archive|dirty|unverified))?",
                             health["sha"] or ""), "missing_health_sha")
        if self.sha is None:
            self.sha = health["sha"]
        require(health["inbox_authz_mode"] == "enforce", "inbox_authz_not_enforced")
        require(all(health["checks"].get(key) for key in ("postgres", "embeddings")),
                "service_unusable")
        return health

    async def prepare(self):
        await self.health()
        principals = [await call(client, "/whoami") for client in (self.writer, self.sender)]
        for principal in principals:
            name = principal["name"]
            require(re.fullmatch(PREFIX + r"[0-9a-f]{32}", name)
                    and principal["inbox_address"] == name
                    and principal["listen_set"] == [name]
                    and principal["type"] == "agent" and principal["active"]
                    and principal["key_kind"] == "machine"
                    and not principal["is_admin"] and not principal["is_key_admin"]
                    and not principal["assign_roles"],
                    "credentials_not_disposable")
            require(self.namespace in principal["read_namespaces"], "missing_namespace_read")
        writer, sender = principals
        require(writer["id"] != sender["id"], "identities_must_differ")
        require(self.namespace in writer["write_namespaces"], "missing_namespace_write")
        self.credential_names = {writer["name"], sender["name"]}
        self.memory["user_id"] = writer["name"]
        if self.provisioned:
            self.reader = {"listen_set": [writer["name"]], "reader_identity": writer["name"]}

    def guard_address(self, address):
        require(re.fullmatch(PREFIX + r"[0-9a-f]{32}", self.project)
                and address in (self.project, f"{self.project}-smoke-2"),
                "address_outside_reserved_space")

    async def check_addresses(self, *, claimed):
        targets = {self.project, self.seat} | self.credential_names

        def reserved(address):
            base = (address or "").split("@", 1)[0].lower()
            return base.startswith(PREFIX)

        for target in sorted(targets):
            project = await call(self.writer, f"/memory/project/{target}")
            require(project["canonical"] == target and not project["old_names"],
                    "project_alias_collision")
            role = await call(self.writer, f"/memory/role/{target}", missing_ok=True)
            require(role is None, "role_collision")
            watch = await call(self.writer, f"/session/watch/status?seat={target}")
            require(watch["seat"] == target and watch["state"] == "uncovered"
                    and not watch.get("last_beat") and not watch.get("listen_set"),
                    "watch_collision")
        projects = await call(self.writer, "/session/projects")
        require(projects["status"] == "ok", "projects_unavailable")
        require(all(not reserved(row["project"]) or
                    (claimed and row["project"] == self.project)
                    for row in projects["projects"]), "project_collision")
        roster = await call(self.writer, "/memory/roster",
                            {"include_done": True, "include_expired": True})
        require(roster["status"] == "ok" and isinstance(roster["directory"], list),
                "roster_unavailable")
        watchers = set()
        for row in roster["entries"]:
            identity = row["identity"]
            require(not reserved(identity) and not reserved(row["project"]), "presence_collision")
            if (row.get("watch") or {}).get("state") in ("claimed", "expired"):
                watchers.add(identity)
        for row in roster["directory"]:
            if (row["kind"] == "mailbox" and row["address"] == row["holder"]
                    and row["address"] in self.credential_names):
                continue
            require(not reserved(row["address"]) and not reserved(row["holder"]),
                    "directory_collision")
        for row in roster.get("team") or []:
            require(not reserved(row["address"]) and not reserved(row["holder"]),
                    "directory_collision")
        seats = await call(self.writer, "/session/seats", {})
        # The credential restriction masks session keys while retaining seat addresses.
        require(seats["status"] == "ok"
                and seats.get("refusal_code") in (None, "seat_credentials_private"),
                "seats_unavailable")
        own = 0
        for row in seats["seats"]:
            if not reserved(row["seat"]) and not reserved(row["project"]):
                if row.get("watcher_last_seen"):
                    watchers.add(row["seat"])
                continue
            require(claimed and row["seat"] == self.seat and row["project"] == self.project
                    and row["session_key"] == self.session["session_key"], "seat_collision")
            own += 1
        require(own == int(claimed), "seat_not_verified")
        for identity in sorted(watchers):
            path = "/session/watch/status?" + str(httpx.QueryParams(seat=identity))
            watch = await call(self.writer, path)
            require(not any(reserved(address) for address in watch.get("listen_set") or []),
                    "watch_collision")

    async def store_search(self):
        value = f"Release smoke store and search {self.project}"
        self.store_attempted = True
        stored = await call(self.writer, "/memory/set",
                            {**self.memory, "value": value, "expiration_days": 1})
        require(stored["created"] and stored["key"] == self.project, "store_not_created")
        found = await call(self.writer, "/memory/search", {
            **{key: value for key, value in self.memory.items() if key != "key"},
            "query": value, "limit": 10,
        })
        require(any(row["key"] == self.project and row["value"] == value
                    for row in found["results"]), "search_missed_memory")
        return {"results": len(found["results"])}

    async def send_read(self):
        if not self.provisioned:
            require(self.claimed, "seat_claim_required")
            await self.check_addresses(claimed=True)
        recipient = self.reader["reader_identity"]
        thread = f"{self.project}-p5"
        self.threads[thread] = False
        sent = await call(self.sender, "/memory/send", {
            "to": recipient, "body": thread, "thread_id": thread, "intent": "action",
        })
        self.threads[thread] = sent["status"] == "ok"
        require(self.threads[thread], "send_refused")
        inbox = await call(self.writer, "/memory/inbox", self.reader)
        require(inbox["status"] == "ok"
                and any(row["id"] == sent["id"] and row["to"] == recipient
                        and row["thread_id"] == thread for row in inbox["messages"]),
                "inbox_missed_message")
        return {}

    async def claim(self):
        payload = {**self.session, "provider": "smoke", "preferred_seat": self.seat}
        self.guard_address(payload["project"])
        self.guard_address(payload["preferred_seat"])
        await self.check_addresses(claimed=False)
        self.claim_attempted = True
        claim = await call(self.writer, "/session/claim", payload)
        require(claim["status"] == "ok" and claim["seat"] == self.seat
                and claim["is_new"] and not claim.get("warning")
                and not claim.get("reclaimed_from") and not claim.get("refusal_code"),
                "unexpected_seat_grant")
        self.claimed = True
        return {"seat": self.seat}

    def hold(self, seconds):
        payload = {**self.reader, "timeout_seconds": seconds}
        for address in [payload["reader_identity"], *payload["listen_set"]]:
            self.guard_address(address)
        if self.cursor:
            payload["since"] = self.cursor
        return self.writer.stream("POST", "/memory/inbox/wait", json=payload,
                                  headers={"X-Wait-Stream": "1"}, timeout=seconds + 5)

    async def read_wait(self, response):
        response.raise_for_status()
        reply = json.loads(await response.aread())
        require(reply["status"] in ("ok", "timeout") and not reply.get("refused_addresses")
                and not reply.get("refusal_code"), "wait_refused")
        require(not reply.get("wakes"), "unexpected_wake_rows")
        self.cursor = reply["cursor"]
        return reply

    async def send_wake(self, path):
        require(self.claimed, "seat_claim_required")
        thread = f"{self.project}-{path.lower()}"
        payload = {"to": self.seat, "body": thread, "thread_id": thread, "intent": "action"}
        self.guard_address(payload["to"])
        await self.check_addresses(claimed=True)
        async with asyncio.timeout(WAKE_TIMEOUT + CALL_TIMEOUT):
            async with self.hold(WAKE_TIMEOUT) as response:
                response.raise_for_status()
                self.threads[thread] = False

                async def receive():
                    return await self.read_wait(response), monotonic()

                started = monotonic()
                waiter = asyncio.create_task(receive())
                try:
                    sent = await call(self.sender, "/memory/send", payload)
                    self.threads[thread] = sent.get("status") == "ok"
                    result, ended = await waiter
                finally:
                    if not waiter.done():
                        waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
        latency = round((ended - started) * 1000, 1)
        require(sent["status"] == "ok" and result["status"] == "ok"
                and any(row["id"] == sent["id"] and row["to"] == self.seat
                        and row["thread_id"] == thread for row in result["messages"]),
                "held_wait_missed_message")
        self.wake_passed = True
        return {"wake_latency_ms": latency, "waited_seconds": result["waited_seconds"]}

    async def across_restart(self):
        require(self.wake_passed, "p1_required_before_restart")
        before = await self.health()
        require(before["sha"] == self.sha, "restart_changed_sha")
        async with asyncio.timeout(RESTART_TIMEOUT):
            async with self.hold(RESTART_TIMEOUT) as response:
                response.raise_for_status()
                print("Restart the service now.", file=sys.stderr, flush=True)
                result = await self.read_wait(response)
            require(result["status"] == "timeout" and not result["messages"]
                    and result["waited_seconds"] < RESTART_TIMEOUT,
                    "hold_did_not_return_on_shutdown")
            while True:
                try:
                    after = await self.health()
                except (httpx.HTTPError, TimeoutError, SmokeFailure):
                    pass
                else:
                    if after["started_at"] != before["started_at"]:
                        require(after["sha"] == self.sha, "restart_changed_sha")
                        break
                await asyncio.sleep(1)
        return {"started_before_utc": before["started_at"], "started_after_utc": after["started_at"],
                **await self.send_wake("P8")}

    async def cleanup(self):
        results = {"run_id": self.project, "wake_rows_created": 0}
        errors = []

        async def clean(label, client, route, payload, field, accepted=None):
            try:
                reply = await call(client, route, payload)
                require(reply["status"] in ("ok", "not_found")
                        and not reply.get("refusal_code"), "cleanup_refused")
                value = reply[field]
                require(accepted is None or value in accepted, "cleanup_unconfirmed")
                results[label] = value
            except Exception as exc:
                errors.append(f"{label}:{reason(exc)}")

        for thread, sent in self.threads.items():
            await clean(thread.rsplit("-", 1)[-1] + "_inbox_retired", self.writer,
                        "/memory/inbox/resolve-thread", {**self.reader, "thread_id": thread},
                        "resolved", {1} if sent else {0, 1})
        if self.claim_attempted:
            await clean("seat_released", self.writer, "/session/release",
                        {**self.session, "evidence": "performed"}, "released",
                        {self.seat} if self.claimed else None)
            await clean("project_root", self.writer, "/memory/forget", {
                "namespace": self.namespace, "key": f"project/{self.project}",
                "scope": "project-root", "user_id": "global", "project": self.project,
            }, "status", {"ok", "not_found"})
        if self.store_attempted:
            await clean("stored_memory", self.writer, "/memory/forget", self.memory,
                        "status", {"ok", "not_found"})
        return results, errors

    async def run(self, restart, reported=None):
        if reported is None:
            reported = set()
        paths = [("P3", self.store_search)]
        if not self.provisioned:
            paths.extend([("P4", self.claim), ("P1", lambda: self.send_wake("P1"))])
            if restart:
                paths.append(("P8", self.across_restart))
        paths.append(("P5", self.send_read))
        ok = True
        setup_error = None
        try:
            try:
                await self.prepare()
            except (Exception, asyncio.CancelledError) as exc:
                setup_error = reason(exc)
            for path, operation in paths:
                started = monotonic()
                try:
                    require(setup_error is None, setup_error)
                    details = await operation()
                except (Exception, asyncio.CancelledError) as exc:
                    if isinstance(exc, asyncio.CancelledError):
                        setup_error = "interrupted"
                    ok = False
                    emit(path, False, self.sha, started, reason=reason(exc))
                else:
                    emit(path, True, self.sha, started, **details)
                reported.add(path)
            if self.provisioned:
                emit_phase_b(self.sha, reported)
            elif not restart:
                emit("P8", False, self.sha, monotonic(), status="NOT RUN")
                reported.add("P8")
        finally:
            started = monotonic()
            try:
                results, errors = await self.cleanup()
            except asyncio.CancelledError:
                results, errors = {"run_id": self.project}, ["interrupted"]
            emit("cleanup", not errors, self.sha, started, **results, errors=errors)
        if not ok or errors:
            return 1
        if self.provisioned:
            print(f"release smoke PARTIAL at {self.sha}: P3 PASS, P5 PASS, "
                  "P1/P4/P8 NOT RUN (phase B, decision/smoke-provision-scope-r3-split-2026-12-30)",
                  flush=True)
        return 3 if self.provisioned or not restart else 0


async def run_cli(args, reported):
    writer, sender = credentials(args.credentials)
    url = httpx.URL(args.url)
    require(url.scheme == "https" or (url.scheme == "http" and url.host in
            {"localhost", "127.0.0.1", "::1"}), "https_required")
    require(not (url.username or url.password or url.query or url.fragment)
            and url.path in ("", "/"), "base_url_required")
    options = {"base_url": url, "trust_env": False, "timeout": CALL_TIMEOUT}
    async with (
        httpx.AsyncClient(**options, headers={"Authorization": f"Bearer {writer}"}) as writer_client,
        httpx.AsyncClient(**options, headers={"Authorization": f"Bearer {sender}"}) as sender_client,
    ):
        smoke = Smoke(writer_client, sender_client, args.namespace, provisioned=args.provisioned)
        return await smoke.run(args.across_restart, reported)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="Base URL of the running service")
    parser.add_argument("--namespace", required=True, help="Server's primary namespace")
    parser.add_argument("--credentials", required=True, help="Path to the mode-0600 token file")
    parser.add_argument("--across-restart", action="store_true")
    parser.add_argument("--provisioned", action="store_true",
                        help="Run the seat-free checks with a smoke-provisioned pair")
    args = parser.parse_args()
    started = monotonic()
    reported = set()
    try:
        code = asyncio.run(run_cli(args, reported))
    except (Exception, KeyboardInterrupt) as exc:
        code = 1
        paths = ["P3", "P5"] if args.provisioned else [
            "P3", "P4", "P1", "P5", *(["P8"] if args.across_restart else []),
        ]
        for path in paths:
            if path not in reported:
                emit(path, False, None, started, reason=reason(exc))
        if args.provisioned:
            emit_phase_b(None, reported)
        elif not args.across_restart and "P8" not in reported:
            emit("P8", False, None, started, status="NOT RUN")
    print(json.dumps({"exit_code": code, "result": {0: "PASS", 1: "FAIL", 3: "PARTIAL"}[code]}),
          flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
