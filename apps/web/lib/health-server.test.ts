import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("./backend", () => ({
  backendFetch: vi.fn(),
  backendUrl: vi.fn(),
}));

import { backendFetch, backendUrl } from "./backend";
import { loadHealthDetails } from "./health-server";

const fetchMock = vi.mocked(backendFetch);
const urlMock = vi.mocked(backendUrl);

describe("loadHealthDetails", () => {
  beforeEach(() => {
    fetchMock.mockReset();
    urlMock.mockReset();
    urlMock.mockReturnValue("http://127.0.0.1:8421");
  });

  it("keeps minimal health summary independently of failed refresh and jobs probes and drops operational diagnostics", async () => {
    const queue = { queued: 2, running: 1, succeeded: 4, failed: 1, interrupted: 0 };
    fetchMock.mockImplementation(async (pathname) => {
      if (pathname === "/health") {
        return Response.json({
          status: "ok",
          service: "trading_max-api",
          latestRunId: "run-1",
          activeJobId: "job-active",
          queue,
          worker: { worker_id: "w1", healthy: true },
          workers: [{ worker_id: "w1", healthy: true }],
          api: { version: "1.97.86" },
          web: { version: "1.97.86" },
          sqlite: { version: "3.53.1" },
          artifactAgeSeconds: 432_000,
          dataFreshness: { status: "ok", sources: [] },
        });
      }
      return new Response(null, { status: 503 });
    });

    const details = await loadHealthDetails();
    expect(details.health).toEqual({
      status: "ok",
      service: "trading_max-api",
      latestRunId: "run-1",
      activeJobId: "job-active",
      queue: { queued: 2, running: 1 },
    });
    expect(details).not.toHaveProperty("readiness");
    expect(details).not.toHaveProperty("outcomes");
    expect(details).not.toHaveProperty("web");
    expect(details.refresh).toBeNull();
    expect(details.jobs).toEqual([]);
    expect(details.errors.map(({ scope, status }) => [scope, status])).toEqual([
      ["refresh", 503],
      ["jobs", 503],
    ]);
  });

  it("forwards latest terminal jobs independently of the visible list", async () => {
    const terminal = [{ scope: "cfd", status: "failed", jobId: "old-cfd" }];
    fetchMock.mockImplementation(async (pathname) =>
      Response.json(pathname === "/v1/jobs?limit=12" ? { jobs: [], latestTerminalJobs: terminal } : {}),
    );
    const details = await loadHealthDetails();
    expect(details.jobs).toEqual([]);
    expect(details.latestTerminalJobs).toEqual(terminal);
  });

  it("reports a missing jobs array as an unavailable probe", async () => {
    fetchMock.mockImplementation(async () => Response.json({}));
    const details = await loadHealthDetails();
    expect(details.jobs).toEqual([]);
    expect(details.errors).toEqual([
      { scope: "jobs", status: 200, detail: "jobs returned an invalid response" },
    ]);
  });

  it("probes only health, refresh-state and jobs with abort cancellation", async () => {
    const { signal } = new AbortController();
    fetchMock.mockImplementation(async (pathname) =>
      Response.json(pathname === "/v1/jobs?limit=12" ? { jobs: [] } : {}),
    );
    await loadHealthDetails({ signal });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock).toHaveBeenCalledWith("/health", { signal });
    expect(fetchMock).toHaveBeenCalledWith("/v1/refresh-state", { signal });
    expect(fetchMock).toHaveBeenCalledWith("/v1/jobs?limit=12", { signal });
    expect(fetchMock).not.toHaveBeenCalledWith("/ready", expect.anything());
    expect(fetchMock).not.toHaveBeenCalledWith("/health?include_freshness=true", expect.anything());
    expect(fetchMock).not.toHaveBeenCalledWith("/v1/jobs/outcomes?days=7", expect.anything());
  });

  it("proxies plain /health on /api/backend/health without requesting dataFreshness", async () => {
    fetchMock.mockResolvedValue(Response.json({ status: "ok", service: "trading_max-api" }));
    const { GET: getPlainHealth } = await import("@/app/api/backend/health/route");
    const response = await getPlainHealth(new Request("http://localhost/api/backend/health"));
    expect(fetchMock).toHaveBeenCalledWith("/health", expect.anything());
    const body = (await response.json()) as Record<string, unknown>;
    expect(body).not.toHaveProperty("dataFreshness");
  });
});
