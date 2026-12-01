"use client";

import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import type { ECharts } from "echarts";
import { useLocalStorage } from "@/lib/hooks";
import { List, Pin } from "lucide-react";
import { useCallback, useEffect, useId, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { Tip, useCopy } from "./foundation";
import { Plot } from "./plot";
import { useRouteState } from "./route-state";
import { flushSync } from "react-dom";

export const valuationSections = [
  ["history", "历史估值", "Historical valuation"],
  ["scenario", "情景模型", "Scenario model"],
  ["sensitivity", "敏感性", "Sensitivity"],
  ["worksheet", "计算底稿", "Worksheet"],
] as const;

export const analystSections = [
  ["ratings", "评级与目标价", "Ratings & targets"],
  ["forecast", "业绩预期", "Earnings estimates"],
  ["events", "财报事件", "Earnings events"],
  ["actions", "机构行动", "Institutional actions"],
] as const;

// Ids keep the former sub-tab values, so existing links open the same content.
export const technicalSections = [
  ["price", "走势", "Price"],
  ["data", "技术诊断", "Technical diagnosis"],
  ["seasonality", "季节性", "Seasonality"],
] as const;

export const financialSections = [
  ["performance", "经营分析", "Operating analysis"],
  ["income", "利润表", "Income"],
  ["balance", "资产负债表", "Balance sheet"],
  ["cash", "现金流量表", "Cash flow"],
  ["business", "业务分部", "Segments"],
  ["ownership", "股权与分红", "Ownership & dividends"],
  ["full", "完整报表", "All reported rows"],
] as const;

type Section = readonly [id: string, zh: string, en: string];

const readingLayoutClass = cn(
  "mx-reading-layout grid [--mx-section-control:max(var(--mx-action-size),2.5rem)] pointer-coarse:[--mx-section-control:max(var(--mx-action-size),2.75rem)] grid-cols-[minmax(0,1fr)_var(--mx-section-control)] [align-items:start] gap-[max(0rem,calc(48px-var(--mx-section-control)))]",
  "data-[index=pin]:grid-cols-[minmax(0,1fr)_142px] data-[index=pin]:gap-mx-lg",
  "research-reading-narrow:grid-cols-1 research-reading-narrow:gap-[12px] research-reading-narrow:data-[index=pin]:grid-cols-1 research-reading-narrow:data-[index=pin]:gap-[12px]",
  "[&:has(.mx-tech-chart-short)]:gap-y-0",
);
const readingSectionsClass = cn(
  "mx-reading-sections grid min-w-0 grid-cols-1 gap-[20px] [grid-area:1/1] research-reading-narrow:[grid-area:2/1]",
  "[:where(&>[id])]:grid [:where(&>[id])]:grid-cols-1 [:where(&>[id])]:gap-mx-md [:where(&>[id])]:scroll-mt-[12px]",
  "research-reading-narrow:[:where(&>[id])]:scroll-mt-[56px] research-reading-narrow:[:where(&_[data-sticky-header])]:[--tm-table-rail-height:45px]",
  "[:where(&>section>h2)]:m-0 [:where(&>section>h2)]:text-[18px]",
  "[:where(&_:is(.mx-panel,details,.mx-model-output,.mx-plot,.mx-table-wrap))]:min-w-0",
  "phone-viewport:[@media_screen]:[:where(&_.mx-table)]:w-max phone-viewport:[@media_screen]:[:where(&_.mx-table)]:min-w-full",
  "phone-viewport:[@media_screen]:[:where(&_:is(.mx-table-wrap,.mx-table-scroll))]:max-w-full phone-viewport:[@media_screen]:[:where(&_:is(.mx-table-wrap,.mx-table-scroll))]:overflow-x-auto",
);
const sectionRailClass = cn(
  "mx-section-rail sticky top-[calc(var(--shell-sticky-height)+12px)] z-4 col-start-2 row-start-1 grid min-w-0 gap-[8px]",
  "research-reading-narrow:[grid-area:1/1] research-reading-narrow:top-[var(--shell-sticky-height)] research-reading-narrow:block research-reading-narrow:border-b research-reading-narrow:border-b-border research-reading-narrow:bg-background",
);
const floatingSectionPanelClass = cn(
  "research-reading-wide:absolute research-reading-wide:-top-[5px] research-reading-wide:-right-[5px] research-reading-wide:w-[184px]",
  "research-reading-wide:rounded-[var(--radius-popover)] research-reading-wide:border research-reading-wide:border-panel-edge research-reading-wide:bg-popover research-reading-wide:px-[4px] research-reading-wide:pt-[4px] research-reading-wide:pb-[8px] research-reading-wide:[box-shadow:var(--shadow-popover)]",
);
const sectionLinkClass = cn(
  "flex min-h-[var(--mx-action-size)] items-center rounded-[var(--radius-control)] border-s-2 border-s-transparent px-mx-sm py-[7px] text-[13px] leading-[1.4] text-muted-foreground no-underline",
  "aria-[current]:border-link aria-[current]:font-semibold aria-[current]:text-foreground [&:hover]:bg-[var(--ghost-hover)] [&:hover]:text-foreground",
  "focus-visible:outline-2 focus-visible:outline-solid focus-visible:outline-offset-2 focus-visible:outline-ring forced-colors:focus-visible:outline-[Highlight]",
  "research-reading-narrow:whitespace-nowrap research-reading-narrow:rounded-none research-reading-narrow:border-s-0 research-reading-narrow:border-s-current research-reading-narrow:border-b-2 research-reading-narrow:border-b-transparent research-reading-narrow:aria-[current]:border-b-link research-reading-narrow:px-[4px] research-reading-narrow:py-[12px]",
);

export function ResearchReading({ sections, parameter, children, before, initial }: {
  sections: readonly Section[];
  parameter: "analystView" | "valuationView" | "technicalView" | "financialMode";
  children: ReactNode;
  before?: ReactNode;
  /** The section a legacy route opens when it names none. */
  initial?: string;
}) {
  const t = useCopy();
  const { params, update } = useRouteState("push");
  const legacySection = parameter === "valuationView"
    ? params.has("estimateRef") && "scenario"
    : parameter === "analystView"
      ? (params.has("forecastPeriod") || params.has("estimateFrequency")) && "forecast"
      : initial;
  const requested = params.get(parameter) ?? legacySection;
  const ids = sections.map(([id]) => id).join(",");
  const [active, setActive] = useState(sections[0][0]);
  const nav = useRef<HTMLElement>(null);
  const content = useRef<HTMLDivElement>(null);

  const ticker = params.get("ticker");
  const pending = useRef<string | null>(null);
  const pinned = useRef<string | null>(null);
  const focusedHeading = useRef<HTMLElement | null>(null);
  // Wide layouts give the reading the full width: the index is hidden or floats over the page
  // unless the reader pins it to its own column.
  const [indexOpen, setIndexOpen] = useLocalStorage({ key: "mx-research-index-open", defaultValue: false });
  const [indexPinned, setIndexPinned] = useLocalStorage({ key: "mx-research-index-pinned", defaultValue: false });
  const indexMode = !indexOpen ? "closed" : indexPinned ? "pin" : "float";
  const indexId = useId();
  const settledScrollY = useRef(0);
  const visitSection = useCallback((id: string) => {
    const section = document.getElementById("research-" + id);
    const heading = section?.querySelector<HTMLElement>("h2");
    if (!section || !heading) return false;
    focusedHeading.current = heading;
    heading.tabIndex = -1;
    heading.focus({ preventScroll: true });
    section.scrollIntoView({ block: "start", behavior: "instant" });
    settledScrollY.current = window.scrollY;
    pinned.current = id;
    setActive(id);
    return true;
  }, []);

  // A route can arrive before its section (for example the model worksheet).
  // A later preview may change the available sections without requesting another jump.
  useEffect(() => {
    // Tabs and filters keep their focus. Opening the same URL as a bookmark
    // has no local history state and focuses the requested section.
    pending.current = window.history.state?.focusResearchSection === false ? null : requested || null;
    pinned.current = null;
    focusedHeading.current = null;
  }, [parameter, requested, ticker]);

  useEffect(() => {
    const sectionIds = ids.split(",");
    let frame = 0;
    let inputScrollY: number | null = null;
    settledScrollY.current = window.scrollY;
    const measure = () => {
      frame = 0;
      if (pending.current && sectionIds.includes(pending.current) && visitSection(pending.current)) {
        pending.current = null;
      }
      if (pinned.current) {
        settledScrollY.current = window.scrollY;
        // The first heading may be replaced or move behind the loaded results.
        // Follow it only if the reader still has focus on the original heading.
        const previous = focusedHeading.current;
        if (previous && (document.activeElement === previous ||
          (!previous.isConnected && document.activeElement === document.body))) {
          const heading = document.getElementById("research-" + pinned.current)?.querySelector<HTMLElement>("h2");
          if (heading && heading !== previous) {
            focusedHeading.current = heading;
            heading.tabIndex = -1;
            heading.focus({ preventScroll: true });
          }
        }
        return;
      }
      const present = sectionIds.map((id) => document.getElementById("research-" + id)).filter((target) => target !== null);
      if (!present.length) return;
      const shellPadding = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
      const threshold = shellPadding + parseFloat(getComputedStyle(present[0]).scrollMarginTop) + Math.min(window.innerHeight * 0.1, 80);
      const reached = present.filter((target) => target.getBoundingClientRect().top <= threshold);
      const atEnd = window.scrollY > 0 && window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 1;
      const current = (atEnd ? present.at(-1) : reached.at(-1)) ?? present[0];
      settledScrollY.current = window.scrollY;
      setActive(current.id.slice("research-".length));
    };
    const schedule = () => { if (!frame) frame = requestAnimationFrame(measure); };
    // Scroll anchoring and a shorter document can change scrollY without reader input.
    const resumeTracking = () => {
      pinned.current = null;
      pending.current = null;
      focusedHeading.current = null;
      schedule();
    };
    const noteInput = (direction: number, fromCompositor = false) => {
      const y = window.scrollY;
      // Compositor-threaded wheel or touch scrolling can update scrollY before the passive listener runs.
      if (
        fromCompositor &&
        pinned.current &&
        y !== settledScrollY.current &&
        (direction === 0 || Math.sign(y - settledScrollY.current) === Math.sign(direction))
      ) {
        settledScrollY.current = y;
        inputScrollY = null;
        resumeTracking();
        return;
      }
      const max = document.documentElement.scrollHeight - window.innerHeight;
      // A gesture against the page boundary cannot cause a later layout scroll.
      inputScrollY = (direction < 0 && y <= 0) || (direction > 0 && y >= max - 1) ? null : y;
    };
    const keyIntent = (event: KeyboardEvent) => {
      if (event.defaultPrevented || (event.target instanceof Element && event.target.closest("input, textarea, select, [contenteditable=true]"))) return;
      if (["ArrowUp", "Home", "PageUp"].includes(event.key)) noteInput(-1);
      else if (["ArrowDown", "End", "PageDown"].includes(event.key)) noteInput(1);
      else if (event.key === " ") noteInput(event.shiftKey ? -1 : 1);
    };
    const wheelIntent = (event: WheelEvent) => { if (event.deltaY && !event.ctrlKey) noteInput(event.deltaY, true); };
    let touchY = 0;
    const touchStart = (event: TouchEvent) => { touchY = event.touches[0].clientY; };
    const touchIntent = (event: TouchEvent) => {
      const y = event.touches[0].clientY;
      if (y !== touchY) noteInput(touchY - y, true);
      touchY = y;
    };
    const scrollbarIntent = (event: PointerEvent) => {
      if (event.target === document.documentElement) noteInput(0);
    };
    const onScroll = () => {
      settledScrollY.current = window.scrollY;
      if (inputScrollY != null && inputScrollY !== window.scrollY) {
        inputScrollY = null;
        resumeTracking();
      }
      schedule();
    };
    const focusChanged = (event: FocusEvent) => {
      const target = event.target;
      if (!(target instanceof HTMLElement) || target === focusedHeading.current) return;
      focusedHeading.current = null;
      const section = target.closest('[id^="research-"]');
      if (section && pinned.current && section.id !== "research-" + pinned.current) resumeTracking();
    };
    schedule();
    const listeners = new AbortController();
    const passive = { signal: listeners.signal, passive: true };
    window.addEventListener("wheel", wheelIntent, passive);
    window.addEventListener("touchstart", touchStart, passive);
    window.addEventListener("touchmove", touchIntent, passive);
    window.addEventListener("keydown", keyIntent, passive);
    window.addEventListener("focusin", focusChanged, passive);
    window.addEventListener("pointerdown", scrollbarIntent, passive);
    window.addEventListener("scroll", onScroll, passive);
    const observer = new ResizeObserver(schedule);
    if (content.current) observer.observe(content.current);
    if (nav.current) observer.observe(nav.current);
    return () => {
      listeners.abort();
      cancelAnimationFrame(frame);
      observer.disconnect();
    };
  }, [ids, parameter, requested, ticker, visitSection]);

  useEffect(() => {
    const bar = nav.current;
    const item = bar?.querySelector<HTMLElement>('[aria-current="location"]');
    if (!bar || !item || bar.scrollWidth <= bar.clientWidth) return;
    const bounds = bar.getBoundingClientRect(), link = item.getBoundingClientRect();
    if (link.left < bounds.left) bar.scrollLeft += link.left - bounds.left;
    else if (link.right > bounds.right) bar.scrollLeft += link.right - bounds.right;
  }, [active]);

  return <div className="mx-reading-container @container/research-reading min-w-0">
    <div className={readingLayoutClass} data-index={indexMode}>
      <div className={sectionRailClass}>
        <div className={cn("mx-section-panel grid min-w-0 gap-mx-xs", indexMode === "float" && floatingSectionPanelClass)}>
          <div className="mx-section-tools flex justify-end gap-[2px] research-reading-narrow:hidden">
            {indexOpen && (
              <Tip describes={false} label={indexPinned ? t("取消固定", "Unpin") : t("固定", "Pin")}>
                <Button variant="ghost" size="icon" className="mx-section-pin" aria-pressed={indexPinned}
                  aria-label={t("固定本页分节", "Pin sections")}
                  onClick={() => setIndexPinned((pinned) => !pinned)}>
                  <Pin size={16} fill={indexPinned ? "currentColor" : "none"} aria-hidden="true" />
                </Button>
              </Tip>
            )}
            <Tip describes={false} label={indexOpen ? t("收起分节", "Hide sections") : t("展开分节", "Show sections")}>
              <Button variant="ghost" size="icon" className="mx-section-toggle" aria-expanded={indexOpen} aria-controls={indexId}
                aria-label={t("本页分节", "Sections on this page")}
                onClick={() => setIndexOpen((open) => !open)}>
                <List size={16} aria-hidden="true" />
              </Button>
            </Tip>
          </div>
          <nav id={indexId} ref={nav} className={cn("mx-section-index gap-[4px] research-reading-narrow:flex research-reading-narrow:gap-[8px] research-reading-narrow:overflow-x-auto", indexMode === "closed" ? "hidden" : "grid")} aria-label={t("本页分节", "On this page")}>
            {sections.map(([id, zh, en]) => {
              const next = new URLSearchParams(params.toString());
              next.set(parameter, id);
              return <a key={id}
                className={sectionLinkClass}
                href={"?" + next.toString()} aria-current={id === active ? "location" : undefined}
                onClick={(event) => {
                  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                  event.preventDefault();
                  if (requested === id) visitSection(id);
                  else update({ [parameter]: id });
                }}>{t(zh, en)}</a>;
            })}
          </nav>
        </div>
      </div>
      <div ref={content} className={cn(
        readingSectionsClass,
        parameter === "valuationView" && "[&:where(:has(>#research-scenario))_.mx-panel]:rounded-(--radius-panel)",
      )}>{before}{children}</div>
    </div>
  </div>;
}

/** Reserve the plot's space until the reader approaches it, including inside disclosures. */
export function DeferredPlot({ initiallyEager = false, includeInPrint = false, printing = false, ...props }: ComponentProps<typeof Plot> & {
  initiallyEager?: boolean;
  includeInPrint?: boolean;
  /** The parent can first mount this plot during beforeprint. */
  printing?: boolean;
}) {
  const box = useRef<HTMLDivElement>(null);
  const printController = useRef<ECharts>(null);
  const controller = props.controller ?? printController;
  const [visible, setVisible] = useState(initiallyEager);
  useEffect(() => {
    if (visible) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) setVisible(true);
    }, { rootMargin: "100px 0px" });
    if (box.current) observer.observe(box.current);
    return () => observer.disconnect();
  }, [visible]);
  useEffect(() => {
    const container = box.current;
    if (!includeInPrint || !container) return;
    const resize = () => controller.current?.resize({ animation: { duration: 0 } });
    const beforePrint = () => {
      // Print layout can begin after this event. Render at the paper width before it draws the canvas.
      container.setAttribute("data-print-sizing", "");
      flushSync(() => setVisible(true));
      resize();
    };
    const afterPrint = () => {
      container.removeAttribute("data-print-sizing");
      resize();
    };
    window.addEventListener("beforeprint", beforePrint);
    window.addEventListener("afterprint", afterPrint);
    return () => {
      window.removeEventListener("beforeprint", beforePrint);
      window.removeEventListener("afterprint", afterPrint);
    };
  }, [controller, includeInPrint]);
  return (
    <div ref={box} data-print-chart={includeInPrint || undefined}
      data-print-sizing={includeInPrint && printing || undefined}
      className={includeInPrint ? "data-print-sizing:[max-inline-size:160mm] print:[&_.mx-plot]:break-inside-avoid print:[&_:is([data-tm-chart-ready]>div,canvas)]:[max-inline-size:100%] print:[&_canvas]:[block-size:auto]!" : undefined} style={{ minHeight: props.height ?? 300 }}>
      {(visible || printing) && <Plot {...props} controller={includeInPrint ? controller : props.controller} />}
    </div>
  );
}

/** True once the section approaches the viewport, or at once when a link asks for it. */
export function useApproached(requested: boolean) {
  const box = useRef<HTMLDivElement>(null);
  const [seen, setSeen] = useState(false);
  const near = seen || requested;
  useEffect(() => {
    if (near) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) {
        setSeen(true);
        observer.disconnect();
      }
    }, { rootMargin: "600px 0px" });
    if (box.current) observer.observe(box.current);
    return () => observer.disconnect();
  }, [near]);
  return [box, near] as const;
}
