"use client";

import type { components } from "@/lib/api-schema";
import dynamic from "next/dynamic";
import { useLocale } from "@/components/locale-provider";
import { useChartColours } from "@/ui/charts/palette";
import { formatCalendarDate, formatDeltaPercent, formatNumber, formatPercent } from "@/ui/formatters";
import { useCopy } from "./foundation";
import type { ChartReadout } from "./chart-readout";
import { minus } from "./reading-figures";
import { ChartRecords, ChartRecordsTrigger } from "./chart-records";
import { IndexSeriesRecords, RiskChart, riskSeriesLayout } from "./research-index-chart";

type DailyTracking = components["schemas"]["DailyTracking"];
const Plot = dynamic(() => import("./charts").then((module) => module.Plot));

export function DailyTrackingSeries({ data, hedgeUnconfirmed }: {
  data?: DailyTracking | null; hedgeUnconfirmed: boolean;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  if (!data?.points.length) return null;
  const { points, summary } = data;
  const dates = points.map(({ date }) => date);
  if (hedgeUnconfirmed || data.state === "hedged-comparison-unconfirmed") {
    const nav = points.map((row) => row.nav ?? null);
    const benchmark = points.map((row) => row.benchmarkLevel ?? null);
    const hasNav = nav.some((value) => value != null);
    const hasBenchmark = benchmark.some((value) => value != null);
    if (!hasNav && !hasBenchmark) return null;
    return <>
      {hasNav && hasBenchmark && <p className="text-warning">
        {t("份额净值与指数分别展示。", "The share-class NAV and index are shown separately.")}
      </p>}
      <div className={riskSeriesLayout + " [&>section:only-child]:col-span-full"}>
        {hasNav && <RawSeries dates={dates} values={nav}
          title={t("份额净值", "Share-class NAV") + " · " + data.navCurrency} />}
        {hasBenchmark && <RawSeries dates={dates} values={benchmark}
          title={t("基准指数", "Benchmark index") + " · " + data.benchmarkCurrency} />}
      </div>
    </>;
  }
  return <>
    {summary && <div className="flex flex-wrap items-center gap-x-2.5 gap-y-[5px] text-xs text-muted-foreground">
      <span>{data.navCurrency} · {t("份额净值总回报 / 指数净回报", "NAV total return / index net return")}</span>
      <span>{formatCalendarDate(summary.firstDate, locale)} – {formatCalendarDate(summary.lastDate, locale)}</span>
      <span>{t("共同观察", "Common observations")} {formatNumber(summary.commonObservations, locale)}</span>
      <span>{t("有效日收益差", "Daily return differences")} {formatNumber(summary.dailyReturnObservations, locale)}</span>
      <span>{t("年化跟踪差", "Annualised tracking difference")} {formatDeltaPercent(summary.trackingDifference, locale, 2)}</span>
      <span>{t("年化跟踪误差", "Annualised tracking error")} {formatPercent(summary.trackingError, locale, 2)}</span>
    </div>}
    <div className={riskSeriesLayout}>
      <RiskChart dates={dates} values={points.map((row) => row.cumulativeDifference ?? null)}
        title={t("累计跟踪差", "Cumulative tracking difference")} primary signed />
      <RiskChart dates={dates} values={points.map((row) => row.rollingTrackingError ?? null)}
        title={t("滚动一年跟踪误差", "Rolling one-year tracking error")} />
    </div>
  </>;
}

function RawSeries({ dates, values, title }: { dates: string[]; values: (number | null)[]; title: string }) {
  const { locale } = useLocale();
  const t = useCopy();
  const colours = useChartColours();
  const singleObservation = values.filter((value) => value != null).length === 1;
  const value = (i: number) => minus(formatNumber(values[i], locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
  // One line per chart, so the reading is its date and level; the title carries the currency.
  const readout: ChartReadout = {
    positions: dates.map((_, i) => i),
    read: (i) => i in dates ? { time: formatCalendarDate(dates[i], locale), primary: { value: value(i) } } : null,
    marks: (i) => values[i] == null ? [] : [{ value: values[i]!, colour: colours.brand }],
    latest: dates.length ? value(dates.length - 1) : "—",
  };
  return <ChartRecords render={<section className="relative min-w-0" aria-label={title} />}>
    <h3 className={"mb-[3px] mt-3 text-[13px]" + (dates.length ? " pe-11" : "")}>{title}</h3>
    {dates.length > 0 && <ChartRecordsTrigger label={t("查看精确读数", "View exact values")} placement="heading" />}
    <Plot label={title} height={170} readout={readout}
      option={(colours) => ({
        animation: false,
        grid: { top: 15, left: 61, right: 14, bottom: 28 },
        xAxis: { type: "category", data: dates, axisLabel: { formatter: (day: string) => day.slice(0, 4) } },
        yAxis: { type: "value", scale: true, splitNumber: 4 },
        series: [{ type: "line", data: values, showSymbol: singleObservation, lineStyle: { color: colours.brand }, itemStyle: { color: colours.brand } }],
      })} />
    {dates.length > 0 && <IndexSeriesRecords dates={dates} label={title} figure={value} />}
  </ChartRecords>;
}


export function PremiumDiscountSeries({ data }: {
  data?: components["schemas"]["FundPremiumDiscount"] | null;
}) {
  const t = useCopy();
  if (!data?.points.length) return null;
  return <RiskChart title={t("溢折价 · 同一时点", "Premium / discount · matched timestamps")}
    dates={data.points.map((row) => row.at)} values={data.points.map((row) => row.premium)} signed />;
}
