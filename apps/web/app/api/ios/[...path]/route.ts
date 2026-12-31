import { backendUrl } from "@/lib/backend";
import { backendUnavailable, PRIVATE_JSON_HEADERS } from "@/lib/backend-proxy";
import { isLoopbackHost } from "@/lib/local-workstation";
import { isHostAllowed, parseAuthority, resolveHostPolicy } from "@/lib/web-entry-policy.mjs";

export const dynamic = "force-dynamic";

const sessions = "/v1/device-sessions";
const summary = /^\/v2\/dashboard\/lens\/(overview|holdings-positions)\?detail=summary&run_id=[A-Za-z0-9_-]{1,100}$/;

function nativeRequest(request: Request) {
  const policy = resolveHostPolicy();
  const headers = request.headers;
  const host = parseAuthority(headers.get("x-forwarded-host") ?? headers.get("host"));
  return policy.mode === "personal_tailnet" && policy.enforced && host &&
    !isLoopbackHost(host.host) && isHostAllowed(host, policy.entries) &&
    headers.get("x-forwarded-proto") === "https" && headers.get("x-trading-max-session") === "ios" &&
    !headers.has("origin") && !headers.has("sec-fetch-site") && !headers.has("cookie");
}

async function readOrEnroll(request: Request) {
  if (!nativeRequest(request)) return new Response(null, { status: 403 });
  const url = new URL(request.url);
  const path = url.pathname.slice("/api/ios".length) + url.search;
  const headers = new Headers({ "X-Trading-Max-Session": "ios" });
  let body: string | undefined;
  if (request.method === "POST" && path === sessions) {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify({ client: "ios", label: "iPhone" });
  } else if (request.method === "GET" && (
    path === sessions || path === "/v1/snapshots/latest" || path === "/v1/indices?scope=global" || summary.test(path)
  )) {
    const token = request.headers.get("authorization");
    if (!token || !/^Bearer [A-Za-z0-9_-]{1,128}$/.test(token)) return new Response(null, { status: 401 });
    headers.set("Authorization", token);
    const tag = request.headers.get("if-none-match");
    if (tag && summary.test(path)) headers.set("If-None-Match", tag);
  } else {
    return new Response(null, { status: 404 });
  }

  try {
    const base = new URL(backendUrl() ?? "");
    if (base.origin + "/" !== base.href || !isLoopbackHost(base.hostname) || base.protocol !== "http:") {
      return backendUnavailable();
    }
    const result = await fetch(base.origin + path, {
      method: request.method, headers, body, signal: request.signal, redirect: "error", cache: "no-store",
    });
    const responseHeaders = new Headers(PRIVATE_JSON_HEADERS);
    const tag = result.headers.get("etag");
    if (tag && summary.test(path)) {
      responseHeaders.set("ETag", tag);
      responseHeaders.set("Vary", "Authorization");
      responseHeaders.set("Cache-Control", "private, no-cache");
    }
    return new Response(result.body, { status: result.status, headers: responseHeaders });
  } catch {
    return backendUnavailable("Hub unavailable");
  }
}

export const GET = readOrEnroll;
export const POST = readOrEnroll;
