#!/bin/zsh
set -euo pipefail

API_BASE="${TRADING_MAX_API_BASE:-http://127.0.0.1:8421}"
WEB_BASE="${TRADING_MAX_WEB_BASE:-http://127.0.0.1:3413}"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin${PATH:+:$PATH}"

probe=""
state_root="${TRADING_MAX_STATE_ROOT:-}"
if [[ -z "$state_root" && -n "${HOME:-}" && -z "${TRADING_MAX_API_BASE:-}${TRADING_MAX_WEB_BASE:-}" ]]; then
  state_root="$HOME/Library/Application Support/Trading Max"
fi
if [[ -n "$state_root" && -f hub/backend/src/trading_max/infrastructure/read_probe.py ]]; then
  probe="$(TRADING_MAX_STATE_ROOT="$state_root" /usr/bin/python3 - "$API_BASE" "$WEB_BASE" <<'PY'
import os, runpy, sys
from pathlib import Path
from urllib.parse import urlsplit
for base in sys.argv[1:]:
    url = urlsplit(base)
    if url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or url.username is not None:
        raise SystemExit("Deployment smoke requires loopback")
make = runpy.run_path("hub/backend/src/trading_max/infrastructure/read_probe.py")["deployment_probe"]
print(make(Path(os.environ["TRADING_MAX_STATE_ROOT"])))
PY
)"
fi

fetch_json() {
  local timeout_seconds="${2:-15}"
  if [[ "${3:-}" == "--check" ]]; then
    local curl_status=0 check_status=0
    fetch_json "$1" "$timeout_seconds" | check_api_json "${1#"$API_BASE"}" || {
      set -- ${pipestatus[@]:-} ${PIPESTATUS[@]:-}
      curl_status="$1"
      check_status="$2"
    }
    if (( curl_status != 0 )); then return "$curl_status"; fi
    return "$check_status"
  fi
  local auth=""
  if [[ -n "$probe" && ( "$1" == "$API_BASE"/v1/* || "$1" == "$API_BASE/v2/dashboard/lens/overview?detail=summary" ) ]]; then
    auth="Authorization: Bearer $probe"
  fi
  curl --noproxy '*' --fail --silent --show-error --header @- --max-time "$timeout_seconds" "$1" <<<"$auth" || {
    local curl_status=$?
    printf 'Smoke failed on %s (curl %s, limit %ss)\n' "${1#"$API_BASE"}" "$curl_status" "$timeout_seconds" >&2
    return "$curl_status"
  }
}

check_api_json() {
  /usr/bin/python3 -c '
import json, math, sys
route = sys.argv[1]
try:
    data = json.loads(sys.stdin.buffer.read().decode("utf-8"))
except (ValueError, RecursionError):
    raise SystemExit(f"Smoke failed on {route}: invalid JSON")
if not isinstance(data, dict):
    raise SystemExit(f"Smoke failed on {route}: expected JSON object")
def fail(f): raise SystemExit(f"Smoke failed on {route}: invalid field {f}")
def str_ok(k): return isinstance(data.get(k), str) and bool(data[k].strip())
if route == "/health":
    if data.get("status") != "ok": fail("status")
    if not str_ok("latestRunId"): fail("latestRunId")
elif route == "/ready":
    if data.get("status") != "ready": fail("status")
elif route in ("/v1/dashboard/lens/overview?detail=summary", "/v2/dashboard/lens/overview?detail=summary"):
    if not str_ok("generatedAt"): fail("generatedAt")
    if data.get("view") != "overview": fail("view")
    if not str_ok("runId"): fail("runId")
    for k in ("accounts", "holdings"):
        if k in data and not isinstance(data[k], list): fail(k)
    for k in ("totalValueGbp", "totalCashGbp", "totalInvestedGbp", "totalUnrealizedPnlGbp"):
        value = data.get(k)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value): fail(k)
elif route in ("/v1/research/status", "/v1/snapshots/latest"):
    if not str_ok("runId"): fail("runId")
    arts = data.get("artifacts")
    if not isinstance(arts, list) or (route == "/v1/snapshots/latest" and not arts): fail("artifacts")
else:
    raise SystemExit(f"Smoke failed on {route}: unsupported route")
' "$1"
}

health="$(fetch_json "$API_BASE/health")"
printf '%s' "$health" | check_api_json /health
fetch_json "$API_BASE/ready" 15 --check
if [[ -f contracts/openapi.json ]] &&
   grep -Fq '"/v1/dashboard/lens/{view}"' contracts/openapi.json &&
   ! grep -Fq '"/v2/dashboard/lens/{view}"' contracts/openapi.json; then
  fetch_json "$API_BASE/v1/dashboard/lens/overview?detail=summary" 30 --check
else
  fetch_json "$API_BASE/v2/dashboard/lens/overview?detail=summary" 30 --check
fi
fetch_json "$API_BASE/v1/research/status" 15 --check
fetch_json "$API_BASE/v1/snapshots/latest" 15 --check

for route in "/" "/health" "/analytics" "/research" "/holdings" "/review" "/settings"; do
  curl --fail --silent --show-error --max-time 15 "$WEB_BASE$route" >/dev/null
done

script_dir="$(cd "$(dirname "$0")" && pwd)"
NODE_BIN=""
for candidate in "${TRADING_MAX_NODE_BINARY:-}" "$PWD/.node-runtime/node" "$script_dir/../../.node-runtime/node" "$(command -v node || true)"; do
  if [[ -n "$candidate" && -x "$candidate" ]]; then
    NODE_BIN="$candidate"
    break
  fi
done
if [[ -z "$NODE_BIN" ]]; then
  echo "Node.js executable not found for web proxy smoke check" >&2
  exit 1
fi

"$NODE_BIN" - "$WEB_BASE" 3<<<"$probe" <<'JS'
const http = require("node:http");
const https = require("node:https");
const zlib = require("node:zlib");

const MAX_BYTES = 32 * 1024 * 1024;
const ROUTE = "/api/backend/dashboard/lens/overview?detail=summary";
const target = new URL(ROUTE, process.argv[2]);
const probe = require("node:fs").readFileSync(3, "utf8").trim();
const session = probe ? { Cookie: `tm-device-${target.port || "80"}=${probe}` } : {};
const transport = target.protocol === "https:" ? https : http;
const utf8 = new TextDecoder("utf-8", { fatal: true });
const decoders = new Map([["gzip", zlib.gunzipSync], ["br", zlib.brotliDecompressSync], ["deflate", zlib.inflateSync]]);

function smokeError(accept, encoding, detail) {
  return Object.assign(new Error(`Smoke failed on ${ROUTE} (accept=${accept}, encoding=${encoding}): ${detail}`), { smokeSafe: true });
}

function fetchRaw(accept) {
  return new Promise((resolve, reject) => {
    const fail = (err) => reject(err && err.smokeSafe ? err : smokeError(accept, "none", "request failed"));
    const req = transport.request(
      target,
      { method: "GET", headers: { "Accept-Encoding": accept, "X-Trading-Max-Lens": "2", ...session }, timeout: 15_000 },
      (res) => {
        const chunks = [];
        let total = 0;
        res.on("data", (chunk) => {
          total += chunk.length;
          if (total > MAX_BYTES) return req.destroy(smokeError(accept, "none", "response too large"));
          chunks.push(chunk);
        });
        res.on("error", fail);
        res.on("end", () => resolve({ status: res.statusCode ?? 0, encoding: res.headers["content-encoding"], body: Buffer.concat(chunks, total) }));
      },
    );
    req.on("timeout", () => req.destroy(smokeError(accept, "none", "timeout")));
    req.on("error", fail);
    req.end();
  });
}

function decodeSingleLayer(raw, header, accept, encoding) {
  if (!header || !String(header).trim()) return raw;
  const tokens = String(header).split(",").map((p) => p.trim().toLowerCase()).filter(Boolean);
  if (tokens.length !== 1) throw smokeError(accept, encoding, "unexpected Content-Encoding");
  const [coding] = tokens;
  if (coding === "identity") return raw;
  const decode = decoders.get(coding);
  if (!decode) throw smokeError(accept, encoding, "unsupported Content-Encoding");
  try {
    return decode(raw, { maxOutputLength: MAX_BYTES });
  } catch {
    throw smokeError(accept, encoding, "decode failed");
  }
}

function invalidOverviewField(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) return "body";
  if (payload.view !== "overview") return "view";
  for (const k of ["runId", "generatedAt"]) if (typeof payload[k] !== "string" || !payload[k].trim()) return k;
  for (const k of ["brokerAsOf", "researchAsOf"]) if (typeof payload[k] !== "string") return k;
  for (const k of ["totalValueGbp", "totalCashGbp", "totalInvestedGbp", "totalUnrealizedPnlGbp"]) {
    if (typeof payload[k] !== "number" || !Number.isFinite(payload[k])) return k;
  }
  for (const k of ["accounts", "holdings"]) {
    if (Object.prototype.hasOwnProperty.call(payload, k) && !Array.isArray(payload[k])) return k;
  }
  return null;
}

(async () => {
  for (const accept of ["gzip", "br", "gzip, deflate, br"]) {
    const res = await fetchRaw(accept);
    const encoding = res.encoding && String(res.encoding).trim() ? String(res.encoding).trim() : "none";
    if (res.status !== 200) throw smokeError(accept, encoding, `HTTP ${res.status}`);
    const decoded = decodeSingleLayer(res.body, res.encoding, accept, encoding);
    let payload;
    try {
      payload = JSON.parse(utf8.decode(decoded));
    } catch {
      throw smokeError(accept, encoding, "invalid JSON");
    }
    const badField = invalidOverviewField(payload);
    if (badField) throw smokeError(accept, encoding, `invalid field ${badField}`);
  }
})().catch((err) => {
  console.error(err && err.smokeSafe ? err.message : `Smoke failed on ${ROUTE}`);
  process.exit(1);
});
JS

printf '%s\n' "Trading Max read-only production smoke passed"
