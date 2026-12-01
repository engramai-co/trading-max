"use client";

import { instrumentClass, instrumentNameClass, monogramClass } from "@/ui/workspace-primitives";
import { freshnessGroupClass } from "./read-styles";
import { compactTableClass } from "@/components/ui/table-styles";
import { Badge } from "@/components/ui/badge";
import { Table, TableBody, TableRow, TableHead, TableCell } from "@/components/ui/table";
import { useQuery } from "@tanstack/react-query";
import { useId, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type MouseEvent, type ReactNode } from "react";
import { useLocale } from "@/components/locale-provider";
import type { DashboardLens, Holding } from "@/lib/types";
import { useAllocationChartColours } from "@/ui/charts/palette";
import { formatCalendarDate } from "@/ui/formatters";
import { currency, percent, tone } from "@/workspace/data";
import { holdingSignals, SIGNAL_LIMIT, THRESHOLD, type AttentionFact } from "./attention";
import { ClosedMarket } from "./closed-market";
import { useCurrentDay } from "./current-day";
import { Skeleton } from "@/components/ui/skeleton";
import { Help, Empty, Instrument, Panel, QueryError, Tag, TextLink, UpdateFailure, useCopy } from "./foundation";
import { etfPortfolioQuery, signedPoints, trackingDisplay, type Copy, type EvidenceTime } from "./etf-data";
import { useEvidenceTime } from "./etf-reading";
import Link from "./link";
import { holdingsLedger, overviewHoldingsState, readingColumns, type HoldingsLedger, type LedgerGroup, type LedgerRow } from "./overview-holdings-data";
import type { LedgerRows, LedgerWidth } from "@/lib/overview-layout-storage";
import { ledgerWidthClass, observeLedgerReservation } from "@/lib/overview-ledger-reservation";
import { SecurityPeek } from "./security-peek";
import { cn } from "@/lib/utils";

/**
 * What the donut's centre shows while something is pointed at. A row lights itself; a segment lights
 * the rows inside it.
 */
type Focus = { segment: string; label: string; weight: number };

const OUTER = 100;
const INNER = 63;
/** Seam between segments, in radians. */
const SEAM = 0.014;
const REST = "rest";

const ledgerLayout = cn(
  "mx-ledger grid grid-cols-[auto_minmax(0,1fr)] [align-items:start] [--mx-ledger-width-class:wide] tablet-viewport:grid-cols-1",
  "[@container_holdings-ledger_(max-width:1190px)]:[--mx-ledger-width-class:stacked]",
  "[@container_holdings-ledger_(max-width:1190px)]:[--mx-ledger-date-display:block]",
  "[@container_holdings-ledger_(max-width:1190px)]:[--mx-ledger-date-gap:0]",
  "[@container_holdings-ledger_(max-width:1190px)]:[--mx-ledger-day-extra:0px]",
);
const ledgerChart = cn(
  "mx-ledger-chart grid [place-items:start_center] self-stretch mr-[28px] pt-mx-sm pr-mx-xl pl-[4px] [border-right:1px_solid_var(--border)]",
  "compact-viewport:mr-[20px] compact-viewport:pr-[22px]",
  "tablet-viewport:mr-0 tablet-viewport:mb-[20px] tablet-viewport:pt-0 tablet-viewport:pr-0 tablet-viewport:pl-0 tablet-viewport:[border-right:0] phone-viewport:mb-(--mx-space-items)",
  "[html[data-mx-boot-ledger=empty]_[data-layout-bootstrap]_&]:hidden",
);
const ledgerDonut = "mx-ledger-donut sticky top-[88px] aspect-square w-[224px] compact-viewport:w-[184px] tablet-viewport:relative tablet-viewport:top-auto";

// Preserve the ledger reservation before the first holdings read settles.
const ledgerPending = [
  "mx-ledger-pending relative [--mx-ledger-rows:5] [--mx-ledger-groups:1]",
  "[[data-layout-bootstrap]_&]:[--mx-ledger-fallback-rows-size:var(--mx-boot-ledger-rows-size)]",
  "[[data-layout-bootstrap]_&]:[--mx-ledger-fallback-row-step:var(--mx-boot-ledger-row-step)]",
  "[html[data-mx-boot-ledger]_[data-layout-bootstrap]_&]:[--mx-ledger-rows:var(--mx-boot-ledger-rows)]",
  "[html[data-mx-boot-ledger]_[data-layout-bootstrap]_&]:[--mx-ledger-groups:var(--mx-boot-ledger-groups)]",
  "[html[data-mx-boot-ledger]_[data-layout-bootstrap]_&]:h-[var(--mx-boot-ledger-height,auto)]",
  "[html[data-mx-boot-ledger=empty]_[data-layout-bootstrap]_&]:block",
  "[:is(&[data-measured],html[data-mx-boot-ledger-measured]_[data-layout-bootstrap]_&)]:grid-rows-[minmax(0,1fr)]",
  "tablet-viewport:[:is(&[data-measured],html[data-mx-boot-ledger-measured]_[data-layout-bootstrap]_&)]:grid-rows-[auto_minmax(0,1fr)]",
].join(" ");
const ledgerRowsPlaceholder = [
  "mx-ledger-rows-placeholder self-stretch [--mx-ledger-placeholder-width:14rem]",
  "[--mx-ledger-row-step:var(--mx-ledger-fallback-row-step,46px)]",
  "[min-block-size:var(--mx-ledger-fallback-rows-size,calc(var(--mx-ledger-rows,0)*var(--mx-ledger-row-step)+var(--mx-ledger-groups,0)*30px))]",
  "[background:linear-gradient(var(--mx-placeholder)_0_0)_0_0/min(100%,var(--mx-ledger-placeholder-width))_16px_no-repeat,repeating-linear-gradient(to_bottom,transparent_0_calc(var(--mx-ledger-row-step)-1px),var(--mx-placeholder)_calc(var(--mx-ledger-row-step)-1px)_var(--mx-ledger-row-step))]",
  "phone-viewport:[--mx-ledger-placeholder-width:10rem]",
  "phone-viewport:[--mx-ledger-row-step:var(--mx-ledger-fallback-row-step,calc(2*var(--mx-space-items)+max(2.4rem,1.5*var(--mx-text-body))+var(--mx-space-tight)+1.5*var(--mx-text-body)+1px))]",
  "[:is(.mx-ledger-pending[data-measured],html[data-mx-boot-ledger-measured]_[data-layout-bootstrap]_.mx-ledger-pending)>&]:[min-block-size:0]",
  "[html[data-mx-boot-ledger=empty]_[data-layout-bootstrap]_.mx-ledger-pending_&]:h-full",
].join(" ");

// The hidden sizing sample uses the same tracks, cells and row geometry as the ledger.
const ledgerTable = cn(
  "mx-ledger-table w-full table-fixed border-collapse tabular-nums [--mx-ledger-figure-width:104px] compact-viewport:[--mx-ledger-figure-width:84px]",
  "[&_:is(th,td)]:pl-[18px] [&_:is(th,td)]:pr-0 [&_:is(th,td)]:text-right [&_:is(th,td)]:whitespace-nowrap",
  "[&_.mx-ledger-row>:is(th,td)]:py-mx-xs [&_.mx-ledger-row>:is(th,td)]:text-[13px] [&_.mx-ledger-row>:is(th,td)]:font-normal",
  "[&_:is(th,td):first-child]:pl-0 [&_:is(th,td):first-child]:text-left",
  "[&_tbody+tbody_.mx-ledger-head_th]:pt-mx-md",
  "[&_:is(td).mx-ledger-day]:ps-0 [&_:is(td).mx-ledger-day]:whitespace-normal [&_.mx-ledger-day>span:not(.mx-ledger-date)]:inline-block [&_.mx-ledger-day>span:not(.mx-ledger-date)]:[max-inline-size:100%] [&_.mx-ledger-day>span:not(.mx-ledger-date)]:whitespace-nowrap",
);
const ledgerHead = cn(
  "mx-ledger-head [&_th]:pt-0 [&_th]:pb-mx-sm [&_th]:[border-bottom:1px_solid_var(--border)] [&_th]:text-[12px] [&_th]:font-medium [&_th]:text-muted-foreground",
  "[&_th:first-child]:font-semibold [&_th:first-child]:text-foreground",
);
const ledgerRow = "mx-ledger-row cursor-pointer [border-bottom:1px_solid_var(--border)] [transition:background-color_150ms_var(--mx-ease)] last:[border-bottom:0] data-focus:bg-muted hover:bg-muted data-focus:[--tm-table-row:var(--mx-soft)] hover:[--tm-table-row:var(--mx-soft)] motion-reduce:[transition:none]";
const ledgerFocus = "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2";
const ledgerLink = cn(
  "mx-ledger-link flex min-w-0 items-center gap-[12px] rounded-(--radius-heat-tile) text-inherit no-underline",
  "[&_.mx-instrument-name]:max-w-none [&_.mx-instrument-name]:leading-[16px]",
  "[&_.mx-instrument_strong]:text-[13px] [&_.mx-instrument_strong]:leading-[17px]",
  "[&_.mx-monogram]:size-[26px] [&_.mx-monogram]:rounded-[6px]",
  ledgerFocus,
);
const ledgerDot = "mx-ledger-dot size-2 shrink-0 rounded-full bg-(--mx-dot) data-rest:bg-allocation-rest";
const ledgerDate = "mx-ledger-date [display:var(--mx-ledger-date-display,inline-block)] me-[var(--mx-ledger-date-gap,6px)]";
const ledgerPhoneGroup = "mx-ledger-phone-group phone-viewport:[.mx-ledger-phone-group+&]:mt-(--mx-space-items)";
const ledgerListHeading = cn(
  "mx-ledger-list-heading phone-viewport:m-[0_0_var(--mx-space-tight)_18px] phone-viewport:flex phone-viewport:items-baseline phone-viewport:justify-between phone-viewport:text-[length:var(--mx-text-label)] phone-viewport:text-muted-foreground",
  "phone-viewport:[&_:is(h3,.mx-ledger-group-name)]:m-0 phone-viewport:[&_:is(h3,.mx-ledger-group-name)]:text-[length:var(--mx-text-body)] phone-viewport:[&_:is(h3,.mx-ledger-group-name)]:font-semibold phone-viewport:[&_:is(h3,.mx-ledger-group-name)]:text-foreground",
);
const ledgerPhoneColumns = "phone-viewport:ml-[18px] phone-viewport:grid phone-viewport:grid-cols-4 phone-viewport:gap-(--mx-space-group)";
const ledgerListHead = cn(
  "mx-ledger-list-head", ledgerPhoneColumns,
  "phone-viewport:[border-bottom:1px_solid_var(--border)] phone-viewport:pb-(--mx-space-group) phone-viewport:text-[length:var(--mx-text-label)] phone-viewport:leading-[1.5] phone-viewport:text-muted-foreground",
  "phone-viewport:[&_span]:break-keep phone-viewport:[&_span]:wrap-anywhere",
);
const ledgerList = "phone-viewport:m-0 phone-viewport:list-none phone-viewport:p-0";
const ledgerItem = "mx-ledger-item phone-viewport:[&_.tm-reading-trigger]:relative phone-viewport:[&_.tm-reading-trigger]:z-1 phone-viewport:relative phone-viewport:block phone-viewport:py-(--mx-space-items) phone-viewport:text-inherit phone-viewport:no-underline phone-viewport:[li+&]:[border-top:1px_solid_var(--border)]";
const ledgerItemHead = cn(
  "mx-ledger-item-head", ledgerFocus,
  "phone-viewport:flex phone-viewport:min-w-0 phone-viewport:items-center phone-viewport:gap-mx-sm phone-viewport:after:absolute phone-viewport:after:inset-0 phone-viewport:after:content-['']",
  "phone-viewport:[&>:is(.mx-instrument,span:not(.mx-ledger-dot))]:flex-1 phone-viewport:[&>:is(.mx-instrument,span:not(.mx-ledger-dot))]:min-w-0",
  "phone-viewport:[&>strong]:text-[length:var(--mx-text-body)] phone-viewport:[&>strong]:font-semibold phone-viewport:[&>strong]:tabular-nums",
);
const ledgerReadings = cn(ledgerPhoneColumns, "phone-viewport:mt-(--mx-space-tight) phone-viewport:mb-0");
const ledgerReading = "phone-viewport:m-0 phone-viewport:flex phone-viewport:flex-wrap phone-viewport:items-baseline phone-viewport:gap-x-[4px] phone-viewport:gap-y-[2px] phone-viewport:text-[length:var(--mx-text-body)] phone-viewport:whitespace-nowrap phone-viewport:tabular-nums";

function point(angle: number, radius: number) {
  return (100 + radius * Math.sin(angle)).toFixed(2) + " " + (100 - radius * Math.cos(angle)).toFixed(2);
}

/** One ring segment from `start` to `end`, clockwise from twelve o'clock. */
function arc(start: number, end: number) {
  const large = end - start > Math.PI ? 1 : 0;
  return "M" + point(start, OUTER) + "A" + OUTER + " " + OUTER + " 0 " + large + " 1 " + point(end, OUTER)
    + "L" + point(end, INNER) + "A" + INNER + " " + INNER + " 0 " + large + " 0 " + point(start, INNER) + "Z";
}

/** Gain or loss colour for a change, none for one that rounds to zero at the digits shown. */
function changeClass(value: number | null, digits: number) {
  return value == null || Math.abs(value) < 0.5 * 10 ** -(digits + 2) ? undefined : "mx-" + tone(value);
}

function factText(fact: AttentionFact, zh: boolean) {
  if (fact.kind === "score") return zh ? `技术评分 ${fact.value}/100` : `Technical score ${fact.value}/100`;
  if (fact.kind === "rsi") {
    const stretched = fact.value >= THRESHOLD.rsiHigh ? (zh ? "超买" : "overbought") : zh ? "超卖" : "oversold";
    return `RSI ${fact.value} ${stretched}`;
  }
  if (fact.kind === "upside") return zh ? `模型空间 ${percent(fact.value, true, 0)}` : `Model upside ${percent(fact.value, true, 0)}`;
  if (fact.kind === "tracking") return zh ? `一年跟踪差 ${signedPoints(fact.value)} pp` : `1-year tracking difference ${signedPoints(fact.value)} pp`;
  return zh ? `浮亏 ${percent(Math.abs(fact.value), false, 0)}` : `${percent(fact.value, true, 0)} vs cost`;
}

function FlaggedReading({ facts, kinds, label, value, className, basis, status }: {
  facts: AttentionFact[];
  kinds: AttentionFact["kind"][];
  label: string;
  value: string;
  className?: string;
  basis?: string;
  status?: string;
}) {
  const { locale } = useLocale();
  const matched = facts.filter(fact => kinds.includes(fact.kind));
  const flag = matched.length > 0 && <i className="mx-ledger-flag mr-mx-xs inline-block size-mx-xs rounded-[50%] bg-loss align-[0.1em] data-[tone=warning]:bg-warning phone-viewport:[.mx-ledger-item_&:not(.mx-ledger-etf_*)]:mr-0 phone-viewport:[.mx-ledger-etf_&]:mr-[4px]"
    data-tone={matched.some(fact => fact.kind === "loss") ? "down" : "warning"} aria-hidden="true" />;
  const result = <span className={className}>{value}</span>;
  if (!matched.length && !basis) return result;
  return <Help label={label} triggerLabel={[label, value, status].filter(Boolean).join(" · ")}
    triggerContent={<>{flag}{result}{status && <Badge tone="warn" className="mx-ledger-tracking-status">{status}</Badge>}</>}>
    {matched.length > 0 && <p>{matched.map(fact => factText(fact, locale === "zh")).join(" · ")}</p>}
    {basis && <p>{basis}</p>}
  </Help>;
}

function figures(row: LedgerRow, t: Copy, when: EvidenceTime) {
  const tracking = row.fund ? trackingDisplay(row.etf, t, when, true) : undefined;
  const hasTracking = row.etf?.tracking.differencePp != null && row.etf.tracking.state !== "incomparable";
  return {
    day: row.dayClosed ? <ClosedMarket /> : <span className={changeClass(row.day, 2)}>{percent(row.day, true, 2)}</span>,
    pnl: <FlaggedReading facts={row.facts} kinds={["loss"]} label={t("浮动盈亏", "Unrealised P&L")}
      value={percent(row.pnl, true, 1)} className={changeClass(row.pnl, 1)} />,
    score: <FlaggedReading facts={row.facts} kinds={["score", "rsi"]} label={t("技术评分", "Technical score")}
      value={String(row.score ?? "—")} />,
    tracking: tracking && <span className="mx-ledger-etf whitespace-nowrap has-[.mx-ledger-tracking-status]:[&_.tm-reading-trigger]:[max-inline-size:100%] has-[.mx-ledger-tracking-status]:[&_.tm-reading-trigger]:flex-wrap has-[.mx-ledger-tracking-status]:[&_.tm-reading-trigger]:justify-end phone-viewport:has-[.mx-ledger-tracking-status]:[&_.tm-reading-trigger]:justify-start">
      <FlaggedReading facts={row.facts} kinds={["tracking"]} label={t("一年跟踪差", "1-year tracking difference")}
        value={hasTracking ? tracking.display : "—"} basis={tracking.description} status={tracking.status} />
    </span>,
    upside: <FlaggedReading facts={row.facts} kinds={["upside"]} label={t("模型空间", "Model upside")}
      value={percent(row.upside, true, 0)}
      basis={row.baselineId ? t("已保存基准 · 五年中性估值", "Saved baseline · five-year base value") : undefined} />,
  };
}

function LedgerColumns() {
  return <colgroup>
    <col />
    <col className="mx-ledger-figure-column w-(--mx-ledger-figure-width)" />
    <col className="mx-ledger-day-column w-[calc(var(--mx-ledger-figure-width)+var(--mx-ledger-day-extra,12px))]" />
    <col span={3} className="mx-ledger-figure-column w-(--mx-ledger-figure-width)" />
  </colgroup>;
}

export function OverviewHoldings({
  holdings, technical, valuations, runId, brokerAsOf, account, pendingRows, pendingHeight, pendingWidth,
  waiting = false, failed = false, error, retry, showDataStatusLink, refreshFailure,
}: {
  holdings?: Holding[];
  technical?: DashboardLens["technical"];
  valuations?: DashboardLens["valuations"];
  runId?: string;
  brokerAsOf?: string | null;
  account: string;
  pendingRows?: LedgerRows;
  pendingHeight?: number;
  pendingWidth?: LedgerWidth;
  waiting?: boolean;
  failed?: boolean;
  error?: unknown;
  retry?: () => unknown;
  showDataStatusLink?: boolean;
  refreshFailure?: { updatedAt: number; retry: () => unknown };
}) {
  const t = useCopy();
  const when = useEvidenceTime();
  const { locale } = useLocale();
  const { today, now } = useCurrentDay();
  const palette = useAllocationChartColours();
  const ledgerId = useId();
  const [focus, setFocus] = useState<Focus | null>(null);
  const items = useMemo(() => holdings ?? [], [holdings]);
  const portfolio = useQuery({ ...etfPortfolioQuery(runId ?? "", account), enabled: Boolean(runId && items.some((row) => row.isFund)) });
  const etfs = runId && portfolio.data?.runId === runId ? portfolio.data?.funds : undefined;
  const ledger = useMemo(
    () => holdingsLedger({ holdings: items, technical, valuations, etfs, signals: holdingSignals({ holdings: items, technical, valuations, etfs }) }),
    [items, technical, valuations, etfs],
  );
  const state = overviewHoldingsState({
    waiting,
    hasData: holdings !== undefined,
    isError: failed,
    count: ledger.count,
  });
  const dayLabel = (date: string | null) => (!date || date === today ? t("今日", "Today") : formatCalendarDate(date, locale, now));
  const weightLabel = t("占比", "Weight");
  const holdingsLabel = t("持仓", "Holdings");
  const day = dayLabel(ledger.columnDay);
  const groupLabel = (kind: LedgerGroup["kind"]) => kind === "funds" ? t("基金", "Funds") : t("股票", "Stocks");
  const restLabel = locale === "zh" ? `其余 ${ledger.rest.count} 只` : `${ledger.rest.count} more`;
  const countLabel = locale === "zh" ? `${ledger.count} 只` : `${ledger.count} ${ledger.count === 1 ? "holding" : "holdings"}`;
  // A neutral row lights the shared segment; the centre still names the row and its own weight.
  const segmentOf = (row: LedgerRow) => (row.colour === null ? REST : row.ticker);
  const rowFocus = (row: LedgerRow): Focus => ({ segment: segmentOf(row), label: row.ticker, weight: row.weight });
  const lit = (row: LedgerRow) => (focus?.segment === segmentOf(row) ? "" : undefined);
  const dot = (row: LedgerRow) => (
    <i className={ledgerDot} aria-hidden="true" data-rest={row.colour === null ? "" : undefined}
      style={row.colour === null ? undefined : ({ "--mx-dot": palette[row.colour] } as CSSProperties)} />
  );
  const pointer = (next: Focus) => ({ onPointerEnter: () => setFocus(next), onPointerLeave: () => setFocus(null) });
  const keys = (next: Focus) => ({ onFocus: () => setFocus(next), onBlur: () => setFocus(null) });
  // A row opens what its holding's link opens; the link stays the one control for keys and new tabs. Portalled
  // content such as the security preview bubbles through the row in React without being inside it.
  const open = (event: MouseEvent<HTMLTableRowElement>) => {
    if (!event.currentTarget.contains(event.target as Node)) return;
    if ((event.target as HTMLElement).closest("a, button") || window.getSelection()?.toString()) return;
    event.currentTarget.querySelector<HTMLAnchorElement>("a.mx-ledger-link")?.click();
  };
  return (
    <Panel
      className="mx-overview-holdings @container/holdings-ledger [&_.mx-company-logo_img]:p-[3px] [&>.mx-panel-heading]:flex-row [&>.mx-panel-heading]:flex-wrap phone:[&>.mx-panel-heading]:mb-[20px] phone:[&>.mx-panel-heading]:items-start phone:[&>.mx-panel-heading]:gap-[12px] phone-viewport:[&>.mx-panel-heading]:items-center"
      title={holdingsLabel}
      help={locale === "zh"
        ? `占比按已投资市值计算，不含现金。最多标记 ${SIGNAL_LIMIT} 只持仓；每只显示所有触及阈值的读数。红色：浮亏 ≥ ${percent(-THRESHOLD.loss, false, 0)}。黄色：技术评分 ≤ ${THRESHOLD.score}、RSI ≥ ${THRESHOLD.rsiHigh} 或 ≤ ${THRESHOLD.rsiLow}、模型空间 ≤ ${percent(THRESHOLD.upside, true, 0)}。基金的一年跟踪差可比且在有效期内，≤ ${signedPoints(THRESHOLD.trackingPp)} 个百分点时标记。“未更新”标记表示跟踪差已过期或日期未验证。`
        : `Weights exclude cash. Up to ${SIGNAL_LIMIT} holdings are flagged. Each shows every reading that crossed a threshold. Red: a loss of ${percent(-THRESHOLD.loss, false, 0)} or more against cost. Amber: technical score ≤ ${THRESHOLD.score}, RSI ≥ ${THRESHOLD.rsiHigh} or ≤ ${THRESHOLD.rsiLow}, model upside ≤ ${percent(THRESHOLD.upside, true, 0)}. Amber also marks a fresh, comparable 1-year fund tracking difference ≤ ${signedPoints(THRESHOLD.trackingPp)} pp. The Stale badge marks tracking figures with stale or unverified dates.`}
      action={<div className={freshnessGroupClass}>
        {(state === "ready" || state === "empty") && refreshFailure && <UpdateFailure {...refreshFailure} />}
        <TextLink href="/holdings?view=lookthrough" className={state === "pending" ? "invisible" : undefined}>{t("穿透", "Look-through")}</TextLink>
      </div>}
    >
      {state === "pending" ? (
        <LedgerPlaceholder rows={pendingRows} savedHeight={pendingHeight} savedWidth={pendingWidth} />
      ) : state === "error" ? (
        <QueryError error={error} retry={retry} showDataStatusLink={showDataStatusLink} />
      ) : state === "empty" ? (
        <Empty title={t("还没有持仓", "No holdings yet")} />
      ) : (
        <div className={ledgerLayout}>
          <Donut ledger={ledger} palette={palette} focus={focus} setFocus={setFocus} restLabel={restLabel}
            countLabel={countLabel}
            title={locale === "zh" ? countLabel : <>{ledger.count}<small className="ms-1 text-[13px] font-medium tracking-normal text-muted-foreground">{ledger.count === 1 ? "holding" : "holdings"}</small></>} />
          <Table label={t("持仓配置", "Holdings allocation")} className={ledgerTable} containerProps={{ className: "tm-table-wide" }}>
            <LedgerColumns />
            {ledger.groups.map(({ kind, rows }) => {
              const groupId = ledgerId + "-" + kind;
              const columns = readingColumns(kind, t, day);
              return <TableBody key={kind} data-asset-class={kind}>
                <TableRow className={ledgerHead}>
                  <TableHead scope="col" id={groupId}>{groupLabel(kind)}</TableHead>
                  <TableHead scope="col" id={groupId + "-weight"}>{weightLabel}</TableHead>
                  {columns.map((column) => <TableHead scope="col" key={column.key} id={groupId + "-" + column.key}>{column.label}</TableHead>)}
                </TableRow>
                {rows.map((row, index) => {
                  const cells = figures(row, t, when);
                  const rowId = groupId + "-row-" + index;
                  const headers = (column: string) => rowId + " " + groupId + "-" + column;
                  return (
                    <TableRow className={ledgerRow} key={row.ticker} {...pointer(rowFocus(row))} onClick={open} data-focus={lit(row)}>
                      <TableHead scope="row" id={rowId} headers={groupId}>
                        <Link className={ledgerLink} href={row.href} {...keys(rowFocus(row))}>
                          {dot(row)}
                          <SecurityPeek ticker={row.ticker} position={{ valueGbp: row.value, weightPct: row.weight }}
                            session={{
                              label: !ledger.columnDay || (row.dayDate ?? ledger.columnDay) === today
                                ? t("今日涨跌", "Today’s move") : dayLabel(row.dayDate ?? ledger.columnDay),
                              share: row.day, closed: row.dayClosed, price: row.quotePrice, currency: row.quoteCurrency, asOf: brokerAsOf,
                            }}>
                            <Instrument ticker={row.ticker} name={row.name} isin={row.isin} small />
                          </SecurityPeek>
                        </Link>
                      </TableHead>
                      <TableCell headers={headers("weight")}>{percent(row.weight)}</TableCell>
                      {columns.map(({ key }) => <TableCell key={key} className={key === "day" ? "mx-ledger-day" : undefined} headers={headers(key)}>
                        {key === "day" && row.dayDate && <span className={ledgerDate}><Tag tone="warn">{dayLabel(row.dayDate)}</Tag></span>}
                        {cells[key]}
                      </TableCell>)}
                    </TableRow>
                  );
                })}
              </TableBody>;
            })}
          </Table>
          {/* Phones keep name and weight above the figures; each group introduces its own columns. */}
          <div className={"mx-ledger-list " + compactTableClass}>
            {ledger.groups.map(({ kind, rows }) => {
              const headingId = ledgerId + "-phone-" + kind;
              const columns = readingColumns(kind, t, day);
              return <section key={kind} className={ledgerPhoneGroup} aria-labelledby={headingId} data-asset-class={kind}>
                <div className={ledgerListHeading}>
                  <h3 id={headingId}>{groupLabel(kind)}</h3>
                  <span aria-hidden="true">{weightLabel}</span>
                </div>
                <div className={ledgerListHead} aria-hidden="true">
                  {columns.map((column) => <span key={column.key}>{column.short}</span>)}
                </div>
                <ol role="list" className={ledgerList}>
                  {rows.map((row) => {
                    const cells = figures(row, t, when);
                    return (
                      <li className={ledgerItem} key={row.ticker}>
                          <Link className={ledgerItemHead} href={row.href} {...keys(rowFocus(row))}>
                            {dot(row)}
                            <Instrument ticker={row.ticker} name={row.name} isin={row.isin} small />
                            <strong><span className="sr-only">{weightLabel} </span>{percent(row.weight)}</strong>
                          </Link>
                          <dl className={ledgerReadings}>
                            {columns.map(({ key, label }) => <div key={key}>
                              <dt className="sr-only">{key === "day" ? dayLabel(row.dayDate ?? ledger.columnDay) : label}</dt>
                              <dd className={ledgerReading}>
                                {key === "day" && row.dayDate && <Tag tone="warn">{dayLabel(row.dayDate)}</Tag>}
                                {cells[key]}
                              </dd>
                            </div>)}
                          </dl>
                      </li>
                    );
                  })}
                </ol>
              </section>;
            })}
          </div>
        </div>
      )}
    </Panel>
  );
}

function LedgerPlaceholder({ rows, savedHeight, savedWidth }: { rows?: LedgerRows; savedHeight?: number; savedWidth?: LedgerWidth }) {
  const { locale } = useLocale();
  const placeholder = useRef<HTMLDivElement>(null);
  const probe = useRef<HTMLDivElement>(null);
  const stocks = rows?.stocks;
  const funds = rows?.funds;
  const dateTagged = rows?.dateTagged;
  const [currentWidth, setCurrentWidth] = useState<LedgerWidth>();
  const height = !dateTagged || savedWidth && savedWidth === currentWidth ? savedHeight : undefined;
  useLayoutEffect(() => {
    const node = placeholder.current;
    const sample = probe.current;
    if (!node || !sample || typeof ResizeObserver !== "function") return;
    return observeLedgerReservation(sample, node.style, "--mx-ledger-fallback",
      { stocks: stocks ?? 5, funds: funds ?? 0, dateTagged }, locale, undefined, () => {
        const width = ledgerWidthClass(sample);
        setCurrentWidth(width);
        return savedHeight !== undefined && !!savedWidth && savedWidth === width;
      });
  }, [stocks, funds, dateTagged, savedHeight, savedWidth, locale]);
  const count = rows && rows.stocks + rows.funds;
  const groups = rows && Number(rows.stocks > 0) + Number(rows.funds > 0);
  if (count === 0) return <Skeleton className={ledgerRowsPlaceholder} style={{ height }} />;
  return <div ref={placeholder} className={cn(ledgerLayout, ledgerPending)} aria-hidden="true" data-measured={height !== undefined || undefined}
    style={{ height, "--mx-ledger-rows": count, "--mx-ledger-groups": groups } as CSSProperties}>
    <div className={ledgerChart}><Skeleton className={cn(ledgerDonut, "mx-ledger-donut-placeholder rounded-[50%] bg-[radial-gradient(circle_closest-side,transparent_62%,var(--mx-placeholder)_63%)]")} /></div>
    <Skeleton className={ledgerRowsPlaceholder} />
    {(height === undefined || !!dateTagged) && <div ref={probe} className="mx-ledger-probe invisible pointer-events-none absolute inset-x-0 top-0 bottom-auto col-[-2/-1] row-start-1 [block-size:0] overflow-hidden">
      <LedgerSizingSample />
      <span data-ledger-probe-ready="" hidden />
    </div>}
  </div>;
}

// The middle row measures the date badge without a group-end border.
function LedgerSizingSample() {
  const kinds = ["stocks", "funds"] as const;
  const samples = [false, true, false];
  const instrument = <span className={instrumentClass + " mx-instrument-small"}>
    <span className={monogramClass} /><span><strong>0</strong><span className={instrumentNameClass}>0</span></span>
  </span>;
  return <>
    {["single", "both"].map(sample => <Table key={sample} className={ledgerTable} containerProps={{ className: "tm-table-wide" }} data-probe-table={sample}>
      <LedgerColumns />
      {kinds.slice(0, sample === "both" ? 2 : 1).map(kind => <TableBody key={kind}>
        <TableRow className={ledgerHead}>{Array.from({ length: 6 }, (_, index) => <TableHead scope="row" key={index}>0</TableHead>)}</TableRow>
        {samples.map((tagged, index) => <TableRow key={index} className={ledgerRow} data-probe-tagged={tagged || undefined}>
          <TableHead scope="row"><span className={ledgerLink}><i className={ledgerDot} />{instrument}</span></TableHead>
          <TableCell>0</TableCell>
          <TableCell className="mx-ledger-day">{tagged && <span className={ledgerDate}><Tag tone="warn">19 Nov</Tag></span>}<span>+1.00%</span></TableCell>
          {Array.from({ length: 3 }, (_, cell) => <TableCell key={cell}>0</TableCell>)}
        </TableRow>)}
      </TableBody>)}
    </Table>)}
    {(["en", "zh"] as const).map(locale => {
      const t = (zh: string, en: string) => locale === "zh" ? zh : en;
      return <div key={locale} className={"mx-ledger-list " + compactTableClass} data-probe-phone={locale} lang={locale}>
        {kinds.map(kind => <div key={kind} className={ledgerPhoneGroup} data-asset-class={kind}>
          <div className={ledgerListHeading}>
            <span className="mx-ledger-group-name">{kind === "funds" ? t("基金", "Funds") : t("股票", "Stocks")}</span>
            <span>{t("占比", "Weight")}</span>
          </div>
          <div className={ledgerListHead}>
            {readingColumns(kind, t, t("今日", "Today")).map(column => <span key={column.key}>{column.short}</span>)}
          </div>
          <ol role="list" className={ledgerList}>{samples.map((tagged, index) => <li key={index} className={ledgerItem} data-probe-tagged={tagged || undefined}>
            <span className={ledgerItemHead}><i className={ledgerDot} />{instrument}<strong>0</strong></span>
            <dl className={ledgerReadings}>
              <div><dt className="sr-only">0</dt><dd className={ledgerReading}>
                {tagged && <Tag tone="warn">{t("11月19日", "19 Nov")}</Tag>}<span>+1.00%</span>
              </dd></div>
              {Array.from({ length: 3 }, (_, cell) => <div key={cell}><dt className="sr-only">0</dt><dd className={ledgerReading}>0</dd></div>)}
            </dl>
          </li>)}</ol>
        </div>)}
      </div>;
    })}
  </>;
}

function Donut({ ledger, palette, focus, setFocus, title, countLabel, restLabel }: {
  ledger: HoldingsLedger;
  palette: readonly string[];
  focus: Focus | null;
  setFocus: (focus: Focus | null) => void;
  title: ReactNode;
  countLabel: string;
  restLabel: string;
}) {
  const t = useCopy();
  const segments = [
    ...ledger.rows.flatMap((row) => row.colour === null ? [] : [{ key: row.ticker, label: row.ticker, weight: row.weight, colour: palette[row.colour] }]),
    ...(ledger.rest.weight > 0 ? [{ key: REST, label: restLabel, weight: ledger.rest.weight, colour: undefined }] : []),
  ].filter((segment) => segment.weight > 0);
  const total = segments.reduce((sum, segment) => sum + segment.weight, 0);
  let angle = 0;
  const paths = segments.map((segment) => {
    const size = total > 0 ? (segment.weight / total) * Math.PI * 2 : 0;
    const start = angle;
    angle += size;
    // A lone segment closes the ring in two halves; otherwise each segment gives up half a seam at both ends.
    const seam = segments.length > 1 && size > SEAM * 2 ? SEAM / 2 : 0;
    const d = segments.length === 1 ? arc(0, Math.PI) + arc(Math.PI, Math.PI * 2) : arc(start + seam, start + size - seam);
    return { ...segment, d };
  });
  const spoken = countLabel + t("，", ", ") + currency(ledger.total) + t("：", ": ")
    + segments.map((segment) => segment.label + " " + percent(segment.weight)).join(t("，", ", "));
  return (
    <div className={ledgerChart}>
      <div className={ledgerDonut} role="img" aria-label={t("持仓分布，", "Allocation, ") + spoken}>
        <svg className="block size-full [&[data-focus]_path[data-current]]:stroke-foreground [&[data-focus]_path[data-current]]:stroke-[2px]" viewBox="0 0 200 200" data-focus={focus ? "" : undefined} aria-hidden="true">
          {paths.map((segment) => (
            <path key={segment.key} d={segment.d}
              className="fill-(--mx-dot) data-rest:fill-allocation-rest data-rest:stroke-muted-foreground data-rest:stroke-[1px] motion-reduce:[transition:none]"
              data-rest={segment.colour ? undefined : ""}
              data-current={focus?.segment === segment.key ? "" : undefined}
              style={segment.colour ? ({ "--mx-dot": segment.colour } as CSSProperties) : undefined}
              onPointerEnter={() => setFocus({ segment: segment.key, label: segment.label, weight: segment.weight })}
              onPointerLeave={() => setFocus(null)} />
          ))}
        </svg>
        <div className="mx-ledger-centre pointer-events-none absolute inset-0 flex flex-col items-center justify-center gap-0.5 text-center" aria-hidden="true">
          <strong className="max-w-[120px] truncate text-2xl leading-tight font-semibold tracking-[-0.02em]">{focus ? focus.label : title}</strong>
          <span className="text-[13px] text-muted-foreground tabular-nums">{focus ? percent(focus.weight) : currency(ledger.total)}</span>
        </div>
      </div>
    </div>
  );
}
