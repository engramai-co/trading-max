import type { DashboardLens, Holding } from "@/lib/types";

export type HoldingGroup = [Holding, ...Holding[]];

export const finite = (value: unknown): number | null =>
  typeof value === "number" && Number.isFinite(value) ? value : null;

export function holdingListingKey(holding: Holding, index: number) {
  const { researchTicker, listingMarket, fundIsin } = holding;
  return researchTicker
    ? JSON.stringify([researchTicker, listingMarket, fundIsin])
    : JSON.stringify([null, holding.account, holding.ticker, listingMarket, index]);
}

export function holdingLabels(holdings: Holding[]) {
  const first = new Map<string, string | null | undefined>();
  const shared = new Set<string>();
  for (const { ticker, researchTicker } of holdings) {
    if (first.has(ticker) && first.get(ticker) !== researchTicker) shared.add(ticker);
    else first.set(ticker, researchTicker);
  }
  return (holding: Holding) => shared.has(holding.ticker) && holding.researchTicker
    ? holding.researchTicker : holding.ticker;
}

export function groupHoldings(holdings: Holding[]): Map<string, HoldingGroup> {
  const groups = new Map<string, HoldingGroup>();
  for (const [index, holding] of holdings.entries()) {
    const key = holdingListingKey(holding, index);
    const group = groups.get(key);
    if (group) group.push(holding);
    else groups.set(key, [holding]);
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
  const listing = positions[0].researchTicker;
  if (listing && positions.every((position) => position.researchTicker === listing))
    return valuations?.find((row) => row.ticker === listing);
}
