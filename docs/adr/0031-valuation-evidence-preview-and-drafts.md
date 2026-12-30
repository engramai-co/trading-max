# ADR-0031: Valuation evidence isolation, preview pinning, and draft generation

## Status

Accepted (draft)

## Context

Valuation previews, maintenance checks, and LLM-assisted valuation drafts operate on a mix of public company filings, point-in-time consensus archives, private broker position prices, and user-saved scenarios. Mixing private account fields into public evidence fingerprints, leaking future statement dates into older cutoffs, letting broker price ticks churn active edits, or running a draft after a user withdraws consent would violate data-isolation and point-in-time invariants.

## Decision

Summary and statement valuations store the same sector profile label. The read projection translates [earlier summary keys](../../hub/api/tests/test_valuation_draft.py#L1095-L1116) before preview and draft defaults are selected. Immutable source rows stay intact.

- **Public evidence isolation & unit safety:**
  - `valuation_evidence._read_row` reads only the typed `technical` market artifact and refuses legacy daily-market projections because the latter could contain account-derived fields.
  - `research/valuation.json` rows are allow-listed before `fingerprint()` so private user scenarios are never retained or hashed into public evidence versions.
  - Vendor EPS (`forwardEps` / `trailingEps`) lacking documented currency or unit identity is withheld rather than silently inheriting the quote's currency.
  - Because the point-in-time archive tracks EPS only (not revenue forecasts), `CONSENSUS_REVENUE_GROWTH_CHANGE` is emitted as missing rather than approximated.
  - [valuation_evidence.py](../../hub/api/trading_max_api/valuation_evidence.py) (`_read_row`, `_revenue_expectations`, `freeze_valuation_evidence`)
- **Point-in-time cutoff anti-lookahead:** `_statement` keeps the latest known component publication timestamp for cutoff enforcement without inventing timestamps for unreported or provider-only fields, and strips date/accession metadata from unavailable future `BASIS` periods so older cutoffs cannot disclose future filing dates.
  - [valuation_evidence.py](../../hub/api/trading_max_api/valuation_evidence.py) (`_statement`)
- **Pure-computation preview and maintenance routes (no route-level write token):** Neither calculation route applies `Depends(require_write_auth)` because neither refreshes providers, contacts models, modifies assumptions, or saves state; the explicit save route (`POST /v1/research/{ticker}/models`) remains separate and requires `require_write_auth`. General production request guards in `_install_request_guards` (loopback `Host`, allowed `Origin`, `Sec-Fetch-Site` fetch metadata, `POST` body size limit, and `application/json` content type) still apply to these `POST` routes. Their inputs differ:
  - `POST /v2/research/{ticker}/valuation-preview` (`valuation_preview_calculate`) and legacy `POST /v1/research/{ticker}/valuation-preview` (`operating_preview_calculate`) pass the request body as `inputs` to `family_valuation_preview`, which skips loading saved journal models when `inputs is not None` and evaluates solely over the published snapshot and request inputs. (Only the corresponding `GET` default routes pass `inputs=None` and may seed defaults from the latest saved model.)
  - `POST /v2/research/{ticker}/valuation-maintenance` (`valuation_maintenance`) evaluates over the latest published snapshot, the request body (`horizon`, `scenarios`, `data_version`, `locked_inputs`), *and* one saved version looked up in `research_journal` by `body.model_id`, returning HTTP `404` (`research-model-not-found`) if that version does not exist.
  - [routes/research.py](../../hub/api/trading_max_api/routes/research.py) (`valuation_preview_defaults`, `valuation_preview_calculate`, `operating_preview_calculate`, `research_model_save`)
  - [routes/valuation_preview.py](../../hub/api/trading_max_api/routes/valuation_preview.py) (`family_valuation_preview`)
  - [routes/valuation_maintenance.py](../../hub/api/trading_max_api/routes/valuation_maintenance.py) (`valuation_maintenance`)
  - [app.py](../../hub/api/trading_max_api/app.py) (`_install_request_guards`)
  - [routes/dependencies.py](../../hub/api/trading_max_api/routes/dependencies.py) (`require_write_auth`)
  - [test_research_model_routes.py](../../hub/api/tests/test_research_model_routes.py)
  - [test_valuation_maintenance.py](../../hub/api/tests/test_valuation_maintenance.py) (`test_unknown_stale_and_changed_currency_comparisons_are_refused`)
- **Valuation evidence notice isolation & cacheable empty vs uncached failures:** `GET /v1/valuation/evidence-notices` (`evidence_notices`) is off by default (`evidence_notices_enabled=False` returns immediately without reading snapshots or journals). When enabled, it separates confirmed non-comparable publications from unexpected per-security failures:
  - `_evidence` caches an empty result for a preview rejected with HTTP 422 or a currency mismatch.
  - `evidence_notices` logs a redacted warning for a failed read, invalid data, or other HTTP failure and continues with the next security. A later request retries the failed comparison. Programming errors propagate.
  - [routes/valuation_notices.py](../../hub/api/trading_max_api/routes/valuation_notices.py) (`_evidence`, `evidence_notices`)
  - [evidence_notices.py](../../hub/api/trading_max_api/evidence_notices.py) (`EvidenceNoticeStore`)
  - [singleflight.py](../../hub/backend/src/trading_max/infrastructure/singleflight.py) (`SingleFlightCache.resolve`)
  - [test_valuation_notices.py](../../hub/api/tests/test_valuation_notices.py) (`test_notices_are_off_by_default_and_compare_nothing`, `test_new_evidence_is_announced_once_and_never_drafts_or_saves`)
- **Preview version pinning & `broker_spot` matching:** `family_valuation_preview` keeps `data_version` pinned to the research quote so background broker price refreshes never invalidate an in-progress user edit. Substituting `broker_spot` requires an *exact* listing and currency match (a line on another venue or a `.L` alias is a different price even in the same currency).
  - [routes/valuation_preview.py](../../hub/api/trading_max_api/routes/valuation_preview.py) (`family_valuation_preview`)
- **Draft serialization, privacy boundary, and consent revocation:**
  - `journal.lock` serializes a draft's parent check with all journal saves, including manual ones.
  - The Hub checks eligibility using the editor's current scenarios. Unsaved assumption values never go to the model, even when sharing saved assumptions is enabled.
  - After verification, the Hub overlays proposals on those current scenarios and recomputes `deskReadings` using the desk basis. The [pending draft](../../hub/api/trading_max_api/valuation_drafts.py) retains the original inputs locally for review. Only an explicit [reviewed save](../../hub/api/tests/test_valuation_draft.py#L130-L193) creates a journal version.
  - The desk preview may use its broker mark, while company, statement, FX, and share-unit fields must match the public evaluator exactly.
  - `progress()` calls `check_preferences()` during in-flight draft runs so a privacy, consent, or route change aborts the run before another tool result leaves.
  - [routes/research.py](../../hub/api/trading_max_api/routes/research.py) (`research_model_save`)
  - [routes/valuation_draft.py](../../hub/api/trading_max_api/routes/valuation_draft.py) (`_prepare`, `valuation_draft`)
- **Model baseline and proposals**
  - [First drafts](../../hub/api/trading_max_api/agent/valuation.py) start from sector templates and preselect the unlocked template fields. The candidate list excludes locked fields and out-of-range values.
  - For [maintenance drafts](../../hub/api/trading_max_api/routes/valuation_draft.py#L124-L153), the model starts from saved numeric assumptions only when `share_valuation_assumptions` is enabled. Otherwise it starts from sector templates. In both cases the proposal set starts empty. Only explicitly selected candidates become proposals. The [privacy tests](../../hub/api/tests/test_valuation_draft.py#L563-L607) check that saved values stay private when sharing is off and that journal IDs and notes stay private in both modes.
  - [ADR-0171](0171-maxai-preset-turns.md) supersedes deferred proposal calls. Within five tool calls, [DraftEvidence](../../hub/api/trading_max_api/agent/valuation.py#L334-L410) requires the basis read and one evaluation, then verifies the bear, base and bull per-share readings from that evaluation in order.

## Consequences

- Public valuation fingerprints and point-in-time backtests remain reproducible, private-data-free, and free of look-ahead leakage.
- Active browser edits survive broker ticks while manual and draft saves cannot race parent versions.
- Adding point-in-time revenue consensus in the future requires extending the archive itself rather than substituting unpinned snapshots.
- Keeping transient comparison failures outside `_evidence`'s `[]` return prevents retryable per-security errors from being cached as confirmed empty notice sets, while isolating healthy securities' notices.
