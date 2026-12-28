#!/usr/bin/env python3
"""Check standby health, restore age, and authenticated memory reads."""

import argparse
from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
import os
import re
import socket
import stat
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


ALLOWED_ROUTES = frozenset({
    ("GET", "/health"),
    ("POST", "/memory/search"),
    ("POST", "/memory/get"),
})


class ProbeError(Exception):
    """An error with a fixed, output-safe diagnostic."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(3, "Invalid arguments. See --help.\n")


def read_token(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as handle:
        mode = os.fstat(handle.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ProbeError("Token file must be a regular file with mode 0600.")
        token = handle.read().strip()
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
        raise ProbeError("Invalid token file contents.")
    return token


def request_json(opener, origin, method, path, timeout, *, token=None, payload=None):
    if (method, path) not in ALLOWED_ROUTES:
        raise ProbeError("Route is outside the read-only allowlist.")
    headers = {"Accept": "application/json"}
    data = None
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    try:
        request = Request(origin + path, method=method, headers=headers, data=data)
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                raise ProbeError(f"HTTP {response.status}")
            body = json.load(response)
    except HTTPError as exc:
        exc.close()
        raise ProbeError(f"HTTP {exc.code}") from None
    except (TimeoutError, socket.timeout):
        raise ProbeError("timeout") from None
    except URLError as exc:
        detail = "timeout" if isinstance(exc.reason, (TimeoutError, socket.timeout)) else "connection error"
        raise ProbeError(detail) from None
    except (OSError, HTTPException):
        raise ProbeError("connection error") from None
    except (ValueError, RecursionError):
        raise ProbeError("invalid JSON response") from None
    if not isinstance(body, dict):
        raise ProbeError("expected a JSON object")
    return body


def probe(origin, token, namespace, timeout, max_lag):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    checks = []

    def check(method, path, validate, payload=None):
        result = {"check": path, "status": "ok"}
        start = time.monotonic()
        try:
            body = request_json(
                opener, origin, method, path, timeout,
                token=token if payload is not None else None, payload=payload,
            )
            value = validate(body, result)
        except ProbeError as exc:
            result.update(status="failed", detail=str(exc))
            value = None
        result["elapsed_ms"] = round((time.monotonic() - start) * 1000, 1)
        checks.append(result)
        return value

    def health(body, result):
        sha = body.get("sha")
        if not isinstance(sha, str) or not re.fullmatch(
            r"[0-9a-f]{7,64}(?:-archive|-dirty|-unverified)?|unknown", sha
        ):
            raise ProbeError("missing or invalid server SHA")
        try:
            stamp = datetime.fromisoformat(body["data_as_of"].replace("Z", "+00:00"))
            if stamp.utcoffset() is None:
                raise ValueError
            stamp = stamp.astimezone(timezone.utc)
        except (KeyError, AttributeError, ValueError, OverflowError):
            raise ProbeError("missing or invalid data_as_of") from None
        age_hours = (datetime.now(timezone.utc) - stamp).total_seconds() / 3600
        result.update(
            sha=sha.replace(token, "[redacted]"), data_as_of=stamp.isoformat(),
            age_hours=round(age_hours, 3),
        )
        if age_hours > max_lag and body.get("status") in ("ok", "degraded"):
            result.update(status="stale", detail="restore lag exceeded")
        # Standby index diagnostics do not change its status. Keep the
        # explicit status gate here to enforce standby freshness/readiness.
        elif body.get("status") != "ok":
            raise ProbeError("health status is not ok")

    def search(body, result):
        hits = body.get("results")
        if body.get("status") != "ok" or not isinstance(hits, list):
            raise ProbeError("invalid search response")
        if not hits:
            raise ProbeError("search returned no shared memories")
        key = hits[0].get("key") if isinstance(hits[0], dict) else None
        if not isinstance(key, str) or not key:
            raise ProbeError("search result has no key")
        return key

    def get(body, result):
        memory = body.get("memory")
        if body.get("status") != "ok" or not isinstance(memory, dict) or memory.get("key") != key:
            raise ProbeError("get did not return the requested memory")

    check("GET", "/health", health)
    if checks[-1]["status"] != "ok":
        return (2 if checks[-1]["status"] == "stale" else 1), checks
    partition = {"namespace": namespace, "scope": "shared", "user_id": "global"}
    key = check("POST", "/memory/search", search, {
        **partition, "query": "standby health check", "limit": 1,
    })
    if key is None:
        return 1, checks
    check("POST", "/memory/get", get, {**partition, "key": key})
    return (0 if checks[-1]["status"] == "ok" else 1), checks


def main(argv=None):
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--url", default=os.environ.get("ENGRAM_STANDBY_API_URL"))
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--namespace", default="fleet")
    parser.add_argument("--timeout", type=float, default=10, help="socket timeout in seconds")
    parser.add_argument("--max-lag", type=float, default=26, help="maximum restore age in hours")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not args.url or any(char.isspace() or ord(char) < 32 for char in args.url):
            raise ValueError
        url = urlsplit(args.url)
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username is not None or url.path not in ("", "/")
                or "?" in args.url or "#" in args.url or url.port == 0):
            raise ValueError
        if (not args.namespace.strip() or not math.isfinite(args.timeout) or args.timeout <= 0
                or not math.isfinite(args.max_lag) or args.max_lag < 0):
            raise ValueError
    except ValueError:
        parser.error("invalid URL, namespace, timeout or max lag")
    try:
        token = read_token(args.token_file)
    except (OSError, ValueError, ProbeError) as exc:
        detail = str(exc) if isinstance(exc, ProbeError) else "Could not read token file."
        if args.json:
            print(json.dumps({"exit_code": 3, "error": detail, "checks": []}))
        else:
            print(detail, file=sys.stderr)
        return 3

    code, checks = probe(f"{url.scheme}://{url.netloc}", token, args.namespace, args.timeout, args.max_lag)
    if args.json:
        print(json.dumps({"exit_code": code, "checks": checks}))
    else:
        for check in checks:
            details = " ".join(
                f"{name}={check[name]}"
                for name in ("sha", "data_as_of", "age_hours", "detail") if name in check
            )
            print(f"{check['check']} {check['status']} ({check['elapsed_ms']} ms) {details}".rstrip())
    return code


if __name__ == "__main__":
    sys.exit(main())
