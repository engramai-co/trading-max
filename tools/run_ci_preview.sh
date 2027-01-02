#!/usr/bin/env bash
set -euo pipefail

work=$(mktemp -d "$RUNNER_TEMP/e2e-XXXXXX")
export TZ=UTC CI=true NEXT_TELEMETRY_DISABLED=1
export HOSTNAME=127.0.0.1 TRADING_MAX_BROKER_PREVIEW=1
export PORTFOLIO_BACKEND_URL=http://127.0.0.1:8791
export PLAYWRIGHT_BASE_URL=http://127.0.0.1:3791
export DESKTOP_DEMO_QA_URL=http://127.0.0.1:4791
export TRADING_MAX_STATE_ROOT="$work/state"

if [[ $1 != nightly ]]; then
  test "$(ip -o link show | wc -l)" -eq 2
  for family in -4 -6; do
    ip -j "$family" route show table main | jq -e 'all(.[]; .dev == "lo")'
  done
  export GIO_USE_NETWORK_MONITOR=base
  npm --prefix apps/web run build
elif [[ $2 == build ]]; then
  exec npm --prefix apps/web run build
fi
.venv/bin/python -m tools.ci_preview --state-root "$TRADING_MAX_STATE_ROOT"
.venv/bin/python tools/serve_broker_preview.py --state-root "$TRADING_MAX_STATE_ROOT" --port 8791 --web-port 3791 >"$work/api.log" 2>&1 &
api=$!
PORT=3791 node apps/web/.next/standalone/server.js &
web=$!
TRADING_MAX_ENV=desktop-preview PORT=4791 node apps/web/.next/standalone/server.js &
desktop=$!
trap 'kill "$api" "$web" "$desktop" 2>/dev/null || true' EXIT

for attempt in {1..60}; do
  if curl -fs "$PORTFOLIO_BACKEND_URL/ready" | jq -e '.status == "ready" and .worker.healthy' >/dev/null; then
    break
  fi
  if [[ $attempt == 60 ]] || ! kill -0 "$api"; then
    tail -40 "$work/api.log"
    exit 1
  fi
  sleep 1
done
curl -fsS --compressed "$PLAYWRIGHT_BASE_URL/api/backend/research/shell" | jq -e '.instruments | length > 0'
curl -fsS --compressed "$DESKTOP_DEMO_QA_URL/" -o /dev/null
curl -fsS --compressed "$PLAYWRIGHT_BASE_URL/api/backend/research/NVDA/lens/fundamentals?detail=full" | jq -e '.financialFacts.periods | length > 0'
CI_PREVIEW=$(cat "$TRADING_MAX_STATE_ROOT/CI_SYNTHETIC_V1")
export CI_PREVIEW
if [[ $1 == firefox ]]; then
  (
    geckodriver --host 127.0.0.1 --port 4444 &
    driver=$!
    trap 'kill "$driver" 2>/dev/null || true' EXIT
    .venv/bin/python tools/ci_firefox.py "$2"
  )
  exit 0
fi
cd apps/web
result=0
reporter=line
run_browser_tests() {
  node_modules/.bin/playwright test --config=e2e/ci.config.ts --retries=0 \
    --fail-on-flaky-tests --reporter="$reporter" "$@" || result=1
}

reporter=list
run_browser_tests --project=mobile --workers=1 --repeat-each=4 --grep "overlapping searches expose only" look-through.spec.ts
run_browser_tests --project=desktop --workers=1 --repeat-each=2 --grep "overlapping searches expose only" look-through.spec.ts
exit "$result"
