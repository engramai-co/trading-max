# ADR-0073: Interactive Plot Touch Gestures, Strip Docking, and Accessibility

## Status

Accepted

## Context

Interactive ECharts plots must avoid hijacking mobile vertical scroll, keep touch strips clear of fixed chrome, preserve live zoom in fullscreen, and stay silent on pointer hover for screen readers.

## Decision

- Leave vertical scroll to the browser (`pan-y`); pan zoomable charts horizontally until a reading is `pinned` ([plot.tsx](../../apps/web/workspace/plot.tsx), [chart-zoom.ts](../../apps/web/workspace/chart-zoom.ts)).
- Shield option memos from inline `readout` literals via `hasReadout`, and distinguish `undefined` vs `null` on `actionsContainer` to avoid an inline toolbar flash.
- Position touch strips via one capture-phase scroll listener (`placeStrip`), docking under the top bar or dialog header, flipping above the mobile dock when covering the nearest mark, and sitting below the plot in fullscreen.
- Mount fullscreen through an inline portal, mark ancestor siblings `inert` and return focus to the fullscreen trigger on exit. [useECharts](../../apps/web/ui/charts/use-echarts.ts) restores saved zoom when the canvas changes and the chart supports zoom.
- Keep pointer hover silent. Announce explicit touch and keyboard readings. On Return comparison, `ArrowUp` and `ArrowDown` select the return and drawdown panes via `ReadingContext.grid` at the same date ([chart controls](../../apps/web/e2e/chart-controls.spec.ts)).
- In [Plot](../../apps/web/workspace/plot.tsx), pressing `Escape` on an unpinned reading suppresses hover until the pointer leaves. Pressing `Escape` on a pinned reading clears the pin without setting suppression. Moving at least one CSS pixel along either axis can then select another reading within the plot.
- Fall back clipboard export from multi-MIME TSV to plain `writeText`, and retain records pagination with lazy `keepMounted` ([chart-records.tsx](../../apps/web/workspace/chart-records.tsx)).

## Consequences

- Multi-pane charts opting into keyboard pane traversal must supply `keyboardPanes` and honour `ReadingContext.grid`.
- Check pointer movement after dismissal separately for hover and click-to-pin. The [keyboard popup](../../apps/web/e2e/chart-controls.spec.ts) and [pinned touch strip](../../apps/web/e2e/chart-tooltip.spec.ts) tests check dismissal only.
