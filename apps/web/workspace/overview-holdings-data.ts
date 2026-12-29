import type { Scope } from "@/lib/portfolio/nav";
import type { DashboardLens, Holding } from "@/lib/types";
import type { LedgerRows } from "@/lib/overview-layout-storage";
import type { AttentionFact, HoldingSignal } from "./attention";
import { findETF, type Copy, type ETFReading } from "./etf-data";
import { combinedHoldingPnl, finite, groupHoldings, holdingLabels, holdingTechnical, holdingValuation, isFundHolding } from "./holding-groups";

export type OverviewHoldingsState = "pending" | "error" | "empty" | "ready";

export function overviewScopedHoldings(
  data: Pick<DashboardLens, "holdings"> | undefined,
  scope: Scope,
): Holding[] | undefined {
  if (!data) return undefined;
  return (data.holdings ?? []).filter(
    (h) => scope === "total" || h.account === (scope === "invest" ? "A" : "B"),
  );
}

export function overviewHoldingsState({
  waiting = false,
  hasData,
  isError,
  count,
}: {
  waiting?: boolean;
  hasData: boolean;
  isError: boolean;
  count: number;
}): OverviewHoldingsState {
  if (waiting) return "pending";
  if (!hasData) return isError ? "error" : "pending";
  return count === 0 ? "empty" : "ready";
}

export const COLOURED_HOLDINGS = 8;

export type LedgerRow = {
  listingKey: string;
  ticker: string;
  name: string;
  quotePrice: number | null;
  quoteCurrency: string;
  value: number;
  weight: number | null;
  day: number | null;
  dayClosed: boolean;
  dayDate: string | null;
  pnl: number | null;
  fund: boolean;
  etf?: ETFReading;
  isin: string | null;
  score: number | null;
  upside: number | null;
  baselineId?: string | null;
  colour: number | null;
  facts: AttentionFact[];
  href: string;
};

export type LedgerGroup = { kind: "stocks" | "funds"; rows: LedgerRow[] };

export function readingColumns(kind: LedgerGroup["kind"], t: Copy, day: string) {
  const technical = t("技术评分", "Technical score");
  return [
    { key: "day", label: day, short: day },
    { key: "pnl", label: t("浮动盈亏", "Unrealised P&L"), short: t("浮动盈亏", "Unrealised") },
    { key: "score", label: technical, short: technical },
    kind === "funds"
      ? { key: "tracking" as const, label: t("跟踪差", "Tracking diff."), short: t("跟踪差", "Tracking diff.") }
      : { key: "upside" as const, label: t("模型空间", "Model upside"), short: t("模型空间", "Model upside") },
  ] as const;
}

export type HoldingsLedger = {
  rows: LedgerRow[];
  groups: LedgerGroup[];
  rest: { count: number; value: number; weight: number | null };
  columnDay: string | null;
  count: number;
  total: number;
};

function dayMove(positions: Holding[]) {
  if (positions.every((h) => h.dayChangeClosedOn)) {
    const date = positions.map((h) => h.dayChangeClosedOn!).sort().at(-1)!;
    return { share: null, date, closed: true };
  }
  const dated = positions.filter((h) => finite(h.dayChangeGbp) != null && h.dayChangeDate);
  if (!dated.length) return { share: null, date: null };
  const date = dated.map((h) => h.dayChangeDate!).sort().at(-1)!;
  const same = dated.filter((h) => h.dayChangeDate === date);
  const openings = same.map((h) => {
    const share = finite(h.dayChangePct);
    return share != null && Math.abs(share) > 1e-9 ? h.dayChangeGbp! / share : null;
  });
  if (same.length > 1 && openings.every((opening) => opening != null && opening > 0)) {
    const change = same.reduce<number>((sum, h) => sum + (h.dayChangeGbp ?? 0), 0);
    return { share: change / openings.reduce<number>((sum, opening) => sum + (opening ?? 0), 0), date };
  }
  const largest = same.reduce((a, b) => ((finite(b.currentValueGbp) ?? 0) > (finite(a.currentValueGbp) ?? 0) ? b : a));
  return { share: finite(largest.dayChangePct), date };
}

function latestLedgerDay(moves: Iterable<ReturnType<typeof dayMove>>) {
  let latest: string | null = null;
  for (const { date } of moves) {
    if (date && (!latest || date > latest)) latest = date;
  }
  return latest;
}

function hasWeights(holdings: Holding[]) {
  return holdings.every((holding) => finite(holding.allocationPct) != null);
}

export function overviewLedgerRows(holdings: Holding[]): LedgerRows {
  const groups = [...groupHoldings(holdings).values()];
  const funds = groups.filter(isFundHolding).length;
  const moves = groups.map(dayMove);
  const latest = latestLedgerDay(moves);
  const dateTagged = moves.filter(({ date }) => date && date !== latest).length;
  return { stocks: groups.length - funds, funds, ...(dateTagged ? { dateTagged } : {}), ...(!hasWeights(holdings) && { chart: false }) };
}

export function holdingsLedger({ holdings, technical, valuations, etfs, signals }: {
  holdings: Holding[];
  technical?: DashboardLens["technical"];
  valuations?: DashboardLens["valuations"];
  etfs?: ETFReading[];
  signals: HoldingSignal[];
}): HoldingsLedger {
  const label = holdingLabels(holdings);
  const securities = [...groupHoldings(holdings)].map(([listingKey, positions]) => ({
    listingKey,
    ticker: label(positions[0]),
    move: dayMove(positions),
    positions,
    fund: isFundHolding(positions),
    value: positions.reduce((sum, h) => sum + (finite(h.currentValueGbp) ?? 0), 0),
  })).sort((a, b) => b.value - a.value || a.ticker.localeCompare(b.ticker));
  const total = securities.reduce((sum, security) => sum + security.value, 0);
  const aligned = hasWeights(holdings);
  const share = (value: number) => !aligned ? null : total > 0 ? value / total : 0;
  const columnDay = latestLedgerDay(securities.map(({ move }) => move));
  const flagged = new Map(signals.map((signal) => [signal.listingKey, signal]));
  let colours = 0;
  const rows = securities.map((security, index): LedgerRow => {
    const { listingKey, ticker, positions, value, fund, move } = security;
    const { researchTicker, fundIsin } = positions[0];
    const signal = flagged.get(listingKey);
    const coloured = index < COLOURED_HOLDINGS || signal !== undefined;
    const valuation = fund ? undefined : holdingValuation(valuations, positions);
    const etf = fund ? findETF(etfs, researchTicker ?? "", fundIsin) : undefined;
    return {
      listingKey,
      ticker,
      name: positions[0].name,
      quotePrice: finite(positions[0].currentPrice),
      quoteCurrency: positions[0].priceCurrency,
      value,
      weight: share(value),
      day: move.share,
      dayClosed: move.closed === true,
      dayDate: move.date && move.date !== columnDay ? move.date : null,
      pnl: combinedHoldingPnl(positions),
      fund,
      etf,
      isin: fundIsin || etf?.isin || null,
      score: finite(holdingTechnical(technical, positions)?.score),
      upside: finite(valuation?.ev5Upside),
      baselineId: valuation?.baselineModelId,
      colour: coloured ? colours++ : null,
      facts: signal?.facts ?? [],
      href: signal?.href ?? (researchTicker ? "/research?ticker=" + encodeURIComponent(researchTicker) : "/holdings"),
    };
  });
  const groups: LedgerGroup[] = [
    { kind: "stocks", rows: rows.filter((row) => !row.fund) },
    { kind: "funds", rows: rows.filter((row) => row.fund) },
  ];
  const classValue = securities.reduce((value, security) => {
    value[security.fund ? "funds" : "stocks"] += security.value;
    return value;
  }, { stocks: 0, funds: 0 });
  groups.sort((a, b) => classValue[b.kind] - classValue[a.kind]);
  const neutral = rows.filter((row) => row.colour === null);
  const restValue = neutral.reduce((sum, row) => sum + row.value, 0);
  return {
    rows,
    groups: groups.filter((group) => group.rows.length > 0),
    rest: { count: neutral.length, value: restValue, weight: share(restValue) },
    columnDay,
    count: securities.length,
    total,
  };
}
