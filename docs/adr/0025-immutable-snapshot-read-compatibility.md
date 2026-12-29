# ADR-0025: Read immutable historical snapshots without rewriting source evidence

## Status

Accepted (draft)

## Context

Trading Max stores published snapshots as content-addressed, immutable artifacts. Deployments evolve schemas, fields, and API vocabularies over time, and separate worker processes can prune older publications while the API serves cached manifests. Rewriting retained historical snapshots on every schema change would invalidate cryptographic integrity and couple releases to full portfolio reruns.

## Decision

API readers keep retained historical snapshots readable without mutating source evidence, while strictly refusing unsafe inferences when legacy fields are absent or ambiguous:

- **Manifest reads and retention:** `ArtifactStore.latest_manifest` treats a manifest as an authenticated index and loads it lazily without reconstructing unrelated historical payloads. Payload readers verify the content they actually consume. Flow diagnostics use `checked_latest_manifest` to distinguish an absent pointer from an unreadable publication. Only a read of `latest.json` may populate `_latest_cache` (`publish_typed` populates by ID only so concurrent publishers do not race the pointer). Requests that specify a publication ID resolve it with `require_retained=True` before serving cached data. The first request after another process prunes the manifest returns 404 even when the referenced artifacts still exist.
  - [artifacts.py](../../hub/api/trading_max_api/artifacts.py) (`ArtifactStore.latest_manifest`, `ArtifactStore.publish_typed`)
  - [routes/dependencies.py](../../hub/api/trading_max_api/routes/dependencies.py) (`requested_manifest`)
  - [agent/service.py](../../hub/api/trading_max_api/agent/service.py) (`AssistantService._run`)
- **Dashboard & exposure schema evolution:** `published_lookthrough` and `build_dashboard_data` tolerate older immutable snapshots lacking industry allocations, newer enum/vocabulary values, or CFD import-status payloads. Retired CFD summaries inside legacy snapshots never masquerade as active accounts when no CFD import is configured. `option_rows` projects only records containing option-specific observations when a legacy combined artifact falls back to technical rows. In `agent/exposure_role.py`, entity-less legacy row matching is permitted only when the fallback row is unique.
  - [dashboard.py](../../hub/api/trading_max_api/dashboard.py) (`published_lookthrough`, `build_dashboard_data`)
  - [projections/research.py](../../hub/api/trading_max_api/projections/research.py) (`option_rows`)
  - [agent/exposure_role.py](../../hub/api/trading_max_api/agent/exposure_role.py) (`_find`)
- **NAV CSV missing vs rejected semantics:** Legacy NAV CSVs have no status column, only wealth, and may omit converted cash-flow columns. Readers distinguish *absent legacy columns* from *explicit blanks or rejections*: an explicitly rejected row is never revived by recomputing returns from the same uncertain inputs, an explicit blank interval denominator is preserved, and missing FX never coerces to a zero cash flow.
  - [projections/nav.py](../../hub/api/trading_max_api/projections/nav.py) (`_performance_eligible`, `nav_series`)
- **Legacy research publications & unit safety:**
  - `retained_share_unit` re-establishes share-count units from the pinned catalog or filing when older rows omit a recording venue or record only Nasdaq's operating MIC (which spans multiple listing tiers); only a single recorded venue vouches for the unit.
  - `_account_holdings` recognises look-through rows lacking a direct/fund split as pre-schema-5.
  - Older technical publishers normalised prices to major units and defaulted compact currency to USD without provider evidence; `_market_rows` matches unitless publications first and `pin_listing` refuses to treat that implicit USD default as provider evidence.
  - Bare archive keys are usable only on their verified bar's currency basis (`_listing_market`). Historic `BASE` / `BASE.L` London aliasing in `pin_listing` requires independent London evidence on the observed row or its own watchlist entry; unrelated bare-symbol rows neither select nor veto a listing. `_marker_listings` accepts uppercased aliases from old publications that erased broker instrument casing.
  - Once a typed market snapshot exists, pre-typed `daily_market.json` is superseded and is not a second freshness requirement (`ResearchLedger.status`).
  - Legacy snapshots without a coverage index only mark a lens usable after that security's own row has actually loaded (`ResearchLedger.lens_snapshot`).
  - [research.py](../../hub/api/trading_max_api/research.py)
- **Historical trade markers & journals:** Unitemised legacy trade-marker aggregates preserve their known totals, account sets, and per-row `aggregate_sides`. `ResearchPriceSeries.published_bar_ticker` remains separate from the verified external listing when legacy storage keys differ. `SavedResearchModel` omits `locked_inputs` when empty to keep the earlier journal format and compares older versions lacking a saved `consensus` baseline against their own assumption references.
  - [dashboard_models.py](../../hub/api/trading_max_api/dashboard_models.py)
  - [projections/trade_markers.py](../../hub/api/trading_max_api/projections/trade_markers.py) (`_daily_marker`, `chart_trade_markers`)
  - [research_journal.py](../../hub/api/trading_max_api/research_journal.py) (`SavedResearchModel`)

## Consequences

- Historical snapshots stay verifiable and readable across releases with zero destructive migrations.
- Readers carry explicit branch logic distinguishing legacy absence from modern explicit rejection or null values; new tests must preserve both cases.
- Any snapshot-schema bump should keep older artifacts readable under these fail-closed defaults instead of adding write-side rewrites.
