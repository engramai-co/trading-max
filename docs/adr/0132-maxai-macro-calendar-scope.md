# ADR-0132: Default scope for macro-only MaxAI calendars

## Status

Accepted

## Context

The macro publication is independent of account data. Its calendar results and citations use
the shared event envelope, which requires an authorized scope.

## Decision

For macro-only intent reads without explicit or page-bound scope, prefer the authorized
`broker_total` scope and fall back to the first authorized scope in the account scope order.
Keep scope validation for explicit selections and account-dependent queries. The fallback
supplies envelope and citation metadata while the read stays on the macro publication.
