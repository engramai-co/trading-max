# ETF look-through coverage

[Documentation](../README.md) · [Markets & security master](../architecture/markets-and-security-master.md)

Trading Max matches held fund units to dated issuer constituent files by **ISIN** first (never ticker alone — e.g. SMGB and London SMH share `IE00BMC38736`, distinct from US `SMH`).

## Supported issuers

| Issuer | Discovery and scope | Holdings source |
|---|---|---|
| iShares / BlackRock | UK ETF catalogue, exact ISIN | Official full holdings API |
| Vanguard | UK fund directory, exact ETF share class | Paginated portfolio holdings API |
| VanEck | UK UCITS catalogue (`SMGB` direct) | Full holdings with ISIN/FIGI/country/sector |
| State Street / SPDR | UK UCITS and US ETF catalogues | Official daily holdings workbook |
| Invesco | Known ISIN + issuer name | Full holdings checked against share-class profile |
| Amundi / Lyxor | Known ISIN + issuer name | Full physical composition incl. signed cash/derivatives |
| Xtrackers / DWS | Known ISIN + issuer name | Full holdings after identity & physical-replication checks |
| JPMorgan | Known UCITS ISIN + issuer name | Full daily holdings (not top-10 preview) |
| HSBC Asset Management | Existing `HEMC` adapter | Official holdings workbook + monthly sector factsheet |

WisdomTree, UBS and Fidelity do not have verified full-holdings adapters; top-10 factsheets are never substituted.

## Source status (**Holdings → Look-through → Sources & coverage**)

- **Verified:** identity, dates and full list passed validation (not necessarily real-time or 100% GICS-classified).
- **Some holdings have no reported weight:** full file received with omitted weights on some rows (e.g. State Street cash/futures); only numeric weights enter allocations.
- **Unavailable:** no usable file; stays an unresolved fund exposure without blocking other funds.

Incomplete lists are never rescaled to 100%. Cash, derivatives and synthetic substitute baskets are never treated as equity constituents.

## Cache layout and TTLs

Stored in the external state root:

- `raw/fund-holdings/v4/<ISIN>.json` — normalised snapshots keyed by ISIN (`18 h` refresh TTL; `1 h` failure backoff retaining last valid snapshot). Legacy `v3` and ticker-only files remain readable read-only. Operator snapshots must include `fundIsin` when the broker supplies an ISIN.
- `reference/fund-catalogs/` — issuer product catalogues (`7 d` TTL).

## Tracking difference, overlap and HMRC status

- **One-year tracking difference:** share-class NAV total return minus documented benchmark total return for the same period, currency and hedging basis. Marked stale after `120` days. iShares and Vanguard adapters extract 1-year tracking where published; non-catalogue reviewed examples below:
  - `HEMC` (`IE000KCS7J59`, HSBC EM USD Acc): reads rolling 12-month returns from the monthly sector factsheet (USD MSCI EM Net, `NDUEEGF`).
  - `SMGB` (`IE00BMC38736`, VanEck Semiconductor): missing (extra factsheet request disabled under issuer terms).
  - `EQGB` (`IE00BYVTMW98`, Invesco EQQQ GBP Hdg Acc): incomparable (issuer reports GBP-hedged NAV against USD `XNDXNNR`).
- **Overlap:** sums `min(w_fund, w_rest)` by exact constituent ID against direct + look-through Invest/ISA holdings (excluding every listing of the fund's share class, cash and CFDs). Overview overlap warnings require both `portfolio_as_of` and every fund's `as_of` to be within `45` days of the evaluation date (`today`).
- **HMRC offshore reporting funds:** exact ISIN match against [GOV.UK's approved list](https://www.gov.uk/government/publications/approved-offshore-reporting-funds) (`7 d` metadata refresh, `1 d` retry backoff). Contains public sector information licensed under the [Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/). An absent match is not a tax classification.
- **Peer percentiles:** compares held profiles plus cached ISIN-verified issuer profiles per comparable subset (same fee basis; same currency, disclosure date and within `45` days of `today` for share-class assets; same 1Y period/currency/hedge/variant for tracking; same snapshot and `≥90%` coverage on both sides for overlap). Ties count `0.5`; single observations omit percentiles.

## Data-rights boundaries

Automated collection of daily NAV archives, bid/ask spreads and licensed total-return index histories stays **off** where issuer/vendor terms restrict systematic extraction:

- **Issuers (`iShares`, `Invesco`, `Vanguard`, `VanEck`, `HSBC`, `State Street`):** no automated daily NAV archive or extra catalogue sweeps beyond existing verified adapters (`HEMC` reuses its existing monthly sector factsheet).
- **Index vendors (`MSCI`, `FTSE Russell`, `S&P DJI`, `Nasdaq`, `MarketVector`) & Yahoo bid/ask:** no free licensed daily net/hedged total-return feeds or timestamped LSE bid/ask scraping enabled.
- **Local operator imports:** where an operator holds authorised files, `tools/import_fund_tracking.py` (supports `IUMF`, `XUSE`, `SEMI`, `EQGB`) and `tools/import_fund_premium.py` import them locally outside Git ([details](../architecture/markets-and-security-master.md)).

### Daily tracking

*Checked 2026-11-16: `HEMC` (`IE000KCS7J59`) lacks an authorised daily file (`HSBC` / `LSE RNS` / `MSCI` terms); `SMGB` (`IE00BMC38736`) lacks a downloadable `MVSMCTR` pair; `EQGB` (`IE00BYVTMW98`) has no verified GBP-hedged benchmark history (raw series can be viewed separately from an existing import).*

## US-listed ETF references

Verified against issuer disclosures on `2026-11-13` (keyed by share-class ISIN; excluded from UCITS peer percentiles):

| UCITS listing | Issuer benchmark | US reference & benchmark | Relation |
|---|---|---|---|
| `EQGB.L` (`IE00BYVTMW98`) | Nasdaq-100 Notional Net TR (`XNDXNNR`) | `QQQ`, `QQQM` · Nasdaq-100 TR (`XNDX`) | Similar (dividend treatment; GBP hedged vs USD) |
| `XUSE.L` (`IE000R4ZNTN3`) | MSCI World Ex US Net | `VEA` · FTSE Developed All Cap ex US | Similar (adds small caps & South Korea) |
| `IUMF.L` (`IE00BD1F4N50`) | MSCI USA Momentum Factor Net | `MTUM` · MSCI USA Momentum SR Variant | Similar (index rules differ) |
| `HEMC.L` (`IE000KCS7J59`) | MSCI Emerging Markets Net | `EEM` · MSCI Emerging Markets (Net) | Same index (GBP line vs USD quote) |
| `SMGB.L` (`IE00BMC38736`) | MarketVector US Semi 10% Capped Screened | `SMH` · MVIS US Listed Semi 25 | Similar (10% cap & ESG screens) |
| `SEMI.L` (`IE000I8KRLL9`) | MSCI ACWI IMI Semi ESG Screened Capped | `SOXX` · NYSE Semiconductor | Similar (global ESG vs US) |

Options capture uses the first US reference (`QQQ` for `EQGB`) in USD units. Chains refresh during daily reconciliation and explicit research runs (skipped on scheduled intraday `research` slots): 1 shared Yahoo quote batch (`20` symbols) plus up to `4` expiries within `120` days per ticker (at most `56` logical Yahoo reads for all 7 references). Opening a lens never triggers issuer or options network requests.
