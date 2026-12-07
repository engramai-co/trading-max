# ADR-0099: Calendar Dates, Time-Zone Fallback Scopes, and DST Rollover

## Status

Accepted

## Context

The workspace separates **reader display clocks** from **exchange calendar dates**. At `2026-08-31T23:30:00Z` (BST), `Europe/London` is `2026-09-01` while UTC is `2026-08-31`; merging their fallbacks shifts research trading days by one day. Shifting bare dates or assuming 24-hour local days also breaks across DST.

## Decision

- Treat bare `YYYY-MM-DD` strings as invariant calendar dates without local-zone conversion ([formatters.ts](../../apps/web/ui/formatters.ts#L64-L81), [formatters.test.ts](../../apps/web/workspace/formatters.test.ts), [reading-format.test.ts](../../apps/web/workspace/reading-format.test.ts#L67-L70)).
- Enforce distinct invalid/missing IANA fallbacks by scope:
  - **Reader display formatting (`Europe/London`):** `formatDateTime`, `formatReadingTime`, `formatEventTime`, `formatDateTimeInTimeZone`, `formatScheduleTimes`, and offset-qualified `formatExchangeTime` inputs fall back to `DEFAULT_DISPLAY_TIME_ZONE` (`"Europe/London"`), never the exchange clock ([formatters.ts](../../apps/web/ui/formatters.ts#L46), [formatters.ts](../../apps/web/ui/formatters.ts#L144), [formatters.ts](../../apps/web/ui/formatters.ts#L165), [formatters.test.ts](../../apps/web/workspace/formatters.test.ts#L103)).
  - **Exchange calendar dates (`UTC`):** `exchangeDate` falls back missing or invalid exchange zones to **UTC** (`now.toISOString().slice(0, 10)`), not `Europe/London` ([research-clock.ts](../../apps/web/workspace/research-clock.ts#L20-L38), [research-clock.test.ts](../../apps/web/workspace/research-clock.test.ts#L14-L20); [e-research-price-basis-and-clock.md](0081-research-price-basis-and-clock.md)).
- Format daily `DrawdownReading` series (bare dates or midnight UTC) as calendar days and compute recovery duration in UTC calendar days to avoid DST skew; intraday series use reader time and elapsed 24-hour intervals ([drawdown-reading.tsx](../../apps/web/workspace/drawdown-reading.tsx#L27-L33)).
- Binary-search the next local midnight across DST days in `untilNextDay`, rechecking on `focus` and `visibilitychange` ([current-day.ts](../../apps/web/workspace/current-day.ts), [current-day.test.ts](../../apps/web/workspace/current-day.test.ts)).

## Consequences

- Invalid reader zones retain the UK default, while unknown exchange zones roll research lenses and earnings cutoffs at UTC midnight.
