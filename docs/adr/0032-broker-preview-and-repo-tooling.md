# ADR-0032: Broker preview staging, map geometry framing, and repository tooling conventions

## Status

Accepted

## Context

Repository utilities under `tools/` build and serve synthetic broker previews for QA and Playwright runs ([`tools/build_broker_preview.py`](../../tools/build_broker_preview.py), [`tools/extend_broker_preview.py`](../../tools/extend_broker_preview.py), [`tools/serve_broker_preview.py`](../../tools/serve_broker_preview.py)), generate Equal Earth SVG geometry for the global market map ([`tools/generate_global_market_map.py`](../../tools/generate_global_market_map.py)), validate Git history ([`tools/check_public_history.py`](../../tools/check_public_history.py)), check synchronized versions ([`tools/release_contract.py`](../../tools/release_contract.py)), and run directly from fresh checkouts ([`tools/evaluate_assistant.py`](../../tools/evaluate_assistant.py), [`tools/generate_openapi.py`](../../tools/generate_openapi.py)).

## Decision

1. **Synthetic broker preview fidelity and invalidation.**
   - In the online build, `fetch_market_inputs` uses a provider quote or the latest observed close and can reuse provider data less than an hour old. Simulated fills use earlier observed closes. Never invent a price path in this build.
   - [ADR-0156](0156-offline-broker-preview.md) serves copies of the online seed offline. The separate [CI build](0172-ci-preview.md) uses invented market data in an isolated workspace.
   - Explicitly raise `ValueError` on stock splits falling on or after `first_fill` rather than inventing corporate actions or silently changing share identity (`create_broker_inputs`).
   - Derive stage execution order from the production plan plus cross-stage dependencies beyond stage-local declarations (for example, `accounts.cfd` consuming current daily NAV and `accounts.performance` depending on `research.technical`).
   - Eagerly evict prior stage artifacts and checkpoint completion before running a replacement stage so a failed refresh never publishes stale outputs or lets dependants reuse results derived from invalidated inputs.
   - In [`tools/extend_broker_preview.py`](../../tools/extend_broker_preview.py), validate both accounts before mutating any managed input so existing exports and snapshots remain available for rollback and preferences stay untouched.
   - In [`tools/serve_broker_preview.py`](../../tools/serve_broker_preview.py), run with `sector_monitor_enabled=True` so preview sector boards follow the research schedule like a running service.
2. **Global market map SVG framing ([`tools/generate_global_market_map.py`](../../tools/generate_global_market_map.py)).**
   - `WORLD_VIEWBOX` preserves Pacific edges on narrow screens where labels use separate callouts; `WIDE_WORLD_VIEWBOX` crops dateline margins outside Alaska and New Zealand. Both use uniform scaling and terminate south of major inhabited land.
   - Drop polygons south of `-60°` latitude to exclude Antarctica while retaining southern offshore islands.
   - Restrict Natural Earth `ADM0_A3 == "FRA"` polygons to max latitude `> 35°` because Natural Earth 110m includes French Guiana inside France's multipolygon, which is outside the European market region.
3. **Standalone script invocation and repository checks.**
   - [`tools/evaluate_assistant.py`](../../tools/evaluate_assistant.py) and [`tools/generate_openapi.py`](../../tools/generate_openapi.py) add the repository root, `hub/backend/src` and `hub/api` to `sys.path` for direct invocation without setting `PYTHONPATH`.
   - [`tools/check_public_history.py`](../../tools/check_public_history.py) exempts the historical Next.js API route path containing a `snapshots` segment because it is source code in Git history, not runtime snapshot data.
   - [`project_versions()`](../../tools/release_contract.py) defines the version fields, including `VERSION`, package metadata, lockfiles and OpenAPI. [`check_version_consistency.py`](../../tools/check_version_consistency.py) calls `validate_project_versions()` to check each against `VERSION` or an explicit `--expected` value.

## Consequences

- Preview builders fail fast on unsupported splits or stage errors instead of silently leaving mismatched artifacts.
- Regenerating `apps/web/workspace/global-market-geometry.ts` reproduces consistent framing and European regional boundaries.
- Release version checks cover the active web, API, backend, and OpenAPI surfaces.
