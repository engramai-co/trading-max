import { expect, it } from "vitest";

import type { Holding } from "@/lib/types";
import { holdingSignals } from "./attention";
import { holdingsLedger, overviewLedgerRows } from "./overview-holdings-data";
import { resolveResearchIdentity } from "./research-identity";

const london: Holding = {
  account: "A", ticker: "SYNA", name: "Synthetic London", listingMarket: "LSE", researchTicker: "SYNA.L",
  currentValueGbp: 290, quantity: 100, currentPrice: 290, priceCurrency: "GBX", allocationPct: 0.58,
  dayChangeGbp: -10, dayChangePct: -10 / 300, dayChangeDate: "2026-11-11",
  isFund: false, costGbp: 290, pnlGbp: 0, pnlPct: 0, dilutedCostGbp: null, dilutedCostPerShareGbp: null,
  dilutedCostPerShareNative: null, dilutedCostCurrency: "GBX", snapshotFxRateNativePerGbp: null, fxImpactGbp: null,
};
const us: Holding = {
  ...london, name: "Synthetic US", listingMarket: "US", researchTicker: "SYNA",
  currentValueGbp: 42, quantity: 10, currentPrice: 5, priceCurrency: "USD", allocationPct: 0.084,
  costGbp: 42, dayChangeGbp: 2, dayChangePct: 2 / 40, dayChangeDate: "2026-11-10",
};
const isa: Holding = {
  ...london, account: "B", quantity: 10, currentValueGbp: 29, costGbp: 29, allocationPct: 0.058,
  dayChangeGbp: -1, dayChangePct: -1 / 30,
};

it("combines only the London accounts and keeps both listings' quotes, weights, moves and research links", () => {
  const holdings = [london, us, isa];
  const { rows, total } = holdingsLedger({ holdings, signals: [] });
  expect(total).toBe(361);
  expect(overviewLedgerRows(holdings)).toEqual({ stocks: 2, funds: 0, dateTagged: 1 });
  expect(rows).toMatchObject([
    { name: london.name, value: 319, weight: 319 / 361, quotePrice: 290, quoteCurrency: "GBX", day: -11 / 330, dayDate: null },
    { name: us.name, value: 42, weight: 42 / 361, quotePrice: 5, quoteCurrency: "USD", day: 0.05, dayDate: "2026-11-10" },
  ]);
  const instruments = [{ ticker: "SYNA" }, { ticker: "SYNA.L" }];
  const targets = rows.map(({ href }) => new URL(href, "https://example.org").searchParams.get("ticker")!);
  expect(targets.map((target) => resolveResearchIdentity(instruments, target).selected)).toEqual([instruments[1], instruments[0]]);
});

it("keeps alerts and closure status on their own listing even when both readings are flagged", () => {
  const holdings = [us, { ...london, dayChangeClosedOn: "2026-11-11" }];
  const technical = [{ ticker: "SYNA", score: 8 }, { ticker: "SYNA.L", score: 68 }] as never;
  const valuations = [{ ticker: "SYNA.L", ev5Upside: -0.3 }] as never;
  const signals = holdingSignals({ holdings, technical, valuations });
  expect(holdingsLedger({ holdings, technical, valuations, signals }).rows).toMatchObject([
    { dayClosed: true, score: 68, facts: [{ kind: "upside" }], href: "/research?ticker=SYNA.L&view=valuation" },
    { dayClosed: false, score: 8, facts: [{ kind: "score" }], href: "/research?ticker=SYNA&view=technical&technicalView=data" },
  ]);
});

it("keeps unresolved listings separate without borrowing a bare-symbol valuation", () => {
  const holdings = [us, { ...london, researchTicker: null }, { ...isa, researchTicker: null }];
  const valuations = [{ ticker: "SYNA", ev5Upside: 0.1 }] as never;
  expect(holdingsLedger({ holdings, valuations, signals: [] }).rows).toMatchObject([
    { value: 290, upside: null, href: "/holdings" },
    { value: 42, upside: 0.1, href: "/research?ticker=SYNA" },
    { value: 29, upside: null, href: "/holdings" },
  ]);
});

it("withholds the allocation if the snapshot does not confirm portfolio weights", () => {
  const holdings = [us, { ...london, allocationPct: null } as unknown as Holding];
  const { rows, rest } = holdingsLedger({ holdings, signals: [] });
  expect(rows.map((row) => row.weight)).toEqual([null, null]);
  expect(rest.weight).toBeNull();
});
