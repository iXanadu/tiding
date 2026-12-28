#!/bin/bash
# Install engram as a launchd service (macOS) or systemd service (Linux)
#
# Prerequisites:
#   - pyenv + pyenv-virtualenv installed
#   - Python 3.12+ available via pyenv
#   - PostgreSQL 17+ with pgvector extension
#   (embeddings run in-process via sentence-transformers; the model
#    downloads from HuggingFace on first run — no external service needed)
#
# Usage:
#   cd /opt/srv/engram   # or wherever you cloned
#   ./scripts/install.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_DIR="$(dirname "$SCRIPT_DIR")"
VENV_NAME="engram-3.12"
PYTHON_VERSION="3.12"
LABEL="com.engram"

echo "=== engram Install ==="
echo "App directory: $APP_DIR"

# --- Python environment ---

# Locate pyenv via the shared resolver — it knows every fleet root
# (~/.pyenv on macOS, /usr/local/pyenv on shared Linux), so this script
# never assumes one box's layout.
RESOLVE="$SCRIPT_DIR/resolve-venv-python.sh"
PYENV_BIN="$("$RESOLVE" --pyenv-bin)" || {
    echo "Install pyenv: https://github.com/pyenv/pyenv#installation"
    exit 1
}
# Export the resolved root so `pyenv virtualenv` creates under THIS root —
# without it, a bare shell on a /usr/local/pyenv box defaults to ~/.pyenv.
PYENV_ROOT="$("$RESOLVE" --root)" || exit 1
export PYENV_ROOT

echo "Using pyenv: $PYENV_BIN (root: $PYENV_ROOT)"

# Check if the virtualenv already exists
if "$PYENV_BIN" versions --bare 2>/dev/null | grep -q "^${VENV_NAME}$"; then
    echo "pyenv virtualenv '$VENV_NAME' already exists"
else
    # Find an installed 3.12.x version
    PY_FULL=$("$PYENV_BIN" versions --bare 2>/dev/null | grep "^${PYTHON_VERSION}\." | sort -V | tail -1)
    if [ -z "$PY_FULL" ]; then
        echo "ERROR: No Python ${PYTHON_VERSION}.x installed in pyenv"
        echo "Run: pyenv install ${PYTHON_VERSION}"
        exit 1
    fi
    echo "Creating virtualenv '$VENV_NAME' from Python $PY_FULL..."
    "$PYENV_BIN" virtualenv "$PY_FULL" "$VENV_NAME"
fi

# Set local .python-version
echo "$VENV_NAME" > "$APP_DIR/.python-version"

# Install dependencies (resolve through the shared resolver — the venv may
# live under whichever pyenv root this box uses)
VENV_PIP="$("$RESOLVE" "$VENV_NAME" pip)" || exit 1
VENV_PYTHON="$("$RESOLVE" "$VENV_NAME" python)" || exit 1
echo "Installing dependencies..."
"$VENV_PIP" install -e "$APP_DIR" --quiet

# --- .env ---

if [ ! -f "$APP_DIR/.env" ]; then
    if [ -f "$APP_DIR/.env.example" ]; then
        cp "$APP_DIR/.env.example" "$APP_DIR/.env"
        chmod 600 "$APP_DIR/.env"   # holds DB password / tokens — owner-only
        echo "Created .env from .env.example (chmod 600) — edit it with your DB credentials"
    else
        echo "WARNING: No .env.example found. Create .env manually."
    fi
else
    chmod 600 "$APP_DIR/.env" 2>/dev/null || true
    echo ".env already exists"
fi

# --- Logs directory ---

mkdir -p "$APP_DIR/logs"

# --- Pre-warm the embedding model ---
# The service sets HF_HUB_OFFLINE=1, and the model loads at startup. Without a
# warm cache, first boot throws and KeepAlive/Restart crash-loops it forever.
# Download it now (online), so the service starts clean on first launch.
echo "Pre-warming embedding model (first run downloads ~270MB)..."
(cd "$APP_DIR" && "$VENV_PYTHON" - <<'PYWARM') || echo "WARNING: model pre-warm failed — first service start may crash-loop until the model is cached (run this box online once)."
# Model + pinned revision come from server.config so the pre-warm can never
# drift from what the service will actually load.
from sentence_transformers import SentenceTransformer
from server.config import settings
SentenceTransformer(
    settings.embed_model,
    trust_remote_code=True,
    revision=settings.embed_model_revision or None,
)
print("  model cached")
PYWARM

# --- Preflight doctor (non-fatal at install; start.sh gates on it) ---
echo
echo "Running preflight self-check..."
(cd "$APP_DIR" && "$VENV_PYTHON" -m server.preflight) || \
    echo "NOTE: preflight reported issues above — resolve them before/at start (start.sh will gate)."

echo "Applying memories indexes (CREATE INDEX CONCURRENTLY; once per install)..."
(cd "$APP_DIR" && "$VENV_PYTHON" "$SCRIPT_DIR/memories-indexes.py") || {
    echo "ERROR: memories indexes failed. Re-run: $VENV_PYTHON $SCRIPT_DIR/memories-indexes.py"
    echo "       Raw psql of the SQL resource is unsupported."
    exit 1
}

# NOTE: engram's installer deliberately does NOT touch ~/.claude/CLAUDE.md or
# any other provider-global agent config. Wiring engram into an agent's global
# instructions is the operator's call — see docs/getting-started.md and
# docs/design/provider-credentials.md for what to add.

# --- Claude Code MCP sub-package (engram-mcp) ---
# Delegated to install-mcp-wrapper.sh (single owner of bridge install +
# /usr/local/bin symlinks). Non-fatal: a bridge hiccup shouldn't sink the
# server install.

if [ -d "$APP_DIR/integrations/claude-code" ]; then
    "$SCRIPT_DIR/install-mcp-wrapper.sh" || \
        echo "WARNING: engram-mcp install reported issues — run scripts/install-mcp-wrapper.sh manually"
else
    echo "NOTE: No integrations/claude-code/ found — skipping MCP install"
fi

# --- Service installation ---

# Launch via `python -m server` so the app binds ENGRAM_HOST itself and the
# SEC-1 guard checks the address actually bound (uvicorn --host would decouple
# the real bind from the guard — the "secure by default" bypass).
PYBIN="$VENV_PYTHON"
VENV_BIN_DIR="$(dirname "$PYBIN")"

# Service account: defaults to the installing user; set ENGRAM_SERVICE_USER
# to run under a dedicated non-login account instead (2026-07-21 audit
# recommendation — create it first and chown the app dir + model cache).
RUN_USER="${ENGRAM_SERVICE_USER:-$(whoami)}"

if [[ "$(uname)" == "Darwin" ]]; then
    # macOS: LaunchDaemon (starts at boot, no login required)
    PLIST_PATH="/Library/LaunchDaemons/${LABEL}.plist"

    cat > /tmp/${LABEL}.plist <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL}</string>
    <key>UserName</key>
    <string>${RUN_USER}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYBIN}</string>
        <string>-m</string>
        <string>server</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${APP_DIR}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>HOME</key>
        <string>${HOME}</string>
        <key>PATH</key>
        <string>/opt/homebrew/opt/postgresql@17/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <!-- Embed model is pinned + fully cached; skip the online HF metadata
             revalidation at boot. Avoids a startup race (httpx client closed
             mid-load) that crash-loops the service. Flip OFF only for a
             deliberate embed-model change that needs a re-download. -->
        <key>HF_HUB_OFFLINE</key>
        <string>1</string>
        <key>TRANSFORMERS_OFFLINE</key>
        <string>1</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>${APP_DIR}/logs/engram.log</string>
    <key>StandardErrorPath</key>
    <string>${APP_DIR}/logs/engram.err</string>
</dict>
</plist>
PLIST

    sudo cp /tmp/${LABEL}.plist "$PLIST_PATH"
    sudo chown root:wheel "$PLIST_PATH"
    sudo chmod 644 "$PLIST_PATH"
    rm /tmp/${LABEL}.plist

    echo "Installed LaunchDaemon: $PLIST_PATH"

    # Log rotation (LOG-ROTATE-1): copy-truncate on an hourly timer. A rename
    # rule (newsyslog) leaves the server writing to a deleted file until it
    # restarts, because launchd holds the log files open.
    sudo rm -f /etc/newsyslog.d/engram.conf
    ROTATE_PLIST="$HOME/Library/LaunchAgents/com.engram.log-rotate.plist"
    mkdir -p "$HOME/Library/LaunchAgents"
    sed "s#/opt/srv/engram#${APP_DIR}#g" "$APP_DIR/launchd/com.engram.log-rotate.plist" > "$ROTATE_PLIST"
    launchctl bootout "gui/$(id -u)" "$ROTATE_PLIST" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$ROTATE_PLIST"
    echo "Installed log rotation: $ROTATE_PLIST"
    echo ""
    echo "=== Install Complete ==="
    echo ""
    echo "Next steps:"
    echo "  1. Edit .env with your database credentials"
    echo "  2. Start: ./scripts/start.sh"

elif [[ "$(uname)" == "Linux" ]]; then
    # Linux: systemd
    SERVICE_PATH="/etc/systemd/system/engram.service"

    cat > /tmp/engram.service <<SERVICE
[Unit]
Description=engram FastAPI service
After=network.target postgresql.service
Wants=postgresql.service

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
ExecStart=${PYBIN} -m server
Restart=always
RestartSec=5
Environment=PATH=${VENV_BIN_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
# Embed model is pinned + fully cached; skip the online HF metadata
# revalidation at boot (avoids a startup race that crash-loops the service).
# Flip OFF only for a deliberate embed-model change needing a re-download.
Environment=HF_HUB_OFFLINE=1
Environment=TRANSFORMERS_OFFLINE=1

# --- Hardening (2026-07-21 audit); logs go to the journal (journald rotates) ---
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=${APP_DIR}/logs
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
LockPersonality=yes
SystemCallArchitectures=native
# (MemoryDenyWriteExecute deliberately NOT set — PyTorch JIT needs W+X pages.)

[Install]
WantedBy=multi-user.target
SERVICE

    echo "Systemd unit written to /tmp/engram.service"
    echo "Install with: sudo cp /tmp/engram.service $SERVICE_PATH && sudo systemctl daemon-reload"
    echo ""
    echo "=== Install Complete ==="
    echo ""
    echo "Next steps:"
    echo "  1. Edit .env with your database credentials"
    echo "  2. sudo systemctl enable --now engram"

else
    echo "ERROR: Unsupported platform: $(uname)"
    exit 1
fi

echo "  3. Verify: python3 scripts/health_usable.py http://localhost:8920/health"
echo "     The service is usable on HTTP 200 with checks.postgres and checks.embeddings both true."
echo '     The probe accepts a response such as {"status":"degraded","checks":{"postgres":true,"embeddings":true,"role_mail_indexes":false,"memories_indexes":false}}.'
