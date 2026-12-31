"use client";

import { useSyncExternalStore } from "react";

export function altDigitModifier(userAgent: string): "⌥" | "Alt" | null {
  if (/CrOS|Android|Linux/i.test(userAgent)) return null;
  if (/Macintosh|MacIntel|MacPPC|Mac68K|iPhone|iPad|iPod/i.test(userAgent)) return "⌥";
  if (/Windows|Win32|Win64|WinCE/i.test(userAgent)) return "Alt";
  return null;
}

const unchanging = () => () => {};

export function useAltDigitModifier() {
  return useSyncExternalStore(unchanging, () => altDigitModifier(navigator.userAgent), () => null);
}

type KeyboardCompositionEvent = {
  isComposing?: boolean;
  keyCode?: number;
  nativeEvent?: {
    isComposing?: boolean;
    keyCode?: number;
  };
};

export function isImeComposing(event: KeyboardCompositionEvent): boolean {
  const native = event.nativeEvent;
  return Boolean(
    native?.isComposing ||
    event.isComposing ||
    native?.keyCode === 229 ||
    event.keyCode === 229,
  );
}

export function isSearchShortcut(event: KeyboardCompositionEvent & Pick<KeyboardEvent,
  "key" | "ctrlKey" | "metaKey" | "shiftKey" | "altKey" | "defaultPrevented"
>): boolean {
  return !event.defaultPrevented && !event.altKey && !event.shiftKey && event.ctrlKey !== event.metaKey &&
    !isImeComposing(event) && event.key.toLowerCase() === "k";
}
