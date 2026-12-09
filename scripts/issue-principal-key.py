#!/usr/bin/env python3
"""Issue a named key and install it into a new local identity file."""

import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")
TOKEN = re.compile(r"engram_[A-Za-z0-9_-]{43}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def install_key():
    identity = os.environ.get("ENGRAM_IDENTITY", "")
    key = os.environ.get("ENGRAM_KEY_NAME", "")
    principal = os.environ.get("ENGRAM_PRINCIPAL", "")
    if not NAME.fullmatch(identity) or not NAME.fullmatch(key) or key == "default":
        return "Set a valid ENGRAM_IDENTITY and a non-default ENGRAM_KEY_NAME."
    if not principal or principal in (".", "..") or "/" in principal:
        return "Set ENGRAM_PRINCIPAL to the target principal's name."

    token_file = os.environ.get("ENGRAM_ADMIN_TOKEN_FILE")
    admin_token = os.environ.get("ENGRAM_ADMIN_TOKEN")
    if bool(token_file) == bool(admin_token):
        return "Set exactly one of ENGRAM_ADMIN_TOKEN or ENGRAM_ADMIN_TOKEN_FILE."
    if token_file:
        admin_token = Path(token_file).read_text(encoding="utf-8").strip()
    if not admin_token or not admin_token.isascii() or any(c.isspace() for c in admin_token):
        return "Invalid admin token."

    url = os.environ.get("ENGRAM_API_URL", "http://localhost:8920").rstrip("/")
    origin = urlsplit(url)
    if (not origin.hostname or origin.username is not None or origin.path
            or origin.query or origin.fragment
            or not (origin.scheme == "https" or (
                origin.scheme == "http" and origin.hostname in ("localhost", "127.0.0.1", "::1")
            ))):
        return "ENGRAM_API_URL must be an HTTPS origin or an HTTP loopback origin."

    directory = Path.home() / ".config" / "engram" / "identities"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = directory / identity
    if os.path.lexists(destination):
        return "The identity file already exists."

    request = Request(
        f"{url}/admin/principals/{quote(principal, safe='')}/keys",
        data=json.dumps({"name": key}).encode(),
        headers={"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"},
        method="POST",
    )
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory) as identity_file:
        os.fchmod(identity_file.fileno(), 0o600)
        try:
            with opener.open(request, timeout=15) as response:
                issued = json.load(response)
        except HTTPError as exc:
            return f"Key issue failed (HTTP {exc.code})."
        raw_token = issued.get("raw_token", "")
        if not isinstance(raw_token, str) or not TOKEN.fullmatch(raw_token):
            return "The server returned an invalid credential response."
        try:
            identity_file.write(f"memory_api_url={url}\nmemory_api_token={raw_token}\n")
            identity_file.flush()
            os.fsync(identity_file.fileno())
            os.link(identity_file.name, destination)
        except OSError:
            return "Key issued but the identity could not be installed. Revoke the issued key."
    return None


def main():
    if len(sys.argv) != 1:
        print("Pass settings through the environment.", file=sys.stderr)
        return 1
    try:
        error = install_key()
    except (OSError, ValueError, AttributeError):
        error = "Could not issue and install the key. Check the key inventory before retrying."
    if error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
