# ADR-0035: Market-data provenance, decision-review FX finality, and trailing P/E screening

## Status

Accepted

## Context

Analytics and valuation stages consume external Yahoo Finance and SEC EDGAR data where timestamps, ticker prefixes, FX settlement boundaries, library metadata calls, and XBRL filing scale tags exhibit non-obvious quirks that can silently flip settled verdicts or emit extreme valuation spikes.

## Decision

1. **Decision-review FX finality ([`hub/backend/tests/unit/test_decision_review.py`](../../hub/backend/tests/unit/test_decision_review.py)).**
   - [Fill amounts](../../hub/backend/src/trading_max/analytics/ledger.py#L164-L192) use FX available at execution. For non-sterling closes, wait for the day's FX bar to finish at UTC midnight. Follow [ADR-0002](0002-decision-review-and-campaign-analytics.md) for missing rates and FX holidays. Ignore any rate published for a day when none was due.
   - [`build_decision_review`](../../hub/backend/src/trading_max/analytics/decision_review.py#L373-L385) fixes the horizon at the 20th exchange session after the decision. Pending sessions keep their place. If the starting session lacks a final GBP value, `observed_days` is zero. Otherwise it counts subsequent sessions through the latest final or settled close, including intervening gaps. A [pending latest close](../../hub/backend/tests/unit/test_decision_review.py#L342-L377) adds no day until it settles or a later close becomes final.
   - The horizon needs a valued start, a final 20th close and [valued dividends](../../hub/backend/tests/unit/test_decision_review.py#L396-L412) in the window. [Even 21 observed days](../../hub/backend/tests/unit/test_decision_review.py#L380-L393) can leave `horizon_complete` false when day 20 lacks FX.
2. **Reuse `yfinance` history response metadata ([`hub/backend/tests/unit/test_decision_review.py`](../../hub/backend/tests/unit/test_decision_review.py)).** Read `ticker._price_history._history_metadata` (with graceful `None` fallback) directly from the `Ticker.history()` request rather than calling `Ticker.get_history_metadata()`, which triggers a second HTTP request fetching five days of hourly bars just to read exchange metadata.
3. **Trailing P/E EDGAR scale-error and segment-jump screening ([`hub/backend/tests/unit/test_trailing_pe.py`](../../hub/backend/tests/unit/test_trailing_pe.py)).**
   - Ignore a single 10-Q whose per-share values are mis-tagged in thousands until the issuer repeats it consistently: for a loss-making issuer, `-100` instead of `-0.1` induces an offsetting `~+100` implied Q4 in the subsequent 10-K that cancels inside the 4-quarter window and then surfaces a year later as a bogus `~+100` trailing EPS once the bad quarter rolls off.
   - In `TrailingPeHistory._screen`, update the reference multiple unconditionally on a `>5x` break across consecutive EPS readings, deliberately withholding both the jumping reading and the returning reading because a single discontinuity does not establish which side is corrupt.
4. **Analyst estimate adapter clock ([`hub/backend/tests/unit/test_estimate_history.py`](../../hub/backend/tests/unit/test_estimate_history.py)).** Leave `provider_as_of` as `None` when archiving analyst payloads whose `asOf` timestamp comes from Trading Max's own adapter clock rather than the upstream market-data provider.
5. **Mainland China Yahoo index symbols ([`hub/backend/tests/unit/test_index_registry.py`](../../hub/backend/tests/unit/test_index_registry.py)).** Exempt verified mainland China index symbols (`000300.SS`, `000001.SS`, `399001.SZ`, `399006.SZ`) from the rule that Yahoo index tickers begin with `^`, because Yahoo publishes those indices under equity-like `.SS`/`.SZ` symbols.

## Consequences

- The latest GBP result can lag the exchange close until UTC midnight or longer if rates are missing. A late holiday quote cannot change it.
- Relying on `yfinance`'s private `_history_metadata` attribute avoids doubling cold-cache HTTP requests; the `None` fallback protects against upstream internal renames.
- Trailing P/E screening conservatively withholds one extra transition segment around `>5x` jumps rather than displaying potentially corrupt multiples.
