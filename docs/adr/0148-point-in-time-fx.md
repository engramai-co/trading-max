# ADR-0148: Use completed exchange rates in daily NAV replay

## Status

Accepted

## Context

Aligning rates to valuation dates before filling gaps discarded the last
pre-ledger close. A later quote could then change an earlier deposit.

## Decision

Use the broker's sterling settlement total or a rate with a proven GBP or
GBX leg. A conversion between foreign currencies gives no sterling rate.
Keep cash in its own wallet currency until valuation.

Daily FX closes become available at the following UTC midnight. An event
uses the latest valid close strictly before its UTC date, even when posted
to a later interval. A completed synthetic day includes its own closing
rate. Broker marks retain the reported values. The maximum age is seven
calendar days from the closing date, inclusive.

For foreign listings, compare native fills when the quote currency matches.
Carry the native price across non-trading days and convert at the valuation
day's rate. Decision review keeps its pending-session rules within the same
age limit.

The NAV CSV records the source, currency, date and limit in `FxEvidence`.
A missing or expired rate leaves affected amounts blank. From that interval
`PerformanceStatus` is `unavailable_fx` and the cash-flow timeline is
unverified. The next replay retries missing evidence and upgrades legacy
reconstructions. Earlier verified intervals and broker valuations survive.
