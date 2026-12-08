"use client";

import { chartFooterClass, textLinkClass } from "@/ui/workspace-primitives";
import { priceCaveatClass } from "./read-styles";
import { useResearchChartWindow } from "./assistant/context";
import Link from "./link";
import { useBreakpoint } from "@/lib/hooks";
import { useLocale } from "@/components/locale-provider";
import { formatCalendarDate, formatDateSpan } from "@/ui/formatters";
import { useChartColours } from "@/ui/charts/palette";
import { inRange } from "@/lib/portfolio/nav";
import { quoteUnit, quoteValue } from "./financial-values";
import type { TechnicalScoreSummary } from "@/lib/types";
import type { useOverviewPrices } from "./research";
import { Plot } from "./charts";
import { candleSeries, candleValues, priceGapConnectors, priceReading } from "./research-price-candles";
import { volume } from "./reading-format";
import { TechnicalScoreCard } from "./research-technical";
import { Empty, Panel, Pending, QueryError, QueryReadStatus, UpdateFailure, useCopy } from "./foundation";

export function PricePreview({ ticker, query, summary, pending = false }: {
  ticker: string;
  query: ReturnType<typeof useOverviewPrices>;
  summary?: TechnicalScoreSummary | null;
  pending?: boolean;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const colours = useChartColours();
  const phone = useBreakpoint("phone");
  const height = phone ? 235 : 280;
  const range = "3M";
  const points = inRange(query.data?.points ?? [], range).filter((p) => Number.isFinite(p.close));
  const latest = points.at(-1);
  const snapshotId = latest ? query.data?.snapshotId : undefined;
  const seriesId = query.data?.publishedSeriesId || query.data?.observedSeriesId;
  useResearchChartWindow(ticker, "overview", snapshotId ? range : "", snapshotId ?? undefined, {
    publishedSeriesId: seriesId ?? undefined,
    start: points[0]?.date.slice(0, 10),
    end: latest?.date.slice(0, 10),
  });
  const code = query.data?.currency ?? "";
  const bars = candleValues(points);
  const candles = bars.some((bar) => bar[0] != null);
  const gaps = candles ? priceGapConnectors(bars.map((bar) => bar[1])) : [];
  const labels = { change: t("涨跌", "Change"), volume: t("量", "Volume") };
  return (
    <Panel
      title={[t("价格走势", "Price history"), range, quoteUnit(code).currency].filter(Boolean).join(" · ")}
      className="mx-price-diagnosis-preview"
      action={<>
        {query.isRefetchError && <UpdateFailure updatedAt={query.dataUpdatedAt} retry={query.refetch} />}
        <Link className={textLinkClass} href={`/research?${new URLSearchParams({ ticker, view: "technical", priceRange: "3M", priceStyle: "candles" })}`}>
          {t("价格与技术", "Price & technicals")}
        </Link>
      </>}
    >
      <div className="mx-tech-preview-grid grid grid-cols-[minmax(0,1fr)_260px] items-center gap-7 [&>div]:min-w-0 [@media(max-width:700px)]:grid-cols-1 [@media(max-width:700px)]:gap-5 [@media(max-width:700px)]:[&_.mx-tech-number_strong]:text-[48px]">
        <div>
          <QueryReadStatus failed={query.isError && !query.data} ready={!!latest} error={query.error} />
      {query.isPending ? (
            <Pending shape="chart" height={height} label={t("正在读取价格走势…", "Loading price history…")} />
          ) : query.isError && !query.data ? (
            <QueryError retry={query.refetch} />
          ) : !latest ? (
            <Empty title={t("暂无价格数据", "Price history unavailable")} />
          ) : (
            <>
              {!candles && <p className={priceCaveatClass} role="status">{t("暂无 OHLC，仅显示收盘价", "OHLC unavailable; closing prices shown")}</p>}
              <Plot
                research
                height={height}
                label={`${ticker} · ${candles ? t("近三个月 K 线", "Three-month candlestick chart") : t("近三个月收盘价", "Three months of closing prices")}`}
                readout={{
                  positions: points.flatMap((_, index) => !candles || bars[index][0] != null ? [index] : []),
                  gap: (index) => candles && bars[Math.round(index)]?.[0] == null,
                  latest: quoteValue(latest.close, code, { style: "figure" }),
                  read: (index) => priceReading({
                    bar: points[index], unit: code,
                    previous: index > 0 ? points[index - 1].close : null,
                    time: formatCalendarDate(points[index].date, locale),
                    candle: candles,
                    volume: points[index].volume == null ? undefined : volume(points[index].volume, locale),
                    labels,
                  }),
                  ...(candles ? {} : { marks: (index: number) => [{ value: points[index].close, colour: colours.brand }] }),
                }}
                option={(c) => ({
                  grid: { top: 12, right: 52, bottom: 28, left: 4 },
                  xAxis: {
                    type: "category",
                    data: points.map((p) => p.date),
                    boundaryGap: candles,
                    axisLine: { show: false },
                    axisTick: { show: false },
                    axisLabel: {
                      interval: Math.max(0, Math.ceil(points.length / (phone ? 3 : 6)) - 1),
                      formatter: (date: string) => formatCalendarDate(date, locale),
                    },
                  },
                  yAxis: {
                    type: "value", scale: true, splitNumber: 4, position: "right",
                    axisLabel: { formatter: (v: number) => quoteValue(v, code, { style: "figure" }) },
                  },
                  series: [candles ? candleSeries(ticker, bars, c) : {
                    type: "line",
                    name: ticker,
                    data: points.map((p) => p.close),
                    showSymbol: points.length < 3,
                    connectNulls: false,
                    lineStyle: { color: c.brand, width: 2 },
                    itemStyle: { color: c.brand },
                  }, ...(gaps.length ? [{
                    id: "history-gap:preview", type: "line" as const, data: gaps, silent: true, showSymbol: false,
                    tooltip: { show: false }, lineStyle: { color: c.axis, type: "dotted" as const, width: 1.5 },
                  }] : [])],
                })}
              />
              <div className={chartFooterClass}>{formatDateSpan(points[0].date, latest.date, locale)}</div>
            </>
          )}
        </div>
        <TechnicalScoreCard data={summary} pending={pending} compact />
      </div>
    </Panel>
  );
}
