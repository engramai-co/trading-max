# ADR-0075: Research Quote Units, Exact Statement Keys, and TTM Math

## Status

Accepted

## Context

London feeds mix pence (`GBp`, `GBX`, `GBx`) with pounds (`GBP`), labels such as `Operation` and `Administration` contain `"ratio"`, negative prior periods invert naive growth signs, and partial periods skew annual totals.

## Decision

- Divide case-sensitive `GBp`, `GBX`, and `GBx` by `100` to reach `GBP` ([financial-values.ts](../../apps/web/workspace/financial-values.ts)).
- Classify statement units by normalized full keys. [`trailingStatement`](../../apps/web/workspace/financial-values.ts) requires four complete quarters for each TTM value. Use the appropriate opening or closing balance, sum flows, average share counts and leave ratios blank.
- [Business segments](../../apps/web/workspace/research-evidence.tsx#L38-L54) use annual data when `frequency=ttm`.
- [`reportedGrowth`](../../apps/web/workspace/research-math.ts) returns `null` on zero, missing or non-finite bases and divides by `Math.abs(previous)` on loss bases. `expirationSummary` returns `undefined` for a missing expiry.
- Preserve reverse-DCF bound sentinels, 52/53-week fiscal quarter matching, parallel-array pairing in `sensitivityPoints`, and exclusion of partial dividend years ([research-display.ts](../../apps/web/workspace/research-display.ts), [research-dividends.ts](../../apps/web/workspace/research-dividends.ts)).

## Consequences

- New statement metrics must be registered in `statementUnits`.
- [Analyst targets](../../apps/web/workspace/analyst-data.test.ts) require an explicit quote unit matching the displayed currency, including for non-GBP listings.
