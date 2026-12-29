# Company valuation

Shared statement-based forecast (`statement-equity-v2` and legacy `equity-proxy-projection-v1`) outputting indicative per-share equity values in major quote-currency units across bear/base/bull scenarios, 5- and 10-year horizons, a base sensitivity grid and a reverse reading. Funds and indices are excluded.

## Preview API

- `GET` / `POST /v2/research/{ticker}/valuation-preview` — family-aware contract (`cash-flow`, `net-income`, `residual-income`). Reported zero revenue yields empty scenarios/sensitivity plus a year-5 revenue requirement. Residual-income rows expose ROE, book, earnings and `terminalPremiumPresentValue`.
- `v1` preview routes serve legacy `cash-flow` only; they return HTTP `422` (`family-aware-valuation-preview-required`) when `family != "cash-flow"`, `scenarios` is empty (zero revenue) or `start_margin` is outside `[-1, 1]`.

## Eligibility, share units and filing references

- **Period selection:** consecutive 4-quarter TTM windows newest-first, then annual fiscal years newest-first. Cash-burning periods require closing cash; residual income requires matched common earnings and positive common equity. Apply the stored reporting-to-quote FX rate once (missing FX blocks valuation; pence quotes convert to pounds).
- **Ordinary listings:** verified via latest SEC cover parser XBRL context or single-listing catalog type through `resolve_venue()`. Nasdaq `XNAS` matches one tier (`XNGS`/`XNMS`/`XNCM`); two tiers or conflicting catalog entries withhold the unit. Retained snapshots recording only `XNAS` or lacking a stored venue are re-verified on read.
- **Equal-distribution multi-class shares (`listing.py`):** divide consolidated cash flows by combined period-end ordinary shares (`LSE:BP`, `XCSE:NOVO-B.CO`, `XSTO:VOLV-A.ST`, `XSTO:VOLV-B.ST`):
  - [Volvo share terms](https://www.volvogroup.com/en/investors/the-volvo-share.html) · [Novo Nordisk share terms](https://annualreport.novonordisk.com/2025/strategic-aspirations/financial-performance.html)
- **Reviewed receipts (`ordinary shares per receipt`, `listing.py`):** NYSE `US:TSM` (`5`), `US:BABA` (`8`), `US:NOK` (`1`), `US:BP` (`6`), `US:SHEL` (`2`); Nasdaq `US:ARM` (`1`). `LSE:BP` is an ordinary share quoted in pence (USD statements).
  - [TSMC](https://investor.tsmc.com/sites/ir/sec-filings/2025_20F%20Report.pdf) · [Alibaba](https://www.sec.gov/Archives/edgar/data/1577552/000119312526231755/baba-20260331.htm) · [Nokia](https://www.nokia.com/system/files/2026-03/nokia-form-20-f-2025.pdf) · [Arm](https://investors.arm.com/node/8281/html) · [BP listing terms](https://www.bp.com/investors/shareholder-and-dividend-information/share-listing-information) · [Shell FAQ](https://www.shell.com/investors/information-for-shareholders/shareholder-faqs.html)

## Selecting a family (`valuation_basis.py`)

- GICS sub-industry: banks (`401010`) and insurers (`403010`, excluding brokers `40301010`) → `residual-income`; Investment Banking & Brokerage (`40203020`) → `net-income`; others → `cash-flow`. Fallback markers without GICS: Yahoo bank template (`Cash Cash Equivalents And Federal Funds Sold` + `Other Non Interest Expense`), deposits/insurance liabilities → `residual-income`; brokerage payables / securities loaned → `net-income`.
- **Reviewed US listing overrides** (cited by `hub/backend/src/trading_max/research/valuation_basis.py`):
  - `SOFI` → `residual-income` ([SoFi filings](https://investors.sofi.com/financials/sec-filings/default.aspx))
  - `HOOD` → `net-income` ([Robinhood filings](https://investors.robinhood.com/financials/sec-filings))
  - `IBKR` → `net-income` ([Interactive Brokers annual filing](https://www.sec.gov/Archives/edgar/data/1381197/000138119726000062/ibkr-20251231.htm))
  - `COIN` → `net-income` ([Coinbase filings](https://investor.coinbase.com/financials/sec-filings/default.aspx))
  - `IREN` → `cash-flow` ([IREN annual filing](https://www.sec.gov/Archives/edgar/data/1878848/000187884826000052/iren-20260630.htm))
- `freeze_valuation_evidence()` accepts an optional `selected_family` override (`POST /v1/research/{ticker}/valuation-draft` forwards the desk's chosen/saved `view.basis.family`); callers passing `selected_family=None` (e.g. `read_valuation_evidence`) bind the automatic family.

## Model formulas

- **`cash-flow` (OCF − |CapEx|) and `net-income` (common earnings):**
  1. Revenue compounds at initial growth through year 5; years 6–10 fade linearly to `3%`. Historical revenue CAGR uses at most the last **4** positive annual statements spanning `≥0.9` years, clamped to `[−10%, profile.growth_cap]`.
  2. Margin ramps linearly to target over `5` years (thin/negative `<3%` in `semiconductors`, `hardware`, `power-industrial`), `4` years (other `<3%`) or `3` years (normal).
  3. Cash-flow deficits draw down closing cash, then issue shares at frozen spot (net flow includes proceeds so dilution counts once); net-income losses are retained without funding from client cash.
  4. Discount annual per-share net flows + final positive flow × exit multiple at cost of equity `r`, floored at `0`. No debt bridge. Batch emits a Gordon cross-check `1.03 / (r − 0.03)` when `r > 3%`.
- **`residual-income` ([CFA reference](https://www.cfainstitute.org/insights/professional-learning/refresher-readings/2026/residual-income-valuation)):** starts from positive common equity `B` per share. Year-1 ROE defaults to annualised common earnings / `B` shifted `±5 pp` for bear/bull, clamped to `[−80%, 200%]`. Defaults: payout `30%`, terminal P/B `0.75 / 1.0 / 1.25`. ROE fades linearly to `r`; clean surplus (`B_t = B_{t-1} + E_t − payout × max(E_t, 0)`). Equity value = `B_0 + PV(residual income) + PV((P/B − 1) × B_T)`; terminal dependence = `PV(P/B × B_T) / value`.
- **Reverse readings & baselines:** solves for growth (`−30%..80%`), target margin (`−100%..100%`, piecewise regime solver requiring a unique crossing) or ROE (`−80%..200%`). Zero-revenue year-5 requirement: `spot × shares_5 × (1 + r)^5 / (target_margin × exit_multiple)`. Marking a saved model as baseline computes its frozen 5-year base value against current spot. Valuation alerts require `modelStatus == "ready"` (disabled for `"indicative"` batch results).

## Historical earnings multiples

`PeHistoryChart` offers a three-way segmented control: **Trailing P/E**, **NTM P/E** and **P/S** (plus **Valuation at disclosure** beneath P/E views).

- **Trailing P/E (`trailing_pe.py`):** keeps `[1.0, 400.0]` (`MEANINGFUL_PE_FLOOR`, `MEANINGFUL_PE_CAP`), rejects `≥5.0×` segment jumps (`SEGMENT_JUMP`), removes `≥100×` power-of-10 unit errors (`SCALE_ERROR_POWER = 2`), handles inferred Q4 retention/restatement, stops carrying EPS beyond `180` days (`MAX_PERIOD_AGE`), uses `pstdev`, and requires `≥60` valid closes (`MINIMUM_SAMPLE`). UI names `aboveCap` and `segmentJump`; `belowFloor` displays plain **Not meaningful**.
- **NTM P/E (`forward_pe.py`):** last archive row per exchange-local date; blends `0y`/`+1y` EPS (requiring 350–380 d fiscal year, matching currency), falling back to archived Yahoo `forwardPE` as a separate basis. Requires `≥30` rows (`MINIMUM_FORWARD_SAMPLE`); line breaks across `>7`-day gaps.
- The `Mean ±1σ` band (`apps/web/workspace/percentile-band.tsx`) clamps `mean − σ` at zero.

## Drafting in Research

- **`ValuationEvidenceTools`** exposes 5 read-only/deterministic methods (`get_valuation_basis`, `get_operating_evidence`, `get_expectations_and_changes`, `get_market_references`, `evaluate_valuation`) for a [preset MaxAI turn](../adr/0171-maxai-preset-turns.md). The three evaluated per-share slots must all pass verification before the editor receives a draft. No DB, network, broker or journal handle inside tools. Caps: `96` rows / `64 KiB` frozen bundle; `16` calls / `192` rows / `64 KiB` JSON per batch; `25` sensitivity cells; `1e-12` parity tolerance.
- **`POST /v1/research/{ticker}/valuation-draft`** (streams `application/x-ndjson`, uses `complex` assistant tier): checks exact equality across 10 basis fields (`family`, `period_id`, `currency`, `reporting_currency`, `fx_rate`, `shares`, `ordinary_per_receipt`, `revenue`, `book_per_share`, `common_earnings`). Limits: `90` s, `request_limit=7`, `5` read or evaluation calls, `80,000` tokens, 1 active run per workspace. Sends public evidence, template candidates and (only when `share_valuation_assumptions` is enabled) numeric saved assumptions; broker marks/positions/notes/unsaved edits stay local. [Maintenance drafts](../adr/0031-valuation-evidence-preview-and-drafts.md) start from shared saved values or, when private, sector templates. The Hub recomputes the desk readings over the current edits. Pending drafts (`valuation-draft-v1` or `valuation-maintenance-v1`) write via `mkstemp` (`0600`) under `<state_root>/valuation-drafts/{uuid}.json` (max `16` retained). Only **Save model version** writes to the journal.

## Reviewing new evidence

`POST /v2/research/{ticker}/valuation-maintenance` (`valuation-maintenance-v1`) runs a four-step exact additive walk: `saved` → `statements` (at saved price/FX, with `restated` sub-step when restatable) → `price_fx` → `proposal`. Uses `0.5%` (`CONFLICT_TOLERANCE = 0.005`) 4Q-vs-FY conflict tolerance and field locks (`max_length=27`).

## Notices of new evidence

Local-only (`GET /v1/valuation/evidence-notices`, `POST /v1/valuation/evidence-notices/{ticker}/seen`), never contacts a model. Enabled via the **New evidence for saved valuation models** switch under **Settings → Update schedule → Notices** (`evidenceNoticesEnabled`, default `false`). Thresholds: `5%` EPS step, `2 pp` revenue-growth step. `<state_root>/evidence-notices.json` stores seen keys only. Decision Review fetches the newest saved model with non-empty `scenarios` by day-end via `GET /v1/research/{ticker}/models/as-of?day=`.
