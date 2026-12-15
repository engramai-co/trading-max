import { afterEach, describe, expect, it, vi } from "vitest";
import { PHASE_DEVELOPMENT_SERVER, PHASE_PRODUCTION_BUILD } from "next/constants";

vi.mock("server-only", () => ({}));

import nextConfig from "../next.config";
import { GET as getBackendHealth } from "../app/api/backend/health/route";
import { loadHealthDetails } from "./health-server";
import type { RuntimeComponentStatus } from "./types";

const MATCHING_COMMIT = "1111222233334444555566667777888899990000";
const OTHER_COMMIT = "bbbb222233334444555566667777888899990000";

describe("web build metadata injection and health proxy", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it("injects build metadata during Next production builds and proxies it on /api/backend/health", async () => {
    vi.stubEnv("TRADING_MAX_BUILD_VERSION", "1.97.10");
    vi.stubEnv("TRADING_MAX_BUILD_COMMIT", MATCHING_COMMIT);
    vi.stubEnv("TRADING_MAX_BUILD_TIME", "2026-12-03T07:00:00Z");

    const built = nextConfig(PHASE_PRODUCTION_BUILD);
    expect(built.env?.NEXT_PUBLIC_TRADING_MAX_WEB_VERSION).toBe("1.97.10");
    expect(built.env?.NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT).toBe(MATCHING_COMMIT);
    expect(built.env?.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME).toBe("2026-12-03T07:00:00Z");

    vi.stubEnv("PORTFOLIO_BACKEND_URL", "http://127.0.0.1:8421");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID", "web-build-uuid");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL) => {
        const target = String(input);
        if (target.endsWith("/health")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              service: "trading_max-api",
              latestRunId: "run-1",
              activeJobId: null,
              queue: { queued: 0, running: 0 },
            }),
            {
              status: 200,
              headers: {
                "content-type": "application/json",
                "server-timing": "upstream;dur=2.1",
              },
            },
          );
        }
        return new Response(JSON.stringify({ jobs: [] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }),
    );

    const proxied = await getBackendHealth(new Request("http://127.0.0.1:3413/api/backend/health"));
    expect(proxied.status).toBe(200);
    expect(proxied.headers.get("cache-control")).toBe("private, no-store");
    expect(proxied.headers.get("x-trading-max-web-build")).toBe("web-build-uuid");
    expect(proxied.headers.get("server-timing")).toContain("upstream;dur=2.1");

    const proxiedJson = (await proxied.json()) as { web?: RuntimeComponentStatus };
    expect(proxiedJson.web?.version).toBe("1.97.10");
    expect(proxiedJson.web?.gitCommit).toBe(MATCHING_COMMIT);
    expect(proxiedJson.web?.buildTime).toBe("2026-12-03T07:00:00Z");
    expect(proxiedJson.web?.buildId).toBe("web-build-uuid");
    expect(proxiedJson.web?.startedAt).toBeTruthy();

    const details = await loadHealthDetails();
    expect(details.health?.latestRunId).toBe("run-1");
    expect(details).not.toHaveProperty("web");
  });

  it("uses embedded production web identity over runtime env", async () => {
    vi.resetModules();
    vi.doMock("./web-build", () => ({
      webBuildId: "embedded-build-uuid",
      webBuildVersion: "1.97.10",
      webBuildCommit: MATCHING_COMMIT,
      webBuildTime: "2026-12-03T07:00:00Z",
      webBuildHeader: "x-trading-max-web-build",
    }));
    vi.stubEnv("NODE_ENV", "production");
    vi.stubEnv("TRADING_MAX_BUILD_VERSION", "9.9.9");
    vi.stubEnv("TRADING_MAX_BUILD_COMMIT", OTHER_COMMIT);
    vi.stubEnv("TRADING_MAX_BUILD_TIME", "1999-01-01T00:00:00Z");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_VERSION", "9.9.9");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT", OTHER_COMMIT);
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME", "1999-01-01T00:00:00Z");
    vi.stubEnv("NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID", "spoofed-build-id");
    vi.stubEnv("PORTFOLIO_BACKEND_URL", "http://127.0.0.1:8421");
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            status: "ok",
            service: "trading_max-api",
            latestRunId: "run-1",
            web: { version: "1.97.8", gitCommit: OTHER_COMMIT, buildId: "stale-upstream-web" },
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      ),
    );

    try {
      const { webComponentRuntimeStatus: webStatusFresh } = await import("./health-server");
      const { GET: getFreshHealth } = await import("../app/api/backend/health/route");

      const own = webStatusFresh();
      expect(own?.version).toBe("1.97.10");
      expect(own?.gitCommit).toBe(MATCHING_COMMIT);
      expect(own?.buildTime).toBe("2026-12-03T07:00:00Z");
      expect(own?.buildId).toBe("embedded-build-uuid");

      const proxied = await getFreshHealth(new Request("http://127.0.0.1:3413/api/backend/health"));
      expect(proxied.headers.get("x-trading-max-web-build")).toBe("embedded-build-uuid");
      const proxiedPayload = (await proxied.json()) as { web?: RuntimeComponentStatus };
      expect(proxiedPayload.web?.version).toBe("1.97.10");
      expect(proxiedPayload.web?.buildId).toBe("embedded-build-uuid");
    } finally {
      vi.doUnmock("./web-build");
      vi.resetModules();
    }

    const devConfig = nextConfig(PHASE_DEVELOPMENT_SERVER);
    expect(devConfig.env?.NEXT_PUBLIC_TRADING_MAX_WEB_VERSION).toBeTruthy();
    expect(devConfig.env?.NEXT_PUBLIC_TRADING_MAX_WEB_COMMIT).toBe("");
    expect(devConfig.env?.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_TIME).toBe("");
  });
});
