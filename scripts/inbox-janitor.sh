#!/usr/bin/env bash
# Deprecated: the server runs inbox climb and sweep hourly by default.
# This legacy script calls the manual admin endpoints using a janitor token.
set -euo pipefail

KEYS="${ENGRAM_KEYS_FILE:-$HOME/.config/engram.keys}"
BASE="${ENGRAM_API_URL:-http://localhost:8920}"
TOKEN=$(grep '^janitor=' "$KEYS" | head -1 | cut -d= -f2-)
if [ -z "$TOKEN" ]; then
    echo "$(date -u +%FT%TZ) janitor: no janitor token in $KEYS — aborting" >&2
    exit 1
fi

for pass in climb sweep; do
    out=$(curl -sS -m 60 -X POST -H "Authorization: Bearer $TOKEN" \
          -H "Content-Type: application/json" -d '' \
          "$BASE/admin/inbox/$pass") || {
        echo "$(date -u +%FT%TZ) janitor: $pass FAILED" >&2
        continue
    }
    # One line per pass: enough to audit, never the row bodies.
    echo "$(date -u +%FT%TZ) janitor $pass: $(printf '%s' "$out" | head -c 400)"
done
