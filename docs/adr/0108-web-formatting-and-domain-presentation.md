# ADR-0108: Web timestamp formatting, localisation, and domain presentation rules

## Status

Accepted

## Context

Dense chart axes format thousands of timestamps per render using a handful of `Intl.DateTimeFormat` option combinations. Workspace screens serve English (`en-GB`) and Chinese (`zh`) readers across multiple domains (global benchmarks, funds, allocation look-through, decision review, and CSV imports), where restrained copy requires avoiding redundant labels while keeping financial disclosures truthful.

## Decision

1. **Timestamp formatter caching and time-zone copy** (`apps/web/ui/formatters.ts`; tested in `apps/web/workspace/formatters.test.ts`, `apps/web/workspace/reading-format.test.ts`, `apps/web/workspace/research-clock.test.ts`):
   - Cache `Intl.DateTimeFormat` instances in `dateFormatters` keyed by `JSON.stringify([locale, options])`, clearing at 64 entries to avoid per-label constructor churn on dense chart timelines.
   - Omit the time-zone name in `formatDateTime` and `formatEventTime` because the display time zone is the reader's own setting (unlike `formatExchangeTime`, which names the exchange city, and `formatDateTimeInTimeZone`, which adds `timeZoneName: "short"`).
   - Format same-day timestamps as `Today HH:mm` / `今日 HH:mm`, show the year only when it differs from the current year, and include the date on scheduled events only when the reader's clock is on a different calendar day from `eventDay`.

2. **Localisation rules** (`apps/web/e2e/valuation-refresh.spec.ts`, `apps/web/lib/i18n/coverage.test.ts`):
   - English date formatting uses `en-GB`, whose CLDR short month for September is four letters (`"Sept"` rather than `"Sep"`); axis-label tests accept `[A-Z][a-z]{2,3}` (or `Sept?`).
   - Language-switcher controls render autonyms (`"中文"`, `"切换到中文"`) naming the target language in that language even when the interface is set to English; bilingual coverage checks explicitly exempt those controls.

3. **Domain display invariants**:
   - **Closed MSCI global-market sessions** (`apps/web/e2e/sectors.spec.ts`): label a finished day using its MSCI trading date alone, omitting the London publication clock because end-of-day prints are published on the following calendar day in `Europe/London`.
   - **Grouped company allocation tail** (`apps/web/e2e/allocation-composition.spec.ts`): the grouped `Other companies` slice renders no inline `<li>` items so look-through portfolios do not duplicate thousands of tail company rows into the DOM alongside the paginated underlying-holdings table.
   - **Held fund hover previews** in [Overview](../../apps/web/workspace/overview-holdings.tsx) show the ledger’s broker price and session move without requesting intraday bars. The [Holdings 1D preview](../../apps/web/workspace/security-peek.tsx) keeps those broker figures and draws a sparkline when at least two market session bars are available.
   - **Index coverage depth grades** (`apps/web/e2e/index-research.spec.ts`): keep internal L-grade classifications (such as `L2`) out of user-facing UI; display only the available sections and matched exposure.
   - **Decision review timeline and AI lens** (`apps/web/e2e/decision-review.spec.ts`): tapping a decision within the currently loaded account and `reviewWindow` keeps the timeline mounted and pins its reading in a closable strip; switching account or review window reloads the review and timeline so the opened decision card holds the reading and takes focus. Loading `/review` does not automatically request the on-demand `decision_review` AI lens.
   - After a **new CFD CSV import**, [Settings](../../apps/web/workspace/settings-preferences.tsx) lets the reader request a CFD review refresh. First sync is a separate step. The [standalone CFD stage](../../hub/backend/src/trading_max/application/cfd_stages.py) requires the selected accounts’ daily NAV from a published snapshot.

## Daily portfolio data

- [Daily NAV and cumulative security P&L](0141-historical-holding-attribution.md) use UTC dates. Subtract two valid cumulative net P&L marks for the same scope to measure the interval gain or loss after external flows. A carried value cannot establish a fresh observation.
- [Daily returns](../../hub/api/trading_max_api/agent/insights.py) pair observations after filtering for Invest, ISA or broker total. Include the preceding close for the first interval of a month. Preserve both dates across gaps. A single mark cannot establish a return. CFD and household lack time-weighted returns.
- [Day attribution](../../hub/backend/src/trading_max/analytics/day_attribution.py) starts at each account’s first reconciled observation of the London weekday. Weekends stay on Friday. The opening observation has zero measured change. The five-weekday aggregate cannot supply individual daily contributions for a month.
- A holding’s session move alone cannot establish account P&L. [Review links](0085-review-decision-identity-and-routing.md) require account, date, side and ticker, plus an ordinal for repeated matches.
- [Reader time](0099-workspace-calendar-and-timezone-fallbacks.md) determines “Today” and timestamp labels. Keep published dates unchanged. At 23:00 UTC on Sunday 29 March 2026, London attribution advances to Monday 30 March while the UTC ledger stays on Sunday. After the autumn clock change, both advance to Monday 26 October at 00:00 UTC.

## Consequences

- Chart label formatting avoids repeated ICU object creation overhead while keeping timestamps concise.
- Domain screens prevent date-shift confusion, DOM bloat on large fund look-throughs, mismatched broker-versus-feed headline numbers, and exposure of internal taxonomy codes.
