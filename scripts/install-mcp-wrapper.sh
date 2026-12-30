#!/bin/bash
# MCP bridge release wrapper — the box's bridge moves only when this sweep
# moves $PYENV_ROOT/engram-bridge/current. Default is read-only status.
#
# Usage:
#   ./scripts/install-mcp-wrapper.sh                  # --status
#   ./scripts/install-mcp-wrapper.sh --status
#   ./scripts/install-mcp-wrapper.sh --stage FULL_SHA
#   ./scripts/install-mcp-wrapper.sh --activate FULL_SHA   # also rollback
#   ./scripts/install-mcp-wrapper.sh --migrate OLD_SHA     # resumable
#
# There is no editable install. Stage always uses `git archive` of the
# requested commit, never the working tree.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(dirname "$SCRIPT_DIR")"
export ENGRAM_BRIDGE_APP_DIR="$APP_DIR"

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
    echo "ERROR: no python3 to run bridge_release.py" >&2
    exit 1
}

exec "$TOOLING_PY" "$SCRIPT_DIR/bridge_release.py" "$@"
