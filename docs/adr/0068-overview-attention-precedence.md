# ADR-0068: Overview Attention Strip Precedence and Outage Deduplication

## Status

Accepted (pipeline attention strip retired by [ADR-0146](0146-decouple-operational-status-from-product-ui.md))

## Context

The original Overview grouped downstream failures under one upstream outage notice. Holding signals describe individual investments and remain useful independently of pipeline alerts.

## Decision

- [ADR-0146](0146-decouple-operational-status-from-product-ui.md) retired the Overview attention strip and its `/refresh/attention` polling. Admin handles operational alerts.
- [Evaluate thresholds](../../apps/web/workspace/attention.ts) inclusively in each metric's native units. Rank equities and funds together by severity and flag up to four holdings. Keep [every triggered reason](../../apps/web/workspace/attention.test.ts) for each flagged holding.

## Consequences

- The [holdings ledger](../../apps/web/workspace/overview-holdings.tsx#L150-L182) shows the reasons alongside the affected readings, including both score and RSI when both thresholds are crossed.
