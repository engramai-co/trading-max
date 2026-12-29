# ADR-0096: Valuation Sensitivity Matrix Scroll and Zero-Shift Reservations

## Status

Accepted

## Context

`scrollIntoView` steals focus and jumps outer scroll, WebKit clamps `scrollY` when swapped panels briefly collapse, and appearing validation or retry captions shifts controls beneath the pointer.

## Decision

- Reveal the [matrix base cell](../../apps/web/workspace/research-valuation-detail.tsx) via local `scrollLeft` only. Respect manual scrolling, handle `ArrowLeft`/`ArrowRight` and size sticky row headings for WebKit. [Check the scroll cue](../../apps/web/e2e/valuation-refresh.spec.ts#L901-L912) separately on screen (visible) and in print (hidden).
- Retain the outgoing model-family layout as `invisible` and `inert`. Restore the page position only while the [model selector](../../apps/web/workspace/research-valuation-workbench.tsx#L194-L217) retains focus.
- Reserve height up front for floor notes (`ValuationFloorNote`), transient `RevenueReading` retries (until `useLayoutEffect` moves focus), dual-caption draft actions, and pre-blur `FieldError` regions (key-swapped to fire `aria-live`) ([valuation-floor-note.tsx](../../apps/web/workspace/valuation-floor-note.tsx), [research-valuation-readout.tsx](../../apps/web/workspace/research-valuation-readout.tsx)).

## Consequences

- Controls stay steady during validation, retries, and family switches at the cost of small reserved blank slots when valid.
