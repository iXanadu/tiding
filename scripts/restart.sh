#!/bin/bash
# Restart engram service
#
# Usage:
#   ./scripts/restart.sh

set -e

LABEL="com.engram"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(dirname "$SCRIPT_DIR")"
EXPECTED_HEAD="$(git -C "$APP_DIR" rev-parse HEAD 2>/dev/null || true)"

# Classify startup DDL from this tree against the live database while the
# old process still serves. Catalog checks only — no relation-locking DDL.
PF_PY="$("$SCRIPT_DIR/resolve-venv-python.sh" engram-3.12 python 2>/dev/null)" ||
    PF_PY="$(command -v python3 || command -v python)"
if ! (cd "$APP_DIR" && "$PF_PY" -m server.db --preflight); then
    echo "Refusing to stop the running service: startup DDL is not current (needed statements above)."
    echo "The old process is still serving. Apply those statements as a deliberate step, then rerun restart.sh."
    exit 1
fi
if ! (cd "$APP_DIR" && "$PF_PY" -m server.db --wait-xact); then
    echo "Refusing to stop the running service: a long transaction still holds locks on memories or request_log (details above)."
    echo "The old process is still serving. Query text is never printed."
    exit 1
fi

supervisor_ok=1
if [[ "$(uname)" == "Darwin" ]]; then
    # launchctl print reads the system domain without root. When the daemon
    # runs as this user, SIGTERM needs no root either and KeepAlive brings it
    # back, so a routine restart works on a host without passwordless sudo.
    PID="$(launchctl print "system/${LABEL}" 2>/dev/null | awk -F'= ' '/^[[:space:]]*pid =/{print $2; exit}')"
    if [[ -z "${PID:-}" ]]; then
        echo "Service not running. Use ./scripts/start.sh to start."
        exit 1
    fi
    if [[ "$(ps -o uid= -p "$PID" | tr -d ' ')" == "$(id -u)" ]]; then
        kill -TERM "$PID"
        for _ in $(seq 1 30); do
            kill -0 "$PID" 2>/dev/null || break
            sleep 1
        done
        if kill -0 "$PID" 2>/dev/null; then
            echo "pid $PID still alive 30s after SIGTERM; not escalating. Investigate."
            exit 1
        fi
    else
        sudo launchctl kickstart -k "system/${LABEL}" || supervisor_ok=0
    fi
    echo "Service restarted"

elif [[ "$(uname)" == "Linux" ]]; then
    sudo systemctl restart engram || supervisor_ok=0
    echo "Service restarted"
fi

# Wait and verify. POLL, don't sleep-once: startup loads the embedding model
# (several seconds on MPS, longer on a cold cache), so a single 2s probe cried
# WARNING on virtually every healthy restart. An alarm that is usually wrong
# trains the next operator to ignore the one time it is right, which is worse
# than printing nothing at all.
HEALTH_PY="$("$SCRIPT_DIR/resolve-venv-python.sh" engram-3.12 python 2>/dev/null)" ||
    HEALTH_PY="$(command -v python3 || command -v python)"
ENGRAM_URL="${ENGRAM_URL:-http://localhost:8920}"
HEALTH_TIMEOUT="${ENGRAM_HEALTH_TIMEOUT:-45}"
short="${EXPECTED_HEAD:0:7}"
healthy=0
health_sha=""
HEALTH_JSON=""
for ((i = 0; i < HEALTH_TIMEOUT; i++)); do
    if HEALTH_JSON="$("$HEALTH_PY" "$SCRIPT_DIR/health_usable.py" "${ENGRAM_URL%/}/health")"; then
        health_sha="$("$HEALTH_PY" -c 'import json,sys; print(json.loads(sys.argv[1]).get("sha") or "")' "$HEALTH_JSON" 2>/dev/null || true)"
        sha_ok=0
        case "$health_sha" in
            "$short"|"$short"-*) sha_ok=1 ;;
        esac
        if [[ "$sha_ok" == "1" && -n "$short" ]]; then
            healthy=1
            break
        fi
    fi
    sleep 1
done

if [[ "$healthy" == "1" && "$supervisor_ok" == "1" ]]; then
    echo "Health check: usable (${i}s) — $HEALTH_JSON"
    exit 0
fi
# Do not let a failed supervisor command skip this message (set -e).
if [[ "$healthy" != "1" && -n "$health_sha" && -n "$short" ]]; then
    echo "Health check: usable but not the new tree — expected sha $short (HEAD $EXPECTED_HEAD), got ${health_sha:-none}"
elif [[ "$healthy" != "1" ]]; then
    echo "Health check failed after ${HEALTH_TIMEOUT}s — check logs"
fi
if [[ "$supervisor_ok" != "1" ]]; then
    echo "The supervisor restart command also failed."
fi
if [[ "$(uname)" == "Darwin" ]]; then
    echo "  tail -f $APP_DIR/logs/engram.err"
else
    echo "  journalctl -u engram -f"
fi
echo "The previous process was already stopped. Restore service by checking out the sha you recorded before pull (see docs/deployment.md), then rerun restart.sh from that tree."
exit 1
