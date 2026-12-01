"use client";

/*
 * Direction contract — 首页「账本在下」(owner-pinned 合并账本 with a pie; seed 34de5601), comp-led.
 * THESIS: the morning read in three bands: what the money did, how far the chosen market's sectors went today, and every
 *   holding with its research on one row. No separate allocation, account or research boxes.
 * OWN-WORLD: the Quiet Ledger, unchanged: white hairline panels on the cool canvas, ink figures, cobalt only
 *   for links and selection, green and red only for gains and losses, sector heat washes.
 * STORY: read the value → the period curve, today's movers under the 1D figure → which sectors moved → each holding's weight, day,
 *   P&L, score and model upside, flags marked in place → open research or a sector.
 * FIRST VIEWPORT: the summary across the top; 区间净盈亏 (about 62%) beside the sector map, US by default (about 38%);
 *   the 持仓 panel below: donut left, ledger right.
 * FORM: 账本在下, the owner's pick among three pie variants of the dealt 合并账本 (index 1, seed 34de5601);
 *   approved comp .impeccable/mocks/decision/overview-r2-ledgerpie.png.
 * FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict,
 *   DESIGN.md, and every shipping raster carrying its provenance.
 */

import { metricGridClass, periodControlClass } from "@/ui/workspace-primitives";
import { dataBodyClass, freshnessGroupClass, loadingShapeClass } from "./read-styles";
import { ArrowRight, ChartLine } from "lucide-react";
import Link from "./link";
import { Fragment, useCallback, useMemo, useRef, useState, type CSSProperties } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { buttonVariants } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useBrowserOnline } from "@/ui/query-client";
import { useDashboardLens } from "@/lib/dashboard-lenses";
import type { DashboardLens, RefreshAttention } from "@/lib/types";
import { cn } from "@/lib/utils";
import { TimelineChart, timelinePlotHeight } from "./timeline-chart";
import { readingTone, signedPercent, signedPounds } from "./reading-format";
import { api, currency, percent, signedCurrency, tone } from "@/workspace/data";
import { useLocale } from "@/components/locale-provider";
import { attentionItems, type AttentionItem } from "./attention";
import { type Range, type Scope } from "@/lib/portfolio/nav";
import {
  Empty,
  StatusMessage,
  Freshness,
  Metric,
  Notice,
  Page,
  Panel,
  Pending,
  QueryError,
  ReadStatus,
  TextLink,
  UpdateFailure,
  useCopy,
} from "./foundation";
import { useRouteState } from "./route-state";
import { accountName, useWorkspaceProfile } from "./profile";
import dynamic from "next/dynamic";
import { useAssistant, useAssistantPageContext } from "./assistant/context";
import { Narrative } from "./narrative";
import { EstimateTag, HistoryCoverage, HistoryHelp, PeriodSpan, estimateCoverage, periodSpan } from "./history-coverage";
import { DayDrivers, dayDrivers, driverOpenings } from "./day-drivers";
import { portfolioPerformanceHref, portfolioRange, selectPortfolioHistory } from "@/lib/portfolio/history";
import { portfolioMoney } from "@/lib/portfolio/money";
import { usePortfolioHistory } from "@/lib/portfolio-history-query";
import { ReadingBoundary, useReadingBoundary } from "@/ui/charts/reading";
import { usePublicationFailure, useUnavailablePublicationRetry } from "@/ui/publication-provider";
import { useCurrentDay } from "./current-day";
import { DemoAsOf, useDemonstration } from "./demonstration";
import { fetchLocalWorkspaceStatus, LOCAL_ONBOARDING_QUERY_KEY } from "./local-onboarding-query";
import { LocalOnboarding } from "./local-onboarding";
import { OverviewHoldings } from "./overview-holdings";
import { hasOverviewAccountData, useOverviewLayout, useSaveOverviewLayout } from "./overview-layout";
import { overviewLedgerRows, overviewScopedHoldings } from "./overview-holdings-data";
import { OverviewSectors, retryOverviewMarket } from "./overview-sectors";
import { useChartRuntime } from "@/ui/charts/use-echarts";
import { useRetainedResult } from "./retained-result";
import { DashboardRanges, InlineRetry, WaitingAsOf, rangeName, waitingAsOfClass } from "./dashboard-controls";
import { SelectPicker } from "./picker";

const OverviewBrief = dynamic(() => import("./assistant/overview").then(module => module.OverviewBrief));

const briefReservation = "mx-overview-brief [&:not(:has(.mx-digest))]:[display:var(--mx-overview-brief-display,none)] [&:not(:has(.mx-digest:not([data-waiting])))]:[min-block-size:var(--mx-overview-brief-size,0px)]";
const estimatePlaceholder = "mx-overview-estimate-placeholder [display:var(--mx-overview-estimate-placeholder,none)] [inline-size:7rem] [block-size:16px] my-[calc((var(--mx-action-size)-16px)/2)] rounded-(--radius-control) bg-(--mx-placeholder)";
const attributionPlaceholder = "mx-overview-attribution-placeholder [display:var(--mx-overview-attribution-placeholder,none)] [inline-size:11rem] [block-size:12px] my-[4px] rounded-(--radius-tooltip) bg-(--mx-placeholder)";
const overviewLead = "mx-overview-lead hidden phone-viewport:[--mx-overview-lead-font:min(clamp(1.875rem,calc(2.5rem+10vw-40px),2.5rem),20vw)] phone-viewport:[align-content:start] phone-viewport:gap-(--mx-space-tight) phone-viewport:mb-(--mx-space-items)";
const historyDetails = "mx-overview-history-details flex flex-col phone-viewport:hidden";
// The boot script supplies saved geometry before React restores the matching cache entry.
const layoutBootstrap = cn(
  "mx-overview-read",
  "data-layout-bootstrap:[--mx-overview-sectors-size:var(--mx-boot-sectors-size)]",
  "data-layout-bootstrap:[--mx-overview-brief-size:var(--mx-boot-brief-size)] data-layout-bootstrap:[--mx-overview-brief-display:var(--mx-boot-brief-display)]",
  "[html[data-mx-boot-history]_&[data-layout-bootstrap]]:[--mx-overview-summary-size:var(--mx-boot-summary-size)]",
  "[html[data-mx-boot-history]_&[data-layout-bootstrap]]:[--mx-overview-history-size:var(--mx-boot-history-size)]",
  "[html[data-mx-boot-history]_&[data-layout-bootstrap]]:[--mx-overview-plot-top:var(--mx-boot-plot-top)]",
  "[html[data-mx-boot-history]_&[data-layout-bootstrap]]:[--mx-overview-estimate-placeholder:var(--mx-boot-estimate-placeholder)]",
  "[html[data-mx-boot-history]_&[data-layout-bootstrap]]:[--mx-overview-attribution-placeholder:var(--mx-boot-attribution-placeholder)]",
);

const summaryPanel = cn(
  "mx-summary [padding:28px] phone-viewport:[padding:var(--mx-space-panel)] [@media(max-width:420px)]:[.mx-overview-portfolio:has(.mx-overview-lead-figure>[data-wide-amount])>&]:px-[calc(var(--mx-space-panel)+var(--mx-overview-extra-gutter))]",
  "phone-viewport:[:is([data-summary-reserved],html[data-mx-boot-history]_[data-layout-bootstrap])_.mx-overview-portfolio[data-waiting]_&]:flex",
  "phone-viewport:[:is([data-summary-reserved],html[data-mx-boot-history]_[data-layout-bootstrap])_.mx-overview-portfolio[data-waiting]_&]:flex-col",
  "phone-viewport:[:is([data-summary-reserved],html[data-mx-boot-history]_[data-layout-bootstrap])_.mx-overview-portfolio[data-waiting]_&]:[block-size:100%]",
);

const summaryReservation = [
  "phone-viewport:[:is([data-summary-reserved],html[data-mx-boot-history]_[data-layout-bootstrap])_.mx-overview-portfolio[data-waiting]_&]:flex-auto",
  "phone-viewport:[:is([data-summary-reserved],html[data-mx-boot-history]_[data-layout-bootstrap])_.mx-overview-portfolio[data-waiting]_&]:[min-block-size:0]",
  "phone-viewport:[:is([data-summary-reserved],html[data-mx-boot-history]_[data-layout-bootstrap])_.mx-overview-portfolio[data-waiting]_&]:overflow-clip",
].join(" ");

const summaryPending = cn(
  summaryReservation,
  "min-h-[84px] phone-viewport:min-h-[72px] phone:[.mx-overview-read[data-short-range]_&]:[min-block-size:90px]",
  "[&>.mx-loading-shape]:[background:linear-gradient(var(--mx-placeholder)_0_0)_0_28px/min(23%,230px)_44px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_100%_12px/13%_18px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_100%_43px/13%_18px_no-repeat]",
  "phone-viewport:[&>.mx-loading-shape]:[background:linear-gradient(var(--mx-placeholder)_0_0)_0_2px/46%_20px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_0_34px/58%_13px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_0_56px/43%_13px_no-repeat]",
);

const periodFigure = [
  "mx-period-figure -mt-[6px] mb-[14px] flex flex-wrap items-baseline gap-x-[14px] gap-y-[6px]",
  "phone-viewport:mt-0 phone-viewport:mb-(--mx-space-group) phone-viewport:gap-x-[6px] phone-viewport:gap-y-(--mx-space-tight)",
  "phone-viewport:pointer-coarse:has-[.mx-tag-help]:gap-y-(--mx-space-heading) phone-viewport:pointer-coarse:[&>.mx-tag-help]:self-center",
  "[&>span]:text-[13px] [&>span]:text-(--mx-muted) [&>span]:tabular-nums",
].join(" ");

const estimateTagPlacement =
  "[&>.mx-tag-help]:[min-block-size:var(--mx-action-size)] [&>.mx-tag-help]:items-center";

export function OverviewWorkspace({ localWorkspace = false }: { localWorkspace?: boolean }) {
  const t = useCopy();
  const { params } = useRouteState();
  const snapshotId = params.get("snapshotId");
  return (
    <Page className="mx-overview-page [&>.mx-page-tools]:contents [&>.mx-page-heading]:items-center phone-viewport:[&>.mx-page-heading_h1]:text-[26px]" title={t("组合总览", "Portfolio overview")} titleHidden>
      {params.get("evidence") === "portfolio_overview" ? (
        <CitedAccountBalances snapshotId={snapshotId} scope={params.get("scope") ?? "broker_total"} />
      ) : <OverviewContent localWorkspace={localWorkspace} />}
    </Page>
  );
}

function CitedAccountBalances({ snapshotId, scope }: { snapshotId: string | null; scope: string }) {
  const t = useCopy();
  const names: Record<string, string> = {
    invest: t("投资账户", "Invest"), isa: "ISA", cfd: "CFD", household: t("家庭账户", "Household"),
    broker_total: t("全部投资账户", "All investment accounts"),
  };
  const enabled = /^[A-Za-z0-9_-]{1,100}$/.test(snapshotId ?? "") && Object.hasOwn(names, scope);
  const query = useDashboardLens("overview", undefined, enabled, { detail: "summary", scope: scope === "broker_total" ? "total" : scope }, snapshotId ?? undefined);
  const balance = enabled && !query.isFetching && !query.isError && query.data?.runId === snapshotId && query.data.citedAccount?.scope === scope
    ? query.data.citedAccount : undefined;
  const title = t("引用的账户记录", "Cited account balances");
  useAssistantPageContext({ page: "overview", scope: balance?.scope, snapshotId: balance ? snapshotId ?? undefined : undefined });
  return <Panel title={balance ? title + " · " + names[scope] : title}
    action={balance?.asOf ? <Freshness date={balance.asOf} /> : undefined}>
    {enabled && query.isFetching ? <Pending shape="summary" quiet /> : !balance ? (
      <p role="status" data-cited-account="">{t("引用的快照已不可用", "Cited publication unavailable")}</p>
    ) : <div className={metricGridClass + " mx-metric-lead"} data-cited-account="">
      <Metric large label={scope === "cfd" ? t("已实现现金权益", "Realised cash equity") : t("账户价值", "Account value")}
        value={currency(balance.totalValueGbp, "GBP", 2)} />
      {balance.cashGbp != null && <Metric label={t("现金", "Cash balance")} value={currency(balance.cashGbp, "GBP", 2)} />}
      {balance.investedGbp != null && <Metric label={t("已投资金额", "Invested value")} value={currency(balance.investedGbp, "GBP", 2)} />}
      {balance.realizedPnlGbp != null && <Metric label={t("已实现盈亏", "Realised P&L")} value={currency(balance.realizedPnlGbp, "GBP", 2)} tone={tone(balance.realizedPnlGbp)} />}
      {balance.unrealizedPnlGbp != null && <Metric label={t("浮动盈亏", "Unrealised P&L")} value={currency(balance.unrealizedPnlGbp, "GBP", 2)} tone={tone(balance.unrealizedPnlGbp)} />}
    </div>}
  </Panel>;
}

function OverviewContent({ localWorkspace }: { localWorkspace: boolean }) {
  const t = useCopy();
  const queryClient = useQueryClient();
  const { locale } = useLocale();
  const { chatReady: assistantReady, pending: assistantPending } = useAssistant();
  const { data: profile } = useWorkspaceProfile();
  // A late profile can rename options while the reader is switching accounts.
  const [accountWidthLabels] = useState(() => ({
    invest: accountName(profile, "A"),
    isa: accountName(profile, "B"),
  }));
  const { params, update } = useRouteState();
  const { now } = useCurrentDay();
  const query = useDashboardLens("overview", undefined, true, { detail: "summary" });
  const incoming = query.data;
  const reading = useReadingBoundary();
  const runtime = useChartRuntime();
  const demonstration = useDemonstration();
  const refresh = useQuery({
    queryKey: ["refresh-attention"],
    queryFn: ({ signal }) => api<RefreshAttention>("/refresh/attention", { signal }),
    enabled: !demonstration,
    staleTime: 30_000,
    refetchInterval: 60_000,
    retry: 1,
  });
  const requestedScope: Scope =
    params.get("scope") === "invest"
      ? "invest"
      : params.get("scope") === "isa"
        ? "isa"
        : "total";
  const range = portfolioRange(params.get("range"), "1D");
  const selection = useMemo(() => ({ range, scope: requestedScope, runId: incoming?.runId ?? "" }), [range, requestedScope, incoming?.runId]);
  const openings = useMemo(() => driverOpenings(range === "1D" ? incoming?.dayAttribution : range === "1W" ? incoming?.windowAttribution : null, requestedScope),
    [range, requestedScope, incoming?.dayAttribution, incoming?.windowAttribution]);
  const history = usePortfolioHistory(selection, Boolean(incoming?.runId), openings);
  // Only publish matching figures, attributions and history together. An open chart reading
  // stays on its own run. An explicit range or account choice still proceeds.
  const candidate = useMemo(() => incoming && {
    lens: incoming, selection, history: history.data,
    updatedAt: Math.max(query.dataUpdatedAt, history.dataUpdatedAt),
    historyUpdatedAt: history.dataUpdatedAt,
  }, [incoming, selection, history.data, query.dataUpdatedAt, history.dataUpdatedAt]);
  const complete = candidate?.history && runtime.status !== "loading" ? candidate : undefined;
  const retained = useRetainedResult(complete, Object.is, (next, previous) =>
    !reading.active || next.selection.range !== previous.selection.range || next.selection.scope !== previous.selection.scope);
  const shown = retained?.selection.scope === requestedScope ? retained : undefined;
  const displayed = shown ?? candidate;
  const data = displayed?.lens;
  const localOnboarding = useQuery({
    queryKey: LOCAL_ONBOARDING_QUERY_KEY,
    queryFn: ({ signal }) => fetchLocalWorkspaceStatus(signal),
    enabled: localWorkspace && !data && query.isError,
    retry: 1,
  });
  const checkingOnboarding = localWorkspace && !data && query.isError && localOnboarding.isPending;
  const initialWaiting = !shown && (
    checkingOnboarding || !query.isError && (!incoming || history.isPending || runtime.status === "loading"));
  const initialError = !initialWaiting && !data && query.isError;
  const online = useBrowserOnline();
  const offline = !online || query.fetchStatus === "paused" || history.fetchStatus === "paused";
  const offlineLabel = t("网络已断开，数据将在重连后更新。", "You’re offline. Data will update when you reconnect.");
  const accountUnavailable = t("账户价值暂不可用", "Account value unavailable");
  const scope = displayed?.selection.scope ?? requestedScope;
  useAssistantPageContext({
    page: "overview",
    scope: scope === "total" ? "broker_total" : scope,
    range: displayed?.selection.range ?? range,
    snapshotId: displayed?.history?.runId ?? data?.runId,
  });
  const publicationFailure = usePublicationFailure(shown?.updatedAt ?? 0);
  const retryWorkspace = useUnavailablePublicationRetry();
  const sharedRecovery = initialError && !!retryWorkspace;
  const summaryFailure = query.isRefetchError
    ? { updatedAt: shown?.updatedAt ?? query.dataUpdatedAt, retry: query.refetch }
    : publicationFailure;
  const accountReadFailure = initialError ? accountUnavailable : summaryFailure
    ? t("账户价值更新失败", "Account value update failed") : undefined;
  const historyFailure = history.isError && shown
    ? { updatedAt: shown.historyUpdatedAt, retry: history.refetch } : undefined;
  const accounts = (data?.accounts ?? []).filter((a) => a.isInvestable);
  const selected = accounts.find(
    (a) => a.code === (scope === "invest" ? "A" : scope === "isa" ? "B" : ""),
  );
  const holdings = useMemo(
    () => overviewScopedHoldings(data, scope),
    [data, scope],
  );
  const counts = useMemo(() => holdings && overviewLedgerRows(holdings), [holdings]);
  const confirmedEmpty = query.isSuccess && !!incoming && !hasOverviewAccountData(incoming);
  const overview = useRef<HTMLDivElement>(null);
  const { key: layoutKey, workspacePrefix, generation, layout, booting } = useOverviewLayout(requestedScope, locale, confirmedEmpty);
  useSaveOverviewLayout(overview, layoutKey, workspacePrefix, generation, !history.isError && runtime.status === "ready" ? displayed : undefined,
    !initialWaiting && !initialError && !confirmedEmpty && !!data, counts);
  const savedReading = layout?.reading;
  const savedRows = layout?.rows;
  const matchingRows = !counts || savedRows && counts.stocks === savedRows.stocks && counts.funds === savedRows.funds &&
    counts.dateTagged === savedRows.dateTagged;
  const reservedLayout = initialWaiting && !offline && savedReading?.range === range ? savedReading : undefined;
  const px = (value?: number) => value === undefined ? undefined : value + "px";
  const sectorsHeight = online ? layout?.sectors : undefined;
  const briefHeight = online ? layout?.brief : undefined;
  const briefWaiting = initialWaiting ? assistantReady || assistantPending : !!data && assistantPending;
  const pendingStyle = {
    "--mx-overview-summary-size": px(reservedLayout?.summary),
    "--mx-overview-history-size": px(reservedLayout?.history),
    "--mx-overview-plot-top": px(reservedLayout?.plotTop),
    "--mx-overview-estimate-placeholder": reservedLayout?.disclosure?.estimated ? "block" : undefined,
    "--mx-overview-attribution-placeholder": reservedLayout?.disclosure?.attribution ? "block" : undefined,
    "--mx-overview-sectors-size": px(sectorsHeight),
    "--mx-overview-brief-size": px(briefHeight),
    "--mx-overview-brief-display": briefHeight === undefined ? undefined : "block",
  } as CSSProperties;
  if (initialError && localWorkspace && localOnboarding.data && !localOnboarding.data.confirmed) {
    return <LocalOnboarding showAccountLink />;
  }
  if (data && !accounts.length && data.totalValueGbp == null)
    return (
      <Panel>
        <Empty
          title={t("暂无账户数据", "No account data")}
          description={t(
            "连接 Trading\u00a0212 账户，完成首次同步后即可查看资产和投资表现。",
            "Connect a Trading\u00a0212 account and sync once to see your investments here.",
          )}
          action={
            <Link href="/settings" data-slot="button" className={buttonVariants()}>
              {t("连接账户", "Connect an account")}
            </Link>
          }
        />
      </Panel>
    );
  const pnl =
    scope === "total" ? data?.totalUnrealizedPnlGbp : selected?.unrealizedPnlGbp;
  const cash = scope === "total" ? data?.totalCashGbp : selected?.cashGbp;
  const value =
    scope === "total" ? data?.totalValueGbp : selected?.totalValueGbp;
  // Data problems speak here; a holding's readings are marked in its own row below.
  const attention = demonstration ? [] : attentionItems({ brokerAsOf: data?.brokerAsOf, refresh: refresh.data, now });
  return (
    <ReadingBoundary.Provider value={reading.report}><div ref={overview} className={cn(layoutBootstrap, "relative grid gap-[inherit]")} style={pendingStyle}
      data-summary-reserved={!!reservedLayout || undefined}
      data-short-range={range === "1D" || range === "1W" || undefined}
      data-sectors-reserved={sectorsHeight !== undefined || undefined}
      data-layout-bootstrap={booting && initialWaiting || undefined}>
      <StatusMessage message={offline ? offlineLabel : undefined} />
      <Card as="div" className="mx-overview-portfolio p-0 data-waiting:[block-size:var(--mx-overview-summary-size,auto)] [@media(max-width:420px)]:has-[.mx-overview-lead-figure>[data-wide-amount]]:[--mx-overview-extra-gutter:6px] [@media(max-width:420px)]:has-[.mx-overview-lead-figure>[data-wide-amount]]:mx-[calc(-1*var(--mx-overview-extra-gutter))]" data-waiting={initialWaiting || undefined}>
        <ReadStatus failure={accountReadFailure} ready={!initialWaiting && query.isSuccess && !!data}
          recovered={t("账户价值已恢复。", "Account value is available again.")} />
        <section
          className={summaryPanel}
          aria-label={t("账户价值", "Account value")}
        >
          <div className="mx-summary-top @container mb-[24px] grid grid-cols-[minmax(0,1fr)_auto] flex-wrap items-center justify-between gap-[14px] phone-viewport:mb-(--mx-space-heading) phone-viewport:gap-(--mx-space-group) [@media(max-width:400px)]:[&:lang(en)]:grid-cols-1">
            <SelectPicker
              className="[&_.tm-select-trigger]:[contain:inline-size]"
              aria-label={t("组合账户", "Portfolio account")}
              intrinsic
              widthLabels={accountWidthLabels}
              options={[
                {
                  value: "total",
                  label: t("全部投资账户", "All investment accounts"),
                },
                { value: "invest", label: accountName(profile, "A") },
                { value: "isa", label: accountName(profile, "B") },
              ]}
              value={requestedScope}
              onChange={(v) => update({ scope: v === "total" ? null : v })}
            />
            {(!initialError || summaryFailure) && (
              <span className={freshnessGroupClass + " [max-inline-size:60cqi] [@media(max-width:400px)]:[.mx-summary-top:lang(en)>&]:[justify-self:start] [@media(max-width:400px)]:[.mx-summary-top:lang(en)>&]:[max-inline-size:100%]"}>
                {initialWaiting ? offline ? <span className={waitingAsOfClass}>{offlineLabel}</span>
                    : <WaitingAsOf label={t("正在读取账户价值…", "Loading account value…")} />
                  : initialError ? null
                    : demonstration ? <DemoAsOf date={data?.brokerAsOf} /> : <Freshness date={data?.brokerAsOf} />}
                {summaryFailure && <UpdateFailure {...summaryFailure} />}
                {offline && !initialWaiting && <span className={waitingAsOfClass}>{offlineLabel}</span>}
              </span>
            )}
          </div>
          {initialError ? (
            <div className="mx-overview-summary-failure flex flex-wrap items-center gap-x-mx-md gap-y-[8px]">
              <InlineRetry label={accountUnavailable} retry={() => {
                if (sharedRecovery) {
                  retryWorkspace();
                  void retryOverviewMarket(queryClient);
                }
                return query.refetch();
              }} />
              <TextLink href="/health">{t("查看数据状态", "Data status")}</TextLink>
            </div>
          ) : <>
          <OverviewLead
            retained={history.isError && displayed?.selection.range !== range}
            selection={displayed?.selection ?? selection}
            data={initialWaiting ? undefined : displayed?.history}
            failed={history.isError}
            dayAttribution={data?.dayAttribution}
            windowAttribution={data?.windowAttribution}
          />
          {!initialWaiting ? <div className={overviewTotals}>
            <Metric
              large
              label={t("账户价值", "Account value")}
              value={currency(value, "GBP", 2)}
            />
            <div className={overviewStatistics}>
              <Metric
                label={t("浮动盈亏", "Unrealised P&L")}
                value={currency(pnl, "GBP", 2)}
                tone={tone(pnl)}
                help={t("当前持仓相对买入成本", "Holdings versus cost")}
              />
              <Metric
                label={t("现金", "Cash balance")}
                value={currency(cash, "GBP", 2)}
              />
            </div>
          </div> : <Pending shape="summary" className={summaryPending} quiet />}
          <Attention items={attention} />
          {!attention.length && initialWaiting && !reservedLayout && <div className="mx-overview-attention-placeholder [min-block-size:calc(var(--mx-action-size)+24px)] phone-viewport:[min-block-size:82px] [html[data-mx-boot-history]_[data-layout-bootstrap]_&]:hidden" aria-hidden="true" />}
          </>}
        </section>
        {!initialWaiting && data && scope !== "total" && !selected && (
          <div className="px-[28px] pb-[24px] phone-viewport:px-[18px] phone-viewport:pb-[20px]">
            <Notice>
              {t(
                "这份快照还没有该账户的数据。请检查账户连接并完成更新。",
                "This snapshot has no data for this account. Check its connection and run an update.",
              )}
            </Notice>
          </div>
        )}
      </Card>
      <div className="grid grid-cols-[minmax(0,1.6fr)_minmax(320px,1fr)] items-stretch gap-[22px] tablet-viewport:grid-cols-1 phone-viewport:gap-(--mx-space-section)">
        <OverviewHistory
          range={range}
          selection={displayed?.selection ?? selection}
          data={displayed?.history}
          failed={history.isError || initialError}
          retry={sharedRecovery ? undefined : initialError ? query.refetch : history.refetch}
          failure={historyFailure}
          waiting={Boolean(shown && shown !== complete && !reading.active)}
          initialWaiting={initialWaiting}
          reservation={reservedLayout ? reservedLayout.plotTop === undefined ? "empty" : "plot" : undefined}
          offline={offline}
          runtime={runtime}
          onRange={(value) => update({ range: value })}
          dayAttribution={data?.dayAttribution}
          windowAttribution={data?.windowAttribution}
        />
        <OverviewSectors online={online} sharedRecovery={sharedRecovery} />
      </div>
      <OverviewHoldings holdings={holdings} technical={data?.technical} valuations={data?.valuations}
        runId={!initialWaiting && data?.runId === incoming?.runId && scope === requestedScope ? data?.runId : undefined}
        brokerAsOf={data?.brokerAsOf} account={requestedScope}
        pendingRows={counts ?? savedRows}
        pendingHeight={matchingRows ? layout?.ledger : undefined}
        pendingWidth={matchingRows ? layout?.ledgerWidth : undefined}
        refreshFailure={summaryFailure}
        waiting={initialWaiting} failed={initialError} error={query.error}
        retry={sharedRecovery ? undefined : query.refetch} showDataStatusLink={!sharedRecovery} />
      {!initialWaiting && data && <Narrative snapshot={data.runId} lens="daily_cio_brief" page="overview" />}
      {!initialWaiting && data && assistantReady
        ? <div className={briefReservation}><OverviewBrief snapshot={data.runId} scope={scope} /></div>
        : briefWaiting &&
          <div className={briefReservation} aria-hidden="true">
            <Skeleton className={loadingShapeClass + " [min-block-size:inherit]"} />
          </div>}
    </div></ReadingBoundary.Provider>
  );
}

const overviewTotals = cn(
  "mx-overview-totals grid min-h-[84px] grid-cols-[minmax(13rem,1fr)_minmax(0,max-content)] [align-items:start] gap-[28px]",
  "phone-viewport:min-h-0 phone-viewport:grid-cols-1 phone-viewport:gap-(--mx-space-tight)",
  "phone-viewport:[&>.mx-metric-large]:flex phone-viewport:[&>.mx-metric-large]:flex-wrap phone-viewport:[&>.mx-metric-large]:items-baseline phone-viewport:[&>.mx-metric-large]:gap-x-(--mx-space-group) phone-viewport:[&>.mx-metric-large]:gap-y-0",
  "[&>.mx-metric_.mx-number]:text-[length:clamp(40px,4vw,54px)] [&>.mx-metric_.mx-number]:tracking-[-1.8px]",
  "phone-viewport:[&>.mx-metric-large_.mx-number]:leading-[1.12] phone-viewport:[&>.mx-metric-large_.mx-number]:font-semibold",
  "phone-viewport:[&>.mx-metric-large_.mx-number]:mt-0 phone-viewport:[&>.mx-metric-large_.mx-number]:text-[length:var(--mx-text-metric)] phone-viewport:[&>.mx-metric-large_.mx-number]:tracking-[-0.02em]",
);

const overviewStatistics = cn(
  "mx-overview-statistics grid gap-[8px] [border-inline-start:1px_solid_var(--border)] ps-[28px]",
  "phone-viewport:flex phone-viewport:flex-wrap phone-viewport:gap-x-(--mx-space-panel) phone-viewport:gap-y-(--mx-space-tight) phone-viewport:[border-inline-start:0] phone-viewport:ps-0",
  "[&_.mx-metric]:flex [&_.mx-metric]:flex-wrap [&_.mx-metric]:items-baseline [&_.mx-metric]:justify-between [&_.mx-metric]:gap-x-[12px] [&_.mx-metric]:gap-y-0",
  "[&_.mx-number]:ms-auto [&_.mx-number]:text-[16px] [&_.mx-number]:text-end",
  "phone-viewport:[&_.mx-metric]:justify-start phone-viewport:[&_.mx-metric]:gap-x-mx-xs phone-viewport:[&_.mx-metric-label]:text-[length:var(--mx-text-body)]",
  "phone-viewport:[&_.mx-number]:ms-0 phone-viewport:[&_.mx-number]:mt-0 phone-viewport:[&_.mx-number]:text-[length:var(--mx-text-body)]",
);

function Attention({ items }: { items: AttentionItem[] }) {
  const t = useCopy();
  const { locale } = useLocale();
  const zh = locale === "zh";
  if (!items.length) return null;
  const attentionButton = cn(buttonVariants({ variant: "outline" }), "text-[0.8125rem] font-normal [@media(max-width:700px)]:snap-start");
  const warningDot = <span aria-hidden="true" className="size-1.5 shrink-0 rounded-full bg-warning" />;
  const age = (hours: number) => {
    const days = Math.floor(hours / 24);
    if (days >= 2) return zh ? `账户数据 ${days} 天未更新` : `No account update for ${days} days`;
    return zh ? `账户数据 ${hours} 小时未更新` : `No account update for ${hours} ${hours === 1 ? "hour" : "hours"}`;
  };
  return (
    <nav className="mx-attention mt-mx-lg flex flex-wrap items-center gap-[8px] phone-viewport:mt-(--mx-space-group) phone-viewport:pointer-coarse:mt-[12px] [@media(max-width:700px)]:mx-[-4px] [@media(max-width:700px)]:[margin-block-end:-8px] [@media(max-width:700px)]:flex-nowrap [@media(max-width:700px)]:[scroll-snap-type:x_proximity] [@media(max-width:700px)]:overflow-x-auto [@media(max-width:700px)]:p-[4px] [@media(max-width:700px)]:scroll-px-[4px] [@media(max-width:700px)]:[&::-webkit-scrollbar]:[block-size:4px] [@media(max-width:700px)]:[&::-webkit-scrollbar-thumb]:rounded-(--radius-control) [@media(max-width:700px)]:[&::-webkit-scrollbar-thumb]:bg-(--scrollbar-thumb) [@media(max-width:700px)]:[scrollbar-width:thin] [@media(max-width:700px)]:[scrollbar-color:var(--scrollbar-thumb)_var(--scrollbar-track)]" aria-label={t("需要关注", "Needs attention")}>
      {items.map((item) =>
        item.kind === "refresh" ? (
          <Link key="refresh" href="/health" data-slot="button" className={attentionButton}>
            {warningDot}
            <strong className="font-[650] phone-viewport:font-semibold">{item.scope === "accounts"
              ? t("账户更新连续失败", "Account updates failing")
              : t("收益更新连续失败", "Performance updates failing")}</strong>
            <span className="text-muted-foreground">{item.minutes >= 60
              ? Math.floor(item.minutes / 60) + t(" 小时", "h")
              : item.minutes > 0 ? item.minutes + t(" 分钟", "m")
                : item.failures + (item.failures === 1 ? t(" 次", " attempt") : t(" 次", " attempts"))}</span>
          </Link>
        ) : (
          <Link key="stale" href="/health" data-slot="button" className={attentionButton}>
            {warningDot}
            {age(item.hours)}
            <ArrowRight aria-hidden="true" size={14} className="shrink-0" />
          </Link>
        ),
      )}
    </nav>
  );
}
/** Keep a signed figure together when it moves to another row. At larger text sizes the first digits keep the sign. */
function PeriodAmount({ value, lead = false }: { value: number | null; lead?: boolean }) {
  const amount = signedCurrency(value, "GBP", 2);
  const groups = amount.split(/(?<=,)/);
  return <strong className={cn(
    "[inline-size:max-content] [max-inline-size:100%]",
    value != null && "mx-" + tone(value),
    !lead && "text-[24px] font-semibold tabular-nums phone-viewport:text-(length:--mx-text-figure) phone-viewport:leading-[1.25] phone-viewport:tracking-[-0.025em]",
    lead && "phone-viewport:flex-none phone-viewport:text-[length:var(--mx-overview-lead-font)] phone-viewport:leading-[1.12] phone-viewport:font-semibold phone-viewport:tracking-[-0.035em]",
    lead && "[@media(max-width:420px)]:data-wide-amount:[--mx-overview-amount-gutter:calc(var(--mx-space-panel)+var(--mx-overview-extra-gutter)-4px)] [@media(max-width:420px)]:data-wide-amount:ms-[calc(-1*var(--mx-overview-amount-gutter))] [@media(max-width:420px)]:data-wide-amount:[inline-size:calc(100%+2*var(--mx-overview-amount-gutter))] [@media(max-width:420px)]:data-wide-amount:[max-inline-size:none]",
  )} data-wide-amount={amount.length >= 13 || undefined}>
    {groups.map((part, index) => <Fragment key={index}>
      {index > 0 && <wbr />}
      <span className="whitespace-nowrap">{part}</span>
    </Fragment>)}
  </strong>;
}

function OverviewDrivers({ drivers, range, pnl, cutOff }: {
  drivers: ReturnType<typeof dayDrivers>;
  range: Range;
  pnl: number | null;
  cutOff: boolean;
}) {
  const t = useCopy();
  if (drivers) return <DayDrivers span={range === "1W" ? "5D" : "1D"} drivers={drivers} />;
  // The drivers use £5 as the floor for a material unexplained amount. The cutoff already has a coverage message.
  if (cutOff || (range !== "1D" && range !== "1W") || pnl == null || Math.abs(pnl) < 5) return null;
  return <p className="mx-overview-drivers-unavailable m-0 mb-(--mx-space-group) text-[length:var(--mx-text-label)] text-muted-foreground [.mx-overview-lead>&]:[margin-block-end:0]">
    {t("持仓归因暂不可用。", "Holding attribution unavailable.")}
  </p>;
}

/** The calendar day it is now where the reader is, as YYYY-MM-DD. */
function localDay(timeZone: string) {
  return new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
}
/**
 * Phones lead with the period move and the two positions that drove it most; the total and balances follow. Wider
 * windows keep the move in the period panel, so the stylesheet shows this block only below 768px. It reads the
 * same history as the panel, so both always show one figure.
 */
function OverviewLead({ selection, data, failed, retained, dayAttribution, windowAttribution }: {
  selection: Parameters<typeof usePortfolioHistory>[0];
  data?: ReturnType<typeof usePortfolioHistory>["data"];
  failed: boolean;
  retained: boolean;
  dayAttribution?: DashboardLens["dayAttribution"];
  windowAttribution?: DashboardLens["windowAttribution"];
}) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const { range, scope } = selection;
  if (!data) {
    return failed ? null : (
      <div className={cn(overviewLead, summaryReservation, "mx-overview-lead-pending phone-viewport:block")} aria-hidden="true">
        <Skeleton className={cn(
          loadingShapeClass + " phone-viewport:[min-block-size:calc(var(--mx-action-size)+1.12*var(--mx-overview-lead-font)+var(--mx-space-tight))]",
          "phone-viewport:[background:linear-gradient(var(--mx-placeholder)_0_0)_0_2px/14%_12px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_0_24px/52%_38px_no-repeat]",
        )} />
        <Skeleton className={estimatePlaceholder} />
        <Skeleton className={attributionPlaceholder} />
      </div>
    );
  }
  const { history, money } = data;
  const { points } = history;
  const attribution = range === "1D" ? dayAttribution : range === "1W" ? windowAttribution : undefined;
  const drivers = attribution ? dayDrivers({
    attribution,
    scope,
    day: history.endDay,
    dates: points.map((point) => point.date),
    pnls: money.pnls,
    openings: data.openings,
    cutOff: history.pendingCashFlows,
    limit: 2,
  }) : null;
  // Today's move says so; an earlier session names its day, so a closed market never reads as today.
  const label = range !== "1D" ? rangeName(range, t("全部", "All"))
    : history.endDay === localDay(timeZone) ? t("今日", "Today")
      : periodSpan(points.length ? points : history.endDay ? [{ date: history.endDay }] : [], locale, timeZone) || t("今日", "Today");
  return (
    <div className={cn(overviewLead, "phone-viewport:grid")}>
      <div className="mx-overview-lead-head phone-viewport:flex phone-viewport:flex-wrap phone-viewport:items-baseline phone-viewport:justify-between phone-viewport:gap-(--mx-space-items)">
        <span className="mx-overview-lead-label phone-viewport:text-[length:var(--mx-text-label)] phone-viewport:font-medium phone-viewport:text-muted-foreground phone-viewport:tabular-nums">{retained
          ? (range === "1D" ? label + " · " : "") + t("当前显示 ", "Showing ") + rangeName(range, t("全部", "All"))
          : label}</span>
        <TextLink href={portfolioPerformanceHref(scope, range)} className="phone-viewport:px-0">
          <ChartLine aria-hidden="true" size={16} />
          {t("收益分析", "View performance")}
        </TextLink>
      </div>
      <div className={cn(estimateTagPlacement, "mx-overview-lead-figure phone-viewport:flex phone-viewport:min-w-0 phone-viewport:flex-wrap phone-viewport:items-baseline phone-viewport:gap-x-(--mx-space-group) phone-viewport:gap-y-0 phone-viewport:tabular-nums [@media(max-width:420px)]:has-[>[data-wide-amount]]:grid [@media(max-width:420px)]:has-[>[data-wide-amount]]:grid-cols-1 [@media(max-width:420px)]:has-[>[data-wide-amount]]:justify-items-start")}>
        <PeriodAmount value={money.pnl} lead />
        {money.pnl != null && (
          <span
            className={"mx-" + tone(money.pnl) + " whitespace-nowrap phone-viewport:text-[length:var(--mx-text-title)]"}
          >
            {percent(money.pnlPercents.at(-1), true, 2)}
          </span>
        )}
        {money.pnl != null && <EstimateTag points={points} />}
      </div>
      <OverviewDrivers drivers={drivers} range={range} pnl={money.pnl} cutOff={history.pendingCashFlows} />
    </div>
  );
}
function OverviewHistory({
  range: requestedRange, selection, data, failed, retry, failure, waiting, initialWaiting, reservation, offline, runtime, onRange,
  dayAttribution, windowAttribution,
}: {
  range: Range;
  selection: Parameters<typeof usePortfolioHistory>[0];
  data?: ReturnType<typeof usePortfolioHistory>["data"];
  failed: boolean;
  retry?: () => unknown;
  failure?: { updatedAt: number; retry: () => unknown };
  waiting: boolean;
  initialWaiting: boolean;
  reservation?: "empty" | "plot";
  offline: boolean;
  runtime: ReturnType<typeof useChartRuntime>;
  onRange: (range: Range) => void;
  /** Today's moves by position, listed under the 1D figure. */
  dayAttribution?: DashboardLens["dayAttribution"];
  windowAttribution?: DashboardLens["windowAttribution"];
}) {
  const t = useCopy();
  const { range, scope } = selection;
  const plotHeight = 264;
  const pendingPlotHeight = timelinePlotHeight(plotHeight, requestedRange);
  const [figureAnchor, setFigureAnchor] = useState<HTMLDivElement | null>(null);
  const history = useMemo(() => data?.history ?? selectPortfolioHistory({ range, scope }), [data?.history, range, scope]);
  const { points } = history;
  const isIntraday = history.source === "intraday";
  const estimated = useMemo(() => estimateCoverage(points).estimated, [points]);
  const chartLabel = t("区间净盈亏曲线", "Period net profit and loss over time") +
    (estimated ? t(" · 含估算", " · Includes estimates") : "");
  const money = useMemo(() => data?.money ?? portfolioMoney([], scope), [data?.money, scope]);
  // The 1D figure is today's: the positions behind it follow, as the five-day window's do.
  const attribution = range === "1D" ? dayAttribution : range === "1W" ? windowAttribution : undefined;
  const dates = useMemo(() => points.map((point) => point.date), [points]);
  const layers = useMemo(() => {
    const label = t("净盈亏", "Net P&L");
    return [{ label, lines: [{ name: label, values: money.pnls, area: true }], zeroBaseline: true }];
  }, [money.pnls, t]);
  const readNetPnl = useCallback((row: number) => ({
    primary: {
      value: signedPounds(money.pnls[row]),
      tone: readingTone(money.pnls[row]),
      ...(money.pnlPercents[row] != null ? { detail: signedPercent(money.pnlPercents[row]) + t(" 相对期初", " vs opening") } : {}),
    },
  }), [money.pnlPercents, money.pnls, t]);
  const unavailable = t("盈亏记录暂不可用", "P&L history unavailable");
  const readFailure = !initialWaiting && (failed || runtime.status === "failed")
    ? data ? t("盈亏记录更新失败", "P&L history update failed") : unavailable : undefined;
  const drivers = attribution ? dayDrivers({
    attribution,
    scope,
    day: history.endDay,
    dates,
    pnls: money.pnls,
    openings: data?.openings,
    cutOff: history.pendingCashFlows,
  }) : null;
  return (
    <Panel
      className={cn(
        "mx-overview-history flex flex-col phone-viewport:[&_.mx-dashboard-ranges]:col-span-full",
        "phone-viewport:[&>.mx-panel-heading]:grid phone-viewport:[&>.mx-panel-heading]:grid-cols-[minmax(0,1fr)_auto]",
        "phone-viewport:[&>.mx-panel-heading]:items-center phone-viewport:[&>.mx-panel-heading]:gap-x-(--mx-space-group) phone-viewport:[&>.mx-panel-heading]:gap-y-(--mx-space-heading)",
        "phone-viewport:[&>.mx-panel-heading]:[container:mx-period/inline-size]",
        "phone-viewport:[&_.mx-panel-title>.mx-info]:[min-inline-size:44px] phone-viewport:[&_.mx-panel-title>.mx-info]:[min-block-size:44px]",
        "phone:[&>.mx-panel-heading]:mb-[20px] phone:[&>.mx-panel-heading]:flex-row phone:[&>.mx-panel-heading]:flex-wrap phone:[&>.mx-panel-heading]:items-start phone:[&>.mx-panel-heading]:gap-[12px]",
        "[html[data-mx-boot-history]_[data-layout-bootstrap]_&]:relative [html[data-mx-boot-history]_[data-layout-bootstrap]_&]:[min-block-size:var(--mx-overview-history-size)]",
        reservation && "relative [min-block-size:var(--mx-overview-history-size)]",
      )}
      title={t("区间净盈亏", "Period net P&L")}
      help={<HistoryHelp />}
      helpAnchor={figureAnchor}
      action={
        <div className={periodControlClass + " phone-viewport:contents phone-viewport:[container:none] phone-viewport:[&>.mx-period-span]:col-start-2"}>
          <PeriodSpan points={initialWaiting ? [] : points} reserve />
          {failure && <UpdateFailure {...failure} showRetry />}
          <DashboardRanges label={t("图表区间", "Chart range")} value={requestedRange} onChange={onRange} />
        </div>
      }
    >
      <ReadStatus failure={readFailure}
        ready={!initialWaiting && !!data && runtime.status === "ready" && !failed}
        recovered={t("盈亏记录已恢复。", "P&L history is available again.")} />
      {initialWaiting || !data && !failed ? (
        <div className="mx-overview-history-pending flex flex-col">
          <div className={historyDetails} aria-hidden="true">
            <div className={periodFigure}>
              <Skeleton as="span" className="mx-period-figure-placeholder w-[155px] [block-size:var(--mx-action-size)] rounded-(--radius-tooltip) bg-(--mx-placeholder)" />
              <Skeleton as="span" className={estimatePlaceholder} />
            </div>
            <Skeleton className={attributionPlaceholder} />
          </div>
          {reservation !== "empty" && <Pending shape="chart" height={pendingPlotHeight} className={cn(
            "[html[data-mx-boot-history=plot]_[data-layout-bootstrap]_&]:absolute [html[data-mx-boot-history=plot]_[data-layout-bootstrap]_&]:[inset-block-start:var(--mx-overview-plot-top)] [html[data-mx-boot-history=plot]_[data-layout-bootstrap]_&]:[inset-inline:var(--mx-space-panel,23px)]",
            "[html[data-mx-boot-history=empty]_[data-layout-bootstrap]_&]:hidden",
            reservation && "absolute [inset-block-start:var(--mx-overview-plot-top)] [inset-inline:var(--mx-space-panel,23px)]",
          )} quiet={initialWaiting || offline} label={t("正在读取 ", "Loading ") +
            rangeName(requestedRange, t("全部", "all")) + t(" 盈亏记录…", " P&L history…")} />}
        </div>
      ) : runtime.status === "failed" ? (
        <QueryError retry={runtime.retry} />
      ) : !data ? (
        <div className="mx-overview-unavailable mx-overview-unavailable-history grid min-h-[326px] place-items-center phone-viewport:min-h-[327px]">
          <InlineRetry label={unavailable} retry={retry} />
        </div>
      ) : (
        <div className={dataBodyClass + " flex flex-col"} aria-busy={waiting && !failed || undefined}>
          {range !== requestedRange && <p className="mx-prior-range mt-0 mx-0 mb-2 text-[var(--mx-muted)] text-[12px]">
            {t("当前显示 ", "Showing ")}{rangeName(range, t("全部", "all"))}
          </p>}
          <div className={historyDetails}>
            <div className={cn(periodFigure, estimateTagPlacement, "phone-viewport:[&>.mx-tag-help]:[min-block-size:44px]")} ref={setFigureAnchor}>
              <PeriodAmount value={money.pnl} />
              {money.pnl != null && (
                <span>
                  {percent(money.pnlPercents.at(-1), true, 2)}
                </span>
              )}
              {money.pnl != null && <EstimateTag points={points} />}
              <TextLink href={portfolioPerformanceHref(scope, range)} className="ml-auto desktop-aux-compact:ml-0 phone-viewport:px-0">
                <ChartLine aria-hidden="true" size={16} />
                {t("收益分析", "View performance")}
              </TextLink>
            </div>
            <OverviewDrivers drivers={drivers} range={range} pnl={money.pnl} cutOff={history.pendingCashFlows} />
          </div>
          <HistoryCoverage history={history} />
          <TimelineChart
            dates={dates}
            layers={layers}
            label={chartLabel}
            intraday={isIntraday}
            range={range}
            timeline={history.timeline}
            observations={points}
            pendingCashFlows={history.pendingCashFlows}
            showHistoryEvidence={false}
            height={plotHeight}
            reading={readNetPnl}
          />
        </div>
      )}
    </Panel>
  );
}
