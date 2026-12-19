# ADR-0075: Research Quote Units, Exact Statement Keys, and TTM Math

## Status

Accepted

## Context

London feeds mix pence (`GBp`, `GBX`, `GBx`) with pounds (`GBP`), labels such as `Operation` and `Administration` contain `"ratio"`, negative prior periods invert naive growth signs, and partial periods skew annual totals.

## Decision

- Divide case-sensitive `GBp`, `GBX`, and `GBx` by `100` to reach `GBP` ([financial-values.ts](../../apps/web/workspace/financial-values.ts)).
- Classify `statementUnits` with an exact-key allowlist rather than substring matching.
- Require four complete quarters for TTM (preserving stock, flow, ratio, and share-average rules), falling back `frequency=ttm` to annual for segments ([research-math.ts](../../apps/web/workspace/research-math.ts), [research-financials.tsx](../../apps/web/workspace/research-financials.tsx)).
- In `reportedGrowth`, return `null` on zero/missing/non-finite bases and divide by `Math.abs(previous)` on loss bases; return `undefined` from `expirationSummary` instead of inheriting all-expirations totals.
- Preserve reverse-DCF bound sentinels, 52/53-week fiscal quarter matching, parallel-array pairing in `sensitivityPoints`, and exclusion of partial dividend years ([research-display.ts](../../apps/web/workspace/research-display.ts), [research-dividends.ts](../../apps/web/workspace/research-dividends.ts)).

## Consequences

- New statement metrics must be registered in `statementUnits`.
- Analyst targets require an explicit quote unit matching the displayed currency, including for non-GBP listings.
