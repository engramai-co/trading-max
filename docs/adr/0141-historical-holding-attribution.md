# ADR-0141: Historical holding attribution

## Status

Accepted

## Context

The rolling five-day chain attributes the shares held between daily openings. Longer ranges first added each older day's recorded intraday moves from published snapshots. That left out every overnight move, every trade within a day and every day before snapshots carried attribution. Over a year most of the change stayed unattributed, and the named holdings ranked by an incomplete figure.

## Decision

The daily ledger replay already values every security on every day, so it also publishes [cumulative profit per security](../../hub/backend/src/trading_max/analytics/security_pnl.py) as `account/nav/securities_{a,b}.json`. Profit to a day is the holding's value plus all cash its trades and dividends moved until then. Interest and fees that belong to no security form one separate series. `nav-v11` rebuilds existing histories to create it. A replay with an unsourced negative position or a missing price or rate publishes an empty series, which replaces the previous one and makes long ranges unavailable.

[Overview and MaxAI](../../hub/api/trading_max_api/projections/range_attribution.py) take the difference between two days for every range longer than 5D. The range opens where its chart does. A chart that starts with a daily value opens at that day's close, and one that starts within a day opens at the close before it. The replay must reach that opening. Its days end at UTC midnight, so in summer the hour after London midnight counts towards the day before. Securities match by ISIN. From the replay's last observation to the live one, a holding with the same share count follows the broker's price. A holding traded since keeps its replayed profit and is listed as unreconciled until its ledger rows arrive.

1D and 5D keep the broker's own openings, which are closer to the chart than a daily close. They leave trades within a day in the residual.

## Consequences

The securities and the interest explain the period's change except for valuation timing. Replayed closes and the broker's marks differ at a range's opening by a few percent of the change at most. The split into local price and FX effects stays limited to 1D and 5D. Range attribution is unavailable until the first replay after an upgrade. `unavailable_days` stays in the API contract but is no longer filled.
