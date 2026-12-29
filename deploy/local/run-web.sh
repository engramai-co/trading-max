#!/usr/bin/env bash
set -euo pipefail
umask 077

APP_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STATE_ROOT="${TRADING_MAX_STATE_ROOT:?TRADING_MAX_STATE_ROOT is required}"
ENV_FILE="$STATE_ROOT/secrets/trading_max.env"

cd "$APP_ROOT"
# shellcheck disable=SC1090
source "$ENV_FILE"
while IFS= read -r name; do
  export -n "${name?}" 2>/dev/null || true
done < <(compgen -e)
export PORTFOLIO_BACKEND_URL="${PORTFOLIO_BACKEND_URL:-http://127.0.0.1:8421}"
if [[ "${TRADING_MAX_WEB_SESSIONS:-}" == 1 ]]; then
  export TRADING_MAX_WEB_SESSIONS
else
  export PORTFOLIO_BACKEND_TOKEN="${PORTFOLIO_BACKEND_TOKEN:-${TRADING_MAX_API_TOKEN:-}}"
fi
export TRADING_MAX_ENV TRADING_MAX_STATE_ROOT TRADING_MAX_ALLOWED_HOSTS
export HOSTNAME=127.0.0.1
export PORT="${TRADING_MAX_WEB_PORT:-3413}"
export TRADING_MAX_DEPLOYMENT_MODE="${TRADING_MAX_DEPLOYMENT_MODE:-local_workstation}"
exec "${TRADING_MAX_NODE_BINARY:-node}" "$APP_ROOT/apps/web/.next/standalone/server.js"
