# Portfolio guide

[Documentation](../README.md) · [Data and metrics](data-and-metrics.md)

## Account scope

**Overview** (`/`) combines investing accounts (Invest and Stocks ISA remain separate records even for the same ticker) and shows account value, unrealised P&L, today's return, period net P&L, a switchable markets/sectors card (defaulting to US; switchable across Global and 10 regional markets) and all holdings with weight, latest move and research readings. Use the account selector to focus on a single account.

Imported historical CFD records are kept separately as a realised-cash proxy for household net worth; they do not represent reconstructed CFD positions or enter Invest/ISA strategy risk metrics.

## Direct holdings and look-through

- **Holdings → Direct holdings** filters and sorts broker-reported positions with account details and research links.
- **Holdings → Look-through** combines direct shares with issuer-published ETF constituents so overlap across funds is visible. Unresolved portions stay explicitly labelled rather than treated as zero exposure. Check **Sources & coverage** for issuer dates and completeness ([ETF coverage](etf-coverage.md)).
- Non-company tabs (**Countries**, **Sectors**, **GICS sub-industries**) switch between **Details** (a table of category, GBP value and weight) and **Composition** (a doughnut ring paired with a persistent detail panel; **Other categories** expands the tail). **Companies** also supports **Composition** with direct vs via-funds GBP splits. When the ring has focus, use `ArrowLeft`, `ArrowRight`, `Home` and `End` to move selection.

## Read money and P&L

In **Performance & risk → Money & P&L** (`/analytics`), four headline figures share one basis across every range:

| Measure | Definition |
|---|---|
| Ending value | Last account value in the selected interval |
| Net deposits | External deposits minus withdrawals during the interval |
| Period net P&L | Ending value minus opening value minus net deposits |
| Max P&L drawdown | Largest decline from the running peak of period net P&L |

Example: an account starting at £10,000, receiving £1,000 and ending at £11,500 has £500 of period net P&L (the £1,500 value gain includes the deposit).

The `GBP/%` toggle switches to **% of opening value** (dividing by positive opening value, not time-weighted return). Incomplete deposit/withdrawal evidence leaves value history visible while withholding affected P&L. Overview plots period net P&L from zero using the same cutoff; the detailed view adds account value, cumulative net deposits (dashed grey step line) and P&L drawdown.

| Range | Display interval |
|---|---|
| `1D` | 10 minutes |
| `5D` (API key `1W`) | 30 minutes |
| `1M` | 1 hour |
| `3M` | 2 hours |
| `6M` | 4 hours |
| `YTD` | Follows elapsed span; daily beyond six months |
| `1Y` / `All` (API key `ALL`) | Daily |

`5D` covers five `Europe/London` weekdays; monthly ranges keep calendar-month boundaries; weekends are folded in the display. P&L and drawdown compute on all stored observations before display sampling. Earlier daily-only data stays daily. Dashed lines mark reconstructed estimates (noted when included in headline metrics); dotted connectors bridge gaps without inventing observations.

Overview shows the largest holding moves below period P&L. 1D and 5D count shares held throughout. Longer ranges total each security from the full trade ledger, including closed positions and dividends, with interest and valuation timing under Other.

## Return comparison and risk

- **Return comparison** uses reconciled daily history to compare time-weighted returns (adjusted for external flows) against benchmarks.
- In **Periodic returns (TWR)**, select a period to move focus to the chart. **Restore previous range** brings the original cell back into view and returns keyboard focus to it.
- **Risk profile** shows drawdown and risk ratios; insufficient valid observations leave ratios unavailable rather than zero.

## Markets and sectors

**Markets** (`/sectors`) displays global and regional index histories plus sector boards for 10 markets: US, Europe, UK, Japan, Hong Kong, Korea, Taiwan, India, Canada and Australia (plus index-only tabs for Global, Switzerland and China A). On desktop/fine pointers, block area tracks basket weight and colour tracks the session move; on phones, a ranked list leads to details. Each sector tracks advancing/declining counts, top-3 streaks, five-session ranks and your look-through exposure. **My themes** regroups US listings in your research list by theme.

Constituents and weights come from iShares UK fund holdings. Prices come from Yahoo Finance (some exchanges delayed), except US boards use optional Alpaca real-time IEX marks and delayed SIP closes when enabled. Under **Research & daily reconciliation**, boards refresh every 10–30 minutes while open (20 m US/India, 30 m Europe, 10 m others) and settle 30 minutes after close.

## Review and refresh

**Review** (`/review`) opens across all investing accounts, showing buy/sell/round-trip outcomes, a decision timeline, top/bottom decisions and daily trades beside unacted moves. Select one account beside the title for its money, **Attribution**, **Trade quality**, **Behaviour**, **Phases & events** and **Ending risk**. Decisions use completed exchange closes and may be restated if a provider revises history ([decision review](data-and-metrics.md#decision-review)).

Start manual refreshes from **Settings → Accounts & data → Update data** (`/settings?tab=accounts`). Failed runs preserve the last valid snapshot; inspect the failed stage before retrying and never delete the state directory to force a refresh.
