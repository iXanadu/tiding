"""Shared readiness rule for the server's health response and CLI probes."""

import json
import sys
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener


def health_usable(status_code: int, payload: object) -> bool:
    if status_code != 200 or not isinstance(payload, dict):
        return False
    checks = payload.get("checks")
    return (
        isinstance(checks, dict)
        and checks.get("postgres") is True
        and checks.get("embeddings") is True
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: health_usable.py HEALTH_URL", file=sys.stderr)
        return 2
    url = sys.argv[1]
    try:
        with build_opener(_NoRedirect()).open(url, timeout=8) as response:
            code = response.status
            payload = json.load(response)
    except HTTPError as exc:
        print(f"HTTP {exc.code}")
        return 1
    except (OSError, ValueError):
        return 1
    print(json.dumps(payload, separators=(",", ":")))
    return 0 if health_usable(code, payload) else 1


if __name__ == "__main__":
    raise SystemExit(main())
