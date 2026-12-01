"use client";

import { panelClass } from "@/ui/workspace-primitives";
import { dataBodyClass } from "./read-styles";
import { hasOpenDialog, WorkspaceAlertDialog, WorkspaceDialog, WorkspaceSheet } from "./overlay";
import dynamic from "next/dynamic";
import { useEarningsBrief, PositionReading } from "./assistant/research-entry";
import { useAssistantPageContext } from "./assistant/context";

import { citedEventKind } from "@/lib/cited-calendar-event";
import { researchShellKey } from "@/lib/dashboard-query";
import type {
  ResearchLensSnapshot,
  ResearchShell,
  SecuritySearchResponse,
} from "@/lib/types";
import { Button } from "@/components/ui/button";
import { useBreakpoint, useLocalStorage } from "@/lib/hooks";
import {
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Search,
} from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, useSyncExternalStore, type KeyboardEvent, type MouseEvent } from "react";
import { isImeComposing } from "./shortcut-platform";
import { api, isReadTimeout, jsonRequest, readApi } from "@/workspace/data";
import { Tip,
  Empty,
  LoadingStatus,
  Notice,
  Page,
  Panel,
  Pending,
  QueryError,
  QueryReadStatus,
  TabPanel,
  Tabs,
  TabsScope,
  useCopy,
} from "./foundation";
import {
  AnalystView,
  CompanyOverview,
} from "./research-company";
import { ResearchComparison } from "./research-compare";
import { useLensRefresh } from "./research-clock";
import { IndexResearchWorkspace } from "./research-index";
import { SecurityFinder, useSearchHandover } from "./research-finder";
import { FundJournal, FundPending, FundWorkbench } from "./research-funds";
import { SecurityActions, SecurityHeader } from "./research-header";
import { resolveResearchIdentity } from "./research-identity";
import { PricePreview } from "./research-price-preview";
import { basisPrice, lensFallback, quoteObservedAt } from "./research-price-basis";
import { SeasonalitySection, TechnicalWorkspace } from "./research-technical";
import { researchPageClass } from "./research-styles";
import { UniverseHeading, UniverseList, useResearchUniverse } from "./research-universe";
import { researchLensQuery, researchPriceQuery } from "./research-queries";
import { usePublicationFailure } from "@/ui/publication-provider";
import { useChartRuntime } from "@/ui/charts/use-echarts";
import { useRetainedResult } from "./retained-result";
import { useRouteState } from "./route-state";

import { CitedResearchEvent } from "./research-cited-event";
import { SelectPicker } from "./picker";

export type ResearchTab =
  | "overview"
  | "technical"
  | "valuation"
  | "fundamentals"
  | "financials"
  | "analyst"
  | "options"
  | "tracking"
  | "peers"
  | "ledger";
const researchTabs: ResearchTab[] = [
  "overview",
  "technical",
  "valuation",
  "fundamentals",
  "financials",
  "analyst",
  "options",
  "tracking",
  "peers",
  "ledger",
];

export function fundResearchTab(tab: ResearchTab, fundMode: string | null): ResearchTab {
  if (["analyst", "valuation"].includes(tab)) return "overview";
  if (fundMode === "tracking" && ["fundamentals", "financials", "overview"].includes(tab)) return "tracking";
  return tab === "financials" ? "fundamentals" : tab;
}
export function useOverviewPrices(ticker: string, revision: string, enabled: boolean) {
  return useQuery({ ...researchPriceQuery(ticker, revision, "1d", "3M"), enabled });
}

const CitedResearch = dynamic(() => import("./assistant/cited-research"));

type ResearchTabCode = {
  FinancialWorkbench?: typeof import("./research-financials").FinancialWorkbench;
  ResearchNotebook?: typeof import("./research-notebook").ResearchNotebook;
  OptionsView?: typeof import("./research-options").OptionsView;
  ValuationWorkbench?: typeof import("./research-valuation-workbench").ValuationWorkbench;
};
type ResearchTabLoader = () => Promise<ResearchTabCode>;
type ResearchTabLoad = { code: ResearchTabCode } | { error: unknown };

const loadFinancials = () => import("./research-financials").then(({ FinancialWorkbench }) => ({ FinancialWorkbench }));
const researchTabLoaders: Partial<Record<ResearchTab, ResearchTabLoader>> = {
  financials: loadFinancials,
  fundamentals: loadFinancials,
  ledger: () => import("./research-notebook").then(({ ResearchNotebook }) => ({ ResearchNotebook })),
  options: () => import("./research-options").then(({ OptionsView }) => ({ OptionsView })),
  valuation: () => import("./research-valuation-workbench").then(({ ValuationWorkbench }) => ({ ValuationWorkbench })),
};

function researchTabLoader(tab: ResearchTab, isFund: boolean) {
  if (isFund && (tab === "financials" || tab === "fundamentals")) return undefined;
  return researchTabLoaders[tab];
}

const tabLoads = new Map<ResearchTabLoader, ResearchTabLoad | undefined>();
const tabLoadListeners = new Set<() => void>();

function subscribeToTabLoads(listener: () => void) {
  tabLoadListeners.add(listener);
  return () => { tabLoadListeners.delete(listener); };
}

function preloadResearchTab(load: ResearchTabLoader | undefined) {
  if (!load || tabLoads.has(load)) return;
  tabLoads.set(load, undefined);
  const settle = (result: ResearchTabLoad) => {
    tabLoads.set(load, result);
    tabLoadListeners.forEach(listener => listener());
  };
  void load().then(code => settle({ code }), error => settle({ error }));
}

function useResearchTabCode(loader: ResearchTabLoader | undefined) {
  const result = useSyncExternalStore(
    subscribeToTabLoads,
    () => loader ? tabLoads.get(loader) : undefined,
    () => undefined,
  );
  useEffect(() => { preloadResearchTab(loader); }, [loader]);
  return result;
}

export function ResearchWorkspace() {
  const { params } = useRouteState();
  const reviewEvent = ["decision_timing_and_habits","news_and_events"].includes(params.get("evidence") ?? "") &&
    ["events","actions","ratings"].includes(params.get("analystView") ?? "");
  if (reviewEvent) return <CitedResearchEvent recorded />;
  if (["read_research_lens", "upcoming_events", "news_and_events"].includes(params.get("evidence") ?? "") && citedEventKind(params.get("event"))) {
    return <CitedResearchEvent />;
  }
  if (params.get("evidence") === "company_profile" || ((params.has("snapshotId") || params.has("unavailable")) && params.has("evidenceId"))) return <CitedResearch/>;
  return params.get("type") === "index" ? <IndexResearchWorkspace /> : <SecurityResearchWorkspace />;
}

function SecurityResearchWorkspace() {
  const t = useCopy();
  const { params, update } = useRouteState("push");
  const { update: replace } = useRouteState("replace");
  const wide = useBreakpoint("wide");
  const [pinned, setPinned] = useLocalStorage({
    key: "mx-research-list-pinned",
    defaultValue: false,
  });
  const [finder, setFinder] = useState(false);
  const [finderQuery, setFinderQuery] = useState("");
  // Search hands over a security that is not in the research list.
  const handover = useSearchHandover((text) => {
    setFinderQuery(text);
    setFinder(true);
  });
  const [universeOpen, setUniverseOpen] = useState(false);
  const universeTrigger = useRef<HTMLElement>(null);
  const [manage, setManage] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<{ ticker: string; watchlistTicker: string } | null>(null);
  const client = useQueryClient();
  const runtime = useChartRuntime("research");
  const shell = useQuery({
    queryKey: researchShellKey,
    queryFn: ({ signal }) => readApi<ResearchShell>("/research/shell", signal),
    retry: (count, error) => count < 1 && !isReadTimeout(error),
    refetchInterval: (q) =>
      q.state.data?.instruments.some(
        (i) => i.status === "pending" || i.status === "running",
      )
        ? 2000
        : false,
  });
  const instruments = shell.data?.instruments ?? [];
  const universeState = useResearchUniverse(instruments);
  const { displayed } = universeState;
  const requestedTicker = params.get("ticker");
  const firstTicker = instruments.find((i) => i.held)?.ticker ?? instruments[0]?.ticker ?? "";
  const [defaultTicker, setDefaultTicker] = useState("");
  if (!defaultTicker && firstTicker) setDefaultTicker(firstTicker);
  const requested = requestedTicker?.trim() || defaultTicker || firstTicker;
  const { selected: listed, candidates } = resolveResearchIdentity(instruments, requested);
  const previewTicker = (listed?.ticker ?? requested).toUpperCase();
  const previewOnly = !listed || (listed.watchlisted === false && !listed.held);
  const previewKey = (symbol: string) => ["research-preview-security", symbol];
  const security = useQuery({
    queryKey: previewKey(previewTicker),
    enabled: Boolean(shell.data && previewOnly && candidates.length === 0 && previewTicker.length >= 2),
    queryFn: async ({ signal }) => (await api<SecuritySearchResponse>(
      "/securities/search?q=" + encodeURIComponent(previewTicker), { signal },
    )).results.find((row) => row.ticker === previewTicker) ?? null,
    staleTime: 60_000,
    retry: false,
  });
  const selected = listed ?? (previewOnly && security.data ? {
    ticker: security.data.ticker,
    name: security.data.name,
    exchange: security.data.exchange,
    watchlisted: false,
    isFund: ["ETF", "ETP", "MUTUALFUND"].includes(security.data.securityType?.toUpperCase() ?? ""),
    held: false,
    status: "partial" as const,
    lastRunId: null,
    watchlistTicker: null,
    categoryId: "",
    directValueGbp: 0,
    exposureGbp: 0,
    gics: null,
  } : undefined);
  const ticker = selected?.ticker ?? requested;
  const readOnly = Boolean(selected && selected.watchlisted === false && !selected.held);
  useEffect(() => {
    if (ticker && requestedTicker && requestedTicker !== ticker) {
      replace({ ticker });
    }
  }, [ticker, requestedTicker, replace]);
  const requestedTab: ResearchTab = researchTabs.includes(params.get("view") as ResearchTab)
    ? params.get("view") as ResearchTab : "overview";
  const isFund = Boolean(selected?.isFund || selected && client
    .getQueriesData<ResearchLensSnapshot>({ queryKey: ["workspace-research", ticker] })
    .some(([, data]) => data?.ticker === ticker && ["ETF", "MUTUALFUND"].includes(data.context?.assetType ?? "")));
  const enrolledTabs: ResearchTab[] = isFund
    ? ["overview", "fundamentals", "technical", "tracking", "peers", "options", "ledger"]
    : ["overview", "fundamentals", "technical", "analyst", "valuation", "options", "ledger"];
  const availableTabs: ResearchTab[] = readOnly
    ? isFund ? ["overview", "technical", "tracking", "peers"] : ["overview", "technical"]
    : enrolledTabs;
  const requestedPerspective = requestedTab === "financials" ? "fundamentals" : requestedTab;
  const restricted = readOnly && !availableTabs.includes(requestedPerspective);
  const candidate = restricted ? "overview" : isFund ? fundResearchTab(requestedTab, params.get("fundMode")) : requestedTab;
  const tab = availableTabs.includes(candidate === "financials" ? "fundamentals" : candidate) ? candidate : "overview";
  const loader = selected ? researchTabLoader(tab, isFund) : undefined;
  const tabLoad = useResearchTabCode(loader);
  const [restrictedLink, setRestrictedLink] = useState<{ ticker: string; view: ResearchTab }>();
  if (restricted && (restrictedLink?.ticker !== ticker || restrictedLink?.view !== requestedPerspective)) {
    setRestrictedLink({ ticker, view: requestedPerspective });
  } else if (!restricted && restrictedLink && (restrictedLink.ticker !== ticker || !readOnly || tab !== "overview")) {
    setRestrictedLink(undefined);
  }
  useEffect(() => {
    if (restricted) replace({ view: null, fundMode: null }, { focusResearchSection: false });
  }, [restricted, replace, requestedTab, ticker]);
  const fetching = selected?.status === "pending" || selected?.status === "running";
  const awaitingHeldFund = Boolean(isFund && selected?.held && fetching && ["overview", "tracking", "fundamentals", "peers"].includes(tab));

  const lensName = ["financials", "tracking", "peers"].includes(tab) ? "fundamentals" : tab;
  const revision = selected?.lastRunId ?? shell.data?.status.runId;
  // Seasonality and the complete statements load in their own sections.
  const detail = tab === "overview" || tab === "technical" ? "summary"
    : tab === "ledger" ? (!isFund && ["filings", "news"].includes(params.get("notebook") ?? "notes") ? "documents" : "summary")
    : lensName === "fundamentals" ? "summary"
    : "full";
  const lens = useQuery({
    ...researchLensQuery(ticker, lensName, revision, detail, readOnly),
    enabled: Boolean(selected),
  });
  const activeQuote = lens.data?.ticker === ticker ? lens.data : undefined;
  const activePrice = basisPrice(selected, activeQuote?.context?.quote, lensFallback(activeQuote));
  const observedQuote = activePrice.price != null && !lens.isPlaceholderData && activeQuote
    ? { data: activeQuote, readOnly } : undefined;
  const lastQuote = useRetainedResult(observedQuote, (a, b) => a.data === b.data && a.readOnly === b.readOnly);
  // Public fundamentals identifies an ETF without publishing a quote. Its independently
  // addressed Overview can have a newer observation than the quote kept during navigation.
  const headerQuote = useQuery({
    ...researchLensQuery(ticker, "overview", revision, "summary", readOnly),
    enabled: Boolean(selected && isFund && tab !== "overview" && activePrice.price == null),
  });
  const activeListing = activeQuote?.context?.quote.listing;
  let fallback: { data: ResearchLensSnapshot; price: typeof activePrice; observedAt: number } | undefined;
  if (activePrice.price == null) {
    const retained = lastQuote?.readOnly === readOnly ? lastQuote.data : undefined;
    for (const data of [headerQuote.data, retained]) {
      if (!data || data.ticker !== ticker) continue;
      const documentQuote = data.context?.quote;
      if (activeQuote?.context?.quote && (!documentQuote?.listing || documentQuote.listing !== activeListing)) continue;
      const price = basisPrice(selected, documentQuote, lensFallback(data));
      if (price.price == null || activePrice.currency && price.currency !== activePrice.currency) continue;
      const observedAt = quoteObservedAt(documentQuote, price.asOf) ?? -Infinity;
      if (!fallback || observedAt > fallback.observedAt) fallback = { data, price, observedAt };
    }
  }
  const quote = fallback?.data ?? activeQuote;
  const price = activeQuote ? activePrice : fallback?.price ?? activePrice;
  // Lenses name the next report by the exchange's date and carry its sessions:
  // a lens left open refetches when that date turns or the sessions run out.
  useLensRefresh(ticker, quote?.context?.quote);
  const prices = useOverviewPrices(ticker, revision ?? "", Boolean(selected) && tab === "overview" && (!isFund || selected?.status !== "pending"));
  const overviewWaiting = tab === "overview" && !isFund && (
    (prices.isPending && !prices.data) || runtime.status === "loading"
  );
  const technicalPrice = tab === "technical";
  const earnings = useEarningsBrief(ticker, lensName, lens.data?.runId ?? revision ?? undefined, Boolean(selected && !isFund && (lensName === "analyst" || lensName === "fundamentals")), lens.isPlaceholderData ? undefined : lens.data);
  const currentLens = !overviewWaiting && !awaitingHeldFund && !lens.isPlaceholderData && lens.data ? {
    ticker, tab, readOnly, data: lens.data, updatedAt: lens.dataUpdatedAt,
  } : undefined;
  const lastLens = useRetainedResult(currentLens, (a, b) =>
    a.ticker === b.ticker && a.tab === b.tab && a.readOnly === b.readOnly && a.data === b.data && a.updatedAt === b.updatedAt);

  const shown = lastLens?.ticker === ticker && lastLens.tab === tab && lastLens.readOnly === readOnly ? lastLens : undefined;
  const assistantLens = tab === "financials" ? "fundamentals" : tab;
  useAssistantPageContext({
    page: "research",
    ticker: selected ? ticker : undefined,
    lens: selected ? assistantLens : undefined,
    snapshotId: shown?.data.runId,
  });
  const displayData = shown?.data;
  const waitingForTabCode = Boolean(displayData && loader && !tabLoad);
  const { FinancialWorkbench, OptionsView, ResearchNotebook, ValuationWorkbench } =
    tabLoad && "code" in tabLoad ? tabLoad.code : {};
  const switching = Boolean(shown && (!currentLens || lens.isPlaceholderData) && !lens.isError);
  const failure = lens.isError ? lens : shell.isRefetchError ? shell : null;
  const publicationFailure = usePublicationFailure(shown?.updatedAt ?? 0);
  // Keep the same loading panel mounted when the data arrives ahead of the view module.
  const waitingForResearch = waitingForTabCode || (
    !shown && !technicalPrice && !awaitingHeldFund && !lens.isError && (overviewWaiting || lens.isPending || fetching)
  );
  const exploreHolding = (symbol: string) => {
    const target = instruments.find((i) => i.ticker === symbol);
    if (target) update({ ticker: target.ticker, view: null, fromFund: ticker });
    else {
      setFinderQuery(symbol);
      setFinder(true);
    }
  };
  const operation = useMutation({
    mutationFn: ({
      action,
      categoryId,
      target,
    }: {
      action: "refresh" | "remove" | "move" | "add";
      categoryId?: string;
      target?: { ticker: string; watchlistTicker: string };
    }) =>
      action === "add" && security.data
      ? api("/watchlist", jsonRequest("POST", { security: security.data, refresh: true }))
      : action === "refresh" && isFund && (selected?.held || selected?.watchlisted === false)
      ? api("/refresh", jsonRequest("POST", { scope: "research", skipSync: true, tickers: [ticker] }))
      : api(
        "/watchlist/" + encodeURIComponent(
          action === "remove"
            ? (target?.watchlistTicker ?? target?.ticker ?? selected?.watchlistTicker ?? ticker)
            : (selected?.watchlistTicker ?? ticker),
        ),
        jsonRequest("POST", { action, categoryId }),
      ),
    onSuccess: async (_, variables) => {
      const affected = variables.action === "remove" ? (variables.target?.ticker ?? ticker) : ticker;
      if (variables.action === "remove") {
        const rest = instruments.filter((item) => item.ticker !== affected);
        setDefaultTicker(rest.find((item) => item.held)?.ticker ?? rest[0]?.ticker ?? "");
        if (ticker === affected) update({ ticker: null });
        setRemoveTarget(null);
      }
      setManage(false);
      await client.invalidateQueries({
        queryKey: ["workspace-research-shell"],
      });
      await client.invalidateQueries({ queryKey: ["workspace-research", affected] });
      if (variables.action === "refresh")
        await client.invalidateQueries({ queryKey: ["workspace-prices", affected] });
    },
  });
  function selectTicker(value: string) {
    update({ ticker: value });
    setUniverseOpen(false);
  }
  // A pinned list is already on screen: switching means searching it.
  const listOpen = universeOpen || (wide && pinned);
  function openUniverse(event: MouseEvent<HTMLElement>) {
    if (wide && pinned)
      document
        .querySelector<HTMLInputElement>(".mx-research-universe input")
        ?.focus();
    else {
      universeTrigger.current = event.currentTarget;
      setUniverseOpen(true);
    }
  }
  const position = displayed.findIndex((i) => i.ticker === ticker);
  const previous = position > 0 ? displayed[position - 1] : undefined;
  const next = position >= 0 ? displayed[position + 1] : undefined;
  // Plain keys are available only while one of the adjacent step buttons has focus.
  function step(event: KeyboardEvent<HTMLDivElement>) {
    if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey ||
        event.repeat || isImeComposing(event) || event.defaultPrevented || hasOpenDialog()) return;
    const key = event.key.toLowerCase();
    const target = key === "j" ? next : key === "k" ? previous : undefined;
    if (!target) return;
    event.preventDefault();
    selectTicker(target.ticker);
  }
  const universeHeading = (hideTitle = false) => (
    <UniverseHeading
      hideTitle={hideTitle}
      wide={wide}
      pinned={pinned}
      onPin={() => {
        setPinned(!pinned);
        setUniverseOpen(pinned);
      }}
      onSearch={() => {
        setFinderQuery("");
        setFinder(true);
      }}
    />
  );
  const universe = (
    <UniverseList
      state={universeState}
      categories={shell.data?.watchlistCategories ?? []}
      instruments={instruments}
      ticker={ticker}
      onSelect={selectTicker}
      onNavigateToIndex={() => setUniverseOpen(false)}
    />
  );
  const titles: Record<ResearchTab, string> = {
    overview: t("概览", "Overview"),
    technical: t("价格与技术", "Price & technicals"),
    valuation: t("估值", "Valuation"),
    fundamentals: t("财务与业务", "Financials & business"),
    financials: t("财务报表", "Financials"),
    analyst: t("预期与事件", "Estimates & events"),
    options: t("期权结构", "Options"),
    tracking: t("指数与跟踪", "Index & tracking"),
    peers: t("同类", "Peers"),
    ledger: t("研究记录", "Journal"),
  };
  const perspectiveTitle = (value: ResearchTab) =>
    isFund && value === "fundamentals" ? t("持仓与重叠", "Holdings & overlap") : titles[value];
  // Phone labels keep all seven lenses in view; each is part of its full title.
  const shortTitles: Record<ResearchTab, string> = {
    overview: t("概览", "Overview"),
    technical: t("价格", "Price"),
    valuation: t("估值", "Valuation"),
    fundamentals: t("财务", "Financials"),
    financials: t("财务", "Financials"),
    analyst: t("预期", "Estimates"),
    options: t("期权", "Options"),
    tracking: t("指数", "Index"),
    peers: t("同类", "Peers"),
    ledger: t("记录", "Journal"),
  };
  const finderOverlay = (
      <SecurityFinder
        opened={finder}
        onClose={() => {
          setFinder(false);
          handover.closed();
        }}
        key={finderQuery}
        initial={finderQuery || (selected ? "" : ticker)}
        onSelectIndex={() => {
          handover.chosen();
          setFinder(false);
          setUniverseOpen(false);
        }}
        onSelect={(result) => {
          handover.chosen();
          client.setQueryData(previewKey(result.ticker), result);
          update({ ticker: result.ticker, view: null, fromFund: isFund ? ticker : null });
          setFinder(false);
          setFinderQuery("");
        }}
      />
  );
  if (displayData && tabLoad && "error" in tabLoad) throw tabLoad.error;
  const pendingLens = <Panel><Pending key={ticker + tab} shape="chart" height={338}
    label={t("正在读取", "Loading ") + perspectiveTitle(tab) + "…"} /></Panel>;

  return (
    <Page
      className={researchPageClass}
      title={t("研究", "Research")}
      titleHidden
      actions={
        <>
          {/* With a stock or fund open, its name in the header is the switcher. */}
          {!selected && (
            <Button
              className="mx-universe-toggle"
              variant="secondary"
              aria-expanded={listOpen}
              onClick={openUniverse}
            >
              {t("研究清单", "Research list")}
              <ChevronDown size={16} aria-hidden="true" />
            </Button>
          )}
          {selected && (
            <>
              <div role="group" aria-label={t("切换研究对象", "Step through research list")} className="contents" onKeyDown={step}>
                <Tip describes={false} label={<>{t("上一个", "Previous")} <kbd>K</kbd></>}>
                  <Button
                    variant="outline"
                    size="icon"
                    aria-label={t("上一个", "Previous")}
                    aria-keyshortcuts="K"
                    focusableWhenDisabled
                    disabled={!previous}
                    onClick={() => previous && selectTicker(previous.ticker)}
                  >
                    <ChevronLeft size={18} aria-hidden="true" />
                  </Button>
                </Tip>
                <Tip describes={false} label={<>{t("下一个", "Next")} <kbd>J</kbd></>}>
                  <Button
                    variant="outline"
                    size="icon"
                    aria-label={t("下一个", "Next")}
                    aria-keyshortcuts="J"
                    focusableWhenDisabled
                    disabled={!next}
                    onClick={() => next && selectTicker(next.ticker)}
                  >
                    <ChevronRight size={18} aria-hidden="true" />
                  </Button>
                </Tip>
              </div>
              {!isFund && <ResearchComparison ticker={ticker} instruments={instruments} />}
            </>
          )}
          {selected && (
            <SecurityActions
              held={selected.held}
              categoriesAvailable={Boolean(shell.data?.watchlistCategories.length)}
              watchlisted={selected.watchlisted !== false}
              busy={operation.isPending || fetching && !awaitingHeldFund}
              pending={operation.isPending}
              onRefresh={() => operation.mutate({ action: "refresh" })}
              onAdd={readOnly ? () => { if (security.data) operation.mutate({ action: "add" }); } : undefined}
              addDisabled={readOnly && !security.data}
              onManage={() => setManage(true)}
              onRemove={() => {
                if (ticker) setRemoveTarget({ ticker, watchlistTicker: selected?.watchlistTicker ?? ticker });
              }}
            />
          )}
        </>
      }
    >
      {shell.isPending &&
        <LoadingStatus label={t("正在读取研究…", "Loading research…")} />}
      <QueryReadStatus label={t("研究清单", "Research list")} failed={shell.isError && !shell.data} ready={!!shell.data} error={shell.error} />
      {!shell.data ? (
        <>
          {ticker && <section className={panelClass}><h2>{ticker}</h2></section>}
          {shell.isPending ? <Pending shape="research" quiet />
            : <QueryError retry={shell.refetch} error={shell.error} />}
        </>
      ) : (
        <div
          className="min-w-0 compact-viewport:grid-cols-1 data-[pinned]:grid data-[pinned]:grid-cols-[228px_minmax(0,1fr)] data-[pinned]:[align-items:start] data-[pinned]:gap-[22px]"
          data-pinned={(pinned && wide) || undefined}
        >
          {pinned && wide && (
            <aside
              className="mx-research-universe sticky top-[20px] max-h-[calc(100vh-60px)] overflow-auto rounded-[var(--radius-panel)] border border-panel-edge bg-card p-mx-md shadow-[var(--shadow-panel)]"
              aria-label={t("研究清单", "Research list")}
            >
              <h2>{universeHeading()}</h2>
              {universe}
            </aside>
          )}
          <div className="mx-research-content flex min-w-0 flex-col gap-5 phone-viewport:gap-[var(--mx-space-section)] phone-viewport:[&>.mx-security-panel]:mb-[calc(var(--mx-space-heading)-var(--mx-space-section))] phone-viewport:[&>.mx-tab-scope>.mx-tabs]:mb-[calc(var(--mx-space-heading)-var(--mx-space-section))] [&>.mx-grid]:items-stretch [&>.mx-overview-context]:items-start">
            {candidates.length ? (
              <Panel title={t("选择上市地", "Choose a listing")}>
                <div className="flex flex-col gap-mx-md">
                  {candidates.map((item) => (
                    <Button
                      key={item.ticker}
                      variant="secondary"
                      className="h-auto justify-start py-2.5 text-left whitespace-normal"
                      onClick={() => update({ ticker: item.ticker })}
                    >
                      {item.ticker} · {item.exchange} · {item.name}
                    </Button>
                  ))}
                </div>
              </Panel>
            ) : !selected && security.isFetching ? (
              <Pending shape="research" quiet />
            ) : !selected && security.isError ? (
              <Panel>
                <Empty
                  title={t("暂时无法查找“", "Could not look up “") + ticker + "”"}
                  action={
                    <div className="flex flex-wrap items-center justify-center gap-mx-md">
                      <Button onClick={() => void security.refetch()}>{t("重试", "Retry")}</Button>
                      <Button
                        variant="secondary"
                        onClick={() => {
                          setFinderQuery(ticker);
                          setFinder(true);
                        }}
                      >
                        <Search size={16} aria-hidden="true" />
                        {t("搜索", "Search")}
                      </Button>
                    </div>
                  }
                />
              </Panel>
            ) : !selected && !ticker ? (
              <Panel>
                <div className="mx-research-start flex justify-center py-12">
                  <Button onClick={() => setFinder(true)}>
                    <Search size={16} aria-hidden="true" />
                    {t("搜索", "Search")}
                  </Button>
                </div>
              </Panel>
            ) : !selected ? (
              <Panel>
                <Empty
                  title={t("没有找到“", "No results for “") + ticker + "”"}
                  action={
                    <Button
                      onClick={() => {
                        // Open the finder already searching for this ticker.
                        setFinderQuery(ticker);
                        setFinder(true);
                      }}
                    >
                      <Search size={16} aria-hidden="true" />
                      {t("搜索", "Search")}
                    </Button>
                  }
                />
              </Panel>
            ) : (
              <>
                {params.get("fromFund") && (
                  <Button
                    variant="ghost"
                    onClick={() =>
                      update({
                        ticker: params.get("fromFund"),
                        view: "fundamentals",
                        fromFund: null,
                      })
                    }
                  >
                    {t("返回基金持仓", "Back to fund holdings")} ·{" "}
                    {params.get("fromFund")}
                  </Button>
                )}
                <SecurityHeader
                  ticker={ticker}
                  selected={selected}
                  quote={quote}
                  quotePending={lens.isPending || headerQuote.isFetching}
                  failure={failure && (failure.dataUpdatedAt || shown?.updatedAt) ? {
                    updatedAt: failure.dataUpdatedAt || shown!.updatedAt,
                    retry: failure.refetch,
                  } : publicationFailure}
                  listOpen={listOpen}
                  onSwitch={openUniverse}
                />
                {restrictedLink && readOnly && restrictedLink.ticker === ticker && (
                  <p className="mb-0 mt-0 text-sm text-muted-foreground" role="status">
                    {enrolledTabs.includes(restrictedLink.view)
                      ? t("加入研究清单后可查看“", "Add to the research list to open “") +
                        perspectiveTitle(restrictedLink.view) + t("”。", "”.")
                      : t("此视角不可用，已显示概览。", "This perspective is unavailable. Showing Overview.")}
                  </p>
                )}
                <TabsScope value={tab === "financials" ? "fundamentals" : tab} onChange={(v) => {
                  setRestrictedLink(undefined);
                  update({
                    view: v === "overview" ? null : v,
                    fundMode: null, analystView: v === "analyst" ? "ratings" : null, valuationView: null, estimateRef: null,
                    technicalView: null, financialMode: null,
                  }, { focusResearchSection: false });
                }}>
                <Tabs
                  label={t("研究视角", "Research perspectives")}
                  value={tab === "financials" ? "fundamentals" : tab}
                  options={availableTabs.map((value) => ({
                    value,
                    onIntent: () => preloadResearchTab(researchTabLoader(value, isFund)),
                    label: perspectiveTitle(value),
                    short: isFund && value === "fundamentals" ? t("持仓", "Holdings")
                      : shortTitles[value],
                  }))}
                />
                <TabPanel value={tab === "financials" ? "fundamentals" : tab} className="mx-research-lens flex min-w-0 flex-col [gap:inherit]">
                {tab === "overview" && <QueryReadStatus key={ticker} label={t("价格图表", "Price chart")}
                  failed={runtime.status === "failed" && !!shown} ready={runtime.status === "ready" && !!shown} />}
                <QueryReadStatus key={ticker + tab} label={perspectiveTitle(tab)}
                  failed={lens.isError && !displayData && selected.status !== "failed" && !technicalPrice}
                  ready={!!displayData && !waitingForTabCode && !lens.isError} error={lens.error} />
                {failure && shown && isReadTimeout(failure.error) && <Notice tone="warn">
                  {t("研究请求超时，仍显示上一次资料。", "Research request timed out. Showing the previous reading.")}
                </Notice>}
                {operation.isError && (
                  <Notice tone="bad">
                    {t("操作未完成：", "The action did not complete: ")}
                    {operation.error.message}
                  </Notice>
                )}
                {awaitingHeldFund && !shown && !technicalPrice && tab !== "options" && tab !== "ledger" ? (
                  <FundPending ticker={ticker} runId={revision ?? undefined} />
                ) : waitingForResearch ? (
                  tab === "overview" && prices.data && runtime.status === "ready"
                    ? <PricePreview ticker={ticker} query={prices} pending />
                    : pendingLens
                ) : (
                <div className={dataBodyClass + " mx-research-read grid gap-[inherit]"} aria-busy={switching || undefined}>
                {tab === "overview" && !prices.isPlaceholderData && (prices.data?.publishedSeriesId || prices.data?.observedSeriesId) && <PositionReading
                  security={{ticker: prices.data.ticker, published_series_id: (prices.data.publishedSeriesId || prices.data.observedSeriesId)!}} snapshotId={prices.data.snapshotId ?? shell.data?.status.runId ?? undefined} />}
                {tab === "overview" && shown && (!isFund || selected.status !== "pending") && (runtime.status === "failed"
                  ? <QueryError retry={runtime.retry} />
                  : <PricePreview ticker={ticker} query={prices} summary={displayData?.technicalSummary} />
                )}
                {technicalPrice && (
                            <TechnicalWorkspace
                              key={ticker}
                              ticker={ticker}
                              runId={revision ?? ""}
                              snapshotId={shell.data?.status.runId ?? undefined}
                              data={displayData}
                              pending={lens.isPending}
                              error={lens.isError}
                              retry={() => { void lens.refetch(); }}
                              seasonality={isFund ? undefined : <SeasonalitySection ticker={ticker} revision={revision} preview={readOnly}
                                summaryReady={!!currentLens} summaryRunId={displayData?.runId} />}
                            />
                )}
                {technicalPrice ? null : selected.status === "failed" && !displayData ? (
                  <Panel>
                    <Empty
                      title={t(
                        "这次研究更新没有完成",
                        "This research update did not complete",
                      )}
                      description={t(
                        "检查数据状态或重试更新。",
                        "Check data status or retry the update.",
                      )}
                      action={
                        <Button
                          onClick={() =>
                            operation.mutate({ action: "refresh" })
                          }
                        >
                          {t("重新更新", "Retry update")}
                        </Button>
                      }
                    />
                  </Panel>
                ) : lens.isError && !displayData ? (
                  <QueryError retry={lens.refetch} error={lens.error}
                    title={t("暂时无法读取“", "Could not load “") + perspectiveTitle(tab) + "”"} />
                ) : (
                  displayData && (
                    <>
                      {tab === "overview" && (
                        <>
                          {isFund ? (
                            <FundWorkbench
                              mode="overview"
                              data={displayData}
                              onExplore={exploreHolding}
                            />
                          ) : (
                            <CompanyOverview
                              data={displayData}
                              gics={selected.gics}
                              financialsAvailable={availableTabs.includes("fundamentals")}
                            />
                          )}
                        </>
                      )}
                      {tab === "valuation" && !isFund && ValuationWorkbench && (
                        <ValuationWorkbench key={displayData.ticker} publication={shell.data?.status.runId} data={displayData} revision={revision} price={price} />
                      )}
                      {tab === "fundamentals" &&
                        (isFund ? (
                          <FundWorkbench
                            mode="holdings"
                            data={displayData}
                            onExplore={exploreHolding}
                          />
                        ) : FinancialWorkbench && (
                          <FinancialWorkbench key={ticker} data={displayData} ticker={ticker} revision={revision} preview={readOnly}
                            earningsBrief={earnings} />
                        ))}
                      {tab === "financials" &&
                        (isFund ? (
                          <FundWorkbench
                            mode="holdings"
                            data={displayData}
                            onExplore={exploreHolding}
                          />
                        ) : FinancialWorkbench && (
                          <FinancialWorkbench
                            key={ticker}
                            data={displayData}
                            initialMode="income"
                            ticker={ticker}
                            revision={revision}
                            preview={readOnly}
                            earningsBrief={earnings}
                          />
                        ))}
                      {isFund && (tab === "tracking" || tab === "peers") && (
                        <FundWorkbench
                          mode={tab}
                          data={displayData}
                          onExplore={exploreHolding}
                          usPeers={instruments.find((item) => item.ticker === displayData.ticker)?.usFundPeers}
                        />
                      )}
                      {tab === "analyst" && !isFund && (
                        <AnalystView earningsBrief={tab === "analyst" ? earnings : null} key={ticker} data={displayData} revision={revision} price={price} />
                      )}
                      {tab === "options" && OptionsView && <OptionsView key={displayData.ticker} data={displayData} />}
                      {tab === "ledger" && ResearchNotebook && (
                        <>
                          <ResearchNotebook key={ticker} data={displayData} fund={isFund} />
                          {isFund && <FundJournal data={displayData} />}
                        </>
                      )}
                    </>
                  )
                )}
                </div>
                )}
                </TabPanel>
                </TabsScope>
              </>
            )}
          </div>
        </div>
      )}
      <WorkspaceSheet
        open={universeOpen}
        finalFocus={universeTrigger}
        onClose={() => setUniverseOpen(false)}
        title={t("研究清单", "Research list")}
        headerActions={universeHeading(true)}
        headerClassName="[&>.tm-overlay-title]:me-auto"
        closeLabel={t("关闭研究清单", "Close research list")}
        width={360}
      >
        {universe}
        {universeOpen && finderOverlay}
      </WorkspaceSheet>
      {!universeOpen && finderOverlay}
      <WorkspaceDialog
        open={manage}
        onClose={() => setManage(false)}
        title={t("研究分类", "Research category")}
        className="mx-category-dialog"
      >
        <SelectPicker
          disabled={operation.isPending}
          label={t("选择分类", "Choose category")}
          value={selected?.categoryId}
          options={(shell.data?.watchlistCategories ?? []).map((c) => ({
            value: c.id,
            label: t(c.labelZh, c.labelEn),
          }))}
          onChange={(v) =>
            v && operation.mutate({ action: "move", categoryId: v })
          }
        />
      </WorkspaceDialog>
      <WorkspaceAlertDialog
        open={removeTarget !== null}
        onClose={() => setRemoveTarget(null)}
        preventDismiss={operation.isPending}
        title={removeTarget ? t("从研究清单移除 ", "Remove ") + removeTarget.ticker + t("？", " from the research list?") : ""}
      >
        <div className="flex flex-wrap items-center justify-end gap-mx-md">
          <Button data-autofocus variant="secondary" disabled={operation.isPending} onClick={() => setRemoveTarget(null)}>
            {t("取消", "Cancel")}
          </Button>
          <Button
            variant="destructive"
            loading={operation.isPending}
            loadingLabel={t("移除中…", "Removing…")}
            onClick={() => removeTarget && operation.mutate({ action: "remove", target: removeTarget })}
          >
            {t("移除", "Remove")}
          </Button>
        </div>
      </WorkspaceAlertDialog>
    </Page>
  );
}
