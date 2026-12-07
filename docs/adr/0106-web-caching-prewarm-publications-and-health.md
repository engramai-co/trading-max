# ADR-0106: Web caching, prewarming, publication polling, health, and build identity

## Status

Accepted

## Context

The Hub publishes new live snapshots every few minutes and may expire older snapshots via retention policies between any two browser requests. The web client runs both against remote HTTPS services and local loopback Hubs (which must stay usable without external internet access). Meanwhile, rolling deployments can briefly have components on differing versions, and queued job timestamps carry microsecond precision.

## Decision

1. **Prepared history server cache and prewarming** (`apps/web/lib/history-server.ts`, `apps/web/lib/history-prewarm.ts`, `apps/web/lib/portfolio-history-query.ts`; tested in `apps/web/lib/history-server.test.ts`):
   - Because prepared history is keyed by immutable `runId`, a background poller (`startHistoryPrewarm`) prepares the default landing selections (`1D`/`total` for Overview, `3M`/`total` for Performance) as soon as a new `latestRunId` appears so the first reader after each run does not wait for cold computation.
   - Bound each cache (`liveCache`, `retainedCache`) to `ENTRIES = 8` and `32 MiB` (enough for prewarmed defaults plus active range/account switching). Because snapshot retention can expire between requests, cache hits still confirm existence via `HEAD /v1/dashboard/history?run_id=...` and evict the run on `404`.
   - Pass `openings` on history queries so "what moved" attribution strips receive exact P&L values from unthinned observations.

2. **Client and desktop snapshot cache persistence** (`apps/web/ui/snapshot-cache-provider.tsx`, `apps/web/lib/snapshot-cache.ts`, `apps/web/lib/snapshot-cache-server.ts`; tested in `apps/web/lib/snapshot-cache.test.ts`):
   - Hydrate persisted snapshots into TanStack Query with their original `updatedAt` timestamp (keeping freshness labels honest) and immediately call `invalidateQueries({ queryKey: key, exact: true, refetchType: "none" })` so mounted views revalidate even for immutable history keys whose normal `staleTime` is `Infinity`.
   - Swallow `localStorage` quota/disabled errors in `flush` and drop buffered entries so the live in-memory query cache works normally.
   - Validate persisted entries structurally with `isSnapshotEntry` (`apps/web/lib/snapshot-cache.ts:18-42`), restricting persistence to the four explicit GET query contracts (`dashboard-lens` for `"latest"`, `workspace-research-shell`, `workspace-research`, `portfolio-history`) plus envelope `version`, `scope`, freshness (`snapshotCacheMaxAge`, non-future `updatedAt`), entry count, and byte limits (`readSnapshotCache` / `packSnapshotCache`). `isSnapshotEntry` checks shape and bounds only — it does **not** authenticate data provenance. In the browser (`apps/web/ui/snapshot-cache-provider.tsx:25-34, 47-68`), entries are read from client-writable `localStorage`, structurally filtered through `readSnapshotCache`, and immediately invalidated (`refetchType: "none"`) for mount-time revalidation.
   - For the frozen supervised desktop runtime, because each launch uses an ephemeral loopback port (invalidating WebView `localStorage` across relaunches), persist the derived cache under `<state_root>/runtime/web-snapshot-cache-v1/queries.json` outside the app bundle and serialize read/merge/atomic-rename writes on `globalThis.tradingMaxSnapshotCacheWrite` across duplicate Next.js route module evaluations (relying on the supervisor for single-process workspace ownership). The provenance invariant — persisting only responses produced by the bundled service, never browser input — applies specifically to this desktop disk cache, where server-only `rememberDesktopSnapshot` and `rememberDesktopSnapshotResponse` (`apps/web/lib/snapshot-cache-server.ts:68-72, 93-99`) are called exclusively by the four Next.js backend proxy routes (`apps/web/app/api/backend/dashboard/history/route.ts`, `dashboard/lens/[view]/route.ts`, `research/shell/route.ts`, `research/[ticker]/lens/[view]/route.ts`) on successful upstream responses.

3. **Publication polling and selective invalidation** (`apps/web/lib/publication.ts`, `apps/web/lib/publication-queries.ts`, `apps/web/ui/publication-provider.tsx`, `apps/web/ui/query-client.ts`; tested in `apps/web/lib/publication.test.ts`, `apps/web/workspace/health-runtime.test.ts`):
   - Run one `watchPublications` scheduler per document; discard stale in-flight responses after failed probes or aborts, and race `read(signal)` against an `abort` event listener promise so transports that ignore `AbortSignal` still settle at the timeout deadline.
   - Reuse cached `["workspace-health"]` data younger than `15_000` ms (Activity already polls it on a 5-second cadence) instead of issuing redundant `/api/backend/health` calls.
   - Report publication failure only after two consecutive failed checks (`failures >= 2`) so a single transient network drop does not alarm the user.
   - Treat browser `online`/`offline` events as hints that wake a health check rather than deciding service reachability directly, because a local loopback Hub remains reachable offline. Keep `useBrowserOnline` separate from TanStack Query's paused state so views showing cached data also reflect browser connectivity.
   - On a new `runId`: retry `portfolio-history` only if the current key failed (new keys arrive from the updated lens `runId`); invalidate `workspace-research` only for `overview` and `ledger` (which contain snapshot-dependent holdings/records); invalidate `evidence-notices` only when `enabled === true`.

4. **Module-level analysis run state** (`apps/web/lib/analysis-runs.ts`):
   - Keep active analysis run maps and listeners at module scope so unmounting a panel while switching tabs or tickers never cancels or hides an in-flight analysis run.

5. **Deployment version checks, job timestamps, and health probe bounding** (`apps/web/lib/health.ts`, `apps/web/lib/health-server.ts`; tested in `apps/web/lib/health-versions.test.ts`, `apps/web/lib/health.test.ts`, `apps/web/lib/health-server.test.ts`):
   - Confirmed version/commit conflicts across live components take precedence over missing metadata. Bind the 30-second rolling-deploy grace window specifically to the differing pair so an unrelated restarting worker cannot mask a stale web/API divergence.
   - Without confirmed conflicts, report `matched` only when both `web` and `api` are present, at least two active components exist, and every active component reports comparable `version` and `gitCommit`.
   - Break millisecond ties in `byJobTimestamp` by parsing the full fractional-second digits because `Date.parse` truncates microsecond queue timestamps to milliseconds.
   - Keep the last completed (`failed`/`interrupted`) outcome in `unresolvedScopeFailures` while a newer retry is `queued` or `running`, clearing it only after a completed success.
   - Fall back to bounded endpoint-level errors in `probe` instead of returning raw upstream bodies, and isolate the supplementary 7-day `/v1/jobs/outcomes` probe so its failure returns `null` without degrading aggregate service health.
   - Keep `RefreshState.sectors` (`apps/web/lib/types.ts:201`) and `HealthWorker.sqlite` (`apps/web/lib/types.ts:248`) optional and nullable (`? | null`), matching `contracts/openapi.json` (`RefreshState` and `WorkerHealth`, where neither field appears in `required`), `services/api/trading_max_api/models.py:286,461`, and generated `apps/web/lib/api-schema.ts:8301,11934`, so older or mixed-version services and workers predating sector-board or SQLite runtime reporting remain valid (`apps/web/lib/health-server.test.ts:143-146`, `apps/web/lib/health.test.ts:537-538`, `apps/web/workspace/health.tsx:248-253`). Making either field non-optional in `apps/web` requires changing the backend model and publishing the updated OpenAPI contract first, after a compatibility window.

6. **Build ID synchronization, telemetry, and error-boundary recovery** (`apps/web/next.config.ts`, `apps/web/lib/web-build.ts`, `apps/web/lib/web-runtime-server.ts`, `apps/web/app/error.tsx`; tested in `apps/web/lib/web-runtime-server.test.ts`, `apps/web/e2e/runtime-versions.spec.ts`):
   - Generate a single UUID per `PHASE_PRODUCTION_BUILD` and reuse it for both `env.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID` and `generateBuildId()`; standalone startup consumes the serialized build config. Access `process.env.NEXT_PUBLIC_TRADING_MAX_WEB_*` statically in `web-build.ts` so Next.js substitutes identical compile-time values in both browser and standalone server bundles.
   - Swallow failures inside `publish` when writing `web-runtime.json` (`apps/web/lib/web-runtime-server.ts:95-113`) so runtime telemetry never interrupts or crashes the web server. (`writeWebRuntimeFile`'s `finally` `unlinkSync` `catch {}` at line 77 currently also swallows non-`ENOENT` cleanup failures; that defect is tracked separately as an Excuse for diagnostic/orphan-file cleanup without masking the original write error.)
   - In the root `ErrorPage`, trigger `window.location.reload()` rather than React's `reset()` because a component reset reuses failed reads cached inside the current document's `QueryClient`.

## Consequences

- Cold landings after a live refresh stay fast without concealing stale age or serving expired publications.
- Local loopback Hubs continue operating smoothly offline, and flaky single-drop checks do not trigger noisy error banners.
- Desktop snapshot cache persistence (`snapshot-cache-server.ts`) can be retired together with the frozen Tauri desktop App.
