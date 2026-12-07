#!/usr/bin/env bash
set -euo pipefail
umask 077

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STATE_ROOT="${TRADING_MAX_STATE_ROOT:?TRADING_MAX_STATE_ROOT is required}"
ENV_FILE="$STATE_ROOT/secrets/trading_max.env"

cd "$APP_ROOT"
set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
export HOSTNAME=127.0.0.1
export PORT="${TRADING_MAX_WEB_PORT:-3413}"
export TRADING_MAX_DEPLOYMENT_MODE="${TRADING_MAX_DEPLOYMENT_MODE:-local_workstation}"
export TRADING_MAX_DATA_ROOT="${TRADING_MAX_DATA_ROOT:-$STATE_ROOT}"
exec "${TRADING_MAX_NODE_BINARY:-node}" "$APP_ROOT/apps/web/.next/standalone/server.js"
