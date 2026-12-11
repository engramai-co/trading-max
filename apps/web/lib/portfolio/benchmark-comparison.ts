import { numeric } from "@/lib/numeric";
import type { BenchmarkPricePoint, NavPoint } from "@/lib/types";
import { navNumber, type Scope } from "./nav";

const day = (point: Pick<NavPoint, "date">) => point.date.slice(0, 10);

export function benchmarkComparison(
  points: NavPoint[],
  scope: Scope,
  series: Record<string, BenchmarkPricePoint[]> | undefined,
  names: readonly string[],
  preservePortfolioWindow = false,
) {
  const portfolio = points.filter((point) => navNumber(point, scope, "Twr") != null);
  const benchmarks = names.map((name) => ({
    name,
    prices: new Map((series?.[name] ?? []).map((point) => [
      day(point), numeric(point.close ?? (point as BenchmarkPricePoint & { price?: number }).price),
    ])),
  }));
  const priced = (prices: Map<string, number | null>, point: NavPoint) => (prices.get(day(point)) ?? 0) > 0;
  const usable = benchmarks.filter(({ prices }) => preservePortfolioWindow
    ? portfolio.length > 1 && priced(prices, portfolio[0]) && priced(prices, portfolio.at(-1)!)
    : portfolio.filter((point) => priced(prices, point)).length > 1);
  const shared = preservePortfolioWindow ? portfolio
    : usable.length ? portfolio.filter((point) => usable.every(({ prices }) => priced(prices, point))) : [];

  if (shared.length < 2) return { points: portfolio, comparisons: [], missing: names.length > 0 };

  const comparisons = usable.map(({ name, prices }) => {
    const start = prices.get(day(shared[0]))!;
    return { name, values: shared.map((point) => priced(prices, point) ? prices.get(day(point))! / start - 1 : null) };
  });
  return {
    points: shared,
    comparisons,
    missing: usable.length < names.length || comparisons.some(({ values }) => values.includes(null)),
  };
}
