"use client";

import { freshnessClass, instrumentClass, instrumentNameClass, monogramClass, numberClass, statusDotClass } from "@/ui/workspace-primitives";
import { companyLogoClass, loadingShapeClass } from "./read-styles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { hasOpenDialog, hasWorkspaceDrawer, OverlayPopupContainer, preloadWorkspaceDrawer, readingDrawerLayoutClass, requestWorkspaceDrawer, WorkspaceDialog, WorkspaceDrawer } from "./overlay";
import { MEDIA_QUERIES } from "@/lib/breakpoints";
import { useBreakpoint } from "@/lib/hooks";
import {
  CircleAlert,
  CircleCheck,
  CircleQuestionMark,
  Info,
  RotateCw,
} from "lucide-react";
import Link from "./link";
import { cloneElement, createContext, useCallback, useContext, useEffect, useEffectEvent, useId, useLayoutEffect, useRef, useState, type ReactElement, type ReactNode, type RefObject } from "react";
import { cn } from "@/lib/utils";
import { choiceItemClass, choiceTrackClass, segmentMarkerClass, selectionIndicatorClass } from "./choice-styles";
import { useLocale } from "@/components/locale-provider";
import { Alert } from "@/components/ui/alert";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Card } from "@/components/ui/card";
import { Button, CloseButton, buttonVariants } from "@/components/ui/button";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { Tabs as TabsRoot, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Empty as EmptyRoot, EmptyDescription, EmptyTitle } from "@/components/ui/empty";
import { Skeleton } from "@/components/ui/skeleton";
import { CenteredCopy } from "@/ui/centered-copy";
import { formatDate, formatDateTime } from "@/ui/formatters";
import { isReadTimeout, type ChangeTone } from "./data";
import { indicatorStart, sameIndicatorTarget, type IndicatorTarget } from "./selection-indicator";
import { isImeComposing, useAltDigitModifier } from "./shortcut-platform";
import { LocalWorkspaceContext } from "./loading-context";
import { scheduleLoadingStatus, updateFailureLabel } from "./loading-state";
import { DataBasis } from "./reading-card";

export function useCopy() {
  const { locale } = useLocale();
  // Stable for a locale, so memoised chart options do not rebuild on every render.
  return useCallback((zh: string, en: string) => (locale === "zh" ? zh : en), [locale]);
}
// Continue from the indicator's rendered position when the selection changes mid-flight.
function useSelectionIndicator(
  host: RefObject<HTMLDivElement | null>,
  selector: string,
  selection: string,
  relayoutKey = "",
) {
  const targetRef = useRef<IndicatorTarget | null>(null);
  const selectionRef = useRef<string | null>(null);
  useLayoutEffect(() => {
    const list = host.current;
    const indicator = list?.querySelector<HTMLElement>(":scope > .mx-indicator");
    if (!list || !indicator) return;
    const active = list.querySelector<HTMLElement>(selector);
    const place = (animate: boolean) => {
      const visible = Boolean(active?.getClientRects().length);
      if (!active || !visible) {
        if (list.hasAttribute("data-indicated")) list.removeAttribute("data-indicated");
        targetRef.current = null;
        indicator.getAnimations().forEach((animation) => animation.cancel());
        return;
      }
      const box = list.getBoundingClientRect();
      const rect = active.getBoundingClientRect();
      // Use unscaled layout offsets during a parent entrance transform.
      const exact = Math.abs(box.width - list.offsetWidth) < 1;
      const next: IndicatorTarget = {
        x: exact ? rect.left - box.left - list.clientLeft + list.scrollLeft : active.offsetLeft,
        y: exact ? rect.top - box.top - list.clientTop + list.scrollTop : active.offsetTop,
        width: exact ? rect.width : active.offsetWidth,
        height: exact ? rect.height : active.offsetHeight,
      };
      if (sameIndicatorTarget(targetRef.current, next)) {
        if (!list.hasAttribute("data-indicated")) list.setAttribute("data-indicated", "");
        return;
      }
      const from = indicator.getBoundingClientRect();
      if (!list.hasAttribute("data-indicated")) list.setAttribute("data-indicated", "");
      indicator.getAnimations().forEach((animation) => animation.cancel());
      const transform = "translate(" + next.x + "px, " + next.y + "px)";
      indicator.style.width = next.width + "px";
      indicator.style.height = next.height + "px";
      indicator.style.transform = transform;
      targetRef.current = next;
      if (!animate || window.matchMedia(MEDIA_QUERIES.reducedMotion).matches) return;
      const start = indicatorStart(from, indicator.getBoundingClientRect(), { x: next.x, y: next.y });
      if (start) indicator.animate(
        [{ transform: start }, { transform }],
        { duration: 180, easing: "cubic-bezier(0.16, 1, 0.3, 1)" },
      );
    };
    const selectionChanged = selectionRef.current !== selection;
    selectionRef.current = selection;
    // Label-only changes wait for ResizeObserver so background transitions avoid forced styles.
    if (selectionChanged || typeof ResizeObserver !== "function") {
      place(selectionChanged && targetRef.current !== null);
    }
    const observer = new ResizeObserver(() => place(false));
    observer.observe(list);
    if (active) observer.observe(active);
    return () => observer.disconnect();
  }, [host, selector, selection, relayoutKey]);
}
/**
 * Touch layouts tile segments in equal cells as wide as the longest label
 * (11-touch-bento.css); a row that cannot hold them all wraps into equal rows.
 */
function useSegmentCells(host: RefObject<HTMLDivElement | null>, labels: string) {
  useLayoutEffect(() => {
    const list = host.current;
    if (!list) return;
    const spans = [...list.querySelectorAll<HTMLElement>(":scope > button > .mx-segment-label")];
    const firstButton = spans[0]?.parentElement;
    if (!firstButton) return;
    const measure = () => {
      const widest = Math.max(...spans.map((span) => span.scrollWidth));
      const listWidth = list.clientWidth;
      const track = getComputedStyle(list);
      const button = getComputedStyle(firstButton);
      const padding = parseFloat(track.paddingLeft) + parseFloat(track.paddingRight)
        + parseFloat(button.paddingLeft) + parseFloat(button.paddingRight);
      list.style.setProperty("--mx-segment-label", widest + "px");
      list.toggleAttribute("data-overlong-label", widest > listWidth - padding + 1);
    };
    if (typeof ResizeObserver !== "function") measure();
    // Fonts and window changes can affect the label or the space it may use.
    const observer = new ResizeObserver(measure);
    observer.observe(list);
    spans.forEach((span) => observer.observe(span));
    return () => observer.disconnect();
  }, [host, labels]);
}
/** Counts changes to a text value after the first render, so only real updates animate. */
function useChangeCount(value: string | null) {
  const [seen, setSeen] = useState({ value, count: 0 });
  if (seen.value !== value) {
    const next = { value, count: value == null ? seen.count : seen.count + 1 };
    setSeen(next);
    return next.count;
  }
  return seen.count;
}
// Open overlays, most recent last. One capture listener closes only the topmost
// layer, wherever focus is: on its trigger before focus has moved in, inside it,
// or on the page after a pointer opened it.
const escapeLayers: Array<{ dismiss(): void; scope: RefObject<Element | null> }> = [];
let escapeListening = false;
function closeTopLayer(event: KeyboardEvent) {
  if (event.key !== "Escape" || isImeComposing(event) || event.defaultPrevented) return;
  if ((event.target as Element | null)?.closest?.('.mx-reading-source[aria-expanded="true"]')) return;
  const focusLayer = (event.target as Element | null)?.closest?.('[role="menu"], [role="dialog"], [role="alertdialog"]');
  const layer = escapeLayers.findLast(({ scope }) => !focusLayer || focusLayer.contains(scope.current));
  if (!layer) return;
  event.preventDefault();
  event.stopPropagation();
  layer.dismiss();
}
/** While opened, Escape closes this overlay first. dismiss returns focus to the overlay's trigger. */
export function useEscapeLayer(opened: boolean, scope: RefObject<Element | null>, dismiss: () => void) {
  const onDismiss = useEffectEvent(dismiss);
  useEffect(() => {
    if (!opened) return;
    const layer = { dismiss: () => onDismiss(), scope };
    escapeLayers.push(layer);
    if (!escapeListening) {
      document.addEventListener("keydown", closeTopLayer, true);
      escapeListening = true;
    }
    return () => {
      const index = escapeLayers.lastIndexOf(layer);
      if (index >= 0) escapeLayers.splice(index, 1);
    };
  }, [opened, scope]);
}

/** Supplemental text shares one delay and one collision-aware portal. */
export function Tip({
  children, label, describes = true, decorative = false, disabled, position = "top", offset = 8, portalContainer,
}: {
  children: ReactElement<Record<string, unknown>>;
  label: ReactNode;
  describes?: boolean;
  decorative?: boolean;
  disabled?: boolean;
  position?: "top" | "right" | "bottom-end";
  offset?: number;
  portalContainer?: RefObject<HTMLDivElement | null>;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const shown = open && !disabled;
  const description = [children.props["aria-describedby"], describes && shown ? id : undefined].filter(Boolean).join(" ");
  return <Tooltip disabled={disabled} onOpenChange={setOpen}>
    <TooltipTrigger render={cloneElement(children, { "aria-describedby": description || undefined })} />
    <TooltipContent id={id} container={portalContainer} side={position === "bottom-end" ? "bottom" : position}
      align={position === "bottom-end" ? "end" : "center"} sideOffset={offset} aria-hidden={decorative || undefined}>
      {label}
    </TooltipContent>
  </Tooltip>;
}

export const helpBodyClass = [
  "mx-help-body min-h-0 max-h-[min(420px,60dvh)] overflow-y-auto wrap-anywhere",
  "text-[0.75rem] leading-[1.85] in-[.mx-help-sheet-body]:text-[13px] in-[.mx-help-sheet-body]:leading-[1.7]",
  "phone-viewport:in-[.mx-page]:text-(length:--mx-text-body) phone-viewport:in-[.mx-page]:font-normal phone-viewport:in-[.mx-page]:leading-[1.5]",
  "[&_p+p:not(.mx-help-basis)]:mt-mx-sm [&_.mx-help-basis]:mt-3",
].join(" ");

export function OverlayReading({ title, children }: { title: string; children: ReactNode }) {
  const target = useRef<HTMLDivElement>(null);
  const [overflow, setOverflow] = useState(false);
  useLayoutEffect(() => {
    const element = target.current;
    if (!element) return;
    const update = () => setOverflow(element.scrollHeight > element.clientHeight + 1);
    update();
    const observer = new ResizeObserver(update);
    observer.observe(element);
    if (element.firstElementChild) observer.observe(element.firstElementChild);
    return () => observer.disconnect();
  }, []);
  return <div className={cn(helpBodyClass, "[&[tabindex]:focus-visible]:[outline:2px_solid_var(--ring)] [&[tabindex]:focus-visible]:outline-offset-2")} ref={target} tabIndex={overflow ? 0 : undefined}
    role={overflow ? "region" : undefined} aria-label={overflow ? title : undefined}>
    <div>{children}</div>
  </div>;
}

const tagHelpTouch = [
  "mx-tag-help pointer-coarse:relative pointer-coarse:after:absolute pointer-coarse:after:-inset-[6px] pointer-coarse:after:content-['']",
  "phone-viewport:pointer-coarse:in-[.mx-page]:after:inset-[min(0px,calc(50%-22px))]",
].join(" ");
const infoTouch = [
  // The larger target stays out of the heading's intrinsic width.
  "mx-info w-[40px] min-h-[40px] -mx-[4px] -my-[9px] pointer-coarse:size-[44px] pointer-coarse:-my-[11px]",
].join(" ");

/** Phones read help in a bottom drawer; wider windows read it beside the trigger. */
export const helpPopoverClass = [
  "mx-help-popover flex flex-col overflow-hidden w-[320px] pt-3 px-4 pb-4",
  "[max-inline-size:min(calc(100vw-32px),var(--available-width,calc(100vw-24px)))]",
].join(" ");

export const helpHeadingClass = "mx-help-heading flex flex-none items-center justify-between gap-3 mb-mx-xs text-[13px] [&_strong]:min-w-0 [&_strong]:wrap-anywhere [&_strong]:font-semibold";

export function Help({
  label, children, tag, basis, anchor, triggerContent, triggerLabel,
}: {
  label: ReactNode;
  /** At most three short paragraphs. No live figures: they belong to the panel. */
  children: ReactNode;
  /** A caveat tag beside a figure; it opens the explanation in place of the "?" button. */
  tag?: ReactNode;
  /** Source, method, frequency and as-of: always the last section, under 数据口径 / Data basis. */
  basis?: ReactNode;
  anchor?: HTMLElement | null;
  triggerContent?: ReactNode;
  triggerLabel?: string;
}) {
  const t = useCopy();
  const [open, setOpen] = useState(false);
  const [drawerResult, setDrawerResult] = useState<"ready" | "failed">();
  const sheet = useBreakpoint("phone");
  const trigger = useRef<HTMLButtonElement>(null);
  const pending = useRef<(() => void) | null>(null);
  const close = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  const explanation = typeof label === "string"
    ? label + t("说明", " explained")
    : t("查看说明", "Read explanation");

  const cancelPending = useCallback(() => {
    pending.current?.();
    pending.current = null;
  }, []);
  useLayoutEffect(() => cancelPending, [cancelPending, sheet]);

  const recordDrawerResult = useCallback((loaded: boolean) => {
    setDrawerResult(loaded ? "ready" : "failed");
  }, []);

  function togglePhoneHelp() {
    if (open) {
      setOpen(false);
      return;
    }
    if (pending.current) {
      cancelPending();
      return;
    }
    if (hasWorkspaceDrawer()) {
      recordDrawerResult(true);
      setOpen(true);
      return;
    }
    pending.current = requestWorkspaceDrawer({
      opener: trigger.current,
      onReady: loaded => {
        pending.current = null;
        recordDrawerResult(loaded !== null);
        setOpen(true);
      },
      onCancel: () => { pending.current = null; },
    });
  }

  const button = (
    <button
      ref={trigger}
      type="button"
      className={triggerContent !== undefined ? [
        "tm-reading-trigger appearance-none inline-flex items-baseline gap-1 border-0 p-0 rounded-[2px] bg-transparent text-inherit [font:inherit]",
        "[&]:tabular-nums cursor-pointer [&:is(:hover,[aria-expanded=true])]:underline [&:is(:hover,[aria-expanded=true])]:decoration-dotted",
        "[&:is(:hover,[aria-expanded=true])]:underline-offset-2 focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2",
      ].join(" ") : tag ? cn(tagHelpTouch, "inline-flex border-0 p-0 rounded-(--radius-control) bg-transparent text-inherit focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]",
          "[&:is(:hover,[aria-expanded=true])_.mx-tag]:[outline:1px_solid_var(--border-strong)] [&:is(:hover,[aria-expanded=true])_.mx-tag]:-outline-offset-1")
        : cn(infoTouch, "p-0 border-0 bg-transparent text-[var(--mx-muted)] leading-0 inline-flex items-center justify-center shrink-0 rounded-[50%] [&:is(:hover,[aria-expanded=true])]:text-foreground [&:is(:hover,[aria-expanded=true])]:bg-accent focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]")}
      aria-label={triggerLabel ?? (tag ? undefined : explanation)}
      aria-haspopup="dialog"
      aria-expanded={open && (!sheet || drawerResult !== undefined)}
      onPointerDown={sheet ? preloadWorkspaceDrawer : undefined}
      onTouchStart={sheet ? preloadWorkspaceDrawer : undefined}
      onFocus={sheet ? preloadWorkspaceDrawer : undefined}
      onClick={sheet ? togglePhoneHelp : undefined}
    >
      {triggerContent ?? (tag ? <>{tag}<span className="sr-only"> {explanation}</span></> : <CircleQuestionMark size={16} aria-hidden="true" />)}
    </button>
  );
  const reading = <OverlayReading title={typeof label === "string" ? label : explanation}>
    {children}
    {basis && <DataBasis>{basis}</DataBasis>}
  </OverlayReading>;

  if (sheet) {
    const failed = drawerResult === "failed";
    const Surface = failed ? WorkspaceDialog : WorkspaceDrawer;
    return <>
      {button}
      {(open || drawerResult !== undefined) && <Surface open={open} onClose={() => setOpen(false)} title={label} finalFocus={trigger}
        {...(failed ? {} : { animateInitialOpen: true, drawerClassName: readingDrawerLayoutClass, onLoadSettled: recordDrawerResult })}
        closeLabel={t("关闭说明", "Close explanation")}
        className="mx-help-sheet"
        headerClassName="mx-help-sheet-header py-0 ps-4 pe-mx-xs" bodyClassName="mx-help-sheet-body flex flex-col overflow-hidden">
        {reading}
      </Surface>}
    </>;
  }
  return <Popover open={open} onOpenChange={next => {
    if (next) setDrawerResult(undefined);
    setOpen(next);
  }} modal="trap-focus">
    <PopoverTrigger render={button} />
    <PopoverContent className={helpPopoverClass} aria-labelledby={titleId}
      anchor={anchor} align="start" sideOffset={8} initialFocus={close} finalFocus={trigger}>
      <div className={helpHeadingClass}>
        <strong id={titleId}>{label}</strong>
        <CloseButton ref={close} aria-label={t("关闭说明", "Close explanation")} onClick={() => setOpen(false)} />
      </div>
      {reading}
    </PopoverContent>
  </Popover>;
}

const pageRhythm = [
  "mx-page gap-[22px]",
  "min-[1600px]:[&:not(.mx-global-page,.mx-desktop-surface_*)]:gap-[26px]",
  "phone-viewport:[&:not(.mx-global-page,.mx-desktop-surface_*)]:gap-(--mx-space-section)",
].join(" ");
const pageHeading = [
  "mx-page-heading flex items-end justify-between gap-[20px] pb-[8px]",
  "tablet-viewport:[&:not(:is(.mx-overview-page,.mx-research-page,.mx-desktop-surface)_*,.mx-page-tools)]:items-start",
  "phone-viewport:[&:not(:is(.mx-overview-page,.mx-health-page)_*)]:flex-col",
  "phone-viewport:gap-(--mx-space-heading) phone-viewport:pb-0 phone-viewport:mb-[calc(var(--mx-space-heading)-var(--mx-space-section))]",
  "phone-viewport:[&:is(.mx-health-page_*)]:flex-wrap phone-viewport:[&:is(.mx-health-page_*):not(.mx-desktop-surface_*)]:items-center",
].join(" ");
const pageTitleClass = "text-[1.75rem] tracking-[-0.02em] font-semibold leading-[1.29] wrap-anywhere";
const pageDescriptionClass = "mt-[10px] text-[0.75rem] leading-[1.8] text-(color:--mx-muted) phone-viewport:mt-(--mx-space-tight) phone-viewport:text-(length:--mx-text-body) phone-viewport:font-normal phone-viewport:leading-[1.5]";
const pageTools = " mx-page-tools justify-start [&:where(:not(.mx-desktop-surface_*))]:items-center phone-viewport:[&:is(.mx-research-page_*)]:items-start pb-0";

export function Page({
  eyebrow,
  title,
  titleHidden = false,
  headingRef,
  description,
  nav,
  actions,
  children,
  className = "",
}: {
  eyebrow?: string;
  title: ReactNode;
  /** Keep the heading for assistive technology when the layout names the page. */
  titleHidden?: boolean;
  headingRef?: RefObject<HTMLHeadingElement | null>;
  description?: ReactNode;
  /** A switch between the page's own scopes, beside its title. */
  nav?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  const heading = <h1 ref={headingRef} tabIndex={headingRef ? -1 : undefined} className={cn(pageTitleClass,
    titleHidden
      ? "sr-only phone-viewport:text-[29px]"
      : "phone-viewport:text-(length:--mx-text-page) phone-viewport:leading-[1.25]",
  )}>{title}</h1>;
  return (
    <div className={cn(pageRhythm, "flex flex-col", className)}>
      <ReadScope scope={typeof title === "string" ? title : undefined}>
        <header className={cn(pageHeading, titleHidden && pageTools)}>
          <div className={titleHidden ? "contents" : "phone-viewport:min-w-0"}>
            {eyebrow && <div className="mb-[9px] text-[0.75rem] font-[650] tracking-[2px] leading-[1.7] text-[var(--mx-brand)] phone-viewport:mb-[7px] phone-viewport:text-[12px] phone-viewport:font-semibold">{eyebrow}</div>}
            {nav ? <div className="mx-page-title flex flex-wrap items-center gap-x-[22px] gap-y-3">{heading}{nav}</div> : heading}
            {description && <p className={pageDescriptionClass}>{description}</p>}
          </div>
          {actions && <div className={cn(
            "mx-page-actions flex flex-wrap items-center justify-end gap-[10px] tablet-viewport:justify-start phone-viewport:gap-(--mx-space-group)",
            titleHidden && "justify-start gap-[8px]",
          )}>{actions}</div>}
        </header>
        {children}
      </ReadScope>
    </div>
  );
}
const PanelHeadingScope = createContext(false);

export const panelTitleClass = "mx-panel-title flex min-w-0 items-center gap-[3px]";

const panelHeadingClass = [
  "mx-panel-heading flex flex-wrap items-start justify-between gap-[16px] mb-[22px] [&>div]:min-w-0",
  "phone-viewport:flex-col phone-viewport:items-stretch phone-viewport:gap-[12px] phone-viewport:mb-[18px]",
  "phone-viewport:in-[.mx-page]:gap-(--mx-space-group) phone-viewport:in-[.mx-page]:mb-(--mx-space-heading)",
  "phone-viewport:pointer-coarse:in-[.mx-page]:gap-y-(--mx-space-heading)",
  "has-[>[data-chart-records-heading]]:relative has-[>[data-chart-records-heading]]:pe-[44px]",
].join(" ");

const panelHeadingTitleClass = [
  "text-[1rem] font-semibold leading-[1.5] wrap-anywhere phone-viewport:text-[14px]",
  "phone-viewport:in-[.mx-page]:text-(length:--mx-text-title) phone-viewport:in-[.mx-page]:leading-[1.45]",
].join(" ");

const panelHeadingDescriptionClass = [
  "mt-[5px] text-(color:--mx-muted) text-[0.75rem] leading-[1.7] phone-viewport:text-[12px]",
  "phone-viewport:in-[.mx-page]:mt-(--mx-space-tight) phone-viewport:in-[.mx-page]:text-(length:--mx-text-body)",
  "phone-viewport:in-[.mx-page]:font-normal phone-viewport:in-[.mx-page]:leading-[1.5]",
].join(" ");

export function Panel({
  title,
  description,
  help,
  helpLabel,
  helpBasis,
  helpAnchor,
  action,
  children,
  className = "",
  id,
  bare = false,
}: {
  title?: ReactNode;
  description?: ReactNode;
  help?: ReactNode;
  /** The help's name when the title is a control rather than plain text. */
  helpLabel?: string;
  /** The help's closing 数据口径 / Data basis section. */
  helpBasis?: ReactNode;
  helpAnchor?: HTMLElement | null;
  action?: ReactNode;
  children: ReactNode;
  className?: string;
  id?: string;
  /** A cell inside a Bento surface: same heading, no box of its own. */
  bare?: boolean;
}) {
  const parentHasTitle = useContext(PanelHeadingScope);
  return (
    <Card as="section" appearance={bare ? "plain" : "panel"} className={(bare ? "mx-bento-cell " : "") + className} id={id}>
      {(title || action) && (
        <div className={panelHeadingClass}>
          <div>
            {title && (
              <div className={panelTitleClass}>
                <h2 className={panelHeadingTitleClass}>{title}</h2>
                {help && <Help label={helpLabel ?? title} basis={helpBasis} anchor={helpAnchor}>{help}</Help>}
              </div>
            )}
            {description && <p className={panelHeadingDescriptionClass}>{description}</p>}
          </div>
          {action}
        </div>
      )}
      <PanelHeadingScope value={Boolean(title) || parentHasTitle}>
        <ReadScope scope={typeof title === "string" ? title : undefined}>{children}</ReadScope>
      </PanelHeadingScope>
    </Card>
  );
}
/** One surface whose sections are separated by hairlines instead of separate boxes. */
export function Bento({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <Card as="div" className={[
    "mx-bento grid grid-cols-2 gap-px overflow-hidden bg-border p-0 tablet-viewport:grid-cols-1",
    "[&>.mx-bento-cell]:min-w-0 [&>.mx-bento-cell]:bg-card [&>.mx-bento-cell]:p-[23px] [&>.mx-bento-wide]:col-span-full",
    "tablet-viewport:[&>.mx-bento-cell]:p-[18px] phone-viewport:[&>.mx-bento-cell]:p-(--mx-space-panel)",
    className,
  ].join(" ")}>{children}</Card>;
}
const metricLabelClass = [
  // Help and caveats move down when the label fills the row.
  "mx-metric-label flex flex-wrap items-center wrap-break-word gap-[5px] text-(color:--mx-muted) text-[0.75rem] leading-[1.65]",
  "phone-viewport:in-[.mx-page]:gap-(--mx-space-tight) phone-viewport:in-[.mx-page]:text-(length:--mx-text-label) phone-viewport:in-[.mx-page]:font-medium phone-viewport:in-[.mx-page]:leading-[1.5]",
  "phone-viewport:[.mx-review-lead>.mx-metric-lead_&]:wrap-anywhere",
  "phone-viewport:pointer-coarse:[.mx-page_&:has(.mx-tag-help)]:gap-y-[20px]",
].join(" ");

export const metricNoteClass = [
  "mx-metric-note mt-[6px] text-(color:--mx-muted) text-[0.75rem] leading-[1.7]",
  "phone-viewport:in-[.mx-page]:mt-(--mx-space-tight) phone-viewport:in-[.mx-page]:text-(length:--mx-text-label) phone-viewport:in-[.mx-page]:font-medium phone-viewport:in-[.mx-page]:leading-[1.5]",
].join(" ");

export function Metric({
  label,
  value,
  note,
  tone,
  large = false,
  help,
  helpLabel,
  helpBasis,
}: {
  label: ReactNode;
  value: ReactNode;
  note?: ReactNode;
  tone?: ChangeTone;
  large?: boolean;
  help?: ReactNode;
  /** Names the help when the label carries more than text, such as an estimate tag. */
  helpLabel?: string;
  /** The help's closing 数据口径 / Data basis section. */
  helpBasis?: ReactNode;
}) {
  const changes = useChangeCount(typeof value === "string" || typeof value === "number" ? String(value) : null);
  return (
    <div className={cn("mx-metric max-w-full", large && "mx-metric-large")}>
      <div className={metricLabelClass}>
        {label}
        {help && <Help label={helpLabel ?? label} basis={helpBasis}>{help}</Help>}
      </div>
      <div className={cn(numberClass + " [max-inline-size:100%] wrap-break-word", tone && "mx-" + tone)}>
        <span
          key={changes}
          className="mx-number-value data-changed:inline-block motion-safe:data-changed:animate-[mx-number-in_180ms_var(--mx-ease)] motion-reduce:data-changed:animate-[mx-fade_160ms_var(--mx-ease)]"
          data-changed={changes ? "" : undefined}
        >{value}</span>
      </div>
      {note && <div className={metricNoteClass}>{note}</div>}
    </div>
  );
}
export function Tag({
  children,
  tone = "neutral",
}: {
  children: ReactNode;
  tone?: "neutral" | "good" | "warn" | "bad";
}) {
  return <Badge tone={tone}>{children}</Badge>;
}
export function Notice({
  children,
  tone = "neutral",
}: {
  children: ReactNode;
  tone?: "neutral" | "good" | "warn" | "bad";
}) {
  const Icon =
    tone === "good"
      ? CircleCheck
      : tone === "warn" || tone === "bad"
        ? CircleAlert
        : Info;
  return (
    <Alert
      tone={tone}
      role={tone === "bad" ? "alert" : tone === "good" ? "status" : "note"}
    >
      <Icon aria-hidden="true" size={18} />
      <div className="[min-inline-size:0] wrap-anywhere">{children}</div>
    </Alert>
  );
}
export function Empty({
  title,
  headingLevel,
  description,
  action,
}: {
  title: ReactNode;
  /** Override the inferred level when the view supplies its own heading outside Panel. */
  headingLevel?: 2 | 3;
  description?: ReactNode;
  action?: ReactNode;
}) {
  const hasPanelHeading = useContext(PanelHeadingScope);
  const level = headingLevel ?? (hasPanelHeading ? 3 : 2);
  return (
    <EmptyRoot>
      <EmptyTitle as={level === 2 ? "h2" : "h3"}><CenteredCopy>{title}</CenteredCopy></EmptyTitle>
      {description && <EmptyDescription><CenteredCopy>{description}</CenteredCopy></EmptyDescription>}
      {action}
    </EmptyRoot>
  );
}

/** Start empty even when a newly mounted panel is already in an error state. */
export function StatusMessage({ message, className = "sr-only", currentOnly = false }: {
  message?: string; className?: string; currentOnly?: boolean;
}) {
  const [announced, setAnnounced] = useState<string>();
  useEffect(() => {
    const timer = window.setTimeout(() => setAnnounced(message), 100);
    return () => window.clearTimeout(timer);
  }, [message]);
  return <span className={className} role="status" aria-atomic="true">
    {!currentOnly || message === announced ? announced : undefined}
  </span>;
}

const ReadScopeLabel = createContext<string | undefined>(undefined);

function ReadScope({ scope, children }: { scope?: string; children: ReactNode }) {
  return scope ? <ReadScopeLabel.Provider value={scope}>{children}</ReadScopeLabel.Provider> : children;
}

function useReadFailure(error?: unknown) {
  const t = useCopy();
  return isReadTimeout(error) ? t("数据请求超时", "Data request timed out")
    : t("暂时无法读取数据", "Data is temporarily unavailable");
}

/** Only the owner knows whether the fetched reading satisfies its display contract. */
export function QueryReadStatus({ failed, ready, error, label, refreshFailed = false, refreshFailureMessage }: {
  failed: boolean;
  ready: boolean;
  error?: unknown;
  label?: string;
  refreshFailed?: boolean;
  refreshFailureMessage?: string;
}) {
  const t = useCopy();
  const panel = useContext(ReadScopeLabel);
  const scope = label ?? panel;
  const readFailure = useReadFailure(error);
  const message = refreshFailureMessage ?? (refreshFailed ? t("更新失败", "Update failed") : failed ? readFailure : undefined);
  const recovered = t("数据已恢复。", "Data is available again.");
  return <ReadStatus failure={message ? [scope, message].filter(Boolean).join(" · ") : undefined}
    ready={ready} recovered={[scope, recovered].filter(Boolean).join(" · ")} />;
}

/** Keep this mounted beside the affected reading through loading, error and recovery. */
export function ReadStatus({ failure, ready, recovered }: { failure?: string; ready: boolean; recovered: string }) {
  const [lastFailure, setLastFailure] = useState<string>();
  const [recovery, setRecovery] = useState<string>();
  if (failure && lastFailure !== failure) {
    setLastFailure(failure);
    setRecovery(undefined);
  } else if (!failure && ready && lastFailure) {
    setLastFailure(undefined);
    setRecovery(recovered);
  }
  return <StatusMessage message={failure ?? (ready ? recovery : undefined)} />;
}

export function LoadingStatus({ label }: { label: string }) {
  const [visible, setVisible] = useState(false);
  useEffect(() => scheduleLoadingStatus(() => setVisible(true)), []);
  return (
    <div className="mx-loading-status absolute inset-0 z-1 grid place-items-center text-muted-foreground text-[.8125rem] pointer-events-none [.mx-research-page>&]:top-[244px] [.mx-research-page>&]:bottom-auto [.mx-research-page>&]:h-[115px]">
      <span className="mx-loading-message invisible animate-read-message px-mx-sm py-1 rounded-[4px] bg-card" aria-hidden="true">{label}</span>
      <span className="sr-only" role="status">{visible ? label : ""}</span>
    </div>
  );
}

export { loadingShapeClass } from "./read-styles";
const tablePlaceholderClass = "[background:linear-gradient(var(--mx-placeholder)_0_0)_0_8px/100%_80px_no-repeat,repeating-linear-gradient(to_bottom,transparent_0_41px,var(--mx-placeholder)_41px_42px)_0_108px/100%_70%_no-repeat]";
const loadingMinimum = {
  generic: undefined,
  compact: "[:where(&)]:min-h-[100px]",
  chart: undefined,
  summary: "[:where(&)]:min-h-[114px]",
  review: "[:where(&)]:min-h-[330px]",
  holdings: "[:where(&)]:min-h-[280px]",
  research: "[:where(&)]:min-h-[348px]",
  sectors: undefined,
};
const loadingBackground = {
  generic: "",
  compact: "",
  chart: "[background:repeating-linear-gradient(to_bottom,transparent_0_calc(25%-1px),var(--mx-placeholder)_calc(25%-1px)_25%)]",
  // Overview supplies its own geometry and gradient before the first read settles.
  summary: "[&:not(.mx-overview-read_*)]:[background:linear-gradient(var(--mx-placeholder)_0_0)_0_28px/min(50%,230px)_48px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_100%_34px/32%_34px_no-repeat]",
  review: tablePlaceholderClass,
  holdings: tablePlaceholderClass,
  research: "[background:linear-gradient(var(--mx-placeholder)_0_0)_0_0/100%_72px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_0_90px/85%_28px_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_0_136px/100%_calc(100%-136px)_no-repeat]",
  sectors: "[background:linear-gradient(var(--mx-placeholder)_0_0)_0_0/calc(52%-2px)_100%_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_100%_0/calc(48%-2px)_calc(60%-2px)_no-repeat,linear-gradient(var(--mx-placeholder)_0_0)_100%_100%/calc(48%-2px)_calc(40%-2px)_no-repeat]",
};

export function Pending({ compact = false, shape, label, height, quiet = false, className }: {
  compact?: boolean;
  shape?: "summary" | "holdings" | "review" | "chart" | "research" | "sectors";
  label?: string;
  height?: number;
  quiet?: boolean;
  className?: string;
}) {
  const t = useCopy();
  const variant = shape ?? (compact ? "compact" : "generic");
  return (
    <div className={cn(`mx-loading mx-loading-${variant}`,
      "relative [.mx-plot-loading_&]:h-full [.mx-plot-loading_&]:min-h-0",
      loadingMinimum[variant] ?? "[:where(&)]:min-h-[244px]", className)}
      style={{ minHeight: height }}>
      <Skeleton className={cn(loadingShapeClass, loadingBackground[variant])} />
      {!quiet && <LoadingStatus label={label ?? t("正在读取数据…", "Loading data…")} />}
    </div>
  );
}

function useReadErrorCopy() {
  const t = useCopy();
  const local = useContext(LocalWorkspaceContext);
  return local ? t(
    "请检查本地工作区是否正在运行，再试一次。",
    "Check that your local workspace is running, then try again.",
  ) : t(
    "请检查与工作区服务器的连接，再试一次。",
    "Check your connection to the workspace server, then try again.",
  );
}

export function UpdateFailure({ updatedAt, retry, showRetry = false }: {
  updatedAt: number;
  retry?: () => unknown;
  showRetry?: boolean;
}) {
  const { locale, timeZone } = useLocale();
  const t = useCopy();
  const detail = useReadErrorCopy();
  if (!updatedAt) return null;
  const label = updateFailureLabel(updatedAt, locale, timeZone);
  if (!retry) return <Badge tone="warn">{label}</Badge>;
  const action = label + " · " + t("重试", "Retry");
  // The tooltip adds what to check, so it also describes the button.
  return <Tip label={detail}>
    <Badge tone="warn" className="mx-update-failure relative border-0 cursor-pointer after:absolute after:[inset-block:min(0px,calc(50%-var(--mx-action-size)/2))] after:[inset-inline:min(0px,calc(50%-var(--mx-action-size)/2))] focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]" render={<button type="button" />}
      aria-label={action} onClick={() => void retry()}>{showRetry ? action : label}</Badge>
  </Tip>;
}

export function QueryError({
  retry,
  showDataStatusLink = true,
  headingLevel,
  title,
  error,
}: {
  error?: unknown;
  retry?: () => unknown;
  showDataStatusLink?: boolean;
  headingLevel?: 2 | 3;
  title?: string;
}) {
  const t = useCopy();
  const detail = useReadErrorCopy();
  const failure = useReadFailure(error);
  const message = title ?? failure;
  return (
    <Panel>
      <Empty
        headingLevel={headingLevel}
        title={message}
        description={detail}
        action={(retry || showDataStatusLink) && (
          <div className="flex flex-wrap items-center gap-mx-md">
            {retry && (
              <Button onClick={() => void retry()}>
                <RotateCw size={16} aria-hidden="true" />
                {t("重新加载", "Try again")}
              </Button>
            )}
            {showDataStatusLink && (
              <Link href="/health" data-slot="button" className={buttonVariants({ variant: "secondary" })}>
                {t("查看数据状态", "Data status")}
              </Link>
            )}
          </div>
        )}
      />
    </Panel>
  );
}
export function Freshness({
  date,
  label,
}: {
  date?: string | null;
  label?: string;
}) {
  const { locale, timeZone } = useLocale();
  const t = useCopy();
  const copy = label ?? t("数据截至", "Data as of");
  const displayDate = date
    ? /^\d{4}-\d{2}-\d{2}$/.test(date)
      ? formatDate(date, locale, { year: "numeric", month: "short", day: "numeric", timeZone: "UTC" })
      : formatDateTime(date, locale, timeZone)
    : t("尚未更新", "Awaiting update");
  const content = <><span className={statusDotClass} aria-hidden="true" />{copy}{" "}{displayDate}</>;
  return date
    ? <time className={freshnessClass} dateTime={date}>{content}</time>
    : <span className={freshnessClass}>{content}</span>;
}
export { TextLink } from "@/components/ui/text-link";
const segmentsTrackClass = [
  "mx-segments w-fit gap-[2px] data-full-width:w-full data-overlong-label:flex-wrap phone-viewport:flex-wrap",
  "pointer-coarse:flex-wrap pointer-coarse:gap-0 pointer-coarse:p-0",
  "pointer-coarse:[--mx-segment-cell:max(44px,calc(var(--mx-segment-label,24px)+20px))]",
  "pointer-coarse:data-overlong-label:[--mx-segment-cell:min(100%,max(44px,calc(var(--mx-segment-label,24px)+20px)))]",
  "phone-viewport:[.mx-page_.mx-overview-history_.mx-period-control>&]:col-span-full",
  "phone-viewport:[.mx-page_.mx-overview-history_.mx-period-control>&]:w-[calc(100%+2*var(--mx-space-panel))]",
  "phone-viewport:[.mx-page_.mx-overview-history_.mx-period-control>&]:mx-[calc(-1*var(--mx-space-panel))]",
].join(" ");

const segmentItemClass = [
  "pointer-coarse:min-w-[var(--mx-segment-cell)] pointer-coarse:px-[10px] pointer-coarse:py-[7px]",
  "phone-viewport:[.mx-dashboard-ranges>.mx-segments>&]:[flex:1] phone-viewport:[.mx-dashboard-ranges>.mx-segments>&]:min-h-[44px]",
].join(" ");

export function Segments<T extends string>({
  value,
  onChange,
  options,
  label,
  shortcuts = false,
  compact = false,
  fullWidth = false,
  selection = "toggle",
}: {
  value: T;
  onChange: (value: T) => void;
  /** `short` is the phone label, so a switch keeps its row beside other controls; the name follows what shows. */
  options: Array<{
    value: T;
    label: string;
    short?: string;
    /** A responsive toolbar may move this option into a menu, without removing its shortcut. */
    compact?: boolean;
    /** A live state worth a dot, such as an open market; the text is read to assistive technology. */
    marker?: string;
  }>;
  label: string;
  /**
   * ⌥1–⌥9 on Apple devices and Alt+1–9 on Windows pick an option by position; one
   * control per page. Where the browser or system owns those keys, nothing is bound,
   * hinted or announced.
   */
  shortcuts?: boolean;
  compact?: boolean;
  fullWidth?: boolean;
  /** Radio-group semantics make arrow keys move selection immediately instead of needing a second press. */
  selection?: "toggle" | "radio";
}) {
  const listRef = useRef<HTMLDivElement>(null);
  const modifier = useAltDigitModifier();
  const popupContainer = useContext(OverlayPopupContainer);
  const bound = shortcuts && modifier != null;
  const radio = selection === "radio";
  const visibleOptions = compact ? options.filter((option) => option.compact) : options;
  const labels = visibleOptions.map((option) => option.label).join("\u0000");
  useSegmentCells(listRef, labels);
  useSelectionIndicator(listRef, radio ? '[aria-checked="true"]' : '[aria-pressed="true"]', value, labels);
  // A modifier keeps typing, speech input and screen-reader keys from switching
  // the view by accident (WCAG 2.1.4), and leaves fields and dialogs alone.
  const pick = useEffectEvent((event: KeyboardEvent) => {
    if (!event.altKey || event.metaKey || event.ctrlKey || event.shiftKey || event.repeat || isImeComposing(event) || event.defaultPrevented) return;
    const digit = /^(?:Digit|Numpad)([1-9])$/.exec(event.code)?.[1];
    const option = digit ? options[Number(digit) - 1] : undefined;
    if (!option) return;
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest("input, textarea, select, [contenteditable]:not([contenteditable='false']), [role='dialog'], [role='alertdialog']")) return;
    if (hasOpenDialog()) return;
    event.preventDefault();
    if (option.value !== value) onChange(option.value);
  });
  useEffect(() => {
    if (!bound) return;
    const handle = (event: KeyboardEvent) => pick(event);
    window.addEventListener("keydown", handle);
    return () => window.removeEventListener("keydown", handle);
  }, [bound]);
  const items = visibleOptions.map((option) => {
    const index = options.indexOf(option);
    const position = shortcuts && index < 9 ? index + 1 : null;
    const shortcut = bound ? position : null;
    const itemProps = {
      value: option.value,
      "data-compact-option": option.compact,
      className: cn(choiceItemClass,
        segmentItemClass,
        fullWidth ? "flex-auto text-sm/[1.5]" : "pointer-coarse:flex-[1_0_0]",
        "[[data-overlong-label]>_&]:[max-inline-size:100%]",
        "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 forced-colors:focus-visible:outline-[Highlight]",
        "forced-colors:[&:is([aria-pressed=true],[aria-checked=true])]:after:absolute forced-colors:[&:is([aria-pressed=true],[aria-checked=true])]:after:inset-[2px]",
        "forced-colors:[&:is([aria-pressed=true],[aria-checked=true])]:after:rounded-[inherit] forced-colors:[&:is([aria-pressed=true],[aria-checked=true])]:after:[border:1px_solid_ButtonText]",
      ),
      "aria-keyshortcuts": shortcut ? "Alt+" + shortcut : undefined,
    };
    const labelContent = (
      <span className="mx-segment-label inline-block [[data-overlong-label]_&]:max-w-full [[data-overlong-label]_&]:overflow-hidden [[data-overlong-label]_&]:text-ellipsis [[data-overlong-label]_&]:align-middle">
        {option.marker && <span className={segmentMarkerClass} aria-hidden="true" />}
        {option.short ? (
          <>
            <span className="mx-segment-long phone-viewport:hidden">{option.label}</span>
            <span className="hidden phone-viewport:inline">{option.short}</span>
          </>
        ) : (
          option.label
        )}
        {option.marker && <span className="sr-only">{"，" + option.marker}</span>}
      </span>
    );
    const button = radio ? (
      <RadioGroupItem key={option.value} {...itemProps}>{labelContent}</RadioGroupItem>
    ) : (
      <ToggleGroupItem key={option.value} {...itemProps}>{labelContent}</ToggleGroupItem>
    );
    // A stable wrapper keeps the buttons mounted once the platform is known.
    return position ? (
      <Tip
        key={option.value}
        disabled={!shortcut}
        portalContainer={popupContainer}
        label={<span className="mx-tooltip-keys inline-flex items-center">{option.label}<kbd>{(modifier === "⌥" ? "⌥" : "Alt ") + position}</kbd></span>}
      >
        {button}
      </Tip>
    ) : button;
  });
  const sharedProps = {
    ref: listRef,
    className: cn(
      choiceTrackClass,
      segmentsTrackClass,
    ),
    "aria-label": label,
    "data-full-width": fullWidth || undefined,
  };
  return radio ? (
    <RadioGroup {...sharedProps} value={value} onValueChange={onChange}>
      {items}
      <span className={selectionIndicatorClass} aria-hidden="true" />
    </RadioGroup>
  ) : (
    <ToggleGroup {...sharedProps} value={[value]} onValueChange={([next]) => onChange(next ?? value)}>
      {items}
      <span className={selectionIndicatorClass} aria-hidden="true" />
    </ToggleGroup>
  );
}
const ReselectTab = createContext<(() => void) | undefined>(undefined);

export function TabsScope<T extends string>({
  value,
  onChange,
  children,
}: {
  value: T;
  onChange: (value: T) => void;
  children: ReactNode;
}) {
  return (
    <TabsRoot className={cn(
      "mx-tab-scope contents gap-[inherit]",
      "[&>.mx-tab-content]:flex [&>.mx-tab-content]:flex-col [&>.mx-tab-content]:gap-[inherit] [&>.mx-tab-content]:min-w-0",
      "[&:not(.mx-settings-page>*)>.mx-tabs~.mx-tab-content>:not(.mx-data-body)]:animate-[mx-fade_var(--tm-tab-fade-duration,120ms)_ease-out]",
      "[&>.mx-toolbar:has(>.mx-tabs)~.mx-tab-content>:not(.mx-data-body)]:animate-[mx-fade_var(--tm-tab-fade-duration,120ms)_ease-out]",
      "motion-reduce:[--tm-tab-fade-duration:160ms]",
      // Loading bodies skip the regular entrance but retain the reduced-motion fade.
      "motion-reduce:[&:not(.mx-settings-page>*)>.mx-tabs~.mx-tab-content>.mx-data-body]:animate-[mx-fade_160ms]",
      "motion-reduce:[&>.mx-toolbar:has(>.mx-tabs)~.mx-tab-content>.mx-data-body]:animate-[mx-fade_160ms]",
      "[&>.mx-tab-panel:focus-visible]:[outline:2px_solid_var(--ring)] [&>.mx-tab-panel:focus-visible]:outline-offset-2",
      "forced-colors:[&>.mx-tab-panel:focus-visible]:outline-[Highlight]",
    )} value={value} onValueChange={onChange}>
      <ReselectTab.Provider value={() => onChange(value)}>{children}</ReselectTab.Provider>
    </TabsRoot>
  );
}

export function TabPanel({ value, children, className = "mx-tab-content" }: {
  value: string;
  children: ReactNode;
  className?: string;
}) {
  return <TabsContent value={value} className={cn(className, "mx-tab-panel")}>{children}</TabsContent>;
}

function revealTab(list: HTMLElement, tab: HTMLElement) {
  const bounds = list.getBoundingClientRect();
  const rect = tab.getBoundingClientRect();
  const inset = 4;
  // Retain page scroll, including when a different tab is selected by Back.
  if (rect.left < bounds.left + inset) list.scrollLeft += rect.left - bounds.left - inset;
  else if (rect.right > bounds.right - inset) list.scrollLeft += rect.right - bounds.right + inset;
}

export function Tabs<T extends string>({
  value,
  options,
  label,
  activation = "manual",
}: {
  value: T;
  options: Array<{ value: T; label: string; short?: string; ref?: RefObject<HTMLButtonElement | null>; onIntent?: () => void }>;
  label: string;
  activation?: "automatic" | "manual";
}) {
  const listRef = useRef<HTMLDivElement>(null);
  const revealedValue = useRef<T | null>(null);
  const [focusedWithin, setFocusedWithin] = useState(false);
  const reselect = useContext(ReselectTab);
  const labels = options.map((option) => option.label).join("\u0000");
  useSelectionIndicator(listRef, '[aria-selected="true"]', value, labels);
  useLayoutEffect(() => {
    const list = listRef.current;
    if (!list) return;
    const reveal = () => {
      const selected = list.querySelector<HTMLElement>('[aria-selected="true"]');
      const focused = list.contains(document.activeElement) && document.activeElement instanceof HTMLElement ? document.activeElement : selected;
      if (focused) revealTab(list, focused);
    };
    const selectionChanged = revealedValue.current !== value;
    revealedValue.current = value;
    if (selectionChanged || typeof ResizeObserver !== "function") reveal();
    const observer = new ResizeObserver(reveal);
    observer.observe(list);
    return () => observer.disconnect();
  }, [value, labels]);
  return (
    <TabsList
      ref={listRef}
      className={cn("mx-tabs min-w-0 w-full gap-[10px] overflow-x-auto [scroll-padding-inline:4px] in-[.mx-toolbar]:w-auto", choiceTrackClass,
        "data-indicated:[--tm-tab-underline:0px] forced-colors:data-indicated:[--tm-tab-underline:2px]",
        "phone-viewport:gap-[12px] phone-viewport:px-[2px] phone-viewport:pointer-coarse:gap-0 pointer-coarse:gap-0",
        "phone-viewport:pointer-coarse:grid phone-viewport:pointer-coarse:grid-flow-col",
        "phone-viewport:pointer-coarse:auto-cols-[minmax(max-content,1fr)] phone-viewport:pointer-coarse:px-0")}
      aria-label={label}
      activateOnFocus={activation === "automatic"}
      onFocus={(event) => {
        setFocusedWithin(true);
        if (event.target instanceof HTMLElement) revealTab(event.currentTarget, event.target);
      }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget)) setFocusedWithin(false);
      }}
    >
      {options.map((option) => (
        <TabsTrigger
          key={option.value}
          value={option.value}
          ref={option.ref}
          className={cn(choiceItemClass,
            "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:-outline-offset-2 forced-colors:focus-visible:outline-[Highlight]",
            "phone-viewport:px-[4px] phone-viewport:pointer-coarse:px-[6px]")}
          onClick={value === option.value ? reselect : undefined}
          onFocus={option.onIntent}
          onPointerEnter={option.onIntent}
          onPointerDown={option.onIntent}
          {...(!focusedWithin ? { tabIndex: option.value === value ? 0 : -1 } : {})}
          aria-label={option.short ? option.label : undefined}
        >
          <span className="mx-tab-label relative [[aria-selected=true]>_&]:after:absolute [[aria-selected=true]>_&]:after:inset-[auto_0_-2px] [[aria-selected=true]>_&]:after:[border-block-end:var(--tm-tab-underline,2px)_solid_currentColor]">
            {option.short ? (
              <>
                <span className="mx-tab-long phone-viewport:hidden">{option.label}</span>
                <span className="hidden phone-viewport:inline">{option.short}</span>
              </>
            ) : option.label}
          </span>
        </TabsTrigger>
      ))}
      <span className={selectionIndicatorClass} aria-hidden="true" />
    </TabsList>
  );
}
const factsClass = [
  "mx-facts [:where(&)]:m-0 [&>div]:items-baseline [&>div]:justify-between [&_dt]:text-[var(--mx-muted)] [&_dd]:wrap-anywhere",
  "[:where(&>div)]:flex [:where(&>div)]:gap-mx-lg [:where(&>div)]:py-[13px] [:where(&>div)]:[padding-inline:0] [:where(&>div)]:text-[0.75rem]",
  "[:where(&>div:not(:last-child))]:[border-bottom:1px_solid_var(--mx-border)]",
  "[:where(&_dd)]:m-0 [:where(&_dd)]:font-[550] [:where(&_dd)]:text-right [:where(&_dd>.mx-muted)]:font-normal",
  "[:where(&_dd_small)]:block [:where(&_dd_small)]:mt-[2px] [:where(&_dd_small)]:text-[0.75rem] [:where(&_dd_small)]:font-normal [:where(&_dd_small)]:text-(color:--mx-muted)",
  "phone-viewport:[:where(&>div)]:gap-[15px] phone-viewport:[:where(&>div)]:text-[12px]",
  "phone-viewport:[:where(.mx-page_&_dt)]:text-(length:--mx-text-label) phone-viewport:[:where(.mx-page_&_dd)]:text-(length:--mx-text-body)",
  "phone-viewport:[:where(.mx-page_&_:is(dt,dd))]:font-medium phone-viewport:[:where(.mx-page_&_:is(dt,dd))]:leading-[1.5]",
].join(" ");

export function Facts({ rows, className }: { rows: Array<[ReactNode, ReactNode]>; className?: string }) {
  return (
    <dl className={cn(factsClass, className)}>
      {rows.map(([label, value], index) => (
        <div key={index}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}
/** The listing's logo; an ISIN, when known, identifies it before the ticker does. */
export function companyLogoSrc(ticker: string, isin?: string | null) {
  return "/api/company-logo/" + encodeURIComponent(ticker) + (isin ? "?isin=" + encodeURIComponent(isin) : "");
}
function SecurityMark({ ticker, isin }: { ticker: string; isin?: string | null }) {
  return (
    <Avatar appearance="logo" className={monogramClass + " " + companyLogoClass} aria-hidden="true">
      <AvatarImage
        className="rounded-none object-contain data-[error]:hidden data-[loading]:invisible"
        src={companyLogoSrc(ticker, isin)}
        alt=""
        keepMounted
        loading="lazy"
        decoding="async"
      />
      <AvatarFallback className="hidden rounded-none bg-transparent p-0 text-inherit [font-size:inherit] group-has-[img[data-error]]/avatar:grid group-has-[img[data-error]]/avatar:place-items-center">
        {ticker.slice(0, 2)}
      </AvatarFallback>
    </Avatar>
  );
}

export function Instrument({
  ticker,
  name,
  small = false,
  listing,
  detail,
  isin,
}: {
  ticker: string;
  name?: string;
  small?: boolean;
  listing?: string;
  detail?: ReactNode;
  /** Identifies the logo when the ticker is ambiguous, as fund tickers often are. */
  isin?: string | null;
}) {
  return (
    <div className={instrumentClass + (small ? " mx-instrument-small" : "")}>
      <SecurityMark key={ticker + (isin ?? "")} ticker={ticker} isin={isin} />
      <span>
        <strong>{ticker}{listing && <span className="mx-instrument-listing"> · {listing}</span>}</strong>
        {name && <span className={instrumentNameClass}>{name}</span>}
        {detail}
      </span>
    </div>
  );
}
