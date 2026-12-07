import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { createElement as el } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider } from "@/components/locale-provider";
import { dashboardLensLatestKey, dashboardLensSnapshotKey } from "@/lib/dashboard-query";
import { isLocalWorkstationMode } from "@/lib/local-workstation";
import { createQueryClient } from "@/ui/query-client";
import { ApiError } from "./data";
import LocalOnboardingPanel from "./local-onboarding-panel";
import {
  applyLocalWorkspaceConfirmation,
  LOCAL_ONBOARDING_QUERY_KEY,
  type LocalWorkspaceStatus,
} from "./local-onboarding-query";

vi.mock("next/navigation", () => ({ usePathname: () => "/settings" }));

afterEach(() => {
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
