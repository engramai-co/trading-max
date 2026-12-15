# Data and metric conventions

[Documentation](../README.md) · [Third-party notices](../../THIRD_PARTY_NOTICES.md) · [Privacy](../../PRIVACY.md)

## Sources

Trading 212 supplies read-only account and transaction data. Public adapters fetch Yahoo Finance-compatible market data, SEC filings, HMRC registers and supported ETF issuer holdings. Optional user keys enable **Alpaca** US market data and **EODHD** daily index history (`TOPX.INDX`, `HSTECH.INDX`, `CSI300.INDX`, `KOSPI200.INDX`, 20 calls/UTC day; see [Research guide](research.md)). Missing data is never fabricated.

## Optional Alpaca market data

Configure in **Settings → Accounts & data → Market data** (test connection, then **Save and enable**; changes take effect without restarting). Uses read-only `GET` requests to `data.alpaca.markets`; credentials live in the OS credential manager.

- **Markets & charts:** eligible US stocks and ETFs use real-time **IEX** for regular-session intraday marks/charts and delayed **SIP** for closes/daily bars (split-adjusted for US breadth; split-and-dividend-adjusted for confirmed held US ETFs, the 7 curated US reference ETFs `QQQ`/`QQQM`/`VEA`/`MTUM`/`EEM`/`SMH`/`SOXX` and `SPY`/`VOO`/`QQQ`/`VT`). Indices, non-US listings and FX remain on Yahoo Finance; unavailable symbols fall back to Yahoo for the whole series.
- **NAV reconstruction:** uses raw SIP 5-minute bars and BOATS 1-minute overnight bars. A hardcoded **16-minute delay cutoff** applies unconditionally to recent SIP and BOATS history requests (for 15-minute delay plus clock drift). During overnight sessions, prices older than **10 minutes** are rejected even when an older Yahoo hourly bar exists.
- **Rate budget:** shared rolling limit of **180 requests/min** per workspace; waiting reconstruction calls cap at **165 requests/min** to reserve 15 requests/min headroom for live quote requests (which fall back to Yahoo when exhausted).
- **Provenance:** full replays write per-symbol/feed coverage and failures to `account/nav/market_data.json`.

## Units, periods and returns

- Displayed currency labels always govern (`GBP` vs `USD` are not interchangeable). `k`/`m`/`bn` abbreviate display figures; detail tables preserve full precision.
- Annual, quarterly, TTM, forecast and summary observations remain separate. Weighted-average shares support per-share ratios; period-end shares represent point-in-time counts.
- **Money P&L** subtracts net external deposits from value change; percentage mode divides by positive opening value. **Time-weighted return (TWR)** compounds flow-adjusted daily period returns.
- **Intraday valuation & display buckets:** evaluated every 10 minutes combining observed broker marks (precedence on ties) with ledger reconstruction. Display buckets: `1D` 10 m, `5D` (`1W`) 30 m, `1M` 1 h, `3M` 2 h, `6M` 4 h, `YTD` dynamic (daily beyond 6 m), `1Y`/`All` (`ALL`) daily ([range table](portfolio.md#read-money-and-pl)). Calculations use every stored point before display sampling.
- **Reconstruction freshness:** picks the newest completed bar across hourly and fine feeds. Active sessions begin at actual open. Hourly fallback allows up to 2 hours (2 bars); minute-only allows 2 bars; weekend/holiday carry requires a close within `2 × cadence` and `age ≤ 4 days`. See [portfolio & broker architecture](../architecture/portfolio-and-broker.md).

## Ledger settlement currency and CFDs

- Amounts convert from their **recorded settlement currency** (not quote or headline currency). Pence convert at `100 GBX = 1 GBP`.
- Trading 212 CSV `Total` is the settled net cash amount **including** currency conversion fees; fees are shown as a separate breakdown without double-counting.
- Verified broker GBP conversion rates take precedence; otherwise the latest completed daily FX close before the event (max age **7 days**) is used as an estimate. Missing FX leaves only dependent metrics unavailable (never `0`).
- **Imported CFDs** follow the same GBP rules (`0.00000001` GBP precision, half-even rounding, remainder in final allocated share). Missing net results or fees return `monetary_data_unavailable`. Financing and dividend costs count once (direct trade link first, then holding-period closed-quantity allocation, remainder in an explicit unallocated bucket).

## Deposit and withdrawal verification

`RefreshState` (attached to the `intraday`/`live` and `performance` schedules on `/v1/refresh-state`) counts retained valuation points in the current snapshot missing verified cash-flow coverage at each account's observation time. `no_snapshot` means no snapshot has been published yet; `0` with no retained points means an empty history. Cash-flow coverage does not certify intraday TWR.

## Decision review

Scores each buy and sell (ticker, side, trading day) in GBP against not trading, using split-adjusted closes plus subsequent dividends on the listing's completed regular exchange sessions (weekdays if exchange unknown). Non-GBP closes use that day's final FX rate; weekends, Dec 25, Jan 1, Good Friday and Easter Monday carry the prior final rate.

Missing provider closes or FX keep a decision observing (or withheld) for up to **3** subsequent sessions, then carry the prior close/rate; later provider revisions restate effects. S&P 500 comparisons follow the `XNYS` calendar.

*Trading Max does not provide investment, tax, legal or brokerage advice.*
