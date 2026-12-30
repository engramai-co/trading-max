# Trading Max documentation

## Install and use

- [Local installation and web app (PWA)](installation/local-installation.md) — first-time source setup, login services, Safari Add to Dock / Home Screen, provider keys and first-sync checks.
- [Local upgrades, rollback and uninstall](../deploy/local/README.md) — `deploy/local/upgrade.sh` (`v1.97.19`), backups and `--restore-backup`.
- [Portfolio guide](guides/portfolio.md) — account scopes, holdings, look-through, Money & P&L, return comparison, Markets and Review.
- [Research guide](guides/research.md) — searching stocks, funds and indices; financials, charts, technicals, estimates, valuation, options and journal.
- [ETF coverage](guides/etf-coverage.md) — supported issuers, cache layout, tracking difference, overlap, HMRC reporting status, data rights and US ETF references.
- [Data and metrics](guides/data-and-metrics.md) — data sources, optional Alpaca and EODHD feeds, currency/FX rules, intraday reconstruction and decision review.
- [Support](../SUPPORT.md) · [Privacy](../PRIVACY.md) · [Security](../SECURITY.md)

## Architecture and API

- [API and contracts](api/README.md) — generated OpenAPI contract (`contracts/openapi.json`), route groups, write auth and error semantics.
- [System overview](architecture/system-overview.md) — runtime layers, schedulers/monitors, current repository layout and planned layout note.
- [Durable job runtime](architecture/durable-job-runtime.md) — SQLite job queue, three worker lanes, publication recovery and concurrent sync rules.
- [History storage](architecture/history-storage.md) — content-addressed artifacts, history/JSON chunking, `TMJSON1` compression, read-only object packs and query caches.
- [Portfolio and broker](architecture/portfolio-and-broker.md) — Trading 212 ingestion, balance reconciliation, unified intraday NAV history and performance/risk formulas.
- [Interface and UI](architecture/interface-and-ui.md) — dashboard lenses, pinned history BFF caching, workspace routes, Palette A / Tailwind v4 styling and composition charts.
- [Markets and security master](architecture/markets-and-security-master.md) — index registry, sector boards, breadth/depth, OpenFIGI/Yahoo enrichment and GICS taxonomy.
- [Research workspace](architecture/research-workspace.md) — lens projection tiers, caching/latency, estimate-history ledger, MaxAI readings, technical/options scoring and venue resolution.
- [Company valuation](architecture/valuation-model.md) — statement valuation families, share-unit/ADR filing references, historical P/E screening, evidence tools, drafting and maintenance walk.
- [Assistant and model transport](architecture/agent-runtime.md) — MaxAI runtime, Pydantic AI transport, ChatGPT device login, legacy synthesis, macro calendars and evaluation.

## Contribute and operate

- [Contributing](../CONTRIBUTING.md) · [UI components](../apps/web/components/ui/README.md) · [Portfolio math parity](../apps/web/lib/portfolio/parity/README.md) · [Brand assets](../apps/web/public/brand/README.md) · [MaxAI-Bench](../tools/assistant_eval_README.md)
- [CI verification](operations/ci-validation.md) · [Selection rules](adr/0154-ci-required.md)
- [Deployment profiles](../deploy/README.md) · [Advanced macOS service deployment](../deploy/macos/README.md)
- [Log redaction and allow-lists](operations/logging-redaction.md) — structured log allow-lists, exception reduction, canary tests and `0600` log permissions.
- [Admin read-only credentials](operations/admin-credentials.md) — issuing, listing and revoking per-Hub OVH monitoring credentials for `/admin/v1/*`.
- [Threat model](security/threat-model.md) — data flow, trust boundaries, STRIDE per boundary, residual risks and their TODO items.
- [Storage maintenance](operations/storage-maintenance.md) — rebuildable query caches, installation budget census and hard-linked shared runtime dependencies.
- [Simulated-broker preview](operations/broker-mock-preview.md) — testing the web app offline with mock Trading 212 inputs and seeded market data.

## Archive

- [Retired Tauri desktop App](archive/desktop-tauri.md) — historical summary and archived release/QA notes (removed from `main`; preserved at `archive/tauri-final-2026-12`).
- [Legacy onboarding archive](archive/onboarding/README.md) — existing-installation triage reference and pointer to the archived onboarding runbook.
