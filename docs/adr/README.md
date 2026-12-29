# Architecture decision records

Architecture decision records (ADRs) capture important, non-obvious engineering,
domain, and operational decisions that cannot be read directly from names,
types, and tests.

## Numbering and file naming

Use sequential four-digit prefixes and short lowercase kebab-case slugs:

```text
docs/adr/0001-short-decision-title.md
```

Never reuse a number. When a later decision replaces an earlier one, add a new
ADR and mark the earlier record `Superseded by ADR-NNNN`.

## Format

Keep each record short, specific, and true to the current code. Link to the
relevant source modules or tests from the ADR instead of placing reference
comments inside source files.

```markdown
# ADR-NNNN: Title

## Status

Accepted | Proposed | Deprecated | Superseded by ADR-MMMM

## Context

The facts, constraints, and forces that require a decision.

## Decision

What Trading Max does and any invariants that must hold.

## Consequences

Trade-offs, operational effects, and follow-up work.
```

## Index

| ID | Title | Status |
|---|---|---|
| [ADR-0001](0001-cfd-ledger-and-transfer-boundaries.md) | CFD Ledger Ingestion, FX Conversion, and Household Transfer Boundaries | Accepted |
| [ADR-0002](0002-decision-review-and-campaign-analytics.md) | Decision review, evidence replay, and campaign analytics | Accepted |
| [ADR-0003](0003-desktop-workspace-and-upgrade-lifecycle.md) | Desktop Workspace Isolation and Pre-Upgrade Rollback Lifecycle | Retired — Removed from `main` with `apps/desktop`; preserved at `archive/tauri-final-2026-12`. |
| [ADR-0004](0004-earnings-multiples-and-sec-disclosures.md) | Earnings multiples, SEC disclosures, and trailing P/E screening | Accepted |
| [ADR-0005](0005-exchange-venues-and-closing-auctions.md) | Exchange venues, calendars, closing auctions, and market-data sessions | Accepted |
| [ADR-0006](0006-fund-holdings-lookthrough-and-hmrc.md) | Fund Holdings Look-Through, Issuer Quirks, Peer Cohorts, and HMRC Reporting | Accepted |
| [ADR-0007](0007-historical-nav-and-cash-flow-replay.md) | Historical NAV reconstruction, legacy recovery, and cash-flow replay | Accepted |
| [ADR-0008](0008-intraday-alpaca-and-day-attribution.md) | Intraday pricing, Alpaca feed routing, and day attribution | Accepted |
| [ADR-0009](0009-llm-providers-and-pi-device-login.md) | LLM Provider Transports, Codex OAuth Refresh, and Isolated Pi Device Login | Accepted |
| [ADR-0010](0010-local-bootstrap-and-credential-isolation.md) | Local CLI Bootstrap and Credential Namespace Isolation | Accepted |
| [ADR-0011](0011-log-redaction-boundaries.md) | Log Redaction Boundaries | Accepted |
| [ADR-0012](0012-macro-calendars-and-research-news.md) | Macro calendars, analyst earnings evidence, estimate history, and research news | Accepted |
| [ADR-0013](0013-market-research-routing-and-options.md) | Market Research Routing, ETF Option Capture, and Benchmark Alignment | Accepted |
| [ADR-0014](0014-portfolio-math-js-parity.md) | Python Portfolio Math Parity with JavaScript Reference Semantics | Accepted |
| [ADR-0015](0015-security-master-indices-and-msci-sectors.md) | Security Master Enrichment, Market Index Registries, and MSCI Sector Series | Accepted |
| [ADR-0016](0016-source-freshness-and-coverage-clocks.md) | Data Source Freshness and Coverage Clocks | Accepted |
| [ADR-0017](0017-sqlite-storage-snapshots-and-worker.md) | SQLite Storage, Snapshot Publication, and Worker Lifecycle | Accepted |
| [ADR-0018](0018-trading212-broker-sync-and-reconciliation.md) | Trading 212 broker sync, pacing, and reconciliation | Accepted |
| [ADR-0019](0019-valuation-basis-models-and-evidence.md) | Valuation basis, DCF and residual-income models, reverse solver, and evidence integrity | Accepted |
| [ADR-0020](0020-api-lifespan-scheduling-and-jobs.md) | API caches, scheduler lifespan, job admission, and taxonomy isolation | Accepted (draft) |
| [ADR-0021](0021-assistant-consent-routing-and-runtime.md) | Assistant consent, two-tier routing, streaming runtime, and persistence | Accepted (draft) |
| [ADR-0022](0022-assistant-readings-restatement-and-events.md) | Assistant readings, Chinese restatement, events, and Returns parity | Accepted (draft) |
| [ADR-0023](0023-exchange-calendars-and-sector-sessions.md) | Exchange calendar provenance and sector session scheduling | Accepted (draft) |
| [ADR-0024](0024-global-indices-sectors-and-depth.md) | Global indices, MSCI benchmarks, sector boards, and market depth | Accepted (draft) |
| [ADR-0025](0025-immutable-snapshot-read-compatibility.md) | Read immutable historical snapshots without rewriting source evidence | Accepted (draft) |
| [ADR-0026](0026-live-alert-merge-and-gating.md) | Concurrent live-alert quote merging and fail-closed session gating | Accepted (draft) |
| [ADR-0027](0027-oauth-credentials-and-redaction.md) | OS credential security, OAuth two-slot publication, and redaction | Accepted (draft) |
| [ADR-0028](0028-portfolio-projections-nav-and-review.md) | Portfolio projections, NAV returns, history cache, and decision review contracts | Accepted (draft) |
| [ADR-0029](0029-research-lens-boundaries-and-caching.md) | Research lens boundaries, caching, ETF routing, and journal durability | Accepted (draft) |
| [ADR-0030](0030-security-search-and-openfigi-matching.md) | Security search matching, OpenFIGI verification, and taxonomy state | Accepted (draft) |
| [ADR-0031](0031-valuation-evidence-preview-and-drafts.md) | Valuation evidence isolation, preview pinning, and draft generation | Accepted (draft) |
| [ADR-0032](0032-broker-preview-and-repo-tooling.md) | Broker preview staging, map geometry framing, and repository tooling conventions | Accepted |
| [ADR-0033](0033-local-runtime-and-upgrade-invariants.md) | Local runtime process groups, standalone HTTP Host/CONNECT guard, and upgrade rollback/journal invariants | Accepted |
| [ADR-0034](0034-macos-host-deployment-and-release-manager.md) | macOS host deployment, Tailscale discovery, release-manager safety, and read-only smoke checks | Accepted |
| [ADR-0035](0035-market-data-review-and-valuation-rules.md) | Market-data provenance, decision-review FX finality, and trailing P/E screening | Accepted |
| [ADR-0036](0036-maxai-bench-evaluation-contracts.md) | MaxAI-Bench evaluation, integrity, budget, and verification contracts | Accepted |
| [ADR-0037](0037-nav-balances-and-attribution-history.md) | Trading 212 cash composition, legacy NAV repair provenance, and day-attribution openings | Accepted |
| [ADR-0038](0038-runtime-integrity-and-llm-transport-parity.md) | Build-info precedence, WAL publication crash recovery, and LLM transport parity | Accepted |
| [ADR-0039](0039-assistant-eval-calibration-and-budget.md) | Offline MaxAI-Bench Evaluation Calibration Provenance and CJK Wire Budgeting | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0040](0040-company-summary-chinese-restatement.md) | Fail-Closed Chinese Company-Summary Restatement Verification | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0041](0041-immutable-legacy-snapshot-read-compatibility.md) | Immutable Legacy Snapshot Read Compatibility and Cache Forensics | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0042](0042-log-redaction-caller-and-dependency-contracts.md) | Log Redaction Caller Contract and Third-Party Dependency Formats | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0043](0043-macos-release-rollback-and-log-rotation.md) | Local Upgrade Hashing, macOS Rollback Boundaries, and Launchd Log Rotation | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0044](0044-market-data-provider-quirks-and-venue-identity.md) | Market-Data Provider Quirks, Venue Precedence, and Session Rules | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0045](0045-openfigi-security-search-matching.md) | OpenFIGI Script and Width-Truncation Matching Rules | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0046](0046-pydantic-ai-wire-compatibility.md) | Pydantic AI 2.77.0 Provider Wire Compatibility Choices | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0047](0047-runtime-freshness-alerts-and-live-overlays.md) | Runtime Freshness, Live Alerts, Overlay Verification, and Worker Readiness | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0048](0048-trading212-csv-and-balance-conventions.md) | Trading 212 CSV, Balance, and FX Replay Conventions | Proposed |
| [ADR-0049](0049-valuation-model-contracts-and-decision-days.md) | Valuation Model Baseline Provenance, Data Versions, Decision Days, and Read-Only Evidence Checks | Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer) |
| [ADR-0050](0050-assistant-citation-routing.md) | MaxAI Citation Identity, Origin Validation, and Routing | Accepted |
| [ADR-0051](0051-assistant-consent-lifecycle.md) | MaxAI Consent Revision Pinning and Draft Suspension | Accepted |
| [ADR-0052](0052-assistant-reading-cache-and-markers.md) | MaxAI Reading Caches and Post-Layout Chart Markers | Accepted |
| [ADR-0053](0053-assistant-turn-context-and-session-ids.md) | MaxAI Turn Context, Tap Guards, and Non-TLS Conversation IDs | Accepted |
| [ADR-0054](0054-assistant-verified-grounding.md) | MaxAI Closed-Vocabulary Grounding and Tool-Argument Redaction | Accepted |
| [ADR-0055](0055-chart-export-and-readout-sanitization.md) | Chart CSV Export Hardening and Readout Sanitization | Accepted |
| [ADR-0056](0056-chart-readout-and-value-axes.md) | Minimal Chart Reading Contract and Numeric Value Axes | Accepted |
| [ADR-0057](0057-client-document-title.md) | Client-Owned Localized Document Titles | Accepted |
| [ADR-0058](0058-command-search-boundaries.md) | Command Palette Search Scope and Width Folding | Accepted |
| [ADR-0059](0059-desktop-url-presentation-boundary.md) | URL-Explicit Desktop Presentation with Zero Native IPC | Retired — Desktop presentation removed from `main`; `/desktop/*` and `/api/desktop` return 404. |
| [ADR-0060](0060-exposure-taxonomy-overrides.md) | Exposure Region and GICS Sector Taxonomy Overrides | Accepted |
| [ADR-0061](0061-flip-selection-indicators.md) | Viewport-Space FLIP Selection Indicators | Accepted |
| [ADR-0062](0062-global-map-cartogram-and-touch-targets.md) | Global Market Cartogram and SVG Map Touch Targets | Accepted |
| [ADR-0063](0063-holdings-reconciliation-and-denominator.md) | Holdings Reconciliation and Unnormalized Look-Through Denominator | Accepted |
| [ADR-0064](0064-job-outcomes-recovery-framing.md) | Job History Collapsing and Recovery Framing | Accepted |
| [ADR-0065](0065-local-research-index-storage.md) | Browser-Local Storage for Research Index Lists | Accepted |
| [ADR-0066](0066-lookthrough-incremental-rendering.md) | Look-Through Frame-Budgeted Rendering and Retired-Tree Teardown | Accepted |
| [ADR-0067](0067-market-index-series-alignment.md) | Cross-Market Benchmark Index Alignment and Holiday Gaps | Accepted |
| [ADR-0068](0068-overview-attention-precedence.md) | Overview Attention Strip Precedence and Outage Deduplication | Accepted |
| [ADR-0069](0069-overview-ledger-and-donut.md) | Overview Holdings Ledger Grouping, Tinting, and Donut Geometry | Accepted |
| [ADR-0070](0070-overview-return-attribution.md) | Overview Return Attribution Reconciliation and Thresholds | Accepted |
| [ADR-0071](0071-overview-snapshot-and-layout-cache.md) | Overview Atomic Snapshot Publication and Bounded Layout Cache | Accepted |
| [ADR-0072](0072-performance-money-equation-and-provenance.md) | Performance Money Equation and Reconstructed-History Provenance | Accepted |
| [ADR-0073](0073-plot-gestures-docking-and-a11y.md) | Interactive Plot Touch Gestures, Strip Docking, and Accessibility | Accepted |
| [ADR-0074](0074-research-analyst-targets-and-splits.md) | Research Analyst Target Split Rebasing and Earnings Cutoffs | Accepted |
| [ADR-0075](0075-research-financial-units-and-math.md) | Research Quote Units, Exact Statement Keys, and TTM Math | Accepted |
| [ADR-0076](0076-research-lens-loading-and-routing.md) | Research Lens Loading, Upstream Search Gating, and Route Identity | Accepted |
| [ADR-0077](0077-research-notebook-draft-storage.md) | Research Notebook Save Invalidation and Session Draft Storage | Accepted |
| [ADR-0078](0078-research-ohlc-candles-and-panes.md) | Research OHLC Candle Gaps, Defaults, and 404 Clearing | Accepted |
| [ADR-0079](0079-research-options-chain-rules.md) | Research Options Chain Pre-Market Masking and Encoding | Accepted |
| [ADR-0080](0080-research-pe-history-backend-parity.md) | Research P/E History Parity with Backend | Accepted |
| [ADR-0081](0081-research-price-basis-and-clock.md) | Research Authoritative Price Basis and Exchange Session Clock | Accepted |
| [ADR-0082](0082-research-profile-citation-hashing.md) | Company Profile Sentence Splitting and FNV-1a Citation Parity | Accepted |
| [ADR-0083](0083-research-seasonality-and-prefetch.md) | Research Seasonality Carry-Forward and Idle Cache Pinning | Accepted |
| [ADR-0084](0084-review-counterfactual-evaluation.md) | Review Counterfactual Evaluation and Pending Outcome States | Accepted |
| [ADR-0085](0085-review-decision-identity-and-routing.md) | Review Decision Identity, Citation URLs, and Horizon Pinning | Accepted |
| [ADR-0086](0086-review-timeline-interaction.md) | Review Decision Timeline Interaction and Overflow Focus | Accepted |
| [ADR-0087](0087-sectors-board-resilience.md) | Sectors Board Switch Resilience and Session Clock Caveats | Accepted |
| [ADR-0088](0088-security-peek-quote-parity.md) | Security Peek Intraday Baseline and Quote Attribution | Accepted |
| [ADR-0089](0089-settings-credential-isolation.md) | Settings Credential Isolation and Validation Redaction | Accepted |
| [ADR-0090](0090-settings-optimistic-concurrency.md) | Settings Optimistic Concurrency and Reload Retention | Accepted |
| [ADR-0091](0091-shell-shortcuts-and-layers.md) | Workspace Keyboard Shortcuts, LIFO Escape Layers, and Focus | Accepted |
| [ADR-0092](0092-synchronous-print-sizing.md) | Synchronous Pre-Print Chart Mounting and Sizing | Accepted |
| [ADR-0093](0093-timeline-dst-and-fractional-zone-ticks.md) | Presentation-Only DST and Fractional-Offset Timeline Ticks | Accepted |
| [ADR-0094](0094-treemap-layout-and-heat-contrast.md) | Normalised Treemap Partitioning and WCAG AA Heat Contrast | Accepted |
| [ADR-0095](0095-valuation-evidence-and-precision.md) | Valuation Evidence Notice Settlement and Restatement Precision | Accepted |
| [ADR-0096](0096-valuation-matrix-and-layout-stability.md) | Valuation Sensitivity Matrix Scroll and Zero-Shift Reservations | Accepted |
| [ADR-0097](0097-valuation-workbench-cache-and-locks.md) | Valuation Workbench Spot-Decoupled Caching and MaxAI Locks | Accepted |
| [ADR-0098](0098-webkit-16-4-compatibility-floor.md) | Safari and iOS Safari 16.4 WebKit Compatibility Floor | Accepted |
| [ADR-0099](0099-workspace-calendar-and-timezone-fallbacks.md) | Calendar Dates, Time-Zone Fallback Scopes, and DST Rollover | Accepted |
| [ADR-0100](0100-workspace-numeric-formatting.md) | Workspace Numeric Grouping, Typographic Minus, and Compact Units | Accepted |
| [ADR-0101](0101-company-logo-proxy-resolution-and-safety.md) | Company logo proxy resolution order and security boundaries | Accepted |
| [ADR-0102](0102-echarts-canvas-theming-and-lifecycle.md) | ECharts canvas theming, security, lifecycle, and accessibility | Accepted |
| [ADR-0103](0103-frontend-build-and-architecture-guardrails.md) | Frontend build chunking, architecture, and bundle guardrails | Accepted |
| [ADR-0104](0104-portfolio-history-selection-bucketing-and-math.md) | Portfolio history selection, display bucketing, and math parity | Accepted |
| [ADR-0105](0105-ui-primitives-accessibility-and-safari-16-4.md) | UI primitives, accessibility behaviour, and Safari 16.4 fallbacks | Accepted |
| [ADR-0106](0106-web-caching-prewarm-publications-and-health.md) | Web caching, prewarming, publication polling, health, and build identity | Accepted |
| [ADR-0107](0107-web-e2e-harness-and-webkit-conventions.md) | Web performance benchmarks, Playwright harness, and WebKit test conventions | Accepted |
| [ADR-0108](0108-web-formatting-and-domain-presentation.md) | Web timestamp formatting, localisation, and domain presentation rules | Accepted |
| [ADR-0109](0109-web-proxy-compression-streaming-and-route-contracts.md) | Web proxy compression, streaming, and route handler contracts | Accepted |
| [ADR-0110](0110-web-security-headers-and-host-policy.md) | Web security headers, CSRF checks, and Tailnet Host allowlist | Accepted |
| [ADR-0111](0111-web-shell-hydration-and-persisted-state.md) | Web shell hydration, pre-paint layout storage, and persisted client keys | Accepted |
| [ADR-0112](0112-assistant-motion-and-progress.md) | MaxAI Progress Motion, Base UI AI Elements, and Screen-Reader Pacing | Accepted |
| [ADR-0115](0115-hub-diagnostics-and-admin-api.md) | Hub diagnostics database, issue catalog, event identity, stale price counts and admin credentials | Accepted |
| [ADR-0116](0116-maxai-tool-menus-bindings-caching-and-errors.md) | MaxAI page-scoped tool menus, parameter bindings, read-cost caching, and error taxonomy | Superseded by ADR-0130 |
| [ADR-0118](0118-macos-release-directory-cleanup.md) | Bounded macOS release directory cleanup and single-target recovery | Accepted |
| [ADR-0119](0119-maxai-interface-switch.md) | MaxAI interface switch, hidden by default | Accepted |
| [ADR-0120](0120-artifact-digest-verification-per-file-stamp.md) | Verify JSON artifact digests once per file stamp per store | Accepted |
| [ADR-0121](0121-assistant-research-slices.md) | Publish source-bound assistant research slices for held and watchlist securities | Accepted |
| [ADR-0122](0122-maxai-token-triggered-context-compaction.md) | Token-triggered outbound context compaction for MaxAI | Accepted |
| [ADR-0123](0123-maxai-calendar-and-listing-reads.md) | MaxAI calendar and listing reads | Accepted |
| [ADR-0124](0124-maxai-suite-b-agent-judging.md) | Offline agent judging for MaxAI-Bench Suite B | Accepted |
| [ADR-0125](0125-suite-a-subscription-budget.md) | Suite A subscription budgets and read-only Codex credentials | Accepted |
| [ADR-0126](0126-maxai-fact-evidence-kinds.md) | MaxAI fact registration by evidence kind | Accepted |
| [ADR-0127](0127-maxai-intent-tool-profile.md) | MaxAI intent tool profile | Superseded by ADR-0130 |
| [ADR-0128](0128-maxai-deferred-manuals-and-fixed-prefix.md) | MaxAI deferred manuals and fixed request prefix | Accepted |
| [ADR-0129](0129-suite-a-intent-scoring.md) | Score Suite A by dispatched intent operation | Superseded by ADR-0130 |
| [ADR-0130](0130-maxai-intent-tool-surface.md) | Use one intent tool surface for MaxAI | Accepted |
| [ADR-0131](0131-maxai-sdk-thread-dispatch.md) | Dispatch synchronous MaxAI tools through Pydantic AI | Accepted |
| [ADR-0132](0132-maxai-macro-calendar-scope.md) | Default scope for macro-only MaxAI calendars | Accepted |
| [ADR-0133](0133-python-device-login.md) | Use Pydantic AI for ChatGPT device login | Accepted |
| [ADR-0134](0134-directive-rationale.md) | Preserve behavior behind lint directives | Accepted |
| [ADR-0135](0135-durable-publication.md) | Commit before making a replacement visible | Accepted |
| [ADR-0136](0136-cfd-cash-occurrences.md) | Reconcile cash occurrences across CFD exports | Superseded by ADR-0144 |
| [ADR-0137](0137-cash-only-first-sync.md) | Publish funded GBP accounts before their first purchase | Accepted |
| [ADR-0138](0138-migration-window.md) | Migration checksums and rollback window | Accepted |
| [ADR-0139](0139-partial-account-publication.md) | Partial account publication | Not recorded |
| [ADR-0140](0140-device-sessions.md) | Shared browser and iOS device sessions | Accepted |
| [ADR-0141](0141-historical-holding-attribution.md) | Total holding contributions beyond five days from the full ledger replay | Accepted |
| [ADR-0143](0143-request-body-limits.md) | Limit write bodies before parsing | Accepted |
| [ADR-0144](0144-transaction-identity.md) | Reconcile broker events across overlapping exports | Accepted |
| [ADR-0145](0145-model-spending-limits.md) | Reserve model spending before dispatch | Accepted |
| [ADR-0146](0146-decouple-operational-status-from-product-ui.md) | Keep operational status out of product UI | Accepted |
| [ADR-0147](0147-connected-ai.md) | Bind Connected AI to one confirmed workspace | Accepted |
| [ADR-0148](0148-point-in-time-fx.md) | Use completed exchange rates in daily NAV replay | Accepted |
| [ADR-0149](0149-unsourced-positions.md) | Suspend returns on unsourced negative positions | Accepted |
| [ADR-0150](0150-monitoring-sessions-and-publication.md) | Use regular OTC sessions and bounded publication grace | Accepted |
| [ADR-0151](0151-performance.md) | Export aggregate latency and settled model usage | Accepted |
| [ADR-0152](0152-rollback-hold-and-smoke.md) | Hold deliberate rollbacks and gate cutover on protected-main smoke | Accepted |
| [ADR-0153](0153-alert-quote-poll-grace.md) | Allow time to publish alert quotes | Accepted |
| [ADR-0154](0154-ci-required.md) | Require one PR check and preserve release timing | Accepted |
| [ADR-0156](0156-offline-broker-preview.md) | Serve seeded broker previews offline | Accepted |
| [ADR-0159](0159-settings-changes.md) | Record sensitive Settings changes without values | Accepted |
| [ADR-0169](0169-maxai-tracing.md) | Keep MaxAI chat traces on the Hub | Accepted |
| [ADR-0171](0171-maxai-preset-turns.md) | Generate daily briefs, company summaries and valuation drafts as MaxAI turns | Accepted |
| [ADR-0172](0172-ci-preview.md) | Generate isolated offline data for browser tests | Accepted |
