# ADR-0066: Look-Through Frame-Budgeted Rendering and Retired-Tree Teardown

## Status

Accepted

## Context

Mounting or unmounting thousands of ETF constituent rows in one React commit stalls the main thread and breaks keyboard focus during filter switches.

## Decision

- Mount large constituent tables incrementally via `requestAnimationFrame` + `yieldToMain()`, falling back to `setTimeout(0)` when `document.hidden`. Use the previous batch's duration to size the next batch toward the 4 ms `BATCH_BUDGET_MS` target ([look-through.tsx](../../apps/web/workspace/look-through.tsx)).
- Keep stable empty `<tbody>` buckets across reorders, preserve focus via `KeepCompanyFocus`, and mount `UnderlyingHoldings` `inert` until pre-paint `syncCompanyResults` confirms `requestedFilterKey`.
- Retain replaced large trees temporarily off-layout, `inert`, and `aria-hidden` (`content-visibility: hidden` behind `@supports` with fallback), tearing down `retired[0]` serially.
- Keep an empty live region mounted, track offset-based pagination across page-size switches, label upper/lower pagers distinctly, and rescue focus when clearing filters or disabling boundary pager buttons.

## Consequences

- Replaced `inert` DOM nodes stay briefly in memory during serial teardown; migrating to row virtualization supersedes only this ADR.
