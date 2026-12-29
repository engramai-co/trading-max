import type { DashboardLens, Holding } from "@/lib/types";
import { findETF, type ETFReading } from "./etf-data";
import { combinedHoldingPnl, finite, groupHoldings, holdingTechnical, holdingValuation, isFundHolding, type HoldingGroup } from "./holding-groups";

export type AttentionFact = { kind: "score" | "rsi" | "upside" | "loss" | "tracking"; value: number; severity: number };

export type HoldingSignal = { listingKey: string; ticker: string; facts: AttentionFact[]; href: string; severity: number };

export const SIGNAL_LIMIT = 4;
export const THRESHOLD = { score: 30, rsiHigh: 75, rsiLow: 25, upside: -0.2, loss: -0.2, trackingPp: -0.50 } as const;

function factsFor(
  positions: HoldingGroup,
  technical: DashboardLens["technical"],
  valuations: DashboardLens["valuations"],
  etfs: ETFReading[] | undefined,
): AttentionFact[] {
  const facts: AttentionFact[] = [];
  const signal = holdingTechnical(technical, positions);
  const score = finite(signal?.score);
  if (score != null && score <= THRESHOLD.score) facts.push({ kind: "score", value: score, severity: 60 + (THRESHOLD.score - score) });
  const rsi = finite(signal?.rsi);
  if (rsi != null && (rsi >= THRESHOLD.rsiHigh || rsi <= THRESHOLD.rsiLow)) {
    facts.push({ kind: "rsi", value: Math.round(rsi), severity: 40 + Math.abs(rsi - 50) - 25 });
  }
  if (!isFundHolding(positions)) {
    const upside = finite(holdingValuation(valuations, positions)?.ev5Upside);
    if (upside != null && upside <= THRESHOLD.upside) {
      facts.push({ kind: "upside", value: upside, severity: 55 + Math.min(30, (THRESHOLD.upside - upside) * 100) });
    }
  } else {
    const fund = findETF(etfs, positions[0].researchTicker ?? "", positions[0].fundIsin);
    const tracking = fund?.tracking;
    const difference = finite(tracking?.differencePp);
    if (tracking?.state === "available" && difference != null && difference <= THRESHOLD.trackingPp) {
      facts.push({ kind: "tracking", value: difference, severity: 58 + Math.min(25, -difference * 5) });
    }
  }
  const loss = combinedHoldingPnl(positions);
  if (loss != null && loss <= THRESHOLD.loss) facts.push({ kind: "loss", value: loss, severity: 45 + Math.min(30, (THRESHOLD.loss - loss) * 100) });
  return facts.sort((a, b) => b.severity - a.severity);
}

function hrefFor(ticker: string, lead: AttentionFact) {
  if (lead.kind === "loss") return "/holdings";
  const base = "/research?ticker=" + encodeURIComponent(ticker);
  if (lead.kind === "tracking") return base + "&view=fundamentals&fundMode=tracking";
  return lead.kind === "upside" ? base + "&view=valuation" : base + "&view=technical&technicalView=data";
}

export function holdingSignals({
  holdings,
  technical,
  valuations,
  etfs,
  limit = SIGNAL_LIMIT,
}: {
  holdings: Holding[];
  technical?: DashboardLens["technical"];
  valuations?: DashboardLens["valuations"];
  etfs?: ETFReading[];
  limit?: number;
}): HoldingSignal[] {
  const signals: HoldingSignal[] = [];
  for (const [listingKey, positions] of groupHoldings(holdings)) {
    const facts = factsFor(positions, technical, valuations, etfs);
    if (!facts.length) continue;
    const { ticker, researchTicker } = positions[0];
    signals.push({
      listingKey,
      ticker,
      facts,
      href: researchTicker ? hrefFor(researchTicker, facts[0]) : "/holdings",
      severity: facts[0].severity + 5 * (facts.length - 1),
    });
  }
  return signals.sort((a, b) => b.severity - a.severity).slice(0, limit);
}
