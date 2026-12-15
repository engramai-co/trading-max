import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GET, POST } from "@/app/api/backend/settings/connected-ai/route";
import { connectedAIActions } from "./connected-ai";

vi.mock("server-only", () => ({}));

const backend = "http://127.0.0.1:8421";
const host = "127.0.0.1:3413";
const upstream = vi.fn<typeof fetch>();

function request(method: "GET" | "POST", headers: Record<string, string> = {}, body = '{"action":"connect"}') {
  return new Request(`http://${host}/api/backend/settings/connected-ai`, {
    method,
    headers: {
      host, "sec-fetch-site": "same-origin",
      ...(method === "POST" && { origin: `http://${host}`, "content-type": "application/json" }),
      ...headers,
    },
    body: method === "POST" ? body : undefined,
  });
}

beforeEach(() => {
  vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "local_workstation");
  vi.stubEnv("PORT", "3413");
  vi.stubEnv("HOSTNAME", "127.0.0.1");
  vi.stubEnv("PORTFOLIO_BACKEND_URL", backend);
  vi.stubEnv("PORTFOLIO_BACKEND_TOKEN", "synthetic-secret");
  vi.stubGlobal("fetch", upstream.mockImplementation(async () => Response.json({ state: "disconnected" })));
});

afterEach(() => {
  upstream.mockReset();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe.each(["GET", "POST"] as const)("Connected AI %s", (method) => {
  const handle = method === "GET" ? GET : POST;

  it.each([["127.0.0.1", "127.0.0.1"], ["localhost", "::ffff:127.0.0.1"], ["[::1]", "::1"]])(
    "accepts Next's direct headers on %s and uses only the server token", async (name, address) => {
      const authority = name + ":3413";
      const response = await handle(request(method, {
        host: authority, origin: "http://" + authority, "x-forwarded-host": authority,
        "x-forwarded-proto": "http", "x-forwarded-port": "3413", "x-forwarded-for": address,
        authorization: "Bearer synthetic-browser", cookie: "synthetic",
      }));
      expect(response.status).toBe(200);
      expect(response.headers.get("cache-control")).toBe("private, no-store");
      expect(await response.json()).toEqual({ state: "disconnected" });
      const [url, init] = upstream.mock.calls[0];
      expect(url).toBe(backend + "/v1/settings/connected-ai");
      expect(init).toMatchObject({ redirect: "error", cache: "no-store" });
      const forwarded = new Headers(init?.headers);
      expect(forwarded.get("authorization")).toBe("Bearer synthetic-secret");
      expect(forwarded.get("x-trading-max-caller")).toBe("web");
      expect(forwarded.has("cookie")).toBe(false);
      expect(forwarded.has("origin")).toBe(false);
    },
  );

  it.each([
    ["host", "workspace.example:3413"], ["host", "localhost.example:3413"], ["host", "127.1:3413"],
    ["host", host + ", localhost:3413"], ["host", "localhost:1234"], ["origin", "null"],
    ["origin", "http://localhost:3413"], ["origin", "https://" + host], ["origin", "http://" + host + "/path"],
    ["sec-fetch-site", "cross-site"], ["sec-fetch-site", "same-site"], ["forwarded", "for=192.0.2.1"],
    ["x-forwarded-host", "workspace.example"], ["x-forwarded-host", host + ", workspace.example"],
    ["x-forwarded-proto", "https"], ["x-forwarded-port", "443"], ["x-real-ip", "192.0.2.1"],
    ["x-forwarded-for", "192.0.2.1"], ["x-forwarded-for", "127.0.0.1, 192.0.2.1"],
  ])("rejects %s = %s before reading or forwarding", async (name, value) => {
    const incoming = request(method, { [name]: value });
    const response = await handle(incoming);
    expect(response.status).toBe(403);
    expect(response.headers.get("cache-control")).toBe("private, no-store");
    expect(incoming.bodyUsed).toBe(false);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("rejects missing host, remote deployments and remote Hub destinations", async () => {
    const incoming = request(method);
    incoming.headers.delete("host");
    expect((await handle(incoming)).status).toBe(403);
    vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "personal_tailnet");
    expect((await handle(request(method))).status).toBe(403);
    vi.stubEnv("TRADING_MAX_DEPLOYMENT_MODE", "local_workstation");
    vi.stubEnv("PORTFOLIO_BACKEND_URL", "https://127.0.0.1@workspace.example");
    expect((await handle(request(method))).status).toBe(403);
    expect(upstream).not.toHaveBeenCalled();
  });
});

it("allows a local status read without Origin but requires Origin and JSON for actions", async () => {
  expect((await GET(request("GET"))).status).toBe(200);
  const incoming = request("POST");
  incoming.headers.delete("origin");
  expect((await POST(incoming)).status).toBe(403);
  expect((await POST(request("POST", { "content-type": "text/plain" }))).status).toBe(415);
  expect(upstream).toHaveBeenCalledOnce();
});

it.each(connectedAIActions)("forwards the %s action", async (action) => {
  const body = JSON.stringify({ action });
  expect((await POST(request("POST", {}, body))).status).toBe(200);
  expect(upstream.mock.calls[0][1]).toMatchObject({ method: "POST", body });
});

it.each(["{", "null", "{}", '{"action":"approve"}', '{"action":"connect","url":"https://example.org"}'])(
  "rejects unrecognised body %s", async (body) => {
    expect((await POST(request("POST", {}, body))).status).toBe(400);
    expect(upstream).not.toHaveBeenCalled();
  },
);
