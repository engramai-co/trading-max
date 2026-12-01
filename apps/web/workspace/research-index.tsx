"use client";

import { formHelpClass, textLinkClass } from "@/ui/workspace-primitives";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { WorkspaceSheet } from "./overlay";
import { useAssistant } from "./assistant/context";
import { ChevronDown, Ellipsis, Trash } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useCallback, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent } from "react";
import { quoteUnit, quoteValue } from "./financial-values";
import { useComputedColorScheme } from "@/components/color-scheme-provider";
import { useLocale } from "@/components/locale-provider";
import { Button } from "@/components/ui/button";
import { wrappingTableLinkClass } from "@/components/ui/table-styles";
import { researchShellKey } from "@/lib/dashboard-query";
import type { ResearchShell } from "@/lib/types";
import { cn } from "@/lib/utils";
import { formatCalendarDate, formatCurrency, formatDateTime, formatDeltaPercent, formatNumber, formatPercent } from "@/ui/formatters";
import { api, readApi, safeUrl } from "./data";
import { useDemonstration } from "./demonstration";
import { EvidenceTable } from "./evidence-table";
import { Empty, Facts, Help, Page, Panel, Pending, QueryError, QueryReadStatus, TabPanel, Tabs, TabsScope, Tip, useCopy } from "./foundation";
import Link from "./link";
import {
  indexHref, researchIndexHref, useIndexCatalog,
  type IndexComposition, type IndexConstituent, type IndexIdentity, type IndexProduct, type IndexResearch,
} from "./market-indices-data";
import { useListedIndices } from "./listed-indices";
import { ResearchIndexChart } from "./research-index-chart";
import { SecurityFinder, useSearchHandover } from "./research-finder";
import { SecuritySwitcher } from "./research-header";
import { TechnicalScoreCard } from "./research-technical";
import { researchActionsClass, researchPageClass, securityAmountClass } from "./research-styles";
import { UniverseHeading, UniverseList, useResearchUniverse } from "./research-universe";
import { useRouteState } from "./route-state";
import { heatMix, neighbour, type Direction, type Tile } from "./sectors-data";
import { changeTone } from "./sectors-map";
import { fitTileLabel, scaleNormalisedTiles, TILE_TIER_PADDING, TILE_TIER_TEXT, useMeasuredBox } from "./tile-layout";
import { SelectPicker } from "./picker";

const views = ["overview", "price", "constituents", "tracking"] as const;
type Copy = ReturnType<typeof useCopy>;

function variantLabel(index: IndexIdentity, t: Copy) {
  if (index.kind === "etf-price") return t("ETF 市价", "ETF market price");
  if (index.kind === "volatility") return t("隐含波动率", "Implied volatility");
  return ({
    PR: t("价格指数", "Price return"),
    NR: t("净回报", "Net return"),
    GR: t("总回报", "Gross total return"),
    TR: t("总回报 · 税务口径未核实", "Total return · tax basis unverified"),
  })[index.variant ?? "PR"];
}

export function IndexResearchWorkspace() {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const demonstration = useDemonstration();
  const assistant = useAssistant();
  const { params, update } = useRouteState("push");
  const [finder, setFinder] = useState(false);
  const [finderQuery, setFinderQuery] = useState("");
  // Search hands over a security that is not in the research list; the index stays open beneath.
  const handover = useSearchHandover((text) => {
    setFinderQuery(text);
    setFinder(true);
  });
  const [listOpen, setListOpen] = useState(false);
  const listTrigger = useRef<HTMLElement>(null);
  const listSheet = useRef<HTMLElement>(null);
  const indexHeading = useRef<HTMLHeadingElement>(null);
  const navigatingFrom = useRef<string | null>(null);
  const rememberListSheet = useCallback((button: HTMLButtonElement | null) => {
    if (button) listSheet.current = button.closest<HTMLElement>('[data-slot="sheet-content"]');
  }, []);
  function openList(event: React.MouseEvent<HTMLElement>) {
    navigatingFrom.current = null;
    listTrigger.current = event.currentTarget;
    setListOpen(true);
  }
  const catalog = useIndexCatalog();
  const catalogue = catalog.data ?? [];
  const id = params.get("index") ?? "";
  const index = catalogue.find((item) => item.id === id);
  useLayoutEffect(() => {
    if (listOpen || navigatingFrom.current == null || navigatingFrom.current === id || !index) return;
    const switcher = indexHeading.current?.querySelector("button");
    if (switcher) {
      switcher.focus({ preventScroll: true });
      navigatingFrom.current = null;
    }
  }, [id, index, listOpen]);
  const shell = useQuery({
    queryKey: researchShellKey,
    queryFn: ({ signal }) => readApi<ResearchShell>("/research/shell", signal),
    enabled: listOpen || assistant.ready && !demonstration,
    retry: 0,
  });
  const instruments = shell.data?.instruments ?? [];
  const universe = useResearchUniverse(instruments);
  const view = views.find((value) => value === params.get("view")) ?? "overview";
  const overview = useQuery({
    queryKey: ["index-research", id, "overview"],
    queryFn: ({ signal }) => api<IndexResearch>(`/indices/${id}/research?view=overview`, { signal }),
    enabled: Boolean(index && !demonstration),
    staleTime: 60_000,
    retry: 0,
  });
  const selected = useQuery({
    queryKey: ["index-research", id, view],
    queryFn: ({ signal }) => api<IndexResearch>(`/indices/${id}/research?view=${view}`, { signal }),
    enabled: Boolean(index && (view === "tracking" || view === "constituents") && !demonstration),
    staleTime: 60_000,
    retry: 0,
  });
  const quote = overview.data?.quote;
  const tabLabels = {
    overview: { label: t("概览", "Overview"), short: t("概览", "Overview") },
    price: { label: t("价格与走势", "Price & trend"), short: t("走势", "Price") },
    constituents: { label: t("成分与权重", "Constituents & weights"), short: t("成分", "Members") },
    tracking: { label: t("跟踪产品", "Tracking products"), short: t("跟踪产品", "Products") },
  };
  const name = index ? t(index.nameZh, index.name) : "";
  const openTicker = (ticker: string) => {
    setListOpen(false);
    update({ type: null, index: null, view: null, ticker });
  };
  const finderOverlay = (
      <SecurityFinder opened={finder} key={finderQuery} initial={finderQuery} onClose={() => {
        setFinder(false);
        handover.closed();
      }} onSelectIndex={() => {
        handover.chosen();
        setFinder(false);
        setListOpen(false);
      }} onSelect={(security) => {
        handover.chosen();
        update({ type: null, index: null, view: null, ticker: security.ticker });
        setFinder(false);
      }} />
  );
  return (
    <Page title={t("研究", "Research")} titleHidden className={cn(researchPageClass, "mx-index-research tabular-nums")} actions={
      index && <IndexListActions id={index.id} />
    }>
      <QueryReadStatus key={id} label={t("指数清单", "Index catalog")} failed={catalog.isError} ready={!!index && !catalog.isError} error={catalog.error} />
      {catalog.isPending ? <Pending shape="research" quiet /> : catalog.isError
        ? <QueryError retry={catalog.refetch} /> : !index
          ? <Panel><Empty headingLevel={2}
            title={id ? t("未找到此指数", "Index not found") : t("选择一个指数", "Choose an index")}
            action={<Button variant="secondary" aria-expanded={listOpen} onClick={(event) => {
              universe.setCategory("indices");
              universe.setFilter("");
              universe.setHeldOnly(false);
              openList(event);
            }}>
              {t("研究清单", "Research list")}
              <ChevronDown size={16} aria-hidden="true" />
            </Button>}
          /></Panel> : <>
            <Panel className="mx-index-research-hero mb-[18px] flex items-center justify-between gap-x-7 gap-y-4 research-index-phone:flex-col research-index-phone:items-start research-index-phone:gap-2">
              <div className="min-w-0">
                <h2 ref={indexHeading} className="m-0 text-[clamp(22px,2.4vw,32px)] leading-[1.24] tracking-[-.025em]">
                  <SecuritySwitcher name={name} open={listOpen} onClick={openList} />
                </h2>
                <div className="mt-[7px] flex flex-wrap items-center gap-x-2.5 gap-y-[5px] text-xs text-muted-foreground">
                  <span>{[index.compiler, variantLabel(index, t), index.kind === "etf-price" ? quoteUnit(index.currency).currency : index.currency].filter(Boolean).join(" · ")}</span>
                </div>
              </div>
              {quote?.level != null ? <div className="mx-index-research-level flex min-w-0 max-w-full flex-wrap items-baseline justify-end gap-x-2.5 gap-y-0.5 text-right research-index-phone:justify-start research-index-phone:text-left">
                <strong className="min-w-0 max-w-full text-[clamp(25px,3vw,37px)] font-semibold tracking-[-.025em]"><span className={securityAmountClass}>{index.kind === "etf-price" ? quoteValue(quote.level, index.currency, { style: "number" }) : formatNumber(quote.level, locale, { maximumFractionDigits: 2 })}</span></strong>
                {quote.change != null && <span className={quote.change > 0 ? "mx-up" : quote.change < 0 ? "mx-down" : ""}>
                  {index.kind === "volatility" ? formatNumber(quote.change, locale, { signDisplay: "exceptZero", maximumFractionDigits: 2 }) : formatDeltaPercent(quote.change, locale, 2)}
                </span>}
                {quote.asOf && <small className={cn("basis-full text-xs research-index-phone:basis-auto", quote.state === "stale" ? "text-warning" : "text-muted-foreground")}>
                  {quote.state === "stale" ? t("未更新", "Stale") + " · " : ""}
                  {quote.state === "observed" && quote.sessionDate
                    ? formatCalendarDate(quote.sessionDate, locale)
                    : formatDateTime(quote.asOf, locale, timeZone)}
                </small>}
              </div> : !overview.isPending || demonstration ? <span>{t("无报价", "No quote")}</span> : null}
            </Panel>
            <TabsScope value={view} onChange={(next) => update({ view: next === "overview" ? null : next })}>
              <Tabs label={t("研究视角", "Research perspectives")} value={view}
                options={views.map((value) => ({ value, ...tabLabels[value] }))} />
              <TabPanel value={view} className="grid min-w-0 gap-3.5 *:min-w-0">
              {view === "overview" && <QueryReadStatus key={id} label={name}
                failed={overview.isError} ready={!!overview.data && !overview.isError} error={overview.error} />}
              {view !== "overview" && view !== "price" && <QueryReadStatus key={id + view} label={name}
                failed={selected.isError} ready={!!selected.data && !selected.isError} error={selected.error} />}
              {view === "price" ? <ResearchIndexChart key={index.id} index={index} catalogue={catalogue} snapshotId={shell.data?.status.runId ?? undefined} demonstration={demonstration} />
                : view === "overview" ? <>
                  <ResearchIndexChart key={index.id} index={index} catalogue={catalogue} snapshotId={shell.data?.status.runId ?? undefined} preview demonstration={demonstration} />
                  {overview.isError ? <QueryError retry={overview.refetch} /> : overview.data
                    ? <IndexOverview index={index} data={overview.data} /> : null}
                </> : selected.isPending && !demonstration ? <Pending shape="research" quiet />
                  : selected.isError ? <QueryError retry={selected.refetch} />
                    : view === "constituents" ? <IndexMembers index={index} basket={selected.data?.composition} />
                      : <TrackingProducts products={selected.data?.products ?? []} />}
              </TabPanel>
            </TabsScope>
            <Link className={textLinkClass + " mt-2.5 inline-block py-[9px]"} href={indexHref(index)}>
              {t("在市场页查看", "Open in Markets")}
            </Link>
          </>}
      {!listOpen && finderOverlay}
      <WorkspaceSheet
        open={listOpen}
        closeRef={rememberListSheet}
        finalFocus={() => {
          const focus = document.activeElement;
          // The exiting sheet may finish after the user has focused a different control.
          if (focus && focus !== document.body && !listSheet.current?.contains(focus)) return false;
          return indexHeading.current?.querySelector("button") ?? listTrigger.current;
        }}
        onClose={() => setListOpen(false)}
        title={t("研究清单", "Research list")}
        closeLabel={t("关闭研究清单", "Close research list")}
        headerClassName="[&>.tm-overlay-title]:me-auto"
        headerActions={<UniverseHeading hideTitle wide={false} pinned={false} onPin={() => undefined}
          onSearch={() => { setFinderQuery(""); setFinder(true); }} />}
        width={360}
      >
        <QueryReadStatus label={t("研究清单", "Research list")} failed={shell.isError} ready={!!shell.data && !shell.isError} error={shell.error} />
        {shell.isError ? <QueryError retry={shell.refetch} /> : <UniverseList
          state={universe}
          categories={shell.data?.watchlistCategories ?? []}
          instruments={instruments}
          ticker=""
          indexId={id}
          onSelect={openTicker}
          onNavigateToIndex={() => {
            navigatingFrom.current = id;
            setListOpen(false);
          }}
        />}
        {listOpen && finderOverlay}
      </WorkspaceSheet>
    </Page>
  );
}

/** The same list action as a stock or fund: add it, or remove it from the ··· menu. */
function IndexListActions({ id }: { id: string }) {
  const t = useCopy();
  const listed = useListedIndices();
  return (
    <div className={researchActionsClass}>
      {listed.has(id) ? <DropdownMenu modal={false}>
        <DropdownMenuTrigger render={<Button variant="ghost" size="icon" aria-label={t("更多操作", "More actions")}>
            <Ellipsis size={20} aria-hidden="true" />
          </Button>} />
        <DropdownMenuContent align="end">
          <DropdownMenuItem onClick={() => listed.remove(id)}>
            <Trash size={16} aria-hidden="true" />
            {t("从研究清单移除", "Remove from research list")}
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu> : <Button onClick={() => listed.add(id)}>{t("加入研究清单", "Add to research list")}</Button>}
    </div>
  );
}

function IndexOverview({ index, data }: { index: IndexIdentity; data: IndexResearch }) {
  const t = useCopy();
  const { locale } = useLocale();
  const basket = data.composition;
  return <>
    {(data.technical || basket || data.valuation || data.exposure) && <Panel title={t("指数概况", "Index overview")}>
      <div className="flex flex-wrap gap-x-[30px] gap-y-2.5 [&>:last-child]:flex-1">
        {data.technical && <TechnicalScoreCard data={data.technical} compact />}
        <Facts rows={[
          ...(basket?.up != null ? [[t("涨 / 平 / 跌 / 未覆盖", "Up / Flat / Down / Uncovered"),
            [basket.up, basket.flat, basket.down, basket.uncovered].map((value) => value ?? "—").join(" / ")]] as const : []),
          ...(data.valuation?.pe != null ? [[t("市盈率", "P/E"),
            formatNumber(data.valuation.pe, locale, { maximumFractionDigits: 1 }) + " · " + data.valuation.source]] as const : []),
          ...(data.exposure ? [[t("已匹配敞口", "Matched exposure"),
            <span key="my-exposure">{data.exposure.matchedIsins === 0
              ? t("没有匹配的持仓", "No matching holdings")
              : formatCurrency(data.exposure.totalGbp, locale, "GBP")}
              <Help label={t("我的敞口口径", "My exposure basis")}>
                <p>{(data.exposure.matchedIsins === 1
                  ? t("按成分 ISIN 合并直接持股与基金穿透。已匹配到 {count} 个 ISIN。", "Direct and fund look-through holdings are folded by constituent ISIN. {count} ISIN matched.")
                  : t("按成分 ISIN 合并直接持股与基金穿透。已匹配到 {count} 个 ISIN。", "Direct and fund look-through holdings are folded by constituent ISIN. {count} ISINs matched.")
                ).replace("{count}", String(data.exposure.matchedIsins))}</p>
                <p>{t("直接", "Direct")} {formatCurrency(data.exposure.directGbp, locale, "GBP")} · {t("穿透", "Look-through")} {formatCurrency(data.exposure.lookThroughGbp, locale, "GBP")}</p>
                <p>{formatCalendarDate(data.exposure.asOf, locale)}</p>
              </Help>
            </span>]] as const : []),
        ].map(([label, value]) => [label, value])} />
      </div>
    </Panel>}
    {!!data.products?.length && <Panel title={t("跟踪产品", "Tracking products")} action={
      <Link className={textLinkClass} href={researchIndexHref(index, "tracking")}>{t("查看全部", "View all")}</Link>
    }>
      <ProductRows products={data.products.slice(0, 3)} simple />
    </Panel>}
  </>;
}

function relation(value: IndexProduct["relationship"], t: Copy) {
  return ({
    exact: t("同基准", "Same benchmark"),
    "same-family-other-variant": t("同系列，口径不同", "Same family, different basis"),
    "similar-exposure": t("相似敞口", "Similar exposure"),
    "related-different-structure": t("相关但结构不同", "Related, different structure"),
    unconfirmed: t("对冲口径未确认", "Hedged comparison unconfirmed"),
  })[value];
}

function ProductRows({ products, simple = false }: { products: IndexProduct[]; simple?: boolean }) {
  const t = useCopy();
  const { locale } = useLocale();
  return <ul className="m-0 list-none p-0">
    {products.map((fund) => <li key={fund.isin} className="grid grid-cols-2 items-start gap-x-[18px] gap-y-2 border-t border-border py-2.5">
      <div className="grid gap-[3px] wrap-anywhere">
        <Link className={textLinkClass} href={`/research?ticker=${encodeURIComponent(fund.ticker)}`}>{fund.ticker}</Link>
        <span>{fund.name !== fund.ticker ? fund.name : ""}</span>
        {!simple && <small className="text-muted-foreground">{[fund.domicile, fund.shareCurrency, fund.hedged ? t("对冲", "Hedged") : t("未对冲", "Unhedged"),
          fund.replication, fund.incomeUse].filter(Boolean).join(" · ")}</small>}
      </div>
      <div className="grid gap-[3px] text-right wrap-anywhere">
        <span>{relation(fund.relationship, t)}</span>
        {fund.valueGbp != null && <strong className="max-w-full overflow-x-auto whitespace-nowrap">{formatCurrency(fund.valueGbp, locale, "GBP")}</strong>}
        {!simple && (fund.expenseRatio != null || fund.size != null || fund.trackingDifference != null) && <small className="text-muted-foreground">
          {[
            fund.expenseRatio != null ? `TER ${formatPercent(fund.expenseRatio, locale, 2)}` : null,
            fund.size != null && fund.sizeCurrency ? [fund.sizeBasis === "share-class" ? t("份额类别资产", "Share-class assets") : t("基金资产", "Fund assets"),
              formatCurrency(fund.size, locale, fund.sizeCurrency, 0)].join(" ") : null,
            fund.trackingDifference != null ? [t("年化跟踪差", "Annualised tracking difference"), formatDeltaPercent(fund.trackingDifference, locale, 2)].join(" ") : null,
          ].filter(Boolean).join(" · ")}
        </small>}
        {!simple && safeUrl(fund.evidenceUrl) && <a className={textLinkClass} href={fund.evidenceUrl} target="_blank" rel="noreferrer">{t("发行商", "Issuer")} · {formatCalendarDate(fund.evidenceDate, locale)}</a>}
      </div>
    </li>)}
  </ul>;
}

function TrackingProducts({ products }: { products: IndexProduct[] }) {
  const t = useCopy();
  const groups: { key: IndexProduct["group"]; label: string }[] = [
    { key: "held", label: t("我持有", "I hold") },
    { key: "same-benchmark", label: t("同基准", "Same benchmark") },
    { key: "same-family", label: t("同系列，口径不同", "Same family, different basis") },
    { key: "similar", label: t("相似敞口", "Similar exposure") },
    { key: "related", label: t("相关但结构不同", "Related, different structure") },
  ];
  return <Panel title={t("跟踪产品", "Tracking products")}>
    {groups.map(({ key, label }) => {
      const matching = products.filter((fund) => fund.group === key);
      if (!matching.length && key !== "same-benchmark") return null;
      return <section key={key} className="[&+section]:mt-4" aria-label={label}>
        <h3 className="m-0 mb-1 text-sm">{label}</h3>
        {matching.length ? <ProductRows products={matching} /> : <p className={formHelpClass}>{
          products.some((fund) => fund.group === "held" && fund.relationship === "exact")
            ? t("尚无其他已核实基金", "No other verified funds yet") : t("尚无已核实基金", "No verified funds yet")
        }</p>}
      </section>;
    })}
  </Panel>;
}

function IndexMembers({ index, basket }: { index: IndexIdentity; basket?: IndexComposition | null }) {
  const t = useCopy();
  const { locale } = useLocale();
  const [sort, setSort] = useState("weight");
  const [sortStatus, setSortStatus] = useState("");
  const sortOptions = [{ value: "weight", label: t("按权重", "By weight") }, { value: "move", label: t("按涨跌", "By move") }, { value: "name", label: t("按代码", "By ticker") }];
  const rows = (basket?.members ?? []).toSorted((a, b) => sort === "name"
    ? a.ticker.localeCompare(b.ticker) : sort === "move" ? (b.move ?? -Infinity) - (a.move ?? -Infinity) : b.weight - a.weight);
  const raw = basket?.members ?? [];
  const concentration = raw.slice(0, 10).reduce((sum, row) => sum + row.weight, 0);
  const weight = raw.reduce((sum, row) => sum + row.weight, 0);
  const effective = raw.length ? weight ** 2 / raw.reduce((sum, row) => sum + row.weight ** 2, 0) : undefined;
  return <>
    <Panel title={t("成分与权重", "Constituents & weights")} action={basket && <SelectPicker
      className="phone:w-[135px]"
      aria-label={t("成分排序", "Sort constituents")} value={sort} onChange={(next) => {
        const criterion = next ?? "weight";
        const label = sortOptions.find((option) => option.value === criterion)?.label;
        if (criterion === sort || !label) return;
        setSort(criterion);
        setSortStatus(t("已排序：", "Sorted ") + label.toLocaleLowerCase(locale) + t("，", ", ") + rows.length + t(" 个成分", " constituents"));
      }}
      options={sortOptions} />}>
      <p role="status" className="sr-only">{sortStatus}</p>
      {!basket ? <Empty title={index.id === "nikkei-225"
        ? t("日经 225 按价格加权，暂无已验证权重。", "Nikkei 225 is price weighted. Verified weights are unavailable.")
        : t("暂无已确认的成分篮子", "No verified constituent basket")} /> : <>
        <div className="flex flex-wrap items-center gap-x-2.5 gap-y-[5px] text-xs text-muted-foreground">
          {basket.sourceUrl && safeUrl(basket.sourceUrl)
            ? <a className={textLinkClass} href={basket.sourceUrl} target="_blank" rel="noreferrer">{basket.source}</a> : basket.source}
          <span>{basket.basketBasis === "market-proxy" ? t("市场代理篮子", "Market proxy basket")
            : basket.basketBasis === "official" ? t("官方价格权重", "Official price weights") : t("发行商组合", "Issuer basket")}</span>
          <time dateTime={basket.holdingsDate}>{formatCalendarDate(basket.holdingsDate, locale)}</time>
          {basket.sessionDate && basket.sessionDate !== basket.holdingsDate &&
            <span>{t("行情", "Quotes")} {formatCalendarDate(basket.sessionDate, locale)}</span>}
          {basket.coverage != null && <span>{t("行情覆盖", "Price coverage")} {formatPercent(basket.coverage, locale, 1)}</span>}
        </div>
        <Facts rows={[
          [t("成分数", "Constituents"), rows.length],
          [t("前十权重", "Top-ten weight"), formatPercent(concentration, locale, 1)],
          [t("有效成分数", "Effective constituents"), formatNumber(effective, locale, { maximumFractionDigits: 1 })],
        ]} />
        {rows.length > 0 && <Heatmap rows={raw} />}
        <EvidenceTable label={t("成分权重", "Constituent weights")} rows={rows} rowKey={(row) => row.ticker + ":" + (row.isin ?? "")} className="tm-constituent-table" compactRecords
          sort={{ column: sort === "name" ? 0 : sort === "move" ? 2 : 1, direction: sort === "name" ? "ascending" : "descending" }} columns={[
          { label: t("名称", "Name"), value: (row, { compact }) => <Link className={cn(textLinkClass, !compact && wrappingTableLinkClass)} href={`/research?ticker=${encodeURIComponent(row.ticker)}`}>
            {row.ticker}{row.ticker !== row.name ? " · " + row.name : ""}
          </Link> },
          { label: t("权重", "Weight"), numeric: true, value: (row) => formatPercent(row.weight, locale, 2) },
          { label: t("涨跌", "Move"), numeric: true, value: (row) => formatDeltaPercent(row.move, locale, 2) },
          { label: t("板块 · 国家/地区", "Sector · Country"), value: (row) => [row.industry, row.country].filter(Boolean).join(" · ") || "—" },
        ]} />
      </>}
    </Panel>
    {basket && (basket.up != null || basket.waterfall?.length) && <IndexBreadth basket={basket} />}
  </>;
}

const HEATMAP_GAP = 2;
const HEATMAP_ARROWS: Record<string, Direction> = {
  ArrowLeft: "left",
  ArrowRight: "right",
  ArrowUp: "up",
  ArrowDown: "down",
};

function constituentKey(row: IndexConstituent) {
  return row.isin ?? row.ticker;
}

function Heatmap({ rows }: { rows: IndexConstituent[] }) {
  const t = useCopy();
  const { locale } = useLocale();
  const scheme = useComputedColorScheme("dark");
  const host = useRef<HTMLDivElement>(null);
  const { size, measure, budgets } = useMeasuredBox(host);
  const positive = useMemo(() => rows.filter((row) => row.weight > 0), [rows]);
  const [activeKey, setActiveKey] = useState<string | null>(null);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);

  const laid = useMemo(
    () =>
      scaleNormalisedTiles(positive, size, HEATMAP_GAP).map(({ item, x, y, w, h }) => ({
        key: constituentKey(item),
        row: item,
        x,
        y,
        w,
        h,
      })),
    [positive, size],
  );

  const navTiles = useMemo<Tile[]>(() => laid.map(({ key, x, y, w, h }) => ({ key, x, y, w, h })), [laid]);
  const currentTabKey = laid.some((item) => item.key === activeKey) ? activeKey : (laid[0]?.key ?? null);
  const inspected = laid.find((item) => item.key === selectedKey)?.row ?? null;

  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, key: string) => {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const direction = HEATMAP_ARROWS[event.key];
    if (!direction) return;
    const next = neighbour(navTiles, key, direction);
    if (!next) return;
    event.preventDefault();
    setActiveKey(next);
    setSelectedKey(next);
    const target = host.current?.querySelector<HTMLButtonElement>('[data-key="' + CSS.escape(next) + '"]');
    target?.focus();
    target?.scrollIntoView({ block: "nearest", inline: "nearest" });
  };

  return (
    <figure aria-label={t("成分热图", "Constituent heatmap")} className="mx-0 my-4">
      <div
        ref={host}
        className="mx-index-research-heatmap relative min-h-[clamp(215px,27vw,350px)] overflow-clip rounded-[var(--radius-heat-tile)] bg-card"
        role="group"
        aria-label={t("成分热图", "Constituent heatmap")}
      >
        {laid.map(({ key, row, x, y, w, h }) => {
          const tileTone = row.move == null ? "missing" : changeTone(row.move);
          const hasMissingBorder = tileTone === "missing" && w >= 6 && h >= 6;
          const moveFull = row.move == null ? t("无报价", "No quote") : formatDeltaPercent(row.move, locale, 2);
          const moveShort = row.move == null ? "—" : formatDeltaPercent(row.move, locale, 1);
          const fit = fitTileLabel({
            names: { full: row.ticker },
            change: moveFull,
            rounded: moveShort,
            width: hasMissingBorder ? w - 2 : w,
            height: hasMissingBorder ? h - 2 : h,
            measure,
            tiers: budgets.tiers,
            startTier: "compact",
            allowWrap: false,
            allowInline: true,
            allowTight: true,
            gapX: budgets.gapInline,
            gapY: budgets.gapStack,
          });
          const weightText = formatPercent(row.weight, locale, 2);
          const spoken = [row.ticker, row.name && row.name !== row.ticker ? row.name : null, weightText, moveFull]
            .filter(Boolean)
            .join(" · ");
          const selected = selectedKey === key;
          return (
            <Tip
              key={key}
              describes={false}
              label={
                <span className="mx-tooltip-stack grid gap-px [&>span:first-child]:font-semibold">
                  <span>{row.ticker}{row.name && row.name !== row.ticker ? " · " + row.name : ""}</span>
                  <span>{weightText} · {moveFull}</span>
                </span>
              }
            >
              <button
                type="button"
                className={cn(
                  "tm-heat-surface tm-tile-interactive absolute m-0 flex items-center justify-center overflow-clip rounded-[var(--radius-heat-tile)] border-0 text-center text-foreground [--tm-tile-radius:var(--radius-heat-tile)]",
                  fit.inline ? "flex-row gap-1.5" : "flex-col gap-0.5",
                  TILE_TIER_PADDING[fit.tier],
                  TILE_TIER_TEXT[fit.tier],
                  hasMissingBorder && "border border-dashed border-border",
                )}
                data-key={key}
                data-tone={tileTone}
                data-label-tier={fit.tier}
                aria-label={spoken}
                aria-pressed={selected}
                tabIndex={key === currentTabKey ? 0 : -1}
                style={{
                  left: x,
                  top: y,
                  width: w,
                  height: h,
                  "--mx-heat-mix": heatMix(row.move, scheme),
                } as CSSProperties}
                onFocus={() => setActiveKey(key)}
                onClick={() => {
                  setActiveKey(key);
                  setSelectedKey((prev) => (prev === key ? null : key));
                }}
                onKeyDown={(event) => onKeyDown(event, key)}
              >
                {fit.showName && <strong className="min-w-0 max-w-full truncate font-semibold">{fit.name}</strong>}
                {fit.showChange && <span className="flex-none tabular-nums">{fit.change}</span>}
              </button>
            </Tip>
          );
        })}
      </div>
      {inspected && (
        <figcaption
          className="mt-2 flex flex-wrap items-center justify-between gap-x-4 gap-y-1 rounded-[var(--radius-heat-tile)] border border-border bg-muted px-3 py-2 text-xs text-foreground"
          aria-live="polite"
        >
          <span className="flex min-w-0 items-baseline gap-2">
            <Link className={textLinkClass + " font-semibold"} href={`/research?ticker=${encodeURIComponent(inspected.ticker)}`}>
              {inspected.ticker}
            </Link>
            {inspected.name && inspected.name !== inspected.ticker && (
              <span className="truncate text-muted-foreground">{inspected.name}</span>
            )}
          </span>
          <span className="flex items-baseline gap-3 tabular-nums">
            <span className="text-muted-foreground">{t("权重", "Weight")} {formatPercent(inspected.weight, locale, 2)}</span>
            <strong
              className={
                inspected.move == null
                  ? "text-muted-foreground"
                  : changeTone(inspected.move) === "up"
                    ? "text-gain"
                    : changeTone(inspected.move) === "down"
                      ? "text-loss"
                      : "text-foreground"
              }
            >
              {inspected.move == null ? t("无报价", "No quote") : formatDeltaPercent(inspected.move, locale, 2)}
            </strong>
          </span>
        </figcaption>
      )}
    </figure>
  );
}

function IndexBreadth({ basket }: { basket: IndexComposition }) {
  const t = useCopy();
  const { locale } = useLocale();
  const flow = basket.waterfall ?? [];
  const positions = flow.map((row, index) => {
    const start = flow.slice(0, index).reduce((sum, entry) => sum + (entry.contribution ?? 0), 0);
    return { ...row, start, end: start + (row.contribution ?? 0) };
  });
  const total = positions.at(-1)?.end ?? 0;
  const lo = Math.min(0, ...positions.map((row) => row.end));
  const hi = Math.max(0, ...positions.map((row) => row.end));
  const x = (value: number) => hi === lo ? 50 : 100 * (value - lo) / (hi - lo);
  return <Panel title={t("宽度与贡献", "Breadth & contribution")} help={t(
    "指数和成分来自同一交易时段才计算残差。缺价权重不归入其他成分。52 周新高新低按当前篮子和可用日线计算。",
    "A residual requires the same index and constituent session. Other constituents exclude missing quotes. New 52-week highs and lows use the current basket and eligible daily history.",
  )}>
    <Facts rows={[
      [t("涨 / 平 / 跌 / 未覆盖", "Up / Flat / Down / Uncovered"), [basket.up, basket.flat, basket.down, basket.uncovered].map((n) => n ?? "—").join(" / ")],
      [t("净新高 · 52 周", "Net new highs · 52 weeks"), basket.highs52w != null && basket.lows52w != null
        ? `${basket.highs52w - basket.lows52w} · ${basket.eligible52w ?? 0}/${basket.members?.length ?? 0}` : "—"],
      [basket.weighting === "price" ? t("等权 / 价格加权", "Equal weight / price weight")
        : t("等权 / 市值权重代理", "Equal weight / cap-weight proxy"),
        [basket.equalWeightMove, basket.priceWeightMove ?? basket.capWeightMove].map((n) => formatDeltaPercent(n, locale, 2)).join(" / ")],
    ]} />
    {positions.length > 0 && (
      <div
        className="mx-index-research-waterfall @container mb-1 mt-4"
        role="list"
        aria-label={t("贡献瀑布", "Contribution waterfall")}
      >
        {positions.map((row) => {
          const positiveBar = (row.contribution ?? 0) >= 0;
          return (
            <div
              key={row.key}
              role="listitem"
              className="grid min-h-7 grid-cols-[minmax(60px,180px)_1fr_74px] items-center gap-[9px] border-t border-border tabular-nums @max-[560px]:grid-cols-[minmax(74px,32%)_1fr_62px] @max-[560px]:text-xs"
            >
              <span className="min-w-0">
                {row.key === "rest" ? t("其余已覆盖成分", "Other covered constituents") : row.key === "residual" ? t("对账残差", "Reconciliation residual") : row.key}
              </span>
              <span className="mx-index-research-waterfall-axis relative h-2 rounded-[3px] bg-muted" aria-hidden="true">
                <i className="absolute -inset-y-0.5 border-l border-muted-foreground" style={{ left: x(0) + "%" }} />
                <b
                  className={cn("absolute h-full rounded-[3px]", positiveBar ? "bg-gain" : "bg-loss")}
                  data-tone={positiveBar ? "up" : "down"}
                  style={{
                    left: Math.min(x(row.start), x(row.end)) + "%",
                    width: Math.abs(x(row.end) - x(row.start)) + "%",
                  }}
                />
              </span>
              <strong className="text-right">{formatDeltaPercent(row.contribution, locale, 2)}</strong>
            </div>
          );
        })}
        <div
          role="listitem"
          className="grid min-h-7 grid-cols-[minmax(60px,180px)_1fr_74px] items-center gap-[9px] border-t border-border tabular-nums @max-[560px]:grid-cols-[minmax(74px,32%)_1fr_62px] @max-[560px]:text-xs"
        >
          <strong>{basket.totalMove != null ? t("指数涨跌", "Index move") : t("已覆盖贡献", "Covered contribution")}</strong>
          <span />
          <strong className="text-right">{formatDeltaPercent(basket.totalMove ?? total, locale, 2)}</strong>
        </div>
      </div>
    )}
  </Panel>;
}
