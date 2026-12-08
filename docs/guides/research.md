# Research guide

[Documentation](../README.md) · [Data and metrics](data-and-metrics.md)

## Finding and comparing instruments

Use **Find in all securities** in the header search bar (or the Research list) to look up stocks, funds and indices. Matching indices appear as you type (up to 5 for queries of 2+ characters); fuzzy listing lookup shows up to 3 proposals. Select **Add to research list** to track an instrument. Choose **Compare** to open side-by-side company comparison.

Tab bars use manual keyboard activation: arrow keys, `Home` and `End` move focus; `Enter` or `Space` activates a tab.

## Views

| Equity tab | Fund tab equivalent | Content |
|---|---|---|
| **Overview** | **Overview** | Latest price, key figures, filings, business summary and optional MaxAI readings |
| **Financials & business** | **Holdings & overlap** | Statements, margins, segment trends / issuer holdings and portfolio overlap |
| **Price & technicals** | **Price & technicals** | Interactive chart with your trades, **Full chart**, technical score and seasonality |
| **Estimates & events** | **Index & tracking** | Analyst consensus, earnings revisions, dividends, calendar / tracking difference & benchmark |
| **Valuation** | **Peers** | Scenario valuation, historical multiples / comparable UCITS peer percentiles |
| **Options** | **Options** | Chains, IV skew, open interest, gamma estimate and payoff (US ETF reference for supported UCITS) |
| **Journal** | **Journal** | Saved thesis notes and frozen **Model versions** |

### Indices

Saved indices are stored in browser `localStorage` and open with four views: **Overview**, **Price**, **Constituents** and **Tracking**. Index comparisons accept up to 3 series (primary plus 2 peers) sharing matching kind, return variant, currency, hedging and display interval, with log scale available on `1Y`, `3Y`, `5Y` and `All` (`MAX`).

An optional **EODHD** API key in **Settings → Accounts & data** enables native daily history for four indices: **TOPIX** (`TOPX.INDX`), **Hang Seng TECH** (`HSTECH.INDX`), **CSI 300** (`CSI300.INDX`) and **KOSPI 200** (`KOSPI200.INDX`).

For UCITS funds without automated daily NAV permissions, operators can import local daily tracking and premium/discount files (`tools/import_fund_tracking.py`, `tools/import_fund_premium.py`; see [ETF coverage](etf-coverage.md#daily-tracking)).

## Financials and price charts

- **Financials & business** separates annual, quarterly and TTM periods without mixing forecasts or differently dated summaries. Includes **All reported rows**, **Ownership & dividends**, **Size & mix** and **Segment trends**.
- **Price & technicals** separates the compact chart (range, line/candles, volume, 20/50-bar SMA and your trade markers), **Full chart** (extended ranges `6M`/`2Y`, interval/scale/indicator/benchmark controls), **Technical diagnosis** (0–100 state score) and **Monthly seasonality**. Charts support copying readings, PNG export and fullscreen.

## Valuation and historical multiples

1. Inspect **Operating reference** (TTM or fiscal period, share unit, FX basis) and the three scenarios (bear, base, bull) over 5 or 10 years.
2. Select a valuation family under **Adjust assumptions** when eligible: **Equity cash flow**, **Net income** or **Residual income** (`Year-one ROE`, `Payout ratio`, `Cost of equity`, `Terminal P/B`).
3. Reverse readings solve for the input implied by the current price (or report **No unique estimate** / bound when unsolvable).
4. Save explicit versions in **Journal → Model versions** (frozen at their saved basis; optionally mark one version as the Overview baseline).
5. Maintenance walks for saved models (**See new evidence**) are always available; when MaxAI is shown and enabled with consent, **✦ Draft** proposals also evaluate against frozen public evidence without auto-saving.

The historical valuation chart switches between **Trailing P/E**, **NTM P/E** and **P/S**, with **Valuation at disclosure** beneath P/E views and `P25–P75` or **Mean ±1σ** bands. Trailing P/E excludes ratios outside `1×–400×` (showing **Not meaningful**, naming cap and `5×` segment-jump exclusions), filters `≥100×` power-of-10 unit errors, stops carrying EPS beyond 180 days, and requires at least 60 valid closes for bands/percentiles (30 archive dates for NTM P/E). Full formulas, filing references and screening rules live in [company valuation](../architecture/valuation-model.md).

## Options

Five views: **Paired chain**, **Implied volatility**, **Open interest**, **Gamma estimate** and **Expiry payoff**. Supported UCITS funds reuse their first verified US-listed ETF reference in USD units. Signed gamma-exposure (GEX) figures use a stated open-interest proxy convention and are not dealer inventory facts.
