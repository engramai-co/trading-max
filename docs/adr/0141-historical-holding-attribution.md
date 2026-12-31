# ADR-0141: Historical holding attribution

## Status

Accepted

## Context

The rolling five-day chain attributes the shares held between daily openings. Longer ranges first added each older day's recorded intraday moves from published snapshots. That left out every overnight move, every trade within a day and every day before snapshots carried attribution. Over a year most of the change stayed unattributed, and the named holdings ranked by an incomplete figure.

## Decision

The daily ledger replay already values every security on every day, so it also publishes [cumulative profit per security](../../hub/backend/src/trading_max/analytics/security_pnl.py) as `account/nav/securities_{a,b}.json`. Profit to a day is the holding's value plus all cash its trades and dividends moved until then. Interest and fees that belong to no security form one separate series. `nav-v11` introduced the series. [`nav-v12`](0007-historical-nav-and-cash-flow-replay.md) rebuilds it with the corrected cash flows and prices. A replay with an unsourced negative position or a missing price or rate publishes an empty series, which replaces the previous one and makes long ranges unavailable.

When the ledger, cash and share counts match the verified cash-flow history, [a daily NAV append](../../hub/backend/src/trading_max/application/nav_stages.py) adds each open holding's change in GBP value to its cumulative profit. It carries forward closed positions and cash income. A later observation on the same UTC day replaces that day's mark. A security history that has fallen behind daily NAV needs a ledger replay to fill the gap. An append alone cannot create missing history.

[Overview and MaxAI](../../hub/api/trading_max_api/projections/range_attribution.py) take the difference between two days for every range longer than 5D. The chart's first point determines the opening day. Attribution uses that day's close for a daily point and the previous close for an intraday point. The replay must reach that opening. Its days end at UTC midnight, so in summer the hour after London midnight counts towards the day before. Securities match by ISIN. From the replay's last observation to the live one, a holding with the same share count follows the broker's price. A holding traded since keeps its replayed profit and is listed as unreconciled until its ledger rows arrive.

1D and 5D keep the broker's own openings, which are closer to the chart than a daily close. They leave trades within a day in the residual.

## Consequences

In a [single-share example](../../hub/api/tests/test_nav_range_attribution.py) with no trades or cash flows, the previous close is £100, the first intraday chart point is £101 and the final value is £102. The chart gains £1 and the holding contributes £2. The −£1 residual reflects the different openings and folds into `Other` under [ADR-0070](0070-overview-return-attribution.md). The relative difference can be arbitrarily large when the chart change is near zero.

For chart periods, the split into local price and FX effects stays limited to 1D and 5D. A retained snapshot uses only its own ledger replay. Without one, its history remains readable and long-range attribution stays unavailable even after a later run publishes a replay.

Ledger replay no longer counts missing daily snapshots. We removed `HistorySnapshot.unavailableDays` and `FXSplit.unavailable_days` from the [HTTP contract](../api/README.md#holding-attribution-migration). Both were response fields. Stored snapshots need no migration.
