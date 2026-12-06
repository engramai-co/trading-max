#!/bin/zsh
set -euo pipefail
umask 077

SERVICE_ROOT="${TRADING_MAX_SERVICE_ROOT:-$HOME/Services/trading-max}"
STATE_ROOT="${TRADING_MAX_STATE_ROOT:-$HOME/Library/Application Support/Trading Max}"
ENV_FILE="$STATE_ROOT/secrets/trading_max.env"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  source "$ENV_FILE"
  set +a
fi

# Keep an older host configuration deployable after the filesystem fallback
# removal. The API remains loopback-only; the token is inherited from the API
# service's existing production credential when the web-specific alias is
# absent.
export PORTFOLIO_BACKEND_URL="${PORTFOLIO_BACKEND_URL:-http://127.0.0.1:8421}"
export PORTFOLIO_BACKEND_TOKEN="${PORTFOLIO_BACKEND_TOKEN:-${TRADING_MAX_API_TOKEN:-}}"
export TRADING_MAX_DEPLOYMENT_MODE="${TRADING_MAX_DEPLOYMENT_MODE:-personal_tailnet}"
export TRADING_MAX_DATA_ROOT="$STATE_ROOT"

cd "$SERVICE_ROOT/app"
export HOSTNAME="127.0.0.1"
export PORT="3413"

if [[ -x "$SERVICE_ROOT/app/.node-runtime/node" ]]; then
  NODE_BIN="$SERVICE_ROOT/app/.node-runtime/node"
else
  # Compatibility for a host provisioned before releases retained their runtime.
  NODE_BIN="$(command -v node || true)"
fi
if [[ -z "$NODE_BIN" ]]; then
  echo "Node.js executable not found" >&2
  exit 1
fi

unset TRADING_MAX_TAILNET_HOSTS TRADING_MAX_TAILNET_DISCOVERY_ERROR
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

exec "$NODE_BIN" apps/web/.next/standalone/server.js
