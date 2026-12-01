"use client";

import { metricGridClass, toolbarClass } from "@/ui/workspace-primitives";
import { compactTableClass, tableModeProbeClass, tableVariantsClass, compactHoldingsClass } from "@/components/ui/table-styles";
import { freshnessGroupClass } from "./read-styles";
import { Card } from "@/components/ui/card";
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from "@/components/ui/table";
import { WorkspaceSheet } from "./overlay";
import { SearchInput } from "@/components/ui/search-input";
import { useAssistantPageContext } from "./assistant/context";
import { Checkbox } from "@/components/ui/checkbox";
import { ArrowDown, Search } from "lucide-react";
import { useId, useMemo, useRef, useState } from "react";
import { holdingFocusClass, holdingRowValueClass, mobileHoldingClass } from "./holdings-styles";
import { useCompactRecords } from "./holdings-layout";
import { Button, CloseButton } from "@/components/ui/button";
import { useAllocationChartColours } from "@/ui/charts/palette";
import { usePublicationFailure } from "@/ui/publication-provider";
import { useDashboardLens } from "@/lib/dashboard-lenses";
import type { Holding } from "@/lib/types";
import { quoteValue } from "./financial-values";
import { useLocale } from "@/components/locale-provider";
import { formatCalendarDate, formatDateTime } from "@/ui/formatters";
import { compareHoldings, dayChangeColumn, holdingSort, holdingSortDirection, type HoldingSort } from "./holdings-data";
import { ClosedMarket } from "./closed-market";
import { useCurrentDay } from "./current-day";
import { currency, number, percent, tone } from "@/workspace/data";
import { signedPounds } from "./day-drivers";
import {
  Empty,
  Freshness,
  Help,
  Instrument,
  Metric,
  metricNoteClass,
  Page,
  Panel,
  Pending,
  QueryError,
  QueryReadStatus,
  StatusMessage,
  TabPanel,
  Tabs,
  TabsScope,
  Tag,
  Tip,
  UpdateFailure,
  useCopy,
} from "./foundation";
import { Lookthrough } from "./look-through";
import { HoldingDetail } from "./holding-detail";
import { holdingPeekQuote, holdingPositionAsOf, holdingQuantityUnit, holdingWeightBasis } from "./holding-detail-data";
import { useRouteState } from "./route-state";
import { SecurityPeek } from "./security-peek";
import { accountName, useWorkspaceProfile } from "./profile";
import { SelectPicker } from "./picker";

export function HoldingsWorkspace() {
  const t = useCopy();
  const { params, update } = useRouteState();
  const view =
    params.get("view") === "lookthrough" ? "lookthrough" : "positions";
  return (
    <Page title={t("持仓", "Holdings")}>
      <TabsScope value={view} onChange={(v) => update({ view: v === "positions" ? null : v })}>
      <Tabs
        label={t("持仓视图", "Holdings view")}
        value={view}
        options={[
          { value: "positions", label: t("直接持仓", "Direct holdings") },
          {
            value: "lookthrough",
            label: t("穿透", "Look-through"),
          },
        ]}
      />
      <TabPanel value={view}>
      {view === "positions" ? <Positions /> : <Lookthrough />}
      </TabPanel>
      </TabsScope>
    </Page>
  );
}
function Positions() {
  const t = useCopy();
  const [barColour] = useAllocationChartColours();
  const { locale, timeZone } = useLocale();
  const { data: profile } = useWorkspaceProfile();
  const { params, update } = useRouteState();
  const cited = params.get("evidence") && params.get("snapshotId") || undefined;
  const account = ["A", "B"].includes(params.get("account") ?? "")
    ? params.get("account")!
    : "all";
  const query = useDashboardLens("holdings-positions",cited && (account === "A" || account === "B") ? account : undefined,true,cited ? {detail:"summary"} : undefined,cited);
  const publicationFailure = usePublicationFailure(query.dataUpdatedAt);
  const failure = query.isRefetchError ? { updatedAt: query.dataUpdatedAt, retry: query.refetch } : publicationFailure;
  const search = params.get("q") ?? "";
  const searchInput = useRef<HTMLInputElement>(null);
  const weightBasisId = useId();
  const requestedSort = holdingSort(params.get("positionSort"));
  const detailTrigger = useRef<HTMLButtonElement>(null);
  const [selected, setSelected] = useState<{ holding: Holding; runId?: string; positionAsOf?: string | null; scope: string } | null>(null);
  const positionData = query.data;
  const focusedHolding = selected?.scope === account ? selected : null;
  const displayedAccount = focusedHolding?.holding.account ?? account;
  useAssistantPageContext({
    page: "holdings",
    scope: displayedAccount === "A" ? "invest" : displayedAccount === "B" ? "isa" : "broker_total",
    ticker: focusedHolding?.holding.ticker,
    snapshotId: focusedHolding?.runId ?? positionData?.runId,
  });
  const [limit, setLimit] = useState(20);
  const [detailed, setDetailed] = useState(true);
  const [sortStatus, setSortStatus] = useState("");
  const [hasSearched, setHasSearched] = useState(false);
  const [recordProbe, setRecordProbe] = useState<HTMLSpanElement | null>(null);
  const compactRecords = useCompactRecords(recordProbe);
  const { today, now } = useCurrentDay();
  const scoped = useMemo(
    () =>
      (positionData?.holdings ?? []).filter(
        (h) => account === "all" || h.account === account,
      ),
    [positionData, account],
  );
  // The day column appears when a position has a reading or a known closure.
  const hasDay = scoped.some((h) => h.dayChangeGbp != null || h.dayChangeClosedOn);
  const sort = requestedSort === "day" && !hasDay ? "value" : requestedSort;
  const direction = holdingSortDirection(sort, params.get("direction"));
  const ascending = direction === "asc";
  const matching = search.toLowerCase().trim();
  const searchable = useMemo(() => scoped.map((holding) => ({
    holding,
    text: (holding.ticker + " " + holding.name).toLowerCase(),
  })), [scoped]);
  const rows = searchable.filter(({ text }) => text.includes(matching))
    .map(({ holding }) => holding)
    .sort((a, b) => compareHoldings(a, b, sort, direction));
  const visibleRows = rows.slice(0, limit);
  const noMatches = t("没有匹配的持仓", "No matching holdings");
  const weightBasis = holdingWeightBasis(locale);
  const quantityLabel = (holding: Holding) =>
    number(holding.quantity, 4) + " " + holdingQuantityUnit(holding.isFund, locale, holding.quantity);

  function clearSearch() {
    setHasSearched(true);
    setLimit(20);
    update({ q: null });
    searchInput.current?.focus({ preventScroll: true });
  }
  const positionStamp = (holding: Holding) => holdingPositionAsOf(holding, positionData);
  const snapshotBasis = (holding: Holding) => {
    const at = positionStamp(holding);
    const className = "mx-holding-quote-basis block text-muted-foreground tabular-nums" +
      (compactRecords ? " [font-size:inherit]" : " whitespace-normal");
    return <small className={className}>{t("券商快照", "Broker snapshot")} · {at
      ? <time dateTime={at}>{formatDateTime(at, locale, timeZone, now)}</time>
      : t("时间未提供", "Time unavailable")}</small>;
  };
  function selectHolding(holding: Holding, trigger: HTMLButtonElement) {
    detailTrigger.current = trigger;
    // Keep the timestamp paired with the figures even if the lens refreshes with the drawer open.
    const positionAsOf = positionStamp(holding);
    setSelected({ holding, positionAsOf, runId: positionData?.runId, scope: account });
  }
  // Totals come from the broker's account summaries, matching Overview; positions are the fallback.
  const summary = account === "all" ? null : query.data?.accounts?.find((item) => item.code === account);
  const invested = ((cited || account === "all") ? query.data?.totalInvestedGbp : summary?.investedGbp)
    ?? scoped.reduce((sum, h) => sum + h.currentValueGbp, 0);
  const pnl = ((cited || account === "all") ? query.data?.totalUnrealizedPnlGbp : summary?.unrealizedPnlGbp)
    ?? scoped.reduce((sum, h) => sum + h.pnlGbp, 0);
  // Weight bars compare positions with each other: the largest fills the track.
  const largestAllocation = Math.max(0, ...scoped.map((h) => h.allocationPct));
  const dayLabel = (date?: string | null) =>
    !date || date === today ? t("今日", "Today") : formatCalendarDate(date, locale, now);
  // An account still on Friday is never called today beside one already on Monday.
  const { latest: columnDay, earlier } = dayChangeColumn(scoped);
  const columnLabel = dayLabel(columnDay);
  const otherDay = (h: Holding) =>
    earlier(h) ? dayLabel(earlier(h)) : null;
  const sortLabels: Record<HoldingSort, string> = {
    ticker: t("名称", "Name"),
    value: t("市值", "Market value"),
    day: columnLabel,
    pnl: t("浮动盈亏", "Unrealised P&L"),
    allocation: t("占比", "Weight"),
  };
  const sortChoices = {
    value: [t("市值从大到小", "Largest value"), t("市值从小到大", "Smallest value")],
    day: [columnLabel + t("涨幅最大", " · largest rise"), columnLabel + t("跌幅最大", " · largest fall")],
    pnl: [t("盈亏从高到低", "Highest P&L"), t("盈亏从低到高", "Lowest P&L")],
    allocation: [t("权重从大到小", "Largest weight"), t("权重从小到大", "Smallest weight")],
    ticker: [t("代码 Z–A", "Ticker Z–A"), t("代码 A–Z", "Ticker A–Z")],
  };
  const phoneSortChoices = (["value", ...(hasDay ? ["day"] : []), "pnl", "allocation", "ticker"] as HoldingSort[])
    .flatMap((key) => {
      const [descendingLabel, ascendingLabel] = sortChoices[key];
      const descendingOption = { value: key + ":desc", label: descendingLabel };
      const ascendingOption = { value: key + ":asc", label: ascendingLabel };
      return key === "ticker" ? [ascendingOption, descendingOption] : [descendingOption, ascendingOption];
    });

  function changeSort(key: HoldingSort, nextDirection: "asc" | "desc") {
    if (sort === key && direction === nextDirection) return;
    update({ positionSort: key, direction: nextDirection });
    const order = sortChoices[key][nextDirection === "asc" ? 1 : 0];
    setSortStatus(t("已排序：", "Sorted by ") + order + t("，", ", ") + rows.length + t(" 条持仓", " holdings"));
  }

  function sortHeading(key: HoldingSort, numeric = false) {
    const control = <Button type="button" className={`w-full px-2 text-muted-foreground ${numeric ? "justify-end" : "justify-start"}`} variant="ghost" size="table"
        aria-describedby={key === "allocation" ? weightBasisId : undefined}
        onClick={() => changeSort(key, sort === key ? (ascending ? "desc" : "asc") : holdingSortDirection(key, null))}>
        {sortLabels[key]}
        {sort === key && <ArrowDown aria-hidden="true" size={16} className={"-mx-[2px] shrink-0" + (ascending ? " rotate-180" : "")} />}
      </Button>;
    return <TableHead scope="col" className={"p-[4px]" + (numeric ? " mx-align-right" : "")}
      aria-sort={sort === key ? (ascending ? "ascending" : "descending") : undefined}>
      {key === "allocation"
        ? <Tip label={weightBasis} describes={false} decorative>{control}</Tip>
        : control}
    </TableHead>;
  }
  if (cited && query.isError) return <Empty title={t("引用的数据版本暂不可用","Cited publication unavailable")} />;
  return (
    <>
          <Card as="div" className="mx-holdings-summary phone-viewport:border-transparent phone-viewport:bg-transparent">
            <div className={toolbarClass + " mb-[24px] phone-viewport:mb-(--mx-space-heading) phone-viewport:items-center phone-viewport:gap-(--mx-space-group)"}>
              <SelectPicker
                aria-label={t("选择账户", "Choose account")}
                intrinsic
                value={account}
                onChange={(v) => {
                  setLimit(20);
                  update({ account: v === "all" ? null : v });
                }}
                options={[
                  {
                    value: "all",
                    label: t("全部投资账户", "All investment accounts"),
                  },
                  { value: "A", label: accountName(profile, "A") },
                  { value: "B", label: accountName(profile, "B") },
                ]}
              />
              <span className={freshnessGroupClass}>
                <Freshness date={summary?.asOf ?? query.data?.brokerAsOf} />
                {failure && <UpdateFailure {...failure} />}
              </span>
            </div>
            {!query.data ? <Pending shape="summary" height={68} quiet />
              : <div className={[
                metricGridClass + " mx-metric-lead phone-viewport:flex phone-viewport:flex-wrap phone-viewport:gap-(--mx-space-group)",
                "phone-viewport:[&>.mx-metric]:flex-[1_1_0] phone-viewport:[&>.mx-metric]:[max-inline-size:100%]",
                "phone-viewport:[&>.mx-metric:first-child]:grow-[1.3] phone-viewport:[&>.mx-metric:first-child_.mx-number]:text-(length:--mx-text-figure)",
                "phone-viewport:[&_.mx-number-value]:inline-block phone-viewport:[&_.mx-number-value]:[inline-size:max-content] phone-viewport:[&_.mx-number-value]:[max-inline-size:100%] phone-viewport:[&_.mx-number-value]:break-all",
              ].join(" ")}>
              <Metric
                label={t("已投资市值", "Invested value")}
                value={currency(invested, "GBP", 2)}
              />
              <Metric
                label={t("浮动盈亏", "Unrealised P&L")}
                value={currency(pnl, "GBP", 2)}
                tone={tone(pnl)}
              />
              <Metric
                label={t("盈利持仓", "Profitable holdings")}
                value={`${scoped.filter((h) => h.pnlGbp > 0).length} / ${scoped.length}`}
              />
            </div>}
          </Card>
          <Panel className={"mx-holdings-list " + tableVariantsClass}>
            <span className={tableModeProbeClass} ref={setRecordProbe} aria-hidden="true" />
            <span className="sr-only" id={weightBasisId}>{weightBasis}</span>
            <div className={toolbarClass + " mb-[22px] phone-viewport:mb-(--mx-space-heading)"}>
              <SearchInput
                className="mx-search-input w-[260px] max-w-full phone-viewport:w-full"
                ref={searchInput}
                aria-label={t("筛选持仓", "Filter holdings")}
                placeholder={t("筛选持仓…", "Filter holdings…")}
                leading={<Search aria-hidden="true" size={18} />}
                value={search}
                onChange={(e) => {
                  setHasSearched(true);
                  setLimit(20);
                  update({ q: e.currentTarget.value || null });
                }}
                trailing={
                  search && (
                    <CloseButton
                      aria-label={t("清除搜索", "Clear search")}
                      onClick={clearSearch}
                    />
                  )
                }
              />
              <div className="flex flex-wrap items-center gap-mx-sm">
                <Checkbox
                  label={compactRecords ? t("成本与报价", "Cost & quote") : t("成本与汇率", "Cost & FX")}
                  checked={detailed}
                  onCheckedChange={(checked) => setDetailed(checked)}
                />
                {search && (
                  <span className={metricNoteClass}>
                    {rows.length} / {scoped.length}
                  </span>
                )}
                {/* Phones sort here; the desktop table sorts from its headers. */}
                <SelectPicker
                  className="hidden phone-viewport:block [@container_record-table_(max-width:32rem)]:block"
                  aria-label={t("持仓排序", "Sort holdings")}
                  style={{ width: 155 }}
                  options={phoneSortChoices}
                  value={sort + ":" + direction}
                  onChange={(value) => {
                    if (!value) return;
                    const [key, order] = value.split(":");
                    changeSort(holdingSort(key), order === "asc" ? "asc" : "desc");
                  }}
                />
                {compactRecords && <Help label={t("占比", "Weight")}>
                  <p>{weightBasis}</p>
                </Help>}
              </div>
            </div>
            <p role="status" className="sr-only">{sortStatus}</p>
            <StatusMessage message={positionData && (search || hasSearched)
              ? rows.length || !search
                ? rows.length + " / " + scoped.length + t(" 条持仓", " holdings")
                : noMatches
              : undefined} />
            <QueryReadStatus key={cited ?? "live"} failed={!positionData && query.isError}
              refreshFailed={!!failure?.updatedAt} ready={!!positionData} error={query.error} />
            {query.isPending ? (
              <Pending shape="holdings" label={t("正在读取持仓…", "Loading holdings…")} />
            ) : !query.data ? (
              <QueryError retry={query.refetch} error={query.error} />
            ) : rows.length ? (
              <>
                {!compactRecords ? <Table containerProps={{ className: "mx-table-wrap mx-desktop-holdings tm-table-wide mx-holdings-active print:block" }} label={t("直接持仓", "Direct holdings")} className="mx-table">
                  <TableHeader>
                    <TableRow>
                      {sortHeading("ticker")}
                      {detailed && (
                        <>
                          <TableHead scope="col" className="mx-align-right">
                            <span className="mx-th-help inline-flex items-center gap-1">
                              {t("买入成本", "Purchase cost")}
                              <Help label={t("买入成本", "Purchase cost")}>
                                {t(
                                  "下方是每股摊薄成本：计入已实现交易与回收资金，可能不同于券商买入均价。",
                                  "The figure below is the diluted cost per share. It includes realised trades and recovered capital, so it may differ from the broker's average purchase price.",
                                )}
                              </Help>
                            </span>
                          </TableHead>
                          <TableHead scope="col" className="mx-align-right">
                            {t("现价", "Current price")}
                          </TableHead>
                          <TableHead scope="col" className="mx-align-right">
                            {t("汇率影响", "FX impact")}
                          </TableHead>
                        </>
                      )}
                      <TableHead scope="col">{t("账户", "Account")}</TableHead>
                      {sortHeading("value", true)}
                      {hasDay && sortHeading("day", true)}
                      {sortHeading("pnl", true)}
                      {sortHeading("allocation", true)}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {visibleRows.map((h) => (
                      <TableRow key={h.account + ":" + h.ticker}>
                        <TableHead scope="row">
                          <button
                            type="button"
                            className={"mx-table-button " + holdingFocusClass}
                            aria-haspopup="dialog"
                            onClick={(event) => selectHolding(h, event.currentTarget)}
                          >
                            <span className="sr-only">{t("查看持仓 ", "View holding ")}</span>
                            <SecurityPeek
                              ticker={h.ticker}
                              priceTicker={h.researchTicker ?? undefined}
                              range="1D"
                              position={{ valueGbp: h.currentValueGbp, weightPct: h.allocationPct }}
                              quote={holdingPeekQuote(h, positionData, accountName(profile, h.account), Boolean(cited))}
                            >
                              <Instrument ticker={h.ticker} name={h.name} isin={h.fundIsin} />
                            </SecurityPeek>
                          </button>
                        </TableHead>
                        {detailed && (
                          <>
                            <TableCell className="mx-align-right">
                              {currency(h.costGbp, "GBP", 2)}
                              <small>
                                {quoteValue(h.dilutedCostPerShareNative, h.dilutedCostCurrency)}
                              </small>
                            </TableCell>
                            <TableCell className="mx-align-right">
                              {quoteValue(h.currentPrice, h.priceCurrency)}
                              {snapshotBasis(h)}
                            </TableCell>
                            <TableCell className="mx-align-right">
                              {currency(h.fxImpactGbp, "GBP", 2)}
                            </TableCell>
                          </>
                        )}
                        <TableCell>
                          <Tag>{accountName(profile, h.account)}</Tag>
                        </TableCell>
                        <TableCell className="mx-align-right">
                          <strong>
                            {currency(h.currentValueGbp, "GBP", 2)}
                          </strong>
                          <small>
                            {quantityLabel(h)}
                          </small>
                        </TableCell>
                        {hasDay && (
                          <TableCell className="mx-align-right">
                            {h.dayChangeClosedOn ? (
                              <>
                                <ClosedMarket />
                                {otherDay(h) && <small><Tag tone="warn">{otherDay(h)}</Tag></small>}
                              </>
                            ) : h.dayChangeGbp == null ? "—" : (
                              <>
                                <strong className={"mx-" + tone(h.dayChangeGbp)}>
                                  {signedPounds(h.dayChangeGbp)}
                                </strong>
                                {(h.dayChangePct != null || otherDay(h)) && (
                                  <small className="whitespace-normal [&>span]:whitespace-nowrap">
                                    {h.dayChangePct != null && (
                                      <span className={"mx-" + tone(h.dayChangePct)}>
                                        {percent(h.dayChangePct, true, 2)}
                                      </span>
                                    )}{" "}
                                    {otherDay(h) && <Tag tone="warn">{otherDay(h)}</Tag>}
                                  </small>
                                )}
                              </>
                            )}
                          </TableCell>
                        )}
                        <TableCell className="mx-align-right">
                          <strong className={"mx-" + tone(h.pnlGbp)}>
                            {currency(h.pnlGbp, "GBP", 2)}
                          </strong>
                          <small>
                            <span className={"mx-" + tone(h.pnlPct)}>
                              {percent(h.pnlPct, true, 2)}
                            </span>
                          </small>
                        </TableCell>
                        <TableCell className="mx-align-right">
                          <div className="flex flex-wrap items-center justify-end gap-mx-sm">
                            <div className="mx-mini-bar h-[4px] w-[76px] rounded-[3px] bg-muted overflow-clip [&>i]:block [&>i]:h-full [&>i]:rounded-[inherit]" aria-hidden="true">
                              <i
                                style={{
                                  backgroundColor: barColour,
                                  width: percent(
                                    largestAllocation > 0
                                      ? Math.min(1, Math.max(0, h.allocationPct / largestAllocation))
                                      : 0,
                                  ),
                                }}
                              />
                            </div>
                            {percent(h.allocationPct)}
                          </div>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table> : <div className={compactHoldingsClass + " mx-holdings-active [&.mx-holdings-active]:flex " + compactTableClass}>
                  {visibleRows.map((h) => (
                    <button
                      type="button"
                      key={h.account + ":" + h.ticker}
                      className={mobileHoldingClass}
                      aria-haspopup="dialog"
                      onClick={(event) => selectHolding(h, event.currentTarget)}
                    >
                      <div>
                        <Instrument ticker={h.ticker} name={h.name} isin={h.fundIsin} />
                        <span className={holdingRowValueClass}>
                          {currency(h.currentValueGbp, "GBP", 2)}
                          <small>
                            <span className={"mx-" + tone(h.pnlGbp)}>
                              {currency(h.pnlGbp, "GBP", 2)} · {percent(h.pnlPct, true)}
                            </span>
                          </small>
                          {(h.dayChangeGbp != null || h.dayChangeClosedOn) && (
                            <small className="mx-holding-day">
                              {dayLabel(h.dayChangeClosedOn ?? h.dayChangeDate ?? columnDay)}{" "}
                              {h.dayChangeClosedOn ? <ClosedMarket /> : h.dayChangeGbp != null && (
                                <span className={"mx-" + tone(h.dayChangeGbp)}>
                                  {signedPounds(h.dayChangeGbp)}
                                  {h.dayChangePct != null && " " + percent(h.dayChangePct, true, 2)}
                                </span>
                              )}
                            </small>
                          )}
                        </span>
                      </div>
                      <footer>
                        <span>
                          {accountName(profile, h.account)} ·{" "}
                          {quantityLabel(h)}
                        </span>
                        <span className="inline-flex items-center gap-[8px] tabular-nums text-(--mx-ink)">
                          <span className="mx-mini-bar h-[4px] w-[48px] rounded-[3px] bg-muted overflow-clip [&>i]:block [&>i]:h-full [&>i]:rounded-[inherit]" aria-hidden="true">
                            <i style={{ width: `${largestAllocation > 0 ? (h.allocationPct / largestAllocation) * 100 : 0}%`, backgroundColor: barColour }} />
                          </span>
                          <span className="sr-only">{t("占比", "Weight")} </span>
                          {percent(h.allocationPct)}
                        </span>
                      </footer>
                      {detailed && (
                        <footer>
                          <span>
                            {t("成本", "Cost")} {currency(h.costGbp, "GBP", 2)}
                          </span>
                          <span>
                            {t("报价", "Price")}{" "}
                            {quoteValue(h.currentPrice, h.priceCurrency)}
                            {snapshotBasis(h)}
                          </span>
                        </footer>
                      )}
                    </button>
                  ))}
                </div>}
                {rows.length > limit && (
                  <Button
                    variant="ghost"
                    fullWidth
                    className="mt-mx-md"
                    onClick={() => setLimit((n) => n + 30)}
                  >
                    {t("继续显示", "Show more")} · {rows.length - limit}
                  </Button>
                )}
              </>
            ) : (
              <Empty
                title={
                  search
                    ? noMatches
                    : t("这个账户还没有持仓", "No holdings in this account")
                }
                description={t(
                  "试试另一个名称，或切换账户范围。",
                  "Try another name or select a different account.",
                )}
                action={
                  search && (
                    <Button
                      variant="secondary"
                      onClick={clearSearch}
                    >
                      {t("清除筛选", "Clear filters")}
                    </Button>
                  )
                }
              />
            )}
          </Panel>
      <WorkspaceSheet
        open={selected !== null && selected.scope === account}
        onClose={() => setSelected(null)}
        title={t("持仓明细", "Holding detail")}
        finalFocus={() => detailTrigger.current?.isConnected
          ? detailTrigger.current : searchInput.current ?? true}
        closeLabel={t("关闭持仓明细", "Close holding detail")}
        className="mx-position-drawer"
        headerClassName="phone-viewport:px-mx-md"
        bodyClassName="phone-viewport:px-mx-md"
      >
        {selected && (
          <HoldingDetail
            holding={selected.holding}
            account={accountName(profile, selected.holding.account)}
            positionAsOf={selected.positionAsOf}
            runId={selected.runId}
            today={today}
            now={now}
          />
        )}
      </WorkspaceSheet>
    </>
  );
}
