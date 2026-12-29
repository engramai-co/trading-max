import { afterEach, expect, it, vi } from "vitest";

import { GET as overview } from "@/app/api/backend/dashboard/lens/[view]/route";
import { GET, PATCH } from "@/app/api/backend/profile/route";

vi.mock("server-only", () => ({}));
vi.mock("next/headers", () => ({ cookies: async () => ({ get: () => undefined }) }));

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

it.each([undefined, "0"])("keeps deployed pages working before session cutover (%s)", async flag => {
  vi.stubEnv("TRADING_MAX_ENV", "production");
  vi.stubEnv("TRADING_MAX_REQUIRE_DEVICE_SESSIONS", "false");
  vi.stubEnv("TRADING_MAX_WEB_SESSIONS", flag);
  vi.stubEnv("TRADING_MAX_STATE_ROOT", undefined);
  vi.stubEnv("PORTFOLIO_BACKEND_URL", "http://127.0.0.1:8421");
  vi.stubEnv("PORTFOLIO_BACKEND_TOKEN", "synthetic-secret");
  const hub = vi.fn<typeof fetch>(async () => Response.json({}));
  vi.stubGlobal("fetch", hub);
  const update = (site: string) => PATCH(new Request("https://hub.example/api/backend/profile", {
    method: "PATCH", body: '{"locale":"en"}',
    headers: { "Content-Type": "application/json", Origin: "https://hub.example", "Sec-Fetch-Site": site },
  }));
  const probe = await overview(
    new Request("http://127.0.0.1:3413/api/backend/dashboard/lens/overview?detail=summary"),
    { params: Promise.resolve({ view: "overview" }) },
  );
  expect([probe.status, (await GET()).status, (await update("same-origin")).status]).toEqual([200, 200, 200]);
  expect((await update("cross-site")).status).toBe(403);
  expect(hub).toHaveBeenCalledTimes(3);
  for (const [, init] of hub.mock.calls) {
    const headers = new Headers(init?.headers);
    expect(headers.get("authorization")).toBe("Bearer synthetic-secret");
    expect(headers.has("x-trading-max-session")).toBe(false);
  }
});
