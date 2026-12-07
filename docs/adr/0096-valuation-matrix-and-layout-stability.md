# ADR-0096: Valuation Sensitivity Matrix Scroll and Zero-Shift Reservations

## Status

Accepted

## Context

`scrollIntoView` steals focus and jumps outer scroll, WebKit clamps `scrollY` when swapped panels briefly collapse, and appearing validation or retry captions shifts controls beneath the pointer.

## Decision

- Reveal the matrix base cell via local `scrollLeft` only, handle `ArrowLeft`/`ArrowRight` scrolling on WebKit touch viewports, size sticky row headings for WebKit, and scope scroll cues to `@media screen` ([research-valuation-detail.tsx](../../apps/web/workspace/research-valuation-detail.tsx)).
- Retain the outgoing model-family layout as `invisible` and `inert` while restoring `scrollY` ([research-valuation-workbench.tsx](../../apps/web/workspace/research-valuation-workbench.tsx)).
- Reserve height up front for floor notes (`ValuationFloorNote`), transient `RevenueReading` retries (until `useLayoutEffect` moves focus), dual-caption draft actions, and pre-blur `FieldError` regions (key-swapped to fire `aria-live`) ([valuation-floor-note.tsx](../../apps/web/workspace/valuation-floor-note.tsx), [research-valuation-readout.tsx](../../apps/web/workspace/research-valuation-readout.tsx)).

## Consequences

- Controls stay steady during validation, retries, and family switches at the cost of small reserved blank slots when valid.
