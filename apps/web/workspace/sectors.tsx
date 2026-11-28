"use client";

/*
 * Direction contract — 板块地图 (dealt index 5, seed a9911a9d), code-led.
 * THESIS: one market's sectors read like a map of today: area is market value,
 *   colour is the session's move, and every block already says how far it has gone.
 * OWN-WORLD: the Quiet Ledger, inherited unchanged — cool neutrals, ink figures,
 *   cobalt only for the selected block, green and red only for gains and losses.
 * STORY: pick a market (Global opens first) → scan the map → the
 *   strongest sector is already open beside it → follow an industry group to its
 *   companies → open one in research.
 * FIRST VIEWPORT: market switch with its session state and time; the sector map
 *   filling two thirds; the selected sector's intraday line, breadth, leader,
 *   five-session ranks and the owner's exposure in the rail. Phones get a ranked list.
 * SIGNATURE INTERACTION: selecting a block (pointer or arrow keys) moves the cobalt
 *   outline and the rail follows; a tile click also opens its industry group.
 * FORM: 板块地图, dealt index 5, seed a9911a9d (concept-seed --scope surface --mode operate
 *   --from a9911a9d reproduces DEALT INDICES 5, 4, 1). The round's record is
 *   .impeccable/mocks/decision/sectors-round.json (option "map", kicker THE ROLL, code-led).
 * FINISH: unreviewed and undocumented is unfinished; this build ends with the finish
 *   review, the verdict, DESIGN.md, and every shipping raster carrying its provenance.
 */

import { useAssistantPageContext } from "./assistant/context";
import { useBreakpoint } from "@/lib/hooks";
import { cn } from "@/lib/utils";
import { ArrowLeft } from "lucide-react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type MouseEvent } from "react";
import { useLocale } from "@/components/locale-provider";
import { Card } from "@/components/ui/card";
import { Button, buttonVariants } from "@/components/ui/button";
import type { SectorBoardResponse, SectorGroupingKind, SectorMarketCode } from "@/lib/types";
import { formatDateTime } from "@/ui/formatters";
import { api } from "@/workspace/data";
import { useDemonstration } from "./demonstration";
import { Empty, Page, Panel, Pending, Segments, useCopy } from "./foundation";
import { GlobalMarkets } from "./global-markets";
import { GlobalSectors, GlobalViewSwitch, globalView, useGlobalSectors } from "./global-sectors";
import Link from "./link";
import { IndexDetail, IndexStrip } from "./market-indices";
import { INDEX_MARKETS, INDEX_RANGES, indexHref, indexMarket, type IndexScope } from "./market-indices-data";
import { useRouteState } from "./route-state";
import { SessionClock, useMinute, usePhaseNames } from "./sectors-clock";
import { SectorDetail, SectorList } from "./sectors-detail";
import { SectorMap, sectorListLayout, sectorMapLayout } from "./sectors-map";
import { SectorMarketSwitch } from "./sectors-market-switch";
import { SECTOR_MARKETS, marketPhase, sectorMarket, strongestGroup } from "./sectors-data";

const sectorToolbar = [
  "mx-sectors-bar flex w-full flex-wrap items-center gap-x-[18px] gap-y-3 max-[767px]:gap-2",
  "phone-viewport:[&>.mx-segments]:flex-[1_1_100%]",
].join(" ");

type GlobalMarketReturn = { market: IndexScope; trigger: "map" | "row"; scroll: number };

export function SectorsWorkspace() {
  const {params} = useRouteState();
  const t = useCopy();
  if (["market_sector", "global_map"].includes(params.get("evidence") ?? "")) {
    return <Page title={t("市场", "Markets")}>
      <Panel><p data-cited-missing="" role="status">{t("引用的行情记录暂不可用", "Cited market observation unavailable")}</p></Panel>
    </Page>;
  }
  return <CurrentSectors />;
}

function CurrentSectors() {
  const t = useCopy();
  const demonstration = useDemonstration();
  const { locale, timeZone } = useLocale();
  const { params, update: updateRoute } = useRouteState();
  const { update: pushRoute } = useRouteState("push");
  const update = (values: Record<string,string|null>, state?: Record<string,unknown> | null) =>
    updateRoute({region:null,observed:null,snapshotId:null,evidence:null,...values},state);
  const phone = useBreakpoint("phone");
  const now = useMinute();
  const openedIndex = demonstration ? null : params.get("index");
  const range = INDEX_RANGES.find((item) => item === params.get("range")) ?? "1Y";
  const indexReturn = useRef<{ id: string; scroll: number; left: number } | null>(null);
  const demoMarkets = SECTOR_MARKETS.filter((market) => !["tw", "in", "ca", "au"].includes(market));
  const demoMarket = demoMarkets.find((market) => market === params.get("market"));
  const requested: IndexScope = (demonstration
    ? demoMarket
    : indexMarket(params.get("market"))) ?? "global";
  const previousMarket = useRef(requested);
  const requestedBoard = sectorMarket(requested);
  const indicesOnly = requestedBoard === null;
  const view = globalView(params.get("view"));
  const world = useGlobalSectors(!demonstration && requested === "global" && view === "sectors" && !openedIndex);
  const query = useQuery({
    queryKey: ["workspace-sectors", requestedBoard],
    enabled: requestedBoard !== null,
    queryFn: ({ signal }) => api<SectorBoardResponse>("/sectors?market=" + requestedBoard, { signal }),
    refetchInterval: 60_000,
    placeholderData: keepPreviousData,
    retry: 1,
  });
  const data = query.data;
  // The last answer that carried its own market's board, whichever market that was.
  const [lastGood, setLastGood] = useState<SectorBoardResponse | null>(null);
  if (data?.board && data.board.market === data.market && !query.isPlaceholderData && data !== lastGood) setLastGood(data);
  const wanted = requested;
  // The requested market has answered for itself, with a board or an honest empty one.
  const answered = !query.isPlaceholderData && data?.market === wanted;
  // A switch the server rejects falls back to the board already on screen, under its own
  // market's name, with a retry for the market that failed. The fallback stays while a
  // retry is in flight and gives way only to the requested market's own answer.
  const rejected = !indicesOnly && !answered && (query.isError || query.errorUpdatedAt > 0)
    && lastGood?.board != null && lastGood.market !== wanted;
  const shown = rejected ? lastGood : data;
  const market: IndexScope = rejected && lastGood ? lastGood.market : wanted;
  // While another market loads, the previous answer still supplies sessions for
  // the switch, but its board is never shown under the new market's name.
  const board = !indicesOnly && shown?.board?.market === market ? shown.board : null;
  const switching = !rejected && Boolean(data?.board) && !board && query.isFetching;
  // A failed background refresh keeps the board on screen and says so beside its time.
  const refreshFailed = (query.isError || shown?.boardIssue === "fetch_failed") && board != null && !rejected;
  const status = shown?.markets.find((item) => item.market === market);
  const kinds = board?.groupings.map((grouping) => grouping.kind) ?? [];
  // The URL's grouping and sector belong to the requested market, so a fallback board ignores them.
  const kind: SectorGroupingKind = !rejected && params.get("grouping") === "themes" && kinds.includes("themes") ? "themes" : "gics";
  const groups = board?.groupings.find((grouping) => grouping.kind === kind)?.groups ?? [];
  const requestedSector = rejected ? null : params.get("sector");
  const explicit = requestedSector && groups.some((group) => group.key === requestedSector) ? requestedSector : null;
  const selected = explicit ?? strongestGroup(groups);
  const [subgroup, setSubgroup] = useState<{ group: string; key: string } | null>(null);
  // The phone row to return focus to after a sector closes.
  const [returnTo, setReturnTo] = useState<string | null>(null);
  // Where the phone list was scrolled when a sector opened, restored when it closes.
  const listScroll = useRef(0);
  const names: Record<IndexScope, string> = {
    global: t("全球", "Global"),
    eu: t("欧洲", "Europe"),
    tw: t("台股", "Taiwan"),
    in: t("印股", "India"),
    ca: t("加股", "Canada"),
    au: t("澳股", "Australia"),
    ch: t("瑞士", "Switzerland"),
    us: t("美股", "US"),
    uk: t("英股", "UK"),
    cn: t("A 股", "China A"),
    hk: t("港股", "Hong Kong"),
    kr: t("韩股", "Korea"),
    jp: t("日股", "Japan"),
  };
  // Short labels for markets with established abbreviations.
  const shortNames: Partial<Record<SectorMarketCode, string>> = {
    us: t("美股", "US"),
    uk: t("英股", "UK"),
    hk: t("港股", "HK"),
    kr: t("韩股", "KR"),
    jp: t("日股", "JP"),
  };
  const phases = Object.fromEntries((shown?.markets ?? []).map((item) => [item.market, marketPhase(item.calendarKnown === false ? [] : item.sessions, item.timezone, now)]));
  const phaseName = usePhaseNames();
  const select = (key: string, opened?: string) => {
    // An "Other" tile opens with the empty key, so only a missing one means none.
    setSubgroup(opened !== undefined ? { group: key, key: opened } : null);
    // The market rides along, so a shared link always names the board it came from.
    update({ market, sector: key });
  };
  const sectorHref = (key: string) => {
    const next = new URLSearchParams(params.toString());
    next.set("market", market);
    next.set("sector", key);
    return "/sectors?" + next.toString();
  };
  // The row's link can open in a new tab. In-place activation marks the drill for Back.
  const openSector = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    listScroll.current = window.scrollY;
    const url = new URL(event.currentTarget.href);
    window.history.pushState({ sectorDrill: true }, "", url.pathname + url.search);
  };
  const marketSwitch = (
    <SectorMarketSwitch
      value={market}
      phone={phone}
      alongsideView={market === "global" && !openedIndex}
      onChange={(value) => {
        // Asking again for the market that just failed retries it, once at a time.
        if (value === requested && (query.isError || rejected)) {
          if (!query.isFetching) void query.refetch();
        } else {
          update({ market: value, view: null, sector: null, index: null, range: null, currency: null, compare: null });
        }
      }}
      options={(demonstration ? ["global" as const, ...demoMarkets] : INDEX_MARKETS).map((value) => {
        const boardMarket = sectorMarket(value);
        const short = boardMarket ? shortNames[boardMarket] : undefined;
        return {
          value,
          label: names[value],
          short: short !== names[value] ? short : undefined,
          marker: phases[value]?.phase === "open" ? phaseName.open : undefined,
        };
      })}
    />
  );
  const groupingSwitch = kinds.includes("themes") && (
    <Segments
      label={t("分组", "Grouping")}
      value={kind}
      // The market rides along, so on a fallback board the switch returns to the board it shows.
      onChange={(value) => update({ market, grouping: value === "gics" ? null : value, sector: null })}
      options={[
        { value: "gics" as const, label: t("板块", "Sectors") },
        { value: "themes" as const, label: t("我的主题", "My themes") },
      ]}
    />
  );
  const clock = status && <SessionClock status={status} board={board} phase={phases[market]?.phase ?? "unknown"}
    phaseName={phaseName} monitorOn={shown?.monitor?.enabled !== false} refreshFailed={refreshFailed} now={now}
    retry={rejected ? {
      label: locale === "zh" ? `${names[wanted]}暂时无法读取 · 重试` : `${names[wanted]} unavailable · Retry`,
      busy: query.isFetching,
      run: () => void query.refetch(),
    } : undefined} />;
  const detail = selected ? groups.find((group) => group.key === selected) : undefined;
  // On a phone an opened sector is its own step: Back replaces the switches until it closes.
  const phoneDetail = phone && explicit && detail ? detail : null;
  const globalSector = market === "global" && view === "sectors" ? requestedSector : null;
  const globalPhoneDetail = phone && !openedIndex && globalSector != null
    && world.data?.sectors.some(({ gics, weight }) => gics === globalSector && (weight ?? 0) > 0);
  const drilled = Boolean(phoneDetail || globalPhoneDetail);
  useAssistantPageContext({ page: "sectors", market: openedIndex ? wanted : market });
  const openedKey = phoneDetail?.key ?? (globalPhoneDetail ? globalSector : null);
  // Whichever Back closes a sector (the page's or the browser's), focus returns to its row.
  const [shownKey, setShownKey] = useState<string | null>(null);
  if (openedKey !== shownKey) {
    setShownKey(openedKey);
    if (shownKey && !openedKey) setReturnTo(shownKey);
  }
  useEffect(() => {
    // Open at the top, with Back and the sector's name in view; return to the same place in the list.
    if (openedKey) window.scrollTo({ top: 0, behavior: "instant" });
    else if (listScroll.current) window.scrollTo({ top: listScroll.current, behavior: "instant" });
  }, [openedKey]);
  useEffect(() => {
    if (openedIndex) window.scrollTo({ top: 0, behavior: "instant" });
    else if (indexReturn.current) {
      const { id, scroll, left } = indexReturn.current;
      const frame = requestAnimationFrame(() => {
        const card = document.getElementById(`index-card-${id}`);
        if (!card) return;
        card.closest(".mx-index-cards")?.scrollTo({ left, behavior: "instant" });
        window.scrollTo({ top: scroll, behavior: "instant" });
        card.focus({ preventScroll: true });
        indexReturn.current = null;
      });
      return () => cancelAnimationFrame(frame);
    }
  }, [openedIndex]);
  useEffect(() => {
    const returningFromRegion = previousMarket.current !== "global" && requested === "global";
    previousMarket.current = requested;
    if (!returningFromRegion || view !== "regions" || openedIndex) return;
    const origin = (window.history.state as { globalMarketReturn?: GlobalMarketReturn } | null)?.globalMarketReturn;
    if (!origin) return;
    // The browser restores scroll during traversal. Apply the recorded offset after
    // that turn, after the source has been remounted by the query change.
    const frame = requestAnimationFrame(() => {
      const source = origin.trigger === "map"
        ? document.querySelector<SVGAElement>(`[data-testid="global-map"] a[data-market="${origin.market}"]`)
        : document.querySelector<HTMLAnchorElement>(`.mx-global-row[data-market="${origin.market}"]`);
      window.scrollTo({ top: origin.scroll, behavior: "instant" });
      source?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [openedIndex, requested, view]);
  const updateIndex = (changes: Record<string, string | null>) => {
    const next = new URLSearchParams(window.location.search);
    for (const [key, value] of Object.entries(changes)) {
      if (value) next.set(key, value);
      else next.delete(key);
    }
    const suffix = next.size ? "?" + next.toString() : "";
    const drill = (window.history.state as { indexDrill?: boolean } | null)?.indexDrill;
    window.history.replaceState(drill ? { indexDrill: true } : null, "", window.location.pathname + suffix);
  };
  const indexBack = (
    <Button type="button" variant="link" className="mx-sector-back self-start px-0" onClick={() => {
      if ((window.history.state as { indexDrill?: boolean } | null)?.indexDrill) window.history.back();
      else update({ index: null, range: null, currency: null, compare: null });
    }}>
      <ArrowLeft size={18} aria-hidden="true" />
      {names[wanted]}
    </Button>
  );
  const back = (
    <Button type="button" variant="link" className="mx-sector-back self-start px-0" onClick={() => {
      if ((window.history.state as { sectorDrill?: boolean } | null)?.sectorDrill) window.history.back();
      else update({ sector: null });
    }}>
      <ArrowLeft size={18} aria-hidden="true" />
      {names[market]}
    </Button>
  );
  // A retry behind a fallback board is pending too, but the fallback stays on screen.
  const boardIssue = indicesOnly || status?.calendarKnown === false ? "no_coverage"
    : query.isError ? "fetch_failed"
      : shown?.boardIssue ?? (status?.lastError ? "fetch_failed"
        : shown?.monitor?.enabled === false ? "not_configured" : "awaiting_collection");
  const nextRun = shown?.monitor?.nextRunAt;
  const sectorNext = nextRun
    ? t("下一次采集：", "Next collection: ") + formatDateTime(nextRun, locale, timeZone)
    : t("请在数据状态查看板块行情的更新计划。", "Check the sector quote schedule in Data status.");
  const body = indicesOnly
    ? <p className="mx-index-note m-0 text-[0.8125rem] text-muted-foreground">{t("本市场仅有指数覆盖。可切换市场查看板块。", "Only index quotes are covered here. Switch markets to see sector boards.")}</p>
    : !rejected && (query.isPending || switching) ? (
    <Pending />
  ) : !board || !groups.length ? (
    <Card as="section">
      <Empty
        headingLevel={2}
        title={locale === "zh" ? `还没有${names[market]}板块数据` : `No ${names[market]} sector data yet`}
        description={demonstration
          ? t("演示不包含此市场的板块。可切换到有演示数据的市场。", "This market isn’t in the demo. Switch to another market to see a sample board.")
          : boardIssue === "no_coverage"
            ? t("本市场没有可用的板块篮子或交易日历。可查看上方指数，或切换到其他市场。", "No supported sector basket or market calendar is available here. Use the index list above or choose another market.")
            : boardIssue === "not_configured"
              ? t("板块采集尚未配置。请在更新计划中开启自动采集。", "Sector collection isn’t configured. Enable collection in the update schedule.")
              : boardIssue === "fetch_failed"
                ? t("最近一次采集未能取得行情。请重试读取，或在数据状态查看下一次采集。", "The last collection could not retrieve quotes. Retry loading or check Data status for the next collection.")
                : t("尚未发布板块快照。", "No sector snapshot has been published yet.") + " " + sectorNext}
        action={demonstration ? undefined : boardIssue === "not_configured"
          ? <Link href="/settings?tab=automation" data-slot="button" className={buttonVariants({ variant: "secondary" })}>{t("打开设置", "Open settings")}</Link>
          : boardIssue === "fetch_failed"
            ? <Button variant="secondary" onClick={() => void query.refetch()} loading={query.isFetching} loadingLabel={t("读取中…", "Loading…")}>{t("重试读取", "Retry loading")}</Button>
            : boardIssue === "awaiting_collection"
              ? <Link href="/health" data-slot="button" className={buttonVariants({ variant: "secondary" })}>{t("查看数据状态", "Data status")}</Link>
              : undefined}
      />
    </Card>
  ) : (
    <>
      {/* Stylesheets choose between the map and the phone list, so neither flashes before the width is known. */}
      {!phone && (
        <div className={sectorMapLayout} data-fetching={query.isPlaceholderData ? "" : undefined}>
          <SectorMap groups={groups} kind={kind} selected={selected} onSelect={select}
            label={locale === "zh" ? `${names[market]}板块地图` : `${names[market]} sector map`} />
          {detail && <SectorDetail key={market + kind + detail.key} group={detail} board={board}
            inspection={demonstration || refreshFailed ? undefined : {market,observed:board.fetchedAt,selected:Boolean(explicit)}}
            sessions={status?.sessions ?? []} kind={kind}
            openSubgroup={subgroup?.group === detail.key ? subgroup.key : null} />}
        </div>
      )}
      {phone && <div className={sectorListLayout} data-fetching={query.isPlaceholderData ? "" : undefined}>
        {phoneDetail ? (
          <SectorDetail key={phoneDetail.key} group={phoneDetail} board={board} inspection={demonstration || refreshFailed ? undefined : {market,observed:board.fetchedAt,selected:true}} sessions={status?.sessions ?? []}
            kind={kind} openSubgroup={null} focusOnOpen />
        ) : (
          <SectorList groups={groups} board={board} sessions={status?.sessions ?? []} kind={kind}
            focusKey={returnTo} onFocused={() => setReturnTo(null)} hrefFor={sectorHref} onOpen={openSector} />
        )}
      </div>}
    </>
  );
  return (
    <Page
      title={t("市场", "Markets")}
      titleHidden
      className={cn(
        "mx-sectors-page [&_.mx-page-actions]:min-w-0 [&_.mx-page-actions]:flex-1 [&_.mx-page-actions]:self-stretch",
        market === "global" && !openedIndex && "mx-global-page @container/world-markets gap-mx-md [&_.mx-page-heading]:pb-0",
      )}
      actions={
        openedIndex && phone ? (
          <div className={sectorToolbar}>{indexBack}</div>
        ) : drilled ? (
          <div className={sectorToolbar}>
            {back}
            {clock}
          </div>
        ) : (
          <div className={sectorToolbar}>
            {marketSwitch}
            {!openedIndex && market === "global" && <GlobalViewSwitch value={view} query={world}
              onChange={(value) => update({ view: value === "sectors" ? value : null, sector: null })} />}
            {!openedIndex && clock}
            {!openedIndex && groupingSwitch && <div className="mx-sectors-grouping ml-auto max-[767px]:ml-0 phone-viewport:flex-[1_1_100%]">{groupingSwitch}</div>}
          </div>
        )
      }
    >
      {!demonstration && !drilled && (!openedIndex || !phone) && (
        <IndexStrip market={wanted} globalClock={view === "sectors" ? world.data ?? null : undefined} marketName={rejected ? names[wanted] : undefined} selected={openedIndex} open={(event, index) => {
          if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          const href = indexHref(index);
          if (openedIndex === index.id) return;
          if (!openedIndex) {
            indexReturn.current = {
              id: index.id,
              scroll: window.scrollY,
              left: event.currentTarget.closest(".mx-index-cards")?.scrollLeft ?? 0,
            };
            window.history.pushState({ indexDrill: true }, "", window.location.pathname + href.slice(href.indexOf("?")));
          } else {
            updateIndex({ market: index.scope, index: index.id, range: null, compare: null, currency: null, sector: null });
          }
        }} />
      )}
      {openedIndex ? (
        <>
          {!phone && indexBack}
          <IndexDetail
            id={openedIndex}
            market={wanted}
            period={range}
            gbp={params.get("currency") === "GBP"}
            comparison={params.get("compare")}
            update={updateIndex}
            phone={phone}
          />
        </>
      ) : (
        <>
          {board && !phoneDetail && (market === "jp" || market === "hk" || market === "kr") && (
            <p className="mx-index-note m-0 text-[0.8125rem] text-muted-foreground">{t("板块篮子：", "Sector basket: ")}{board.source.universe}</p>
          )}
          {market === "global" ? (view === "sectors"
            ? <GlobalSectors query={world} demo={demonstration} phone={phone} sector={globalSector}
                onSelect={select} hrefFor={sectorHref} onOpen={openSector} returnTo={returnTo} onFocused={() => setReturnTo(null)} />
            : <GlobalMarkets demo={demonstration} onMarket={(value, fromMap) => {
                const globalMarketReturn: GlobalMarketReturn = {
                  market: value, trigger: fromMap ? "map" : "row", scroll: window.scrollY,
                };
                // Keep the return point on the Global entry for every traversal.
                window.history.replaceState({ ...window.history.state, globalMarketReturn }, "");
                pushRoute({ market: value, view: null, sector: null, index: null, range: null, currency: null, compare: null });
                window.scrollTo({ top: 0, behavior: "instant" });
              }} />) : body}
        </>
      )}
    </Page>
  );
}
