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
close='close controls use 40px desktop / 44px touch targets outside tables'
filter='a pinned list keeps its width and filters while switching the selected research'
chunk='phone Help keeps the reading and page when the drawer chunk fails'
rating='the rating history reads each month as one compact bar with all five ratings'
workers=1
if [[ $2 == desktop ]]; then workers=7; fi
case "$3" in
  close) cases=("$close"); files=(buttons.spec.ts) ;;
  filter) cases=("$filter"); files=(research-shell.spec.ts) ;;
  chunk) cases=("$chunk"); files=(overlay-behaviour.spec.ts) ;;
  rating) cases=("$rating"); files=(option-readings.spec.ts) ;;
  mixed) cases=("$close" "$chunk" "$rating"); files=(buttons.spec.ts overlay-behaviour.spec.ts option-readings.spec.ts) ;;
  *) exit 2 ;;
esac
pattern=$(IFS='|'; echo "${cases[*]}")
export PLAYWRIGHT_JSON_OUTPUT_FILE="$work/report.json"
result=0
node_modules/.bin/playwright test --config=e2e/ci.config.ts --project="$2" "${files[@]}" \
  --grep "($pattern)$" --workers="$workers" --repeat-each=30 --retries=0 --fail-on-flaky-tests \
  --reporter=list,json --output="$work/observations" || result=1
for name in "${cases[@]}"; do
  echo "$name"
  jq -e --argjson workers "$workers" --arg title "$name" --arg project "$2" '
    [.. | objects | select(.title == $title) | .tests[]? | select(.projectName==$project)] as $all |
    [$all[] | select(.status=="expected" and .expectedStatus=="passed" and (.results|length)==1 and .results[0].status=="passed" and .results[0].retry==0)] as $ok |
    {executions: ($all|length), first_pass: ($ok|length), workers: .config.workers} |
    ., (.executions == 30 and .first_pass == 30 and .workers == $workers)
  ' "$PLAYWRIGHT_JSON_OUTPUT_FILE" || result=1
done
../../.venv/bin/python - "$work/observations" <<'PY'
import json, pathlib, sys, zipfile
for path in pathlib.Path(sys.argv[1]).rglob("trace.zip"):
    print(path.parent.name)
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if not name.endswith(".trace") or name == "test.trace":
                continue
            starts = {}
            for line in z.open(name):
                e = json.loads(line)
                if e.get("type") == "before" and e.get("method") in {"goto", "click", "press", "fill", "expect"}:
                    starts[e["callId"]] = e
                if e.get("type") == "after" and e.get("callId") in starts:
                    b = starts.pop(e["callId"])
                    print(b["method"], b.get("params", {}).get("expression", ""), round(e["endTime"] - b["startTime"]), "ms", bool(e.get("error")))
PY
exit "$result"
