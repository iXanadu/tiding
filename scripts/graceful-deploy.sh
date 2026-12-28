#!/usr/bin/env bash
# DEPLOY-2 — deploy engram without hard-killing in-flight requests.
#
# `scripts/restart.sh` uses `launchctl kickstart -k`, which SIGKILLs. Engram is
# fleet infrastructure: every agent on every box reads and writes through it, so
# a hard kill drops whatever was mid-flight for all of them. Six of those on
# 2026-08-01, each ~4s of fleet-wide refusal, while the owner had live sessions
# on other projects.
#
# This sends SIGTERM instead. uvicorn stops accepting, finishes in-flight
# requests, then exits; launchd (KeepAlive=true) restarts it. Same restart, but
# requests that were already running get to finish.
#
# It also does what the old script did not: state who is live BEFORE acting,
# measure the actual gap, and verify the thing it just deployed is serving.
#
#   scripts/graceful-deploy.sh              # pull + graceful restart + verify
#   scripts/graceful-deploy.sh --no-pull    # restart only (prod already at target)
#   scripts/graceful-deploy.sh --dry-run    # show what would happen, touch nothing
set -uo pipefail

APP_DIR="${ENGRAM_APP_DIR:-/opt/srv/engram}"
LABEL="com.engram"
ENGRAM_URL="${ENGRAM_URL:-http://localhost:8920}"
HEALTH="${ENGRAM_URL%/}/health"
PULL=1; DRY=0
for a in "$@"; do
    case "$a" in
        --no-pull) PULL=0 ;;
        --dry-run) DRY=1 ;;
        *) echo "unknown arg: $a" >&2; exit 2 ;;
    esac
done

say() { printf '%s\n' "$*"; }
die() { printf '⛔ %s\n' "$*" >&2; exit 1; }

# --- 1. Who is live? Stated, not assumed -------------------------------------
# Not a gate: a restart is legitimate with sessions running. But "I did not know
# anyone was there" and "I decided it was worth it" are different, and only the
# second is defensible after the fact.
say "── live sessions ──"
# DEPLOY-6: this check spent its whole life printing "proceeding blind" on the
# box we deploy FROM — there is no psql on this host at all — so it never once
# listed a session, while reading like coverage. The SQL was always right; the
# tool was simply absent. It now falls back to the app's own driver (asyncpg is
# in the server venv by definition; psycopg is not installed anywhere).
# If it genuinely cannot look, it must say THAT — "nobody checked" and "nobody
# is here" are opposite facts and only one of them is safe to deploy on.
_ROSTER_SQL="
        SELECT key, round(EXTRACT(EPOCH FROM (NOW()-last_used_at)))||'s ago'
        FROM memories WHERE scope='presence'
          AND last_used_at > NOW() - interval '10 minutes'
        ORDER BY last_used_at DESC;"
LISTED=0
if command -v psql >/dev/null 2>&1; then
    if OUT="$(psql -d engram -t -A -F' · ' -c "$_ROSTER_SQL" 2>/dev/null)"; then
        printf '%s\n' "$OUT" | sed 's/^/  /'
        LISTED=1
    fi
fi
if [[ $LISTED -eq 0 ]]; then
    VENV_PY="$("$APP_DIR/scripts/resolve-venv-python.sh" engram-3.12 2>/dev/null || true)"
    if [[ -n "${VENV_PY:-}" && -x "${VENV_PY:-/nonexistent}" ]]; then
        # cd into APP_DIR: cwd decides which tree `server.config` resolves to.
        if OUT="$(cd "$APP_DIR" && "$VENV_PY" - <<'PY' 2>/dev/null
import asyncio, asyncpg
from server.config import settings

SQL = """SELECT key, round(EXTRACT(EPOCH FROM (NOW()-last_used_at)))||'s ago' AS age
         FROM memories WHERE scope='presence'
           AND last_used_at > NOW() - interval '10 minutes'
         ORDER BY last_used_at DESC"""

async def main():
    conn = await asyncpg.connect(settings.dsn)
    try:
        for r in await conn.fetch(SQL):
            print(f"{r['key']} \u00b7 {r['age']}")
    finally:
        await conn.close()

asyncio.run(main())
PY
        )"; then
            if [[ -n "$OUT" ]]; then
                printf '%s\n' "$OUT" | sed 's/^/  /'
            else
                say "  none beating in the last 10 minutes"
            fi
            LISTED=1
        fi
    fi
fi
if [[ $LISTED -eq 0 ]]; then
    say "  ⛔ COULD NOT LOOK — no psql, and the server venv would not answer."
    say "     This is NOT 'nobody is here'. Nobody checked. Deploy accordingly."
fi

# --- 2. Rollback target, known BEFORE we move ---------------------------------
cd "$APP_DIR" || die "no $APP_DIR"
[[ -n "$(git status --porcelain)" ]] && die "prod tree is dirty — refusing to deploy over local changes"
PREV="$(git rev-parse --short HEAD)"
say ""
say "── target ──"
say "  rollback SHA : $PREV   (git checkout $PREV && rerun this script --no-pull)"

if [[ $PULL -eq 1 ]]; then
    if [[ $DRY -eq 1 ]]; then
        git fetch -q origin 2>/dev/null || true
        say "  would pull   : $PREV → $(git rev-parse --short origin/main 2>/dev/null || echo '?')"
    else
        # DEPLOY-5: this used to blame a divergence for EVERY pull failure.
        # Measured 2026-08-26: under sudo the pull dies on "Host key
        # verification failed" (root has its own known_hosts), and the script
        # reported "prod has diverged" — sending the operator to hunt a
        # divergence that did not exist, mid-deploy. Report what git said, and
        # only say "diverged" when git says so.
        if ! PULL_ERR="$(git pull --ff-only 2>&1)"; then
            case "$PULL_ERR" in
                *"Host key verification failed"*|*"Could not read from remote"*|\
                *"Could not resolve host"*|*"Connection refused"*|\
                *"Connection timed out"*|*"Permission denied"*)
                    die "cannot reach the remote — the prod tree is FINE, nothing has diverged.
   git said: ${PULL_ERR}
   If this ran under sudo: root has its own SSH keys and known_hosts. Pull as
   the tree's owner, then rerun this script with --no-pull." ;;
                *"Not possible to fast-forward"*|*"non-fast-forward"*|*"diverge"*)
                    die "ff-only pull refused — prod HAS diverged from origin, resolve by hand.
   git said: ${PULL_ERR}" ;;
                *)
                    die "pull failed — cause not recognised, so it is quoted rather than guessed.
   git said: ${PULL_ERR}" ;;
            esac
        fi
        say "  now at       : $(git rev-parse --short HEAD)"
    fi
fi

if [[ $DRY -eq 1 ]]; then
    say ""
    say "dry run — nothing was restarted."
    exit 0
fi

# --- 3. Graceful stop ---------------------------------------------------------
PID="$(launchctl print "system/${LABEL}" 2>/dev/null | awk -F'= ' '/^[[:space:]]*pid =/{print $2; exit}')"
[[ -z "${PID:-}" ]] && die "could not find a running pid for ${LABEL}"
say ""
say "── restart ──"
say "  SIGTERM → pid $PID (uvicorn drains in-flight requests, then exits)"

START=$(date +%s)
kill -TERM "$PID" 2>/dev/null || die "could not signal $PID"

# Wait for the old process to actually go. If it will not drain, say so rather
# than escalating silently — an unexplained hang is worth a human's attention
# more than an on-time restart.
for _ in $(seq 1 30); do
    kill -0 "$PID" 2>/dev/null || break
    sleep 1
done
if kill -0 "$PID" 2>/dev/null; then
    die "pid $PID still alive 30s after SIGTERM — NOT escalating to SIGKILL. Investigate; the service is still serving."
fi

# --- 4. launchd (KeepAlive=true) brings it back -------------------------------
HEALTH_PY="$("$APP_DIR/scripts/resolve-venv-python.sh" engram-3.12 python 2>/dev/null)" ||
    HEALTH_PY="$(command -v python3 || command -v python)" || die "no Python for the health probe"
READY=0
for _ in $(seq 1 60); do
    if HEALTH_JSON="$("$HEALTH_PY" "$APP_DIR/scripts/health_usable.py" "$HEALTH")"; then
        READY=1
        break
    fi
    sleep 1
done
END=$(date +%s)

if [[ $READY -eq 1 ]]; then
    say "  back in $((END-START))s — $HEALTH_JSON"
else
    die "unhealthy after $((END-START))s: ${HEALTH_JSON:-<no response>}  → rollback: git checkout $PREV && $0 --no-pull"
fi

# --- 5. Prove it is SERVING, not merely up ------------------------------------
# A 200 on /health says the process started. It does not say the store answers.
# Every deploy this script exists for was a change to what engram serves.
say ""
say "── verify ──"
say "  running : $(git rev-parse --short HEAD)"
say "  serving : $HEALTH_JSON"
say ""
say "✓ deployed. Confirm the specific thing you shipped is live — health is not that check."
