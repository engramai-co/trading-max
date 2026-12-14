# ADR-0141: Historical holding attribution

## Status

Accepted

## Context

The rolling five-day chain covers opening-to-opening moves. Older snapshots preserve each account’s intraday contribution from 2 November 2026 onwards.

## Decision

[Overview and MaxAI](../../hub/api/trading_max_api/projections/range_attribution.py) use the selected publication’s five-day chain once. For earlier London weekdays, [the reader](../../hub/api/trading_max_api/artifacts.py) locates the last published manifest by UTC run ID, folding weekends into Friday. Pruning preserves these publications. The directory listing is cached in memory until it changes.

A day missing any requested account is unavailable for that selection. Never estimate earlier dates or bridge overnight gaps. Sum the measured contributions by account and broker instrument, preserving unknown FX splits.

## Consequences

The headline still covers the full range. Overview identifies missing days and leaves uncovered moves in the residual. MaxAI reports partial coverage with unavailable dates and withholds an exact endpoint split when dates are missing.
