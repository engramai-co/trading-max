import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { GET, POST } from "@/app/api/ios/[...path]/route";

vi.mock("server-only", () => ({}));

const host = "mac.example.test";
const hub = "http://127.0.0.1:8421";
const session = "/v1/device-sessions";
const lens = "/v2/dashboard/lens/overview?detail=summary&run_id=one";
const upstream = vi.fn<typeof fetch>();

function request(path: string, method = "GET", extra: Record<string, string> = {}) {
  return new Request("https://" + host + "/api/ios" + path, {
    method,
    headers: {
      host, "x-forwarded-proto": "https", "X-Trading-Max-Session": "ios",
      Authorization: "Bearer synthetic-secret", ...extra,
    },
  });
}

beforeEach(() => {
  vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "personal_tailnet");
  vi.stubEnv("TRADING_MAX_TAILNET_HOSTS", host + ",100.64.0.5,[fd7a:115c:a1e0::5]");
  vi.stubEnv("TRADING_MAX_TAILNET_DISCOVERY_ERROR", "");
  vi.stubEnv("PORTFOLIO_BACKEND_URL", hub);
  vi.stubEnv("PORTFOLIO_BACKEND_TOKEN", "legacy");
  vi.stubGlobal("fetch", upstream);
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  upstream.mockReset();
});

it("enrolls only the iPhone with no inherited credentials", async () => {
  upstream.mockResolvedValue(Response.json({ token: "synthetic-secret" }, { status: 201 }));
  const result = await POST(request(session, "POST"));
  expect(result.status).toBe(201);
  expect(result.headers.get("cache-control")).toContain("no-store");
  const [url, init] = upstream.mock.calls[0];
  expect(url).toBe(hub + session);
  expect(init?.body).toBe(JSON.stringify({ client: "ios", label: "iPhone" }));
  expect(new Headers(init?.headers).has("authorization")).toBe(false);
  expect(init?.redirect).toBe("error");
});

it.each(["0", "1"])("uses only the phone token with browser sessions %s", async mode => {
  vi.stubEnv("TRADING_MAX_WEB_SESSIONS", mode);
  upstream.mockResolvedValue(new Response(null, { status: 304, headers: { ETag: '"one"' } }));
  const result = await GET(request(lens, "GET", { "If-None-Match": '"one"' }));
  expect(result.status).toBe(304);
  expect(result.headers.get("etag")).toBe('"one"');
  const [url, init] = upstream.mock.calls[0];
  expect(url).toBe(hub + lens);
  expect(init?.redirect).toBe("error");
  expect(Object.fromEntries(new Headers(init?.headers))).toEqual({
    authorization: "Bearer synthetic-secret", "x-trading-max-session": "ios", "if-none-match": '"one"',
  });
});

it("refuses other roots, browser traffic, writes and unpinned views", async () => {
  const refused: Record<string, string>[] = [
    { cookie: "browser=1" }, { origin: "https://" + host }, { "sec-fetch-site": "same-origin" },
    { "x-forwarded-proto": "http" }, { host: "other.example.test" }, { "X-Trading-Max-Session": "" },
  ];
  for (const headers of refused) {
    expect((await POST(request(session, "POST", headers))).status).toBe(403);
  }
  expect((await GET(request(lens, "GET", { Authorization: "" }))).status).toBe(401);
  expect((await POST(request("/v1/jobs", "POST"))).status).toBe(404);
  expect((await GET(request("/v2/dashboard/lens/overview"))).status).toBe(404);
  expect((await GET(request(lens + "&account=A"))).status).toBe(404);
  vi.stubEnv("PORTFOLIO_BACKEND_URL", "http://other.example.test");
  expect((await GET(request(session))).status).toBe(503);
  vi.stubEnv("TRADING_MAX_TAILNET_DISCOVERY_ERROR", "unknown host");
  expect((await POST(request(session, "POST"))).status).toBe(403);
  expect(upstream).not.toHaveBeenCalled();
});
