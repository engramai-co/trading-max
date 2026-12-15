import { backendUrl } from "@/lib/backend";
import { JSON_MEDIA_TYPES, privateJsonResponse, proxyToBackend, validateWriteRequest } from "@/lib/backend-proxy";
import { connectedAIActions } from "@/lib/connected-ai";
import { isLocalWorkstationMode, isLoopbackHost } from "@/lib/local-workstation";
import { parseAuthority } from "@/lib/web-entry-policy.mjs";

const path = "/v1/settings/connected-ai";
const loopbackAddresses = new Set(["127.0.0.1", "::1", "::ffff:127.0.0.1"]);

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
  if (!isLocalWorkstationMode() || !localRequest(request) || !localBackend()) {
    return privateJsonResponse({ detail: { code: "local_only", message: "Local workstation required" } }, { status: 403 });
  }
  return validateWriteRequest(request, request.method === "POST" ? { allowedMediaTypes: JSON_MEDIA_TYPES } : undefined);
}

export async function GET(request: Request) {
  return guard(request) ?? proxyToBackend(path, { redirect: "error", signal: request.signal });
}

export async function POST(request: Request) {
  const rejected = guard(request);
  if (rejected) return rejected;
  const body = await request.json().catch(() => null);
  if (!body || !connectedAIActions.includes(body.action) || Object.keys(body).length !== 1) {
    return privateJsonResponse({ detail: { code: "invalid_action", message: "Invalid Connected AI action" } }, { status: 400 });
  }
  return proxyToBackend(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: body.action }),
    redirect: "error",
  });
}
