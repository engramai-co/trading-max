# ADR-0030: Security search matching, OpenFIGI verification, and taxonomy state

## Status

Accepted (draft)

## Context

Watchlist security search resolves user queries that may be tickers, partial spellings, former/brand names, share-class variants, or non-Latin names (e.g. `台积电`). OpenFIGI provides authoritative listing identity, but its listing names are Latin-only, truncated to 28 characters, often abbreviated, and subject to much tighter rate limits on free-text name search than on batched ticker mapping jobs.

## Decision

- **Name normalization & OpenFIGI truncation:** `_LEGAL_FORM_QUALIFIER` strips trailing qualifiers after legal forms (`LTD/CAYMAN ISL`, `CO/THE`, `CORP /NEW/`) while preserving slashes inside legal forms such as `A/S`. Matching respects OpenFIGI's 28-character listing-name width (`_LISTING_NAME_WIDTH`).
  - [security_search_matching.py](../../hub/api/trading_max_api/security_search_matching.py) (`_LEGAL_FORM_QUALIFIER`, `_LISTING_NAME_WIDTH`)
- **Ranking heuristics:** Prefix completion proximity beats alphabetical ticker ordering (`"appl"` ranks Apple ahead of Applied). A shared suffix alone (e.g. `MicroStrategy` vs `RoboStrategy`) is insufficient match evidence. Non-fuzzy provider quote search contributes brand and former names whose spelling does not resemble the current legal name, using provider relevance only to break ties between equally close names.
  - [security_search_matching.py](../../hub/api/trading_max_api/security_search_matching.py) (`match_score`, `quote_candidates`)
- **Script gating & rate-limit order:** `_may_match_listing_names` skips OpenFIGI name search for non-Latin queries so they proceed directly to the entity resolver without failing on a rate-limited name search. For Latin queries, OpenFIGI free-text name search is a fallback behind batched ticker-mapping jobs because of its lower public rate limit.
  - [watchlist.py](../../hub/api/trading_max_api/watchlist.py) (`_may_match_listing_names`, `SecuritySearchService.search`)
- **Independent alias discovery & SEC index fallback:** `_load_equity_index` retains previously downloaded SEC equity index entries when SEC is unavailable (with shorter retry backoff than the normal weekly refresh), since every suggestion still undergoes live identity verification. `_quote_search` is treated strictly as an optional alias source, not an identity authority. In `_fuzzy_results`, alias discovery and local spelling lookup run independently so a weak spelling hit never suppresses resolving a former company name.
  - [watchlist.py](../../hub/api/trading_max_api/watchlist.py) (`_load_equity_index`, `_quote_search`, `_fuzzy_results`)
- **Asymmetric candidate verification & outage propagation:** When a candidate includes a ticker, the ticker is the identity and the abbreviated OpenFIGI listing name need only match the same issuer; without a ticker, the name is the sole identity evidence. OpenFIGI rate limits and outages propagate as retryable errors rather than masquerading as empty search results.
  - [watchlist.py](../../hub/api/trading_max_api/watchlist.py) (`_verify_candidates`)
- **Share-class preservation & candidate-pool caching:** Search resolves current names to all US listings and deduplicates by *listing*, not issuer, so distinct share classes (`GOOG`, `GOOGL`) remain separate choices. Search resolves returned candidates against the current catalog, including cached hits. The watchlist reuses its catalog until the file signature of the master or overrides changes. The cache stores the full candidate pool rather than a truncated slice so a `limit=1` query cannot poison a later `limit=3` request.
  - [watchlist.py](../../hub/api/trading_max_api/watchlist.py) (`_fuzzy_results`, `search`)
- **No-provider taxonomy version:** In `WatchlistStore.apply_taxonomy_workflow`, a no-provider decision records an auditable absence while leaving its taxonomy version unset so a later configured provider retries exactly once against the current catalog without adding a separate queue category.
  - [watchlist.py](../../hub/api/trading_max_api/watchlist.py) (`apply_taxonomy_workflow`)

## Consequences

- Non-Latin queries, former company names, and dual-class shares resolve accurately while respecting OpenFIGI's public rate limits.
- Transient OpenFIGI outages surface cleanly as retryable errors instead of false "not found" states.
- Taxonomy retries after configuring a model provider work automatically through existing version comparison.
