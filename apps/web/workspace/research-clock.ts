"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { scheduleExpired } from "./research-price-basis";

type Quote = NonNullable<Parameters<typeof scheduleExpired>[0]> & { timezone?: string | null };

export function watchResearchClock(check: () => void) {
  const timer = window.setInterval(check, 60_000);
  window.addEventListener("focus", check);
  return () => {
    window.clearInterval(timer);
    window.removeEventListener("focus", check);
  };
}

const dateFormats = new Map<string, Intl.DateTimeFormat | null>();

export function exchangeDate(now: Date, timezone?: string | null) {
  const zone = timezone || "UTC";
  if (!dateFormats.has(zone)) {
    let format: Intl.DateTimeFormat | null = null;
    try {
      format = new Intl.DateTimeFormat("en-CA", {
        timeZone: zone,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
      });
    } catch {}
    dateFormats.set(zone, format);
  }
  const format = dateFormats.get(zone);
  if (!format) return now.toISOString().slice(0, 10);
  const parts = Object.fromEntries(format.formatToParts(now).map((part) => [part.type, part.value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
}

export function lensDay(quote: Quote | undefined, now: Date) {
  return { date: exchangeDate(now, quote?.timezone), expired: scheduleExpired(quote, now) };
}

export function lensTurned(
  before: ReturnType<typeof lensDay>,
  after: ReturnType<typeof lensDay>,
) {
  return after.date !== before.date || (after.expired && !before.expired);
}

export function useLensRefresh(ticker: string, quote: Quote | undefined) {
  const client = useQueryClient();
  const [, setTurns] = useState(0);
  useEffect(() => {
    let last = lensDay(quote, new Date());
    return watchResearchClock(() => {
      const next = lensDay(quote, new Date());
      if (lensTurned(last, next)) {
        void client.invalidateQueries({ queryKey: ["workspace-research", ticker] });
        setTurns((turns) => turns + 1);
      }
      last = next;
    });
  }, [client, quote, ticker]);
}
