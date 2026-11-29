"use client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from "@/components/ui/table";
import { researchPriceQuery } from "./research-queries";

import type { ResearchLensSnapshot } from "@/lib/types";
import { useQuery } from "@tanstack/react-query";
import { useLocale } from "@/components/locale-provider";
import { formatCalendarDate, formatDate, formatDateTime } from "@/ui/formatters";
import { ChartRecords, ChartRecordsPanel, ChartRecordsTrigger } from "./chart-records";
import { ratingSummary, recommendationChange, targetAmount, targetSnapshot, targetSplitScale, targetUnitScale } from "./analyst-data";
import { DeferredPlot } from "./research-reading";
import { candleSeries, candleValues, priceReading } from "./research-price-candles";
import { volume } from "./reading-format";
import { DataBasis } from "./reading-card";
import { number, object, objects, percent, str, tone } from "@/workspace/data";
import { inRange } from "@/lib/portfolio/nav";
import { numeric } from "@/lib/numeric";
import { Help, Panel, Tag, useCopy } from "./foundation";
import { panelTitleClass } from "./foundation";
import { quoteAmount, quoteUnit, quoteValue } from "./financial-values";
import { basisPrice, lensFallback, sessionsMissed, type ResearchPrice } from "./research-price-basis";

function ConsensusGauge({
  score,
  label,
}: {
  score: number | null;
  label: string;
}) {
  const point = (angle: number, radius: number) => [
    110 + Math.cos(angle) * radius,
    111 - Math.sin(angle) * radius,
  ];
  const angle = (((score ?? 3) - 0.5) / 5) * Math.PI;
  const tip = point(angle, 67);
  return (
    <svg
      className="mx-consensus-gauge"
      viewBox="0 0 220 130"
      role="img"
      aria-label={label}
    >
      {[4, 3, 2, 1, 0].map((rating, index) => {
        const from = point(Math.PI - (index * Math.PI) / 5 - 0.025, 91);
        const to = point(Math.PI - ((index + 1) * Math.PI) / 5 + 0.025, 91);
        return (
          <path
            key={rating}
            d={`M ${from.join(" ")} A 91 91 0 0 1 ${to.join(" ")}`}
            fill="none"
            stroke={`var(--mx-rating-${rating})`}
            strokeWidth="15"
          />
        );
      })}
      {score != null && (
        <>
          <line
            x1="110"
            y1="111"
            x2={tip[0]}
            y2={tip[1]}
            stroke="var(--foreground)"
            strokeWidth="3"
            strokeLinecap="round"
          />
          <circle cx="110" cy="111" r="5" fill="var(--foreground)" />
        </>
      )}
    </svg>
  );
}

export function AnalystExpectations({
  data,
  revision,
  price,
}: {
  data: ResearchLensSnapshot;
  revision?: string | null;
  price?: ResearchPrice;
}) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const analyst = object(data.analyst),
    market = object(data.market);
  const summary = ratingSummary(objects(analyst.recommendations));
  const quote = data.context?.quote;
  const observed = price ?? basisPrice(undefined, quote, lensFallback(data));
  const code = quoteUnit(quote?.currency).currency || observed.currency || quoteUnit(market.currency).currency;
  const prices = useQuery(researchPriceQuery(data.ticker, revision ?? data.runId));
  const currencyMatches = Boolean(code) && quoteUnit(prices.data?.currency).currency === code;
  const unitScale = targetUnitScale(quote?.quoteUnit, code);
  const targetAsOf = str(analyst.asOf);
  const targetDateLabel = targetAsOf && formatCalendarDate(targetAsOf, locale);
  const forwardLabel = t("远期目标价快照", "Forward target snapshot");
  const snapshotDay = targetAsOf.slice(0, 10);
  const spot = observed.currency === code ? observed.price : null;
  const spotDay = spot == null ? "" : (observed.asOf ?? "").slice(0, 10);
  const series = currencyMatches ? prices.data : undefined;
  const chartDay = series?.points.at(-1)?.date.slice(0, 10) ?? "";
  const splitScale = targetSplitScale(series);
  const firstClose = series?.points[0]?.date.slice(0, 10);
  const laterObservation = snapshotDay > spotDay ? snapshotDay : spotDay;
  const bothOnChart = firstClose && spotDay >= firstClose && snapshotDay >= firstClose && laterObservation <= chartDay;
  const comparisonDay = bothOnChart ? chartDay : laterObservation;
  const snapshotScale = splitScale(snapshotDay, comparisonDay, unitScale);
  const spotScale = splitScale(spotDay, comparisonDay, 1);
  const comparable = snapshotScale != null && spotScale != null;
  const datedSpot = targetAmount(spot, comparable ? spotScale : 1);
  const rawTargets = object(analyst.priceTargets);
  const targets = targetSnapshot(rawTargets, comparable ? datedSpot : null, comparable ? snapshotScale : unitScale);
  // Every plotted amount uses the last close's verified share basis.
  const chartScale = (day: string) => splitScale(day, chartDay, unitScale);
  const chartTargets = targetSnapshot(rawTargets, targetAmount(spot, splitScale(spotDay, chartDay, 1)), chartScale(snapshotDay));
  const forwardTargets = chartTargets.rows.filter((row) => row.key !== "mean" && row.value != null);
  const hasForwardTargets = forwardTargets.length > 0;
  const median = targets.rows.find((row) => row.key === "median")!;
  const ratingLabels = [
    t("强烈买入", "Strong buy"),
    t("买入", "Buy"),
    t("持有", "Hold"),
    t("卖出", "Sell"),
    t("强烈卖出", "Strong sell"),
  ];
  const targetLabels = {
    low: t("低位", "Low"),
    mean: t("均值", "Mean"),
    median: t("中位数", "Median"),
    high: t("高位", "High"),
  };
  const providerKey = str(analyst.providerRecommendationKey)
    .toLowerCase()
    .replaceAll("_", "");
  const providerIndex = [
    "strongbuy",
    "buy",
    "hold",
    "sell",
    "strongsell",
  ].indexOf(providerKey);
  const consensus =
    providerIndex >= 0
      ? ratingLabels[providerIndex]
      : t("评级分布", "Rating distribution");
  const historicalPeriod = /^-\d+m$/.test(summary.period)
    ? Math.abs(parseInt(summary.period))
    : null;
  const points = currencyMatches
    ? inRange(prices.data?.points ?? [], "1Y").map((p) => {
        const unit = prices.data?.currency;
        return { ...p, close: quoteAmount(p.close, unit)!, open: quoteAmount(p.open, unit),
          high: quoteAmount(p.high, unit), low: quoteAmount(p.low, unit) };
      })
    : [];
  const priceDate = points.at(-1)?.date.slice(0, 10);
  // A history one session behind the current price is ordinary; more is late.
  const historyLate = Boolean(priceDate && spotDay && priceDate < spotDay && observed.asOf
    && sessionsMissed(quote, priceDate, observed.asOf) > 1);
  const closeDays = points.map((point) => point.date.slice(0, 10));
  // The price axis names months on their first trading day; the first label and each January carry the year.
  const monthLabel = (day: string, index: number) => index === 0
    ? formatDate(day, locale, { year: "numeric", month: "short", timeZone: "UTC" })
    : day.slice(5, 7) === "01" ? day.slice(0, 4)
      : formatDate(day, locale, { month: "short", timeZone: "UTC" });
  const candles = candleValues(points);
  const hasCandles = candles.some((bar) => bar[0] != null);
  const lastTargetDay = Number.isFinite(Date.parse(snapshotDay)) ? snapshotDay : priceDate;
  const history = objects(analyst.upgradesDowngrades).map(recommendationChange).flatMap((row) => {
    if (!closeDays.length || !lastTargetDay || row.date < closeDays[0] || row.date > lastTargetDay ||
        !Number.isFinite(Date.parse(row.date))) return [];
    const announced = targetAmount(row.target, unitScale);
    const plotted = targetAmount(row.target, chartScale(row.date));
    return announced == null ? [] : [{ ...row, announced, plotted }];
  });
  const firmPoints = history.flatMap<[string, number]>((row) => row.plotted == null ? [] : [[row.date, row.plotted]]);
  const targetsByDay = new Map<string, typeof history>();
  for (const record of history) {
    const group = targetsByDay.get(record.date) ?? [];
    group.push(record);
    targetsByDay.set(record.date, group);
  }
  const days = [...new Set([...closeDays, ...targetsByDay.keys()])].sort();
  const closeIndex = new Map(closeDays.map((day, index) => [day, index]));
  const timeline = days.map((day) => closeIndex.get(day) ?? -1);
  const hasReading = (index: number) => targetsByDay.has(days[index]) ||
    (timeline[index] >= 0 && (!hasCandles || candles[timeline[index]][0] != null));
  const priceLabels = { change: t("涨跌", "Change"), volume: t("量", "Volume") };
  // A broker price carries its own time; a market spot carries its session date.
  const spotLabel = spotDay && observed.source === "broker" && observed.asOf
    ? formatDateTime(observed.asOf, locale, timeZone)
    : spotDay && formatCalendarDate(spotDay, locale);
  const values = [
    ...points.flatMap((p) => [numeric(p.low), numeric(p.high), numeric(p.close)]),
    ...firmPoints.map(([, amount]) => amount),
    chartTargets.spot,
    ...(hasForwardTargets ? chartTargets.rows.map((r) => r.value) : []),
  ].filter((v): v is number => v != null);
  const minValue = values.length ? Math.min(...values) : 0;
  const maxValue = values.length ? Math.max(...values) : 1;
  const padding = Math.max((maxValue - minValue) * 0.14, maxValue * 0.04);
  const axis = {
    min: Math.max(0, minValue - padding),
    max: maxValue + padding,
  };
  const priceProblem = prices.isPending
    ? t("正在加载价格…", "Loading prices…")
    : prices.isError
      ? priceDate ? t("历史价格未能更新 · 缓存截至", "Prices did not update · saved through") + ` ${formatCalendarDate(priceDate, locale)}`
        : t("历史价格加载失败", "Price history failed to load")
      : !prices.data?.points.length
        ? t("暂无历史价格", "Price history unavailable")
        : !prices.data.currency
          ? t("历史价格币种未提供", "Historical currency unavailable")
          : !currencyMatches
            ? t("历史价格币种不同", "Historical currency differs")
            : null;
  return (
    <Panel className="mx-expectations">
      <div className="mx-expectations-grid">
        <section
          className="mx-consensus"
          aria-label={t("分析师共识", "Analyst consensus")}
        >
          <div className="mx-expectations-heading">
            <div className={panelTitleClass}>
              <h2>{t("分析师共识", "Analyst consensus")}</h2>
              <Help label={t("分析师共识", "Analyst consensus")}>
                {t(
                  "评级由强烈买入到卖出按 1–5 分加权，指针表示平均分，文字取最接近的评级。评级数只统计评级记录，不代表目标价样本数。任何档位缺失时，不推算共识。",
                  "Ratings are weighted from 1 (strong buy) to 5 (sell). The pointer shows the average; the label uses the nearest rating. The rating count describes recommendation records, not price-target coverage. Missing categories leave consensus unavailable.",
                )}
              </Help>
            </div>
          </div>
          <div className="mx-consensus-verdict">
            <strong>
              {consensus}
            </strong>
            <span>
              {summary.complete
                ? summary.knownTotal + (summary.knownTotal === 1 ? t(" 项评级", " rating") : t(" 项评级", " ratings"))
                : t("评级覆盖不完整", "Incomplete coverage")}
              {historicalPeriod != null &&
                " · " + historicalPeriod + (historicalPeriod === 1 ? t(" 个月前", " month ago") : t(" 个月前", " months ago"))}
            </span>
          </div>
          <ConsensusGauge
            score={summary.score}
            label={
              summary.score == null
                ? consensus
                : consensus + " · " + number(summary.score, 2) + " / 5"
            }
          />
          <ul
            className="mx-rating-distribution"
            aria-label={t("评级分布", "Rating distribution")}
          >
            {summary.counts.map((count, index) => (
              <li key={ratingLabels[index]}>
                <span>{ratingLabels[index]}</span>
                <span className="mx-rating-track" aria-hidden="true">
                  <span
                    style={{
                      width: `${summary.knownTotal ? ((count ?? 0) / summary.knownTotal) * 100 : 0}%`,
                      background: `var(--mx-rating-${index})`,
                    }}
                  />
                </span>
                <strong>{number(count, 0)}</strong>
              </li>
            ))}
          </ul>
        </section>
        <section
          className="mx-target-context"
          aria-label={t("价格与市场预期", "Price and market expectations")}
        >
          <div className="mx-expectations-heading">
            <div className={panelTitleClass}>
              <h2>{t("目标价中位数", "Median price target")}</h2>
              <Help label={t("价格与市场预期", "Price & expectations")}>
                <p>
                  {hasForwardTargets
                    ? t(
                      "左侧是近 12 个月价格和按公布日期标出的机构目标价，右侧是分析师目标价快照，两者使用同一价格刻度。",
                      "The left shows up to 12 months of prices with firm targets on their announcement dates. The right shows current analyst targets on the same price scale.",
                    )
                    : t(
                      "图中显示近 12 个月价格和按公布日期标出的机构目标价。",
                      "The chart shows up to 12 months of prices with firm targets on their announcement dates.",
                    )}
                  {t(
                    "机构目标价通常参考未来约 12 个月，本快照没有统一到期日，也不提供逐月预测。",
                    " Targets typically look about 12 months ahead, but this snapshot has no common expiry and supplies no monthly forecast.",
                  )}
                </p>
                <p>
                  {t(
                    "中位数是排序后的中间值；均值是平均值，较易受极端目标影响。涨跌幅按目标价 ÷ 现价 − 1 计算。目标价与模型估值是独立参考。",
                    "The median is the middle target; the mean is the average and is more sensitive to extremes. Changes use target ÷ current price − 1. Analyst targets are independent of model valuations.",
                  )}
                </p>
                <DataBasis>{t(
                  "日线价格已按拆股和分红调整。图中仅绘制能换算至最近收盘日每股口径的目标价。拆股记录不足时，可在对应日期的读数和机构行动中查看公布时的目标价。价格涨跌相对前一交易日收盘。",
                  "Daily prices reflect splits and dividends. The chart plots targets that can be adjusted to the latest close’s share basis. When split history is incomplete, the dated reading and institutional actions show the amount as announced. Price changes use the previous close.",
                )}</DataBasis>
              </Help>
            </div>
            <Tag>{code}</Tag>
          </div>
          <div className="mx-target-summary">
            <div>
              <strong>{quoteValue(median.value, code)}</strong>
            </div>
            {median.value != null && median.change == null
              ? <Badge className="mx-target-comparison" tone="warn">{t("无法与现价比较", "Price comparison unavailable")}</Badge>
              : <span className={median.change == null ? "mx-muted" : "mx-" + tone(median.change)}>
                  <b>{percent(median.change, true)}</b>{" "}{t("相对现价", "vs current price")}
                </span>}
          </div>
          <div className="mx-target-chart-heading">
            <span>{t("近 12 个月价格", "12-month prices")}<small className="mx-target-key" style={firmPoints.length ? undefined : { visibility: "hidden" }}>{t("历史目标价", "Firm targets")}</small></span>
            {(hasForwardTargets || targetAsOf) && <span className="mx-target-snapshot-heading">
              {/* Keep the heading height stable while the chart verifies the target basis. */}
              {!hasForwardTargets && <span className="invisible" aria-hidden="true">{forwardLabel} · {targetDateLabel}</span>}
              <span>
                {hasForwardTargets ? forwardLabel + (targetDateLabel ? " · " : "") : t("目标价截至 ", "Target as of ")}
                {targetAsOf && <time dateTime={targetAsOf}>{targetDateLabel}</time>}
              </span>
            </span>}
          </div>
          <div className="mx-target-chart">
            {priceProblem && (
              <div className="mx-price-context-status" role="status">
                <span>{priceProblem}</span>
                {prices.isError && (
                  <Button variant="outline" className="mt-2" onClick={() => void prices.refetch()}>
                    {t("重试", "Retry")}
                  </Button>
                )}
              </div>
            )}
            <DeferredPlot
              research
              label={hasForwardTargets ? t(
                "历史价格与分析师目标区间，共用价格刻度，目标快照无时间轴",
                "Historical prices and analyst target range on one price scale; target snapshot has no time axis",
              ) : firmPoints.length
                ? t("历史价格与机构目标价", "Historical prices and firm targets")
                : t("历史价格", "Historical prices")}
              height={232}
              readout={points.length ? {
                gridIndexes: [0],
                positions: days.flatMap((_, index) => hasReading(index) ? [index] : []),
                latest: quoteValue(points.at(-1)!.close, code, { style: "figure" }),
                read: (index) => {
                  const day = days[index];
                  const time = formatCalendarDate(day, locale);
                  const indicators = (targetsByDay.get(day) ?? []).map((row) => ({
                    label: row.firm + " · " + t("目标价", "Target"),
                    value: row.plotted != null ? quoteValue(row.plotted, code, { style: "figure" }) : quoteValue(row.announced, code, { style: "figure" }) + t(" · 公布时", " · as announced"),
                  }));
                  const i = timeline[index];
                  if (i < 0 || (hasCandles && candles[i][0] == null)) return { time, groups: [indicators] };
                  return priceReading({ bar: points[i], unit: code, previous: points[i - 1]?.close, time, indicators,
                    candle: hasCandles, volume: points[i].volume == null ? undefined : volume(points[i].volume, locale), labels: priceLabels });
                },
                gap: (index) => !hasReading(Math.round(index)),
              } : undefined}
              option={(c) => ({
                grid: [
                  { left: 40, right: hasForwardTargets ? 88 : 12, top: 16, bottom: 28 },
                  ...(hasForwardTargets ? [{ right: 12, width: 65, top: 16, bottom: 28 }] : []),
                ],
                xAxis: [
                  {
                    type: "category",
                    data: days,
                    boundaryGap: hasCandles,
                    axisLabel: {
                      color: c.axis,
                      fontSize: 12,
                      showMinLabel: true,
                      hideOverlap: true,
                      interval: (index: number, day: string) => index === 0 || day.slice(0, 7) !== days[index - 1]?.slice(0, 7),
                      formatter: monthLabel,
                    },
                    axisTick: { show: false },
                    axisLine: { lineStyle: { color: c.border } },
                  },
                  ...(hasForwardTargets ? [{ type: "value" as const, gridIndex: 1, min: 0, max: 1, show: false }] : []),
                ],
                yAxis: [
                  {
                    type: "value",
                    ...axis,
                    splitNumber: 3,
                    axisLabel: {
                      color: c.axis,
                      fontSize: 12,
                      formatter: (v: number) => quoteValue(v, code, { style: "number", digits: v < 10 ? 1 : 0 }),
                    },
                  },
                  ...(hasForwardTargets ? [{ type: "value" as const, gridIndex: 1, ...axis, show: false }] : []),
                ],
                series: [
                  hasCandles ? candleSeries(t("价格", "Price"), timeline.map((i) => candles[i] ?? [null, null, null, null]), c) : {
                    type: "line",
                    name: t("收盘价", "Close"),
                    data: points.map((point, index) => [closeDays[index], point.close]),
                    symbol: "none",
                    lineStyle: { color: c.brand, width: 2 },
                    itemStyle: { color: c.brand },
                    connectNulls: false,
                    markLine:
                      chartTargets.spot == null
                        ? undefined
                        : {
                            silent: true,
                            symbol: "none",
                            label: { show: false },
                            lineStyle: {
                              color: c.axis,
                              type: [3, 3],
                              opacity: 0.55,
                            },
                            data: [{ yAxis: chartTargets.spot }],
                          },
                  },
                  {
                    type: "scatter",
                    name: t("历史目标价", "Historical firm targets"),
                    data: firmPoints,
                    symbolSize: 6,
                    itemStyle: { color: c.axis },
                  },
                  ...(chartTargets.range ? [{
                    type: "line" as const,
                    xAxisIndex: 1,
                    yAxisIndex: 1,
                    data: chartTargets.range.map((value) => [0.12, value]),
                    symbol: "none",
                    lineStyle: { color: c.axis, width: 10, opacity: 0.25 },
                    silent: true,
                  }] : []),
                  ...forwardTargets
                    .map((row) => ({
                      type: "scatter" as const,
                      xAxisIndex: 1,
                      yAxisIndex: 1,
                      name: targetLabels[row.key],
                      data: [[0.12, row.value]],
                      symbol: row.key === "median" ? "diamond" : "circle",
                      symbolSize: row.key === "median" ? 12 : 7,
                      itemStyle: {
                        color:
                          row.key === "median" ? c.text : c.axis,
                        opacity: 1,
                      },
                      label: {
                        show: true,
                        position: "right" as const,
                        distance: 9,
                        color: c.text,
                        fontSize: 12,
                        lineHeight: 16,
                        formatter:
                          targetLabels[row.key] + "\n" + quoteValue(row.value, code, { style: "number" }),
                      },
                      labelLayout: { hideOverlap: true },
                    })),
                ],
              })}
            />
          </div>
          <div className="mx-target-dateline">
            <span>
              {t("现价", "Current price")}{" "}
              <strong>{quoteValue(datedSpot, code)}</strong>
            </span>
            <span>
              {spotLabel || t("价格日期未提供", "Price date unavailable")}
            </span>
          </div>
          <ChartRecords render={<div className="mx-chart-data" />}>
            <ChartRecordsTrigger label={t("目标价明细", "Price target details")} />
            <ChartRecordsPanel bordered={false}>
              <Table containerProps={{ className: "mx-target-values" }} label={t("目标价明细", "Price target details")}>
                <TableHeader>
                  <TableRow>
                    <TableHead scope="col">{code}</TableHead>
                    {targets.rows.map((row) => (
                      <TableHead
                        scope="col"
                        key={row.key}
                        className={
                          row.key === "median" ? "mx-target-primary" : undefined
                        }
                      >
                        {targetLabels[row.key]}
                      </TableHead>
                    ))}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  <TableRow>
                    <TableHead scope="row">{t("目标价", "Target")}</TableHead>
                    {targets.rows.map((row) => (
                      <TableCell
                        key={row.key}
                        className={
                          row.key === "median" ? "mx-target-primary" : undefined
                        }
                      >
                        {quoteValue(row.value, code, { style: "number" })}
                      </TableCell>
                    ))}
                  </TableRow>
                  <TableRow>
                    <TableHead scope="row">{t("相对现价", "vs current price")}</TableHead>
                    {targets.rows.map((row) => (
                      <TableCell
                        key={row.key}
                        className={
                          row.change == null
                            ? "mx-muted"
                            : "mx-" + tone(row.change)
                        }
                      >
                        {percent(row.change, true)}
                      </TableCell>
                    ))}
                  </TableRow>
                </TableBody>
              </Table>
            </ChartRecordsPanel>
          </ChartRecords>
          {targets.rows.some((row) => row.value == null) && (
            <p className="mx-target-availability">
              {t("部分目标价未提供", "Some price targets are unavailable")}
            </p>
          )}
          {priceDate && spotDay && priceDate !== spotDay && (
            <p className="mx-target-availability" data-tone={historyLate ? undefined : "muted"}>
              {t("历史价格截至 ", "Price history through ") + formatCalendarDate(priceDate, locale)}
            </p>
          )}
        </section>
      </div>
    </Panel>
  );
}
