import { environmentManager, QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { createElement as el } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider } from "@/components/locale-provider";
import { evaluateLocalWorkstationGate } from "@/e2e/local-workstation-mode";
import { dashboardLensLatestKey, dashboardLensSnapshotKey } from "@/lib/dashboard-query";
import { isLocalWorkstationMode } from "@/lib/local-workstation";
import { createQueryClient } from "@/ui/query-client";
import { ApiError } from "./data";
import LocalOnboardingPanel from "./local-onboarding-panel";
import {
  applyLocalWorkspaceConfirmation,
  LOCAL_ONBOARDING_POLL_INTERVAL_MS,
  LOCAL_ONBOARDING_QUERY_KEY,
  localWorkspaceQueryOptions,
  localWorkspaceRefetchInterval,
  type LocalWorkspaceStatus,
} from "./local-onboarding-query";

vi.mock("next/navigation", () => ({ usePathname: () => "/settings" }));

afterEach(() => {
  environmentManager.setIsServer(() => true);
  vi.useRealTimers();
  vi.unstubAllEnvs();
});

function confirmedStatus(overrides: Partial<LocalWorkspaceStatus> = {}): LocalWorkspaceStatus {
  return {
    name: "Local test workspace",
    path: "/tmp/synthetic-workspace",
    connectedAccounts: ["invest"],
    readiness: {
      status: "ready",
      service: "trading_max-api",
      latestRunId: "run-1",
      bootstrapError: null,
      worker: {
        worker_id: "worker-test",
        status: "idle",
        started_at: null,
        last_seen_at: null,
        current_job_id: null,
        worker_version: "test",
        pid: 1,
        host: "localhost",
        age_seconds: 1,
        healthy: true,
      },
      queue: {
        queued: 0,
        running: 0,
        succeeded: 1,
        failed: 0,
        interrupted: 0,
        last_success_at: null,
      },
    },
    latestFullJob: null,
    activeJobId: null,
    canConfirm: false,
    confirmed: true,
    ...overrides,
  };
}

function renderPanel(setup: (client: QueryClient) => void) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  setup(client);
  return renderToStaticMarkup(
    el(
      QueryClientProvider,
      { client },
      el(LocaleProvider, { children: el(LocalOnboardingPanel, { pending: null }) }),
    ),
  );
}

describe("isLocalWorkstationMode", () => {
  it("enables local onboarding by deployment mode rather than desktop environment variables", () => {
    expect(isLocalWorkstationMode({ NODE_ENV: "test" })).toBe(true);
    expect(isLocalWorkstationMode({ NODE_ENV: "test", TRADING_MAX_DEPLOYMENT_MODE: "local_workstation" })).toBe(true);
    expect(isLocalWorkstationMode({ NODE_ENV: "test", TRADING_MAX_DEPLOYMENT_MODE: "personal_tailnet" })).toBe(false);
    expect(isLocalWorkstationMode({
      NODE_ENV: "test",
      TRADING_MAX_DEPLOYMENT_MODE: "personal_tailnet",
      TRADING_MAX_DESKTOP_WORKSPACE_ID: "legacy-id",
    })).toBe(false);
  });
});

describe("LocalOnboardingPanel", () => {
  it("hides completely when confirmed or when the backend returns 404", async () => {
    const confirmedHtml = renderPanel((client) => {
      client.setQueryData(LOCAL_ONBOARDING_QUERY_KEY, confirmedStatus({ confirmed: true }));
    });
    expect(confirmedHtml).toBe("");

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, retryOnMount: false, staleTime: Infinity } },
    });
    await client.fetchQuery({
      queryKey: LOCAL_ONBOARDING_QUERY_KEY,
      queryFn: () => Promise.reject(new ApiError("Not Found", 404)),
      retry: false,
    }).catch(() => undefined);
    const unavailableHtml = renderToStaticMarkup(
      el(
        QueryClientProvider,
        { client },
        el(LocaleProvider, { children: el(LocalOnboardingPanel, { pending: null }) }),
      ),
    );
    expect(unavailableHtml).toBe("");
  });

  it("hides completely when the backend returns an incomplete payload", () => {
    const malformedHtml = renderPanel((client) => {
      client.setQueryData(LOCAL_ONBOARDING_QUERY_KEY, { name: "Broken payload" });
    });
    expect(malformedHtml).toBe("");
  });

  it("renders unconfirmed status without /health links or legacy App copy", () => {
    const job: NonNullable<LocalWorkspaceStatus["latestFullJob"]> = {
      jobId: "synthetic-job",
      createdAt: "2026-11-26T00:00:00Z",
      schemaVersion: 2,
      scope: "all",
      skipSync: false,
      trigger: "on_demand",
      status: "running",
      stages: [{ name: "account", label: "Account", status: "running" }],
    };
    const html = renderPanel((client) => {
      client.setQueryData(
        LOCAL_ONBOARDING_QUERY_KEY,
        confirmedStatus({
          confirmed: false,
          canConfirm: false,
          activeJobId: "synthetic-job",
          latestFullJob: job,
        }),
      );
    });
    expect(html).toContain('id="local-onboarding"');
    expect(html).not.toContain('href="/health"');
    expect(html).not.toContain("查看同步详情");
    expect(html).not.toContain("保持 App 打开");
    expect(html).not.toContain("App 打开期间");
    expect(html).not.toContain("退出 App");
    expect(html).toContain("本地服务");
  });

  it("shows confirmation for a refreshed legacy install and hides after confirmation", async () => {
    const client = createQueryClient();
    client.setQueryData(
      LOCAL_ONBOARDING_QUERY_KEY,
      confirmedStatus({
        connectedAccounts: ["invest", "isa"],
        canConfirm: true,
        confirmed: false,
      }),
    );
    const beforeConfirmHtml = renderToStaticMarkup(
      el(
        QueryClientProvider,
        { client },
        el(LocaleProvider, { children: el(LocalOnboardingPanel, { pending: null }) }),
      ),
    );
    expect(beforeConfirmHtml).toContain('id="local-onboarding"');

    await applyLocalWorkspaceConfirmation(
      client,
      confirmedStatus({
        connectedAccounts: ["invest", "isa"],
        canConfirm: true,
        confirmed: true,
      }),
    );
    const afterConfirmHtml = renderToStaticMarkup(
      el(
        QueryClientProvider,
        { client },
        el(LocaleProvider, { children: el(LocalOnboardingPanel, { pending: null }) }),
      ),
    );
    expect(afterConfirmHtml).toBe("");
    client.clear();
  });
});

describe("localWorkspaceQueryOptions polling", () => {
  it("stops polling on 404, malformed 200 payloads, and confirmed status", async () => {
    environmentManager.setIsServer(() => false);
    vi.useFakeTimers();

    for (const scenario of ["not-found", "malformed", "confirmed"] as const) {
      const client = createQueryClient();
      const fetcher = vi.fn<() => Promise<LocalWorkspaceStatus>>().mockImplementation(async () => {
        if (scenario === "not-found") throw new ApiError("Not Found", 404);
        if (scenario === "malformed") return { name: "Missing fields" } as unknown as LocalWorkspaceStatus;
        return confirmedStatus({ confirmed: true });
      });
      const observer = new QueryObserver(client, localWorkspaceQueryOptions(fetcher));
      const unsubscribe = observer.subscribe(() => {});
      try {
        await vi.advanceTimersByTimeAsync(0);
        expect(fetcher).toHaveBeenCalledTimes(1);
        await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS * 5);
        expect(fetcher).toHaveBeenCalledTimes(1);
      } finally {
        unsubscribe();
        client.clear();
      }
    }
  });

  it("keeps polling on transient 503 failures and recovers once available again", async () => {
    environmentManager.setIsServer(() => false);
    vi.useFakeTimers();
    const client = createQueryClient();
    const unconfirmed = confirmedStatus({ confirmed: false, canConfirm: false });
    const fetcher = vi
      .fn<() => Promise<LocalWorkspaceStatus>>()
      .mockResolvedValueOnce(unconfirmed)
      .mockRejectedValueOnce(new ApiError("Service Unavailable", 503))
      .mockRejectedValueOnce(new ApiError("Service Unavailable", 503))
      .mockResolvedValueOnce(unconfirmed)
      .mockResolvedValueOnce(confirmedStatus({ confirmed: true }));
    const observer = new QueryObserver(client, localWorkspaceQueryOptions(fetcher));
    const unsubscribe = observer.subscribe(() => {});
    try {
      await vi.advanceTimersByTimeAsync(0);
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(observer.getCurrentResult().data?.confirmed).toBe(false);

      await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS + 2_500);
      expect(observer.getCurrentResult().isError).toBe(true);
      expect(fetcher).toHaveBeenCalledTimes(3);

      await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS);
      expect(observer.getCurrentResult().isError).toBe(false);
      expect(observer.getCurrentResult().data?.confirmed).toBe(false);
      expect(fetcher).toHaveBeenCalledTimes(4);

      await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS);
      expect(observer.getCurrentResult().data?.confirmed).toBe(true);
      expect(fetcher).toHaveBeenCalledTimes(5);

      await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS * 4);
      expect(fetcher).toHaveBeenCalledTimes(5);
    } finally {
      unsubscribe();
      client.clear();
    }
  });

  it("recovers from an initial transient 503 failure on subsequent polls", async () => {
    environmentManager.setIsServer(() => false);
    vi.useFakeTimers();
    const client = createQueryClient();
    const fetcher = vi
      .fn<() => Promise<LocalWorkspaceStatus>>()
      .mockRejectedValueOnce(new ApiError("Service Unavailable", 503))
      .mockRejectedValueOnce(new ApiError("Service Unavailable", 503))
      .mockResolvedValueOnce(confirmedStatus({ confirmed: false, canConfirm: false }));
    const observer = new QueryObserver(client, localWorkspaceQueryOptions(fetcher));
    const unsubscribe = observer.subscribe(() => {});
    try {
      await vi.advanceTimersByTimeAsync(2_500);
      expect(observer.getCurrentResult().isError).toBe(true);
      expect(fetcher).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS);
      expect(observer.getCurrentResult().isError).toBe(false);
      expect(observer.getCurrentResult().data?.confirmed).toBe(false);
      expect(fetcher).toHaveBeenCalledTimes(3);
    } finally {
      unsubscribe();
      client.clear();
    }
  });

  it("stops polling immediately if an active unconfirmed workspace later returns 404", async () => {
    environmentManager.setIsServer(() => false);
    vi.useFakeTimers();
    const client = createQueryClient();
    const fetcher = vi
      .fn<() => Promise<LocalWorkspaceStatus>>()
      .mockResolvedValueOnce(confirmedStatus({ confirmed: false, canConfirm: false }))
      .mockRejectedValueOnce(new ApiError("Not Found", 404));
    const observer = new QueryObserver(client, localWorkspaceQueryOptions(fetcher));
    const unsubscribe = observer.subscribe(() => {});
    try {
      await vi.advanceTimersByTimeAsync(0);
      expect(fetcher).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS);
      expect(fetcher).toHaveBeenCalledTimes(2);
      expect(observer.getCurrentResult().isError).toBe(true);

      await vi.advanceTimersByTimeAsync(LOCAL_ONBOARDING_POLL_INTERVAL_MS * 5);
      expect(fetcher).toHaveBeenCalledTimes(2);
    } finally {
      unsubscribe();
      client.clear();
    }
  });

  it("derives polling intervals from the same availability rules", () => {
    expect(localWorkspaceRefetchInterval({ status: "pending", data: undefined, error: null })).toBe(false);
    expect(localWorkspaceRefetchInterval({ status: "error", data: undefined, error: new ApiError("Not Found", 404) })).toBe(false);
    expect(localWorkspaceRefetchInterval({ status: "error", data: confirmedStatus({ confirmed: false }), error: new ApiError("Not Found", 404) })).toBe(false);
    expect(localWorkspaceRefetchInterval({ status: "success", data: {}, error: null })).toBe(false);
    expect(localWorkspaceRefetchInterval({ status: "success", data: confirmedStatus({ confirmed: true }), error: null })).toBe(false);
    expect(localWorkspaceRefetchInterval({ status: "success", data: confirmedStatus({ confirmed: false }), error: null })).toBe(LOCAL_ONBOARDING_POLL_INTERVAL_MS);
    expect(localWorkspaceRefetchInterval({ status: "error", data: undefined, error: new ApiError("Service Unavailable", 503) })).toBe(LOCAL_ONBOARDING_POLL_INTERVAL_MS);
    expect(localWorkspaceRefetchInterval({ status: "error", data: confirmedStatus({ confirmed: false }), error: new ApiError("Service Unavailable", 503) })).toBe(LOCAL_ONBOARDING_POLL_INTERVAL_MS);
  });
});

describe("evaluateLocalWorkstationGate", () => {
  it("skips only when preview URL is absent or backend confirms personal_tailnet", async () => {
    const skips: Array<{ condition: boolean; reason: string }> = [];
    const recordSkip = (condition: boolean, reason: string) => {
      skips.push({ condition, reason });
    };
    const get = vi.fn();

    await evaluateLocalWorkstationGate({ get }, recordSkip, { NODE_ENV: "test" });
    expect(get).not.toHaveBeenCalled();
    expect(skips).toHaveLength(1);

    skips.length = 0;
    get.mockResolvedValueOnce({
      status: () => 200,
      json: async () => ({ deploymentMode: "personal_tailnet" }),
    });
    await evaluateLocalWorkstationGate({ get }, recordSkip, {
      NODE_ENV: "test",
      PLAYWRIGHT_BASE_URL: "http://127.0.0.1:3415",
    });
    expect(skips).toEqual([
      { condition: true, reason: "Local first-sync onboarding is disabled in personal_tailnet mode." },
    ]);

    skips.length = 0;
    get.mockResolvedValueOnce({
      status: () => 200,
      json: async () => ({ deploymentMode: "local_workstation" }),
    });
    await evaluateLocalWorkstationGate({ get }, recordSkip, {
      NODE_ENV: "test",
      PLAYWRIGHT_BASE_URL: "http://127.0.0.1:3415",
    });
    expect(skips).toEqual([]);
  });

  it("fails instead of skipping on non-200 status, invalid JSON, or missing deploymentMode", async () => {
    const skip = vi.fn();
    const env: NodeJS.ProcessEnv = { NODE_ENV: "test", PLAYWRIGHT_BASE_URL: "http://127.0.0.1:3415" };

    for (const response of [
      { status: () => 500, json: async () => ({ detail: "error" }) },
      { status: () => 503, json: async () => ({ detail: "unavailable" }) },
      { status: () => 200, json: async () => ({}) },
      { status: () => 200, json: async () => ({ deploymentMode: "unknown" }) },
      { status: () => 200, json: async () => { throw new SyntaxError("Unexpected end of JSON"); } },
    ]) {
      await expect(
        evaluateLocalWorkstationGate({ get: async () => response }, skip, env),
      ).rejects.toThrow();
    }
    expect(skip).not.toHaveBeenCalled();
  });
});

describe("applyLocalWorkspaceConfirmation", () => {
  it("refreshes only the exact live overview summary key while keeping historical snapshots and other lenses", async () => {
    const client = createQueryClient();
    const overviewKey = dashboardLensLatestKey("overview", undefined, { detail: "summary" });
    const snapshotKey = dashboardLensSnapshotKey("run-0", "overview", undefined, { detail: "summary" });
    const analyticsKey = dashboardLensLatestKey("analytics");
    const bareOverviewKey = dashboardLensLatestKey("overview");

    client.setQueryData(snapshotKey, { runId: "run-0", totalValueGbp: 500 });
    client.setQueryData(analyticsKey, { runId: "run-0", analytics: true });
    client.setQueryData(bareOverviewKey, { runId: "run-0", totalValueGbp: 400 });

    const readOverview = vi
      .fn<() => Promise<{ runId: string; totalValueGbp: number }>>()
      .mockRejectedValueOnce(new Error("Workspace not confirmed"))
      .mockResolvedValueOnce({ runId: "run-1", totalValueGbp: 1200 });

    const observer = new QueryObserver(client, {
      queryKey: overviewKey,
      queryFn: readOverview,
      retry: false,
      staleTime: 30_000,
    });
    const unsubscribe = observer.subscribe(() => {});

    try {
      await vi.waitFor(() => expect(observer.getCurrentResult().isError).toBe(true));
      expect(readOverview).toHaveBeenCalledTimes(1);

      const confirmed = confirmedStatus();
      const resetPromise = applyLocalWorkspaceConfirmation(client, confirmed);
      expect(client.getQueryState(overviewKey)?.status).toBe("pending");
      await resetPromise;

      expect(client.getQueryData(LOCAL_ONBOARDING_QUERY_KEY)).toEqual(confirmed);
      expect(readOverview).toHaveBeenCalledTimes(2);
      expect(client.getQueryData(overviewKey)).toEqual({ runId: "run-1", totalValueGbp: 1200 });
      expect(client.getQueryData(snapshotKey)).toEqual({ runId: "run-0", totalValueGbp: 500 });
      expect(client.getQueryData(analyticsKey)).toEqual({ runId: "run-0", analytics: true });
      expect(client.getQueryData(bareOverviewKey)).toEqual({ runId: "run-0", totalValueGbp: 400 });
    } finally {
      unsubscribe();
      client.clear();
    }
  });

  it("clears an inactive overview summary error without erasing cached historical snapshots", async () => {
    const client = createQueryClient();
    const overviewKey = dashboardLensLatestKey("overview", undefined, { detail: "summary" });
    const snapshotKey = dashboardLensSnapshotKey("run-0", "overview", undefined, { detail: "summary" });

    client.setQueryData(snapshotKey, { runId: "run-0", totalValueGbp: 500 });
    await expect(
      client.fetchQuery({
        queryKey: overviewKey,
        queryFn: async () => {
          throw new Error("Workspace not confirmed");
        },
        retry: false,
      }),
    ).rejects.toThrow("Workspace not confirmed");

    await applyLocalWorkspaceConfirmation(client, confirmedStatus());

    expect(client.getQueryState(overviewKey)?.status).toBe("pending");
    expect(client.getQueryState(overviewKey)?.error).toBeNull();
    expect(client.getQueryData(snapshotKey)).toEqual({ runId: "run-0", totalValueGbp: 500 });
    client.clear();
  });
});
