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
fi
npm --prefix apps/web run build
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
cd apps/web
result=0
run_browser_tests() {
  node_modules/.bin/playwright test --config=e2e/ci.config.ts --retries=1 \
    --fail-on-flaky-tests --reporter=line "$@" || result=1
}

if [[ $1 == nightly ]]; then
  run_browser_tests --project=mobile --workers=1 --grep @solo
  run_browser_tests --project=mobile --workers=2 --grep-invert @solo
  run_browser_tests --project=desktop --workers=1 --grep @mac-desktop
elif [[ $3 == pull_request ]]; then
  run_browser_tests --project="$1" --shard="$2/2" --workers=4 --grep @critical
elif [[ $3 == workflow_dispatch ]]; then
  case "$1-$2" in
    desktop-1) run_browser_tests --project=desktop --grep '240 holdings' --workers=4 --repeat-each=5 ;;
    desktop-2) run_browser_tests --project=desktop --grep '240 holdings' --workers=1 --repeat-each=3 ;;
    mobile-1) run_browser_tests --project=mobile --grep 'expanded results preserve' --workers=4 --repeat-each=8 ;;
    mobile-2) run_browser_tests --project=mobile --grep 'expanded results preserve|across 30 synthetic rounds' --workers=1 --repeat-each=3 ;;
    mobile-3) run_browser_tests --project=mobile --grep 'across 30 synthetic rounds' --workers=4 --repeat-each=4 ;;
  esac
else
  count=2
  if [[ $1 == mobile ]]; then count=3; fi
  if [[ $2 == 2 ]]; then
    run_browser_tests --project="$1" --workers=1 --grep @solo
  fi
  run_browser_tests --project="$1" --shard="$2/$count" --workers=4 --grep-invert "@solo|@mac-$1"
fi
exit "$result"
