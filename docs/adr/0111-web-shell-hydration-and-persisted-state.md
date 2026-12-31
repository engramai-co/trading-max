# ADR-0111: Web shell hydration, pre-paint layout storage, and persisted client keys

## Status

Accepted

## Context

The web shell prevents theme flashes and Overview layout shifts before React hydrates by running blocking inline scripts in `<head>` and reading cached state from browser storage. React 19 hoists `<meta>` tags into `<head>` and matches them by `content`. iOS Safari has home-screen icon metadata constraints, and existing installations already hold persisted appearance keys and saved citation URLs from earlier versions.

## Decision

1. **Shell metadata and React 19 hydration safety** (`apps/web/app/layout.tsx`, `apps/web/components/color-scheme-provider.tsx`; tested in `apps/web/components/color-scheme-provider.test.ts`):
   - Declare the 180×180 PNG `apple` touch icon and `appleWebApp` title explicitly because iOS ignores SVG touch icons and reads the home-screen title from this metadata. Because setting `metadata.icons` replaces Next.js's automatic `app/icon.svg` discovery, list `/icon.svg` explicitly as well.
   - In `landscape-dock`, gate sticky topbar collapse with `:not(...,:has(.mx-topbar-more[aria-expanded=true]))` because the "more" menu mounts inside a portal outside `.mx-topbar`, dropping `:focus-within` while focus is inside the open menu.
   - Inject `<noscript>` paint-time `<meta name="color-scheme">` and `<meta name="theme-color">` hints via `dangerouslySetInnerHTML` so React 19's `<meta>` hoisting/reconciliation cannot duplicate tags mutated pre-hydration by `ColorSchemeScript`.
   - On mount or a change to `defaultColorScheme`, `ColorSchemeProvider` reads the live preference in its layout effect so hydration preserves the blocking script's choice. Preference changes, cross-tab storage events and system appearance changes keep `data-tm-color-scheme`, `color-scheme` and `theme-color` aligned. Only `auto` follows the system.
   - After normal routes and assets are exhausted, [rewrite](../../apps/web/next.config.ts) unmatched web paths outside `/api` and `/_next` to [a page that calls `notFound()`](../../apps/web/app/missing-page/page.tsx) before streaming. This keeps the 404 inside the shell. Next.js 16.5.3 reloads the document when leaving its built-in `/_not-found` segment. [Route tests](../../apps/web/e2e/routes.spec.ts) cover the status, localized titles and client navigation back to Overview.
   - Retiring the desktop routes removed the only pathname-specific appearance override. [The root provider](../../apps/web/ui/provider.tsx) persists across workspace navigation, and pages leave the theme tags in place. [The shell test](../../apps/web/components/color-scheme-provider.test.ts) checks both themes on trips from Overview to Holdings and Performance and back, including [title restoration](0057-client-document-title.md) and the [current navigation links](0061-flip-selection-indicators.md). No pathname effect is needed.

2. **Pre-paint Overview layout storage and DOM probe** (`apps/web/lib/overview-layout-storage.ts`, `apps/web/lib/overview-ledger-reservation.ts`; tested in `apps/web/lib/overview-layout-storage.test.ts`):
   - Keep `validateLayout`, `prepareStorage`, `observeLedgerReservation`, and `ledgerWidthClass` pure with every constant and helper passed explicitly as arguments because `overviewLayoutInitScript` embeds them verbatim into the `<head>` script via `.toString()`.
   - Cap persisted ledger height at `min(200_000, 2_000 + 400 * rowCount)` to accommodate wrapped rows at enlarged text sizes plus fixed heading and donut space.
   - Save `rows.chart: false` when position weights are unavailable so both the first paint and the hydrated placeholder omit the donut, even if the measured height is invalid. Older records default to the layout with a chart.
   - Prune stored layout records to the current workspace's 30 supported keys (`3 accounts × 2 locales × 5 breakpoints`).
   - Clear the saved brief height and visibility flag on any page when the workspace profile explicitly hides MaxAI. This covers cross-tab changes missed before hydration without replaying stale settings from storage.
   - During `v2:` → `v3:` migration, migrate row counts only (`{ rows }`) so the current DOM probe recalculates pixel dimensions for updated spacing, and forward `v2:` generation tombstones to `v3:` so older open tabs carrying `v2:` `sessionStorage` rows cannot resurrect a confirmed clear.
   - Measure live row geometry via `ResizeObserver` on a hidden probe table containing two ordinary rows, one date-badged row, and one header per asset-class group so reservation matches actual font scaling and browser subpixel table-border rounding.

3. **Persisted compatibility identifiers** (`apps/web/lib/color-scheme.ts`, `apps/web/lib/cited-calendar-event.ts`):
   - Keep `COLOR_SCHEME_STORAGE_KEY = "mantine-color-scheme-value"` even after removing Mantine so existing installations retain their saved appearance preference across upgrades.
   - Continue accepting legacy camelCase citation URL spellings (`"exDividend"`, `"earningsWindow"`) alongside `"ex_dividend"` and `"earnings"` in `citedEventKind` so previously saved calendar citation links keep resolving.

4. **Shared styling, breakpoint mirror, and pointer subscription** (`apps/web/lib/breakpoints.ts`, `apps/web/ui/workspace-primitives.ts`, `apps/web/ui/pointer.tsx`; tested in `apps/web/lib/breakpoints.test.ts`, `apps/web/scripts/check-frontend-architecture.test.mjs`):
   - Maintain `BREAKPOINTS` as the single JS mirror of viewport thresholds declared in `apps/web/app/shadcn-theme.css`, verified by `breakpoints.test.ts`.
   - Wrap shared workspace primitive utility strings in `[:where(&)]` so defaults carry zero specificity and surface/caller classes refine them cleanly; bundle `companyInstrumentScopeClass` so dense company tables/lists attach it once on their container rather than per row cell.
   - Subscribe to `useBreakpoint("finePointer")` once in `FinePointerProvider` and expose it via context so trackpad attachment or device-mode switching causes a single update instead of one per table row.

## Consequences

- First paint matches the user's colour scheme and reserved Overview row heights with no hydration meta duplication or portal-induced topbar collapse.
- `overview-layout-storage.ts` head-embedded functions must never introduce module-scope closure references; `overview-ledger-reservation.ts` math must stay synchronized with its probe row template.
- Retiring `"mantine-color-scheme-value"`, `v2:` layout migration, or legacy camelCase citation URLs in the future requires explicit read-and-migrate or link-migration steps.
