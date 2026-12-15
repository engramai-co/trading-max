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

afterEach(() => {
  locale = "en";
  focusManager.setFocused(undefined);
  environmentManager.setIsServer(() => true);
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

function render(status: ConnectedAIStatus, localWorkspace = true) {
  const client = new QueryClient();
  client.setQueryData(connectedAIKey, status);
  return renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(ConnectedAISettings, { localWorkspace })));
}

describe("Connected AI settings", () => {
  it("withholds agent details, codes and controls on remote, demo and empty workspaces", () => {
    for (const html of [
      render(online, false), render(pending, false), render({ ...pending, state: "unavailable" }),
      render({ ...online, state: "disconnected", error: "not_ready" }),
    ]) {
      expect(html).not.toMatch(/<button|ABCD-EFGH|Muse|connect\.tradingmax/);
    }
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
  it("refuses to request status from a remote browser even in workstation mode", async () => {
    vi.stubGlobal("window", { location: { hostname: "workspace.example" } });
    vi.stubGlobal("fetch", vi.fn());
    await expect(new QueryClient().fetchQuery(connectedAIQueryOptions(0))).rejects.toMatchObject({ status: 403 });
    expect(fetch).not.toHaveBeenCalled();
  });

  it("prevents a late status read from restoring a cancelled code", async () => {
    const delayed = Promise.withResolvers<Response>();
    const client = new QueryClient();
    const disconnected = { state: "disconnected" };
    vi.stubGlobal("window", { location: { hostname: "127.0.0.1" } });
    vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(delayed.promise).mockResolvedValueOnce(Response.json(disconnected)));
    client.setQueryData(connectedAIKey, pending);
    const read = client.fetchQuery({ ...connectedAIQueryOptions(0), staleTime: 0 }).catch(() => undefined);
    await changeConnectedAI(client, "cancel");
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
