# ADR-0148: Use completed exchange rates in daily NAV replay

## Status

Accepted

## Context

Aligning rates to valuation dates discarded pre-ledger closes. Filling from later quotes then changed earlier deposits.

## Decision

Use sterling settlement totals or a broker rate with a proven GBP or GBX leg. Keep native wallet balances. FX closes become available at the following UTC midnight. Events use earlier closes even if posted later. Completed synthetic days include their own close. Allow seven calendar days from the close date, inclusive.

Compare native fills for matching currencies. Carry the native price across holidays and convert at the valuation day's rate. Decision review retains pending sessions within the same limit.

Fail reconstruction when required FX history has no completed close. A replay with a single valuation day also fails on any required FX gap, including a stale close. The recovery path preserves prior valuations.

For individual gaps across multiple valuation days, record source, currency, quote date and limit in `FxEvidence`. Leave affected amounts blank and mark returns `unavailable_fx` from that interval. The [unsourced negative position status](0149-unsourced-positions.md) takes precedence. Keep earlier verified returns and broker marks. Retry on refresh and rebuild legacy flows.
