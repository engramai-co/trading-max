"use client";

import { textLinkClass } from "@/ui/workspace-primitives";
import { companyLogoClass } from "./read-styles";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import type { ResearchLensSnapshot, ResearchShell } from "@/lib/types";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { ChevronDown, Ellipsis, RotateCw, Trash } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { useLocale } from "@/components/locale-provider";
import { Button } from "@/components/ui/button";
import { formatCalendarDate, formatDateTime } from "@/ui/formatters";
import { currency, percent, tone } from "@/workspace/data";
import { quoteValue } from "./financial-values";
import { minus } from "./reading-figures";
import { companyLogoSrc, Panel, Tag, UpdateFailure, useCopy } from "./foundation";
import { DemoAsOf, useDemonstration } from "./demonstration";
import Link from "./link";
import { researchActionsClass, securityAmountClass } from "./research-styles";
import { lensFallback, priceBasis, type PriceTime } from "./research-price-basis";

type ResearchInstrument = ResearchShell["instruments"][number];

/** Re-reads the clock every minute so a quote turns late without new data. */
function useMinuteClock() {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);
  return now;
}

/** A late price names its session close or time in amber; a timely one stays quiet. */
function PriceTimeLabel({ time }: { time: PriceTime }) {
  const t = useCopy();
  const { locale, timeZone } = useLocale();
  const demonstration = useDemonstration();
  if (demonstration) return <DemoAsOf date={time.kind === "close" ? time.date : time.asOf} />;
  const when =
    time.kind === "close"
      ? formatCalendarDate(time.date, locale) + t("收盘", " close")
      : formatDateTime(time.asOf, locale, timeZone);
  if (time.stale)
    return (
      <small>
        <Tag tone="warn">{when}</Tag>
      </small>
    );
  return (
    <small>
      {when}
      {time.kind === "time" && time.delayMinutes
        ? " · " + t("延迟 ", "Delayed ") + time.delayMinutes + t(" 分钟", " min")
        : ""}
    </small>
  );
}

export function SecuritySwitcher({ name, open, onClick }: {
  name: string;
  open: boolean;
  onClick: React.MouseEventHandler<HTMLElement>;
}) {
  const t = useCopy();
  return (
    <Button
      type="button"
      variant="ghost"
      className="mx-security-switcher -my-[4px] -mx-2 pointer-coarse:-my-[8px] max-w-[calc(100%+1rem)] gap-1.5 px-[7px] py-[3px] text-left text-[length:inherit] leading-[inherit] font-[weight:inherit] tracking-[inherit] whitespace-normal pointer-coarse:min-w-11"
      aria-label={name + t("，打开研究清单", ", open research list")}
      aria-expanded={open}
      onClick={onClick}
    >
      <span className="min-w-0 [overflow-wrap:anywhere]">{name}</span>
      <ChevronDown className="text-muted-foreground" size={16} aria-hidden="true" />
    </Button>
  );
}

/** Give the reading a tab stop while its contents need horizontal scrolling. */
function useScrollableReading<T extends HTMLElement>(label: string, value: string | undefined) {
  const ref = useRef<T>(null);
  const [overflow, setOverflow] = useState(false);
  useLayoutEffect(() => {
    const element = ref.current;
    if (!element) {
      setOverflow(false);
      return;
    }
    const measure = () => setOverflow(element.clientWidth > 0 && element.scrollWidth > element.clientWidth);
    const observer = new ResizeObserver(measure);
    measure();
    observer.observe(element);
    // The price-change element becomes inline on wider layouts.
    if (element.parentElement) observer.observe(element.parentElement);
    return () => observer.disconnect();
  }, [value]);
  function scrollWithArrow(event: KeyboardEvent<T>) {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const step = event.key === "ArrowRight" ? 40 : event.key === "ArrowLeft" ? -40 : 0;
    if (!step) return;
    // WebKit can focus an overflow region without scrolling it on arrow keys.
    const element = event.currentTarget;
    const before = element.scrollLeft;
    element.scrollBy({ left: step, behavior: "instant" });
    if (element.scrollLeft !== before) event.preventDefault();
  }
  return {
    ref,
    tabIndex: overflow ? 0 : undefined,
    role: overflow ? "group" : undefined,
    "aria-label": overflow ? label : undefined,
    onKeyDown: overflow ? scrollWithArrow : undefined,
  };
}

/**
 * Name, listing and price of the selected stock or fund, shown once. The name is the
 * switcher: it opens the research list (or focuses the pinned one).
 */
export function SecurityHeader({
  ticker,
  selected,
  quote,
  quotePending,
  failure,
  listOpen,
  onSwitch,
}: {
  ticker: string;
  selected: Pick<ResearchInstrument, "name" | "exchange" | "held" | "directValueGbp" | "exposureGbp"> &
    Partial<Pick<ResearchInstrument, "brokerPrice" | "brokerPriceCurrency" | "brokerAsOf" | "brokerListing" | "usFundPeers">> &
    { fundIsin?: string | null };
  quote: ResearchLensSnapshot | undefined;
  quotePending: boolean;
  failure?: { updatedAt: number; retry: () => unknown };
  /** Whether the research list is open or pinned beside the page. */
  listOpen: boolean;
  onSwitch: React.MouseEventHandler<HTMLElement>;
}) {
  const t = useCopy();
  const now = useMinuteClock();
  const basis = priceBasis(
    selected,
    quote?.context?.quote,
    lensFallback(quote),
    new Date(now),
  );
  // Older services report only the look-through exposure.
  const heldValue = selected.directValueGbp ?? selected.exposureGbp;
  const holding = selected.held ? t("已持有 ", "Held ") + currency(heldValue, "GBP", 2) : undefined;
  const amount = basis.price == null ? undefined : quoteValue(
    basis.price, basis.currency, { unknownLabel: t("币种未提供", "Currency unavailable") },
  );
  const change = basis.changePct == null ? undefined : percent(basis.changePct, true, 2) +
    (basis.change == null ? "" : " (" + minus(quoteValue(basis.change, basis.currency)) + ")");
  const holdingScroll = useScrollableReading<HTMLSpanElement>(t("持仓金额", "Holding value"), holding);
  const amountScroll = useScrollableReading<HTMLSpanElement>(t("价格", "Price"), amount);
  const changeScroll = useScrollableReading<HTMLElement>(t("价格变动", "Price change"), change);
  const name = selected.name || ticker;
  const usPeer = selected.usFundPeers?.[0];
  return (
    <Panel className="mx-security-panel py-[18px] phone-viewport:border-transparent phone-viewport:bg-transparent phone-viewport:py-[var(--mx-space-panel)]">
      <div className="mx-security-header flex flex-wrap items-start justify-between gap-6 tablet-viewport:gap-5 phone-viewport:block phone-viewport:gap-[var(--mx-space-items)] [&_:is(.mx-security-amount,.mx-security-change,.mx-tag)[tabindex='0']:focus-visible]:outline-offset-2">
        <div className="flex min-w-0 items-center gap-4 tablet-viewport:gap-3">
          <Avatar
            key={ticker + (selected.fundIsin ?? "")}
            aria-hidden="true"
            className={companyLogoClass + " size-12 shrink-0 rounded-[var(--radius-tooltip)] after:hidden"}
          >
            <AvatarImage src={companyLogoSrc(ticker, selected.fundIsin)} alt="" className="rounded-none object-contain" />
            <AvatarFallback className="rounded-[inherit] font-semibold">{ticker.slice(0, 2)}</AvatarFallback>
          </Avatar>
          <div className="min-w-0">
            <h2 className="text-[24px] leading-[1.35] font-semibold tracking-[-.65px] phone-viewport:text-[length:var(--mx-text-figure)] phone-viewport:leading-[1.25]">
              <SecuritySwitcher name={name} open={listOpen} onClick={onSwitch} />
            </h2>
            <div className="mx-security-meta mt-2 flex flex-wrap items-center gap-[7px] text-[12px] text-muted-foreground phone-viewport:text-(length:--mx-text-label) phone-viewport:font-medium phone-viewport:leading-[1.5] phone-viewport:mt-[var(--mx-space-tight)] phone-viewport:gap-x-[var(--mx-space-group)] phone-viewport:gap-y-[var(--mx-space-tight)] [&>[data-slot=badge]]:max-w-full [&>[data-slot=badge]]:overflow-x-auto [&>span:not([data-slot=badge])]:wrap-anywhere">
              {selected.name && <strong>{ticker}</strong>}
              <span>
                {quote?.context?.quote.exchange ||
                  (
                    {
                      NMS: "NASDAQ",
                      NGM: "NASDAQ",
                      NCM: "NASDAQ",
                      NYQ: "NYSE",
                      LSE: "London Stock Exchange",
                    } as Record<string, string>
                  )[selected.exchange] ||
                  selected.exchange}
              </span>
              {usPeer && (
                <Link className={textLinkClass} href={`/research?ticker=${encodeURIComponent(usPeer.fund.ticker)}`}>
                  {t("美国同类", "US peer")} · {usPeer.fund.ticker}
                </Link>
              )}
              {holding && <Badge {...holdingScroll}>{holding}</Badge>}
            </div>
          </div>
        </div>
        <div className="mx-security-price min-w-[12ch] max-w-full text-right phone:min-w-[220px] tablet-viewport:text-left phone-viewport:mt-[var(--mx-space-group)] phone-viewport:flex phone-viewport:flex-wrap phone-viewport:items-baseline phone-viewport:gap-x-[var(--mx-space-group)] phone-viewport:gap-y-0.5 [&_small]:mt-1.5 [&_small:not(.mx-security-change)]:block [&_small:not(.mx-security-change)]:text-[12px] phone-viewport:[&_small:not(.mx-security-change)]:text-(length:--mx-text-label) phone-viewport:[&_small]:mt-0 phone-viewport:[&_small]:font-medium phone-viewport:[&_small]:leading-[1.5] phone-viewport:[&_small:last-child]:basis-full">
          {basis.price == null && quotePending ? (
            <Skeleton as="span" className="mx-quote-reserved block w-[9ch] h-[26px] mt-1 mb-mx-xs ml-auto rounded-(--radius-tooltip) bg-(--mx-placeholder)" />
          ) : basis.price == null ? (
            <small>{t("暂无价格", "Price unavailable")}</small>
          ) : <strong className="inline min-w-0 max-w-full text-[28px] leading-[1.3] font-[550] tracking-[-1.2px] tabular-nums phone-viewport:text-[length:var(--mx-text-page)] phone-viewport:leading-[1.25] phone-viewport:font-semibold phone-viewport:tracking-[-.025em]">
            <span className={securityAmountClass} {...amountScroll}>{amount}</span>
          </strong>}
          {change !== undefined && (
            <small className={"mx-security-change ml-mx-sm inline text-[14px] font-semibold phone-viewport:text-(length:--mx-text-label) phone-viewport:font-medium phone-viewport:min-w-0 phone-viewport:max-w-[calc(100%-10px)] phone-viewport:overflow-x-auto phone-viewport:whitespace-nowrap mx-" + tone(basis.changePct)} {...changeScroll}>{change}</small>
          )}
          <div className="mx-quote-as-of min-h-[18px]">
            {basis.time && <PriceTimeLabel time={basis.time} />}
            {failure && <UpdateFailure {...failure} />}
          </div>
        </div>
      </div>
    </Panel>
  );
}

/** Update and manage the selected stock or fund; they close the research tool row. */
export function SecurityActions({
  held,
  categoriesAvailable,
  watchlisted,
  busy,
  pending,
  onRefresh,
  onAdd,
  addDisabled,
  onManage,
  onRemove,
}: {
  held: boolean;
  categoriesAvailable: boolean;
  watchlisted: boolean;
  busy: boolean;
  pending: boolean;
  onRefresh: () => void;
  onAdd?: () => void;
  addDisabled?: boolean;
  onManage: () => void;
  onRemove: () => void;
}) {
  const t = useCopy();
  return (
    <div className={researchActionsClass}>
      {/* Phones show the icon alone; the name stays 更新研究 in every state. */}
      {onAdd ? <Button loading={busy} loadingLabel={t("加入中…", "Adding…")} disabled={addDisabled} onClick={onAdd}>{t("加入研究清单", "Add to research list")}</Button> : <Button
        className="mx-research-refresh phone-viewport:w-[var(--mx-action-size)] phone-viewport:min-w-[var(--mx-action-size)] phone-viewport:px-0"
        aria-label={t("更新研究", "Update research")}
        variant="secondary"
        loading={busy}
        loadingLabel={<span className="mx-research-refresh-label phone-viewport:hidden">{t("更新中…", "Updating…")}</span>}
        onClick={() => onRefresh()}
      >
        <RotateCw size={16} aria-hidden="true" />
        <span className="mx-research-refresh-label phone-viewport:hidden">{t("更新研究", "Update research")}</span>
      </Button>}
      {watchlisted && <DropdownMenu modal={false}>
        <DropdownMenuTrigger render={<Button variant="ghost" size="icon" aria-label={t("更多操作", "More actions")}>
            <Ellipsis size={20} aria-hidden="true" />
          </Button>} />
        <DropdownMenuContent align="end">
          <DropdownMenuItem disabled={!categoriesAvailable} onClick={() => onManage()}>
            {categoriesAvailable
              ? t("调整研究分类", "Change research category")
              : t("尚未设置研究分类", "No research categories configured")}
          </DropdownMenuItem>
          {/* Holdings always stay in the list; the item says why it is unavailable. */}
          <DropdownMenuItem
            disabled={held || pending}
            onClick={onRemove}
          >
            <Trash size={16} aria-hidden="true" />
            {t("从研究清单移除", "Remove from research list")}
            {held && <span className="mx-menu-note ml-auto text-[12px] text-muted-foreground">{t("持仓中", "Held")}</span>}
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>}
    </div>
  );
}
