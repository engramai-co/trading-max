#!/bin/zsh
set -euo pipefail

API_BASE="${TRADING_MAX_API_BASE:-http://127.0.0.1:8421}"
WEB_BASE="${TRADING_MAX_WEB_BASE:-http://127.0.0.1:3413}"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin${PATH:+:$PATH}"

smoke_tmp="$(mktemp -d "${TMPDIR:-/tmp}/trading-max-smoke.XXXXXXXX")"
trap 'rm -rf "$smoke_tmp"' EXIT

fetch_json() {
  local timeout_seconds="${2:-15}"
  curl --fail --silent --show-error --max-time "$timeout_seconds" "$1" || {
    local curl_status=$?
    printf 'Smoke failed on %s (curl %s, limit %ss)\n' "${1#"$API_BASE"}" "$curl_status" "$timeout_seconds" >&2
    return "$curl_status"
  }
}

health="$(fetch_json "$API_BASE/health")"
printf '%s' "$health" | /usr/bin/python3 -c '
import json, sys
payload = json.load(sys.stdin)
if not isinstance(payload, dict) or payload.get("status") != "ok" or not isinstance(payload.get("latestRunId"), str) or not payload["latestRunId"].strip():
    raise SystemExit(f"health is not ready: {payload}")
'

ready="$(fetch_json "$API_BASE/ready")"
printf '%s' "$ready" | /usr/bin/python3 -c '
import json, sys
payload = json.load(sys.stdin)
if not isinstance(payload, dict) or payload.get("status") != "ready":
    raise SystemExit(f"readiness failed: {payload}")
'

fetch_json "$API_BASE/v1/dashboard" 30 >"$smoke_tmp/dashboard.json"
/usr/bin/python3 - "$smoke_tmp/dashboard.json" <<'PY'
import json, math, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    payload = json.load(stream)
if not isinstance(payload, dict):
    raise SystemExit(f"dashboard response is not an object: {payload!r}")
generated_at = payload.get("generatedAt")
total_value = payload.get("totalValueGbp")
if (
    not isinstance(generated_at, str)
    or not generated_at.strip()
    or not isinstance(payload.get("accounts"), list)
    or not isinstance(payload.get("holdings"), list)
    or not isinstance(total_value, (int, float))
    or isinstance(total_value, bool)
    or not math.isfinite(total_value)
):
    raise SystemExit(f"dashboard contract is incomplete: {payload}")
PY

fetch_json "$API_BASE/v1/research/status" >"$smoke_tmp/research-status.json"
/usr/bin/python3 - "$smoke_tmp/research-status.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    payload = json.load(stream)
if (
    not isinstance(payload, dict)
    or not isinstance(payload.get("runId"), str)
    or not payload["runId"].strip()
    or not isinstance(payload.get("artifacts"), list)
):
    raise SystemExit(f"research status contract is incomplete: {payload}")
PY

snapshot="$(fetch_json "$API_BASE/v1/snapshots/latest")"
printf '%s' "$snapshot" | /usr/bin/python3 -c '
import json, sys
payload = json.load(sys.stdin)
if (
    not isinstance(payload, dict)
    or not isinstance(payload.get("runId"), str)
    or not payload["runId"].strip()
    or not isinstance(payload.get("artifacts"), list)
    or not payload["artifacts"]
):
    raise SystemExit(f"snapshot contract is incomplete: {payload}")
'

for route in "/" "/health" "/analytics" "/research" "/holdings" "/review" "/settings"; do
  curl --fail --silent --show-error --max-time 15 "$WEB_BASE$route" >/dev/null
done

script_dir="$(cd "$(dirname "$0")" && pwd)"
if [[ -n "${TRADING_MAX_NODE_BINARY:-}" && -x "$TRADING_MAX_NODE_BINARY" ]]; then
  NODE_BIN="$TRADING_MAX_NODE_BINARY"
elif [[ -x "$PWD/.node-runtime/node" ]]; then
  NODE_BIN="$PWD/.node-runtime/node"
elif [[ -x "$script_dir/../../.node-runtime/node" ]]; then
  NODE_BIN="$script_dir/../../.node-runtime/node"
else
  NODE_BIN="$(command -v node || true)"
fi
if [[ -z "$NODE_BIN" ]]; then
  echo "Node.js executable not found for web proxy smoke check" >&2
  exit 1
fi

"$NODE_BIN" - "$WEB_BASE" <<'JS'
const http = require("node:http");
const https = require("node:https");
const zlib = require("node:zlib");

const MAX_BYTES = 32 * 1024 * 1024;
const TIMEOUT_MS = 15_000;
const target = new URL("/api/backend/dashboard/lens/overview?detail=summary", process.argv[2]);
const transport = target.protocol === "https:" ? https : http;
const utf8 = new TextDecoder("utf-8", { fatal: true });

function fetchRaw(acceptEncoding) {
  return new Promise((resolve, reject) => {
    const req = transport.request(
      target,
      {
        method: "GET",
        headers: { "Accept-Encoding": acceptEncoding },
        timeout: TIMEOUT_MS,
      },
      (res) => {
        const chunks = [];
        let total = 0;
        res.on("data", (chunk) => {
          total += chunk.length;
          if (total > MAX_BYTES) {
            req.destroy(new Error("response exceeded size limit"));
            return;
          }
          chunks.push(chunk);
        });
        res.on("error", reject);
        res.on("end", () => {
          resolve({
            status: res.statusCode ?? 0,
            encoding: res.headers["content-encoding"],
            body: Buffer.concat(chunks, total),
          });
        });
      },
    );
    req.on("timeout", () => req.destroy(new Error("request timed out")));
    req.on("error", reject);
    req.end();
  });
}

function decodeSingleLayer(raw, header) {
  if (header === undefined || header === null || String(header).trim() === "") {
    return raw;
  }
  const tokens = String(header)
    .split(",")
    .map((part) => part.trim().toLowerCase())
    .filter(Boolean);
  if (tokens.length !== 1) {
    throw new Error(`unexpected Content-Encoding: ${header}`);
  }
  const [coding] = tokens;
  if (coding === "identity") {
    return raw;
  }
  if (coding === "gzip") {
    return zlib.gunzipSync(raw, { maxOutputLength: MAX_BYTES });
  }
  if (coding === "br") {
    return zlib.brotliDecompressSync(raw, { maxOutputLength: MAX_BYTES });
  }
  if (coding === "deflate") {
    return zlib.inflateSync(raw, { maxOutputLength: MAX_BYTES });
  }
  throw new Error(`unsupported Content-Encoding: ${header}`);
}

function isFiniteNumber(value) {
  return typeof value === "number" && Number.isFinite(value);
}

function validateOverviewLens(payload) {
  if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("overview payload is not a JSON object");
  }
  if (payload.view !== "overview") {
    throw new Error(`unexpected overview view: ${String(payload.view)}`);
  }
  for (const key of ["runId", "generatedAt"]) {
    if (typeof payload[key] !== "string" || payload[key].trim() === "") {
      throw new Error(`missing required overview field: ${key}`);
    }
  }
  for (const key of ["brokerAsOf", "researchAsOf"]) {
    if (typeof payload[key] !== "string") {
      throw new Error(`invalid overview timestamp field: ${key}`);
    }
  }
  for (const key of [
    "totalValueGbp",
    "totalCashGbp",
    "totalInvestedGbp",
    "totalUnrealizedPnlGbp",
  ]) {
    if (!isFiniteNumber(payload[key])) {
      throw new Error(`invalid overview balance field: ${key}`);
    }
  }
  for (const key of [
    "accounts",
    "holdings",
    "nav",
    "intradayNav",
    "technical",
    "valuations",
    "reviewSummaries",
  ]) {
    if (Object.prototype.hasOwnProperty.call(payload, key) && !Array.isArray(payload[key])) {
      throw new Error(`invalid overview list field: ${key}`);
    }
  }
  for (const key of ["householdTotalValueGbp", "latestModelDayReturn"]) {
    if (
      Object.prototype.hasOwnProperty.call(payload, key) &&
      payload[key] !== null &&
      !isFiniteNumber(payload[key])
    ) {
      throw new Error(`invalid overview numeric field: ${key}`);
    }
  }
}

(async () => {
  for (const accept of ["gzip", "br", "gzip, deflate, br"]) {
    const response = await fetchRaw(accept);
    if (response.status !== 200) {
      throw new Error(`web proxy returned HTTP ${response.status} for Accept-Encoding: ${accept}`);
    }
    let decoded;
    try {
      decoded = decodeSingleLayer(response.body, response.encoding);
    } catch (err) {
      throw new Error(
        `web proxy sent an undecodable ${accept} response (Content-Encoding: ${response.encoding}): ${err.message}`,
      );
    }
    let payload;
    try {
      payload = JSON.parse(utf8.decode(decoded));
    } catch (err) {
      throw new Error(
        `web proxy sent an unreadable ${accept} response (Content-Encoding: ${response.encoding}): ${err.message}`,
      );
    }
    try {
      validateOverviewLens(payload);
    } catch (err) {
      throw new Error(
        `web proxy sent an invalid overview payload for ${accept}: ${err.message}`,
      );
    }
  }
})().catch((err) => {
  console.error(err.message);
  process.exit(1);
});
JS

printf '%s\n' "Trading Max read-only production smoke passed"
