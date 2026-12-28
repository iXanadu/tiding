#!/bin/bash
# Restart engram service
#
# Usage:
#   ./scripts/restart.sh

set -e

LABEL="com.engram"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(dirname "$SCRIPT_DIR")"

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
        sudo launchctl kickstart -k "system/${LABEL}"
    fi
    echo "Service restarted"

elif [[ "$(uname)" == "Linux" ]]; then
    sudo systemctl restart engram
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
healthy=0
for ((i = 0; i < HEALTH_TIMEOUT; i++)); do
    if HEALTH_JSON="$("$HEALTH_PY" "$SCRIPT_DIR/health_usable.py" "${ENGRAM_URL%/}/health")"; then
        healthy=1
        break
    fi
    sleep 1
done
if [[ "$healthy" == "1" ]]; then
    echo "Health check: usable (${i}s) — $HEALTH_JSON"
else
    echo "WARNING: still unhealthy after ${HEALTH_TIMEOUT}s — check logs"
    if [[ "$(uname)" == "Darwin" ]]; then
        echo "  tail -f $APP_DIR/logs/engram.err"
    else
        echo "  journalctl -u engram -f"
    fi
fi
