"use client";

import { Disclosure } from "@/components/ui/disclosure";
import { useBreakpoint } from "@/lib/hooks";
import { cn } from "@/lib/utils";
import { useCallback, useMemo, type ReactNode } from "react";
import { useLocale } from "@/components/locale-provider";
import { formatDate, formatReadingTime, type ReadingGranularity } from "@/ui/formatters";
import { useChartColours } from "@/ui/charts/palette";
import { chartLegendClass, Legend, Plot } from "./charts";
import { currency, percent } from "@/workspace/data";
import { EvidenceTable } from "./evidence-table";
import { Empty, useCopy } from "./foundation";
import { includeDailyMarkers, timelineLineColour, timelineOption, type TimelineLayer } from "./timeline-option";
import { timelineGaps, timelineReadout, timelineRows, type TimelineReading } from "./timeline-reading";
import { valuationNote, type CalendarTimeline } from "@/lib/portfolio/history";
import type { NavPoint } from "@/lib/types";
import type { HistorySelection } from "@/lib/portfolio/prepared";
import { HistoryRecords } from "./history-records";
import type { Range } from "@/lib/portfolio/nav";
import { moneyTimelineLayout } from "./money-timeline-layout";

export function timelinePlotHeight(height: number, range?: Range) {
  return height - (range === "1D" || range === "1W" ? 24 : 0);
}

export function TimelineChart({
  dates,
  layers,
  label,
  timeline,
  intraday = false,
  details = [],
  observations,
  reading,
  recordSource,
  retainedRecords = false,
  showHistoryEvidence = true,
  range,
  pendingCashFlows = false,
  height,
  drawdownHeading,
  emptyHeadingLevel,
  fullscreen = false,
  onBrush,
  keyboardPanes,
}: {
  dates: string[];
  layers: TimelineLayer[];
  label: string;
  timeline?: CalendarTimeline;
  intraday?: boolean;
  details?: Array<{ label: string; values: Array<number | null>; percentage?: boolean }>;
  observations?: NavPoint[];
  /** The surface's own figures for a row; by default every plotted line. */
  reading?: TimelineReading;
  recordSource?: HistorySelection;
  retainedRecords?: boolean;
  /** Keep the plotted source styles and tooltip when a surface puts provenance in its help. */
  showHistoryEvidence?: boolean;
  range?: Range;
  pendingCashFlows?: boolean;
  /** A single-layer chart's height where a surface needs it shorter than the default. */
  height?: number;
  drawdownHeading?: ReactNode;
  emptyHeadingLevel?: 2 | 3;
  fullscreen?: boolean;
  onBrush?: (start: string, end: string) => void;
  keyboardPanes?: readonly [string, string];
}) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const colours = useChartColours();
  const phone = useBreakpoint("phone");
  const narrow = useBreakpoint("narrow");
  const hasDrawdownHeading = Boolean(drawdownHeading);
  const moneyLayout = useMemo(() => hasDrawdownHeading ? moneyTimelineLayout(!!phone, !!narrow) : undefined,
    [hasDrawdownHeading, phone, narrow]);
  const shortRange = range === "1D" || range === "1W";
  const plotHeight = timelinePlotHeight(moneyLayout?.height ?? height ?? (layers.length === 1 ? 314 : layers.length === 3 ? 706 : 510), range);
  const hasValues = useMemo(() => !(
    !dates.length ||
    (timeline && !timeline.rowIndexes.some((row) => row != null)) ||
    !layers.some((layer) =>
      layer.lines.some((line) => line.values.some((v) => v != null)),
    )
  ), [dates.length, layers, timeline]);
  const option = useMemo(() => hasValues ? timelineOption(dates, layers, colours, (time) => {
    const zone = intraday ? timeZone : "UTC";
    // One line per date; the year appears only on dates outside the
    // latest year shown, so it marks the boundary instead of repeating.
    const day = formatDate(time, locale, { day: "numeric", month: "short", timeZone: zone });
    const year = formatDate(time, locale, { year: "numeric", timeZone: zone });
    return year === formatDate(Date.parse(dates.at(-1)!), locale, { year: "numeric", timeZone: zone })
      ? day
      : day + "\n" + year;
  },
    timeline, {
      display: shortRange ? { locale, timeZone, intraday, clock: intraday && range === "1D" } : undefined,
      estimated: observations?.map((point) => point.valuationSource === "reconstructed"),
      moneyLayout,
      plotHeight,
      plotWidth: phone ? 320 : 950,
    }) : null, [hasValues, dates, layers, colours, intraday, timeZone, locale, timeline, shortRange, range, observations, moneyLayout, plotHeight, phone]);
  const buildOption = useCallback(() => option ?? {}, [option]);
  const calendar = useMemo(() => timeline && moneyLayout ? includeDailyMarkers(timeline, dates, layers) : timeline,
    [timeline, moneyLayout, dates, layers]);
  const rows = useMemo(() => option ? timelineRows(dates, layers, calendar) : new Map<number, number>(),
    [option, dates, layers, calendar]);
  const granularity: ReadingGranularity = range === "1D" ? "clock"
    : range === "1W" || range === "1M" || (!range && intraday) ? "intraday" : "day";
  const gaps = useMemo(() => option ? timelineGaps(option.series) : [], [option]);
  const gapEnds = useMemo(() => new Set(gaps.map(([, end]) => end)), [gaps]);
  const reconstructed = useMemo(() => observations?.map((point) => point.valuationSource === "reconstructed"), [observations]);
  // When most of the window is reconstructed, the panel says so once; single points are flagged only as exceptions.
  const mostlyEstimated = !!reconstructed && reconstructed.filter(Boolean).length * 2 >= reconstructed.length;
  const readout = useMemo(() => timelineReadout({
    rows,
    layers,
    colours,
    reading,
    time: (row) => {
      const marks = new Set(layers.flatMap((layer) => layer.markers?.filter((mark) => mark.date === dates[row]).map((mark) => mark.name) ?? []));
      return [formatReadingTime(dates[row], locale, timeZone, dates[row].includes("T") ? granularity : "day"), ...marks].join(" · ");
    },
    flag: (row, position) => gapEnds.has(position) ? t("缺口后", "After gap")
      : reconstructed?.[row] && !mostlyEstimated ? t("估算", "Estimate") : undefined,
    gap: (position) => gaps.some(([start, end]) => position > start + (calendar ? 0.5 : 0) && position < end - (calendar ? 0.5 : 0)),
    records: fullscreen ? (position) => {
      const row = rows.get(position);
      if (row == null) return [];
      const source = observations?.[row]?.valuationSource ?? "portfolio history";
      return layers.flatMap((layer) => layer.lines.flatMap((line) => {
        const value = line.values[row];
        if (value == null) return [];
        return [{
          time: dates[row], zone: dates[row].includes("T") ? timeZone : "UTC", currency: layer.percentage ? "%" : "GBP",
          basis: layer.percentage ? "fractional return" : "amount", source,
          gapType: gapEnds.has(position) ? "after-missing-observation" : "",
          series: line.name, value,
        }];
      }));
    } : undefined,
  }), [rows, layers, colours, reading, dates, locale, timeZone, granularity, gapEnds, t, reconstructed,
    mostlyEstimated, gaps, calendar, fullscreen, observations]);
  if (!option) {
    return (
      <>
        <Empty
          headingLevel={emptyHeadingLevel}
          title={pendingCashFlows && dates.length
            ? t("估值已记录，净盈亏待核对", "Valuations recorded; net P&L awaits reconciliation")
            : t("还没有可展示的观测记录", "No observations to chart yet")}
          description={pendingCashFlows && dates.length
            ? showHistoryEvidence && recordSource
              ? t("出入金核对完成后，将恢复本区间的净盈亏曲线。已有记录仍可在下方查看。", "The net P&L chart returns after deposits and withdrawals are reconciled. Recorded values remain available below.")
              : t("出入金核对完成后，将恢复本区间的净盈亏曲线。", "The net P&L chart returns after deposits and withdrawals are reconciled.")
            : undefined}
        />
        {showHistoryEvidence && recordSource && dates.length > 0 && <HistoryRecords selection={recordSource} retained={retainedRecords} label={label} />}
      </>
    );
  }
  // Solid is the default. Key only the source exceptions that produced a
  // visible stroke after sampling, using the same series as the chart.
  const sourceKeys = showHistoryEvidence && observations ? [
    { type: "estimate", dash: "4 3", label: t("估算", "Estimate") },
    { type: "gap", dash: "1 4", label: t("缺失", "Missing") },
  ].filter((key) => option.series.some((series) => typeof series.id === "string" && series.id.startsWith(`history-${key.type}:`))) : [];
  const plot = (
    <Plot
      key={range ?? label}
      label={label}
      fullscreen={fullscreen}
        onBrush={onBrush && ((start,end) => {
          const a=rows.get(start), b=rows.get(end);
          if (a!=null && b!=null) onBrush(dates[a], dates[b]);
        })}
      overlay={moneyLayout && <>
        <div className="mx-money-timeline-heading absolute inset-x-0 pointer-events-none" style={{ top: moneyLayout.valueHeading }}>
          <Legend items={layers[1].lines.map((line, index) => ({ label: line.name, dashed: line.dashed, dash: line.dash, colour: timelineLineColour(colours, 1, index, line) }))} />
        </div>
        <div className="mx-money-timeline-heading absolute inset-x-0 pointer-events-none" style={{ top: moneyLayout.drawdownHeading }}>{drawdownHeading}</div>
      </>}
      readout={readout}
      height={plotHeight}
      option={buildOption}
      keyboardPanes={keyboardPanes}
    />
  );
  return (
    <>
      {moneyLayout ? <div className="mx-money-timeline relative">{plot}</div> : plot}
      {sourceKeys.length > 0 && (
        <div className={cn(chartLegendClass, "mx-source-legend pt-1.5 [&>span]:inline-flex [&>span]:items-center [&>span]:gap-[7px]")}>
          {sourceKeys.map((key) => (
            <span key={key.label}>
              <svg className="flex-none" width="18" height="4" aria-hidden="true">
                <line x1="1" y1="2" x2="17" y2="2" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeDasharray={key.dash} />
              </svg>
              {key.label}
            </span>
          ))}
        </div>
      )}
      {showHistoryEvidence && (recordSource ? <HistoryRecords key={recordSource.range + ":" + recordSource.scope} selection={recordSource} retained={retainedRecords} label={label} /> : <Disclosure className="mx-chart-data">
        <summary>{intraday || observations?.some((point) => point.intraday) ? t("查看精确记录", "View exact observations") : t("查看同日精确数据", "View aligned exact values")}</summary>
        <EvidenceTable
          label={label}
          rows={dates.map((date, index) => ({ date, index }))}
          columns={[
            { label: t("日期", "Date"), value: (row) => row.date },
            ...(observations ? [{ label: t("来源与精度", "Source & precision"), value: (row: { index: number }) => valuationNote(observations[row.index], t) }] : []),
            ...layers.flatMap((layer) =>
              layer.lines.map((line) => ({
                label: `${layer.label} · ${line.name}`,
                numeric: true,
                value: (row: { index: number }) =>
                  layer.percentage
                    ? percent(line.values[row.index], false, 2)
                    : currency(line.values[row.index], "GBP", 2),
              })),
            ),
            ...details.map((detail) => ({
              label: detail.label,
              numeric: true,
              value: (row: { index: number }) => detail.percentage
                ? percent(detail.values[row.index], false, 2) : currency(detail.values[row.index], "GBP", 2),
            })),
          ]}
        />
      </Disclosure>)}
    </>
  );
}
