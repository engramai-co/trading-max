# ADR-0106: Web caching, prewarming, publication polling, health, and build identity

## Status

Accepted

## Context

The Hub publishes new live snapshots every few minutes and may expire older snapshots via retention policies between any two browser requests. The web client runs both against remote HTTPS services and local loopback Hubs (which must stay usable without external internet access). Meanwhile, rolling deployments can briefly have components on differing versions, and queued job timestamps carry microsecond precision.

## Decision

1. **Prepared history server cache and prewarming** (`apps/web/lib/history-server.ts`, `apps/web/lib/history-prewarm.ts`, `apps/web/workspace/portfolio-history-query.ts`; tested in `apps/web/lib/history-server.test.ts`):
   - Because prepared history is keyed by immutable `runId`, a background poller (`startHistoryPrewarm`) prepares the default landing selections (`1D`/`total` for Overview, `3M`/`total` for Performance) as soon as a new `latestRunId` appears so the first reader after each run does not wait for cold computation.
   - Bound each cache (`liveCache`, `retainedCache`) to `ENTRIES = 8` and `32 MiB` (enough for prewarmed defaults plus active range/account switching). Because snapshot retention can expire between requests, cache hits still confirm existence via `HEAD /v1/dashboard/history?run_id=...` and evict the run on `404`.
   - Pass `openings` on history queries so "what moved" attribution strips receive exact P&L values from unthinned observations.

2. **Client snapshot cache persistence** (`apps/web/ui/snapshot-cache-provider.tsx`, `apps/web/lib/snapshot-cache.ts`, `apps/web/lib/snapshot-cache-server.ts`; tested in `apps/web/lib/snapshot-cache.test.ts`):
   - Hydrate persisted snapshots into TanStack Query with their original `updatedAt` timestamp and immediately call `invalidateQueries({ queryKey: key, exact: true, refetchType: "none" })` so mounted views revalidate even for immutable history keys whose normal `staleTime` is `Infinity`.
   - Reject entries aged 24 hours or more on read and repack. There is no scheduled deletion. [Clear site data](../../deploy/local/README.md#erase-a-workspace) separately for each browser profile, origin and installed app.
   - Swallow `localStorage` quota/disabled errors in `flush` and drop buffered entries so the live in-memory query cache works normally.
   - Validate persisted entries structurally with `isSnapshotEntry` (`apps/web/lib/snapshot-cache.ts:18-42`), restricting persistence to the four explicit GET query contracts (`dashboard-lens` for `"latest"`, `workspace-research-shell`, `workspace-research`, `portfolio-history`) plus envelope `version`, `scope`, freshness (`snapshotCacheMaxAge`, non-future `updatedAt`), entry count, and byte limits (`readSnapshotCache` / `packSnapshotCache`). `isSnapshotEntry` checks shape and bounds only — it does **not** authenticate data provenance. In the browser (`apps/web/ui/snapshot-cache-provider.tsx:25-34, 47-68`), entries are read from client-writable `localStorage`, structurally filtered through `readSnapshotCache`, and immediately invalidated (`refetchType: "none"`) for mount-time revalidation.
   - *(Historical)* The former Tauri desktop runtime also persisted a server-side disk snapshot cache under `<state_root>/runtime/web-snapshot-cache-v1/queries.json` because ephemeral desktop loopback ports invalidated WebView `localStorage`; that disk cache was retired when `apps/desktop` was removed from `main`, leaving `snapshotCacheScope()` in `apps/web/lib/snapshot-cache-server.ts` for scoping browser `localStorage` keys.

3. **Publication polling and selective invalidation** (`apps/web/lib/publication.ts`, `apps/web/lib/publication-queries.ts`, `apps/web/ui/publication-provider.tsx`, `apps/web/ui/query-client.ts`; tested in `apps/web/lib/publication.test.ts`):
   - Run one `watchPublications` scheduler per document; discard stale in-flight responses after failed probes or aborts, and race `read(signal)` against an `abort` event listener promise so transports that ignore `AbortSignal` still settle at the timeout deadline.
   - Reuse cached `["workspace-health"]` data younger than `15_000` ms when successful and carrying a build ID if the client requires one instead of issuing redundant `/api/backend/health` calls.
   - Track two consecutive failed checks (`failures >= 2`) internally for deduplicated initial-outage retry (`useUnavailablePublicationRetry`); user-facing `usePublicationFailure` and `useBrowserOnline` offline banners were retired by [ADR-0146](0146-decouple-operational-status-from-product-ui.md).
   - Wake a background health check on `online`, `focus` and `visibilitychange` so open views silently pick up new snapshots after reconnect without displaying offline banners.
   - On each successful check with a `runId`, refresh active, idle queries for an older run (latest dashboard lenses, research shell, overview and ledger research, enabled evidence notices). Skip the latest Overview lens during local confirmation.
   - Retry failed queries even for the same run, including other research views, prices and evidence notices regardless of enablement. Retry failed portfolio history only for the published run. Keep the same activity, idle and confirmation guards.

4. *(Historical)* The retired analysis panel kept in-flight runs in memory across tab and ticker changes. The web client no longer tracks those runs.

5. **Job timestamps and bounded health probes** (`apps/web/lib/health.ts`, `apps/web/lib/health-server.ts`):
   - [ADR-0146](0146-decouple-operational-status-from-product-ui.md) retired product-side deployment version checks (including the rolling-deploy grace window), worker diagnostics and the supplementary seven-day `/v1/jobs/outcomes` probe. Silent publication polling continues.
   - Sort failed and interrupted terminal jobs newest first in `byNewest`, breaking millisecond ties by comparing the original timestamp strings.
   - Keep the last completed (`failed`/`interrupted`) outcome in `unresolvedScopeFailures` while a newer retry is `queued` or `running`, clearing it only after a completed success.
   - Return bounded endpoint errors from `probe` without exposing raw upstream bodies. Keep `RefreshState.sectors` optional and nullable for older services.

6. **Build ID synchronization, telemetry, and error-boundary recovery** (`apps/web/next.config.ts`, `apps/web/lib/web-build.ts`, `apps/web/lib/web-runtime-server.ts`, `apps/web/app/error.tsx`; tested in `apps/web/lib/web-runtime-server.test.ts`):
   - Generate a single UUID per `PHASE_PRODUCTION_BUILD` and reuse it for both `env.NEXT_PUBLIC_TRADING_MAX_WEB_BUILD_ID` and `generateBuildId()`; standalone startup consumes the serialized build config. Access `process.env.NEXT_PUBLIC_TRADING_MAX_WEB_*` statically in `web-build.ts` so Next.js substitutes identical compile-time values in both browser and standalone server bundles.
   - If writing or renaming the temporary runtime file fails, attempt to unlink it. Ignore `ENOENT`, warn once for other cleanup errors and rethrow the original publish error. `publish` catches it so telemetry cannot interrupt the web server.
   - In the root `ErrorPage`, trigger `window.location.reload()` rather than React's `reset()` because a component reset reuses failed reads cached inside the current document's `QueryClient`.

## Consequences

- Restored snapshots can appear before revalidation. Prepared history cache hits still require a retained run.
- Local loopback Hubs continue operating smoothly offline, and flaky single-drop checks do not trigger noisy error banners.
