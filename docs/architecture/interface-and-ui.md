# Interface lenses and web UI

## Dashboard lenses

Interactive pages read typed per-view endpoints under `GET /v1/dashboard/lens/{view}?detail=summary` rather than the legacy aggregate `/v1/dashboard` (guarded by `apps/web/scripts/check-frontend-architecture.mjs`). Six `DashboardLensName` views:

- `overview` — headline balances, positions summary, latest readings
- `holdings-positions` — direct broker positions (optional `account=A|B`)
- `holdings-lookthrough` — combined direct + ETF look-through allocations
- `analytics` — daily NAV history, `benchmark_series`, `cfd`, risk (`projection=risk` for citations)
- `review` — cross-account and single-account decision review
- `account-analysis` — single-account projection (`account=A|B|C`; browser route `/account-analysis` redirects to `/review`)

**Retained snapshot citations:** pass `runId` (forwarded by BFF as `run_id`) together with `detail=summary` on `overview`, `holdings-positions`, `holdings-lookthrough`, `analytics` (`projection=risk`), `review` and `account-analysis` (`A`/`B` only; `account=C` returns HTTP 422).

**Other product lenses:** Markets (`/sectors` → `/api/backend/sectors`, `/api/backend/indices/[[...path]]`), ETF portfolio evidence (`/v1/dashboard/etfs`, `/v1/dashboard/etfs/{isin}`), Research (`/v1/research/**`, `/v2/research/**`), MaxAI assistant (`/api/backend/assistant/**`), and Settings (`/v1/settings/**`, including manual refresh, schedule display, task history and CFD updates under **Accounts & data**). Product pages do not poll operational attention endpoints or display data as-of times, staleness warnings or offline indicators ([ADR-0146](../adr/0146-decouple-operational-status-from-product-ui.md)).

## On-demand portfolio history

Summary lenses omit embedded intraday history (which exceeds ~15 MB on long-running installs with `detail=full`). The browser fetches pinned chart data through the Next.js BFF against `GET /v1/dashboard/history?run_id=<runId>&range=<range>&scope=<scope>`:

- Keeps the lens's `runId` so cards and charts never mix snapshots.
- Attribution `opening=` queries accept at most 2 exact ISO instants (never combined with `page`), matching within the 5-minute `SYNC_MS` window. Exact detail records paginate at 20 rows (`historyPage`).
- Pure calculation modules live in `apps/web/lib/portfolio/` (with Python parity in `hub/backend/src/trading_max/portfolio_math/`).
- **BFF server preparation caches (`apps/web/lib/history-server.ts`):** two separate caches — `liveCache` (latest publication) and `retainedCache` (pinned older snapshots). **Each** cache holds up to **8 selections**, **32 MiB** of serialised results, a **10-minute** TTL and up to **4** concurrent in-flight computations, and revalidates cached hits via `HEAD /v1/dashboard/history?run_id=...` before returning. With browser sessions enabled, the server scopes cached and pending work by session digest, revalidates pending hits and skips anonymous prewarming.

## Web routes and shell

Browser pages (`apps/web/app/`): `/` (Overview), `/holdings` (Holdings), `/analytics` (Performance & risk / mobile Returns), `/sectors` (Markets), `/research` (Research), `/review` (Review), `/account-analysis` (permanent redirect to `/review`), `/health` (compatibility redirect to `/settings?tab=accounts`), `/settings` (Settings). Retired `/desktop/**` routes and `GET /api/desktop` return HTTP 404.

- **Navigation:** desktop uses an **icon-only rail** with tooltip hints (`NavigationHint`, `aria-label`); small screens use a bottom dock plus a non-modal `DropdownMenu` (`modal={false}`). Global search (`mx-topbar-search`) sits in the top bar on both desktop and mobile viewports.
- **MaxAI assistant:** mounted globally via `<AssistantEntry />` and `<AssistantPanel />` (`apps/web/workspace/assistant/`), covering the visual viewport and dock on phones. The entry, Ctrl/Cmd+J, the panel and every page reading appear only while **Settings → MaxAI → Show MaxAI in the interface** is on (`assistantVisible` on `/v1/profile`, off by default; [ADR-0119](../adr/0119-maxai-interface-switch.md)).
- **Overview sector card:** defaults to US (`mx-overview-market`) and switches across Global (MSCI ACWI weighted map) and 10 regional markets (`us`, `eu`, `uk`, `hk`, `kr`, `jp`, `tw`, `in`, `ca`, `au`); weighted treemap activates on non-phone fine pointers.
- **Settings tabs:** Accounts & data (Trading 212, manual data updates/schedules/history, optional Alpaca Market data, optional EODHD index data, CFD import), Model connections, MaxAI assistant, Update schedule (3 schedule toggles + new-evidence notices switch), Preferences (including registered devices when enabled).

## Visual system and CSS architecture

- **Palette A (neutral ink, Luma finish, `apps/web/app/shadcn-theme.css`):** neutral zinc light surfaces (`--background: #fafafa`, `--card: #ffffff`, `--sidebar: #fafafa`), neutral zinc dark surfaces (`--background: #09090b`, `--card: #121214`, `--sidebar: #09090b`), cobalt primary accent (`#1768e5`).
- **Styling stack:** Tailwind CSS v4 + shadcn/ui (`base-luma`, `@base-ui/react`, `lucide-react`). `app/globals.css` establishes `@layer` order (Preflight in base layer, authored surface rules below utilities), Tailwind/tw-animate/shadcn imports, `shadcn-theme.css`, `@source` directives and `@custom-variant dark`.
- **Residual CSS files (`apps/web/app/styles/`):** 5 small files (`01-foundation.css`, `02-page.css`, `03-components.css`, `05-settings-jobs-command.css`, `12-phone-rhythm.css`). Deferred assistant stylesheets: `workspace/assistant/readings.css` and `workspace/assistant/research.css` (sidebar styling uses Tailwind utilities in `sidebar-classes.ts`). Architecture rules enforce ≤900 lines/file, ≤160 chars/line, 1 declaration/line and zero `@mantine`, `@phosphor-icons` or `@radix-ui` imports.

## Look-through composition interactions

`AllocationComposition` (`apps/web/workspace/allocation-composition.tsx`) renders doughnut charts for **Companies** (direct + via-funds GBP splits, optional `Unresolved & other assets` remainder, non-expandable `Other companies` tail), **Countries**, **Sectors** (`industryAllocation`) and **GICS sub-industries**:

- Shows top 12 categories plus a single tail slice representing full-portfolio fractions (never rescaled to 100%).
- Pairs the ring with a persistent detail panel and full-width clickable rows for small slices.
- Keyboard selection on the focused ring supports `ArrowLeft`, `ArrowRight`, `Home` and `End`.
- Non-company tabs toggle between **Composition** and **Details** (an `EvidenceTable` with `Category`, `Value · GBP` and `Weight` — the former percentage-bar ranking track was removed).
