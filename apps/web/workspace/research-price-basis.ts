import type { ResearchLensSnapshot } from "@/lib/types";
import { numeric } from "@/lib/numeric";
import { quoteAmount, quoteUnit } from "./financial-values";

type Session = { date: string; open: string; close: string };

type Quote = {
  price?: number | null;
  currency?: string | null;
  change?: number | null;
  changePct?: number | null;
  asOf?: string | null;
  delayMinutes?: number | null;
  listing?: string | null;
  schedule?: { sessions?: Session[] | null; until?: string | null } | null;
};

type Position = {
  held?: boolean;
  brokerPrice?: number | null;
  brokerPriceCurrency?: string | null;
  brokerAsOf?: string | null;
  brokerListing?: string | null;
};

export type PriceTime =
  | { kind: "close"; date: string; stale: boolean }
  | { kind: "time"; asOf: string; stale: boolean; delayMinutes: number | null };

export type PriceBasis = {
  source: "broker" | "quote";
  price: number | null;
  currency: string | null;
  change: number | null;
  changePct: number | null;
  time: PriceTime | null;
};

export type ResearchPrice = {
  source: "broker" | "quote";
  price: number | null;
  currency: string | null;
  asOf: string | null;
};

const SESSION_DATE = /^\d{4}-\d{2}-\d{2}$/;
const MINUTE = 60_000;
const LATE_MINUTES = 15;
const BROKER_LATE_MINUTES = 30;

type Scheduled = { date: string; open: number; close: number };
type Calendar = { sessions: Scheduled[]; until: number };

function validInstant(value: string | null | undefined) {
  if (!value) return null;
  const instant = new Date(value);
  return Number.isNaN(instant.valueOf()) ? null : instant;
}

function calendar(quote: Quote | undefined): Calendar | null {
  const sessions = (quote?.schedule?.sessions ?? [])
    .map((s) => ({ date: s.date, open: Date.parse(s.open), close: Date.parse(s.close) }))
    .filter((s) => s.open < s.close)
    .sort((a, b) => a.open - b.open);
  if (!sessions.length) return null;
  const last = sessions[sessions.length - 1].close;
  const until = Date.parse(quote?.schedule?.until ?? "");
  return { sessions, until: until > last ? until : last };
}

function sessionOf({ sessions, until }: Calendar, instant: Date) {
  const time = instant.valueOf();
  if (time < sessions[0].open || time >= until) return -1;
  return sessions.findLastIndex((s) => s.open <= time);
}

export function completedSession(quote: Quote | undefined, now: Date) {
  const known = calendar(quote);
  const time = now.valueOf();
  return {
    date: known?.sessions.findLast((session) => session.close <= time)?.date,
    covered: known != null && time < known.until,
  };
}

function quoteObservation(asOf: string, known: Calendar | null) {
  if (SESSION_DATE.test(asOf)) {
    const index = known?.sessions.findIndex((s) => s.date === asOf) ?? -1;
    return { kind: "close", index, date: asOf } as const;
  }
  const instant = validInstant(asOf);
  if (!instant) return null;
  const index = known ? sessionOf(known, instant) : -1;
  const session = known?.sessions[index];
  return session && instant.valueOf() >= session.close
    ? { kind: "close", index, date: session.date } as const
    : { kind: "time", index, instant } as const;
}

export function quoteObservedAt(quote: Quote | undefined, asOf: string | null) {
  if (asOf && SESSION_DATE.test(asOf)) {
    const session = calendar(quote)?.sessions.find((session) => session.date === asOf);
    if (session) return session.close;
  }
  return validInstant(asOf)?.valueOf() ?? null;
}

export function scheduleExpired(quote: Quote | undefined, now: Date) {
  const known = calendar(quote);
  return known != null && now.valueOf() >= known.until;
}

export function sessionsMissed(quote: Quote | undefined, lastClose: string, asOf: string) {
  const known = calendar(quote);
  const observation = quoteObservation(asOf, known);
  const reference = observation?.kind === "close" ? observation.date
    : observation && known?.sessions[observation.index]?.date;
  if (known && reference) return known.sessions.filter((s) => s.date > lastClose && s.date <= reference).length;
  let missed = 0;
  const end = Date.parse(asOf.slice(0, 10) + "T00:00:00Z");
  for (let day = Date.parse(lastClose + "T00:00:00Z") + 86_400_000; day <= end; day += 86_400_000)
    if (new Date(day).getUTCDay() % 6 !== 0) missed++;
  return missed;
}

export function inSession(quote: Quote | undefined, now: Date) {
  const known = calendar(quote);
  const time = now.valueOf();
  return Boolean(
    known && time < known.until && known.sessions.some((s) => s.open <= time && time < s.close),
  );
}

export function quoteTime(quote: Quote, now: Date): PriceTime | null {
  const { asOf } = quote;
  if (!asOf) return null;
  const known = calendar(quote);
  const observation = quoteObservation(asOf, known);
  if (!observation) return null;
  const delayMinutes = quote.delayMinutes ?? null;
  const lateAfter = ((delayMinutes ?? 0) + LATE_MINUTES) * MINUTE;
  const expired = known != null && now.valueOf() >= known.until;
  if (observation.kind === "close") {
    const { date, index } = observation;
    const next = known?.sessions[index + 1];
    const stale = known != null &&
      (expired || index < 0 || (next != null && now.valueOf() >= next.open + lateAfter));
    return { kind: "close", date, stale };
  }
  const stale = known != null && (expired || now.valueOf() - observation.instant.valueOf() > lateAfter);
  return { kind: "time", asOf, stale, delayMinutes };
}

export function previousClose(quote: Quote, brokerAsOf: string | null | undefined) {
  const broker = validInstant(brokerAsOf);
  const known = calendar(quote);
  if (quote.price == null || !quote.asOf || !broker || !known) return null;
  const observation = quoteObservation(quote.asOf, known);
  if (!observation) return null;
  const brokerSession = sessionOf(known, broker);
  const quoteSession = observation.index;
  if (brokerSession < 0 || quoteSession < 0) return null;
  if (quoteSession === brokerSession)
    return quote.change != null ? quote.price - quote.change : null;
  return quoteSession === brokerSession - 1 && observation.kind === "close" ? quote.price : null;
}

export function brokerPriceLate(quote: Quote | undefined, asOf: Date, now: Date) {
  const known = calendar(quote);
  if (!known) return false;
  const time = now.valueOf();
  if (time >= known.until) return true;
  const margin = BROKER_LATE_MINUTES * MINUTE;
  if (known.sessions.some((s) => s.open <= time && time < s.close))
    return time - asOf.valueOf() > margin;
  const closed = known.sessions.findLast((s) => s.close <= time);
  return closed != null && asOf.valueOf() < closed.close - margin;
}

export function lensFallback(lens: {
  market?: ResearchLensSnapshot["market"];
  technical?: Quote | null;
  valuation?: Pick<NonNullable<ResearchLensSnapshot["valuation"]>, "spot" | "currency" | "spotAsOf"> | null;
} | undefined): Quote | undefined {
  const market = lens?.market;
  const valuation = lens?.valuation;
  const candidates = [
    { price: numeric(market?.spot), currency: typeof market?.currency === "string" ? market.currency : null,
      asOf: typeof market?.asOf === "string" ? market.asOf : null },
    lens?.technical,
    valuation && { price: valuation.spot, currency: valuation.currency, asOf: valuation.spotAsOf ?? null },
  ];
  return candidates.find((row): row is NonNullable<typeof row> =>
    row != null && quoteAmount(row.price, row.currency) != null);
}

export function basisPrice(
  position: Position | undefined,
  quote: Quote | undefined,
  fallback?: Quote | null,
): ResearchPrice {
  const brokerPrice = position?.held ? position.brokerPrice : null;
  const sameListing =
    Boolean(quote?.listing) &&
    position?.brokerListing === quote?.listing &&
    Boolean(quote?.currency) &&
    position?.brokerPriceCurrency === quote?.currency;
  if (brokerPrice != null && brokerPrice > 0 && sameListing) {
    return {
      source: "broker",
      price: quoteAmount(brokerPrice, position?.brokerPriceCurrency),
      currency: quoteUnit(position?.brokerPriceCurrency).currency,
      asOf: position?.brokerAsOf ?? null,
    };
  }
  const observation = quoteAmount(quote?.price, quote?.currency) != null ? quote : fallback;
  return {
    source: "quote",
    price: quoteAmount(observation?.price, observation?.currency),
    currency: quoteUnit(observation?.currency ?? quote?.currency).currency || null,
    asOf: observation?.asOf ?? null,
  };
}

export function priceBasis(
  position: Position | undefined,
  quote: Quote | undefined,
  fallback: Quote | null | undefined,
  now: Date,
): PriceBasis {
  const research = quote ?? {};
  const { source, price, currency, asOf } = basisPrice(position, quote, fallback);
  if (source === "broker" && price != null) {
    const reference = quoteAmount(previousClose(research, position?.brokerAsOf), research.currency);
    const change = reference ? price - reference : null;
    const asOf = validInstant(position?.brokerAsOf);
    return {
      source: "broker",
      price,
      currency,
      change,
      changePct: change != null && reference ? change / reference : null,
      time:
        asOf && position?.brokerAsOf
          ? {
              kind: "time",
              asOf: position.brokerAsOf,
              stale: brokerPriceLate(research, asOf, now),
              delayMinutes: null,
            }
          : null,
    };
  }
  const hasQuote = quoteAmount(research.price, research.currency) != null;
  return {
    source: "quote",
    price,
    currency,
    change: hasQuote ? quoteAmount(research.change, research.currency) : null,
    changePct: hasQuote ? research.changePct ?? null : null,
    time: price == null ? null : quoteTime({ schedule: research.schedule, asOf, delayMinutes: hasQuote ? research.delayMinutes : null }, now),
  };
}
