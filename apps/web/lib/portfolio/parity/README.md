# Python portfolio math parity

Regenerate synthetic parity fixtures from the repo root using Node 22 when web portfolio math changes, updating the Python port (`hub/backend/src/trading_max/portfolio_math/`) together:

```sh
UPDATE_PORTFOLIO_PARITY=1 npm --prefix apps/web test -- lib/portfolio/parity
uv run pytest hub/backend/tests/portfolio_math
```

Normal web tests compare committed fixture bytes with TypeScript results; `hub/backend/tests/portfolio_math` runs the same inputs against Python. Do not edit expected values by hand or use real account data.

## Fixture encoding and tolerances

- Each case records the Python function name, scenario, TypeScript arguments and result (`select_portfolio_history` takes a selection object; opening cases prepare their snapshot first).
- Timeline segments use the web timeline codec losslessly, decoded independently in Python tests.
- Undefined object fields are omitted; explicit `null` stays `null`; root `undefined` encodes as `{"$js":"undefined"}` (`deepest_drawdown` returns `None`). The envelope preserves `NaN`, `±Infinity` and `-0`.
- Dates, strings, nulls, booleans, signed zeros and integers compare exact. Non-integral floats use `abs_tol=1e-9`, `rel_tol=1e-12` (no field exceptions).

## Python entry points

Pass camelCase history dicts produced via `model_dump(mode="json", by_alias=True, exclude_none=True, exclude_defaults=True)`. Use `"1W"` for UI **5D** and `"ALL"` for **All**:

- `select_portfolio_history(range=..., scope=..., daily=..., intraday=..., as_of=..., require_cash_flows=...)`
- `portfolio_money(points, scope)` — period P&L, contributions, value changes and drawdown.
- `prepare_history(snapshot, {"range": ..., "scope": ...})` and `pnls_at(prepared, instants)` — cash-flow-reconciled history keeping run ID, data revision and source count.
- `return_periods(points, scope, as_of=None)`, `in_range`, `benchmark_comparison(points, scope, series, names)`, `period_return`, `drawdowns(values, compounded=True)`, `deepest_drawdown`, `drawdown_episodes(values)`.

## Invariants

- Skips chart thinning, stroke rendering and pagination (which do not alter reported amounts).
- Truncates fractional timestamps to milliseconds before sorting; uses `Europe/London` calendar days. Legacy offset-less ISO timestamps default to UTC in Python (named instants reject missing offsets on both sides).
- **5D** (`"1W"`) counts five weekdays in Money & P&L, versus seven elapsed days in Returns; missing weekdays stay visible as gaps.
- Internal household transfers are already reflected in cumulative contribution fields; this module subtracts changes in those fields without rebuilding the ledger.
