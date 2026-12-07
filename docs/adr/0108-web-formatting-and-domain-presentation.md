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
   - **Held fund hover previews** (`apps/web/e2e/etf-lenses.spec.ts`): display the broker snapshot's price and session move (matching the ledger row) while drawing the sparkline from the market session's intraday bars.
   - **Index coverage depth grades** (`apps/web/e2e/index-research.spec.ts`): keep internal L-grade classifications (such as `L2`) out of user-facing UI; display only the available sections and matched exposure.
   - **Decision review timeline and AI lens** (`apps/web/e2e/decision-review.spec.ts`): tapping a decision within the currently loaded account and `reviewWindow` keeps the timeline mounted and pins its reading in a closable strip; switching account or review window reloads the review and timeline so the opened decision card holds the reading and takes focus. Loading `/review` does not automatically request the on-demand `decision_review` AI lens.
   - **CFD CSV import on empty workspaces** (`apps/web/e2e/desktop-surfaces.spec.ts`): importing CFD activity CSV files into an unconfigured/empty workspace retains the first-sync gate rather than manufacturing account NAV history; only a ready workspace allows preparing a `CFD` recomputation scope.
   - **Auxiliary `/desktop/*` windows** (`apps/web/e2e/desktop-surfaces.spec.ts`, historical until frozen desktop removal): auxiliary windows omit the MaxAI workspace sidebar and therefore offer no `Why` / `为什么` diagnosis triggers.

## Consequences

- Chart label formatting avoids repeated ICU object creation overhead while keeping timestamps concise.
- Domain screens prevent date-shift confusion, DOM bloat on large fund look-throughs, mismatched broker-versus-feed headline numbers, and exposure of internal taxonomy codes.
- Auxiliary `/desktop/*` window behaviour is historical reference pending removal of the frozen desktop App.
