import { describe, expect, it } from "vitest";

import type { Holding } from "@/lib/types";
import { holdingSignals } from "./attention";

const holding = (ticker: string, costGbp: number, pnlGbp: number, account = "A", isFund = false) =>
  ({ ticker, researchTicker: ticker, account, costGbp, pnlGbp, pnlPct: pnlGbp / costGbp, currentValueGbp: costGbp + pnlGbp, isFund }) as unknown as Holding;
const technical = (ticker: string, score: number | null, rsi: number | null = 50) =>
  ({ ticker, score, rsi }) as never;
const valuation = (ticker: string, ev5Upside: number) => ({ ticker, ev5Upside }) as never;

describe("overview holding signals", () => {
  it("stays empty when nothing crosses a threshold", () => {
    expect(holdingSignals({ holdings: [holding("AAA", 100, 5)], technical: [technical("AAA", 62)] })).toEqual([]);
  });

  it("merges readings per ticker and links to the strongest one", () => {
    const [item] = holdingSignals({
      holdings: [holding("VRT", 100, -10, "A"), holding("VRT", 100, -40, "B")],
      technical: [technical("VRT", 13, 22)],
      valuations: [valuation("VRT", -0.3)],
    });
    expect(item).toMatchObject({ ticker: "VRT", href: "/research?ticker=VRT&view=technical&technicalView=data" });
    expect(item.facts.map((fact) => fact.kind)).toEqual(["score", "upside", "loss", "rsi"]);
  });

  it("flags technical readings for a fund by listing ticker and ignores stock valuation", () => {
    const fund = { ...holding("IGLT", 100, 0, "B", true), researchTicker: "IGLT.L" };
    const [signal] = holdingSignals({
      holdings: [fund],
      technical: [technical("IGLT", 50), technical("IGLT.L", 0, 12)],
      valuations: [valuation("IGLT", -0.5)],
    });
    expect(signal).toMatchObject({ ticker: "IGLT", href: "/research?ticker=IGLT.L&view=technical&technicalView=data" });
    expect(signal.facts.map((fact) => fact.kind)).toEqual(["score", "rsi"]);
    expect(holdingSignals({ holdings: [fund], technical: [technical("IGLT", 12)] })).toEqual([]);
  });

  it("matches technical signals by listing regardless of row order and skips unresolved listings", () => {
    const london = { ...holding("SYN", 100, 0), researchTicker: "SYN.L" };
    const us = holding("SYN", 100, 0, "B");
    const technicalRows = [technical("SYN.L", 10), technical("SYN", 20)];
    for (const holdings of [[london, us], [us, london]]) {
      expect(holdingSignals({ holdings, technical: technicalRows })).toMatchObject([
        { facts: [{ value: 10 }], href: "/research?ticker=SYN.L&view=technical&technicalView=data" },
        { facts: [{ value: 20 }], href: "/research?ticker=SYN&view=technical&technicalView=data" },
      ]);
    }
    expect(holdingSignals({ holdings: [{ ...london, researchTicker: null }], technical: technicalRows })).toEqual([]);
  });

  it("measures the loss across accounts against combined cost", () => {
    expect(holdingSignals({ holdings: [holding("BE", 100, -30), holding("BE", 100, 20)] })).toEqual([]);
    const [deep] = holdingSignals({ holdings: [holding("BE", 100, -30), holding("BE", 100, -15)] });
    expect(deep).toMatchObject({ ticker: "BE", href: "/holdings" });
  });

  it("ranks by severity and keeps at most four", () => {
    const tickers = ["A", "B", "C", "D", "E"];
    const items = holdingSignals({
      holdings: tickers.map((ticker) => holding(ticker, 100, 0)),
      technical: tickers.map((ticker, index) => technical(ticker, index * 5)),
    });
    expect(items.map((item) => item.ticker)).toEqual(["A", "B", "C", "D"]);
  });

  it("sends a stretched valuation to the valuation lens", () => {
    const [item] = holdingSignals({ holdings: [holding("ARM", 100, 0)], valuations: [valuation("ARM", -0.45)] });
    expect(item).toMatchObject({ href: "/research?ticker=ARM&view=valuation" });
  });
});

it("ETF tracking dots require comparable fresh tracking; overlap never flags a row", () => {
  const fund = { ...holding("EQQQ", 100, -20), isFund: true };
  const reading = {
    isin: "IE0032077012", tickers: ["EQQQ"], holdingsState: "available" as const,
    tracking: { state: "available" as const, differencePp: -0.50 },
    overlap: { state: "available" as const, value: 0.50, datesValid: true, fundCoverage: 0.90, restCoverage: 0.90 },
  };
  const [signal] = holdingSignals({ holdings: [fund], etfs: [reading] });
  expect(signal.facts.map((fact) => fact.kind)).toEqual(["tracking", "loss"]);
  const [lossOnly] = holdingSignals({
    holdings: [fund],
    etfs: [{ ...reading, tracking: { ...reading.tracking, state: "stale" } }],
  });
  expect(lossOnly.facts.map((fact) => fact.kind)).toEqual(["loss"]);
  const limited = holdingSignals({ holdings: [fund], etfs: [reading], limit: 1 });
  expect(limited[0].facts.map((fact) => fact.kind)).toEqual(["tracking", "loss"]);
  const mixed = holdingSignals({
    holdings: [fund, holding("STRONG", 100, 0), holding("UPSIDE", 100, 0), holding("LOSS", 100, -30), holding("SMALL", 100, 0, "A", true)],
    technical: [technical("STRONG", 0)],
    valuations: [valuation("UPSIDE", -0.24)],
    etfs: [reading, { ...reading, isin: "IE00BYVTMW98", tickers: ["SMALL"], tracking: { ...reading.tracking, state: "stale" } }],
  });
  expect(mixed.map((signal) => signal.ticker)).toEqual(["STRONG", "EQQQ", "UPSIDE", "LOSS"]);
  expect(mixed[1].facts.map((fact) => fact.kind)).toEqual(["tracking", "loss"]);
});
