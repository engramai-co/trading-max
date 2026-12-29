# ADR-0029: Research lens boundaries, caching, ETF routing, and journal durability

## Status

Accepted (draft)

## Context

The research workspace serves lightweight directory shells, scoped issuer lenses, public shareable lenses, price charts (equities, comparison ETFs, held funds), and user research journals from immutable snapshot artifacts plus optional live price providers. Without clear caching, revision scoping, unit boundaries, and defensive copying, single-ticker requests would repeatedly parse full batch JSONs, mutate shared cached histories, invalidate unrelated issuers, or trigger redundant external fetches.

## Decision

- **Directory shell vs scoped lens:** In the lightweight `ResearchDirectoryInstrument` shell, capability flags (`has_market`, etc.) remain intentionally `False` until a scoped lens is requested. `direct_value_gbp` uses the broker basis shown on holdings (falling back to research quotes); `broker_listing` (`LSE:IAG`) is populated only when a single line with a known market holds the ticker.
  - [dashboard_models.py](../../hub/api/trading_max_api/dashboard_models.py) (`ResearchDirectoryInstrument`)
- **Lens data boundaries & freshness:**
  - Reported-versus-estimate earnings history is sourced from the analyst artifact because the earnings calendar contains only the upcoming event.
  - Fundamentals describe price targets while the compact market observation supplies its own price unit.
  - Fund and share-class sizes use finite decimals during parsing and analysis. Snapshot and API serialization retain the existing JSON number format.
  - Fund technical lookups require an exact ISIN-and-venue listing match—never substituting a bare symbol or another listing's row.
  - Financial statements are exempt from staleness aging (a period does not go stale merely because no new filing is due); quote/options age and failed refreshes stay independent.
  - Earnings brief eligibility is reserved before stripping full analyst data on lightweight Financials responses; overview periods require at least one usable reading before claiming readiness.
  - `ResearchLedger.lens_snapshot` re-validates the assembled `ResearchLensSnapshot` once before returning so conditionally assigned nested dicts convert to declared Pydantic models and cannot drift from OpenAPI.
  - [research.py](../../hub/api/trading_max_api/research.py) (`_enrich_fundamentals`, `_market_rows`, `_fund_technical`, `lens_snapshot`)
- **Content-addressed memoization & revision scoping:** Immutable artifact rows are memoized by SHA-256 across snapshot walks so enriching one ticker or reading timeline history does not re-parse entire batch JSONs. `lens_revision` scopes cache keys precisely: verdicts/events include the earnings calendar, exposure/history depend on the full snapshot, and per-issuer financial-facts versions exclude unrelated companies added to the same batch container (while dataset clocks keep the container SHA).
  - [`cached_research_lens`](../../hub/api/trading_max_api/app.py) re-evaluates option expiry and the 24-hour capture window on cache hits and coalesced reads. Only funds can include future dates without a verified expiry instant. The response revision includes the chain state and current expiries, excluding the evaluation timestamp.
  - [research.py](../../hub/api/trading_max_api/research.py) (`ResearchLedger.__init__`, `lens_revision`, `lens_snapshot`)
- **Defensive copying & public lens resilience:** `SecurityPriceHistory.get` returns a defensive deep copy because routes trim windows and attach trade markers to the returned series. `public_lens` verifies provider observations before refining a listing without mutating the shared reader series, and keeps verified listings readable when the external market source fails.
  - [research_prices.py](../../hub/api/trading_max_api/research_prices.py) (`SecurityPriceHistory.get`)
  - [research_public.py](../../hub/api/trading_max_api/research_public.py) (`public_lens`)
- **ETF & fund chart routing:** Comparison ETFs and confirmed held US ETF listings use Alpaca price charts while keeping the typed snapshot authoritative for broker events and research. Direct-researched listings prefer their published technical history before falling back to the shared close-only chart and provider budget. `research_fund` resolves held listings before US references (a US reference can share a ticker with a London ETF, carries curated offline identity, and needs no issuer request), and held fund lenses use the account publication rather than issuing a second live issuer fetch.
  - [routes/research.py](../../hub/api/trading_max_api/routes/research.py) (`research_prices`, `research_fund`)
- **Research journal durability & error scoping:** `ResearchJournalStore.latest_models` skips unreadable journal files during directory listing so a corrupt file fails only when explicitly opened. `save_reviewed` treats identical re-submissions idempotently in case the response to an earlier successful save was lost.
  - [research_journal.py](../../hub/api/trading_max_api/research_journal.py) (`latest_models`, `save_reviewed`)

## Consequences

- Single-ticker research reads scale without O(snapshots × batch) JSON reparsing, and adding a new ticker to a shared batch does not churn existing issuers' model input versions.
- Callers reading `SecurityPriceHistory` pay a small deep-copy cost in exchange for eliminating cross-request marker/window contamination.
- Fund lenses stay predictable and quota-safe by never falling back to live issuer scrapes on held positions.
