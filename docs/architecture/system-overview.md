# System overview and repository layout

Trading Max is a single-user, local-first, read-only investment workspace. All services bind to loopback (`127.0.0.1`) by default; secrets live in the OS credential manager; account state lives outside the checkout and outside Git.

## Runtime layers

1. **Web UI and BFF (`apps/web`, `127.0.0.1:3413`):** Next.js standalone server (also installable as a PWA via `manifest.webmanifest/route.ts`). Uses the server-side proxy token by default. The opt-in [device session](../adr/0140-device-sessions.md) mode uses a per-browser HttpOnly cookie instead. Prepares chart histories and paginated records (`pageSize=20`) behind dual in-memory caches ([interface & UI](interface-and-ui.md)).
2. **FastAPI control plane (`hub/api`, `127.0.0.1:8421`):** Uvicorn calls the `trading_max_api.app:create_app` factory at startup. The API serves lens endpoints, OpenAPI schema, snapshot/artifact downloads and MaxAI chat. Writes refresh requests to `trading_max.db` and runs lightweight background schedulers and monitors: `scheduler`, `intraday_scheduler`, `performance_scheduler`, `alert_monitor` (off by default; 300 s held / 900 s watchlist), `sector_monitor` (on by default in `Settings.from_env()` via `TRADING_MAX_SECTOR_MONITOR_ENABLED`), `oauth_login` and `brief_writer`.
3. **Durable worker (`hub/api/trading_max_api/worker_main.py` + `hub/backend/`):** Claims leased jobs in three trigger-isolated lanes (`main`, `-live`, `-analysis`), executes typed application stages and publishes immutable snapshots ([durable job runtime](durable-job-runtime.md)).
4. **External state root:**
   - `trading_max.db` (SQLite, migrations `0001_initial.sql`–`0038_watchlist_follow_up.sql`): `jobs`, `job_stages`, `job_events`, `worker_heartbeats`, `stage_cache`, `pending_account_check`, `device_sessions`, `connected_ai_link`, `connected_ai_evidence`, integration settings, LLM route policy, `model_requests`, `model_limit_events`, `model_turns`, `model_circuits`, `research_estimate_history`, legacy synthesis state (`analysis_runs`, `analysis_latest`, `analysis_latest_lens`) and MaxAI tables (`assistant_preferences`, `assistant_chat_consents`, `assistant_conversations`, `assistant_conversation_entries`, `assistant_readings`, `assistant_brief_attempts`).
   - Content-addressed immutable artifacts under `artifacts/sha256/` with atomic `latest.json` pointer (`SnapshotStore`). Default API manifest reads set `verify_artifacts=False` (no per-artifact checksum sweep). JSON readers (`get_json`/`get_ref`) and the `application/json` branch of artifact download routes verify checksums once per physical file stamp per store instance, and chunked artifacts on every read (re-verifying whenever file or pack metadata changes; [ADR-0120](../adr/0120-artifact-digest-verification-per-file-stamp.md)); non-JSON download requests only verify existence via `artifact_path()` and stream the loose file via `FileResponse` without re-hashing (`get_bytes()` checks sidecar digests when called directly). Rebuildable SQLite query caches (`history-query-cache-v1`, `retained-history-query-cache-v1`) and EODHD quota DB (`state/indices/eodhd-v1/budget.sqlite3`) sit alongside ([history storage](history-storage.md)).

## Schedules and boundaries

Hub environment switches accept `1/0`, `true/false`, `yes/no` and `on/off`
regardless of case. Unset switches use defaults. Other values stop startup.
Typed JSON writes reject unknown top-level fields with HTTP 422.
Chat accepts the AI SDK envelope and extension fields. CFD imports take
raw CSV bytes. Refresh, cancellation and removal actions without inputs
accept an omitted body or `{}`.

Fresh local installations start scheduled collection disabled. Three Settings schedule categories:

- **Account state & intraday history (`live` / `intraday`):** broker-value anchor every `600` s (210-day retention).
- **Performance calculations (`performance`):** daily NAV/performance replay every `1800` s (`skip_sync=True`).
- **Research & daily reconciliation (`research`):** runs at `full_refresh_times` (default `06:30, 12:00, 17:30, 22:30` `Europe/London`). At `daily_reconciliation_time` (default `22:30`, required to be in `full_refresh_times`), the scheduler submits scope **`all`** (`skip_sync=False`, `trigger="reconciliation"`).
  When London (`XLON`) or New York (`XNYS`) closes early, the scheduler adds one research refresh per affected market an hour after its close. Each reuses the broker snapshot (`skip_sync=True`) and can trigger [automatic analysis](durable-job-runtime.md#snapshot-publication-and-crash-recovery). Fixed runs take priority. An extra run expires at the next fixed slot or four hours after the close, whichever comes first.

Manual scopes: `all`, `accounts`, `research`, `cfd`, plus `live`/`intraday`/`performance`.

- **AI boundary:** interactive read-only **MaxAI** assistant (`hub/api/trading_max_api/agent/`) is opt-in, hidden from the interface until turned on in Settings, and backed by Pydantic AI. Legacy snapshot-bound LLM synthesis defaults to disabled (`TRADING_MAX_LLM_ANALYSIS_ENABLED=false`; `decision_review` is the sole on-demand exemption).
- **Backups:** standalone scheduled backups and pack-writing maintenance were removed in `v1.97.16`. Local workstation upgrades via `deploy/local/upgrade.sh` (`v1.97.19`) write pre-stop online and post-stop quiescent full-state backups under `~/Backups/Trading Max/`.
- **Monitoring:** operational monitoring is moving out of the product workspace to a separate admin dashboard on an external VPS.

## Current repository layout

| Path | Ownership |
|---|---|
| `apps/web/app/` | Next.js App Router pages, BFF proxy routes (`/api/backend/**`), global CSS, `manifest.webmanifest/route.ts` |
| `apps/web/workspace/` | Feature views, charts, overlays and MaxAI assistant UI (`workspace/assistant/`) |
| `apps/web/components/ui/` | Tailwind CSS v4 + shadcn/ui (`base-luma`, `@base-ui/react`) primitives |
| `apps/web/ui/` | Shared chart wrappers and `brand-mark.tsx` |
| `apps/web/lib/` | Proxy helpers, generated `api-schema.ts`, pure `lib/portfolio/` math + parity fixtures |
| `apps/web/scripts/`, `apps/web/e2e/`, `apps/web/tests/` | Architecture/bundle/audit checks, Playwright E2E specs and loading benchmark |
| `hub/api/trading_max_api/` | FastAPI app, `routes/`, `projections/` (no route/FastAPI/dashboard imports), `agent/` (MaxAI runtime), schedulers and `worker_main.py` |
| `hub/backend/src/trading_max/` | Pure `domain/`, `application/` stages, `analytics/`, `ingestion/`, `reference/` (+ `reference/data/`), `research/`, `portfolio_math/` (Python parity port), `llm/`, `synthesis/`, `infrastructure/` (stores, chunks, read-only packs, redaction), `worker/` |
| `hub/backend/migrations/` | Sequential SQL migrations for `trading_max.db` (`0001`–`0038`) |
| `contracts/` | Generated `openapi.json` HTTP contract |
| `admin/` | Standalone operations dashboard, probes and weekly reporting package (`admin/pyproject.toml`, `admin/uv.lock`; reads the Hub only via `contracts/openapi.json`) |
| `deploy/local/` | Foreground launcher (`start.sh`), macOS login-service installer (`install-macos-service.py`) and transactional tag upgrader (`upgrade.sh`) |
| `deploy/macos/` | Operator-managed unattended macOS LaunchAgent deployment (`deploy.sh`, `release-manager.py`, `configure-host.py`) |
| `tools/` | OpenAPI generator, hygiene/doc/release checks, simulated-broker preview, data importers, MaxAI-Bench |
| `hub/backend/tests/`, `hub/api/tests/` | Python unit, parity, canary and deployment tests |

[`apps/ios/`](../../apps/ios/README.md) contains the read-only SwiftUI iPhone app, generated response types and shared color assets. It uses the private web origin for device enrollment, pinned portfolio summaries and global indices.

## Generated contracts and version surfaces

- `uv run python tools/generate_openapi.py` → `contracts/openapi.json`
- `npm --prefix apps/web run generate:api-types` → `apps/web/lib/api-schema.ts`
- Active lockfiles: `uv.lock`, `apps/web/package-lock.json`, `admin/uv.lock`. Product version checks align `VERSION` across 13 surfaces (`tools/release_contract.py`).

Setup: [local installation](../installation/local-installation.md) · Upgrades: [deploy/local/README.md](../../deploy/local/README.md) · API: [docs/api/README.md](../api/README.md).
