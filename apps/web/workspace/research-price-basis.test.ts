import { describe, expect, it } from "vitest";
import {
  basisPrice,
  brokerPriceLate,
  inSession,
  lensFallback,
  previousClose,
  priceBasis,
  quoteObservedAt,
  quoteTime,
  scheduleExpired,
  sessionsMissed,
} from "./research-price-basis";

/** Weekday sessions as the API schedules them, without the given holidays. */
function weekdays(
  from: string,
  to: string,
  [open, close]: [string, string],
  holidays: string[] = [],
  earlyCloses: Record<string, string> = {},
) {
  const sessions = [];
  const end = new Date(to + "T00:00:00Z");
  for (const day = new Date(from + "T00:00:00Z"); day <= end; day.setUTCDate(day.getUTCDate() + 1)) {
    const date = day.toISOString().slice(0, 10);
    if (day.getUTCDay() % 6 === 0 || holidays.includes(date)) continue;
    sessions.push({ date, open: `${date}T${open}Z`, close: `${date}T${earlyCloses[date] ?? close}Z` });
  }
  return sessions;
}

// Synthetic NYSE schedule (EST): Thanksgiving closed, the day after closes at 13:00.
const nyse = {
  calendar: "XNYS",
  sessions: weekdays("2026-11-02", "2026-12-04", ["14:30:00", "21:00:00"], ["2026-11-26"], {
    "2026-11-27": "18:00:00",
  }),
  until: "2026-12-07T14:30:00Z",
};
// Synthetic LSE schedule (BST): the summer bank holiday closed.
const lse = {
  calendar: "XLON",
  sessions: weekdays("2026-08-17", "2026-09-11", ["07:00:00", "15:30:00"], ["2026-08-31"]),
  until: "2026-09-14T07:00:00Z",
};
// The NYSE schedule as the API builds it on Wednesday 4 November: it lists
// sessions up to Friday 13 November and stops covering at Monday's open.
const builtWednesday = {
  calendar: "XNYS",
  sessions: [
    ...weekdays("2026-10-21", "2026-10-30", ["13:30:00", "20:00:00"]),
    ...weekdays("2026-11-02", "2026-11-13", ["14:30:00", "21:00:00"]),
  ],
  until: "2026-11-16T14:30:00Z",
};

// Synthetic NYSE quote: Tuesday's close, read on Wednesday.
const close = {
  price: 214.01,
  currency: "USD",
  change: 17.76,
  changePct: 0.0905,
  asOf: "2026-11-03T21:00:03Z",
  delayMinutes: 20,
  listing: "US:SYNT",
  schedule: nyse,
};
describe("ordering quote observations", () => {
  it("uses the early session close and preserves precise intraday or extended-hours times", () => {
    expect(quoteObservedAt(close, "2026-11-27")).toBe(Date.parse("2026-11-27T18:00:00Z"));
    expect(quoteObservedAt(close, "2026-11-27T18:05:00Z")).toBe(Date.parse("2026-11-27T18:05:00Z"));
  });
});

const held = {
  held: true,
  brokerPrice: 194.37,
  brokerPriceCurrency: "USD",
  brokerAsOf: "2026-11-04T15:50:01Z",
  brokerListing: "US:SYNT",
};
const fundClose = {
  ...close,
  price: 96,
  change: -4,
  changePct: -0.04,
  asOf: "2026-11-13",
  delayMinutes: null,
};

describe("research price basis", () => {
  it("selects each fallback with its own unit and date, passing over unpriced or unitless records", () => {
    const market = { spot: 88, currency: "EUR", asOf: "2026-02-05" };
    const technical = { price: 3100, currency: "GBp", asOf: "2026-02-03" };
    const valuation = { spot: 29, currency: "USD", spotAsOf: "2026-01-30", asOf: "2026-02-04" };
    expect(lensFallback({ market, technical, valuation })).toEqual({ price: 88, currency: "EUR", asOf: market.asOf });
    expect(lensFallback({ market: { ...market, spot: null }, technical, valuation })).toEqual(technical);
    expect(lensFallback({ market: { ...market, currency: "" }, technical: { ...technical, currency: "" }, valuation }))
      .toEqual({ price: 29, currency: "USD", asOf: valuation.spotAsOf });
    expect(lensFallback({ valuation: { ...valuation, spotAsOf: null } })?.asOf).toBeNull();
    expect(lensFallback({ technical: { ...technical, currency: "" } })).toBeUndefined();
  });

  it("uses the fallback observation’s unit and clock without a change from the missing quote", () => {
    const absent = { ...close, price: null, currency: "GBP" };
    const fallback = { price: 3100, currency: "GBp", asOf: "2026-02-03" };
    const now = new Date("2026-11-04T16:00:00Z");
    expect(priceBasis(undefined, absent, fallback, now)).toMatchObject({ price: 31, currency: "GBP",
      change: null, changePct: null, time: { kind: "close", date: fallback.asOf } });
    expect(priceBasis(undefined, absent, { ...fallback, currency: "" }, now)).toMatchObject({ price: null, time: null });
  });

  it("prices a held security like the holdings page and measures today from the last close", () => {
    const basis = priceBasis(held, close, null, new Date("2026-11-04T16:00:00Z"));
    expect(basis.source).toBe("broker");
    expect(basis.price).toBe(194.37);
    expect(basis.change).toBeCloseTo(194.37 - 214.01, 6);
    expect(basis.changePct).toBeCloseTo(194.37 / 214.01 - 1, 6);
    expect(basis.time).toEqual({
      kind: "time",
      asOf: "2026-11-04T15:50:01Z",
      stale: false,
      delayMinutes: null,
    });
  });

  it("marks a broker price late during the session", () => {
    const late = priceBasis(held, close, null, new Date("2026-11-04T17:00:00Z"));
    expect(late.time).toMatchObject({ kind: "time", stale: true });
  });

  it("uses the broker price only for the research quote's listing", () => {
    expect(basisPrice(held, close)).toMatchObject({ source: "broker", price: 194.37, currency: "USD" });
    // A London line in dollars, or a .L alias the API collapses: same currency, another listing.
    const london = { ...held, brokerPrice: 191.2, brokerListing: "LSE:SYNT" };
    expect(basisPrice(london, close)).toEqual({
      source: "quote",
      price: 214.01,
      currency: "USD",
      asOf: close.asOf,
    });
    const header = priceBasis(london, close, null, new Date("2026-11-04T16:00:00Z"));
    expect(header).toMatchObject({ source: "quote", price: 214.01, change: 17.76 });
    // Several lines under one ticker name neither a listing nor a price.
    const several = {
      held: true,
      brokerPrice: null,
      brokerPriceCurrency: null,
      brokerAsOf: null,
      brokerListing: null,
    };
    expect(basisPrice(several, close)).toMatchObject({ source: "quote", price: 214.01 });
    // A line or quote whose market is unknown cannot confirm the listing.
    expect(basisPrice({ ...held, brokerListing: null }, close)).toMatchObject({ source: "quote" });
    expect(basisPrice(held, { ...close, listing: null })).toMatchObject({ source: "quote" });
    expect(basisPrice(held, undefined, { price: 210, currency: "USD" })).toMatchObject({ source: "quote", price: 210 });
  });

  it("keeps the research basis when the broker line trades in another currency", () => {
    const other = { ...held, brokerPrice: 152.4, brokerPriceCurrency: "GBP" };
    expect(basisPrice(other, close)).toEqual({
      source: "quote",
      price: 214.01,
      currency: "USD",
      asOf: close.asOf,
    });
  });

  it("quotes a London line in pounds, like the research quote", () => {
    // The API reports a 9,500p broker price as £95.00 on the LSE listing.
    const quote = { ...close, price: 96.1, currency: "GBP", listing: "LSE:SYNT", schedule: lse };
    const line = {
      held: true,
      brokerPrice: 95,
      brokerPriceCurrency: "GBP",
      brokerAsOf: "2026-09-01T10:20:00Z",
      brokerListing: "LSE:SYNT",
    };
    expect(basisPrice(line, quote)).toEqual({
      source: "broker",
      price: 95,
      currency: "GBP",
      asOf: line.brokerAsOf,
    });
    // Pence never stand in for pounds.
    expect(basisPrice({ ...line, brokerPrice: 9500, brokerPriceCurrency: "GBX" }, quote))
      .toMatchObject({ source: "quote", price: 96.1 });
  });

  it("falls back to the research quote and names a close that a newer session has passed", () => {
    const trading = priceBasis({ held: false }, close, null, new Date("2026-11-04T16:00:00Z"));
    expect(trading.source).toBe("quote");
    expect(trading.change).toBe(17.76);
    expect(trading.time).toEqual({ kind: "close", date: "2026-11-03", stale: true });
    // Before Wednesday's open plus delay, Tuesday's close is still the latest price.
    expect(quoteTime(close, new Date("2026-11-04T14:50:00Z"))).toEqual({
      kind: "close",
      date: "2026-11-03",
      stale: false,
    });
    // Friday's close stays current over the weekend.
    const friday = { ...close, asOf: "2026-11-06T21:00:02Z" };
    expect(quoteTime(friday, new Date("2026-11-08T12:00:00Z"))).toMatchObject({ stale: false });
    expect(quoteTime(friday, new Date("2026-11-09T15:10:00Z"))).toMatchObject({ stale: true });
  });

  it("keeps a timely delayed quote quiet and flags a late one", () => {
    const intraday = { ...close, asOf: "2026-11-04T15:30:00Z", change: -14.01 };
    expect(quoteTime(intraday, new Date("2026-11-04T15:55:00Z"))).toEqual({
      kind: "time",
      asOf: "2026-11-04T15:30:00Z",
      stale: false,
      delayMinutes: 20,
    });
    expect(quoteTime(intraday, new Date("2026-11-04T16:30:00Z"))).toMatchObject({ stale: true });
  });

  it("reads the previous close from the quote only when the quote can tell it", () => {
    const intraday = { ...close, price: 200, change: -14.01, asOf: "2026-11-04T15:30:00Z" };
    expect(previousClose(intraday, held.brokerAsOf)).toBeCloseTo(214.01, 6);
    expect(previousClose(close, held.brokerAsOf)).toBe(214.01);
    // Yesterday's mid-session quote is not a close.
    expect(previousClose({ ...close, asOf: "2026-11-03T18:00:00Z" }, held.brokerAsOf)).toBeNull();
    expect(previousClose(close, null)).toBeNull();
  });

  it.each(["2026-11-13T16:00:00Z", "2026-11-14T16:20:00Z"])(
    "uses the close before the fund's quote date for a broker price at %s",
    (brokerAsOf) => {
      const fundPosition = { ...held, brokerPrice: 95, brokerAsOf };
      expect(previousClose(fundClose, brokerAsOf)).toBe(100);
      expect(priceBasis(fundPosition, fundClose, null, new Date(brokerAsOf)))
        .toMatchObject({ source: "broker", price: 95, change: -5, changePct: -0.05 });
      const noChange = { ...fundClose, change: null, changePct: null };
      expect(priceBasis(fundPosition, noChange, null, new Date(brokerAsOf)))
        .toMatchObject({ source: "broker", price: 95, change: null, changePct: null });
    },
  );

  it("uses a date-only fund close for the next broker session even without a reported change", () => {
    const quote = { ...fundClose, change: null, changePct: null };
    const brokerAsOf = "2026-11-16T15:00:00Z";
    expect(previousClose(quote, brokerAsOf)).toBe(96);
    expect(priceBasis({ ...held, brokerPrice: 99, brokerAsOf }, quote, null, new Date(brokerAsOf)))
      .toMatchObject({ source: "broker", price: 99, change: 3, changePct: 3 / 96 });
    expect(previousClose(quote, "2026-11-17T15:00:00Z")).toBeNull();
  });

  it("shows an unheld fund's own close and change through the weekend and the opening grace period", () => {
    const saturday = new Date("2026-11-14T16:20:00Z");
    expect(priceBasis({ held: false }, fundClose, null, saturday)).toMatchObject({
      source: "quote",
      price: 96,
      change: -4,
      changePct: -0.04,
      time: { kind: "close", date: "2026-11-13", stale: false },
    });
    expect(quoteTime(fundClose, new Date("2026-11-16T14:44:59Z"))).toMatchObject({ stale: false });
    expect(quoteTime(fundClose, new Date("2026-11-16T14:45:00Z"))).toMatchObject({ stale: true });
    const delayed = { ...fundClose, delayMinutes: 20 };
    expect(quoteTime(delayed, new Date("2026-11-16T15:04:59Z"))).toMatchObject({ stale: false });
    expect(quoteTime(delayed, new Date("2026-11-16T15:05:00Z"))).toMatchObject({ stale: true });
  });

  it("keeps the fund's close date when the exchange schedule is missing or no longer covers it", () => {
    const now = new Date("2026-11-14T16:20:00Z");
    const outside = { ...fundClose, asOf: "2026-10-30" };
    const expired = { ...fundClose, schedule: builtWednesday };
    expect(quoteTime(outside, now)).toEqual({ kind: "close", date: outside.asOf, stale: true });
    expect(previousClose(outside, "2026-11-02T16:00:00Z")).toBeNull();
    expect(quoteTime(expired, now)).toMatchObject({ stale: false });
    expect(quoteTime(expired, new Date(builtWednesday.until))).toEqual({
      kind: "close", date: expired.asOf, stale: true,
    });
    const unknown = { ...outside, schedule: null };
    expect(quoteTime(unknown, now)).toEqual({ kind: "close", date: unknown.asOf, stale: false });
    expect(previousClose(unknown, "2026-11-02T16:00:00Z")).toBeNull();
  });

  it("measures the daily change only from the immediately preceding session", () => {
    const friday = "2026-11-06T16:00:00Z";
    // Tuesday's close against Friday's broker price spans three sessions.
    expect(previousClose(close, friday)).toBeNull();
    expect(priceBasis({ ...held, brokerAsOf: friday }, close, null, new Date(friday)).change)
      .toBeNull();
    // Thursday's close is Friday's reference; Friday's close is Monday's.
    expect(previousClose({ ...close, asOf: "2026-11-05T21:00:02Z" }, friday)).toBe(214.01);
    expect(previousClose({ ...close, asOf: "2026-11-06T21:00:02Z" }, "2026-11-09T15:00:00Z"))
      .toBe(214.01);
  });

  it("calls a broker price late when it misses the latest session, in or out of hours", () => {
    const wednesdayPreMarket = new Date("2026-11-04T11:00:00Z");
    // Observed at 15:00 on Tuesday: misses Tuesday's close.
    expect(brokerPriceLate(close, new Date("2026-11-03T20:00:00Z"), wednesdayPreMarket)).toBe(true);
    // The last in-session refresh shortly before the close, or one after it, covers the session.
    expect(brokerPriceLate(close, new Date("2026-11-03T20:45:00Z"), wednesdayPreMarket)).toBe(false);
    expect(brokerPriceLate(close, new Date("2026-11-03T21:05:00Z"), wednesdayPreMarket)).toBe(false);
    // Friday after the close stays current over the weekend; Friday midday does not.
    const sunday = new Date("2026-11-08T12:00:00Z");
    expect(brokerPriceLate(close, new Date("2026-11-06T21:05:00Z"), sunday)).toBe(false);
    expect(brokerPriceLate(close, new Date("2026-11-06T17:00:00Z"), sunday)).toBe(true);
    const header = priceBasis(
      { ...held, brokerAsOf: "2026-11-03T20:00:00Z" },
      close,
      null,
      wednesdayPreMarket,
    );
    expect(header.time).toMatchObject({ kind: "time", stale: true });
  });

  it("follows US Thanksgiving and its early close", () => {
    // Wednesday's close stays current through Thanksgiving, until Friday has traded past the delay.
    const wednesday = { ...close, asOf: "2026-11-25T21:00:02Z" };
    expect(quoteTime(wednesday, new Date("2026-11-26T16:00:00Z"))).toEqual({
      kind: "close",
      date: "2026-11-25",
      stale: false,
    });
    expect(quoteTime(wednesday, new Date("2026-11-27T15:10:00Z"))).toMatchObject({ stale: true });
    expect(inSession(close, new Date("2026-11-26T16:00:00Z"))).toBe(false);
    // Friday closes at 13:00 in New York: a quote from then is its close.
    const friday = { ...close, asOf: "2026-11-27T18:00:02Z" };
    expect(quoteTime(friday, new Date("2026-11-27T20:00:00Z"))).toEqual({
      kind: "close",
      date: "2026-11-27",
      stale: false,
    });
    // After the early close, a broker price from shortly before it covers the session.
    const afterClose = new Date("2026-11-27T20:00:00Z");
    expect(inSession(close, afterClose)).toBe(false);
    expect(brokerPriceLate(close, new Date("2026-11-27T17:50:00Z"), afterClose)).toBe(false);
    expect(brokerPriceLate(close, new Date("2026-11-27T17:00:00Z"), afterClose)).toBe(true);
    // On Thanksgiving, Wednesday's close is the latest one a broker price must cover.
    const thanksgiving = new Date("2026-11-26T16:00:00Z");
    expect(brokerPriceLate(close, new Date("2026-11-25T21:05:00Z"), thanksgiving)).toBe(false);
    // Friday's change is measured from Wednesday's close, across the holiday.
    const brokerAsOf = "2026-11-27T16:00:00Z";
    expect(previousClose(wednesday, brokerAsOf)).toBe(214.01);
    const basis = priceBasis(
      { ...held, brokerAsOf },
      wednesday,
      null,
      new Date("2026-11-27T16:05:00Z"),
    );
    expect(basis.change).toBeCloseTo(194.37 - 214.01, 6);
    expect(basis.time).toMatchObject({ stale: false });
  });

  it("follows a UK bank holiday", () => {
    // Friday's LSE close, before the summer bank holiday on Monday 31 August.
    const friday = {
      price: 95.7,
      currency: "GBP",
      change: 0.6,
      changePct: 0.0063,
      asOf: "2026-08-28T15:35:12Z",
      delayMinutes: 15,
      listing: "LSE:SYNT",
      schedule: lse,
    };
    const holiday = new Date("2026-08-31T11:00:00Z");
    expect(quoteTime(friday, holiday)).toEqual({ kind: "close", date: "2026-08-28", stale: false });
    expect(quoteTime(friday, new Date("2026-09-01T07:31:00Z"))).toMatchObject({ stale: true });
    expect(inSession(friday, holiday)).toBe(false);
    expect(brokerPriceLate(friday, new Date("2026-08-28T15:40:00Z"), holiday)).toBe(false);
    // Tuesday's change is measured from Friday's close.
    const line = {
      held: true,
      brokerPrice: 96.5,
      brokerPriceCurrency: "GBP",
      brokerAsOf: "2026-09-01T09:00:00Z",
      brokerListing: "LSE:SYNT",
    };
    const basis = priceBasis(line, friday, null, new Date("2026-09-01T09:05:00Z"));
    expect(basis).toMatchObject({ source: "broker", price: 96.5, time: { stale: false } });
    expect(basis.change).toBeCloseTo(96.5 - 95.7, 6);
  });

  it("makes no session claim for an unknown exchange", () => {
    const unknown = { ...close, listing: null, schedule: null };
    const wednesday = new Date("2026-11-04T16:00:00Z");
    expect(quoteTime(unknown, wednesday)).toEqual({
      kind: "time",
      asOf: close.asOf,
      stale: false,
      delayMinutes: 20,
    });
    expect(inSession(unknown, wednesday)).toBe(false);
    expect(previousClose(unknown, held.brokerAsOf)).toBeNull();
    expect(brokerPriceLate(unknown, new Date("2026-11-01T00:00:00Z"), wednesday)).toBe(false);
    expect(scheduleExpired(unknown, new Date("2027-01-01T00:00:00Z"))).toBe(false);
    expect(inSession(close, wednesday)).toBe(true);
  });

  it("compares no instant beyond the schedule", () => {
    // A 13 November close of 100, up 10, and a broker price of 120 on Tuesday
    // 17 November: Monday's close is not in the schedule, so there is no change.
    const friday = { ...close, price: 100, change: 10, asOf: "2026-11-13T21:00:02Z" };
    const quote = { ...friday, schedule: builtWednesday };
    const brokerAsOf = "2026-11-17T15:00:00Z";
    expect(previousClose(quote, brokerAsOf)).toBeNull();
    const basis = priceBasis(
      { ...held, brokerPrice: 120, brokerAsOf },
      quote,
      null,
      new Date("2026-11-17T15:05:00Z"),
    );
    expect(basis).toMatchObject({ source: "broker", price: 120, change: null, changePct: null });
    // Inside the schedule, Friday evening's broker price measures from Thursday's close.
    expect(previousClose(quote, "2026-11-13T22:00:00Z")).toBe(90);
    // Before its first session the schedule cannot place an instant either.
    expect(previousClose({ ...close, schedule: builtWednesday }, "2026-10-20T15:00:00Z")).toBeNull();
  });

  it("keeps warnings once the schedule has run out, unlike an unknown exchange", () => {
    const quote = { ...close, schedule: builtWednesday };
    // Tuesday's close is late on Friday 13 November, and stays late after Monday's open.
    expect(quoteTime(quote, new Date("2026-11-13T16:00:00Z"))).toEqual({
      kind: "close",
      date: "2026-11-03",
      stale: true,
    });
    const expired = new Date("2026-11-16T15:00:00Z");
    expect(scheduleExpired(quote, new Date("2026-11-16T14:29:00Z"))).toBe(false);
    expect(scheduleExpired(quote, expired)).toBe(true);
    expect(quoteTime(quote, expired)).toEqual({ kind: "close", date: "2026-11-03", stale: true });
    // A delayed intraday quote keeps its amber time, never its delay note.
    const intraday = { ...quote, asOf: "2026-11-04T15:30:00Z" };
    expect(quoteTime(intraday, expired)).toMatchObject({ kind: "time", stale: true });
    // Nothing is current: no session claim, and the broker price is not shown as current.
    expect(inSession(quote, expired)).toBe(false);
    expect(brokerPriceLate(quote, new Date("2026-11-16T14:55:00Z"), expired)).toBe(true);
    expect(
      priceBasis({ ...held, brokerAsOf: "2026-11-16T14:55:00Z" }, quote, null, expired).time,
    ).toMatchObject({ kind: "time", stale: true });
  });

  it("counts the exchange's sessions a price history misses before the current price", () => {
    const quote = { ...close, schedule: nyse };
    // Tuesday's close against Wednesday's live price: one session, still trading.
    expect(sessionsMissed(quote, "2026-11-17", "2026-11-18T16:00:00Z")).toBe(1);
    // A weekend is not missed: Friday's close against Monday.
    expect(sessionsMissed(quote, "2026-11-13", "2026-11-16T16:00:00Z")).toBe(1);
    // Nor is Thanksgiving: Wednesday's close against Friday.
    expect(sessionsMissed(quote, "2026-11-25", "2026-11-27T15:00:00Z")).toBe(1);
    // Before the open, the latest session is Tuesday's, so Monday's close misses only it.
    expect(sessionsMissed(quote, "2026-11-16", "2026-11-18T13:00:00Z")).toBe(1);
    // Two sessions behind: Monday's close against Wednesday, or against Tuesday's close.
    expect(sessionsMissed(quote, "2026-11-16", "2026-11-18T16:00:00Z")).toBe(2);
    expect(sessionsMissed(quote, "2026-11-13", "2026-11-17")).toBe(2);
    // London's summer bank holiday is not a missed session either.
    expect(sessionsMissed({ ...close, schedule: lse }, "2026-08-28", "2026-09-01T10:00:00Z")).toBe(1);
  });

  it("counts weekdays when the exchange's calendar is unknown", () => {
    expect(sessionsMissed({ ...close, schedule: null }, "2026-11-13", "2026-11-16T16:00:00Z")).toBe(1);
    expect(sessionsMissed({ ...close, schedule: null }, "2026-11-25", "2026-11-27T15:00:00Z")).toBe(2);
  });
});
