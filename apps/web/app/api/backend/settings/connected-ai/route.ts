import { backendUrl } from "@/lib/backend";
import { boundedBody, JSON_MEDIA_TYPES, privateJsonResponse, proxyToBackend, validateWriteRequest } from "@/lib/backend-proxy";
import { connectedAIActions, isConfirmationId } from "@/lib/connected-ai";
import { webSessionsEnabled } from "@/lib/device-session-server";
import { isLocalWorkstationMode, isLoopbackHost } from "@/lib/local-workstation";
import { parseAuthority } from "@/lib/web-entry-policy.mjs";

const path = "/v1/settings/connected-ai";
const loopbackAddresses = new Set(["127.0.0.1", "::1", "::ffff:127.0.0.1"]);
const nextForwardedHeaders = new Set(["x-forwarded-for", "x-forwarded-host", "x-forwarded-port", "x-forwarded-proto"]);

function directManagedRequest(request: Request) {
  if (process.env.TRADING_MAX_DEPLOYMENT_MODE?.trim().toLowerCase() !== "personal_tailnet") return false;
  const { headers } = request;
  if (new URL(request.url).protocol !== "http:" || (headers.get("x-forwarded-proto") ?? "http") !== "http") return false;
  const bind = process.env.HOSTNAME ?? "";
  if (!isLoopbackHost(bind) && bind !== "::1") return false;
  if (!webSessionsEnabled() && !process.env.PORTFOLIO_BACKEND_TOKEN?.trim()) return false;
  if (!headers.has("x-forwarded-for")) return false;
  for (const name of headers.keys()) {
    if (name.startsWith("tailscale-") || name.startsWith("x-tailscale-") || name === "x-real-ip"
      || name === "x-original-host" || name === "cf-connecting-ip"
      || (name.startsWith("x-forwarded-") && !nextForwardedHeaders.has(name))) return false;
  }
  return true;
}

function localBackend() {
  const base = backendUrl();
  if (!base) return true;
  try {
    const url = new URL(base);
    return (url.protocol === "http:" || url.protocol === "https:") && isLoopbackHost(url.hostname)
      && !url.username && !url.password && !url.search && !url.hash && url.pathname === "/";
  } catch {
    return false;
  }
}

function localRequest(request: Request) {
  const { headers } = request;
  const host = parseAuthority(headers.get("host"));
  const url = new URL(request.url);
  if (!host || !isLoopbackHost(host.host) || !isLoopbackHost(url.hostname)) return false;
  if (url.protocol !== "http:" && url.protocol !== "https:") return false;
  const port = url.port || (url.protocol === "https:" ? "443" : "80");
  const origin = new URL(`${url.protocol}//${host.canonical}`).origin;
  const suppliedOrigin = headers.get("origin");
  if (request.method === "POST" && !suppliedOrigin) return false;
  if (suppliedOrigin !== null && suppliedOrigin !== origin) return false;
  if (host.port !== (url.port || null) || (process.env.PORT && process.env.PORT !== port)) return false;
  if (headers.has("forwarded") || headers.has("via")) return false;
  for (const name of ["x-forwarded-for", "x-real-ip"]) {
    const address = headers.get(name);
    if (address !== null && !loopbackAddresses.has(address)) return false;
  }
  return (headers.get("x-forwarded-host") ?? host.canonical).toLowerCase() === host.canonical
    && (headers.get("x-forwarded-port") ?? port) === port
    && (headers.get("x-forwarded-proto") ?? url.protocol.slice(0, -1)) === url.protocol.slice(0, -1);
}

function guard(request: Request) {
  if ((!isLocalWorkstationMode() && !directManagedRequest(request)) || !localRequest(request) || !localBackend()) {
    return privateJsonResponse({ detail: { code: "local_only", message: "Direct loopback access required" } }, { status: 403 });
  }
  return validateWriteRequest(request, request.method === "POST" ? { allowedMediaTypes: JSON_MEDIA_TYPES } : undefined);
}

export async function GET(request: Request) {
  return guard(request) ?? proxyToBackend(path, { redirect: "error", signal: request.signal });
}

export async function POST(request: Request) {
  const rejected = guard(request);
  if (rejected) return rejected;
  const bytes = await boundedBody(request);
  if (bytes instanceof Response) return bytes;
  const body = await new Response(bytes).json().catch(() => null);
  const confirmed = body?.action === "connect" && isConfirmationId(body.confirmationId);
  if (!body || !connectedAIActions.includes(body.action) || Object.keys(body).length !== (confirmed ? 2 : 1)) {
    return privateJsonResponse({ detail: { code: "invalid_action", message: "Invalid Connected AI action" } }, { status: 400 });
  }
  return proxyToBackend(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: body.action, confirmationId: body.confirmationId }),
    redirect: "error",
  });
}
