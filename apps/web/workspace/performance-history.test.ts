import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement as el, useState } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";
import { LocaleProvider } from "@/components/locale-provider";
import { dashboardLensLatestKey, portfolioHistoryKey } from "@/lib/dashboard-query";
import { prepareHistory } from "@/lib/portfolio/prepared";
import { PerformanceContent, restorePeriodFocus } from "./performance";

const selection = { scope: "total", range: "1Y" } as const;
const current = "range=" + selection.range;
const citation = current + "&snapshotId=old&evidence=period_performance&moneyFrom=2025-08-04&moneyTo=2026-08-04&field=/data/period_pnl_gbp";
const currentKey = portfolioHistoryKey({ ...selection, runId: "current" }, []);
let routes: string[];

vi.mock("./route-state", () => ({
  useRouteState() {
    const [step, setStep] = useState(0);
    if (step + 1 < routes.length) setStep(step + 1);
    return { params: new URLSearchParams(routes[step]), update: vi.fn() };
  },
}));
vi.mock("@/ui/charts/use-echarts", () => ({ useChartRuntime: () => ({ status: "ready" }) }));
vi.mock("./assistant/context", () => ({
  useAssistantPageContext: vi.fn(),
  useAssistant: () => ({ ready: false }),
}));
vi.mock("./assistant/inspection-entry", () => ({ PageInspection: () => null }));
vi.mock("./timeline-chart", () => ({
  TimelineChart: ({ recordSource }: { recordSource: { runId: string } }) => "chart-" + recordSource.runId,
}));

function history(runId: string, pnl: number) {
  return prepareHistory({
    runId, dataRevision: runId, brokerAsOf: "2026-08-04T17:00:00Z",
    nav: [100, 100 + pnl].map((total, i) => ({
      date: i ? "2026-08-04" : "2025-08-04", total, totalNetContributionsGbp: 100,
      household: null, cfd: null, cfdProxyDrawdown: null, invest: total, isa: null,
      totalDrawdown: null, investDrawdown: null, isaDrawdown: null,
      totalTwr: null, investTwr: null, isaTwr: null,
      flowStatus: "daily_official", intraday: false, valuationSource: "broker",
    })),
  }, selection).chart;
}

function render(client: QueryClient, ...steps: string[]) {
  routes = steps;
  return renderToStaticMarkup(el(QueryClientProvider, { client },
    el(LocaleProvider, { children: el(PerformanceContent) })));
}

it("drops cited P&L and offers retry when current history fails after leaving the citation", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { refetchOnMount: false, retryOnMount: false } } });
  client.setQueryData(dashboardLensLatestKey("analytics", undefined, { ...selection, detail: "summary" }), { runId: "current" });
  client.setQueryData([...portfolioHistoryKey({ ...selection, runId: "old" }, []), "retained"], history("old", 45));
  const cited = render(client, citation);
  expect(cited).toContain("+£45");
  expect(cited).toContain("返回当前记录");
  expect(cited).toContain("chart-old");

  const loading = render(client, citation, current);
  expect(loading).not.toContain("+£45");
  expect(loading).toContain("mx-plot-placeholder");

  const request = vi.fn().mockRejectedValue(new Error("unavailable"));
  await client.prefetchQuery({ queryKey: currentKey, queryFn: request, retry: 1, retryDelay: 0 });
  expect(request).toHaveBeenCalledTimes(2);
  const failed = render(client, citation, current);
  expect(failed).not.toContain("+£45");
  expect(failed).not.toContain("chart-old");
  expect(failed).toContain("重试：盈亏记录暂不可用");

  client.setQueryData(currentKey, history("current", -13));
  const recovered = render(client, citation, current);
  expect(recovered).toContain("−£13");
  expect(recovered).toContain("chart-current");
  expect(recovered).not.toContain("返回当前记录");
  const switching = render(client, current, "range=1M");
  expect(switching).toContain("−£13");
  expect(switching).toContain("mx-prior-range");
});

it("restores the period cell without starting a competing focus scroll", () => {
  const cell = { isConnected: true, focus: vi.fn(), scrollIntoView: vi.fn() };
  const toolbar = { focus: vi.fn() };
  restorePeriodFocus(cell, toolbar);
  expect(cell.focus).toHaveBeenCalledWith({ preventScroll: true });
  expect(cell.scrollIntoView).toHaveBeenCalledWith({ behavior: "instant", block: "center", inline: "nearest" });
  expect(toolbar.focus).not.toHaveBeenCalled();
});

it("keeps focus in the toolbar when the original period is gone", () => {
  const cell = { isConnected: false, focus: vi.fn(), scrollIntoView: vi.fn() };
  const toolbar = { focus: vi.fn() };
  restorePeriodFocus(cell, toolbar);
  expect(toolbar.focus).toHaveBeenCalledWith({ preventScroll: true });
  expect(cell.focus).not.toHaveBeenCalled();
  expect(cell.scrollIntoView).not.toHaveBeenCalled();
});
