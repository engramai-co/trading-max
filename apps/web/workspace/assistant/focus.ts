import { createContext } from "react";

export const CitationReturnFocus = createContext<(source: HTMLElement | null, touch: boolean) => HTMLElement | null>(source => source);

export function canFocusAssistantControl(control: HTMLElement | null | undefined): control is HTMLElement {
  return Boolean(control?.isConnected && !control.matches(":disabled") && !control.closest("[hidden], [inert], [aria-hidden=true]") &&
    control.getClientRects().length && getComputedStyle(control).visibility === "visible");
}

export function focusAssistantControl(...candidates: (HTMLElement | null | undefined)[]) {
  for (const control of candidates) {
    if (!canFocusAssistantControl(control)) continue;
    if (document.activeElement !== control) control.focus({preventScroll:true});
    if (document.activeElement === control) return true;
  }
  return false;
}

export function handoffRetryFocus(
  statusNode: HTMLElement | null | undefined,
  composerNode: HTMLElement | null | undefined,
) {
  return focusAssistantControl(statusNode, composerNode);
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
