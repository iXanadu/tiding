#!/usr/bin/env bash
# ACCEPT-1: per-provider identity acceptance harness (assertion list v2,
# ratified 2026-08-13 — see project memory `backlog/ACCEPT-1`).
#
# Spawns a scratch server and real bridge sessions per provider.
# Set ENGRAM_TEST_DB_PORT to a disposable Postgres instance.
# ENGRAM_TEST_DB_NAME defaults to engram_accept. Give parallel runs unique names.
# Usage: scripts/accept.sh [extra pytest args]
set -euo pipefail
cd "$(dirname "$0")/.."
exec python -m pytest acceptance/ -q "$@"
