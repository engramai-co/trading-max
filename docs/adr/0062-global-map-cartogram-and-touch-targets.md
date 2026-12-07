# ADR-0062: Global Market Cartogram and SVG Map Touch Targets

## Status

Accepted

## Context

Small SVG silhouettes cannot meet 44 CSS px touch targets on phones. Dismissing popovers on `pointerdown` collapses layout mid-tap, and observing the outer host causes a `ResizeObserver` feedback loop.

## Decision

- Render Overview's `WorldBlocks` as a 7 × 3 cartogram with west-to-east fallback, MSCI `referenceDate` labels, and a China-only tooltip disclosing the `CSI 300` proxy ([overview-sectors.tsx](../../apps/web/workspace/overview-sectors.tsx)).
- On the world SVG map, give compact label hit rects first refusal (sized for 44 CSS px phone targets, offsetting China westward past Korea/Japan), fall back to reverse paint-order `isPointInFill`, and paint labels in a trailing non-interactive layer above shapes ([global-markets.tsx](../../apps/web/workspace/global-markets.tsx)).
- Penalize popover self-overlap, dismiss on `click` (not `pointerdown`), observe the SVG element (not `mapHost`) for `mapHeight`, and intercept `Shift+Tab` in capture phase across the portalled `PageInspection`.

## Consequences

- Updating world SVG geometry requires re-checking East Asia label hit-rect placement.
