import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
const jar = vi.hoisted(() => new Map<string, string>());
vi.mock("next/headers", () => ({
  cookies: async () => ({ get: (key: string) => jar.has(key) ? {value: jar.get(key)} : undefined }),
  headers: async () => new Headers({host: "127.0.0.1:3413", "x-forwarded-proto":"http"}),
}));

import { backendFetch } from "./backend";
import { proxyAssistantChat } from "./assistant-proxy";
import { proxyJsonRequest } from "./backend-proxy";
import { readPreparedHistory } from "./history-server";

const fetchHub = vi.fn<typeof fetch>();
const session = "__Host-tm-device";
const origin = "https://hub.example";
const request = (headers: Record<string, string> = {}) => new Request(origin, {
  method: "POST", body: "{}",
  headers: { "Content-Type": "application/json", origin, "Sec-Fetch-Site": "same-origin", ...headers },
});

beforeEach(() => {
  vi.stubEnv("TRADING_MAX_ENV", "production");
  vi.stubEnv("TRADING_MAX_WEB_SESSIONS", "1");
  vi.stubEnv("PORTFOLIO_BACKEND_URL", "http://127.0.0.1:8421");
  vi.stubEnv("PORTFOLIO_BACKEND_TOKEN", "synthetic-secret");
  vi.stubGlobal("fetch", fetchHub);
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  fetchHub.mockReset();
  jar.clear();
});

it("isolates credentials on reads, writes and streaming responses", async () => {
  fetchHub.mockImplementation(async () => Response.json({}));
  jar.set(session, "phone");
  await backendFetch("/v1/profile", { headers: { Authorization: "Bearer forged", Cookie: "third=value" } });
  jar.set(session, "desktop");
  await proxyJsonRequest("/v1/profile", request(), "PATCH");
  const chat = request();
  await proxyAssistantChat(chat);
  expect(fetchHub.mock.calls[2][1]?.signal).toBe(chat.signal);
  expect(fetchHub.mock.calls.map(([, init]) => {
    const headers = new Headers(init?.headers);
    expect(headers.has("cookie")).toBe(false);
    expect(headers.get("x-trading-max-session")).toBe("web");
    expect(init?.redirect).toBe("error");
    return headers.get("authorization");
  })).toEqual(["Bearer phone", "Bearer desktop", "Bearer desktop"]);
});

it("never falls back to a shared credential or replays a declined write", async () => {
  fetchHub.mockImplementation(async () => new Response(null, { status: 401 }));
  expect((await backendFetch("/v1/profile")).status).toBe(401);
  expect(fetchHub).not.toHaveBeenCalled();
  jar.set(session, "revoked");
  expect((await proxyJsonRequest("/v1/profile", request(), "PATCH")).status).toBe(401);
  expect(fetchHub).toHaveBeenCalledOnce();
});

it("does not share pending or prepared histories across sessions", async () => {
  const selection = { runId: "test", range: "3M", scope: "total" } as const;
  fetchHub.mockImplementation(async (_url, init) => {
    if (new Headers(init?.headers).get("authorization") === "Bearer revoked") {
      return new Response(null, {status: 401});
    }
    return Response.json({ runId: "test", dataRevision: "test", nav: [], intradayNav: [] });
  });
  jar.set(session, "phone");
  const pending = Promise.withResolvers<Response>();
  fetchHub.mockImplementationOnce(() => pending.promise);
  const phone = readPreparedHistory(selection);
  await new Promise(resolve => setImmediate(resolve));
  jar.set(session, "revoked");
  const denied = readPreparedHistory(selection);
  pending.resolve(Response.json({ runId: "test", dataRevision: "test", nav: [], intradayNav: [] }));
  await phone;
  await expect(denied).rejects.toMatchObject({status: 401});
  await expect(readPreparedHistory(selection)).rejects.toMatchObject({status: 401});
  expect(fetchHub.mock.calls.map(([,init]) => init?.method ?? "GET")).toEqual(["GET","GET","GET"]);
});

it("issues a host-only, inaccessible cookie and never returns the Hub bearer in JSON", async () => {
  const { POST } = await import("@/app/api/backend/device-sessions/route");
  for (const site of [origin, "http://127.0.0.1:3413"]) {
    fetchHub.mockResolvedValueOnce(Response.json({
      token: "synthetic-secret", id: "phone", expiresAt: "2030-01-01T00:00:00Z",
    }, { status: 201 }));
    const response = await POST(new Request(site, {method:"POST", body:"{}", headers:{
      origin:site, "content-type":"application/json",
    }}));
    const cookie = response.headers.get("set-cookie");
    expect(response.status).toBe(201);
    expect(cookie).toContain("HttpOnly");
    expect(cookie).toMatch(/SameSite=Strict/i);
    expect(cookie).toContain("Path=/");
    expect(cookie).not.toMatch(/Domain=/i);
    expect(cookie?.includes("Secure")).toBe(site === origin);
    expect(cookie?.startsWith(session + "=")).toBe(site === origin);
    expect(await response.text()).not.toContain("synthetic-secret");
    expect(response.headers.get("cache-control")).toContain("no-store");
    const [url, init] = fetchHub.mock.calls.at(-1)!;
    expect(url).toMatch(/\/v1\/device-sessions$/);
    expect(new Headers(init?.headers).has("authorization")).toBe(false);
    expect(JSON.parse(String(init?.body))).toMatchObject({ client: "web" });
  }
});

it("rejects insecure or cross-site enrollment and revocation", async () => {
  const { POST } = await import("@/app/api/backend/device-sessions/route");
  const { DELETE } = await import("@/app/api/backend/device-sessions/[id]/route");
  const rejected: Record<string,string>[] = [{"Sec-Fetch-Site":"same-site"}, {"Sec-Fetch-Site":"cross-site"}, {origin:"null"}];
  for (const headers of rejected) {
    expect((await POST(request(headers))).status).toBe(403);
  }
  const insecure = "http://hub.example";
  expect((await POST(new Request(insecure, {method:"POST", headers:{origin:insecure,"Content-Type":"application/json"}}))).status).toBe(403);
  jar.set(session, "phone");
  for (const headers of [{origin:"https://elsewhere.example"}, {}]) {
    const incoming = new Request(origin, { method: "DELETE", headers: headers as Record<string,string> });
    expect((await DELETE(incoming, {params: Promise.resolve({id:"desktop"})})).status).toBe(403);
  }
  expect(fetchHub).not.toHaveBeenCalled();
});

it("expires only the rejected browser cookie without re-enrolling", async () => {
  const { GET } = await import("@/app/api/backend/device-sessions/route");
  jar.set(session, "phone");
  fetchHub.mockResolvedValueOnce(new Response(null,{status:401}));
  const response = await GET(new Request(origin));
  expect(response.status).toBe(401);
  expect(response.headers.get("set-cookie")).toMatch(/^__Host-tm-device=;.*Max-Age=0/);
  expect(fetchHub).toHaveBeenCalledOnce();
});

it("preserves revocation status on composite reads", async () => {
  const details = await import("@/app/api/backend/health/details/route");
  const task = await import("@/app/api/backend/health/task/route");
  jar.set(session, "revoked");
  fetchHub.mockImplementation(async () => new Response(null,{status:401}));
  expect((await details.GET(new Request(origin))).status).toBe(401);
  expect((await task.GET(new Request(origin + "/?job=test"))).status).toBe(401);
});

it("forwards the loopback session for the deployed summary check", async () => {
  const { loopbackSession } = await import("./device-session-server");
  jar.set(loopbackSession, "synthetic-probe");
  fetchHub.mockResolvedValueOnce(Response.json({}));
  expect((await backendFetch("/v1/dashboard/lens/overview?detail=summary")).status).toBe(200);
  expect(new Headers(fetchHub.mock.calls[0][1]?.headers).get("authorization")).toBe("Bearer synthetic-probe");
});

it("never forwards registration metadata across origins or without same-origin evidence", async () => {
  const { POST } = await import("@/app/api/backend/device-sessions/route");
  const spoofed = request({ origin: "https://elsewhere.example" });
  const oversized = request({ "Content-Length": "1000001" });
  expect((await POST(spoofed)).status).toBe(403);
  expect((await POST(oversized)).status).toBe(413);
  expect(fetchHub).not.toHaveBeenCalled();
});

it("checks rewritten private HTTPS origins against the host policy", async () => {
  vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "personal_tailnet");
  vi.stubEnv("TRADING_MAX_TAILNET_HOSTS", "hub.example,100.64.0.1,[fd7a:115c:a1e0::1]");
  const { POST } = await import("@/app/api/backend/device-sessions/route");
  const headers = { host: "127.0.0.1:3413", "x-forwarded-proto": "https" };
  fetchHub.mockResolvedValueOnce(Response.json({
    token: "synthetic-secret", id: "phone", expiresAt: "2030-01-01T00:00:00Z",
  }, { status: 201 }));
  expect((await POST(request(headers))).status).toBe(201);
  expect((await POST(request({ ...headers, origin: "https://elsewhere.example" }))).status).toBe(403);
  expect(fetchHub).toHaveBeenCalledOnce();
});

it("opts a synthetic broker preview into session checks without any deployment token", async () => {
  vi.stubEnv("TRADING_MAX_ENV", "desktop-preview");
  vi.stubEnv("TRADING_MAX_BROKER_PREVIEW", "1");
  vi.stubEnv("PORTFOLIO_BACKEND_TOKEN", undefined);
  const profile = await import("@/app/api/backend/profile/route");
  const sessions = await import("@/app/api/backend/device-sessions/route");
  const { loopbackSession } = await import("./device-session-server");
  const url = "http://127.0.0.1:3413";
  expect((await profile.GET()).status).toBe(401);
  expect(fetchHub).not.toHaveBeenCalled();
  fetchHub.mockResolvedValueOnce(Response.json({
    token: "synthetic-device", id: "phone", expiresAt: "2030-01-01T00:00:00Z",
  }, { status: 201 }));
  const issued = await sessions.POST(new Request(url, {
    method: "POST", headers: { origin: url, "content-type": "application/json" }, body: "{}",
  }));
  expect(issued.status).toBe(201);
  const cookie = issued.headers.get("set-cookie")?.split(";")[0];
  expect(cookie).toBe(loopbackSession + "=synthetic-device");
  jar.set(loopbackSession, cookie!.split("=")[1]);
  fetchHub.mockResolvedValueOnce(Response.json({}));
  expect((await profile.GET()).status).toBe(200);
  const headers = new Headers(fetchHub.mock.calls.at(-1)?.[1]?.headers);
  expect(headers.get("x-trading-max-session")).toBe("web");
  expect(headers.get("authorization")).toBe("Bearer synthetic-device");
  fetchHub.mockResolvedValueOnce(new Response(null, { status: 401 }));
  expect((await profile.GET()).status).toBe(401);
  expect(fetchHub).toHaveBeenCalledTimes(3);
});
