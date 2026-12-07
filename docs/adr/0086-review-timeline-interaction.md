# ADR-0086: Review Decision Timeline Interaction and Overflow Focus

## Status

Accepted

## Context

Including hover or tap state in `DecisionTimeline`'s ECharts `option` deps calls `setOption` on every move and wipes legend/highlight state, while ECharts clones datum objects internally.

## Decision

- Memoize `option` strictly on data, focus, and locale; elevate focused points, read legend visibility via `chart.getOption()`, and retain original `source` row references ([review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx), [review-decisions.test.ts](../../apps/web/workspace/review-decisions.test.ts)).
- Replace native HTML tooltips with React `ReadingCard` ([e-chart-export-and-readout-sanitization.md](0055-chart-export-and-readout-sanitization.md)).
- Separate pinned touch taps (`shownTap`) from pointer hover, keep `aria-live` silent on hover, and traverse both visible scatter series via capture-phase navigation keys.
- In `DecisionEntry`, pair a `<Link>` with a sibling `+N` `<Button>` (no nested interactive elements), detecting clipped first items via `scrollWidth` and rescuing focus when widening hides `+N`.
- Set `landed` before `.focus()` for React StrictMode idempotency and restore focus to an `sr-only` anchor on clear.

## Consequences

- Legend toggles, active highlights, and focus stay intact across pointer moves, StrictMode double-effects, and resizes.
