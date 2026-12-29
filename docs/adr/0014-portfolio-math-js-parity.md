# ADR-0014: Python Portfolio Math Parity with JavaScript Reference Semantics

## Status

Accepted

## Context

[`hub/backend/src/trading_max/portfolio_math/`](../../hub/backend/src/trading_max/portfolio_math/) mirrors the TypeScript reference implementation in [`apps/web/lib/portfolio/prepared.ts`](../../apps/web/lib/portfolio/prepared.ts). Naive Python equivalents diverge from ECMAScript and V8 behavior on edge cases involving Unicode whitespace, timestamp conversion and ISO date normalization, sort-tie ordering, `undefined` vs `null` object properties, and IEEE-754 signed zeros (`+0.0` vs `-0.0`). In addition, portfolio timeline charts need gap spans for leading and interior missing observations without shading past the latest observed mark, while still disclosing trailing gaps in coverage status.

## Decision

### 1. Timeline Coverage and Leading vs Trailing Gaps

In [`hub/backend/src/trading_max/portfolio_math/_calendar.py`](../../hub/backend/src/trading_max/portfolio_math/_calendar.py) (`timeline_coverage`), scan range and gap spans only from index `0` through `last` (the final observed bucket in `indexes`). Leading and interior `None` entries appear in `coverage['gaps']`, while trailing unobserved buckets are omitted from gap spans. `Coverage.status` is `empty` for no visible points and `single` for one. With at least two visible points, any missing bucket, including a trailing one, gives `partial`. Otherwise coverage is `complete`.

### 2. ECMAScript Scalar, Timestamp, and ISO Parsing Rules

For range selection, both implementations interpret legacy ISO snapshot times
without an offset as UTC. Explicit offsets are preserved. Benchmark comparisons
use the published daily `close` and leave gaps where a close is missing.

In [`hub/backend/src/trading_max/portfolio_math/_js.py`](../../hub/backend/src/trading_max/portfolio_math/_js.py):

| Rule | Symbol | Specification |
|---|---|---|
| Whitespace trimming | `_JS_WHITESPACE` (used by `numeric()`) | Define `_JS_WHITESPACE` explicitly as the ECMAScript `WhiteSpace` + `LineTerminator` character set (excluding `U+0085` NEXT LINE, which Python's `str.strip()` trims) and call `value.strip(_JS_WHITESPACE)`. |
| Epoch milliseconds | `epoch_ms` | Compute epoch milliseconds purely with integer arithmetic—`elapsed.days * DAY_MS + elapsed.seconds * 1000 + elapsed.microseconds // 1000`—avoiding `int(value.timestamp() * 1000)` IEEE-754 rounding drift on fractional milliseconds. |
| ISO date parsing (`exact=True`) | `_parse_iso` (`exact_instant`) | Validate `datetime(year, month, day)` directly and reject `hour == 24`, matching wall-clock round-trip rejection in `exactInstant`. |
| ISO date parsing (`exact=False`) | `_parse_iso` (`parse_date`) | Anchor at day `1` and add `(day - 1) * DAY_MS`, normalizing days `29`–`31` beyond month end and accepting `24:00` with zero minute, second, and fractional components to match V8 `Date.parse`. |

### 3. Timeline Tie-Breaking and Provenance Absence vs `null`

In [`hub/backend/src/trading_max/portfolio_math/history.py`](../../hub/backend/src/trading_max/portfolio_math/history.py) (`_timeline`):

- **Keep last tie in input order:** Select same-day boundary references with `sorted(same_day, key=lambda item: item[0] or 0)[-1][1]` instead of `max()`. Python's `max()` retains the first tied element, whereas the TypeScript reference stably sorts and picks the last—which changes whether `'T' in last_reference` holds when a date-only string and an intraday `'T'` timestamp collide at UTC midnight.
- **Distinguish omitted keys from explicit `null`:** When placing timeline provenance anchors, check `('valuationSource' in before) != ('valuationSource' in after)` in addition to `before.get('valuationSource') != after.get('valuationSource')`. In JavaScript, omitted `valuationSource` (`undefined`) and explicit `valuationSource: null` compare unequal (`undefined !== null`), whereas `dict.get()` collapses both to `None`.

### 4. IEEE-754 Signed-Zero Extrema

In [`hub/backend/src/trading_max/portfolio_math/math.py`](../../hub/backend/src/trading_max/portfolio_math/math.py):

- **`drawdowns`:** Match ECMAScript `Math.max` (which always selects `+0` over `-0`, independent of argument order) by replacing `high` when `value == high == 0 and copysign(1, value) > 0`.
- **`minimum_observed`:** Match ECMAScript `Math.min` (which returns `-0` whenever either tied zero is negative) by replacing `result` when `value == result == 0 and copysign(1, value) < 0`.

## Consequences

- Python and TypeScript/JavaScript portfolio calculations produce identical results across whitespace, timestamp, tie-break, provenance-anchor, and signed-zero corner cases without invoking a JavaScript runtime.
- `epoch_ms` performs deterministic floor-millisecond truncation with no floating-point precision loss for modern Unix epoch timestamps.
- Chart overlays shade leading and interior missing spans only. A timeline can have `partial` coverage and no shaded gaps.
- Contributors must preserve these seemingly non-idiomatic Python checks (such as explicit key presence and `copysign` zero comparisons) unless [`apps/web/lib/portfolio/prepared.ts`](../../apps/web/lib/portfolio/prepared.ts) changes in tandem.
- Verified by [`hub/backend/tests/portfolio_math/test_typescript_parity.py`](../../hub/backend/tests/portfolio_math/test_typescript_parity.py).
