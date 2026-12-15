# ADR-0068: Overview Attention Strip Precedence and Outage Deduplication

## Status

Accepted (pipeline attention strip retired by [ADR-0146](0146-decouple-operational-status-from-product-ui.md))

## Context

When upstream sync pipelines fail, downstream performance queries fail alongside them, and holding-level threshold alerts would compete with stale-data warnings if shown with equal priority.

## Decision

- *(Retired by [ADR-0146](0146-decouple-operational-status-from-product-ui.md))* The top Overview `Attention` strip (`attentionItems`, `/refresh/attention`) previously surfaced pipeline outages and stale-data warnings; operational alerts now live exclusively in `admin/`.
- Evaluate holding attention thresholds inclusively while preserving each metric's native unit convention (points, decimal shares, `trackingPp`), capping displayed holdings across equities and funds while retaining every crossed threshold fact for each included holding ([attention.ts](../../apps/web/workspace/attention.ts), [attention.test.ts](../../apps/web/workspace/attention.test.ts)).

## Consequences

- A single sync outage produces one actionable notice rather than cascading duplicate warnings.
- Included holdings always report all reasons they triggered instead of silently dropping secondary threshold breaches.
