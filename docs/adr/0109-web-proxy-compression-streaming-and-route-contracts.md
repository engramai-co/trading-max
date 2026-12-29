# ADR-0109: Web proxy compression, streaming, and route handler contracts

## Status

Accepted

## Context

`apps/web/app/api/backend/**` proxies browser requests to the Hub API. Next.js 16.4.5 and later drops any `Content-Encoding` header set by a route handler and compresses the response once itself; a handler that also compresses returns doubly encoded bytes that fail JSON parsing in browsers requesting `Accept-Encoding: br, gzip`, while plain HTTP probes without that header still pass.

Several proxy endpoints also enforce narrower semantics or error shapes than general passthrough routes, and some OpenAPI operations (`valuation-maintenance`, `evidence-notices`, `evidence-notices/[ticker]/seen`) currently omit descriptions in `contracts/openapi.json`.

## Decision

1. **Plain uncompressed route handler bodies** (`apps/web/lib/backend-proxy.ts`, `privateHeaders`; verified in `apps/web/lib/backend-proxy.test.ts` and `apps/web/e2e/response-encoding.spec.ts`):
   - Local upgrades check the candidate's Overview summary through the loopback Web port with `Accept-Encoding: br, gzip`. Require HTTP 200 and valid Overview JSON after at most one decoding step. A working HTML root and a healthy Hub alone cannot establish this.
   - Every proxy route handler returns an uncompressed plain body with no `Content-Encoding` header and `Cache-Control: private, no-store`, letting Next.js perform single compression.

2. **Unbuffered assistant SSE pass-through** (`apps/web/lib/assistant-proxy.ts`, `proxyAssistantChat` and `proxyAssistantStream`; tested in `apps/web/lib/assistant-proxy.test.ts`):
   - Forward `upstream.body` untouched with `Cache-Control: private, no-store, no-transform` and `X-Accel-Buffering: no` (no buffering, no compression).
   - Propagate `request.signal` to `backendFetch` (mapping `AbortError` to HTTP `499`) so closing the browser request aborts the backend run.

3. **Bounded proxy route contracts**:
   - **Dashboard history `opening` parameters** (`apps/web/app/api/backend/dashboard/history/route.ts`, `MAX_OPENINGS = 2`, `GET`; tested in `apps/web/lib/history-server.test.ts`, `apps/web/lib/portfolio/prepared.test.ts`, `apps/web/e2e/portfolio-history.spec.ts`): accept at most two `opening` query parameters, each formatted as an exact instant with seconds and an explicit timezone offset (`exactInstant()`), so responses never depend on the server's local time zone. The caller selects accounts. Overview uses `driverOpenings` to deduplicate the `since` times of the selected investable accounts. Reject more than two openings, missing offsets, or combining `opening` with `page` with HTTP `400`.
   - **Data Status task lookup** (`apps/web/app/api/backend/health/task/route.ts`, `GET`; tested in `apps/web/lib/health-task-route.test.ts`): return `404 Update task not found` locally for a missing or invalid `job`. For valid IDs, query `/v1/job-history/{id}` without falling back to `/v1/jobs/{id}`. Return the same 404 only when an upstream 404 explicitly reports `detail.code === "job_history_not_found"`. Map generic 404s (such as older backends lacking the history endpoint) and caught errors to `503 Update task unavailable` with a fixed local message so private tasks are not disclosed and backend infrastructure details never reach the browser.
   - **Cited publication event lookup** (`apps/web/app/api/backend/publications/[runId]/events/upcoming/route.ts`, `GET`; tested in `apps/web/lib/cited-event-proxy.test.ts`): forward only a single cited event identity (`ticker`, `kind`, and one of `eventId` or `researchEventId`; `query.size === 3`) to `/v1/snapshots/{runId}/events/cited`. Calendar browsing parameters (dates, scopes, pagination) belong to the calendar list endpoint and are rejected with `400`.
   - **Valuation maintenance comparison** (`apps/web/app/api/backend/research/[ticker]/valuation-maintenance/route.ts`, `POST`; tested in `apps/web/workspace/valuation-maintenance.test.ts`, `apps/web/e2e/valuation-maintenance.spec.ts`): uses `POST` solely to pass comparison assumptions; it is a pure comparison that neither saves a valuation model nor contacts MaxAI.
   - **Valuation evidence notices** (`apps/web/app/api/backend/valuation/evidence-notices/route.ts`, `GET`, and `apps/web/app/api/backend/valuation/evidence-notices/[ticker]/seen/route.ts`, `POST`; tested in `apps/web/workspace/evidence-notices.test.ts`, `apps/web/e2e/valuation-alerts.spec.ts`): notices are local-only comparisons for saved valuation versions and remain off unless enabled in Settings. Marking a notice seen records only what the reader opened and never saves or mutates a valuation version.
   - **Omitted default empty snapshot collections** (`apps/web/lib/overview-snapshot.ts`, `isOverviewSnapshot`; tested in `apps/web/lib/snapshot-cache.test.ts`): validate only the fields Overview interprets and accept `undefined` collection fields (`accounts`, `holdings`, `technical`, `valuations`, `contributions`) because the Hub omits default empty collections.

## Consequences

- Prevents silent double-compression defects after Next.js upgrades and keeps streaming assistant tokens responsive while bounding abandoned LLM runs.
- Narrow query validation and bounded local error messages protect private backend tasks and prevent leaking raw infrastructure details to browsers.
- If OpenAPI descriptions are later added for the valuation maintenance and evidence-notice endpoints, keep them aligned with these non-mutating contracts.
