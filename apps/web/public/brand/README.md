# Brand assets

Solid `T + M` monogram: the `T` bar spans the full width, its stem stands flat between the `M` legs, and the `M` diagonals carry the accent colour.

- Light: `#17191c` (`T` and `M` legs), `#1768e5` (`M` diagonals).
- Dark: `#f2f3f5` and `#5b9dff`.

## Files

- `trading-max-primary.png` — design-review reference; `trading-max-mark.png` — 1024 px symbol raster.
- `trading-max-symbol.svg` / `trading-max-symbol-mono.svg` — standalone colour and `currentColor` symbols.
- `trading-max-lockup.svg` / `trading-max-lockup-dark.svg` — horizontal wordmark lockups (system sans fallback).
- `trading-max-app-icon.svg` — white icon tile source.
- `trading-max-apple-touch-icon.png` — 180 px full-bleed iOS home-screen icon.
- `trading-max-icon-192.png`, `trading-max-icon-512.png`, `trading-max-icon-maskable-512.png` — PWA manifest icons (`apps/web/app/manifest.ts`).
- `trading-max-social.svg` — 1200 × 630 social preview.
- `trading-max-engram-lockup.svg` — optional `an Engram project` lockup.

`apps/web/app/icon.svg` switches with system appearance; the workspace rail renders the same paths from `apps/web/ui/brand-mark.tsx`. (Frozen `apps/desktop/splash/icon*.svg` assets are retired with the desktop App.)

## Rules

Keep the stem flat-ended and gaps between bar, legs and stem open. Do not add candlesticks, arrows, coins, bull/bear motifs or currency symbols. Do not substitute product status colours for brand colours.
