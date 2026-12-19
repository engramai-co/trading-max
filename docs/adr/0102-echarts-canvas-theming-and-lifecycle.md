# ADR-0102: ECharts canvas theming, security, lifecycle, and accessibility

## Status

Accepted

## Context

Charts use ECharts 6 (`^6.1.0`) rendered onto Canvas 2D through ZRender. Unlike HTML and SVG, Canvas 2D cannot resolve CSS `var(...)` aliases and ignores `font: inherit` (falling back to 10 px), and ZRender requires uniform legacy sRGB `rgb()`/`rgba()` colour strings across all supported engines (newer browsers may accept CSS Color 4 inputs such as `oklch(...)` in `CanvasRenderingContext2D.fillStyle` and preserve non-RGB serialization, whereas older engines or non-DOM test runtimes lack Canvas 2D `oklch(...)` parsing). Raw HTML tooltips also introduce an HTML injection sink if enabled. In addition, ECharts treats `setOption(..., { notMerge: true })` as a brand-new model (replaying entrance animations despite `animationDurationUpdate: 0`), and live snapshot refreshes can disrupt a user who is actively inspecting a chart.

## Decision

1. **CSS colour resolution and SSR palette gating** (`apps/web/ui/charts/canvas-colour.ts:44-102`, `apps/web/ui/charts/palette.ts`; tested in `apps/web/ui/charts/theme.test.ts:14-38`, `apps/web/lib/color-tokens.test.ts`):
   - Normalize computed CSS custom properties into uniform legacy `rgb()`/`rgba()` sRGB strings for ZRender via capability probing (`toCanvasColour`): parse hex and `rgb()`/`rgba()` directly (`readRgb`), otherwise probe an offscreen 1×1 `CanvasRenderingContext2D` in `resolveInBrowser` (`canvas-colour.ts:71-94`), and finally fall back to pure-JS `readOklch` (`canvas-colour.ts:44-69`) when no Canvas 2D context is available (such as Node/Vitest) or the engine rejects `oklch(...)`.
   - In `resolveInBrowser`, write two distinct sentinel colours (`rgb(1, 2, 3)` and `rgb(4, 5, 6)`) before assigning the candidate colour so valid keywords serializing to either sentinel still resolve despite `fillStyle` silently ignoring unrecognised values. When accepted, parse `probe.fillStyle` via `readRgb` if already RGB/hex, or paint a 1×1 pixel and read back RGBA bytes via `getImageData` when the engine serializes a non-RGB syntax (such as `oklch(...)`).
   - During SSR, return `var(--token)` strings with `ready: false` (usable by HTML and SVG) and defer canvas initialization until `ready: true` so ECharts never receives raw `var()` or `oklch()` strings or the wrong colour-scheme palette.

2. **Explicit canvas typography and single Luma theme layer** (`apps/web/ui/charts/font.ts`, `apps/web/ui/charts/theme.ts`):
   - Pass an explicit `FONT_STACK` to every chart text style so canvas labels match DOM typography instead of defaulting to 10 px.
   - Route every chart instance through `applyLumaChartTheme` to guarantee canvas-safe RGB colours, product typography, 12 px muted tickless axes, hairline horizontal gridlines, 2 px primary lines, 6 px hover dots, themed slider `dataZoom`, and `renderMode: "richText"` tooltips with no HTML sink.
   - Research price controls zoom from the live chart. Reuse the in-memory range when rebuilding the chart and read session storage only to restore a range for the selected security and interval.
   - Enable `alignMinLabel`/`alignMaxLabel` only on horizontal axes that are non-category or have `boundaryGap === false`, keeping edge ticks inside without shifting labels centred beneath bars.

3. **React `ReadingCard` overlays instead of HTML tooltip sinks** (verified in `apps/web/e2e/decision-review.spec.ts`):
   - Interactive decision-timeline and rich chart readings render through the shared React `ReadingCard` overlay (`.mx-reading-tooltip > .mx-reading`) rather than an ECharts HTML string tooltip sink, preserving React escaping, shared styling, and accessibility.

4. **Instance lifecycle, animation suppression, and reading boundary** (`apps/web/ui/charts/use-echarts.ts`, `apps/web/ui/charts/reading.ts`; tested in `apps/web/workspace/chart-readout.test.ts`):
   - Guard ECharts initialization with `canvas !== canvasEl` because React invokes callback refs during commit, before the element lands in React state.
   - Pass `animation: false` on option replacement updates with `{ notMerge: true }` so ECharts does not replay initial entrance animations on theme switches or data updates.
   - Coordinate active readers in `ReadingBoundary` (`useReadingBoundary`) so a portfolio holds a stable complete snapshot while a chart or its records are being inspected.

5. **Chart ARIA live-region and non-text contrast contracts** (`apps/web/e2e/chart-reading.spec.ts`, `apps/web/lib/color-tokens.test.ts`):
   - Announce explicit touch selections (and keyboard navigation) in the live region while keeping transient mouse hover silent so screen readers are not flooded.
   - Verify `--muted-foreground` against `--card` meets at least 3:1 contrast because the neutral aggregate allocation slice is identified by its muted-ink edge.

## Consequences

- Eliminates raw HTML tooltip injection sinks across all charts and prevents SSR colour flashes or invalid ZRender colour parses.
- Theme changes and live data updates replace options cleanly without double-initialization races or replayed entrance animations.
- Updating typography tokens or allocation surface colours requires keeping `FONT_STACK` and the 3:1 neutral-edge contrast check in sync.
