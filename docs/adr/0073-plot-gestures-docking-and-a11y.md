# ADR-0073: Interactive Plot Touch Gestures, Strip Docking, and Accessibility

## Status

Accepted

## Context

Interactive ECharts plots must avoid hijacking mobile vertical scroll, keep touch strips clear of fixed chrome, preserve live zoom in fullscreen, and stay silent on pointer hover for screen readers.

## Decision

- Leave vertical scroll to the browser (`pan-y`); pan zoomable charts horizontally until a reading is `pinned` ([plot.tsx](../../apps/web/workspace/plot.tsx), [chart-zoom.ts](../../apps/web/workspace/chart-zoom.ts)).
- Shield option memos from inline `readout` literals via `hasReadout`, and distinguish `undefined` vs `null` on `actionsContainer` to avoid an inline toolbar flash.
- Position touch strips via one capture-phase scroll listener (`placeStrip`), docking under the top bar or dialog header, flipping above the mobile dock when covering the nearest mark, and sitting below the plot in fullscreen.
- Mount fullscreen through an inline portal marking ancestor siblings `inert` so `useECharts` retains zoom.
- Never announce on pointer hover; suppress hover reopening after `Escape` until `onPointerLeave`; pass `{ grid }` from `keyboardPanes` on `ArrowUp`/`ArrowDown`.
- Fall back clipboard export from multi-MIME TSV to plain `writeText`, and retain records pagination with lazy `keepMounted` ([chart-records.tsx](../../apps/web/workspace/chart-records.tsx)).

## Consequences

- Multi-pane charts opting into keyboard pane traversal must supply `keyboardPanes` and honour `ReadingContext.grid`.
