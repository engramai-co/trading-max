import { createContext, type RefObject } from "react";

export const CitationReturnFocus = createContext<(source: HTMLElement | null, touch: boolean) => HTMLElement | null>(source => source);

export type ReadingAnchorSnapshot = {
  node: HTMLElement;
  top: number;
};

export function canFocusAssistantControl(control: HTMLElement | null | undefined): control is HTMLElement {
  return Boolean(control?.isConnected && !control.matches(":disabled") && !control.closest("[hidden], [inert], [aria-hidden=true]") &&
    control.getClientRects().length && getComputedStyle(control).visibility === "visible");
}

export function isControlVisibleInContainer(
  control: HTMLElement,
  container?: HTMLElement | null,
): boolean {
  const rect = control.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  const viewportHeight =
    typeof window !== "undefined" && window.innerHeight > 0 ? window.innerHeight : Infinity;
  const containerRect = container?.getBoundingClientRect();
  const hasContainerBox = Boolean(containerRect && containerRect.height > 0);
  const topBound = hasContainerBox ? Math.max(0, containerRect!.top) : 0;
  const bottomBound = hasContainerBox ? Math.min(viewportHeight, containerRect!.bottom) : viewportHeight;
  return rect.top >= topBound - 1 && rect.bottom <= bottomBound + 1;
}

export function scrollControlIntoContainer(
  control: HTMLElement,
  container: HTMLElement | null | undefined,
) {
  if (!container) return;
  const cRect = container.getBoundingClientRect();
  const tRect = control.getBoundingClientRect();
  if (cRect.height <= 0 || tRect.height <= 0) return;
  if (tRect.top < cRect.top) {
    container.scrollTop += tRect.top - cRect.top - 12;
  } else if (tRect.bottom > cRect.bottom) {
    container.scrollTop += tRect.bottom - cRect.bottom + 12;
  }
}

export function focusAssistantControl(...candidates: (HTMLElement | null | undefined)[]) {
  for (const control of candidates) {
    if (!canFocusAssistantControl(control)) continue;
    if (document.activeElement !== control) control.focus({preventScroll:true});
    if (document.activeElement === control) return true;
  }
  return false;
}

export function focusTranscriptOnJump(
  viewport: HTMLElement | null,
  pendingAnchor: RefObject<ReadingAnchorSnapshot | "bottom" | null>,
) {
  if (pendingAnchor.current !== "bottom") pendingAnchor.current = null;
  focusAssistantControl(viewport);
}

export function handoffRetryFocus(
  statusNode: HTMLElement | null | undefined,
  composerNode: HTMLElement | null | undefined,
  scrollContainer?: HTMLElement | null,
) {
  if (canFocusAssistantControl(statusNode)) {
    if (scrollContainer && !isControlVisibleInContainer(statusNode, scrollContainer)) {
      scrollControlIntoContainer(statusNode, scrollContainer);
    }
    if (!scrollContainer || isControlVisibleInContainer(statusNode, scrollContainer)) {
      return focusAssistantControl(statusNode, composerNode);
    }
  }
  return focusAssistantControl(composerNode);
}

export function handoffCompletedStatusFocus(
  statusWasFocused: boolean,
  composerNode: HTMLElement | null | undefined,
) {
  if (!statusWasFocused) return false;
  const active = document.activeElement;
  if (active instanceof HTMLElement && active !== document.body && canFocusAssistantControl(active)) {
    return false;
  }
  return focusAssistantControl(composerNode);
}

export function captureReadingAnchor(
  viewport: HTMLElement | null | undefined,
  settlingTurnId: string,
  settlingArticle?: HTMLElement | null,
): ReadingAnchorSnapshot | null {
  if (!viewport) return null;
  const vRect = viewport.getBoundingClientRect();
  if (vRect.height <= 0) return null;
  const items = Array.from(viewport.querySelectorAll<HTMLElement>("[data-exchange-id]"));
  const settlingIndex = items.findIndex(item => item.getAttribute("data-exchange-id") === settlingTurnId);
  if (settlingIndex >= 0) {
    const settlingRect = items[settlingIndex].getBoundingClientRect();
    if (settlingRect.top < vRect.top - 1) {
      for (let i = settlingIndex + 1; i < items.length; i++) {
        const rect = items[i].getBoundingClientRect();
        if (rect.bottom > vRect.top + 1 && rect.top < vRect.bottom - 1) {
          return { node: items[i], top: rect.top };
        }
      }
    }
  }
  if (settlingArticle?.isConnected) {
    const rect = settlingArticle.getBoundingClientRect();
    if (rect.bottom > vRect.top + 1 && rect.top < vRect.bottom - 1) {
      return { node: settlingArticle, top: rect.top };
    }
  }
  for (const item of items) {
    const rect = item.getBoundingClientRect();
    if (rect.bottom > vRect.top + 1 && rect.top < vRect.bottom - 1) {
      return { node: item, top: rect.top };
    }
  }
  return null;
}

export function restoreReadingAnchor(
  viewport: HTMLElement | null | undefined,
  snapshot: ReadingAnchorSnapshot | null,
): number {
  if (!viewport || !snapshot || !snapshot.node.isConnected) return 0;
  const delta = snapshot.node.getBoundingClientRect().top - snapshot.top;
  if (Math.abs(delta) > 0.5) {
    viewport.scrollTop += delta;
    return delta;
  }
  return 0;
}
