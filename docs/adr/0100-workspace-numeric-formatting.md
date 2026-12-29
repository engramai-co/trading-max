# ADR-0100: Workspace Numeric Grouping, Typographic Minus, and Compact Units

## Status

Accepted

## Context

Cross-locale readings need consistent column scanning, proper minus typography, neutral tone on displayed zeros, and non-colliding Chinese compact axis ticks (where four significant digits merge close steps such as `1.2105亿` and `1.211亿`).

## Decision

- Use `en-GB` grouping across both `en` and `zh` readings ([reading-format.ts](../../apps/web/workspace/reading-format.ts)).
- Emit mathematical minus (`U+2212`) via `minus()` on readings, signed percentages, and localized chart labels, leaving legacy `currency()` unchanged. For compact axis labels, `compactTick()` applies `minus()` to the ICU text from `rawCompactTick()` ([reading-figures.ts](../../apps/web/workspace/reading-figures.ts), [data.ts](../../apps/web/workspace/data.ts#L50-L75)).
- Format `compactFigures.en` / `compactTicks.en` with `en-GB` compact notation (`maximumFractionDigits: 1`), `compactFigures.zh` in myriad units (`maximumSignificantDigits: 4`), and `compactTicks.zh` with `maximumFractionDigits: 4` so adjacent ticks stay distinct ([data.ts](../../apps/web/workspace/data.ts#L58-L73)).
- Compute `readingTone` *after* rounding so displayed zero has neither sign nor tone; let `telling()` add a third decimal only when compared values collide at two ([reading-format.ts](../../apps/web/workspace/reading-format.ts#L22-L27), [reading-format.ts](../../apps/web/workspace/reading-format.ts#L69-L73)).
- Runtime ICU parity comparison applies only to `keeps English figures exactly as before` in [data.test.ts](../../apps/web/workspace/data.test.ts#L102-L110) (`toLocaleString("en-GB", ...)` baseline across `bn`/`B`); other tests hardcode lowercase `en-GB` `m`/`bn` matching supported Node `engines` ([reading-format.test.ts](../../apps/web/workspace/reading-format.test.ts#L32), [research-options.test.ts](../../apps/web/workspace/research-options.test.ts#L95), [research-options.test.ts](../../apps/web/workspace/research-options.test.ts#L101-L104), [valuation-maintenance.test.ts](../../apps/web/workspace/valuation-maintenance.test.ts#L16)).

## Consequences

- Supported Node versions in `apps/web/package.json` `engines` are required for the hardcoded `m`/`bn` tests to pass.
