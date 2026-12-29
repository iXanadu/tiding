#!/bin/bash
# Restart engram service
#
# Usage:
#   ./scripts/restart.sh

set -e

LABEL="com.engram"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(dirname "$SCRIPT_DIR")"
SHA_FILE="$APP_DIR/.engram-running-sha"
NEW_SHA="$(git -C "$APP_DIR" rev-parse HEAD 2>/dev/null || true)"
if [[ -f "$SHA_FILE" ]]; then
    PREV_SHA="$(tr -d '[:space:]' < "$SHA_FILE")"
else
    PREV_SHA="$NEW_SHA"
fi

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

restart_os_service() {
    if [[ "$(uname)" == "Darwin" ]]; then
        # launchctl print reads the system domain without root. When the daemon
        # runs as this user, SIGTERM needs no root either and KeepAlive brings it
        # back, so a routine restart works on a host without passwordless sudo.
        PID="$(launchctl print "system/${LABEL}" 2>/dev/null | awk -F'= ' '/^[[:space:]]*pid =/{print $2; exit}')"
        if [[ -z "${PID:-}" ]]; then
            echo "Service not running. Use ./scripts/start.sh to start."
            return 1
        fi
        if [[ "$(ps -o uid= -p "$PID" | tr -d ' ')" == "$(id -u)" ]]; then
            kill -TERM "$PID"
            for _ in $(seq 1 30); do
                kill -0 "$PID" 2>/dev/null || break
                sleep 1
            done
            if kill -0 "$PID" 2>/dev/null; then
                echo "pid $PID still alive 30s after SIGTERM; not escalating. Investigate."
                return 1
            fi
        else
            sudo launchctl kickstart -k "system/${LABEL}"
        fi
        echo "Service restarted"
    elif [[ "$(uname)" == "Linux" ]]; then
        sudo systemctl restart engram
        echo "Service restarted"
    fi
}

# Wait and verify. POLL, don't sleep-once: startup loads the embedding model
# (several seconds on MPS, longer on a cold cache), so a single 2s probe cried
# WARNING on virtually every healthy restart. An alarm that is usually wrong
# trains the next operator to ignore the one time it is right, which is worse
# than printing nothing at all.
wait_until_healthy() {
    HEALTH_PY="$("$SCRIPT_DIR/resolve-venv-python.sh" engram-3.12 python 2>/dev/null)" ||
        HEALTH_PY="$(command -v python3 || command -v python)"
    ENGRAM_URL="${ENGRAM_URL:-http://localhost:8920}"
    HEALTH_TIMEOUT="${ENGRAM_HEALTH_TIMEOUT:-45}"
    healthy=0
    HEALTH_JSON=""
    local i
    for ((i = 0; i < HEALTH_TIMEOUT; i++)); do
        if HEALTH_JSON="$("$HEALTH_PY" "$SCRIPT_DIR/health_usable.py" "${ENGRAM_URL%/}/health")"; then
            healthy=1
            break
        fi
        sleep 1
    done
    HEALTH_WAITED="$i"
}

restart_os_service
wait_until_healthy
if [[ "$healthy" == "1" ]]; then
    echo "Health check: usable (${HEALTH_WAITED}s) — $HEALTH_JSON"
    if [[ -n "$NEW_SHA" ]]; then
        printf '%s\n' "$NEW_SHA" > "$SHA_FILE"
    fi
    exit 0
fi

echo "Health check failed after ${HEALTH_TIMEOUT}s; rolling back to ${PREV_SHA:-unknown}"
if [[ "$(uname)" == "Darwin" ]]; then
    echo "  tail -f $APP_DIR/logs/engram.err"
else
    echo "  journalctl -u engram -f"
fi
if [[ -z "$PREV_SHA" ]]; then
    echo "No recorded sha to restore. The supervisor is respawning this tree."
    exit 1
fi
if ! git -C "$APP_DIR" checkout --force "$PREV_SHA"; then
    echo "git checkout $PREV_SHA failed; restore the tree by hand."
    exit 1
fi
echo "Checked out $PREV_SHA; restarting the previous tree"
restart_os_service
wait_until_healthy
if [[ "$healthy" == "1" ]]; then
    echo "Health check after rollback: usable (${HEALTH_WAITED}s) — $HEALTH_JSON"
    printf '%s\n' "$PREV_SHA" > "$SHA_FILE"
else
    echo "Rollback tree also failed health after ${HEALTH_TIMEOUT}s"
fi
# A failed start costs at most HEALTH_TIMEOUT plus the old start time; the
# old tree is restored automatically. This branch always fails.
exit 1
