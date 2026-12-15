import { environmentManager, focusManager, QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CopyButton } from "@/components/ui/copy-button";
import { approvalUrl, connectionControls, type ConnectedAIStatus } from "@/lib/connected-ai";
import {
  changeConnectedAI, connectedAIKey, connectedAIQueryOptions, finishApprovalWindow, openApprovalWindow,
} from "./connected-ai-query";
import { ConnectedAISettings } from "./settings-connected-ai";

let locale = "en";
vi.mock("@/components/locale-provider", async (original) => ({
  ...await original<typeof import("@/components/locale-provider")>(),
  useLocale: () => ({ locale, timeZone: "Europe/London" }),
}));
vi.mock("@/components/ui/copy-button", { spy: true });

const pending: ConnectedAIStatus = {
  state: "awaiting_approval", since: "2026-12-15T09:00:00Z",
  userCode: "ABCD-EFGH", verificationUrl: "https://example.org/untrusted", error: null, agents: null,
};
const online: ConnectedAIStatus = {
  state: "connected", since: pending.since, agents: [{ name: "Muse", disclosure: "ratios" }],
};
const confirmationId = "a".repeat(64);
const managed: ConnectedAIStatus = { state: "disconnected", confirmationId };

afterEach(() => {
  locale = "en";
  focusManager.setFocused(undefined);
  environmentManager.setIsServer(() => true);
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function renderSettings(client: QueryClient, localWorkspace: boolean) {
  return renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(ConnectedAISettings, { localWorkspace })));
}

function render(status: ConnectedAIStatus, localWorkspace = true) {
  const client = new QueryClient();
  client.setQueryData(connectedAIKey, status);
  return renderSettings(client, localWorkspace);
}

describe("Connected AI settings", () => {
  it("withholds agent details, codes and controls on demo and empty workspaces", () => {
    for (const html of [
      render({ ...pending, state: "unavailable" }),
      render({ ...online, state: "disconnected", error: "not_ready" }),
    ]) {
      expect(html).not.toMatch(/<button|ABCD-EFGH|Muse|connect\.tradingmax/);
    }
  });

  it.each(["en", "zh"])("requires an unchecked balance confirmation only for managed enrolment in %s", (language) => {
    locale = language;
    const html = render(managed, false);
    expect(html).toContain('href="/"');
    expect(html).toContain(language === "en" ? "balances in Overview match Trading 212" : "组合总览」中的账户余额");
    expect(html).toContain('role="checkbox"');
    expect(html).toContain('aria-checked="false"');
    expect(html).toMatch(/<button(?=[^>]*data-slot="button")[^>]* disabled=""/);
    expect(html).not.toContain(confirmationId);
    expect(render({ state: "disconnected" })).not.toMatch(/role="checkbox"|disabled=""/);
    expect(render(online, false)).toContain("Muse");
  });

  it.each(["en", "zh"])("directs managed users to sync and check totals without local onboarding in %s", (language) => {
    locale = language;
    const status = { state: "unavailable", error: "not_ready" } as const;
    const html = render(status, false);
    expect(html).toContain('href="/settings?tab=accounts#data-updates"');
    expect(html).toContain(language === "en" ? "Accounts &amp; history" : "账户与流水");
    expect(html).toContain(language === "en" ? "Start update" : "开始更新");
    expect(html).toContain(language === "en" ? "totals in Overview" : "组合总览」中的总额");
    expect(html).not.toMatch(/<button|onboarding|\/health/);
    expect(render(status)).toContain("tab=accounts");
  });

  it("distinguishes cancellation, pause, resume and disconnect recovery", () => {
    expect(connectionControls(pending)).toEqual(["cancel"]);
    expect(connectionControls(online)).toEqual(["pause", "disconnect"]);
    expect(connectionControls({ state: "paused" })).toEqual(["resume", "disconnect"]);
    expect(connectionControls({ state: "paused", error: "not_ready" })).not.toContain("resume");
    expect(connectionControls({ state: "error", error: "revocation_pending" })).toEqual(["disconnect"]);
    expect(connectionControls({ state: "error", error: "credential_store_unavailable" })).toContain("disconnect");
    expect(connectionControls({ state: "outdated" })).not.toContain("connect");
    expect(render({ ...pending, state: "error", error: "expired" })).not.toContain("ABCD-EFGH");
    expect(render({ ...pending, state: "error", error: "synthetic-private" })).not.toContain("synthetic-private");
  });

  it.each(["en", "zh"])("shows the limits and copies only public connection details in %s", (language) => {
    locale = language;
    const html = render({ ...online, userCode: pending.userCode });
    expect(html).toContain(language === "en" ? "tickers, weights, returns" : "证券代码、占比、收益率");
    expect(html).toContain(language === "en" ? "trade and event dates" : "交易与事件日期");
    expect(html).toContain(language === "en" ? "Amounts, share quantities and account IDs stay private" : "金额、持仓数量和账户编号不共享");
    expect(html).toContain(language === "en" ? "Agents cannot trade" : "智能体无法下单");
    expect(html).toContain(language === "en" ? "Online" : "在线");
    expect(html).toContain("Muse");
    expect(html).toContain('href="https://connect.tradingmax.engramai.co/"');
    expect(html).not.toContain("ABCD-EFGH");
    const [url, prompt] = vi.mocked(CopyButton).mock.calls.map(([props]) => props.value);
    expect(url).toBe("https://connect.tradingmax.engramai.co/mcp");
    expect(prompt).toContain(url);
    expect(prompt).toContain("Streamable HTTP + OAuth");
    expect(prompt).toContain(language === "en" ? "portfolio.read only" : "仅申请 portfolio.read");
    expect(prompt).toMatch(language === "en" ? /\?.*as-of.*links/ : /？.*截至.*链接/);
    expect(prompt).not.toContain("ABCD-EFGH");
  });

  it("keeps a trusted fallback link when the popup is blocked", () => {
    vi.stubGlobal("window", { open: () => null });
    expect(openApprovalWindow("Opening")).toBeNull();
    const html = render(pending);
    expect(html).toContain("ABCD-EFGH");
    expect(html).toContain('href="https://connect.tradingmax.engramai.co/device?code=ABCD-EFGH"');
    expect(html).toContain('rel="noopener noreferrer"');
    expect(html).not.toContain("example.org");
  });

  it("severs the opener before navigating and never follows a supplied verification URL", () => {
    const tab = {
      document: { body: {} }, opener: {}, close: vi.fn(),
      location: { href: "about:blank", replace: vi.fn() },
    };
    vi.stubGlobal("window", { open: vi.fn(() => tab) });
    const popup = openApprovalWindow("Opening");
    expect(tab.opener).toBeNull();
    finishApprovalWindow(popup, { ...pending, userCode: "A&B#C" });
    expect(tab.location.replace).toHaveBeenCalledWith("https://connect.tradingmax.engramai.co/device?code=A%26B%23C");
    expect(approvalUrl({ ...pending, state: "disconnected" })).toBeNull();
    finishApprovalWindow(openApprovalWindow("Opening"), { state: "error", error: "denied" });
    expect(tab.close).toHaveBeenCalledOnce();
    expect(tab.location.replace).toHaveBeenCalledOnce();
  });
});

describe("Connected AI status", () => {
  it.each([true, false])("hides cached data and refuses remote requests with localWorkspace=%s", async (localWorkspace) => {
    vi.stubGlobal("window", { location: { hostname: "workspace.example" } });
    vi.stubGlobal("fetch", vi.fn());
    const client = new QueryClient();
    for (const status of [pending, online]) {
      client.setQueryData(connectedAIKey, status);
      await expect(client.fetchQuery({ ...connectedAIQueryOptions(0), staleTime: 0 })).rejects.toMatchObject({ status: 403 });
      const html = renderSettings(client, localWorkspace);
      expect(html).toContain("localhost");
      expect(html).not.toMatch(/<button|ABCD-EFGH|Muse|connect\.tradingmax/);
    }
    expect(fetch).not.toHaveBeenCalled();
  });

  it("rejects stale balance checks and sends the current confirmation only on connect", async () => {
    const client = new QueryClient();
    client.setQueryData(connectedAIKey, managed);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json(pending)).mockResolvedValueOnce(Response.json(managed)));
    await expect(changeConnectedAI(client, { action: "connect", confirmationId: "b".repeat(64) })).rejects.toThrow();
    expect(fetch).not.toHaveBeenCalled();
    await changeConnectedAI(client, { action: "connect", confirmationId });
    expect(fetch).toHaveBeenLastCalledWith("/api/backend/settings/connected-ai",
      expect.objectContaining({ method: "POST", body: JSON.stringify({ action: "connect", confirmationId }) }));
    await changeConnectedAI(client, { action: "cancel", confirmationId });
    expect(fetch).toHaveBeenLastCalledWith("/api/backend/settings/connected-ai",
      expect.objectContaining({ method: "POST", body: '{"action":"cancel"}' }));
  });

  it("prevents a late status read from restoring a cancelled code", async () => {
    const delayed = Promise.withResolvers<Response>();
    const client = new QueryClient();
    const disconnected = { state: "disconnected" };
    vi.stubGlobal("window", { location: { hostname: "127.0.0.1" } });
    vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(delayed.promise).mockResolvedValueOnce(Response.json(disconnected)));
    client.setQueryData(connectedAIKey, pending);
    const read = client.fetchQuery({ ...connectedAIQueryOptions(0), staleTime: 0 }).catch(() => undefined);
    await changeConnectedAI(client, { action: "cancel" });
    expect(fetch).toHaveBeenLastCalledWith("/api/backend/settings/connected-ai",
      expect.objectContaining({ method: "POST", body: '{"action":"cancel"}' }));
    delayed.resolve(Response.json(pending));
    await read;
    expect(client.getQueryData(connectedAIKey)).toEqual(disconnected);
  });

  it("detects approval, refreshes agents only while visible and stops on pause", async () => {
    vi.useFakeTimers();
    environmentManager.setIsServer(() => false);
    const client = new QueryClient();
    const fetcher = vi.fn<() => Promise<ConnectedAIStatus>>()
      .mockResolvedValueOnce(pending).mockResolvedValueOnce({ state: "connecting" })
      .mockResolvedValueOnce({ ...online, agents: [] }).mockResolvedValueOnce(online)
      .mockResolvedValueOnce({ state: "reconnecting" }).mockResolvedValue({ state: "paused" });
    const observer = new QueryObserver(client, { ...connectedAIQueryOptions(0), queryFn: fetcher });
    const unsubscribe = observer.subscribe(() => {});
    await vi.advanceTimersByTimeAsync(6000);
    expect(observer.getCurrentResult().data?.state).toBe("connected");
    focusManager.setFocused(false);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetcher).toHaveBeenCalledTimes(3);
    focusManager.setFocused(true);
    await vi.advanceTimersByTimeAsync(15_000);
    expect(observer.getCurrentResult().data?.agents).toEqual(online.agents);
    await vi.advanceTimersByTimeAsync(15_000);
    expect(observer.getCurrentResult().data?.state).toBe("reconnecting");
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetcher).toHaveBeenCalledTimes(6);
    unsubscribe();
    client.clear();
  });

  it("bounds automatic checks even if approval never completes", async () => {
    vi.useFakeTimers();
    environmentManager.setIsServer(() => false);
    const client = new QueryClient();
    const fetcher = vi.fn(async () => pending);
    const observer = new QueryObserver(client, { ...connectedAIQueryOptions(0), queryFn: fetcher });
    const unsubscribe = observer.subscribe(() => {});
    await vi.advanceTimersByTimeAsync(30 * 60_000);
    expect(fetcher).toHaveBeenCalledTimes(300);
    unsubscribe();
    client.clear();
  });
});
