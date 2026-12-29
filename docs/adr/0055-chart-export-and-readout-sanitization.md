# ADR-0055: Chart CSV Export Hardening and Readout Sanitization

## Status

Accepted

## Context

Provider-originated labels can trigger spreadsheet formula injection in CSV exports, and ECharts HTML tooltips or arbitrary inline styles create XSS sinks.

## Decision

- Prefix `'` in CSV export (`escape`) when text starts with optional whitespace followed by `=`, `+`, `-`, or `@` ([chart-export.ts](../../apps/web/workspace/chart-export.ts#L15-L19)).
- Replace ECharts' native HTML tooltips with React `ReadingCard` / `ReadingView` so provider text stays escaped ([reading-card.tsx](../../apps/web/workspace/reading-card.tsx), [review-decisions.tsx](../../apps/web/workspace/review-decisions.tsx), [review-decisions.test.ts](../../apps/web/workspace/review-decisions.test.ts#L414-L419)).
- In [chart-readout.ts](../../apps/web/workspace/chart-readout.ts), the swatch builder adds a single `--key` style only when the trimmed colour passes `COLOUR` (hex, RGB, HSL or a CSS variable). `ReadingNode.attrs` accepts arbitrary string pairs, so [ReadingView](../../apps/web/workspace/reading-card.tsx) builds its tree internally.

## Consequences

- Text cells with formula triggers gain a leading apostrophe. Numeric values retain their sign. [Readout tests](../../apps/web/workspace/chart-readout.test.ts) check that invalid colours leave the key unstyled and provider text stays escaped.
