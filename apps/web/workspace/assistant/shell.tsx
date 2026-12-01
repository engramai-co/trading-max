"use client";

import { textLinkClass } from "@/ui/workspace-primitives";
import dynamic from "next/dynamic";
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { X } from "lucide-react";
import Link from "../link";
import { StatusMessage, useCopy } from "../foundation";
import { Button } from "@/components/ui/button";
import { WorkspacePersistentSheet } from "../overlay";
import { isImeComposing } from "../shortcut-platform";
import { errorLabel } from "./status-label";
import { ASSISTANT_NAME } from "../assistant-settings";
import { useAssistant } from "./context";
import { canFocusAssistantControl, CitationReturnFocus, focusAssistantControl } from "./focus";
import { assistantHeadingClass, assistantSparkClass, assistantThreadClass } from "./sidebar-classes";

const Sidebar = dynamic(() => import("./sidebar"), { ssr: false });

const panelClass = [
  "fixed z-(--z-sidebar) flex w-(--mx-assistant-dock-width) flex-col overflow-hidden bg-card text-[14px]/[inherit] text-foreground tabular-nums [&[hidden]]:hidden",
  "[border-inline-start:1px_solid_var(--panel-edge)] [--assistant-inline:22px]",
  "[inset:0_0_0_auto] dock-viewport:[inset-block:var(--assistant-viewport-top,0px)_auto] dock-viewport:[block-size:var(--assistant-viewport-height,100%)]",
  "[html[data-desktop-chrome=overlay]_&]:[inset-block-start:28px]",
  "desktop:[html[data-desktop-chrome=overlay]_.mx-desktop-app:has(.mx-topbar_:is(.mx-assistant-trigger,.mx-tag))_&]:top-(--shell-topbar-height)",
  // Keep the default below the focus utilities already on individual controls.
  "[&_:where(button,a,textarea,summary,[tabindex]):where(:focus-visible)]:[outline:2px_solid_var(--ring)]",
  "[&_:where(button,a,textarea,summary,[tabindex]):where(:focus-visible)]:outline-offset-2",
  "compact-viewport:z-(--z-dialog) compact-viewport:w-[min(100%,var(--mx-assistant-dock-width))]",
  "compact-viewport:[padding:env(safe-area-inset-top)_env(safe-area-inset-right)_env(safe-area-inset-bottom)_env(safe-area-inset-left)]",
  "dock-viewport:w-full dock-viewport:rounded-t-(--radius-panel) dock-viewport:[border:0]",
  "dock-viewport:data-keyboard:[padding-block-end:0] dock-viewport:[--assistant-slide:translateY(100%)]",
  "landscape-dock:data-keyboard:data-short-keyboard:[&_.mx-assistant-heading]:absolute landscape-dock:data-keyboard:data-short-keyboard:[&_.mx-assistant-heading]:inset-x-0 landscape-dock:data-keyboard:data-short-keyboard:[&_.mx-assistant-heading]:invisible",
  "landscape-dock:data-keyboard:[&_.mx-assistant-transcript]:[padding-block:0]",
  "landscape-dock:data-keyboard:[&_.mx-assistant-composer]:grid-cols-[minmax(0,1fr)_auto_auto] landscape-dock:data-keyboard:[&_.mx-assistant-composer]:items-center",
  "landscape-dock:data-keyboard:[&_.mx-assistant-composer]:mb-1 landscape-dock:data-keyboard:[&_.mx-assistant-composer]:py-1",
  "landscape-dock:data-keyboard:[&_:is(.mx-assistant-input,.mx-assistant-composer-tools)]:col-span-full",
  // Leave room for the touch controls and the scope row, including any draft actions.
  "landscape-dock:data-keyboard:[--assistant-draft-max:max(36px,calc(var(--assistant-viewport-height)-118px))]",
  "[transition:transform_var(--motion-slow),opacity_var(--motion-slow)]",
  "[&:is([data-starting-style],[data-ending-style])]:opacity-0",
  "motion-safe:[&:is([data-starting-style],[data-ending-style])]:[transform:var(--assistant-slide,translateX(100%))]",
  "data-ending-style:pointer-events-none data-ending-style:[transition:transform_var(--motion-exit),opacity_var(--motion-exit)]",
  "motion-reduce:[transition:opacity_var(--motion-fast)] motion-reduce:data-ending-style:[transition:opacity_var(--motion-fast)]",
].join(" ");

const subscribePlatform = () => () => {};
const isApplePlatform = () => /Macintosh|MacIntel|iPhone|iPad|iPod/i.test(navigator.userAgent);

export function AssistantEntry() {
  const { open, toggle } = useAssistant();
  const apple = useSyncExternalStore(subscribePlatform, isApplePlatform, () => false);
  return <Button variant="ghost" data-assistant-trigger className="mx-assistant-trigger [.mx-topbar_&]:gap-mx-xs! [.mx-topbar_&]:px-mx-sm! [.mx-topbar_&]:py-px-4! [.mx-topbar_&]:text-muted-foreground!
      [.mx-topbar_&]:aria-expanded:[background:var(--accent)]! [.mx-topbar_&]:aria-expanded:text-foreground!
      [.mx-topbar_&]:focus-visible:[outline:2px_solid_var(--ring)]! [.mx-topbar_&]:focus-visible:outline-offset-2!
      forced-colors:[.mx-topbar_&]:focus-visible:outline-[Highlight]!" aria-expanded={open} aria-controls="mx-assistant-panel" aria-keyshortcuts={apple ? "Meta+J" : "Control+J"} onClick={toggle}>
    <span aria-hidden="true">✦</span> {ASSISTANT_NAME} <kbd className="[border:1px_solid_var(--border-strong)] rounded-[4px] px-px-3 [font-family:inherit] [font-feature-settings:inherit] [font-variation-settings:inherit] text-[0.75rem] dock-viewport:hidden">{apple ? "⌘J" : "Ctrl+J"}</kbd>
  </Button>;
}
export function AssistantPanel({ page, scopeLabel, searchOpen, overlay }: { overlay: boolean; page: string; scopeLabel: string; searchOpen: boolean }) {
  const { open, close, toggle, chatReady: ready, pending, suspended, code, handoff, retryStatus, consumeCitationDismissal } = useAssistant();
  const t = useCopy();
  const keyboardOpen = useRef(false);
  const shortcut = useEffectEvent((event: KeyboardEvent) => {
    const ownsModifier = isApplePlatform() ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
    if (event.defaultPrevented || searchOpen || !ownsModifier || event.altKey || event.shiftKey ||
        isImeComposing(event) || event.key.toLowerCase() !== "j") return;
    const alert = document.querySelector('[role="alertdialog"]:not([hidden]):not([data-closed])');
    if (alert) return;
    event.preventDefault();
    if (!event.repeat) {
      keyboardOpen.current = !open;
      toggle();
    }
  });
  useEffect(() => {
    const keydown = (event: KeyboardEvent) => shortcut(event);
    window.addEventListener("keydown", keydown);
    return () => window.removeEventListener("keydown", keydown);
  }, []);
  // A new opening requires confirmation. An already visible thread can keep its
  // draft editable while readiness refreshes. A consent signal immediately clears ready.
  const [thread, setThread] = useState<"unvisited" | "hidden" | "visible">("unvisited");
  if (open && ready && !pending && thread !== "visible") setThread("visible");
  else if ((!open || !ready) && thread === "visible") setThread("hidden");
  const showThread = thread === "visible";
  const wasOpen = useRef(false);
  const focusedHandoff = useRef(0);
  const needsOpeningFocus = useRef(false);
  const restoreDraftCaret = useRef(false);
  const [composer, setComposer] = useState<HTMLTextAreaElement | null>(null);
  const panel = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const surface = panel.current?.closest(".mx-assistant-panel");
    const form = composer?.form;
    const thread = form?.parentElement;
    const heading = thread?.querySelector(".mx-assistant-heading");
    const transcript = thread?.querySelector(".mx-assistant-transcript");
    if (!open || !overlay || !surface || !thread || !form || !heading || !transcript) return;

    const observer = new ResizeObserver(() => {
      if (!getComputedStyle(surface).getPropertyValue("--assistant-draft-max")) {
        surface.removeAttribute("data-short-keyboard");
        return;
      }
      // The transcript can give up its height. The hidden heading keeps its size outside the flex flow.
      const spare = transcript.getBoundingClientRect().height + thread.getBoundingClientRect().bottom
        - form.getBoundingClientRect().bottom - parseFloat(getComputedStyle(form).marginBlockEnd);
      const required = surface.hasAttribute("data-short-keyboard") ? heading.getBoundingClientRect().height : 0;
      surface.toggleAttribute("data-short-keyboard", spare + 0.5 < required);
    });
    for (const element of [surface, form, heading]) observer.observe(element);
    return () => {
      observer.disconnect();
      surface.removeAttribute("data-short-keyboard");
    };
  }, [open, overlay, composer]);
  const lastControl = useRef<HTMLElement>(null);
  const opener = useRef<HTMLElement>(null);
  const wasModal = useRef(overlay);
  const wasReady = useRef(false);
  const wasInsidePanel = useRef(false);
  useEffect(() => {
    function trackFocus(event: FocusEvent) {
      if (open && !overlay && event.target instanceof HTMLElement && event.target !== document.body && !panel.current?.contains(event.target)) {
        wasInsidePanel.current = false;
      }
    }
    document.addEventListener("focusin", trackFocus);
    return () => document.removeEventListener("focusin", trackFocus);
  }, [open, overlay]);
  useLayoutEffect(() => {
    if (open !== wasOpen.current) {
      needsOpeningFocus.current = open;
      restoreDraftCaret.current = open;
      wasInsidePanel.current = false;
      if (open) {
        opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
        if (composer && (!overlay || keyboardOpen.current)) lastControl.current = composer;
      }
    }
    const enteredModal = open && overlay && !wasModal.current;
    const recovered = open && showThread && !wasReady.current && wasInsidePanel.current;
    const withdrawn = open && !ready && !pending && !suspended && wasReady.current && wasInsidePanel.current;
    if (enteredModal || recovered || withdrawn) needsOpeningFocus.current = true;
    const focusComposer = !overlay || enteredModal || recovered || keyboardOpen.current ||
      !window.matchMedia("(pointer: coarse)").matches;
    wasOpen.current = open;
    wasModal.current = overlay;
    wasReady.current = showThread;
    if (!ready && !pending && !suspended) lastControl.current = null;
    if (!open || searchOpen) return;
    if (handoff && handoff.sequence !== focusedHandoff.current && showThread) {
      const target = overlay && handoff.touch
        ? panel.current?.querySelector<HTMLElement>("[data-assistant-dismiss]")
        : composer;
      if (focusAssistantControl(target)) {
        focusedHandoff.current = handoff.sequence;
        needsOpeningFocus.current = false;
        keyboardOpen.current = false;
        return;
      }
    }
    const active = document.activeElement;
    if (showThread && active && active !== document.body) wasInsidePanel.current = Boolean(panel.current?.contains(active));
    // An explicit open can precede the lazy composer. A non-modal panel leaves background focus alone.
    if (!needsOpeningFocus.current) {
      if (active instanceof HTMLElement && active !== document.body && canFocusAssistantControl(active)) return;
      // Tab can legitimately leave the dock while readiness is being checked.
      if (!overlay && !showThread && !pending) return;
    }
    // The lazy thread can mount its Close button one render before its composer ref arrives.
    if (focusComposer && showThread && !composer && (keyboardOpen.current || needsOpeningFocus.current)) return;
    const focusPanel = () => {
      const dismiss = panel.current?.querySelectorAll<HTMLElement>("[data-assistant-dismiss]") ?? [];
      const focused = focusComposer
        ? focusAssistantControl(lastControl.current, composer, ...dismiss)
        : focusAssistantControl(...dismiss);
      if (focused && showThread) keyboardOpen.current = false;
      if (!focused) return false;
      if (restoreDraftCaret.current && composer && document.activeElement === composer) {
        composer.setSelectionRange(composer.value.length, composer.value.length);
        restoreDraftCaret.current = false;
      }
      needsOpeningFocus.current = false;
      return true;
    };
    if (!focusPanel() && needsOpeningFocus.current) {
      const frame = requestAnimationFrame(() => {
        if (needsOpeningFocus.current) focusPanel();
      });
      return () => cancelAnimationFrame(frame);
    }
    if (!showThread && !overlay) needsOpeningFocus.current = false;
  }, [open, overlay, pending, ready, suspended, searchOpen, composer, showThread, handoff]);
  if (thread === "unvisited" && !open) return null;
  const settingsIssue = code === "assistant_disabled" || code === "assistant_consent_required" ||
    code === "provider_auth_failed" || code === "provider_not_configured";
  return <WorkspacePersistentSheet open={open} modal={overlay} onClose={() => { if (!searchOpen) close(); }}
    className={panelClass} backdropClassName="[-webkit-backdrop-filter:none] [backdrop-filter:none]"
    label={ASSISTANT_NAME} initialFocus={false} finalFocus={() => {
      if (consumeCitationDismissal()) return false;
      const active = document.activeElement;
      if (active && active !== document.body && !panel.current?.contains(active)) return false;
      return opener.current?.isConnected && !opener.current.matches(":disabled, body")
        ? opener.current : document.querySelector<HTMLElement>("[data-assistant-trigger]");
    }}>
    <CitationReturnFocus.Provider value={(source, touch) => touch && overlay
      ? panel.current?.querySelector<HTMLElement>("[data-assistant-dismiss]") ?? source
      : source}>
    <div className={assistantThreadClass} ref={panel}>
      {(ready || pending || suspended) && thread !== "unvisited" && <div className={assistantThreadClass} hidden={!showThread}
        onFocusCapture={event => {
        if (event.target instanceof HTMLElement) {
          lastControl.current = event.target;
          wasInsidePanel.current = true;
        }
      }}><Sidebar {...{ page, scopeLabel }} checking={showThread && pending} composerRef={setComposer} /></div>}
      {!showThread && <>
        <div className={assistantHeadingClass}><strong><span className={assistantSparkClass} aria-hidden="true">✦</span>{ASSISTANT_NAME}</strong>
          <Button variant="ghost" size="icon" tabIndex={0} data-assistant-dismiss onClick={close} aria-label={t("关闭侧栏","Close sidebar")}><X size={20} aria-hidden="true" /></Button></div>
        <div className="mx-assistant-opening px-(--assistant-inline) py-4 leading-[1.57]">
          <p><StatusMessage className="" message={pending ? t("正在检查连接…","Checking connection…") : settingsIssue
            ? errorLabel(code ?? "assistant_unavailable", t) : t("暂时无法检查连接。", "Could not check the connection.")} /></p>
          {!pending && (settingsIssue
            ? <Link tabIndex={0} href="/settings?tab=assistant" prefetch={false} onClick={close} className={textLinkClass}>{t("打开设置","Open Settings")}</Link>
            : <Button tabIndex={0} variant="secondary" onClick={retryStatus}>{t("重试", "Retry")}</Button>)}
        </div>
      </>}
    </div>
    </CitationReturnFocus.Provider>
  </WorkspacePersistentSheet>;
}
