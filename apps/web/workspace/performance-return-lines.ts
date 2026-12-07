import { drawdowns } from "@/lib/portfolio/math";
import { navNumber, periodReturn, type Scope } from "@/lib/portfolio/nav";
import type { NavPoint } from "@/lib/types";
import type { ChartColours } from "@/ui/charts/palette";
import type { LineDash } from "./chart-readout";
import type { ChartLine } from "./charts";
import { timelineLineColour, type TimelineLayer } from "./timeline-option";

export const ALL_BENCHMARKS = ["VOO", "QQQ", "VT"] as const;

type BenchmarkVisualKey = {
  colour: "comparison" | "text" | "axis";
  dash: LineDash;
};

const BENCHMARK_STROKES: Record<string, BenchmarkVisualKey> = {
  VOO: { colour: "comparison", dash: "long" },
  QQQ: { colour: "text", dash: "dash-dot" },
  VT: { colour: "axis", dash: "short" },
};

const FALLBACK_STROKES: readonly BenchmarkVisualKey[] = [
  BENCHMARK_STROKES.VOO,
  BENCHMARK_STROKES.QQQ,
  BENCHMARK_STROKES.VT,
];

export function benchmarkStroke(ticker: string, index = 0): BenchmarkVisualKey {
  return BENCHMARK_STROKES[ticker] ?? FALLBACK_STROKES[index % FALLBACK_STROKES.length];
}

export function returnComparisonLines(
  points: NavPoint[],
  scope: Scope,
  comparisons: ReadonlyArray<{ name: string; values: Array<number | null> }>,
  portfolioName: string,
): ChartLine[] {
  return [
    {
      name: portfolioName,
      colour: "brand",
      area: true,
      values: points.map((point) =>
        periodReturn(
          navNumber(points[0], scope, "Twr"),
          navNumber(point, scope, "Twr"),
        ),
      ),
    },
    ...comparisons.map((entry, index): ChartLine => ({
      ...entry,
      ...benchmarkStroke(entry.name, index),
    })),
  ];
}

export function returnDrawdownLines(returnLines: readonly ChartLine[]): ChartLine[] {
  return returnLines.map((line) => ({
    ...line,
    values: drawdowns(line.values, true),
    area: false,
  }));
}

export function returnComparisonLayers(
  returnLines: ChartLine[],
  labels: { returns: string; drawdown: string },
  markers?: TimelineLayer["markers"],
  returnDrawdowns: ChartLine[] = returnDrawdownLines(returnLines),
): TimelineLayer[] {
  return [
    { label: labels.returns, lines: returnLines, percentage: true },
    {
      label: labels.drawdown,
      percentage: true,
      drawdown: true,
      markers,
      lines: returnDrawdowns,
    },
  ];
}

export function returnLegendItems(lines: readonly ChartLine[], colours: ChartColours) {
  return lines.map((line, index) => ({
    label: line.name,
    colour: timelineLineColour(colours, 0, index, line),
    dashed: line.dashed,
    dash: line.dash,
  }));
}
