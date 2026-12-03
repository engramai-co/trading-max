"use client";

import { companyInstrumentScopeClass, proseClass, textLinkClass, toolbarClass } from "@/ui/workspace-primitives";
import { tableModeProbeClass, tableVariantsClass, compactHoldingsClass, wrappingTableLinkClass } from "@/components/ui/table-styles";
import { companyLogoClass } from "./read-styles";
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from "@/components/ui/table";
import { WorkspaceSheet } from "./overlay";
import { SearchInput } from "@/components/ui/search-input";
import { Pagination } from "@/components/ui/pagination";
import { Badge } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";
import { TextLink } from "@/components/ui/text-link";
import { ListFilter, Search } from "lucide-react";
import { useBreakpoint } from "@/lib/hooks";
import Link from "./link";
import { Button, buttonVariants } from "@/components/ui/button";
import {
  Component,
  createContext,
  memo,
  startTransition,
  useCallback,
  useContext,
  useDeferredValue,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
  type CSSProperties,
} from "react";
import { flushSync } from "react-dom";
import { useLocale } from "@/components/locale-provider";
import { cn } from "@/lib/utils";
import { useFinePointer } from "@/ui/pointer";
import { usePublicationFailure } from "@/ui/publication-provider";
import { useDashboardLens } from "@/lib/dashboard-lenses";
import type { LookthroughData, LookthroughPosition } from "@/lib/types";
import { EvidenceTable } from "./evidence-table";
import { AllocationComposition, type AllocationSlice } from "./allocation-composition";
import { companyAllocation } from "./company-allocation";
import { currency, number, objects, percent, safeUrl, str } from "@/workspace/data";
import { numeric } from "@/lib/numeric";
import {
  Empty,
  Facts,
  Freshness,
  Help,
  UpdateFailure,
  companyLogoSrc,
  Instrument,
  Metric,
  Panel,
  Pending,
  QueryError,
  QueryReadStatus,
  Segments,
  StatusMessage,
  TabPanel,
  Tabs,
  TabsScope,
  Tag,
  useCopy,
} from "./foundation";
import { countryName, industryName } from "./exposure-names";
import {
  filterPreparedPositions,
  lookthroughCountryKey,
  prepareLookthroughPositions,
  sortPreparedPositions,
  yieldToMain,
  type LookthroughOwnership,
  type LookthroughSort,
  type PreparedLookthroughRow,
} from "./look-through-data";
import { MarketQuoteBasis, SecurityPeek } from "./security-peek";
import { PageInspection } from "./assistant/inspection-entry";
import { useAssistant, useAssistantPageContext } from "./assistant/context";
import { useSearchParams } from "next/navigation";
import { Narrative } from "./narrative";
import { SearchPicker, SelectPicker } from "./picker";
import { holdingDetailNameClass, holdingFocusClass, holdingRowValueClass, mobileHoldingClass } from "./holdings-styles";
import { useCompactRecords } from "./holdings-layout";
import { useEvidenceTime } from "./etf-reading";
import { accountName, useWorkspaceProfile } from "./profile";

/** Coverage below this is named; above it the page stays quiet. */
const COVERAGE_FLOOR = 0.98;
const PHONE_PAGE_SIZE = 25;
const DESKTOP_PAGE_SIZE = 100;
const companyContainmentClass = "[@media_screen]:data-[company-containment]:[contain:layout_paint_style]";
const exposureRowClass =
  "mx-exposure-row flex flex-wrap items-center gap-x-2 gap-y-mx-sm [&>:is(.mx-search-input,.tm-picker)]:min-w-0 [&>:is(.mx-search-input,.tm-picker)]:flex-[1_1_120px]";
const exposurePagingClass = "mx-exposure-paging flex flex-wrap items-center justify-between gap-3";
const CompanyLogos = createContext(true);
const CompanyPeekContainer = createContext<RefObject<HTMLDivElement | null> | undefined>(undefined);

function CompanyInstrument({ ticker, name }: { ticker: string; name: string }) {
  const showLogo = useContext(CompanyLogos);
  return (
    <div className="mx-instrument mx-instrument-small">
      <span className={"mx-monogram mx-exposure-logo relative isolate " + companyLogoClass} aria-hidden="true">
        {/* The existing logo endpoint serves a plain lazy image for each record. */}
        {/* eslint-disable-next-line @next/next/no-img-element */}
        {showLogo && <img key={ticker} className="invisible absolute inset-0 data-[loaded]:visible" src={companyLogoSrc(ticker)} alt="" loading="lazy" decoding="async"
          onLoad={event => { event.currentTarget.dataset.loaded = ""; }} />}
        <span>{ticker.slice(0, 2)}</span>
      </span>
      <span>
        <strong>{ticker}</strong>
        {name && <span className="mx-instrument-name">{name}</span>}
      </span>
    </div>
  );
}

const DesktopHoldingRow = memo(function DesktopHoldingRow({
  item,
  exposureLabel,
  onSelect,
}: {
  item: PreparedLookthroughRow;
  exposureLabel: string;
  onSelect: (position: LookthroughPosition, trigger: HTMLButtonElement) => void;
}) {
  const peekContainer = useContext(CompanyPeekContainer);
  const p = item.position;
  const peekPosition = useMemo(
    () => ({ valueGbp: p.valueGbp, weightPct: p.allocationPct, label: exposureLabel }),
    [p.valueGbp, p.allocationPct, exposureLabel],
  );
  return (
    <TableRow data-company-key={item.key} role="row">
      <TableHead scope="row" role="rowheader">
        <button
          type="button"
          className={"mx-table-button " + holdingFocusClass}
          aria-haspopup="dialog"
          onClick={(event) => onSelect(p, event.currentTarget)}
        >
          <SecurityPeek
            ticker={p.ticker}
            range="1D"
            position={peekPosition}
            portalContainer={peekContainer}
          >
            <CompanyInstrument
              ticker={p.ticker ?? "—"}
              name={p.name}
            />
          </SecurityPeek>
        </button>
      </TableHead>
      <TableCell role="cell">{item.countryLabel}</TableCell>
      <TableCell role="cell" className="mx-align-right">{currency(p.directValueGbp)}</TableCell>
      <TableCell role="cell" className="mx-align-right">{currency(p.indirectValueGbp)}</TableCell>
      <TableCell role="cell" className="mx-align-right">
        <strong>{currency(p.valueGbp)}</strong>
        <small>{percent(p.allocationPct)}</small>
      </TableCell>
    </TableRow>
  );
});

const MobileHoldingCard = memo(function MobileHoldingCard({
  item,
  directLabel,
  fundsLabel,
  onSelect,
}: {
  item: PreparedLookthroughRow;
  directLabel: string;
  fundsLabel: string;
  onSelect: (position: LookthroughPosition, trigger: HTMLButtonElement) => void;
}) {
  const p = item.position;
  return (
    <button
      type="button"
      className={mobileHoldingClass + " [[data-company-group]:not(:last-child)_&]:last:border-b [[data-company-group]:not(:last-child)_&]:last:border-b-border"}
      data-company-key={item.key}
      aria-haspopup="dialog"
      onClick={(event) => onSelect(p, event.currentTarget)}
    >
      <div>
        <CompanyInstrument
          ticker={p.ticker ?? "—"}
          name={p.name}
        />
        <span className={holdingRowValueClass}>
          {currency(p.valueGbp)}
          <small>{percent(p.allocationPct)}</small>
        </span>
      </div>
      <footer>
        <span>{item.countryLabel}</span>
        <span>
          {directLabel} {currency(p.directValueGbp)} ·{" "}
          {fundsLabel} {currency(p.indirectValueGbp)}
        </span>
      </footer>
    </button>
  );
});

// Leave room for input and the browser's remaining style/paint work.
const BATCH_BUDGET_MS = 4;
const MAX_TABLE_BATCH_ROWS = 12;
const MAX_CARD_BATCH_ROWS = 48;
const ROW_GROUP_SIZE = 64;
const LARGE_COMPANY_LIST = 200;

function nextBatchSize(added: number, elapsed: number, limit: number) {
  return Math.max(1, Math.min(limit, added * 2, Math.floor(added * BATCH_BUDGET_MS / Math.max(elapsed, 1))));
}

function scheduleCompanyWork(work: () => void) {
  let cancelled = false;
  const run = () => {
    void yieldToMain().then(() => { if (!cancelled) work(); });
  };
  // A frame boundary leaves the browser time to paint and process input.
  const hidden = document.hidden;
  const frame = hidden ? undefined : requestAnimationFrame(run);
  const timer = hidden ? setTimeout(run, 0) : undefined;
  return () => {
    cancelled = true;
    if (frame !== undefined) cancelAnimationFrame(frame);
    clearTimeout(timer);
  };
}

function companyButton(records: ParentNode, key: string) {
  const row = records.querySelector(`[data-company-key="${CSS.escape(key)}"]:not([data-company-inactive] *)`);
  return row instanceof HTMLButtonElement ? row : row?.querySelector("button");
}

class KeepCompanyFocus extends Component<{ records: RefObject<HTMLElement | null>; children: ReactNode }> {
  getSnapshotBeforeUpdate() {
    const active = document.activeElement;
    if (!(active instanceof HTMLButtonElement) || !this.props.records.current?.contains(active)) return null;
    return { button: active, key: active.closest<HTMLElement>("[data-company-key]")?.dataset.companyKey };
  }

  componentDidUpdate(_props: unknown, _state: unknown, active: { button: HTMLButtonElement; key?: string } | null) {
    if (!active || document.activeElement !== document.body) return;
    const records = this.props.records.current;
    const button = active.button.isConnected && !active.button.closest("[data-company-inactive]") ? active.button
      : active.key && records ? companyButton(records, active.key) : undefined;
    // A reorder can move the same company to a different row group.
    button?.focus({ preventScroll: true });
    button?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  render() {
    return this.props.children;
  }
}

const CompanyRowGroup = memo(function CompanyRowGroup({ rows, count, phone, trailing, index }: {
  rows: ReactNode[];
  count: number;
  phone: boolean;
  trailing: boolean;
  index: number;
}) {
  const element = useRef<HTMLElement>(null);
  const [logosLoaded, setLogosLoaded] = useState(false);
  const hasRows = count > 0;
  useEffect(() => {
    if (!hasRows || !trailing || logosLoaded || !element.current) return;
    const observer = new IntersectionObserver(entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      setLogosLoaded(true);
      observer.disconnect();
    }, { rootMargin: "400px" });
    observer.observe(element.current);
    return () => observer.disconnect();
  }, [hasRows, trailing, logosLoaded]);

  const visible = count === rows.length ? rows : rows.slice(0, count);
  const content = <CompanyLogos.Provider value={!trailing || logosLoaded}>{visible}</CompanyLogos.Provider>;
  return phone
    ? <div ref={element as React.Ref<HTMLDivElement>} className={companyContainmentClass} data-company-group={index}
      data-company-containment={trailing || undefined}>{content}</div>
    : <TableBody ref={element as React.Ref<HTMLTableSectionElement>} role="rowgroup" className={companyContainmentClass} data-company-group={index}
      data-company-containment={trailing || undefined}>{content}</TableBody>;
});

function useCompanyRowGroups(
  rows: ReactNode[][],
  count: number,
  keepEmptyGroups: boolean,
  phone: boolean,
  trailing: boolean,
) {
  return useMemo(() => {
    let remaining = count;
    const visibleRows = [];
    for (const [index, group] of rows.entries()) {
      // Stable desktop row groups avoid invalidating the table's last-group
      // styles every time an existing group fills and another is appended.
      if (remaining <= 0 && !keepEmptyGroups) break;
      const visibleCount = Math.min(remaining, group.length);
      visibleRows.push(<CompanyRowGroup key={index} rows={group} count={visibleCount} phone={phone}
        trailing={trailing && index > 0} index={index} />);
      remaining -= visibleCount;
    }
    return visibleRows;
  }, [rows, count, keepEmptyGroups, phone, trailing]);
}

type CompanyRecordsInput = {
  items: PreparedLookthroughRow[];
  expanded: boolean;
  batchKey: string;
  phone: boolean;
  sort: LookthroughSort;
  onSelect: (position: LookthroughPosition, trigger: HTMLButtonElement) => void;
};

type CompanyResultSet = { id: number; input: CompanyRecordsInput };
const initialCompanyFilters = { search: "", country: "all", sector: "all", ownership: "all" as LookthroughOwnership,
  sort: "total" as LookthroughSort };
type CompanyFilters = typeof initialCompanyFilters;

function companyFilterKey({ search, country, sector, ownership, sort }: CompanyFilters) {
  return JSON.stringify([search.trim().toLowerCase(), country, sector, ownership, sort]);
}

const inactiveCompanyResults = "data-[company-inactive]:hidden! supports-[content-visibility:hidden]:data-[company-inactive]:block! supports-[content-visibility:hidden]:data-[company-inactive]:[content-visibility:hidden]";

const CompanyResultView = memo(function CompanyResultView({ result, retired, nextToRemove, release }: {
  result: CompanyResultSet;
  retired: boolean;
  nextToRemove: boolean;
  release: (id: number) => void;
}) {
  const [cleanUp, setCleanUp] = useState(false);
  const container = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (nextToRemove) return scheduleCompanyWork(() => setCleanUp(true));
  }, [nextToRemove]);

  // The retired table keeps its last render through the result swap.
  // Keep inactive results mounted until their groups are removed, outside layout and focus.
  return <div ref={container} hidden={retired} inert={retired || undefined} aria-hidden={retired || undefined}
    className={inactiveCompanyResults}
    data-company-result="" data-company-inactive={retired || undefined} data-company-retired={retired || undefined}>
    <CompanyPeekContainer.Provider value={container}>
      <CompanyRecords {...result.input} id={result.id} retired={cleanUp} release={release} />
    </CompanyPeekContainer.Provider>
  </div>;
});

const UnderlyingHoldings = memo(function UnderlyingHoldings({ resultSets, filterKey, ...input }: CompanyRecordsInput & {
  resultSets: RefObject<HTMLDivElement | null>;
  filterKey: string;
}) {
  const [results, setResults] = useState<{ active: CompanyResultSet; retired: CompanyResultSet[] }>({
    active: { id: 0, input },
    retired: [],
  });
  const previous = results.active.input;
  if (previous.items !== input.items || previous.expanded !== input.expanded ||
      previous.batchKey !== input.batchKey || previous.phone !== input.phone ||
      previous.sort !== input.sort || previous.onSelect !== input.onSelect) {
    const superseded = previous.batchKey !== input.batchKey && previous.expanded &&
      previous.items.length > LARGE_COMPANY_LIST;
    setResults({
      active: { id: results.active.id + Number(superseded), input },
      retired: superseded ? [...results.retired, results.active] : results.retired,
    });
  }
  const release = useCallback((id: number) => {
    setResults(current => ({ ...current, retired: current.retired.filter(set => set.id !== id) }));
  }, []);

  // Newly mounted results start hidden until the owning commit checks the requested filters.
  return <div ref={resultSets} inert data-company-inactive="" data-company-filter-key={filterKey}
    className={inactiveCompanyResults}>{[...results.retired, results.active].map(set => (
    <CompanyResultView key={set.id} result={set} retired={set.id !== results.active.id}
      nextToRemove={set.id === results.retired[0]?.id} release={release} />
  ))}</div>;
});

const CompanyRecords = memo(function CompanyRecords({
  items, expanded, batchKey, phone, sort, onSelect, id, retired, release,
}: CompanyRecordsInput & {
  id: number;
  retired: boolean;
  release: (id: number) => void;
}) {
  const t = useCopy();
  const firstPageSize = phone ? PHONE_PAGE_SIZE : DESKTOP_PAGE_SIZE;
  const [progress, setProgress] = useState({ count: firstPageSize, key: batchKey });
  if (progress.key !== batchKey) {
    setProgress({ count: firstPageSize, key: batchKey });
  }
  const [printing, setPrinting] = useState(false);
  const [retiringCount, setRetiringCount] = useState(Infinity);
  const records = useRef<HTMLElement>(null);
  const tableContainer = useCallback((node: HTMLDivElement | null) => { records.current = node; }, []);
  const [columnWidths, setColumnWidths] = useState<string>();
  const measureColumns = useRef<HTMLTableSectionElement>(null);
  const batchSize = useRef(2);
  const retireBatch = useRef(phone ? 16 : 4);
  const mountedCount = expanded && !printing ? Math.min(items.length, progress.count) : items.length;
  const count = retired ? Math.min(mountedCount, retiringCount) : mountedCount;
  const keepEmptyGroups = !phone && (!retired || retiringCount === Infinity);
  const pending = count < items.length;
  const large = expanded && items.length > LARGE_COMPANY_LIST;
  const grouped = large && (phone || (columnWidths !== undefined && mountedCount > firstPageSize));
  const directLabel = t("直接", "Direct");
  const fundsLabel = t("基金", "Funds");
  const exposureLabel = t("敞口", "Exposure");
  const rows = useMemo(() => items.map(item => phone
    ? <MobileHoldingCard key={item.key} item={item} onSelect={onSelect} directLabel={directLabel} fundsLabel={fundsLabel} />
    : <DesktopHoldingRow key={item.key} item={item} onSelect={onSelect} exposureLabel={exposureLabel} />
  ), [items, phone, onSelect, directLabel, fundsLabel, exposureLabel]);
  const groups = useMemo(() => {
    const chunks = [rows.slice(0, large ? firstPageSize : rows.length)];
    if (large) {
      for (let start = firstPageSize; start < rows.length; start += ROW_GROUP_SIZE) {
        chunks.push(rows.slice(start, start + ROW_GROUP_SIZE));
      }
    }
    return chunks;
  }, [rows, firstPageSize, large]);
  const visibleRows = useCompanyRowGroups(groups, count, grouped && keepEmptyGroups, phone, grouped && !printing);

  useEffect(() => {
    const header = measureColumns.current;
    if (retired || phone || !header || grouped) return;
    const observer = new ResizeObserver(() => {
      const widths = Array.from(header.querySelectorAll("th"), cell => cell.getBoundingClientRect().width);
      if (widths.every(width => width > 0)) {
        setColumnWidths(widths.map(width => `minmax(0, ${width}fr)`).join(" "));
      }
    });
    observer.observe(header);
    return () => observer.disconnect();
  }, [grouped, phone, items.length, retired]);

  useEffect(() => {
    if (retired || !pending || (large && !phone && columnWidths === undefined)) return;
    let cancel: () => void;
    const append = () => {
      if (records.current?.closest("[data-company-retired]")) return;
      if (records.current?.closest("[data-company-inactive]")) {
        cancel = scheduleCompanyWork(append);
        return;
      }
      const start = performance.now();
      const added = Math.min(batchSize.current, items.length - count);
      flushSync(() => setProgress({ count: count + added, key: batchKey }));
      const elapsed = performance.now() - start;
      const batchLimit = phone ? MAX_CARD_BATCH_ROWS : MAX_TABLE_BATCH_ROWS;
      batchSize.current = nextBatchSize(added, elapsed, batchLimit);
    };
    cancel = scheduleCompanyWork(append);
    return () => cancel();
  }, [retired, pending, count, items.length, batchKey, large, phone, columnWidths]);

  useEffect(() => {
    if (!retired) return;
    // Drain only the oldest retired result set, keeping other filters responsive
    // even when several result sets were superseded in quick succession.
    return scheduleCompanyWork(() => {
      const limit = phone ? MAX_CARD_BATCH_ROWS : MAX_TABLE_BATCH_ROWS;
      const step = Math.min(retireBatch.current, count);
      const start = performance.now();
      if (count <= step) release(id);
      else flushSync(() => setRetiringCount(count - step));
      retireBatch.current = nextBatchSize(step, performance.now() - start, limit);
    });
  }, [retired, count, id, phone, release]);

  useLayoutEffect(() => {
    if (!expanded || retired) return;
    const beforePrint = () => {
      if (!records.current?.closest("[data-company-inactive]")) flushSync(() => setPrinting(true));
    };
    const afterPrint = () => setPrinting(false);
    window.addEventListener("beforeprint", beforePrint);
    window.addEventListener("afterprint", afterPrint);
    return () => {
      window.removeEventListener("beforeprint", beforePrint);
      window.removeEventListener("afterprint", afterPrint);
    };
  }, [expanded, retired]);

  if (!items.length) return <Empty title={t("没有匹配的底层持仓", "No matching underlying holdings")} />;

  if (phone) {
    return <KeepCompanyFocus records={records}>
      <div ref={records as React.Ref<HTMLDivElement>}
        data-company-records={count} data-company-expanded={grouped || undefined} data-company-batches={pending ? "pending" : undefined}
        className={companyInstrumentScopeClass + " " + compactHoldingsClass + " mx-holdings-active flex"}>{visibleRows}</div>
    </KeepCompanyFocus>;
  }
  return (
    <KeepCompanyFocus records={records}>
    <Table containerProps={{ className: "mx-table-wrap mx-desktop-holdings mx-holdings-active print:block" +
      (grouped ? " mx-company-table-expanded [@media_screen]:[container-type:normal]" : ""), ref: tableContainer }}
      label={t("底层持仓", "Underlying holdings")}
      className={[
        companyInstrumentScopeClass,
        "mx-table [@media_screen]:data-[company-expanded]:block",
        "[@media_screen]:data-[company-expanded]:[&_:is(thead,tbody)]:block",
        "[@media_screen]:data-[company-expanded]:[&_tr]:grid [@media_screen]:data-[company-expanded]:[&_tr]:grid-cols-(--company-columns) [@media_screen]:data-[company-expanded]:[&_tr]:items-stretch",
        "[@media_screen]:data-[company-expanded]:[&_:is(td,th)]:grid [@media_screen]:data-[company-expanded]:[&_:is(td,th)]:content-center [@media_screen]:data-[company-expanded]:[&_:is(td,th)]:whitespace-normal [@media_screen]:data-[company-expanded]:[&_:is(td,th)]:wrap-anywhere",
      ].join(" ")}
      pinFirst={!grouped}
      deferInitialOverflow={id > 0}
      data-company-records={count} data-company-batches={pending ? "pending" : undefined}
      data-company-expanded={grouped || undefined} role="table"
      style={grouped ? { "--company-columns": columnWidths } as CSSProperties : undefined}>
      <TableHeader ref={measureColumns} role="rowgroup">
        <TableRow role="row">
          <TableHead scope="col" role="columnheader" aria-sort={sort === "name" ? "ascending" : undefined}>{t("名称", "Name")}</TableHead>
          <TableHead scope="col" role="columnheader">{t("国家/地区", "Country")}</TableHead>
          <TableHead scope="col" role="columnheader" className="mx-align-right" aria-sort={sort === "direct" ? "descending" : undefined}>{t("直接持有", "Direct")}</TableHead>
          <TableHead scope="col" role="columnheader" className="mx-align-right" aria-sort={sort === "indirect" ? "descending" : undefined}>{t("基金内持有", "Via funds")}</TableHead>
          <TableHead scope="col" role="columnheader" className="mx-align-right" aria-sort={sort === "total" ? "descending" : undefined}>{t("合计敞口", "Total exposure")}</TableHead>
        </TableRow>
      </TableHeader>
      {visibleRows}
    </Table>
    </KeepCompanyFocus>
  );
});

/** Pages of underlying assets; a narrow row shows « ‹ 2 / 44 › » in place of page numbers. */
function ExposurePager({
  label,
  total,
  value,
  onChange,
}: {
  /** Phones show a pager above and below the list, so each names its place. */
  label: string;
  total: number;
  value: number;
  onChange: (value: number) => void;
}) {
  return <Pagination label={label} total={total} value={value} onChange={onChange} responsive
    className="min-w-0 flex-auto phone-viewport:basis-full" />;
}

function CompanyCount({ count, countRef }: { count?: string; countRef: RefObject<HTMLSpanElement | null> }) {
  return <span ref={countRef} inert data-company-inactive="" className={cn("data-[company-inactive]:invisible", !count && "sr-only")}>
    <span data-company-count="" aria-hidden="true">{count}</span>
    <StatusMessage message={count} currentOnly />
  </span>;
}

/**
 * The company list's controls. Desktop keeps every filter inline. Phones keep search with 筛选 on one row and
 * sort with the view switch on the next; country, sector and ownership open under 筛选, which counts those set.
 */
function CompanyToolbar({
  phone,
  search,
  filters,
  sort,
  view,
  active,
  filtered,
  count,
  countRef,
  onClear,
  searchInput,
}: {
  phone: boolean;
  search: ReactNode;
  filters: ReactNode;
  sort: ReactNode;
  view: ReactNode;
  /** How many of country, sector and ownership are set. */
  active: number;
  /** A search or a filter is set, so the result count and 清除筛选 apply. */
  filtered: boolean;
  count: string;
  countRef: RefObject<HTMLSpanElement | null>;
  onClear: () => void;
  searchInput: RefObject<HTMLInputElement | null>;
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const [open, setOpen] = useState(false);
  const toggle = useRef<HTMLButtonElement>(null);
  const panel = useId();
  // Desktop: filters on the left, the view switch on the right, one row.
  if (!phone)
    return (
      <div className={toolbarClass} style={{ margin: "20px 0" }}>
        <div className="mx-exposure-filters flex flex-wrap items-center gap-mx-sm [&_.tm-picker]:w-[160px]">
          {search}
          {filters}
          {sort}
          {filtered && (
              <Button variant="ghost" onClick={() => {
                onClear();
                searchInput.current?.focus({ preventScroll: true });
              }}>
                {t("清除筛选", "Clear filters")}
              </Button>
          )}
          <CompanyCount count={filtered ? count : undefined} countRef={countRef} />
        </div>
        {view}
      </div>
    );
  return (
    <div className="mx-exposure-toolbar mt-5 mb-mx-md data-[filtered]:mb-1 [&>*+*]:mt-mx-sm" data-filtered={filtered || undefined}>
      <div className={exposureRowClass}>
        {search}
        <Button
          ref={toggle}
          variant="outline"
          className="mx-exposure-filter-toggle group/filter self-stretch h-auto aria-expanded:bg-muted aria-expanded:text-link"
          aria-expanded={open}
          aria-controls={panel}
          onClick={() => setOpen(!open)}
        >
          <ListFilter size={16} aria-hidden="true" />
          {t("筛选", "Filters")}
          {active > 0 && (
            <>
              <Badge className="mx-exposure-filter-count ms-1.5 inline-grid h-[18px] min-w-[18px] place-items-center rounded-[9px] bg-selection px-[5px] py-0 text-[0.75rem] text-link tabular-nums group-aria-expanded/filter:bg-card phone-viewport:text-(length:--mx-text-label)" aria-hidden="true">{active}</Badge>
              <span className="sr-only">{locale === "zh" ? `（已选 ${active} 项）` : `(${active} active)`}</span>
            </>
          )}
        </Button>
      </div>
      <div id={panel} className="mx-exposure-filter-panel grid grid-cols-[repeat(auto-fit,minmax(min(100%,140px),1fr))] gap-2 [&[hidden]]:hidden" hidden={!open}>
        {filters}
      </div>
      <div className={exposureRowClass}>
        {sort}
        {view}
      </div>
      {/* Mounted while empty, so the first count after a change is announced as well. */}
      <div className="mx-exposure-result data-[filtered]:flex data-[filtered]:items-center data-[filtered]:justify-between data-[filtered]:gap-3 data-[filtered]:text-[12px] data-[filtered]:text-muted-foreground data-[filtered]:tabular-nums [&:not([data-filtered])]:mt-0" data-filtered={filtered || undefined}>
        <CompanyCount count={filtered ? count : undefined} countRef={countRef} />
        {filtered && (
          <Button
            variant="ghost"
            className="-me-mx-md pointer-coarse:-my-0.5 pointer-coarse:min-h-[44px]"
            onClick={(event) => {
              // The button leaves with the filters; keyboard focus returns to 筛选 rather than the page.
              const focused = event.currentTarget === document.activeElement;
              onClear();
              if (focused) toggle.current?.focus();
            }}
          >
            {t("清除筛选", "Clear filters")}
          </Button>
        )}
      </div>
    </div>
  );
}

export function Lookthrough() {
  const t = useCopy();
  const params = useSearchParams();
  const cited = params?.get("evidence") && params.get("snapshotId") || undefined;
  const query = useDashboardLens("holdings-lookthrough", undefined, true, cited ? {detail:"summary"} : undefined, cited);
  const publicationFailure = usePublicationFailure(query.dataUpdatedAt);
  const exposure = query.data?.lookthrough;
  const failure = query.isRefetchError ? { updatedAt: query.dataUpdatedAt, retry: query.refetch } : publicationFailure;
  useAssistantPageContext({ page: "holdings", scope: "broker_total" }, !exposure || Boolean(cited && query.isError));
  return <>
    <QueryReadStatus key={cited ?? "live"} label={t("穿透持仓", "Look-through holdings")}
      failed={!cited && query.isError && !query.data}
      refreshFailed={!!exposure?.available && !!failure?.updatedAt && (!cited || !query.isError)}
      ready={query.isSuccess && !!exposure} error={query.error} />
    {query.isPending ? (
    <Pending shape="holdings" label={t("正在读取穿透持仓…", "Loading look-through holdings…")} />
  ) : cited && query.isError ? (
    <div data-cited-missing=""><Empty title={t("引用的数据版本暂不可用","Cited publication unavailable")} /></div>
  ) : query.isError && !query.data ? (
    <QueryError retry={query.refetch} />
  ) : query.data && exposure ? (
    <Exposure key={cited ? params?.toString() : "latest"} data={exposure} snapshot={query.data.runId} failure={failure} />
  ) : (
    <Empty title={t("暂无穿透记录", "No look-through records")} />
  )}</>;
}
function Exposure({
  data,
  snapshot,
  failure,
}: {
  data: LookthroughData;
  snapshot: string;
  failure?: { updatedAt: number; retry: () => unknown };
}) {
  const t = useCopy();
  const { locale } = useLocale();
  const { data: profile } = useWorkspaceProfile();
  const when = useEvidenceTime();
  const finePointer = useFinePointer();
  const {ready, open: sidebarOpen} = useAssistant();
  const compactDesktop = useBreakpoint("compactDesktop");
  const dockedAssistant = sidebarOpen && !compactDesktop;
  const params = useSearchParams();
  const recordOnly = params?.get("record") === "1";
  const scopedAccount = params?.get("account");
  const dimensionsByKey = {company: "companies", country:"countries", sector:"sectors", gics:"gics"} as const;
  const linkedDimension = params?.get("dimension") as keyof typeof dimensionsByKey;
  const linkedCompany = useMemo(() => {
    if (linkedDimension !== "company" || !params?.get("category") || params.get("group")) return null;
    const entity = params.get("entityId"), category = params.get("category");
    const matches = data.positions.filter(p => entity ? p.entityId === entity : (p.isin || p.ticker || p.name) === category);
    return matches.length === 1 ? matches[0] : null;
  }, [data.positions,linkedDimension,params]);
  const [choice, setChoice] = useState<{category: string; name:string; entityId?:string; group?: AllocationSlice["group"]; snapshotId?: string} | null>(() => {
    const category=params?.get("category");
    const group=params?.get("group");
    if (!category || !dimensionsByKey[linkedDimension]) return null;
    // A cited category arrives as its source name; the card titles it as the page lists it.
    const name = linkedCompany?.name ?? (linkedDimension === "country" ? countryName(category, locale)
      : linkedDimension === "company" ? category : industryName(category, locale));
    return {category,name,entityId:params?.get("entityId") ?? undefined, snapshotId: linkedCompany ? snapshot : undefined,
      ...(group==="tail" || group==="unresolved" ? {group} : {})};
  });
  const [initialChoice] = useState(choice);
  const [view, setView] = useState<
    "companies" | "countries" | "sectors" | "gics" | "sources"
  >(dimensionsByKey[linkedDimension] ?? "companies");
  const [filters, setFilters] = useState(initialCompanyFilters);
  const { search, country, sector, ownership, sort } = filters;
  const latestFilters = useRef(filters);
  const requestedFilterKey = useRef(companyFilterKey(initialCompanyFilters));
  const searchInput = useRef<HTMLInputElement>(null);
  const resultSets = useRef<HTMLDivElement>(null);
  const countRef = useRef<HTMLSpanElement>(null);
  const [selection, setSelection] = useState(() => linkedCompany ? { position: linkedCompany, snapshotId: snapshot } : null);
  const selected = selection?.position;
  const detailTrigger = useRef<HTMLButtonElement>(null);
  const detailCompanyKey = useRef<string>(null);
  useAssistantPageContext({
    page: "holdings", scope: "broker_total", ticker: selected?.ticker ?? undefined, snapshotId: selection?.snapshotId ?? snapshot,
  });
  // The first row shown, so a page-size change keeps the same rows in view.
  const [start, setStart] = useState(0);
  const [showAll, setShowAll] = useState(false);
  const phone = useBreakpoint("phone");
  const [recordProbe, setRecordProbe] = useState<HTMLSpanElement | null>(null);
  const compactRecords = useCompactRecords(recordProbe);
  const listTop = useRef<HTMLDivElement>(null);
  const [pageAnnounced, setPageAnnounced] = useState(false);
  const companySearch = useDeferredValue(search.trim().toLowerCase());
  const effectiveSearch = showAll ? search.trim().toLowerCase() : companySearch;
  const [chart, setChart] = useState(params?.get("group") ? "pie" : "rank");
  const companyComposition = useMemo(() => companyAllocation(data), [data]);
  const prepared = useMemo(
    () => prepareLookthroughPositions(data.positions, locale),
    [data.positions, locale],
  );
  const sorted = useMemo(
    () => sortPreparedPositions(prepared.items, sort),
    [prepared.items, sort],
  );
  const rows = useMemo(
    () => filterPreparedPositions(sorted, {
      search: effectiveSearch, country, sector, ownership,
    }),
    [sorted, effectiveSearch, country, sector, ownership],
  );

  const filtered = Boolean(search.trim()) || country !== "all" || sector !== "all" || ownership !== "all";
  const activeFilters = [country, sector, ownership].filter((value) => value !== "all").length;
  // Large pages keep the ranking scannable; "show all" lifts paging with the same filters.
  // Compact layouts page through 25 cards, with controls above and below.
  const pageSize = compactRecords ? PHONE_PAGE_SIZE : DESKTOP_PAGE_SIZE;
  const pages = showAll ? 1 : Math.max(1, Math.ceil(rows.length / pageSize));
  const currentPage = Math.min(Math.floor(start / pageSize) + 1, pages);
  const setPage = (value: number) => {
    setPageAnnounced(false);
    setStart((value - 1) * pageSize);
  };
  const syncCompanyResults = () => {
    const results = resultSets.current;
    if (!results) return;
    const inactive = results.dataset.companyFilterKey !== requestedFilterKey.current;
    for (const element of [results, countRef.current]) {
      if (!element || element.inert === inactive) continue;
      element.inert = inactive;
      element.toggleAttribute("data-company-inactive", inactive);
    }
  };
  // A transition can commit after another input event. Check the key again before paint.
  useLayoutEffect(syncCompanyResults);
  const changeCompanyFilters = (updates: Partial<CompanyFilters>) => {
    const next = { ...latestFilters.current, ...updates };
    latestFilters.current = next;
    requestedFilterKey.current = companyFilterKey(next);
    syncCompanyResults();
    const apply = () => {
      setFilters(next);
      setPage(1);
    };
    if (!showAll || rows.length <= LARGE_COMPANY_LIST) {
      apply();
      return;
    }
    // Keep the replacement render interruptible by later input.
    startTransition(apply);
  };
  const changePage = (value: number, fromBottom = false) => {
    setStart((value - 1) * pageSize);
    setPageAnnounced(true);
    if (fromBottom && compactRecords) {
      listTop.current?.focus({ preventScroll: true });
      listTop.current?.scrollIntoView({ block: "start" });
    } else if (compactRecords && (value === 1 || value === pages)) {
      // At the boundary the activated edge button becomes disabled.
      listTop.current?.focus({ preventScroll: true });
    }
  };
  const filterKey = companyFilterKey({ search: effectiveSearch, country, sector, ownership, sort });
  const batchKey = showAll ? filterKey : "";
  const displayedRows = useMemo(
    () =>
      showAll
        ? rows
        : rows.slice((currentPage - 1) * pageSize, currentPage * pageSize),
    [showAll, rows, currentPage, pageSize],
  );

  const countryOptions = useMemo(
    () => [{ value: "all", label: t("全部国家", "All countries") }, ...prepared.countries],
    [prepared.countries, t],
  );
  const sectorOptions = useMemo(
    () => [{ value: "all", label: t("全部板块", "All sectors") }, ...prepared.sectors],
    [prepared.sectors, t],
  );

  const clearFilters = () => {
    if (searchInput.current) searchInput.current.value = "";
    changeCompanyFilters({ search: "", country: "all", sector: "all", ownership: "all" });
  };
  const countryAllocation = useMemo(
    () =>
      [
        ...objects(data.countryAllocation)
          .reduce((merged, row) => {
            const key = lookthroughCountryKey(str(row.country));
            const previous = merged.get(key);
            merged.set(
              key,
              previous
                ? {
                    ...previous,
                    valueGbp: (numeric(previous.valueGbp) ?? 0) + (numeric(row.valueGbp) ?? 0),
                    allocationPct:
                      (numeric(previous.allocationPct) ?? 0) + (numeric(row.allocationPct) ?? 0),
                  }
                : row,
            );
            return merged;
          }, new Map<string, Record<string, unknown>>())
          .values(),
      ].sort((a, b) => (numeric(b.valueGbp) ?? 0) - (numeric(a.valueGbp) ?? 0)),
    [data.countryAllocation],
  );
  const allocations = useMemo(
    () =>
      view === "countries"
        ? countryAllocation
        : objects(
            view === "gics"
              ? data.gicsSubIndustryAllocation
              : data.industryAllocation,
          ),
    [view, countryAllocation, data.gicsSubIndustryAllocation, data.industryAllocation],
  );
  const inspect = useCallback(
    (row: Pick<AllocationSlice, "name" | "category" | "group" | "entityId">, snapshotId?: string) =>
      setChoice(
        row.category
          ? { name: row.name, category: row.category, entityId: row.entityId, group: row.group, snapshotId }
          : null,
      ),
    [],
  );
  const inspectPosition = useCallback(
    (position: LookthroughPosition, snapshotId: string) => inspect({
      name: position.name,
      entityId: position.entityId || undefined,
      category: position.isin || position.ticker || position.name,
    }, snapshotId),
    [inspect],
  );
  const selectPosition = useCallback(
    (position: LookthroughPosition, trigger: HTMLButtonElement) => {
      detailTrigger.current = trigger;
      detailCompanyKey.current = trigger.closest<HTMLElement>("[data-company-key]")?.dataset.companyKey ?? null;
      setSelection({ position, snapshotId: snapshot });
      if (ready) inspectPosition(position, snapshot);
    },
    [ready, inspectPosition, snapshot],
  );
  if (!data.available)
    return (
      <Panel>
        <Empty
          title={t(
            "底层持仓还在等待数据",
            "Underlying holdings are not available yet",
          )}
          description={t(
            "完成完整更新后，ETF 成分和分类覆盖将显示在这里。",
            "Run a full update to see ETF constituents and classification coverage.",
          )}
          action={
            <Link href="/health" data-slot="button" className={buttonVariants()}>
              {t("查看数据更新", "Open data status")}
            </Link>
          }
        />
      </Panel>
    );
  // "Taiwan" and "Taiwan Region" are one place; filters and totals use the country code.
  const place = lookthroughCountryKey;
  const countryLabel = (name: string | null | undefined) => countryName(name, locale);
  const className = (name: string | null | undefined) => industryName(name, locale);
  const allocationLabel = (r: Record<string, unknown>) =>
    r.country != null
      ? countryLabel(str(r.country))
      : className(str(r.subIndustry ?? r.name ?? r.industry ?? r.label)) || "—";
  const dimension = view === "companies" ? "company" : view === "sectors" ? "sector" : view === "countries" ? "country" : "gics";
  const categoryKey = (row: Record<string,unknown>) => str(row.country ?? row.subIndustry ?? row.industry ?? row.name);
  const citedWeight = params?.get("evidence") === "exposure_benchmark" && choice?.category === params.get("category") && dimension === linkedDimension;
  const source = params?.get("benchmarkSource"), asOf = params?.get("benchmarkAsOf"), observation = params?.get("benchmarkObservation");
  if (citedWeight && (source !== (dimension === "sector" ? "SWDA" : "SSAC") || !asOf || !/^\d{4}-\d{2}-\d{2}$/.test(asOf) || !observation || !/^bw_[0-9a-f]{16}$/.test(observation))) {
    return <div data-cited-missing=""><Empty title={t("引用的基准权重记录暂不可用","Cited benchmark weight unavailable")} /></div>;
  }
  const showBenchmarkRecord = Boolean(recordOnly && choice === initialChoice && citedWeight);
  const readingChoice = recordOnly && choice === initialChoice && !showBenchmarkRecord ? null : choice;
  const role = <PageInspection role="exposure" showInline={showBenchmarkRecord} object={choice?.name ?? t("穿透配置","Look-through allocation")}
    context={readingChoice ? {dimension,category:readingChoice.category,...(citedWeight && source && asOf && observation ? {citedBenchmark:source,citedBenchmarkAsOf:asOf,citedBenchmarkObservation:observation} : {}),...(readingChoice.entityId ? {entityId:readingChoice.entityId} : {}),...(readingChoice.group ? {group:readingChoice.group} : {})} : undefined} snapshotId={choice?.snapshotId ?? snapshot} onClose={() => setChoice(null)} />;
  if (params?.get("snapshotId") && choice && !choice.group) {
    const hasRecord = dimension === "company" ? !!linkedCompany || !params.get("category") || choice.category !== params.get("category")
      : allocations.some(row => dimension === "country" ? place(categoryKey(row)) === place(choice.category) : categoryKey(row) === choice.category);
    if (!hasRecord) return <div data-cited-missing=""><Empty title={t("引用的配置记录暂不可用","Cited allocation unavailable")} /></div>;
  }
  const changeChart = (value: string) => {setChoice(null); setChart(value);};
  const top = companyComposition.rows.slice(0, 3);
  const concentration = top.reduce((sum, row) => sum + (row.weight ?? 0), 0);
  // The backend measures resolved securities against total invested value.
  const unresolved = data.investedValueGbp > 0 ? Math.max(0, 1 - data.lookthroughCoveragePct) : null;
  const classificationLow = data.gicsCoveragePct < COVERAGE_FLOOR;
  const dimensions = [
    { value: "companies" as const, label: t("公司", "Companies") },
    { value: "countries" as const, label: t("国家/地区", "Countries") },
    { value: "sectors" as const, label: t("板块", "Sectors") },
    { value: "gics" as const, label: t("GICS 子行业", "GICS sub-industries") },
    { value: "sources" as const, label: t("来源与覆盖", "Sources & coverage") },
  ];
  const dimensionBasis = view === "countries"
    ? t("直接持仓按风险所属国归类。基金使用发行商公布的地域分布，未公布时按成分的风险所属国归类。", "Direct holdings use country of risk. Funds use the issuer's geographic breakdown, falling back to constituent countries of risk.")
    : view === "sectors"
      ? t("直接持仓按股票板块归类。基金使用发行商公布的板块分布，未公布时按成分的 GICS 板块归类。", "Direct holdings use the equity sector. Funds use the issuer's sector breakdown, falling back to constituent GICS sectors.")
      : t("GICS 子行业由证券主数据归类，待分类股票和不适用的基金剩余敞口单独列示。", "The security master assigns GICS sub-industries. Equities awaiting classification and ineligible fund residuals are listed separately.");
  const pageStatus = locale === "zh" ? `第 ${currentPage} 页，共 ${pages} 页` : `Page ${currentPage} of ${pages}`;
  const investName = accountName(profile, "A");
  const isaName = accountName(profile, "B");
  const namedBasis = locale === "zh"
    ? `占 ${investName} 与 ${isaName} 的合计已投资资产`
    : `of invested assets across ${investName} and ${isaName}`;
  const exposureBasis = scopedAccount === "A" || scopedAccount === "B"
    ? namedBasis : t("占全部投资账户已投资资产", "of invested assets across all investment accounts");
  const investedCoverageLabel = t("已投资资产穿透覆盖", "Invested asset coverage");
  const gicsCoverageLabel = t("GICS 适用资产分类覆盖", "GICS eligible asset coverage");
  return (
    <>
      <div className={[
        "mx-exposure-basis mt-1 mb-mx-md flex flex-wrap items-center gap-x-3 gap-y-2 text-[12px] text-muted-foreground",
        "[&_strong]:text-foreground [&_strong]:tabular-nums [&_.tm-reading-trigger]:inline [&_.mx-freshness]:ms-auto",
        "[.mx-page_&]:phone-viewport:my-[calc(-1*var(--mx-space-tight))] [.mx-page_&]:phone-viewport:gap-x-[9px] [.mx-page_&]:phone-viewport:gap-y-[3px]",
      ].join(" ")}>
        <span>{t("前三大公司", "Top three companies")}{" "}
          {top.length ? <Help label={t("前三大公司", "Top three companies")}
            triggerContent={<strong>{percent(concentration)}</strong>}
            triggerLabel={t("前三大公司", "Top three companies") + " · " + percent(concentration)}>
            <p>{top.map(({ name }) => name).join(" · ")}</p>
          </Help> : <strong>{percent(concentration)}</strong>}
        </span>
        <span>{t("未穿透与其他资产", "Unresolved & other assets")} <strong>{percent(unresolved)}</strong></span>
        <span className="mx-exposure-denominator">{exposureBasis}</span>
        {classificationLow && (
          <Tag tone="warn">
            {t("GICS 分类覆盖 ", "GICS classified ")}
            {percent(data.gicsCoveragePct)}
          </Tag>
        )}
        <Freshness date={data.brokerAsOf || data.generatedAt} />
        {failure && <UpdateFailure {...failure} />}
      </div>
      <Panel className={tableVariantsClass}>
        <span className={tableModeProbeClass} ref={setRecordProbe} aria-hidden="true" />
        <TabsScope value={view} onChange={(value) => {setChoice(null); setView(value);}}>
        <Tabs activation="automatic"
          label={t("穿透维度", "Exposure dimension")}
          value={view}
          options={dimensions}
        />
        <TabPanel value={view}>
        {/* The open dimension heads its section, so the details below sit one level under it. */}
        <h2 className="sr-only">{dimensions.find((d) => d.value === view)?.label}</h2>
        {view === "companies" ? (
          <>
            <CompanyToolbar
              phone={phone}
              search={
                <SearchInput
                  className="mx-search-input w-[260px] max-w-full phone-viewport:w-full"
                  ref={searchInput}
                  defaultValue={search}
                  onChange={e => changeCompanyFilters({ search: e.currentTarget.value })}
                  aria-label={t("搜索底层持仓", "Search underlying holdings")}
                  placeholder={t(
                    "公司、代码、ISIN 或行业…",
                    "Company, ticker, ISIN or industry…",
                  )}
                  leading={<Search aria-hidden="true" size={18} />}
                />
              }
              filters={
                <>
                  <SearchPicker
                    aria-label={t("国家筛选", "Filter country")}
                    value={country}
                    onChange={v => changeCompanyFilters({ country: v ?? "all" })}
                    options={countryOptions}
                  />
                  <SearchPicker
                    aria-label={t("板块筛选", "Filter sector")}
                    value={sector}
                    onChange={v => changeCompanyFilters({ sector: v ?? "all" })}
                    options={sectorOptions}
                  />
                  <SelectPicker
                    aria-label={t("持有方式", "Ownership")}
                    value={ownership}
                    onChange={v => changeCompanyFilters({ ownership: (v as LookthroughOwnership | null) ?? "all" })}
                    options={[
                      { value: "all", label: t("全部持有方式", "All ownership") },
                      { value: "direct", label: t("仅直接持有", "Direct only") },
                      {
                        value: "indirect",
                        label: t("仅基金内持有", "Funds only"),
                      },
                      {
                        value: "both",
                        label: t("直接与基金内都有", "Direct and funds"),
                      },
                    ]}
                  />
                </>
              }
              sort={
                <SelectPicker
                  aria-label={t("敞口排序", "Sort exposure")}
                  value={sort}
                  onChange={v => changeCompanyFilters({ sort: (v as LookthroughSort | null) ?? "total" })}
                  options={[
                    { value: "total", label: t("总敞口优先", "Largest total") },
                    {
                      value: "direct",
                      label: t("直接持有优先", "Largest direct"),
                    },
                    {
                      value: "indirect",
                      label: t("基金内持有优先", "Largest indirect"),
                    },
                    { value: "name", label: t("名称 A–Z", "Name A–Z") },
                  ]}
                />
              }
              view={
                <Segments
                  label={t("公司视图", "Company view")}
                  value={chart}
                  onChange={changeChart}
                  options={[
                    { value: "rank", label: t("排名", "Rank") },
                    // Phones show "Mix", so sort and the view switch share one row down to 320px.
                    { value: "pie",
                      label: filtered ? t("组成 · 全组合", "Composition · Unfiltered portfolio") : t("组成", "Composition"),
                      short: filtered ? t("全组合", "Unfiltered portfolio") : t("组成", "Mix") },
                  ]}
                />
              }
              active={activeFilters}
              filtered={filtered}
              count={number(rows.length, 0) + " / " + number(data.positions.length, 0)}
              countRef={countRef}
              onClear={clearFilters}
              searchInput={searchInput}
            />
            {chart === "pie" && <section aria-label={t("全部投资账户的组成", "Composition across all investment accounts")}>
              <AllocationComposition
              key={ready ? "companies" : `companies-${snapshot}`}
              companies
              initialGroup={choice?.group} onInspect={ready ? inspect : undefined} reading={role}
              rows={companyComposition.rows}
              remainder={companyComposition.remainder}
              />
            </section>}
            <StatusMessage message={pageAnnounced && pages > 1 ? pageStatus : undefined} />
            {compactRecords && pages > 1 && (
              <div className={exposurePagingClass + " mb-[4px] [scroll-margin-block-start:24px] dock-viewport:[scroll-margin-block-start:16px] " + holdingFocusClass} ref={listTop} tabIndex={-1}
                role="group" aria-label={t("底层持仓分页", "Underlying holding pages")}>
                <ExposurePager
                  label={t("底层持仓分页（列表上方）", "Underlying holding pages, above the list")}
                  total={pages}
                  value={currentPage}
                  onChange={(value) => changePage(value)}
                />
              </div>
            )}
            <UnderlyingHoldings
              key={compactRecords ? "cards" : "table"}
              items={displayedRows}
              expanded={showAll}
              resultSets={resultSets}
              filterKey={filterKey}
              batchKey={batchKey}
              phone={compactRecords}
              sort={sort}
              onSelect={selectPosition}
            />
            {(pages > 1 || showAll) && (
              <div className={exposurePagingClass + " mt-mx-md"}>
                {pages > 1 && (
                  <ExposurePager
                    label={
                      compactRecords
                        ? t("底层持仓分页（列表下方）", "Underlying holding pages, below the list")
                        : t("底层持仓分页", "Underlying holding pages")
                    }
                    total={pages}
                    value={currentPage}
                    onChange={(value) => changePage(value, true)}
                  />
                )}
                <Button
                  variant="ghost"
                  onClick={() => {
                    setShowAll((expanded) => !expanded);
                    setPageAnnounced(false);
                    setStart(0);
                  }}
                >
                  {showAll
                    ? t("分页显示", "Show in pages")
                    : t("显示全部 ", "Show all ") + number(rows.length, 0)}
                </Button>
              </div>
            )}
          </>
        ) : view === "sources" ? (
          <div className="mt-mx-lg flex flex-col gap-mx-lg">
            <Facts
              rows={[
                [
                  <Help key="invested-coverage" label={t("覆盖口径", "Coverage basis")}
                    triggerContent={investedCoverageLabel} triggerLabel={investedCoverageLabel + " · " + t("覆盖口径", "Coverage basis")}>
                    <p>{t("已投资资产覆盖包含直接持仓与已穿透的基金成分。", "Invested asset coverage includes direct holdings and resolved fund constituents.")}</p>
                    <Facts rows={[
                      [t("已穿透市值", "Resolved value"), currency(data.lookthroughValueGbp)],
                      [t("已投资市值", "Invested value"), currency(data.investedValueGbp)],
                      [t("已分类资产", "Classified assets"), currency(data.gicsClassifiedValueGbp)],
                      [t("适用 GICS 资产", "GICS eligible assets"), currency(data.gicsEligibleValueGbp)],
                    ]} />
                  </Help>,
                  percent(data.lookthroughCoveragePct),
                ],
                [
                  gicsCoverageLabel,
                  percent(data.gicsCoveragePct),
                ],
                [t("ETF 投资市值", "ETF invested value"), currency(data.etfValueGbp)],
                [
                  t("已穿透市值", "Resolved value"),
                  currency(data.lookthroughValueGbp),
                ],
                [
                  t("已分类资产", "Classified assets"),
                  currency(data.gicsClassifiedValueGbp),
                ],
                [
                  t("待分类资产", "Awaiting classification"),
                  currency(data.gicsPendingValueGbp),
                ],
                [
                  t("不适用 GICS", "GICS not applicable"),
                  currency(data.gicsNotApplicableValueGbp),
                ],
                [t("现金", "Cash"), currency(data.cashValueGbp)],
              ]}
            />
            {objects(data.sources).map((source, i) => {
              const sourceDate = str(source.asOf ?? source.holdingsAsOf).trim();
              const displayedDate = sourceDate ? when(sourceDate) : "—";
              const href = safeUrl(str(source.sourceUrl));
              return <Card as="div" appearance="plain" className="rounded-[var(--radius-popover)] border border-panel-edge bg-popover p-[15px] text-[0.75rem]" key={i}>
                <strong>
                  {str(source.ticker ?? source.etfTicker ?? source.source) ||
                    t("数据来源", "Data source")}
                </strong>
                <Facts
                  rows={[
                    [
                      t("截至", "As of"),
                      displayedDate === "—" ? displayedDate : <time className="tabular-nums" dateTime={sourceDate}>{displayedDate}</time>,
                    ],
                    [
                      t("状态", "Status"),
                      (numeric(source.unweightedHoldingsCount) ?? 0) > 0
                        ? t("部分记录未提供权重", "Some holdings have no reported weight")
                        : source.status === "verified"
                          ? t("已核验", "Verified")
                          : t("暂不可用", "Unavailable"),
                    ],
                    [t("发行商", "Issuer"), str(source.issuer) || "—"],
                    [
                      t("成分记录数", "Constituent records"),
                      number(source.holdingsCount, 0),
                    ],
                    [
                      t("已覆盖权重", "Resolved weight"),
                      number(source.weightTotalPct) + "%",
                    ],
                  ]}
                />
                {href && (
                  <TextLink href={href} className={textLinkClass} data-slot="text-link" inline>
                    {t("查看来源", "View source")}
                  </TextLink>
                )}
              </Card>;
            })}
          </div>
        ) : (
          <div style={{ marginTop: 18 }}>
            <div className="mb-mx-md flex flex-wrap items-center justify-between gap-mx-md">
              <Segments
                label={t("配置图形", "Allocation chart")}
                value={chart}
                onChange={changeChart}
                options={[
                  { value: "rank", label: t("明细", "Details") },
                  { value: "pie", label: t("组成", "Composition"), short: t("组成", "Mix") },
                ]}
              />
              <Help label={t("配置口径", "Allocation basis")}>
                <p>{dimensionBasis}</p>
              </Help>
            </div>
            {chart === "pie" && <AllocationComposition
              initialGroup={choice?.group} onInspect={ready ? inspect : undefined} reading={role}
              key={ready ? view : `${view}-${snapshot}`}
              rows={allocations.map((row) => ({
                name: allocationLabel(row),category: categoryKey(row),
                value: numeric(row.valueGbp),
                weight: numeric(row.allocationPct),
              }))}
            />}
            {chart !== "pie" && role}
            <EvidenceTable
              key={view}
              label={t("完整配置明细", "Complete allocation details")}
              rows={allocations}
              rowKey={categoryKey}
              className="tm-allocation-table phone-viewport:[&_:is(th,td)]:[--tm-table-cell-inline:var(--spacing-px-8)]"
              columns={[
                { label: t("分类", "Category"), value: row => ready ? <button type="button" className={textLinkClass + " " + wrappingTableLinkClass} data-cited-allocation={params?.has("evidence") && (dimension === "country" ? place(categoryKey(row)) === place(params.get("category") ?? "") : categoryKey(row) === params.get("category")) || undefined} onClick={() => inspect({name:allocationLabel(row),category:categoryKey(row)})}>{allocationLabel(row)}</button> : allocationLabel(row) },
                {
                  label: t("金额 · GBP", "Value · GBP"),
                  value: (r) => currency(r.valueGbp),
                  numeric: true,
                },
                {
                  label: t("权重", "Weight"),
                  value: (r) => percent(r.allocationPct),
                  numeric: true,
                },
              ]}
            />
          </div>
        )}
        </TabPanel>
        </TabsScope>
      </Panel>
      <Narrative snapshot={snapshot} lens="hidden_exposure" page="holdings" />
      {view === "companies" && chart !== "pie" && (!selected || phone) && role}
      <WorkspaceSheet
        modal={!dockedAssistant}
        preventOutsideDismiss={dockedAssistant}
        className={dockedAssistant ? "mx-exposure-sheet-docked right-[calc(var(--mx-assistant-dock-width)+14px)] max-w-[calc(100%-var(--mx-assistant-dock-width)-14px)]" : undefined}
        open={Boolean(selection) && !(phone && (sidebarOpen || (ready && readingChoice)))}
        onClose={() => {setSelection(null); setChoice(null);}}
        title={t("穿透后的真实敞口", "Underlying exposure")}
        closeLabel={t("关闭底层敞口", "Close underlying exposure")}
        finalFocus={() => {
          if (detailTrigger.current?.isConnected && !detailTrigger.current.closest("[data-company-inactive]")) return detailTrigger.current;
          const key = detailCompanyKey.current;
          return (key ? companyButton(document, key) : null) ?? searchInput.current ?? true;
        }}
      >
        {selection && selected && (
          <div className={"mx-cited-holding-details mx-exposure-detail flex flex-col gap-mx-lg " + holdingDetailNameClass}>
            <Instrument ticker={selected.ticker ?? "—"} name={selected.name} />
            <Metric
              large
              label={t("合计敞口", "Total exposure")}
              value={currency(selected.valueGbp, "GBP", 2)}
            />
            <Facts
              rows={[
                [
                  t("直接持有", "Direct"),
                  currency(selected.directValueGbp),
                ],
                [
                  t("基金内持有", "Via funds"),
                  currency(selected.indirectValueGbp),
                ],
                [
                  t("组合占比", "Portfolio weight"),
                  percent(selected.allocationPct),
                ],
                [t("国家/地区", "Country"), countryName(selected.country, locale)],
                [
                  t("子行业", "Sub-industry"),
                  selected.gics?.subIndustryName
                    ? industryName(selected.gics.subIndustryName, locale)
                    : t("未分类", "Unclassified"),
                ],
                ["ISIN", selected.isin ?? "—"],
              ]}
            />
            {!finePointer && <MarketQuoteBasis ticker={selected.ticker} />}
            {chart !== "pie" && (phone && ready ?
              <button type="button" data-autofocus className={textLinkClass}
                onClick={() => inspectPosition(selected, selection.snapshotId)}>
                ✦ {t("敞口","Exposure")}
              </button> : role)}
            <Panel title={t("通过这些基金持有", "Held through these funds")}>
              {objects(selected.etfContributors).length ? (
                objects(selected.etfContributors).map((c, i) => (
                  <Facts
                    key={i}
                    rows={[
                      [
                        str(c.etfTicker ?? c.ticker ?? c.name) || "—",
                        currency(c.valueGbp ?? c.contributionGbp),
                      ],
                    ]}
                  />
                ))
              ) : (
                <p className={proseClass}>
                  {t("无间接持仓来源。", "No indirect holding sources.")}
                </p>
              )}
            </Panel>
            {selected.ticker && (
              <Link
                href={"/research?ticker=" + encodeURIComponent(selected.ticker)}
                data-slot="button"
                className={buttonVariants()}
              >
                {t("查看研究", "View research")}
              </Link>
            )}
          </div>
        )}
      </WorkspaceSheet>
    </>
  );
}
