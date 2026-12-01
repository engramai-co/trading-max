"use client";

import { createContext, useCallback, useEffect, useEffectEvent, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from "react";
import { Dialog, DialogClose, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { AlertDialog, AlertDialogClose, AlertDialogContent, AlertDialogTitle } from "@/components/ui/alert-dialog";
import { Sheet, SheetClose, SheetContent, SheetOverlay, SheetPortal, SheetSurface, SheetTitle } from "@/components/ui/sheet";
import { CloseButton } from "@/components/ui/button";
import { useLocale } from "@/components/locale-provider";
import { cn } from "@/lib/utils";
import { isImeComposing } from "./shortcut-platform";

type PopupProps = React.ComponentProps<typeof DialogContent>;
type DismissEvent = { event: Event; cancel: () => void };

export type OverlayProps = {
  open: boolean;
  onClose: () => void;
  title: ReactNode;
  children: ReactNode;
  width?: number | string;
  className?: string;
  headerClassName?: string;
  bodyClassName?: string;
  closeClassName?: string;
  headerActions?: ReactNode;
  closeLabel?: string;
  closeRef?: React.Ref<HTMLButtonElement>;
  hideClose?: boolean;
  preventDismiss?: boolean;
  preventOutsideDismiss?: boolean;
  onClosed?: () => void;
  initialFocus?: PopupProps["initialFocus"];
  finalFocus?: PopupProps["finalFocus"];
  fullscreen?: boolean;
  modal?: boolean;
};

const OPEN_DIALOG_SELECTOR =
  '[role="dialog"]:not([data-slot="toast"]):not([hidden]):not([data-closed]), [role="alertdialog"]:not([data-slot="toast"]):not([hidden]):not([data-closed]), [aria-modal="true"]:not([hidden]):not([data-closed])';

/** True while any modal or dialog-role overlay is open and visible. */
export function hasOpenDialog() {
  return Boolean(document.querySelector(OPEN_DIALOG_SELECTOR));
}

export const OverlayPopupContainer = createContext<RefObject<HTMLDivElement | null> | undefined>(undefined);

export function WorkspaceDialog(props: OverlayProps) {
  return <Overlay {...props} kind="dialog" />;
}

export function WorkspaceAlertDialog(props: OverlayProps) {
  return <Overlay {...props} kind="alert" />;
}

export function WorkspaceSheet(props: OverlayProps) {
  return <Overlay {...props} kind="sheet" />;
}

type DrawerModule = typeof import("./overlay-drawer");
let drawerModule: DrawerModule | undefined;
let drawerRequest: Promise<DrawerModule | null> | undefined;

export function preloadWorkspaceDrawer() {
  drawerRequest ??= import(/* webpackFetchPriority: "low" */ "./overlay-drawer").then(loaded => {
    drawerModule = loaded;
    return loaded;
  }, () => {
    drawerRequest = undefined;
    return null;
  });
  return drawerRequest;
}

export function hasWorkspaceDrawer() {
  return drawerModule !== undefined;
}

export function requestWorkspaceDrawer({ opener, onReady, onCancel }: {
  opener?: HTMLElement | null;
  onReady: (loaded: DrawerModule | null) => void;
  onCancel: () => void;
}) {
  const lifetime = new AbortController();
  const { signal } = lifetime;
  const url = window.location.href;
  const cancel = () => {
    lifetime.abort();
    onCancel();
  };
  const outside = (event: Event) => {
    if (!opener || !event.composedPath().includes(opener)) cancel();
  };
  document.addEventListener("pointerdown", outside, { capture: true, signal });
  document.addEventListener("click", event => {
    // Pointer activations are handled on pointerdown. Include keyboard activation.
    if (event.detail === 0) outside(event);
  }, { capture: true, signal });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !isImeComposing(event)) cancel();
  }, { capture: true, signal });
  window.addEventListener("popstate", cancel, { signal });
  window.addEventListener("pagehide", cancel, { signal });
  void preloadWorkspaceDrawer().then(loaded => {
    if (signal.aborted) return;
    if (window.location.href !== url || (opener && !opener.isConnected)) {
      cancel();
      return;
    }
    lifetime.abort();
    onReady(loaded);
  });
  return () => lifetime.abort();
}

export function scheduleWorkspaceDrawerPreload() {
  if (typeof window.requestIdleCallback === "function") {
    const id = window.requestIdleCallback(preloadWorkspaceDrawer, { timeout: 1_000 });
    return () => window.cancelIdleCallback(id);
  }
  const id = window.setTimeout(preloadWorkspaceDrawer, 150);
  return () => window.clearTimeout(id);
}

export const readingDrawerLayoutClass = "bottom-[max(var(--tm-keyboard-inset,0px),var(--shell-dock-clearance,0px))] max-h-[min(60dvh,var(--tm-drawer-available,100dvh))]";

export function WorkspaceDrawer({ animateInitialOpen = false, drawerClassName, onPendingCancel, onLoadSettled, ...props }: OverlayProps & {
  animateInitialOpen?: boolean;
  drawerClassName?: string;
  onPendingCancel?: () => void;
  onLoadSettled?: (loaded: boolean) => void;
}) {
  const [loaded, setLoaded] = useState<DrawerModule | null | undefined>(() => drawerModule);
  const [canOpen, setCanOpen] = useState(false);
  const cancelPending = useEffectEvent(() => (onPendingCancel ?? props.onClose)());
  useLayoutEffect(() => {
    if (!props.open || loaded !== undefined) return;
    return requestWorkspaceDrawer({ onReady: setLoaded, onCancel: cancelPending });
  }, [loaded, props.open]);
  useLayoutEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- Commit the real drawer closed so Base UI can animate it open before the next paint.
    if (animateInitialOpen && loaded) setCanOpen(true);
  }, [animateInitialOpen, loaded]);
  useLayoutEffect(() => {
    if (props.open && loaded !== undefined) onLoadSettled?.(loaded !== null);
  }, [loaded, onLoadSettled, props.open]);

  if (loaded === undefined) return null;
  const Surface = loaded?.default ?? WorkspaceDialog;
  return <Surface {...props} open={props.open && (!animateInitialOpen || canOpen || loaded === null)}
    className={cn(props.className, loaded && drawerClassName)} />;
}

/** Keep one sheet subtree while its role changes between a dock and a modal. */
export function WorkspacePersistentSheet({
  open, modal, onClose, label, children, finalFocus, initialFocus, className, backdropClassName,
}: {
  open: boolean; modal: boolean; onClose: () => void; label: string;
  children: ReactNode; finalFocus: PopupProps["finalFocus"]; initialFocus: PopupProps["initialFocus"];
  className?: string; backdropClassName?: string;
}) {
  const popup = useRef<HTMLDivElement>(null);
  const keyboardFill = useRef<HTMLDivElement>(null);
  // The portal mounts the surface after this component's first effects run, so track its mounting.
  const [mounted, setMounted] = useState(false);
  const surfaceRef = useCallback((element: HTMLDivElement | null) => {
    popup.current = element;
    setMounted(element !== null);
  }, []);
  useEffect(() => {
    const node = popup.current;
    const fill = keyboardFill.current;
    const viewport = window.visualViewport;
    if (!open || !modal || !mounted || !node || !fill || !viewport) return;
    // iOS keeps the layout viewport when the keyboard opens and pans the visible area instead.
    // Pin the sheet to the visible area above the keyboard. The fill paints the sheet
    // colour behind the translucent keyboard.
    const targets = [node, fill];
    const properties = ["--assistant-viewport-top", "--assistant-viewport-height", "--assistant-keyboard-cover"];
    function release() {
      for (const target of targets) {
        for (const property of properties) target.style.removeProperty(property);
        delete target.dataset.keyboard;
      }
    }
    function size() {
      if (!viewport) return;
      const cover = Math.round(window.innerHeight - viewport.height);
      // Pinch zoom also shrinks the visual viewport; the sheet keeps its layout then.
      if (Math.abs(viewport.scale - 1) > 0.01 || cover <= 1) {
        release();
        return;
      }
      for (const target of targets) {
        target.style.setProperty("--assistant-viewport-top", Math.round(viewport.offsetTop) + "px");
        target.style.setProperty("--assistant-viewport-height", Math.round(viewport.height) + "px");
        target.style.setProperty("--assistant-keyboard-cover", cover + "px");
        target.dataset.keyboard = "";
      }
    }
    size();
    viewport.addEventListener("resize", size);
    viewport.addEventListener("scroll", size);
    return () => {
      viewport.removeEventListener("resize", size);
      viewport.removeEventListener("scroll", size);
      release();
    };
  }, [open, modal, mounted]);
  return <Sheet open={open} modal={modal} disablePointerDismissal onOpenChange={(next, {event, cancel}) => {
    if (next) return;
    if (event instanceof KeyboardEvent && (event.defaultPrevented || isImeComposing(event)
      || (!modal && !popup.current?.contains(document.activeElement)))) {
      cancel();
      return;
    }
    onClose();
  }}>
    <SheetPortal keepMounted className="print:hidden">
      {modal && <SheetOverlay className={cn("mx-assistant-backdrop", backdropClassName)} />}
      <SheetSurface ref={surfaceRef} id="mx-assistant-panel" className={cn("mx-assistant-panel", className)}
        role={modal ? "dialog" : "complementary"} aria-modal={modal || undefined} aria-label={label}
        initialFocus={initialFocus} finalFocus={finalFocus}>
        <OverlayPopupContainer.Provider value={popup}>{children}</OverlayPopupContainer.Provider>
      </SheetSurface>
      <div ref={keyboardFill} className={[
        "mx-assistant-keyboard-fill hidden",
        "dock-viewport:data-keyboard:fixed dock-viewport:data-keyboard:[inset-inline:0] dock-viewport:data-keyboard:block",
        "dock-viewport:data-keyboard:[inset-block-start:calc(var(--assistant-viewport-top)+var(--assistant-viewport-height))]",
        "dock-viewport:data-keyboard:[block-size:var(--assistant-keyboard-cover)] dock-viewport:data-keyboard:z-(--z-dialog)",
        "dock-viewport:data-keyboard:pointer-events-none dock-viewport:data-keyboard:bg-card",
      ].join(" ")} aria-hidden="true" />
    </SheetPortal>
  </Sheet>;
}

export function useOverlaySurface({
  open, onClose, title, children, width, className, headerClassName, bodyClassName,
  closeClassName, headerActions, closeLabel, closeRef, hideClose, preventDismiss, preventOutsideDismiss,
  onClosed, initialFocus, finalFocus, modal = true,
}: OverlayProps, Title: typeof DialogTitle, Close: typeof DialogClose) {
  const { locale } = useLocale();
  const popup = useRef<HTMLDivElement>(null);
  const change = (nextOpen: boolean, details: DismissEvent) => {
    if (nextOpen) return;
    const event = details.event;
    if (preventDismiss || (event instanceof KeyboardEvent && (event.defaultPrevented || isImeComposing(event)))) {
      details.cancel();
      return;
    }
    onClose();
  };
  const complete = (nextOpen: boolean) => { if (!nextOpen) onClosed?.(); };
  const state = { open, onOpenChange: change, onOpenChangeComplete: complete };
  const focus: PopupProps["initialFocus"] = initialFocus ?? ((interaction) => {
    const target = popup.current?.querySelector<HTMLElement>("[data-autofocus]:not(:disabled)");
    if (target) return target;
    if (interaction === "touch") return popup.current?.querySelector<HTMLElement>("[data-overlay-close]") ?? true;
    return true;
  });
  const dismissOutside = preventDismiss || preventOutsideDismiss;
  const surface = {
    ref: popup, className, initialFocus: focus, finalFocus, "aria-modal": modal || undefined,
    style: width === undefined ? undefined : { "--tm-overlay-width": typeof width === "number" ? `${width}px` : width } as CSSProperties,
  };
  const heading = <>
    <div data-slot="dialog-header" className={cn(
      "tm-overlay-header flex flex-none items-center justify-between min-w-0 gap-2",
      "p-[var(--tm-overlay-padding,16px)] pe-[calc(var(--tm-overlay-padding,16px)-5px)] [&.sr-only]:p-0",
      headerClassName,
    )}>
      <Title className="tm-overlay-title m-0 min-w-0 wrap-anywhere">{title}</Title>
      {headerActions}
      {!hideClose && <Close
        disabled={preventDismiss}
        ref={closeRef}
        render={<CloseButton data-overlay-close="" className={cn("ms-auto", closeClassName)} aria-label={closeLabel ?? (locale === "zh" ? "关闭" : "Close")} />}
      />}
    </div>
    <div className={cn("tm-overlay-body min-h-0 overflow-auto overscroll-contain px-[var(--tm-overlay-padding,16px)] pb-[var(--tm-overlay-padding,16px)]", bodyClassName)}>
      <OverlayPopupContainer.Provider value={popup}>{children}</OverlayPopupContainer.Provider>
    </div>
  </>;
  return { state, surface, heading, dismissOutside };
}

function Overlay({ kind, fullscreen, modal = true, ...props }: OverlayProps & { kind: "dialog" | "alert" | "sheet" }) {
  const Title = { dialog: DialogTitle, alert: AlertDialogTitle, sheet: SheetTitle }[kind];
  const Close = { dialog: DialogClose, alert: AlertDialogClose, sheet: SheetClose }[kind];
  const { state, surface, heading, dismissOutside } = useOverlaySurface({ ...props, modal }, Title, Close);
  switch (kind) {
    case "sheet":
      return <Sheet {...state} modal={modal} disablePointerDismissal={dismissOutside}>
        <SheetContent {...surface} showBackdrop={modal} showCloseButton={false}>{heading}</SheetContent>
      </Sheet>;
    case "alert":
      return <AlertDialog {...state}>
        <AlertDialogContent {...surface}>{heading}</AlertDialogContent>
      </AlertDialog>;
    case "dialog":
      return <Dialog {...state} disablePointerDismissal={dismissOutside}>
        <DialogContent {...surface} showCloseButton={false} data-fullscreen={fullscreen || undefined}>{heading}</DialogContent>
      </Dialog>;
  }
}
