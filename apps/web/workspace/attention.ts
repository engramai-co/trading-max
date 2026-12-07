import type { DashboardLens, Holding, RefreshAttention } from "@/lib/types";
import { findETF, type ETFReading } from "./etf-data";
import { combinedHoldingPnl, finite, groupHoldings, holdingTechnical, holdingValuation, isFundHolding, type HoldingGroup } from "./holding-groups";

export type AttentionFact = { kind: "score" | "rsi" | "upside" | "loss" | "tracking"; value: number; severity: number };

export type AttentionItem =
  | { kind: "refresh"; scope: "accounts" | "performance"; minutes: number; failures: number }
  | { kind: "stale"; hours: number };

export type HoldingSignal = { ticker: string; facts: AttentionFact[]; href: string; severity: number };

export const SIGNAL_LIMIT = 4;
export const THRESHOLD = { score: 30, rsiHigh: 75, rsiLow: 25, upside: -0.2, loss: -0.2, trackingPp: -0.50 } as const;
export const STALE_AFTER_MS = 6 * 60 * 60 * 1000;

function factsFor(
  ticker: string,
  positions: HoldingGroup,
  technical: DashboardLens["technical"],
  valuations: DashboardLens["valuations"],
  etfs: ETFReading[] | undefined,
): AttentionFact[] {
  const facts: AttentionFact[] = [];
  const signal = holdingTechnical(technical, ticker, positions);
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
    const fund = findETF(etfs, ticker, positions[0].fundIsin);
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

export function attentionItems({
  brokerAsOf,
  refresh,
  now,
}: {
  brokerAsOf?: string | null;
  refresh?: RefreshAttention;
  now: number;
}): AttentionItem[] {
  const items: AttentionItem[] = [];
  const issue = refresh?.issues?.find((item) => item.scope === "accounts") ?? refresh?.issues?.[0];
  if (issue) {
    const elapsed = Date.parse(refresh!.checkedAt) - Date.parse(issue.failingSince);
    items.push({ kind: "refresh", scope: issue.scope, failures: issue.consecutiveFailures,
      minutes: Number.isFinite(elapsed) ? Math.max(0, Math.floor(elapsed / 60_000)) : 0 });
  }
  const asOf = brokerAsOf ? Date.parse(brokerAsOf) : NaN;
  if (brokerAsOf && Number.isFinite(asOf) && now - asOf > STALE_AFTER_MS)
    items.push({ kind: "stale", hours: Math.floor((now - asOf) / 3_600_000) });
  return items;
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
  for (const [ticker, positions] of groupHoldings(holdings)) {
    const facts = factsFor(ticker, positions, technical, valuations, etfs);
    if (!facts.length) continue;
    signals.push({
      ticker,
      facts,
      href: hrefFor(positions[0].researchTicker ?? ticker, facts[0]),
      severity: facts[0].severity + 5 * (facts.length - 1),
    });
  }
  return signals.sort((a, b) => b.severity - a.severity).slice(0, limit);
}
