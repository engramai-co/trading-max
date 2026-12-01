"use client";

import "./readings.css";
import { WorkspaceDrawer } from "../overlay";
import { ChevronDown, X } from "lucide-react";
import { createContext, useContext, useEffect, useId, useRef, useState, type ComponentProps, type ReactNode, type RefObject } from "react";
import { useLocale } from "@/components/locale-provider";
import { cn } from "@/lib/utils";
import { MEDIA_QUERIES } from "@/lib/breakpoints";
import { useBreakpoint } from "@/lib/hooks";
import { useCopy } from "../foundation";
import type Link from "../link";
import { useAssistant, type RoleCard } from "./context";
import { readerText, type Evidence, type Reading } from "./evidence";
import { Citation } from "./citation";
import { beginCitationNavigation } from "./highlight";
import { readingLineClass, readingTitleClass } from "./reading-classes";

const readingActionClass = "appearance-none rounded-(--radius-checkbox) border-0 px-mx-sm py-mx-xs hover:bg-(--ghost-hover)";

/** A bottom sheet that opts in closes when one of its citations is followed, so the page can take focus. */
const FollowCitation = createContext<(() => void) | null>(null);

export type LiveBoardRecord = {
  observed: string;
  figures: readonly (string | number | boolean | null)[];
  heading: RefObject<HTMLElement | null>;
};

export function EvidenceLink({ evidence, observation, onNavigate, container, liveRecord }: {
  evidence: Evidence;
  observation?: string;
  container?: HTMLElement;
  liveRecord?: LiveBoardRecord;
  onNavigate?: ComponentProps<typeof Link>["onNavigate"];
}) {
  const { closeForCitation, open } = useAssistant();
  const leaveSheet = useContext(FollowCitation);
  const follow = () => {
    leaveSheet?.();
    if (open && window.matchMedia(MEDIA_QUERIES.compactDesktop).matches) closeForCitation();
  };
  return <Citation evidence={evidence} observation={observation} container={container}
    onOpenLocalRecord={liveRecord && (() => {
      if (!["market_sector", "global_map"].includes(evidence.tool) ||
        !canOpenLiveBoardRecord(evidence, liveRecord)) return false;
      beginCitationNavigation(window.location.href, () => liveRecord.heading.current);
      follow();
      return true;
    })}
    onNavigate={(event, href) => {
      let cancelled = false;
      onNavigate?.({preventDefault() { cancelled = true; event.preventDefault(); }});
      if (cancelled) return;
      beginCitationNavigation(href);
      follow();
    }} />;
}
function canOpenLiveBoardRecord(evidence: Evidence, liveRecord: LiveBoardRecord) {
  const args = evidence.arguments;
  if (!liveRecord.heading.current || !args?.boardRecord || args.observed !== liveRecord.observed) return false;
  try {
    // Parse the API's JSON so numeric formatting differences do not affect exact value comparison.
    return JSON.stringify(JSON.parse(args.boardRecord)) === JSON.stringify(liveRecord.figures);
  } catch {
    return false;
  }
}
export function ObservationLine({line, liveRecord}: {line: Reading["lines"][number]; liveRecord?: LiveBoardRecord}) {
  const {locale, timeZone} = useLocale();
  return <p className={readingLineClass}>{[line, ...(line.related ?? [])].map((item, i) =>
    <span key={i} className="mx-reading-observation block">{readerText(item, locale, timeZone)} <EvidenceLink evidence={item.evidence} observation={item[locale]} liveRecord={liveRecord} /></span>
  )}</p>;
}
export function ReadingLines({card, lines = card.reading?.lines, liveRecord}: {card: RoleCard; lines?: Reading["lines"]; liveRecord?: LiveBoardRecord}) {
  return lines?.map((line, i) => <ObservationLine key={i} line={line} liveRecord={liveRecord} />);
}
export function CardTitle({ card }: { card: RoleCard }) {
  return <h3 className={readingTitleClass}><span aria-hidden="true">✦</span>{card.title}{card.object && " · " + card.object}</h3>;
}
export function FollowUps({ card, onContinue, inDrawer }: { card: RoleCard; onContinue?: () => void; inDrawer?: boolean }) {
  const t = useCopy();
  const { continueInSidebar } = useAssistant();
  function handoff(draft?: string) {
    onContinue?.();
    continueInSidebar(card, draft);
  }
  const questionStyle = inDrawer ? "bg-muted text-[13px]/[inherit]" : "bg-transparent";
  const continueStyle = inDrawer ? "text-[13px]/[inherit] text-link" : "text-inherit";
  return <div className="mx-reading-actions flex flex-wrap items-center gap-2 pt-3 [border-top:1px_solid_var(--border)]">
    {card.questions.map(q => <button className={`${readingActionClass} text-inherit ${questionStyle}`} key={q} disabled={card.pendingBinding} onClick={() => handoff(q)}>{q}</button>)}
    <button disabled={card.pendingBinding} className={`mx-reading-continue ms-auto bg-transparent ${readingActionClass} ${continueStyle}`} onClick={() => handoff()}>{t("在右栏继续 →", "Continue in sidebar →")}</button>
  </div>;
}
type ReadingContainerProps = {
  card: RoleCard; children?: ReactNode; onClose?: () => void; focusClose?: boolean; returnFocusRef?: RefObject<HTMLElement | null>;
  /** On phones, close the sheet when a citation inside it is followed. */
  closeOnCitation?: boolean;
  onFollowCitation?: () => void;
  showInline?: boolean;
};
function ReadingContent({ card, children }: ReadingContainerProps) {
  return <section className="mx-inline-reading"><CardTitle card={card} />{children ?? <ReadingLines card={card} />}<FollowUps card={card} /></section>;
}
function ReadingSheet({ card, children, onClose, focusClose, returnFocusRef, closeOnCitation, onFollowCitation }: ReadingContainerProps & {onClose: () => void}) {
  const t = useCopy();
  const { open } = useAssistant();
  const trigger = useRef(document.activeElement);
  const closeButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (focusClose) closeButton.current?.focus({preventScroll:true});
  }, [focusClose]);
  function dismiss() {
    const element = returnFocusRef?.current ?? trigger.current;
    onClose();
    if (element instanceof HTMLElement) requestAnimationFrame(() => {
      const dialog = document.querySelector('[role="dialog"][aria-modal="true"]:not([hidden]):not([data-closed]), [role="alertdialog"][aria-modal="true"]:not([hidden]):not([data-closed])');
      if (element.isConnected && (!dialog || dialog.contains(element))) element.focus({preventScroll:true});
    });
  }
  // The full-screen sidebar owns the phone screen; the sheet returns when it closes.
  if (open) return null;
  return <WorkspaceDrawer open onClose={dismiss} onPendingCancel={onClose} title={<span className={readingTitleClass}><span aria-hidden="true">✦</span>{card.title + " · " + card.object}</span>}
    finalFocus={false} closeRef={closeButton} closeLabel={t("关闭解读", "Close reading")}
    className="mx-reading-sheet bottom-[max(var(--tm-keyboard-inset,0px),var(--shell-dock-clearance,0px))] max-h-[min(60dvh,var(--tm-drawer-available,100dvh))]">
    <FollowCitation.Provider value={onFollowCitation ?? (closeOnCitation ? onClose : null)}>
      {children ?? <ReadingLines card={card} />}<FollowUps card={card} onContinue={onClose} inDrawer />
    </FollowCitation.Provider>
  </WorkspaceDrawer>;
}
export function InlineReading({ card, children, onClose, focusClose, returnFocusRef, closeOnCitation, onFollowCitation, showInline }: ReadingContainerProps) {
  const { chatReady: ready } = useAssistant();
  const phone = useBreakpoint("phone");
  if (!ready) return null;
  return phone && onClose && !showInline
    ? <ReadingSheet card={card} onClose={onClose} focusClose={focusClose} returnFocusRef={returnFocusRef} closeOnCitation={closeOnCitation} onFollowCitation={onFollowCitation}>{children}</ReadingSheet>
    : <ReadingContent card={card}>{children}</ReadingContent>;
}
/** Mount beside a selected point in its positioned inspection surface. */
export function AnchoredReading({ card, onClose, children, closeOnCitation, onFollowCitation }: ReadingContainerProps & {onClose: () => void}) {
  const t = useCopy();
  const { ready } = useAssistant();
  const phone = useBreakpoint("phone");
  if (!ready) return null;
  if (phone) return <ReadingSheet card={card} onClose={onClose} closeOnCitation={closeOnCitation} onFollowCitation={onFollowCitation}>{children}</ReadingSheet>;
  return <div className="mx-anchored-reading absolute end-0 z-3"><button className="mx-reading-close absolute top-[4px] right-[4px] grid size-[36px] place-items-center appearance-none rounded-[8px] border-0 bg-transparent text-muted-foreground" onClick={onClose} aria-label={t("关闭", "Close")}><X size={18} aria-hidden="true" /></button>
    <ReadingContent card={card}>{children}</ReadingContent></div>;
}
export function DigestRow({ storageKey, heading, header, headline, summary, summarySource, children, pending, className, toggleClassName }: {
  storageKey: string; heading?: ReactNode; header: ReactNode; headline: ReactNode; summary?: string; summarySource?: ReactNode;
  children: ReactNode; pending?: boolean; className?: string; toggleClassName?: string;
}) {
  const { chatReady: ready } = useAssistant();
  const id = useId();
  const [open, setOpen] = useState(() => { try { return localStorage.getItem("tm-reading-" + storageKey) === "open"; } catch { return false; } });
  if (!ready) return null;
  function toggle() {
    setOpen(!open);
    try { localStorage.setItem("tm-reading-" + storageKey, open ? "closed" : "open"); } catch {}
  }
  return <section className={cn("mx-digest", className)} data-waiting={pending || undefined}>{heading}<div className="mx-digest-head flex items-center gap-mx-sm text-[15px]/[inherit] font-semibold [&>span]:text-muted-foreground"><span aria-hidden="true">✦</span>{header}
    <button className={cn("mx-digest-toggle flex min-w-0 flex-1 items-center justify-between gap-mx-sm text-start aria-expanded:[&_svg]:[transform:rotate(180deg)]", toggleClassName)} aria-expanded={open} aria-controls={id} onClick={toggle}><span className="mx-digest-label grid min-w-0 items-baseline gap-x-3 gap-y-0.5 phone:grid-flow-col phone:grid-cols-[auto_minmax(0,1fr)]">{headline}{!open && summary && <span className="mx-digest-summary truncate font-normal">{summary}</span>}</span><ChevronDown aria-hidden="true" size={16} /></button>{!open && summarySource}</div>
    <div id={id} hidden={!open}>{children}</div></section>;
}
