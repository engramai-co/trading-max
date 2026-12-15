# ADR-0146: Keep operational status out of product UI

## Status

Accepted

## Context

Operational monitoring and issue history now run in the standalone Admin Dashboard (`admin/`, reading Hub `/admin/v1/state` and `/admin/v1/issues`), while first-sync progress, retry and balance confirmation moved to **Settings → Accounts & data**. Keeping parallel operational diagnostics, pipeline alerts, data as-of timestamps, staleness warnings and offline/disconnected banners inside the product workspace duplicates monitoring, clutters investment screens and forces every future client (web, PWA and iOS) to carry operational chrome.

On 5 December 2026 the owner decided to decouple monitoring from the product completely, accepting the trade-off that product surfaces do not indicate whether data is stale or offline.

## Decision

- Product clients (web, PWA and future iOS) must not show operational diagnostics, service or worker status, queue counts, pipeline alerts, data as-of timestamps, staleness warnings or offline/disconnected indicators.
- All operational health, issue history and recovery tracking live exclusively in `admin/`.
- Keep active loading feedback (such as initial waiting labels and the first-sync progress indicator) and empty-state retry actions so unreadable screens stay recoverable, and preserve silent background publication polling (`PublicationProvider`) so open tabs still pick up new snapshots automatically.
- Keep domain and accounting disclosures distinct from operational freshness: market session phase/close dates, pending cash-flow cutoffs (`HistoryCoverage`), issuer holding publication dates, per-position quote provenance and methodological metric caveats (such as ETF 1-year tracking validity) remain where they explain financial figures.
- Roll out in two phases:
  1. Remove items already replaced by `admin/` or retired outright: Overview **Needs attention** and `/refresh/attention` polling, product-page **Data status** links, product data as-of timestamps, staleness badges, offline/disconnected banners, retained-data refresh failure badges, and replaced `/health` diagnostic panels (runtime versions/workers/queues, 7-day job outcomes, diagnostic bundle export, runtime diagnostics disclosure, news/calendar freshness disclosure and service/snapshot status panel).
  2. Complete migration and retire `/health`:
     - Move user-facing refresh operations into **Settings → Accounts & data** (`apps/web/workspace/settings-updates.tsx`): 7-scope manual updates, active progress, next scheduled updates, update history/receipt drawer (`WorkspaceSheet`) with retry-same-scope, and direct **Update CFD review** trigger on CFD CSV import completion (`settings-preferences.tsx`). First-sync progress, retry and balance confirmation remain exclusively in the DESK-2 panel at the top of Accounts & data without duplication.
     - Drop remaining operational items from product UI: `/health` hero status card, runtime version evaluation (`evaluateDeploymentVersions`, `deriveHealthDecision`), worker health warnings, queue depth display, and retained-data poll-failure notices.
     - Retire `/health`: `apps/web/app/health/page.tsx` redirects to `/settings?tab=accounts` (preserving `scope`/`job` parameters); `/desktop/activity` redirects directly to `/settings?tab=accounts`; remove **Data status** from the desktop sidebar, mobile More menu and command-search `pageAliases` (replaced with an `Update data & history` command targeting `/settings?tab=accounts#data-updates`); redirect Settings and Automation links from `/health` to `#data-updates` / `/settings?tab=accounts#data-updates`; retarget MaxAI `update_issue` citations to `/settings?tab=accounts&job=...` while preserving Hub `diagnosis` role `page: "health"` compatibility.
     - Clean unused web BFF diagnostic plumbing: remove `/api/backend/health/outcomes`, drop `/ready`, `/v1/jobs/outcomes` and `?include_freshness=true` from `loadHealthDetails`, and project `/api/backend/health/details` to non-operational fields (`service`, `status`, `latestRunId`, `activeJobId`, `queue: { queued, running }`, `refresh`, `jobs`, `latestTerminalJobs`). Keep Hub endpoints, `contracts/openapi.json`, `/admin/v1/state`, `/admin/v1/issues`, `/api/backend/health`, `/api/backend/health/task` and `web-runtime.json` telemetry intact.

## Consequences

- Product screens stay focused on portfolio and research figures without operational chrome, and future iOS screens do not need to replicate diagnostics or offline banners.
- Readers cannot tell inside the product UI whether displayed figures are stale or whether the browser is offline; operational checks happen in `admin/`.
- Partially supersedes [ADR-0064](0064-job-outcomes-recovery-framing.md), [ADR-0068](0068-overview-attention-precedence.md) and [ADR-0106](0106-web-caching-prewarm-publications-and-health.md) where those records covered product-side operational diagnostics, attention strips, freshness labels and offline/publication-failure banners.
