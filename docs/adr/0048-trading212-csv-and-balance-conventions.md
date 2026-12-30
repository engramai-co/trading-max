# ADR-0048: Trading 212 CSV, Balance, and FX Replay Conventions

## Status

Proposed

## Context

Trading Max maintains an independent standard-library `Decimal` oracle in [independent_money_ledger.py](../../hub/api/tests/independent_money_ledger.py) and counterexample suite in [test_counterexamples_ledger_and_fx.py](../../hub/api/tests/test_counterexamples_ledger_and_fx.py) to verify Trading 212 Invest/ISA CSV export replay and account-summary baselines against production NAV reconstruction in [historical_nav.py](../../hub/backend/src/trading_max/analytics/historical_nav.py). Several external broker export quirks, test-fixture arithmetic conventions, and FX boundaries cannot be inferred from field names alone:

- Overlapping Trading 212 exports repeat rows across time while issuers occasionally change display names.
- The `Exchange rate` column in Trading 212 CSV exports has a counter-intuitive quote direction relative to settlement totals.
- Synthetic dividend and return-of-capital rows include the number of shares held on the distribution date.
- Account-summary payloads expose `cash.inPies` in two distinct layouts relative to `totalValue` and `investments.currentValue`.
- In the independent test ledger fixture, parsed Python `Decimal` values can retain signed `-0` unless folded to `0` before deduplication and string formatting.
- Historical NAV FX fetching uses a 14-day pre-start lookback (`historical_nav.py`), while the point-in-time FX staleness limit is 7 days ([fx.py](../../hub/backend/src/trading_max/analytics/fx.py) `MAX_FX_AGE` and `independent_money_ledger.py`).

## Decision

Unless noted as current production behaviour, items 1–5 document conventions in the independent test ledger ([independent_money_ledger.py](../../hub/api/tests/independent_money_ledger.py)):

1. **CSV deduplication key columns:** Ignore display `Name` only on rows that carry a security identity (`ISIN` or `Ticker`), because issuers can rename securities between overlapping exports. Cash and card rows retain `Name`, `Merchant name`, and `Merchant category` so distinct unkeyed rows never collapse (`_deduplicate_invest_exports`).
2. **CSV exchange-rate direction:** Treat Trading 212 `Exchange rate` as units of `Currency (Price / share)` per 1 unit of `Currency (Total)`. When the quote currency is `GBP` or `GBX`, convert the settlement total to GBP by multiplying by the settled rate and quote-unit factor rather than dividing (`_convert_row_total_to_gbp`).
3. **Invest and ISA cash actions (AUD-4.5)**. Production and the independent ledger treat distribution shares as informational. Only trades and split legs move shares. A per-share distribution rate cannot supply a fill price.
   - [Supported labels](../../hub/backend/src/trading_max/domain/transaction_actions.py) match the synthetic examples after trimming and case folding. Ordinary dividends count toward recovered cash. `Dividend adjustment` changes the cash balance separately.
   - In daily and intraday NAV, a split may report the same positive notional on both legs. Recognize exactly one close and one open at the same instant for the same security, with matching declared currencies, positive prices and quantities moving in opposite directions, and no result, tax or fee. Count only the share change. Other nonzero split totals remain unverified.
   - `Dividend (Return of capital)` adds to `CapitalReturnedGBP` and reduces the open campaign’s diluted cost once. Closed net result equals net sales plus returned capital less purchase cash. Keep broker-reported cost separate.
   - For an unmapped action in a full export, retain signed cash without assigning income or a share movement. Mark its valuation interval `unmapped_action`. Keep earlier returns and resume daily returns on clean intervals. Leave cumulative performance and net contributions spanning the gap unavailable. Narrow cash exports still require known actions.
4. **Account-summary pie-cash layouts.** `verify_broker_snapshot_baseline` accepts two layouts. Either `totalValue` includes `cash.inPies` separately alongside available cash, reserved cash and filled investments, or `investments.currentValue` includes it and the ledger reclassifies it as cash. Within reconciliation tolerance, a snapshot can match both layouts even when the exact figures appear to omit pie cash from both fields.
5. **Signed-zero folding in the test ledger fixture:** `_canonical_decimal` folds signed `-0` to `0` using `value + ZERO` (`Decimal("0")`) for parsed CSV quantities in `independent_money_ledger.py` (CFD deduplication keys and before `_canonical_decimal_str`). This is strictly a negative-zero canonicalization for ordinary fixture values, not a general `Decimal` scale, precision, or hash guarantee: in Python's default `Decimal` context, adding `Decimal(0)` changes positive exponents (for example `Decimal("1E+3") + Decimal(0)` changes the exponent from `3` to `0`) and rounds values exceeding 28 significant digits.
6. **Point-in-time FX (AUD-4.4)**. [ADR-0148](0148-point-in-time-fx.md) is implemented. The 14-day fetch lookback supplies earlier closes. Events use the previous completed close and completed synthetic days can use their own close. The maximum quote age is seven calendar days inclusive. Older rates suspend performance from the gap. Future quotes never fill earlier dates.

## Consequences

The [counterexamples](../../hub/api/tests/test_counterexamples_ledger_and_fx.py) check FX timing and cash actions against the independent ledger as ordinary regressions. [Synthetic statements](../../hub/backend/tests/unit/test_invest_cash_actions.py) also check share count, cash and capital recovery separately. The NAV producer version change triggers replay of older histories.

Real CSV labels still require local comparison with the corresponding broker statements for each export version. Retain only anonymized labels for fixtures.
