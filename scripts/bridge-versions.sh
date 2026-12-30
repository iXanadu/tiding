#!/bin/bash
# Read-only fleet probe of MCP bridge releases.
#
# Operator supplies the expected inventory (fleet active + fleet hosts
# --remote mapping, including local). One line per box:
#   NAME  HOST
# HOST is `local` for this box, otherwise an ssh target as the runtime user.
#
# Usage:
#   scripts/bridge-versions.sh --inventory FILE [--ssh ssh] [--batch 4]
#
# Prints a timestamped line per expected box. Continues on gaps and exits
# nonzero if any box is LEGACY, DRIFT, UNKNOWN, UNREACHABLE or missing.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
INVENTORY=""
SSH="ssh"
BATCH="4"

while [ $# -gt 0 ]; do
    case "$1" in
        --inventory) INVENTORY="$2"; shift 2 ;;
        --ssh) SSH="$2"; shift 2 ;;
        --batch) BATCH="$2"; shift 2 ;;
        -h|--help)
            grep '^# ' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "usage: $0 --inventory FILE [--ssh ssh] [--batch N]" >&2
            exit 2
            ;;
    esac
done

[ -n "$INVENTORY" ] && [ -f "$INVENTORY" ] || {
    echo "ERROR: --inventory FILE is required" >&2
    exit 2
}

resolve_tooling_python() {
    if [ -n "${ENGRAM_BRIDGE_PYTHON:-}" ] && [ -x "${ENGRAM_BRIDGE_PYTHON}" ]; then
        echo "$ENGRAM_BRIDGE_PYTHON"
        return 0
    fi
    if command -v pyenv >/dev/null 2>&1; then
        local p
        p="$(pyenv which python 2>/dev/null || true)"
        if [ -n "$p" ] && [ -x "$p" ]; then
            echo "$p"
            return 0
        fi
    fi
    command -v python3
}

TOOLING_PY="$(resolve_tooling_python)" || {
    echo "ERROR: no python3" >&2
    exit 1
}

exec "$TOOLING_PY" "$SCRIPT_DIR/bridge_release.py" \
    --versions "$INVENTORY" --ssh "$SSH" --batch "$BATCH"
