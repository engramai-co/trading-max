import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
vi.mock("./backend", () => ({
  backendFetch: vi.fn(),
  backendUrl: vi.fn(),
}));

import { backendFetch, backendUrl } from "./backend";
import { loadHealthDetails } from "./health-server";
import { GET as getHealthOutcomes } from "@/app/api/backend/health/outcomes/route";

const fetchMock = vi.mocked(backendFetch);
const urlMock = vi.mocked(backendUrl);

describe("loadHealthDetails", () => {
  beforeEach(() => {
    fetchMock.mockReset();
    urlMock.mockReset();
    urlMock.mockReturnValue("http://127.0.0.1:8421");
  });

  it("returns queue and outcomes independently of failed refresh and jobs probes", async () => {
    const queue = { queued: 2, running: 0, succeeded: 1, failed: 0, interrupted: 0 };
    const outcomes = { totals: { succeeded: 1 }, causes: [] };
    fetchMock.mockImplementation(async (pathname) => {
      if (pathname === "/health?include_freshness=true") return Response.json({ status: "ok", queue, artifactAgeSeconds: 432_000 });
      if (pathname === "/ready") return Response.json({ status: "ready" });
      if (pathname === "/v1/jobs/outcomes?days=7") return Response.json(outcomes);
      return new Response(null, { status: 503 });
    });

    const details = await loadHealthDetails();
    expect(details.health).toMatchObject({ queue, artifactAgeSeconds: 432_000 });
    expect(details.refresh).toBeNull();
    expect(details.jobs).toEqual([]);
    expect(details.outcomes).toEqual(outcomes);
    expect(details.errors.map(({ scope, status }) => [scope, status])).toEqual([
      ["refresh", 503], ["jobs", 503],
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

  it("can omit the supplemental outcome probe and forwards cancellation to the four core probes", async () => {
    const { signal } = new AbortController();
    fetchMock.mockImplementation(async (pathname) =>
      Response.json(pathname === "/v1/jobs?limit=12" ? { jobs: [] } : {}),
    );
    const details = await loadHealthDetails({ includeOutcomes: false, signal });
    expect(details.outcomes).toBeUndefined();
    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(fetchMock).not.toHaveBeenCalledWith("/v1/jobs/outcomes?days=7", expect.anything());
    expect(fetchMock.mock.calls.every(([, init]) => init?.signal === signal)).toBe(true);
  });

  it("returns an upstream outcomes failure from the standalone route and keeps the aggregate optional", async () => {
    fetchMock.mockImplementation(async (pathname) => {
      if (pathname === "/v1/jobs/outcomes?days=7") {
        return Response.json({ detail: "Synthetic internal diagnostic" }, { status: 503 });
      }
      return Response.json(pathname === "/v1/jobs?limit=12" ? { jobs: [] } : {});
    });
    const request = new Request("http://localhost/api/backend/health/outcomes");
    const response = await getHealthOutcomes(request);
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith("/v1/jobs/outcomes?days=7", { signal: request.signal });
    expect(response.status).toBe(503);
    expect(await response.json()).toEqual({ detail: "Update outcomes unavailable" });

    const details = await loadHealthDetails();
    expect(details.outcomes).toBeNull();
    expect(details.errors).toEqual([]);
  });

  it("handles legacy services without sqlite fields and preserves distinct API vs worker sqlite", async () => {
    const baseWorker = {
      worker_id: "worker-1",
      status: "idle",
      started_at: "2026-12-03T00:00:00Z",
      last_seen_at: "2026-12-03T00:01:00Z",
      current_job_id: null,
      worker_version: "durable-worker-lanes-v1",
      pid: 42,
      host: "synthetic-host",
      age_seconds: 1,
      healthy: true,
    };
    const queue = {
      queued: 0,
      running: 0,
      succeeded: 1,
      failed: 0,
      interrupted: 0,
      last_success_at: "2026-12-03T00:00:30Z",
    };

    fetchMock.mockImplementation(async (pathname) => {
      if (pathname === "/health?include_freshness=true") {
        return Response.json({
          status: "ok",
          service: "trading_max-api",
          latestRunId: "run-1",
          bootstrapError: null,
          activeJobId: null,
          writeAuthEnabled: false,
          queue,
          worker: baseWorker,
          artifactAgeSeconds: 5,
        });
      }
      if (pathname === "/ready") {
        return Response.json({
          status: "ready",
          service: "trading_max-api",
          latestRunId: "run-1",
          bootstrapError: null,
          queue,
          worker: baseWorker,
        });
      }
      if (pathname === "/v1/jobs?limit=12") return Response.json({ jobs: [] });
      if (pathname === "/v1/jobs/outcomes?days=7") return Response.json({ totals: { succeeded: 1 }, causes: [] });
      return Response.json({});
    });

    const legacyDetails = await loadHealthDetails();
    expect(legacyDetails.health?.sqlite).toBeUndefined();
    expect(legacyDetails.health?.worker?.sqlite).toBeUndefined();
    expect(legacyDetails.readiness?.worker?.sqlite).toBeUndefined();

    const apiSqlite = {
      version: "3.53.1",
      sourceId: "2026-04-09 00:00:00 synthetic-api",
      status: "ok",
      allowed: true,
      reason: "minimum_version_met",
    };
    const workerSqlite = {
      version: "3.50.4",
      sourceId: "2025-07-30 19:33:53 synthetic-worker",
      status: "affected",
      allowed: false,
      reason: "affected_version",
    };

    fetchMock.mockImplementation(async (pathname) => {
      if (pathname === "/health?include_freshness=true") {
        return Response.json({
          status: "ok",
          service: "trading_max-api",
          latestRunId: "run-1",
          bootstrapError: null,
          activeJobId: null,
          writeAuthEnabled: false,
          queue,
          worker: { ...baseWorker, sqlite: workerSqlite },
          artifactAgeSeconds: 5,
          sqlite: apiSqlite,
        });
      }
      if (pathname === "/ready") {
        return Response.json({
          status: "ready",
          service: "trading_max-api",
          latestRunId: "run-1",
          bootstrapError: null,
          queue,
          worker: { ...baseWorker, sqlite: workerSqlite },
          sqlite: apiSqlite,
        });
      }
      if (pathname === "/v1/jobs?limit=12") return Response.json({ jobs: [] });
      if (pathname === "/v1/jobs/outcomes?days=7") return Response.json({ totals: { succeeded: 1 }, causes: [] });
      return Response.json({});
    });

    const mixedDetails = await loadHealthDetails();
    expect(mixedDetails.health?.sqlite?.sourceId).toBe(apiSqlite.sourceId);
    expect(mixedDetails.health?.worker?.sqlite?.sourceId).toBe(workerSqlite.sourceId);
    expect(mixedDetails.health?.worker?.sqlite?.version).toBe("3.50.4");
    expect(mixedDetails.readiness?.worker?.sqlite?.sourceId).toBe(workerSqlite.sourceId);
  });

  it("requests dataFreshness explicitly on details while plain health route proxies /health", async () => {
    fetchMock.mockImplementation(async (pathname) => {
      if (pathname === "/health?include_freshness=true") {
        return Response.json({ status: "ok", dataFreshness: { schemaVersion: 1, status: "ok", sources: [] } });
      }
      return Response.json(pathname === "/v1/jobs?limit=12" ? { jobs: [] } : {});
    });
    const details = await loadHealthDetails({ includeOutcomes: false });
    expect(fetchMock).toHaveBeenCalledWith("/health?include_freshness=true", expect.anything());
    expect(details.health?.dataFreshness).toMatchObject({ schemaVersion: 1, status: "ok" });

    fetchMock.mockReset();
    fetchMock.mockResolvedValue(Response.json({ status: "ok", service: "trading_max-api" }));
    const { GET: getPlainHealth } = await import("@/app/api/backend/health/route");
    const response = await getPlainHealth(new Request("http://localhost/api/backend/health"));
    expect(fetchMock).toHaveBeenCalledWith("/health", expect.anything());
    const body = (await response.json()) as Record<string, unknown>;
    expect(body).not.toHaveProperty("dataFreshness");
  });
});
