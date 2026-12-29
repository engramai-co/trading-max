#!/bin/zsh
set -euo pipefail
umask 077

SERVICE_ROOT="${TRADING_MAX_SERVICE_ROOT:-$HOME/Services/trading-max}"
STATE_ROOT="${TRADING_MAX_STATE_ROOT:-$HOME/Library/Application Support/Trading Max}"
ENV_FILE="$STATE_ROOT/secrets/trading_max.env"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if [[ -f "$ENV_FILE" ]]; then
  source "$ENV_FILE"
fi

cd "$SERVICE_ROOT/app"
typeset +x -m '*'

NODE_BIN="$SERVICE_ROOT/app/.node-runtime/node"

unset TRADING_MAX_TAILNET_HOSTS TRADING_MAX_TAILNET_DISCOVERY_ERROR
export PATH TRADING_MAX_TAILSCALE_BINARY
if discovery_output="$("$NODE_BIN" "$SERVICE_ROOT/app/deploy/macos/resolve-tailnet-hosts.mjs" 2>/dev/null)"; then
  tailnet_hosts="${discovery_output%%$'\n'*}"
  if [[ "$discovery_output" == *$'\n'* ]]; then
    tailnet_error="${discovery_output#*$'\n'}"
  else
    tailnet_error=""
  fi
  if [[ -n "$tailnet_error" ]]; then
    export TRADING_MAX_TAILNET_DISCOVERY_ERROR="$tailnet_error"
  elif [[ -n "$tailnet_hosts" ]]; then
    export TRADING_MAX_TAILNET_HOSTS="$tailnet_hosts"
  else
    export TRADING_MAX_TAILNET_DISCOVERY_ERROR="tailnet discovery returned no hosts"
  fi
else
  export TRADING_MAX_TAILNET_DISCOVERY_ERROR="tailnet discovery helper failed"
fi

typeset +x PATH TRADING_MAX_TAILSCALE_BINARY
export PORTFOLIO_BACKEND_URL="${PORTFOLIO_BACKEND_URL:-http://127.0.0.1:8421}"
if [[ "${TRADING_MAX_WEB_SESSIONS:-}" == 1 ]]; then
  export TRADING_MAX_WEB_SESSIONS
else
  export PORTFOLIO_BACKEND_TOKEN="${PORTFOLIO_BACKEND_TOKEN:?run configure-host.py --preserve-credentials}"
fi
export TRADING_MAX_DEPLOYMENT_MODE="${TRADING_MAX_DEPLOYMENT_MODE:-personal_tailnet}"
export TRADING_MAX_STATE_ROOT="$STATE_ROOT"

export TRADING_MAX_ENV TRADING_MAX_ALLOWED_HOSTS
export HOSTNAME="127.0.0.1"
export PORT="3413"

exec "$NODE_BIN" apps/web/.next/standalone/server.js
