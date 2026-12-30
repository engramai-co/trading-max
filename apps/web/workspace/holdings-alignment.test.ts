import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement as el } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";

import { LocaleProvider } from "@/components/locale-provider";
import type { Holding } from "@/lib/types";
import { ApiError } from "./data";
import { HoldingsWorkspace } from "./holdings";

const { route, query, compact } = vi.hoisted(() => ({
  route: vi.fn(), query: vi.fn(), compact: vi.fn(),
}));
vi.mock("@/lib/dashboard-lenses", () => ({ useDashboardLens: query }));
vi.mock("./route-state", () => ({ useRouteState: route }));
vi.mock("next/navigation", () => ({ usePathname: () => "/" }));
vi.mock("./holdings-layout", () => ({ useCompactRecords: compact }));

function render(search: string, result: object, mobile = false) {
  route.mockReturnValue({ params: new URLSearchParams(search), update: vi.fn() });
  query.mockReturnValue(result);
  compact.mockReturnValue(mobile);
  return renderToStaticMarkup(el(QueryClientProvider, { client: new QueryClient() },
    el(LocaleProvider, { children: el(HoldingsWorkspace) })));
}

it.each([false, true])("keeps the picker and distinguishes missing from empty accounts (cited=%s)", (cited) => {
  const search = cited ? "account=B&evidence=holdings&snapshotId=older" : "account=B";
  const unavailable = render(search, cited
    ? { isError: true, error: new ApiError("Unavailable", 404, [], "account_unavailable") }
    : { data: { accounts: [{ code: "A" }] } });
  expect(unavailable).toContain("选择账户");
  expect(unavailable).toContain("这份快照还没有该账户的数据");
  expect(unavailable).not.toMatch(/£0\.00|盈利持仓|这个账户还没有持仓/);
  const empty = render(search, { data: cited
    ? { totalInvestedGbp: 0, totalUnrealizedPnlGbp: 0 }
    : { accounts: [{ code: "B", investedGbp: 0, unrealizedPnlGbp: 0 }] } });
  expect(empty).toContain("£0.00");
  expect(empty).toContain("这个账户还没有持仓");
});

it.each(["", "evidence=holdings&snapshotId=older"])("does not sum unmatched account observations (%s)", (search) => {
  const holdings = [
    { account: "A", name: "Alpha", ticker: "AAA", currentValueGbp: 125, pnlGbp: 25 },
    { account: "B", name: "Beta", ticker: "BBB", currentValueGbp: 105, pnlGbp: 5 },
  ];
  const html = render(search, { data: { holdings } });
  expect(html).toContain("AAA");
  expect(html).toContain("BBB");
  expect(html).not.toMatch(/£230\.00|£30\.00/);
});

it.each([false, true])("omits unavailable weight bars and sorting (compact=%s)", (mobile) => {
  const holding: Holding = {
    account: "A", ticker: "SYN", name: "Synthetic", quantity: 1, currentPrice: 125,
    priceCurrency: "GBP", currentValueGbp: 125, costGbp: 100, pnlGbp: 25, pnlPct: 0.25,
    isFund: false, dilutedCostCurrency: "GBP", dilutedCostGbp: null, dilutedCostPerShareGbp: null,
    dilutedCostPerShareNative: null, snapshotFxRateNativePerGbp: null, fxImpactGbp: null,
  };
  const html = render("positionSort=allocation", { data: { holdings: [holding], totalInvestedGbp: 200 } }, mobile);
  expect(html).toContain("£200.00");
  expect(html).toContain("£125.00");
  expect(html).not.toMatch(/mx-mini-bar|权重从大到小|>占比</);
});
