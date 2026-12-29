import "server-only";

import { currentDevice, webSessionsEnabled } from "./device-session-server";

export function backendUrl() {
  return process.env.PORTFOLIO_BACKEND_URL?.replace(/\/+$/, "") ?? null;
}

export async function backendFetch(pathname: string, init?: RequestInit) {
  const baseUrl = backendUrl();
  if (!baseUrl) {
    throw new Error("PORTFOLIO_BACKEND_URL is not configured");
  }
  const headers = new Headers(init?.headers);
  headers.set("X-Trading-Max-Caller", "web");
  headers.delete("Authorization");
  headers.delete("Cookie");
  const enrolling = pathname === "/v1/device-sessions" && init?.method === "POST";
  headers.delete("X-Trading-Max-Session");
  if (!webSessionsEnabled()) {
    const token = process.env.PORTFOLIO_BACKEND_TOKEN;
    if (token) headers.set("Authorization", `Bearer ${token}`);
  } else if (pathname !== "/health" && pathname !== "/ready" && !enrolling) {
    const device = await currentDevice();
    if (!device?.value) return Response.json({ detail: "Device session required" }, { status: 401 });
    headers.set("X-Trading-Max-Session", "web");
    headers.set("Authorization", `Bearer ${device.value}`);
  }
  return fetch(`${baseUrl}${pathname}`, {
    ...init,
    cache: "no-store",
    redirect: "error",
    headers,
  });
}
