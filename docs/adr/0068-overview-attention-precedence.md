# ADR-0068: Overview Attention Strip Precedence and Outage Deduplication

## Status

Accepted

## Context

When upstream sync pipelines fail, downstream performance queries fail alongside them, and holding-level threshold alerts would compete with stale-data warnings if shown with equal priority.

## Decision

- Reserve the top Overview `Attention` strip for pipeline health ahead of holding figures ([attention.ts](../../apps/web/workspace/attention.ts), [attention.test.ts](../../apps/web/workspace/attention.test.ts), [overview.tsx](../../apps/web/workspace/overview.tsx)).
- Deduplicate downstream `performance` failures when a full-sync `accounts` outage is already active.
- Evaluate holding attention thresholds inclusively while preserving each metric's native unit convention (points, decimal shares, `trackingPp`), capping displayed holdings across equities and funds while retaining every crossed threshold fact for each included holding.

## Consequences

- A single sync outage produces one actionable notice rather than cascading duplicate warnings.
- Included holdings always report all reasons they triggered instead of silently dropping secondary threshold breaches.
