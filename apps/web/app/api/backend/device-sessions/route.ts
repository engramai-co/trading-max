import { NextResponse } from "next/server";
import type { components } from "@/lib/api-schema";
import { backendFetch } from "@/lib/backend";
import {
  backendUnavailable, boundedBody, JSON_MEDIA_TYPES, parseHttpOrigin, privateJsonResponse, PRIVATE_JSON_HEADERS,
  proxyToBackend, validateWriteRequest,
} from "@/lib/backend-proxy";
import { currentDevice, loopbackSession, secureSession, webSessionsEnabled } from "@/lib/device-session-server";
import { isLoopbackHost } from "@/lib/local-workstation";

const path = "/v1/device-sessions";

export async function GET(request: Request) {
  const response = await proxyToBackend(path, { signal: request.signal });
  if (response.status !== 401) return response;
  const device = await currentDevice();
  if (!device) return response;
  const denied = new NextResponse(null, { status: 401, headers: PRIVATE_JSON_HEADERS });
  denied.cookies.set(device.name, "", {
    httpOnly: true, sameSite: "strict", secure: device.name === secureSession, path: "/", maxAge: 0,
  });
  return denied;
}

export async function POST(request: Request) {
  const rejected = validateWriteRequest(request, { allowedMediaTypes: JSON_MEDIA_TYPES });
  if (rejected) return rejected;
  const origin = parseHttpOrigin(request.headers.get("origin") ?? "");
  const secure = origin?.startsWith("https://");
  if (!webSessionsEnabled() || !origin || (!secure && !isLoopbackHost(new URL(origin).hostname))) {
    return privateJsonResponse({ detail: "Secure origin required" }, { status: 403 });
  }
  const body = await boundedBody(request);
  if (body instanceof Response) return body;
  if (await currentDevice()) return GET(request);
  const label = /Mobile|Android/i.test(request.headers.get("user-agent") ?? "") ? "Mobile browser" : "Browser";
  try {
    const upstream = await backendFetch(path, {
      method: "POST", signal: request.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ client: "web", label }),
    });
    if (upstream.status !== 201) return backendUnavailable("Device registration failed");
    const { token, expiresAt } = await upstream.json() as components["schemas"]["IssuedSession"];
    if (!token || !Date.parse(expiresAt)) return backendUnavailable("Invalid device session");
    const response = new NextResponse(null, { status: 201, headers: PRIVATE_JSON_HEADERS });
    response.cookies.set(secure ? secureSession : loopbackSession, token, {
      httpOnly: true, sameSite: "strict", secure, path: "/", expires: new Date(expiresAt),
    });
    return response;
  } catch {
    return backendUnavailable("Device registration unavailable");
  }
}
