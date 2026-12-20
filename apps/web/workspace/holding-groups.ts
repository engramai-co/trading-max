import type { DashboardLens, Holding } from "@/lib/types";

export type HoldingGroup = [Holding, ...Holding[]];

export const finite = (value: unknown): number | null =>
  typeof value === "number" && Number.isFinite(value) ? value : null;

export function groupHoldings(holdings: Holding[]): Map<string, HoldingGroup> {
  const groups = new Map<string, HoldingGroup>();
  for (const holding of holdings) {
    const group = groups.get(holding.ticker);
    if (group) group.push(holding);
    else groups.set(holding.ticker, [holding]);
  }
  return groups;
}

export function combinedHoldingPnl(positions: HoldingGroup): number | null {
  const cost = positions.reduce((sum, h) => sum + (finite(h.costGbp) ?? 0), 0);
  const pnl = positions.reduce((sum, h) => sum + (finite(h.pnlGbp) ?? 0), 0);
  return cost > 0 ? pnl / cost : finite(positions[0].pnlPct);
}

export function isFundHolding(positions: HoldingGroup): boolean {
  return positions.some((holding) => holding.isFund);
}

export function holdingTechnical(technical: DashboardLens["technical"], positions: HoldingGroup) {
  const listing = positions[0].researchTicker;
  if (listing && positions.every((position) => position.researchTicker === listing))
    return technical?.find((row) => row.ticker === listing);
}

export function holdingValuation(valuations: DashboardLens["valuations"], positions: HoldingGroup) {
  const listing = positions[0].researchTicker ?? positions[0].ticker;
  if (positions.every((position) => (position.researchTicker ?? position.ticker) === listing))
    return valuations?.find((row) => row.ticker === listing);
}
