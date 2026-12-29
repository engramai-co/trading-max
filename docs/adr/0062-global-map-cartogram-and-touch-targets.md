# ADR-0062: Global Market Cartogram and SVG Map Touch Targets

## Status

Accepted

## Context

Small SVG silhouettes cannot meet 44 CSS px touch targets on phones. Dismissing popovers on `pointerdown` collapses layout mid-tap, and a card placed below the map can increase the height of its host.

## Decision

- On Overview, show the weighted treemap on wider screens with a hover-capable fine pointer and at least one positive weight. Otherwise use `WorldBlocks`.
- Below 768 CSS px, show the ACWI total first, then three columns in descending weight order with west-to-east order for ties or missing weights. At 768 CSS px and above, blocks use fixed positions in a 7 × 3 grid. Distinguish “Not open” from a missing move (—), label completed sessions with MSCI `referenceDate`, and disclose the `CSI 300` proxy in the China tooltip ([overview-sectors.tsx](../../apps/web/workspace/overview-sectors.tsx)).
- On the world SVG map, give compact label hit rects first refusal (sized for 44 CSS px phone targets, offsetting China westward past Korea/Japan), fall back to reverse paint-order `isPointInFill`, and paint labels in a trailing non-interactive layer above shapes ([global-markets.tsx](../../apps/web/workspace/global-markets.tsx)).
- Observe the host and SVG to measure SVG width for hit targets and read the host’s wide layout flag. A tap pins the market reading with its index, move or status, and contribution.
- Observe the host and card separately for placement. On coarse pointers at up to 767 CSS px, measure map height from the host top to the SVG bottom plus bottom padding. Place the card below the map if no position clears the touch targets and anchor. Elsewhere use the host height. Penalize overlap with the anchor and reuse unchanged coordinates. Dismiss on outside `click` and capture `Shift+Tab` from the first popover control to return focus to the trigger.

## Consequences

- Updating world SVG geometry requires re-checking East Asia label hit-rect placement.
