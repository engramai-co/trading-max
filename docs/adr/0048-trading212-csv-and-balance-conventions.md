# ADR-0048: Trading 212 CSV, Balance, and FX Replay Conventions

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

Trading Max maintains an independent standard-library `Decimal` oracle in [independent_money_ledger.py](../../services/api/tests/independent_money_ledger.py) and counterexample suite in [test_counterexamples_ledger_and_fx.py](../../services/api/tests/test_counterexamples_ledger_and_fx.py) to verify Trading 212 Invest/ISA CSV export replay and account-summary baselines against production NAV reconstruction in [historical_nav.py](../../backend/src/trading_max/analytics/historical_nav.py). Several external broker export quirks, test-fixture arithmetic conventions, and FX boundaries cannot be inferred from field names alone:

- Overlapping Trading 212 exports repeat rows across time while issuers occasionally change display names.
- The `Exchange rate` column in Trading 212 CSV exports has a counter-intuitive quote direction relative to settlement totals.
- Dividend and return-of-capital rows in Trading 212 CSV exports populate `No. of shares` with held share count rather than a share-quantity change.
- Account-summary payloads expose `cash.inPies` in two distinct layouts relative to `totalValue` and `investments.currentValue`.
- In the independent test ledger fixture, parsed Python `Decimal` values can retain signed `-0` unless folded to `0` before deduplication and string formatting.
- Historical NAV FX fetching uses a 14-day pre-start lookback (`historical_nav.py`), while the point-in-time FX staleness limit is 7 days ([fx.py](../../backend/src/trading_max/analytics/fx.py) `MAX_FX_AGE` and `independent_money_ledger.py`).

## Decision

Unless noted as current production behaviour, items 1–5 document conventions in the independent test ledger ([independent_money_ledger.py](../../services/api/tests/independent_money_ledger.py)):

1. **CSV deduplication key columns:** Ignore display `Name` only on rows that carry a security identity (`ISIN` or `Ticker`), because issuers can rename securities between overlapping exports. Cash and card rows retain `Name`, `Merchant name`, and `Merchant category` so distinct unkeyed rows never collapse (`_deduplicate_invest_exports`).
2. **CSV exchange-rate direction:** Treat Trading 212 `Exchange rate` as units of `Currency (Price / share)` per 1 unit of `Currency (Total)`. When the quote currency is `GBP` or `GBX`, convert the settlement total to GBP by multiplying by the settled rate and quote-unit factor rather than dividing (`_convert_row_total_to_gbp`).
3. **Dividend and capital-return share counts (independent ledger fixture only; AUD-4.5 planned):** In `replay_invest_or_isa_csv`, Trading 212's `No. of shares` column on dividend and return-of-capital rows carries the held share count on the distribution date, so the independent test ledger forces `qty_delta` to `ZERO`. This documents the independent ledger's share-count interpretation only—not a production return guarantee across all broker dividend labels. Today, `historical_nav.py` includes only `"dividend (dividend)"` in `CASH_INCOME_ACTIONS`; the planned AUD-4.5 handling for other populated-share dividend labels, unknown dividend/cash actions, and `"Dividend (Return of capital)"` remains unimplemented and is tracked as `strict=True`, `raises=KnownDefectFailure` xfails in `test_counterexamples_ledger_and_fx.py`.
4. **Account-summary pie-cash layouts:** Accept both valid Trading 212 `cash.inPies` layouts when reconciling `totalValue`: (a) `totalValue` counts `cash.inPies` separately on top of core cash plus filled investments, or (b) `totalValue` leaves out separate `inPies` because it is either embedded in `investments.currentValue` (reclassified to cash) or omitted from `totalValue` entirely (`verify_broker_snapshot_baseline`).
5. **Signed-zero folding in the test ledger fixture:** `_canonical_decimal` folds signed `-0` to `0` using `value + ZERO` (`Decimal("0")`) for parsed CSV quantities in `independent_money_ledger.py` (CFD deduplication keys and before `_canonical_decimal_str`). This is strictly a negative-zero canonicalization for ordinary fixture values, not a general `Decimal` scale, precision, or hash guarantee: in Python's default `Decimal` context, adding `Decimal(0)` changes positive exponents (for example `Decimal("1E+3") + Decimal(0)` changes the exponent from `3` to `0`) and rounds values exceeding 28 significant digits.
6. **FX fetch window vs. 7-day valuation age limit (planned target; AUD-4.4 known defect):** Keep the 14-day pre-start FX fetch lookback (`start_day - pd.Timedelta(days=14)` in `historical_nav.py`) distinct from the 7-day maximum point-in-time forward-fill age limit (`MAX_FX_AGE = timedelta(days=7)` in `fx.py`; `max_age_days=7` in `independent_money_ledger.py`'s `resolve_point_in_time_fx`).
   - **Planned target (enforced by the independent ledger):** An FX quote 8–14 days old is inside the fetch window for completeness, yet exceeds the 7-day valuation age limit and should suspend performance rather than be forward-filled.
   - **Current production behaviour (known defect AUD-4.4):** `historical_nav.py` currently aligns fetched FX series with `.reindex(days).ffill().bfill()`, so quotes older than 7 days are still forward-filled (and leading gaps are backfilled from future quotes) instead of suspending performance. `test_stale_prior_fx_beyond_age_limit_suspends_performance` (and sibling AUD-4.4 counterexamples in `test_counterexamples_ledger_and_fx.py`) therefore remain `@pytest.mark.xfail(strict=True, raises=KnownDefectFailure)` until AUD-4.4 is implemented.

## Consequences

- The independent ledger captures Trading 212 CSV export rules without silently merging unkeyed cash/card rows, inverting FX conversions, or double-counting distribution shares or pie cash, while keeping planned audit targets (`AUD-4.4`, `AUD-4.5`) visibly distinct from current production behaviour.
- Implementing `AUD-4.4` must keep the 14-day fetch lookback and the 7-day staleness limit separate and turn the `AUD-4.4` strict xfails into passing production assertions.
- Implementing `AUD-4.5` must lift the planned dividend-label, unknown-action isolation, and return-of-capital behaviour from the independent oracle into production NAV reconstruction.
- References: [independent_money_ledger.py](../../services/api/tests/independent_money_ledger.py), [test_counterexamples_ledger_and_fx.py](../../services/api/tests/test_counterexamples_ledger_and_fx.py), [historical_nav.py](../../backend/src/trading_max/analytics/historical_nav.py), [fx.py](../../backend/src/trading_max/analytics/fx.py).
