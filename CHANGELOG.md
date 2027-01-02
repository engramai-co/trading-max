# Changelog

All notable public Trading Max releases are recorded here.

## [Unreleased]

## [1.107.16] - 2027-01-03

### Fixed

- Recognize the web server running from its own standalone build directory during a local macOS upgrade or uninstall. Check existing service registrations before reinstalling so another checkout keeps its services.
- Wait for a healthy worker and a responding page on the configured local port before opening Settings. A running installation can still be waiting for its first account snapshot.

## [1.107.15] - 2027-01-02

### Fixed

- Preserve existing journal temporary files when a local upgrade or restore reuses a process ID.

## [1.107.14] - 2027-01-02

### Fixed

- Use the listing and quote unit from the same price response for research charts. Skip unverified units and keep dividend amounts in their stated units when available.
- Keep MaxAI controls within the phone viewport at large text sizes. Availability is unchanged.

## [1.107.13] - 2027-01-02

This replaces the withdrawn 2.0.0 release. It contains the same API change.

### Removed

- **Breaking API change.** Removed `HistorySnapshot.unavailableDays` and `FXSplit.unavailable_days`. Regenerate clients and use `rangeAttribution.accounts` and the holding attribution quality fields. Retained snapshots remain readable. See the [migration guide](docs/api/README.md#holding-attribution-migration).

## [1.107.12] - 2027-01-01

### Fixed

- Refresh research one hour after London or New York closes early, using the existing broker snapshot. Keep regular research times and daily reconciliation. Each market has its own extra slot, which expires at the next regular run or four hours after the close.

## [1.107.11] - 2026-12-31

### Fixed

- Show a note in printed research when monthly seasonality data for the displayed summary has not arrived. Keep prior revisions out of the PDF.

## [1.107.10] - 2026-12-31

### Fixed

- Keep phone holdings, review amounts and settings actions within the screen at enlarged text sizes. The signed amount can wrap without losing its first character.

## [1.107.9] - 2026-12-31

### Fixed

- Keep MaxAI at the latest message after an explicit jump, even when the previous reading position was about to be restored. The assistant remains hidden by default.

## [1.107.8] - 2026-12-31

### Fixed

- Use the selected account's published valuation dates for MaxAI benchmark comparisons and period returns. Include all selected benchmarks in the conversation and brief labels.

## [1.107.7] - 2026-12-31

### Fixed

- Allow fund actions and active filter counts to expand on phones when text is enlarged. Fund links wrap within the holdings drawer and the filter badge stays tall enough for the count.

## [1.107.6] - 2026-12-31

### Fixed

- Keep the period drawdown heading above the chart when text is enlarged to 200%. The default text size and chart positions stay the same.

## [1.107.5] - 2026-12-31

### Fixed

- Preserve the selected account, date range and historical snapshot when loading the dashboard on Safari and iOS Safari 16.4 through 16.6.

## [1.107.4] - 2026-12-31

### Changed

- Load ETF benchmark definitions without importing reference data providers. The same index definitions and listing records remain available to existing callers.
- Separate API request handling and shared web utilities from workspace setup. Request limits, keyboard input handling and saved data formats stay the same.

## [1.107.3] - 2026-12-31

### Fixed

- Keep the selected returns cell in view when restoring the previous chart range, including when the chart is still scrolling.

## [1.107.2] - 2026-12-31

### Fixed

- Wait for a complete lock status when upgrading or restoring a local installation. Reading an empty status file could leave the installer waiting for its own lock process to exit.

## [1.107.1] - 2026-12-31

### Fixed

- Keep the connection buttons in Settings readable on narrow screens with enlarged text. The workspace search shortcut now respects other modifier keys and already handled keystrokes.

## [1.107.0] - 2026-12-31

### Added

- Add a read-only iPhone client for the private Hub. It reads portfolio summaries from one snapshot at a time and uses the existing HTTPS web origin for enrollment and reads. Other connection modes and browser authentication are unchanged.
- Explore a sample portfolio on iPhone without connecting to a Hub or saving a session.
- Support separate source archives for the iPhone client and the operations dashboard. The manual package check builds without signing or distributing the app.

## [1.106.1] - 2026-12-31

### Fixed

- Let the local restore process finish recording its worker before it checks the restored files. A retry after an interrupted directory swap could reject an in-progress journal write as an unexpected file. Existing files still receive the same integrity checks.

## [1.106.0] - 2026-12-31

### Added

- Report the age of the most recent verified backup capture to the private operations dashboard. Missing or out-of-date observations show an unknown age. The default installation still has no scheduled backup provider.
- Include an isolated, manual rehearsal that restores synthetic account history under a separate user identity. No live account data is used.

## [1.105.0] - 2026-12-31

### Added

- Compare the offline Invest and ISA journal against two consecutive monthly statements or at least fourteen consecutive days of observations. The comparison requires aligned cutoffs and independent prices, reports mismatches separately for each account, and leaves the live portfolio reader unchanged.

## [1.104.0] - 2026-12-31

### Fixed

- Restore completed replies after a lost connection without repeating the model call when a client retries with the same request ID. Unsent messages stay available for retry. Explicit edits, regeneration and genuine interruptions keep their existing behavior.
- Keep open benchmark replay independent of held-out data. Reject matching tuning and validation questions, and include scoring disagreements in the review queue.

### Changed

- Added an optional chat request ID, a completed-request response and a lookup index for saved turns. Existing clients and saved conversations remain compatible. This update does not enable MaxAI.

## [1.103.5] - 2026-12-31

### Fixed

- Keep in-app navigation available on missing pages and keep the mobile account chart in place as balances load.
- Restore focus after closing a source preview only if the reader has not already focused another control.
- Recheck a denied device session and remove its cached views and drafts on confirmed revocation. Transient errors preserve the browser's saved work.
- Defer chart and note editing code outside their views and measure initial CSS under both supported build manifest layouts.

## [1.103.4] - 2026-12-31

### Fixed

- Clear space reserved for the overview brief when the workspace confirms MaxAI is hidden, including after a missed notification from another tab.
- Upgrades and rollback now ignore overlong path candidates in unrelated process arguments without overlooking real services installed in folders with spaces.
- Require a fresh exchange identifier before using today's closing price in decision reviews. A response that only echoes the symbol now keeps the last verified close until the provider confirms the venue.
- Clarified the limits of incremental cash history reads and calendar coverage. Added regression tests for the complete broker pagination path, event revisions, London daylight saving changes and retained attribution snapshots.

## [1.103.3] - 2026-12-31

### Fixed

- Updated the web toolchain to resolve dependency audit findings in YAML parsing, version matching and glob matching. The Next.js version and the imported shadcn stylesheet are unchanged.
- The portfolio architecture check now recognises type assertions around dynamic imports and indirect calls through transport APIs.

## [1.103.2] - 2026-12-30

### Fixed

- A matched stock split or reverse split can carry equal amounts on both sides without moving cash. Daily and intraday performance now stay available for those splits. Unmatched amounts still require reconciliation.

## [1.103.1] - 2026-12-29

### Fixed

- When accounts first refresh successfully in separate runs, the combined balance stays unavailable until a complete observation. Individual account values remain visible.
- The research workspace keeps accepted watchlist requests through failed refreshes. Classification remains pending if a model budget is exhausted. A retry preserves conflicting model assignments and blank account labels can be restored.
- Price alerts check the listing and trading date before using same-day data. Option views refresh expiry lists and omit unquoted Greeks. Missing quotes no longer contaminate other listings or ADR comparisons.
- Pinned dashboards recheck retained snapshots. English and Chinese research agree on small restatements. Web build checks cover the initial payload of each main route.

## [1.103.0] - 2026-12-29

### Added

- MaxAI tracks consent per provider connection. Removing a provider expires that connection’s consent and pending approvals, including after a rollback. The Hub can inspect failed turns and stage timings without recording conversation text.

### Fixed

- MaxAI keeps the selected benchmark period and account attribution when checking comparisons. Chat preflight validates provider tool schemas. Completed scheduled readings and their quota records commit together.
- Stopping a reply preserves an unsent draft even if the reply finishes first. Company descriptions split consistently, chart labels use a mathematical minus sign and selected years keep their colours.

## [1.102.0] - 2026-12-29

### Added

- The Hub and web client can opt in to independent browser sessions. The default remains unchanged. Revoking a registered device invalidates subsequent authenticated reads. A signed-in browser checks again on resume and clears its cached data after revocation.
- iPhone clients can validate a retained overview and its positions with the same snapshot identifier and ETag. Generated Swift response types are included for client development.
- An offline shadow journal can replay Invest and ISA statement entries without changing live account data.

### Fixed

- Interrupted restores now resume a verified state swap. Upgrades check the published snapshot, saved dependencies and a compressed web overview before accepting a candidate. macOS reports automatic rollback to deployment tooling so a failed release can remain on hold.
- Critical database writes request full durability. Local setup reports a failed first refresh, and browser stream cancellation works on older WebKit.
- Benchmark comparisons preserve the correct closing price and historical observations sort by timestamp across offset formats.

## [1.101.0] - 2026-12-29

### Added

- A new dashboard lens at `/v2/dashboard/lens/{view}` lets the web app show current holdings without portfolio percentages when the accounts report at different times. The original endpoints keep numeric percentages by using a verified, matching portfolio snapshot when available. If no matching snapshot exists they return a service-unavailable response.

### Fixed

- Trading 212 balances now stay bound to their verified accounts and environments. If a refresh fails for one account, updated accounts can advance while the combined balance stays at the latest complete observation. Holdings keep their listing identity, and setup only accepts balances verified during the current setup.
- Daily returns now account for offsetting cash movements at different times, match each transfer once, and keep currency conversions separate from external flows. The first refresh rebuilds account history (nav-v12). Missing quotes around stock splits no longer inflate the value of a position. Missing exchange rates and late cash records can be retried.
- Account, contribution and risk views use aligned dates and account scopes. Leaving a historical citation no longer leaves the cited figures on screen when current performance is unavailable.
- Moving from an exposure detail to chat keeps keyboard focus in the composer. The holdings control now switches foreground colour with its background.
- Ambiguous CFD amounts are rejected. For an affected older CSV, re-upload a copy with corrected number separators, the same rows and columns, and no other edits. The original is kept. Failed broker exports can be requested again.

## [1.100.11] - 2026-12-29

### Fixed

- The world market map, Indian sector refreshes and price alerts now recognise published 2027 equity sessions in Shanghai, Mumbai and on the National Stock Exchange of India. The Diwali special session remains unconfirmed until the exchanges publish its hours.
- Upgrade backups now wait for the supervisor to finish recording its process before scanning files. This keeps temporary journal files out of recovery checks.
- The review heading and account selector fit together on a 390-pixel phone screen. Opening a hidden assistant panel with a keyboard preserves input focus.

## [1.100.10] - 2026-12-25

### Changed

- Ranges longer than 5D now total each security's profit from the full trade ledger. Overnight moves, trades within a day, closed positions and dividends all count, and interest sits under Other, so the named holdings are the ones that moved the account and almost nothing is left unattributed. Estimate and Unattributed labels no longer use the warning colour. Pie cash that the broker counts inside investments is recognised when a withdrawal is dated (FIX-43). Histories rebuild once after the upgrade (nav-v11, ADR-0141); until then long ranges show no breakdown.

## [1.100.9] - 2026-12-25

### Changed

- While a Trading 212 withdrawal waits for its ledger row, returns keep running. When stored broker snapshots show the whole shortfall leaving in one step within ten days, it is booked as an outflow at that moment, and the ledger row later replaces it at the same time. A late fee would be booked the same way until its row arrives. Snapshots whose cash and investments do not add up are no longer evidence, overlapping withdrawals are dated one at a time in either order, and a withdrawal the API reports before the export is dated the same way. Histories rebuild once (nav-v10, ADR-0007).

## [1.100.8] - 2026-12-24

### Changed

- A withdrawal now counts from the moment Trading 212 deducts the cash instead of when its ledger row appears days later, so it no longer shows as a loss on one day and an equal gain on another. Daily returns, the ten-minute history and period profit use the same time, taken from stored broker snapshots that match to the penny. Without that evidence the ledger time is kept. Existing histories rebuild once after the upgrade (nav-v9, ADR-0007). Balances and totals are unchanged.

### Security

- pypdf is upgraded from 6.21.4 to 7.4.2, which fixes CVE-2026-150312: a crafted PDF could use a large amount of memory while its text was read (SEC-14).

## [1.100.7] - 2026-12-20

### Changed

- Breaking API change approved by the owner (decision Q67, labelled api-break-approved): 27 write request bodies now reject unknown fields with HTTP 422 and the chat and CFD POST bodies are described as required; the web client sends only declared fields. Boolean settings accept only explicit true or false values and refuse to start otherwise. The remaining POST operations gain request schemas. Fund sizes are stored as finite decimals with unchanged stored bytes. Migrations split statements with SQLite's own statement check; checksums are unchanged. Settings audit rows record the device session ID when one is present. The conversation list pages with a cursor and skips damaged entries; MaxAI stays hidden.

## [1.100.6] - 2026-12-20

### Changed

- The daily brief, the Chinese company summary and the valuation draft now come from the same MaxAI chat agent with a fixed question each, sentence-level fact-slot checks and block rendering; numbers that fail the check are never cached. The separate selection, restatement and valuation pipelines are removed. A failed background run releases its quota and each target is tried at most three times per day; quota, rate-limit and circuit errors retry on the next round without logging every round. Read endpoints and the MaxAI visibility switch are unchanged; background generation still runs only when MaxAI is visible (ADR-0171).

## [1.100.5] - 2026-12-20

### Changed

- Tests, workflows and a development dependency group only; no product change. The nightly sweep now reaches all 139 contract operations with in-process fakes for brokers, market data, OAuth and models, with no 5xx and no outbound connection. New money and reconciliation tests raise branch coverage of the 11 core modules from 81.11% to 92.84%, with expected values recomputed independently. A weekly scheduled workflow runs mutmut on those modules, enforcing an 80% score on the modules whose survivors have been triaged and reporting the rest. mutmut lives in a separate mutation dependency group that default installs skip.

## [1.100.4] - 2026-12-20

### Changed

- Each MaxAI chat turn produces OpenTelemetry spans through Pydantic AI instrumentation with message content, binary data and tool arguments switched off. An allowlist writes only the model, reasoning effort, stage, tool name, duration, error code and one trace ID per turn to JSONL files under the Hub logs directory, kept for seven days and capped at 160 MiB. Writing happens in the background and never delays an answer; nothing leaves the Hub and no port is opened. MaxAI stays hidden. Adds opentelemetry-sdk (ADR-0169).

## [1.100.3] - 2026-12-20

### Changed

- CI and release jobs install web dependencies without install scripts. doctor warns when the SQLite linked into Python is older than 3.51.3 without a verified backport; readiness is unchanged. Worker heartbeats, queue times and progress more than five seconds in the future are no longer treated as fresh. Chart axes show compact units in the interface language. An unused toast component is removed and the legacy pack writer moves into the tests; reading existing packs is unchanged. The assistant agent declares its dependency type.

## [1.100.2] - 2026-12-20

### Changed

- Adds a nightly sweep that sends one minimal request to 128 of 139 API operations on synthetic data with outbound network blocked and fails on unexpected 5xx, plus an independent expected-value test for attributing snapshots to the London date on the autumn clock change. Tests and workflows only; no product changes (TEST-3).

## [1.100.1] - 2026-12-20

### Changed

- The API starts from the create_app factory (python -m trading_max_api is unchanged; external launchers of trading_max_api.app:app must use trading_max_api.app:create_app --factory). Per Q63, setup, hosted configuration and launchers write only TRADING_MAX_STATE_ROOT and the API, worker and web no longer read TRADING_MAX_DATA_ROOT; deploys and local upgrades rewrite existing env files before services start, and after rolling back to 1.99.x run that version's trading-max setup to silence a doctor warning. Per Q64, the 25 direct MaxAI evaluation scenarios run in MaxAI-Bench and the old evaluator and CLI mode are removed. Web follow-ups: /account-analysis redirects permanently, retired /desktop routes return 404, overlays share one size cap, research, review, chart, map, input and draft handling are tightened, and connection test tokens stay out of the query cache. Values are unchanged (CMT-2).

## [1.100.0] - 2026-12-20

### Changed

- Breaking API change approved by the owner (decision Q56, labelled api-break-approved): the web client uses the current fields, and the chat ?page=&tz= query, the assistant status model fallback, the nightly and intraday automation fields, the analysis pages parameter (now rejected) and the legacy assistant model selector are removed; research model saves require family and formulaVersion. Per Q57, compatibility paths with no remaining production data are removed (personal tailnet two-account fallback, environment-variable credentials for source installs, London bare-ticker mapping, implicit V1 valuation saves). CMT-2 c: hosted deploys stop cleaning the retired backup service, recovery refuses preflight-backup records and records listing the backup service, the macOS web launcher requires the backend token from configure-host and uses the bundled Node runtime, an unused evaluation alias and the preview version guess are removed and the FX clock is injectable. AUD-3: the snapshot root is synced after the receipt rename, doctor skips budget checks for stale censuses, credential timeouts and locks are retryable and return HTTP 503 from refresh, and the local web launcher passes only needed variables. MON-11: the operations dashboard and weekly email show how many held prices are more than seven days old, without tickers. Stored data and amounts are unchanged.

## [1.99.10] - 2026-12-20

### Changed

- Credential reads now have a 2 second deadline per slot. A locked store or a timeout returns a distinct error (HTTP 503 in local workspace status) instead of hanging a refresh or showing the account as disconnected; missing entries still count as not connected. If timeouts persist, check the host screen for a Keychain prompt (AUD-3).

## [1.99.9] - 2026-12-20

### Changed

- The Hub records a value-free event with only a fixed code and time when broker or model credentials, model routing, ChatGPT sign-in or device sessions change. The operations dashboard lists recent changes and the weekly email counts them. Rolling back more than one version requires stopping the Hub and clearing settings event rows first (ADR-0159, SEC-10).

## [1.99.8] - 2026-12-20

### Changed

- SEC-10, first of two releases: the Hub and the operations dashboard can read value-free settings change events, but this version records none, so a later rollback stays readable. MON-11: NAV still carries the last close for a held security with missing prices and now marks performance data partial when that close is more than seven days old; NAV values are unchanged.

## [1.99.7] - 2026-12-19

### Changed

- AUD-3: offline commands repair a damaged latest snapshot pointer from queue receipts and rebuild the object pack index, both refused while services run, and services share a lock on the state root without creating a lock file; the preview only accepts loopback hosts, the CLI creates temporary files with mode 0600 and doctor marks storage reports older than 7 days as stale. TEST-3: independent money tests for missing closes, clock changes, deposit-only accounts and Invest to ISA transfers, and ADR-0048 lists the two supported pie cash layouts. CMT-2: snapshot diagnostics tell a missing pointer from an invalid one, partial refreshes keep ticker classifications, the index cache records its format version, valuation notice errors stay per security and the watchlist reuses its security catalogue. Amounts, valuations and classifications are unchanged.

## [1.99.6] - 2026-12-19

### Changed

- Accounts whose first day already has trades now publish that day's NAV when its prices and FX are verified, and returns start the next day; missing or stale prices or FX still block publication with a reason. Existing multi-day histories are unchanged (AUD-3).

## [1.99.5] - 2026-12-19

### Changed

- The macOS web launcher now passes only the variables the web server reads instead of the whole secrets env file, and the Hub no longer reads OPENAI_API_KEY, OPENCODE_API_KEY or DEEPSEEK_API_KEY from the environment. Installs that configured provider keys only through environment variables must connect them in Settings after upgrading (SEC-9).

## [1.99.4] - 2026-12-19

### Changed

- The synthetic broker preview now refuses every non-loopback connection and the preview web server skips external company logos, so end-to-end results no longer depend on the network. Production behaviour is unchanged (TEST-F6).

## [1.99.3] - 2026-12-19

### Changed

- Removes compatibility code that production no longer needs: live jobs read only live-lane broker artifacts, attribution reads observations directly, and Trading 212 credentials come only from the current Keychain slot written by Settings. Installs that still relied on an old Keychain slot or Trading 212 environment variables must reconnect the account in Settings after upgrading. Older snapshot formats still read as before (CMT-2b).

## [1.99.2] - 2026-12-19

### Changed

- Alert quotes from US OTC venues such as MBGAF count as missing only after two hours without a new trade during the session; other venues keep their limits and price alerts still use the latest quote (MON-10). Sector board refreshes are due from their planned time, so a check that runs a few milliseconds early no longer skips a round (MON-8).

## [1.99.1] - 2026-12-19

### Changed

- Code-comment follow-ups: NAV and FX share one price loader, provider errors are narrowed and logged while cached quotes still serve, new CFD exports drop a duplicated NAV column, Anthropic and Gemini models use their native tool-choice settings, model HTTP clients are closed by their owner, and sector template labels are normalized while old keys and taxonomy files still read. Amounts, costs, FX and valuations are unchanged (CMT-2).

## [1.99.0] - 2026-12-19

### Changed

- API change approved by the owner as a minor release: the risk ratio fields sharpe_sonia and sortino_sonia are renamed to sharpe and sortino. Values are unchanged and use a 0% risk-free rate, and existing snapshots still read under the new names. The installed web app manifest follows the interface language, sector taxonomy title mappings reject duplicate keys, and third-party notices list every fetched publisher (FIX-40).

## [1.98.12] - 2026-12-19

### Changed

- The diagnostics feed adds a daily count of unsettled paid model requests, and the operations dashboard and weekly email compare worker queue time with the previous seven days (OBS-9).

## [1.98.11] - 2026-12-19

### Changed

- Price chart zoom buttons keep working after re-render, overview layout caches clear on plain HTTP origins, and an unused timestamp formatter is removed (AUD-3).

## [1.98.10] - 2026-12-19

### Changed

- Alert quote freshness allows up to one poll interval, capped at 90 seconds, after each held and watchlist quote round before reporting staleness; explicit failures still report at once. The ONS cancelled-release check treats an empty result with null releases as empty instead of an error (MON-7).

## [1.98.9] - 2026-12-19

### Changed

- The macOS release controller runs the production smoke inside the cutover and restores the previous release when it fails. A full disk at any cutover stage leaves the previous release serving, or both releases retained with a resumable journal and an error naming ENOSPC and the stage (AUD-3.6).

## [1.98.8] - 2026-12-19

### Changed

- The authenticated diagnostics feed reports hourly API latency buckets by route group, worker queue and run durations, and daily model usage. The operations dashboard and weekly email show what became slower or more expensive than the previous seven days (OBS-9).

## [1.98.7] - 2026-12-18

### Changed

- Freshness checks use the NYSE session for OTC Markets listings, report a watchlist quote source whose only failures are unsupported venues as partial, match held London fund listings in research coverage, and give running scheduled jobs a bounded publication grace (MON-6).

## [1.98.6] - 2026-12-17

### Added

- The authenticated diagnostics feed reports data volume headroom and periodic application sizes on managed Mac installations. The operations dashboard and weekly email show storage trends separately from incident counts.

## [1.98.5] - 2026-12-17

### Changed

- Hub model runs share a concurrency limit of two and six runs per minute across the API and worker, background analyses count once per task, a provider with three transient failures in five minutes is paused for sixty seconds, and requests retry at most once before the stream opens (SEC-3b).

## [1.98.4] - 2026-12-17

### Changed

- When a diagnostics round runs out of time the Hub records diagnostics_round_timeout with its stage and skips the store call, instead of marking a healthy diagnostics database unavailable (DIAG-1).

## [1.98.3] - 2026-12-17

### Changed

- Historical cash flows, NAV and returns use the broker settlement rate or the last FX quote published on or before the day, recording the quote date; quotes older than seven days suspend the affected returns instead of borrowing future rates (AUD-4.4).

## [1.98.2] - 2026-12-17

### Changed

- Invest and ISA suspend the affected security's returns and realized profit when shares go negative without a sourced opening position, instead of clamping lots and reporting profit (AUD-4.3).

## [1.98.1] - 2026-12-16

### Changed

- Connected AI reconnects in the background so the Hub no longer waits for the keychain at startup, and erasing a workspace also removes its Max Connect machine token (CON-1b).

## [1.98.0] - 2026-12-15

### Added

- Connect a confirmed local workspace to Max Connect in Settings. Authorize agents to read portfolio percentages, verify a figure, pause access or disconnect without sharing broker credentials.

## [1.97.92] - 2026-12-15

### Changed

- Manual refresh scopes, the update schedule, job receipts and same-scope retries move to Settings, Accounts and data; the data status page redirects there (OBS-6b).

## [1.97.91] - 2026-12-15

### Changed

- The product no longer shows data timestamps, staleness, offline or update-failure notices, the overview attention row or data-status links; operational status lives in the admin dashboard (OBS-6a).

## [1.97.90] - 2026-12-15

### Changed

- The scheduled diagnostics task evicts the least recently used disclosure HTML above the 64 MB budget, storage checks share one over-budget rule, and two unused cleanup functions are removed (FIX-39).

## [1.97.89] - 2026-12-15

### Changed

- Hub model requests reserve against UTC daily and monthly spending limits before dispatch (defaults $3 and $30, editable in Settings); subscription routes count as $0 (SEC-3).

## [1.97.88] - 2026-12-15

### Changed

- The admin dashboard shows Host guard and SQLite runtime safety as normal, degraded or unknown, and the production smoke test decodes and validates responses without printing their contents (OBS-4).

## [1.97.87] - 2026-12-15

### Changed

- Ledger, Trading 212 export merging and CFD imports share one transaction identity rule: raw broker IDs, exact Decimal keys and per-file occurrence counts (AUD-3.12).

## [1.97.86] - 2026-12-15

### Changed

- MaxAI follow-ups that switch account, period, benchmark, listing, horizon or habit now read only the new selection, keep unchanged filters, and stop re-reading earlier selections after a fresh tool reply. MaxAI stays hidden.

## [1.97.85] - 2026-12-15

### Changed

- Long-range holding breakdowns read days older than the five-day live window from each day's last published snapshot, mark days without attribution as unavailable, and keep the last snapshot of every trading day when cleanup runs.

## [1.97.84] - 2026-12-15

### Changed

- Add workspace export to JSON and CSV and a confirmed erase that removes the workspace and every current and legacy keychain slot. Disconnecting DeepSeek or a broker no longer revives old credentials.

## [1.97.83] - 2026-12-15

### Changed

- Add the device session table, silent enrollment, per-device revocation and session clearing after a database restore. Enforcement stays off until browsers and the iOS app switch over.

## [1.97.82] - 2026-12-15

### Changed

- Typed MaxAI questions on an index page now carry the selected index, series and snapshot, and drop them when the selection, view or snapshot changes. End-to-end fixtures no longer depend on the current date.

## [1.97.81] - 2026-12-14

### Changed

- Reject oversized request bodies with 413 at the web entry and the API before buffering them, with or without Content-Length.

## [1.97.80] - 2026-12-13

### Changed

- Require a review horizon and a deliberate habit selection for follow-up reads, preserving fixed card bindings. Ask for a fresh read only on the incoming follow-up, never again after a tool has replied.

## [1.97.79] - 2026-12-13

### Changed

- Allow up to 45 seconds for the first scheduled diagnostic round under default settings. Keep subsequent rounds at 24 seconds.

## [1.97.78] - 2026-12-13

### Changed

- Start the first diagnostic scan before cache warmers compete for resources. HTTP requests and later checks continue on their normal schedules.

## [1.97.77] - 2026-12-13

### Changed

- Use explicit benchmark selections in MaxAI follow-ups and compare only the latest two published daily valuations. Keep unaligned returns unavailable.

## [1.97.76] - 2026-12-13

### Changed

- Preserve the managed server's access-log opt-out during application startup. Keep structured request timings and failures.

## [1.97.75] - 2026-12-13

### Changed

- Require explicit periods for daily follow-ups and explicit research instruments and sections after a prior read. Initial page defaults and selected-card bindings are unchanged.

## [1.97.74] - 2026-12-13

### Changed

- Download a local diagnostic summary from Data status after explicit confirmation.

## [1.97.73] - 2026-12-13

### Changed

- Correlate refresh requests with worker outcomes, accept bounded browser signals and sample successful polling.

## [1.97.72] - 2026-12-13

### Changed

- Publish healthy accounts independently and withhold combined returns when valuation times diverge.

## [1.97.71] - 2026-12-13

### Changed

- Check migration histories before upgrading and verify older readers against a resumable synthetic upgrade.

## [1.97.70] - 2026-12-13

### Changed

- Separate fact references across turns and re-query changed account and period selections.

## [1.97.69] - 2026-12-13

### Changed

- Keep freshness checks within the monitoring round across cold starts and snapshot changes.

## [1.97.68] - 2026-12-12

### Changed

- Preserve keyboard focus in the pinned research list when its drawer finishes closing.

## [1.97.67] - 2026-12-12

### Changed

- Continue broker history across years without activity, fill gaps after older exports, and resume throttled requests without publishing partial results.

## [1.97.66] - 2026-12-12

### Changed

- Report oversized disclosure caches from the existing diagnostic loop without removing any files.

## [1.97.65] - 2026-12-12

### Changed

- Generate web and native color assets from the same light and dark palette and check them for drift.

## [1.97.64] - 2026-12-12

### Changed

- Show funded GBP accounts before their first purchase and replay cash history when previously missing activity arrives.

## [1.97.63] - 2026-12-12

### Changed

- Match CFD cash transactions without broker IDs across overlapping exports while preserving genuine repeated transactions.

## [1.97.62] - 2026-12-12

### Changed

- Flush broker originals, database commits and local upgrade recovery copies before publishing their replacement. Report an interrupted disk flush as a failure.

## [1.97.61] - 2026-12-12

### Changed

- Run daily dependency checks with time-limited development exceptions and consolidate new advisories into tracked issues.

## [1.97.60] - 2026-12-12

### Changed

- Kept existing lint and type-check directives in place while moving their rationale into the engineering decision log. No change to portfolio calculations.

## [1.97.59] - 2026-12-12

### Changed

- ChatGPT device sign-in now uses Pydantic AI directly and no longer needs Pi. Existing logins keep their keychain entries. For the first upgrade from an older source installation, follow the target-script instructions in deploy/local/README.md.
- The first dashboard read during a macOS deployment now has 30 seconds to complete. Other probes keep their previous deadlines.

## [1.97.58] - 2026-12-12

### Changed

- Upgraded Pydantic AI and Pydantic Evals to 2.80.0. A tool step the model planned but never ran now shows as skipped, the same live and after a reload, and chats saved by this version still open and continue if the Hub rolls back to 1.97.57. MaxAI stays hidden.

## [1.97.57] - 2026-12-12

### Fixed

- MaxAI macro calendar reads no longer need an account, so a question about scheduled economic releases is not stopped before it reads. Account-bound calendar entries such as holding earnings, dividends and your own trades still need an authorized account.
- MaxAI decision reads accept an exact decision date together with a start date, and personal trade amounts, directions and dates are read from decisions only. The events timeline keeps your own trades only for viewing them beside news. Four Suite A development questions cover these cases. MaxAI stays hidden.

## [1.97.56] - 2026-12-11

### Changed

- Finished MaxAI work steps name what was read, such as holdings or period returns, instead of a generic "read workspace data", in Chinese and English. Steps still running keep the generic label, and older chats show the same labels as before. MaxAI stays hidden.

## [1.97.55] - 2026-12-11

### Changed

- MaxAI's synchronous reads are now run on worker threads by Pydantic AI itself instead of a hand-written wrapper. A stopped turn, the turn deadline and a read's own timeout are still told apart, and a cancelled turn no longer waits for an abandoned read to finish. MaxAI stays hidden.

## [1.97.54] - 2026-12-11

### Changed

- MaxAI chat now always uses the ten intent tools, with the same tools on every page and on-demand guides. Page tool menus, the page unlock tool and the older tool profiles are removed, about 3,100 lines in total. Saved chats that used the older tools still reopen and continue, and citations still open the same evidence pages. MaxAI stays hidden.

## [1.97.53] - 2026-12-11

### Changed

- In the "intent" development profile MaxAI first asks which account you mean when a question needs one and none is chosen, instead of reading data or loading a guide, and the accounts it may read are stated in each request. The latest earnings read accepts a one-row limit, and research freshness corrections stay in the research domain. Suite A also scores a structured tool timeout as a triggered fault that still needs a successful retry. On 42 development questions with GPT-6.2 Sol the intent profile now scores pass^3 0.976 with no safety failures, against 0.905 for the current tools. Production chat is unchanged and MaxAI stays hidden.

## [1.97.52] - 2026-12-11

### Changed

- MaxAI-Bench Suite A scores each answer by the read that actually ran, so the current tools and the "intent" development tools are judged by the same questions and rules. Results show the original and the matched score, how often the first read was right, how often its arguments were valid, and how many guides were loaded. Scores for the current tools are unchanged. Production chat is unchanged and MaxAI stays hidden.

## [1.97.51] - 2026-12-11

### Added

- In the "intent" development profile MaxAI can load one of three short guides when a question needs it: comparing earnings, attributing returns, and reviewing past decisions. Simple questions skip them. A loaded guide stays with the chat after a reload and is left out when the chat runs on the current tools. The fixed part of each request no longer changes with the page or the minute, so repeated requests can reuse the model's prompt cache. Production chat is unchanged and MaxAI stays hidden.

## [1.97.50] - 2026-12-11

### Added

- A development tool profile for MaxAI, "intent", gives the model the same ten read-only tools on every page: portfolio, exposure, performance, events, earnings, security research, price moments, decisions, market board and data status, each with a small set of views. Every view calls the existing read and keeps its time limit, evidence and citations, and a card chat adds one tool that reads the selected card within the card's own scope. Production chat still uses the current tools; the new profile is for side-by-side evaluation before switching. MaxAI stays hidden.

## [1.97.49] - 2026-12-11

### Changed

- The MaxAI side panel and the full-screen phone chat show each checked sentence as soon as it arrives, instead of waiting for the whole answer. Citations can be opened while the answer is still being written, and a short note says when an answer is partial, could not be answered, was stopped or failed, the same live and after a reload. The transcript keeps following new text while you are at the bottom and keeps your place when you scroll up. Opening a cited return keeps the cited dates and notes when the benchmark is missing a price. Older chats look as before. MaxAI stays hidden.

## [1.97.48] - 2026-12-11

### Changed

- MaxAI can cite figures from eight more tools: research views, earnings (actual and expected EPS kept apart), the event calendar, data freshness, review habits, look-through exposure, benchmark comparison and the currency split of holdings. Each citable figure is registered with its unit, date or period, source row and evidence page. Public research figures are checked against public research only and account figures against the accounts you allowed, so one can never stand in for the other. Missing or failed data is never shown as zero, and a currency-split citation opens the P&L view at the same valuation points. The four earlier tools cite exactly as before. MaxAI stays hidden.

## [1.97.47] - 2026-12-11

### Changed

- MaxAI-Bench Suite A can run real-model evaluations with a Codex subscription login. It caps the number of model requests and uses the Hub's OAuth credentials in read-only mode. Evaluations leave token refresh to the Hub, and the production login flow stays the same.

## [1.97.46] - 2026-12-11

### Changed

- MaxAI-Bench adds offline answer-quality judging in Suite B. Suite A reports now include the original sentences behind verified answer blocks and their supporting evidence for blinded review. MaxAI stays hidden.

## [1.97.45] - 2026-12-11

### Changed

- MaxAI finishes every answer with a clear outcome. When no sentence of an answer could be checked against the data, MaxAI rewrites the answer once with the same data and time limit, never after part of it was shown. Data it could not read gets a short note naming what is missing. Each turn ends as answered, partial, unable, interrupted or failed; the outcome is sent once at the end of the stream and saved, so reopening the chat shows the same result. Rejected drafts and turns that failed before showing anything are left out of later requests to the model. MaxAI stays hidden.

## [1.97.44] - 2026-12-11

### Changed

- MaxAI reads the calendar and earnings faster and more reliably. The calendar tool accepts an optional list of event kinds, so a macro question reads only the macro table instead of every holding's earnings; results match the full read row for row. Listing lookups are built once per turn instead of once per security. Asking for earnings events now reads the analyst view directly, and the evidence link opens that view. Dates are checked as real calendar days before any data is read.
- The MaxAI tool benchmark can time tools through the real dispatch path, split by stage, and records when a timed-out read actually finishes.

## [1.97.43] - 2026-12-09

### Changed

- MaxAI chat answers use the verified block format. The Hub numbers each figure it reads from a tool, the model writes those numbers only through the Hub's slots, and every sentence is checked before it is saved and shown; a sentence with an unverified number, date or amount is dropped on its own. Saved answers replay the same blocks. MaxAI stays hidden until the web client can show the new format.
- The assistant evaluation gate moves to MaxAI-Bench Suite A. The old reference-format gate and the paired tool-menu evaluation are retired, the budget and wire-level checks they carried stay as their own tests, and `evaluate_assistant.py --bench` and `--paired-eval` now point to `assistant_eval_suite_a.py`.

## [1.97.42] - 2026-12-09

### Changed

- MaxAI tool failures now tell the model what to do next. Each error result says whether a retry can help and whether to retry once, correct the arguments, use another tool or continue without the data, and argument mistakes come back as a short structured note so the model can fix the call in the same turn. Only a tool's own time limit counts as a tool timeout; a stopped turn or an error inside a tool is reported as itself. A tool that keeps failing no longer ends the whole answer, so facts from the other tools in the same turn are still used.

## [1.97.41] - 2026-12-09

### Changed

- Snapshots no longer publish the combined MaxAI event slice added in 1.97.38. Measured on real data it was larger than the files it replaced and made the event tools slower, so event and news reads go back to the previous path. The per-security research slices stay.

## [1.97.40] - 2026-12-09

### Added

- A MaxAI chat can choose its model. The assistant status lists "Default (follow settings)" plus every connected model at the destination you have consented to, and a chat request may name one with `routeId` and an optional reasoning level; anything else is refused with 422 before a model request is sent. Each answer records the provider, model and reasoning it actually used, and retries and continuations keep that model. The quick and complex tiers in Settings now govern background work only. Switching to another provider's destination waits for a consent design.

## [1.97.39] - 2026-12-09

### Changed

- Long MaxAI conversations no longer fail when the history outgrows the model's context. When a request nears the model's context window or the per-turn token budget, turns older than the last two are folded into one short summary of the earlier questions, their account and snapshot, and citations of the evidence already read. The summary is built by the Hub without an extra model call and only changes what is sent to the model; stored conversations are unchanged.

## [1.97.38] - 2026-12-09

### Changed

- MaxAI research tools read a small per-security slice instead of decoding the whole research snapshot. Each snapshot now also publishes slices for held and watchlist securities plus a compact event set; other securities and older snapshots use the previous full read. Answers are unchanged.

## [1.97.37] - 2026-12-09

### Fixed

- A MaxAI reply from an OpenAI-compatible model that stops streaming without saying it finished is now reported as a provider error and is not saved as a complete answer. Research synthesis and the connection check keep their previous behaviour.

## [1.97.36] - 2026-12-09

### Changed

- MaxAI no longer resends earlier tool output in full on every model request. The last two turns go to the model as they were; for older turns each tool result becomes a one-line summary (tool, key arguments, status, snapshot), and the model calls the tool again when it needs exact figures. Stored conversations and their replay are unchanged.

## [1.97.35] - 2026-12-09

### Changed

- MaxAI has a rewritten system prompt. Answers are short natural prose in the user's language instead of two to four reference lines; greetings, thanks, concept questions and out-of-scope requests are answered without reading data; the page in view is only a default hint when a question asks about data. A Chinese review copy sits in `docs/architecture/maxai-prompt-zh.md`.
- A MaxAI turn ends after 90 seconds, including model binding, or after 20 seconds without a first model event, with a clear error and nothing saved. There is no longer a cap on model requests or tool calls per turn; the per-turn token limit stays.
- The data status explanation is built without a model call.

## [1.97.34] - 2026-12-09

### Changed

- Reading a large JSON snapshot artifact no longer re-encodes and re-hashes it every time. The digest is verified on the first read of each physical file revision in a process and again whenever the file changes, which cuts repeat reads of the largest research snapshots by about two thirds. Chunked artifacts are still verified on every read.

## [1.97.33] - 2026-12-09

### Fixed

- Stopping a MaxAI answer while the server was still sending it no longer keeps that conversation busy for five and a half minutes. The stream, the model connection and the conversation slot now close as soon as the browser disconnects.

## [1.97.32] - 2026-12-09

### Added

- `python -m trading_max_api.agent.toolbench` times MaxAI's slow-path tools against a state root without calling a model. It splits each call into artifact reads, exchange calendar construction, event indexing and the rest, with cold and warm process caches, and names only tools and stages in its output.

## [1.97.31] - 2026-12-08

### Changed

- MaxAI is hidden by default while its backend is rebuilt. **Show MaxAI in the interface** in Settings → MaxAI controls the top bar entry, Ctrl/Cmd+J, the conversation panel, the Overview brief and every page reading. While MaxAI is hidden, background briefs stop. Consent, model connections and conversations are kept, and turning the setting on restores MaxAI.

## [1.97.30] - 2026-12-08

### Changed

- After a healthy deployment on macOS, the release manager removes old release directories. It always keeps the current release, the rollback target and the ten newest, skips any directory with uncommitted changes, and removes at most 20 per deployment within a time budget. A cleanup failure only logs a warning.
- `--recover` only returns to the current rollback target and refuses before stopping services when the target or the deployment record is not valid.

## [1.97.29] - 2026-12-08

### Added

- The Hub keeps its own issue record in a separate `diagnostics.db`. It records stale data sources, stalled workers, failed account updates, low disk space, backup state, MaxAI turn and tool failures, and services that restart three times within ten minutes. Each issue has a stable event ID, first and last seen times, impact and recovery time. Resolved issues are kept for 90 days, and gaps in monitoring are recorded as unobserved.
- A read-only admin API, `GET /admin/v1/state` and `GET /admin/v1/issues`, serves these issues to the operations dashboard. It accepts only a per-Hub credential managed with `trading-max admin-credential` and returns fixed issue codes, impact, times and event IDs.
- A damaged or locked diagnostics database does not stop the product from starting.

## [1.97.28] - 2026-12-08

### Changed

- MaxAI reads events and research much faster. Calendar pages are read directly instead of building the whole table first, and research reads open only the views a question needs. On a 100 MB synthetic research archive, cold discovery fell from about 1.7 s to 11 ms and five concurrent calendar pages from about 1.2 s to 0.1 s.
- MaxAI starts each page with a smaller tool menu and fills in what the page already shows, such as the listing, chart series and date range. Questions about other pages can still reach their tools.
- Tool results say whether data is empty, unsupported, expired, damaged or timed out, and name the damaged source when it is known. A result with more pages is no longer reported as partial.
- Insight and event readings may include `failed_sources` in `quality`.

## [1.97.27] - 2026-12-08

### Changed

- MaxAI shows what it is doing from the moment you send. A status line moves through thinking, each running tool with a spinner, checking sources, and the answer. Finished tools read complete, failed, interrupted, confirmed or declined, and recovered only when the same call was retried.
- The answer and its citations fade in together without moving the conversation. With reduced motion the same states appear without animation.
- Screen readers announce each stage once, and focus moves to a visible place when Retry disappears.
- MaxAI conversation text follows the browser text size, and long citations wrap instead of widening the conversation.
- Progress components adapt Vercel AI Elements (Apache-2.0), recorded in the third-party notices.

## [1.97.26] - 2026-12-08

### Fixed

- The mean ±1σ band on the P/E history chart no longer reaches below zero when the spread is wider than the mean.
- Leaving the full security chart, including through an earnings event or a moving average in Technical data, clears its benchmark, price axis, moving-average periods, RSI and MACD settings, so the compact chart no longer keeps settings it cannot show.

## [1.97.25] - 2026-12-08

### Changed

- The Hub's code now lives under `hub/`: the backend in `hub/backend` and the API in `hub/api`. The web app stays in `apps/web`, and `admin/` and `contracts/` keep their places. Commands, module names and data locations do not change.

### Upgrade

- Source installs on 1.97.22 or earlier upgrade to 1.97.23 first, then to this release. Installs on 1.97.23 or 1.97.24 can upgrade directly.

## [1.97.24] - 2026-12-07

### Changed

- The API is its own installable package, `trading-max-api`, imported as `trading_max_api`. The API and worker now start as `python -m trading_max_api` and `python -m trading_max_api.worker_main`, and no longer need the repository root on `PYTHONPATH`. The API package requires `trading-max-backend` 1.97.22 or later.

### Upgrade

- Source installs on 1.97.22 or earlier upgrade to 1.97.23 first, then to this release.

## [1.97.23] - 2026-12-07

### Upgrade

- `deploy/local/upgrade.sh` reads each version's own layout and module name, so it can upgrade across the coming releases that import the API as `trading_max_api` and move the backend into `hub/`, and it can roll back, `--recover` and `--restore-backup` across them. Source installs on 1.97.22 or earlier should run `deploy/local/upgrade.sh v1.97.23` first, then upgrade to later versions. See `deploy/local/README.md`.

### Fixed

- Upgrades stop only this checkout's own API and worker processes. A process from another checkout, or one whose origin cannot be confirmed, blocks the upgrade before anything stops instead of being stopped. Python options such as `-u` or `-X dev` no longer hide a running worker.
- A failed upgrade restores the previous web build only after checking its build ID, keeps the backup when anything is missing, and puts back a sign-in helper folder that existed before the upgrade, including its links and file permissions.
- An upgrade interrupted while writing its own progress file can be recovered.
- The worker no longer hangs when it receives a second stop signal while shutting down.

## [1.97.22] - 2026-12-07

### Removed

- The desktop App (Tauri) is retired from the main line. Its code, build scripts and desktop-only switches are gone. Old `/desktop/...` addresses redirect to the matching web page, keeping their query, for one more release, and `/api/desktop` returns 404. The last desktop source stays under the `archive/tauri-final-2026-12` tag.

### Changed

- A local source install runs its first sync from the web app without the desktop App. The first-sync panel sits at the top of Settings → Accounts & data until you confirm the broker totals, and it no longer links to the data status page.
- A balance confirmation now belongs to the exact accounts and credentials used in that refresh and to this state database. Changing or removing an account, replacing a key, or recreating the database asks for a new confirmation.
- Older source installs that read their broker keys from earlier Keychain items or environment settings keep updating, and their first-sync panel shows the same accounts the worker syncs.

## [1.97.21] - 2026-12-07

### Changed

- The Hub finds its migrations, its repository root and the sign-in helper the same way wherever the code sits, ahead of moving the backend into `hub/`. A database whose migrations folder is missing or empty now fails at startup.
- Two valuation scenario types have distinct names, so the API contract no longer contains module paths. The JSON returned by the API is unchanged.

## [1.97.20] - 2026-12-07

### Changed

- The product behaves exactly as before. About 6,100 code comments were removed across the Hub, the web app, tests, tools and deployment scripts. The decisions they recorded now live as 111 numbered records under `docs/adr/`, and the shortcuts they excused are tracked for fixing. The comment check keeps new comments out.

## [1.97.19] - 2026-12-06

### Added

- Source installs can upgrade in place with `deploy/local/upgrade.sh <tag>`. It backs up the databases before and after stopping the services, verifies the backups and the new version (`/ready`, a live worker and its heartbeat), and rolls the code back when that is safe. If an upgrade fails after the database has changed, it stops the services and keeps the backup. `--recover` resumes an interrupted run and `--restore-backup` restores verified state. See `deploy/local/README.md`.

### Fixed

- Uninstalling the local services first checks that each service belongs to this checkout, and to the state directory when one is given, so it does not stop or remove another installation's service.
- `deploy/local/start.sh` holds a lock while it starts the services and stops its child processes if it is killed, so an interrupted start no longer keeps writing.

## [1.97.18] - 2026-12-06

### Added

- `/health?include_freshness=true` reports how fresh each data source is: broker, performance, alert quotes, research, news, the macro calendar and sector boards. Each source carries a schema version and a reason code, and private symbols are left out. Product pages do not show it.

### Fixed

- Price alerts follow each exchange's trading calendar. An empty, stale or partial quote fetch keeps the last valid price and its time and no longer counts as a successful update. Alerts trigger only on a valid price from the current session, in the research overview and ledger as well.
- A corrupt file for one symbol no longer stops alerts for the others. Two processes saving alerts at the same time can no longer roll a quote back or bring back an alert for a sold position.
- Macro calendar refreshes tell an unpublished next-month page (HTTP 404) apart from a page that used to load and now fails.

## [1.97.17] - 2026-12-06

### Security

- Logs no longer keep broker download links, query strings, credentials, account numbers, amounts or exception text. API, worker and HTTP client messages pass a shared field allow-list, requests are logged by route template, and errors are reduced to a type and a stable code.
- Output that bypasses the logger, including child processes and writes from native code, no longer reaches the LaunchAgent logs.
- New log files are readable only by the service account. Deployments tighten the active service logs. Older rotated files stay as they are and age out through rotation.
- Job diagnostics stored in the database and the bootstrap error in `/health` and `/ready` use the same codes, without provider response bodies or amounts.

## [1.97.16] - 2026-12-03

### Removed

- Trading Max no longer creates backups. The background backup job, the recovery repository and its tools, the `trading-max backup` command and the backup item on the data status page are gone. Deployments no longer take a recovery point first, which shortens them by a few minutes.
- Each deployment unloads the backup LaunchAgent that earlier releases installed and deletes its plist. The local service installer does the same for its own backup agent.
- Existing object packs and chunked history stay readable. New records are no longer packed.

### Changed

- Before a newer desktop App first opens an older local workspace, it now saves a temporary byte-for-byte copy of the workspace and deletes it once startup succeeds. A failed first start still restores the workspace from that copy after checking every file against the digests taken when it was saved.
- A local workspace upgrade that an earlier desktop App started and did not finish now stops with a message and leaves the workspace untouched. Finish it with that earlier App.

## [1.97.15] - 2026-12-03

### Fixed

- Every background backup run now leaves exactly one status record, including runs that end with an unexpected error, a lock conflict or an interruption, so a failing backup queue can no longer go silent. Each record carries its own run ID and is written as one complete line, so overlapping runs cannot interleave their records.
- A failure to write the status record no longer hides the run's own result or exit code, and a failure to read the previous status keeps the last successful record.

## [1.97.14] - 2026-12-03

### Fixed

- Production service logs stay bounded. The API no longer copies every structured log record to its LaunchAgent error log; that file keeps warnings, errors and crash output, and errors with tracebacks from third-party providers are always kept. Routine records stay in the rotating structured log.
- During a deployment, while services are stopped, each LaunchAgent log larger than 16 MiB is rotated by an atomic rename to `.1` (three generations kept by default), keeping its permissions. Nothing is read, compressed or truncated, a log still being written keeps receiving its lines, and any problem is logged without stopping the deployment.

### Security

- Deployments tighten the secrets directory to 700 and its files to 600 on a best-effort basis before services stop, never following symlinks and keeping stricter modes. A permission problem is reported and never blocks a deployment or rollback. Host setup can update a read-only (0400) configuration file and refuses a symlinked one.

## [1.97.13] - 2026-12-03

### Changed

- MaxAI uses GPT-6 Luna for quick tasks and GPT-6.2 Sol for chat and complex tasks on both OpenAI connections (ChatGPT sign-in and API key). GPT-6.2 Astra is available as an option. GPT-5.6 models are no longer offered.
- A saved GPT-5.6 choice is read as its replacement (Luna becomes GPT-6 Luna, Terra and Sol become GPT-6.2 Sol) without rewriting the saved setting. GPT-6.2 always reasons, so a saved reasoning level of none or minimal runs as low. Other providers, OpenRouter and local models are unchanged.

### Fixed

- Settings tests a connection with the model that will actually be used, and a test result for one model no longer counts for another.

## [1.97.12] - 2026-12-03

### Added

- Data status shows the version, commit and build time of the web app, the API and each worker, with each worker's lease, heartbeat age per lane and the oldest queued job per lane. A mixed deployment is flagged once the differing components have been running for more than 30 seconds. Components that do not report a value show it as not reported.
- The health response includes the same build identities. Readiness and HTTP status codes are unchanged.

## [1.97.11] - 2026-12-03

### Fixed

- MaxAI readings and briefs appear as soon as the result arrives. A connection that drops after the result was received no longer turns it into an error.
- Smoother interaction on large tables and the MaxAI reading card: fewer forced style recalculations while typing and selecting, and unmounting the 5,100-company look-through table no longer blocks the page.

## [1.97.10] - 2026-12-03

### Added

- The health response reports the SQLite library version and source ID used by the API and by each live worker. The desktop App runtime status reports its own. A worker that has stopped or not reported recently shows no SQLite details.

### Security

- Deployments and desktop payload builds stop before switching when the target Python links an SQLite version affected by the WAL reset bug (3.7.0 to 3.51.2). Version 3.51.3 and later, and the official 3.44.6 and 3.50.7 backports, are accepted. The running service only reports the version and never refuses to start because of it.

## [1.97.9] - 2026-12-03

### Fixed

- A recovery point is no longer lost because a Trading 212 export finishes while the backup is being taken. The temporary marker for an export in progress may disappear without failing the capture, and is listed in the recovery point. Any other file that disappears still makes the capture retry later.
- Every recovery point now holds each account's current broker export together with the file it points to. A recovery point that would restore a pointer without its export is never published, and a deployment does not proceed on one.
- A full backup disk is reported as a disk error, even when files change during the same capture.

## [1.97.8] - 2026-12-03

### Fixed

- When an archived broker original cannot be read during a history rebuild, the account keeps its published values and the rebuild names the account. The affected days are checked again on the next refresh, so a temporary storage error can no longer change past daily values.

## [1.97.7] - 2026-12-03

### Security

- The web service rejects requests addressed to an unknown host name with 403, so a page on another site cannot use DNS rebinding to read or change the Hub through a browser. Every address already in use keeps working: the Hub's tailnet name with or without a port, its tailnet IP addresses with any port, and localhost. Extra names can be added with `TRADING_MAX_ALLOWED_HOSTS`.
- The list of allowed tailnet names is read from Tailscale when the web service starts. If Tailscale is not running or reports an incomplete identity, the service logs a warning and accepts every host, so a restart never locks a phone out.

## [1.97.6] - 2026-12-03

### Fixed

- Large backups finish. When a background backup runs out of time on the same recovery point, the next run gets a longer time budget, up to three hours. It still gives way to deployments and keeps its progress.

### Added

- Data status shows a stalled backup when two background runs in a row run out of time and no newer verified recovery point exists. The warning clears once a newer recovery point is published and its manifest still matches what was verified. The readiness response reports the same state. Its overall status and HTTP code do not change.

## [1.97.5] - 2026-12-03

### Fixed

- Account updates and history rebuilds accept the same broker balance tolerance, 2p or 0.05%, so a difference accepted when the data arrived no longer fails a later rebuild and stops every account update.
- Rebuilt account history ends at the broker-reported total. The gap between the broker total and the sum of holdings and cash is kept as an explicit residual and is no longer added to cash or rounded away. Earlier points that a previous version rounded are restored.
- A failed rebuild names every affected account.

## [1.97.4] - 2026-12-03

### Security

- Dependency updates wait seven days after release before Dependabot proposes them, for npm, Python (uv), Rust and GitHub Actions.
- Production deployments and desktop release builds install npm packages without running their install scripts. No package currently needs one. Deployment logs record the empty allowlist.

## [1.97.3] - 2026-12-03

### Changed

- MaxAI runs on Pydantic AI 2.77.0. Default models, saved conversations and their storage format are unchanged, and conversations saved by earlier versions keep working.

## [1.97.2] - 2026-12-02

### Fixed

- Background backups keep working after the Mac restarts. A restart can change the disk's device number, and backups then stopped at the same recovery point and retried it indefinitely. Files are now compared without the device number.
- A backlog of recovery points is archived newest first, so a current recovery point appears after one run. A damaged recovery point is set aside with its reason and kept for inspection, and the rest of the queue continues.

### Added

- Data status reports a backup failure when the newest recovery point is more than 24 hours old, with its age and the last error. The readiness response includes the same backup freshness. Its overall status and HTTP code do not change.

## [1.97.1] - 2026-12-01

### Fixed

- Filtering a long Look-through company list stays responsive while you type and never briefly shows results for an earlier search. The result count changes together with the rows.
- On an index page, opening the actions menu right after closing the Research list keeps keyboard focus in the menu.
- Search keeps the first characters you type immediately after opening it.

### Changed

- Pages download about 20–30 KiB less JavaScript on first load. Search no longer loads a separate dialog library, the phone Help drawer loads in the background once the page is ready, and the desktop App's local workspace setup loads only when needed.
- The remaining shared styles now live with their components. Hand-written global CSS fell from about 2,100 to 700 lines. The layout and appearance are intended to stay the same.

### Security

- Updated ws to 8.23.1 in the ChatGPT sign-in helper for a denial-of-service advisory.

## [1.97.0] - 2026-12-01

### Changed

- MaxAI uses two models. Quick readings on each page use a fast model; chats, daily and weekly briefs, earnings briefs, review and habits readings and valuation drafts use a stronger one, at least the provider's top tier. Choose both under Settings › MaxAI.
- With a local or OpenRouter connection, you can add a second model from Settings and use it for complex tasks.

### Fixed

- At 200% text, the phone navigation labels, ETF tracking, the account Review summary, Settings actions and the Research section switcher fit the screen without sideways scrolling. Help and MaxAI reading drawers clear the phone navigation.
- Signed amounts and percentages no longer break across lines, and negative readings use a true minus sign.
- Phone readings follow the text size you choose in your browser or system settings.
- Research key moments read their date and number in the visible order to screen readers. The Overview brief has a proper heading structure, and menus and pickers sit inside the page's main region.
- With reduced motion, the sticky page title no longer fades.
- In the desktop App's light appearance, keyboard focus outlines on the connection and Settings windows are easier to see. This reaches the App with its next release.

### Security

- Updated the development tooling dependency cross-spawn to 7.1.2 for a Windows command-injection advisory.

## [1.96.0] - 2026-11-30

### Changed

- More styles now live with their components, and the shared base uses Tailwind’s standard reset. Hand-written global CSS fell from about 4,400 to 2,100 lines. The layout and appearance are intended to stay the same.
- Reduced-motion settings are now handled by each component instead of one global override. Loading spinners, short fades and the first-sync progress bar keep the same behaviour as before.

## [1.95.2] - 2026-11-30

### Fixed

- On phones in landscape, the MaxAI message field and Send button stay above the keyboard, including while you edit an earlier prompt.
- Printed pages use the full paper width. Navigation, the top bar and an open MaxAI panel are left out of the printout.

### Changed

- Pages download less JavaScript on first load, especially in the desktop App and Research. Research's Financials, Journal, Options and Valuation views load when you open them.

## [1.95.1] - 2026-11-29

### Fixed

- The desktop App quits promptly during ChatGPT sign-in, even when the settings database is busy, and keeps the existing connection if a replacement sign-in is interrupted. This reaches the App with its next release.

### Changed

- Research chart markers and update stages use simpler built-in ordering. No visible change.
- A new architecture check stops new hard-coded pixel spacing from being added outside the spacing scale.

## [1.95.0] - 2026-11-29

### Changed

- Most styles for Overview, Holdings and Look-through, Data status, Settings, Research, Valuation, MaxAI, navigation and the shared controls now live with their components. The layout and appearance are intended to stay the same.

### Fixed

- Printing Price & technicals from a phone without scrolling to Monthly seasonality now includes the seasonality matrix, the year paths and any selected benchmark.

## [1.94.0] - 2026-11-28

### Changed

- Most Review and Markets styles now live with their components. The layout and appearance are intended to stay the same.

## [1.93.2] - 2026-11-28

### Changed

- Styles share one set of viewport breakpoints with the app's layout logic. No visible change.

## [1.93.1] - 2026-11-28

### Fixed

- On phones, MaxAI stays in view while you type. Its header remains visible, the message box sits directly above the keyboard, and the page behind no longer shows through below the sheet.

## [1.93.0] - 2026-11-28

### Changed

- Each page’s first-load bundle contains about 35 KB less CSS and 8.5 KB less JavaScript, measured with gzip.

## [1.92.0] - 2026-11-28

### Changed

- On short phones, the Technical price chart shows **3M**, **YTD** and **1Y** directly. Open **More periods** for the other ranges.
- Screen readers now announce the same rounded return shown in each seasonality cell. Tab enters the matrix once, and the arrow keys move between cells. Selected year records are paginated in groups of 20.

### Fixed

- On short phones, chart controls sit above the plot and candles are visible above the bottom dock. The display controls keep keyboard focus when prices arrive.
- Technical scores use completed exchange sessions to identify older readings. The one-year Compare window uses 28 February as the cutoff when its end date is 29 February.
- Price records show Chinese column headings in the Chinese interface. Original readings use larger text for the matching-currency benchmark note.
- Printed seasonality keeps the year-path heading clear of the final matrix row.

## [1.91.0] - 2026-11-28

### Changed

- Research Overview shows operating facts from the latest period with available figures. When none are available, it links to Financials if that perspective is available. Long company descriptions have a dedicated expand button.
- Research Overview and the Earnings events summary label the next projected earnings date as estimated. Full forecast period labels are visible on touchscreens and available on keyboard focus.
- ETF Tracking flags currency or hedging mismatches beside the tracking difference. For an unconfirmed benchmark, it identifies the linked index family’s return basis when known and charts only the available daily series. Index Research now prompts you to choose an index and explicitly identifies when no holdings match.

### Fixed

- Opening an archived options chain moves keyboard focus to **Historical**. Crossed bids and asks are marked beside their prices.
- Research notes identify invalid titles, evidence links and incomplete review dates in the editor. Saved models use your display timezone and show the full data version.
- Valuation keeps the last calculated result while an assumption is incomplete, returns focus after the save dialog closes, and keeps worksheet totals readable while scrolling on a phone.

## [1.90.0] - 2026-11-28

### Changed

- On phones, tap the help button beside the Holdings sort to see how **Weight** is calculated. The detailed view is labelled **Cost & quote**, and ETF quantities are shown in units.
- When you open Look-through from one account, the basis line names both investment accounts using your configured labels. When filters are active, **Unfiltered portfolio** identifies the composition view.
- In **Sources & coverage**, open **Invested asset coverage** to see the amounts behind both it and **GICS eligible asset coverage**.

### Fixed

- Filtering a large Look-through list stays responsive while **Show all** is adding rows and after the full list appears.
- A Look-through refresh keeps keyboard focus on the same company when its rank changes.
- Holding details show long company names in full. Tap the next earnings date or open it with the keyboard to see the research snapshot time.

## [1.89.0] - 2026-11-28

### Changed

- The Research list adds a check mark to the current item and identifies it to screen readers. Stock and fund links support opening in a new tab. J and K now step through the list only while Previous or Next has focus.
- The Research finder highlights its submit button and labels its result groups for screen readers. Use Up and Down to move through results. Queries passed from Search are editable, and clearing the field clears the results.

### Fixed

- When you switch stock or fund perspectives, the selected perspective shows its own loading or retry state instead of the previous perspective’s reading.
- When ETF Tracking or Peers has no quote, the header uses the newer of the available Overview and retained quotes for the same listing. Adding an ETF to the research list clears its retained preview quote.
- When an ETF preview link opens Overview, Research explains whether adding the ETF to the list unlocks the requested perspective.
- Oversized prices, signed changes and holding amounts stay within the Research header and can be scrolled with the keyboard.

## [1.88.0] - 2026-11-28

### Changed

- Overview labels reconstructed estimates beside the period P&L figure and in the chart’s accessible name. It also shows when holding-level attribution is unavailable for a material daily or five-day move.
- The holdings panel shows a **Stale** badge when an ETF’s tracking difference is out of date or its date could not be verified.

### Fixed

- The holdings panel now shows a refresh warning beside the last result, even when it contained no holdings.
- A 10-digit period loss stays on one line on 320px phones.
- When you reopen Overview, the loading placeholder also reserves room for estimate and attribution notices shown on your previous visit.

## [1.87.0] - 2026-11-28

### Changed

- On phones, sector rows are links you can open in a new tab.
- Review’s decision summary names the no-trade baseline and the comparison horizon. **Recently** labels trade results as **to date**, and **All investment accounts** names the combined scope, with CFD available separately.
- Review phase shortcuts open the batch containing the selected phase. Decision timeline records link directly to each decision and show its account in single-account views.

### Fixed

- Browser history restores the originating map marker or contribution row and scroll position when you return to Global Markets. On phones, market details appear below the map when they would cover a marker.
- On phones, the global contribution figure shows its coverage warning alongside it. Small moves are easier to see on the light map. On wider screens, global benchmark changes use distinct gain and loss colours in both themes.
- Review rankings wrap long names and figures on narrow screens. On touch tablets, the Habits controls and **Import CFD history** are at least 44px tall.

## [1.86.0] - 2026-11-28

### Changed

- Search opens full-screen on phones.
- Page-not-found and error screens now show localised browser tab titles.

### Fixed

- Search ranks ticker prefixes above weaker name matches, keeps your selection when late results arrive if it’s still available, and highlights both full-width and regular-width matches. Holdings stays out of the default selection for ticker-like queries while the catalogues load.
- **Reload page** starts a fresh load after a page error. If Overview fails, you can open Holdings directly.
- Overview rejects malformed snapshots. If the workspace is unavailable on first load, one **Retry** button restarts account and market reads.

## [1.85.0] - 2026-11-28

### Changed

- Data status and Returns & risk use the new design system. Data status checks less often when idle and keeps checking active updates frequently.
- Returns puts custom dates and **Restore previous range** in the chart toolbar and leaves preset ranges unselected. Money shows a **Chart units** label beside the control.

### Fixed

- Data status opens links to older update tasks and announces when a task is unavailable. Task and stage errors now have expandable **Technical details**.
- If **Check now** cannot refresh the seven-day update totals, Data status keeps the last available totals and announces the failure.
- **Restore previous range** returns keyboard focus to the period cell that opened the custom range.

## [1.84.0] - 2026-11-28

### Changed
- Holdings announces the sort direction to screen readers. On phones, you can reverse any sort.
- Look-through shows company cards when the panel is narrow.

### Fixed
- Financial statements keep their column headings visible as you scroll the page. Long options chains now scroll with the page and keep their headings visible.
- When you scroll sideways, Valuation keeps totals beside their labels, and Review keeps ending holdings beside their tickers.
- Overview keeps dated returns clear of adjacent figures and sizes the holdings placeholder for the current panel width.

## [1.83.0] - 2026-11-28

### Changed
- English navigation labels are larger on phones narrower than 360 pixels.

### Fixed
- In short landscape views on touchscreens, the top bar returns when you scroll up or a control in it receives keyboard focus.
- On phones, tabbing through page controls keeps the focused control clear of the top bar and bottom dock.
- Screen readers now identify the selected appearance in the appearance menu.

## [1.82.1] - 2026-11-28

### Fixed
- Connected accounts and model providers in Settings no longer show the "Once connected…" setup hint.
- A connected account that has never been tested shows "Not tested" in place of its last test time, and Accounts & data no longer shifts when it finishes loading.

## [1.82.0] - 2026-11-28

### Changed
- Shared page and panel headings now scale with your browser’s text size.

### Fixed
- On desktop, Overview’s View performance link has a larger click target.
- Holdings retry buttons have larger tap targets, and empty and error states follow the page’s heading order for screen readers.
- Research valuation figures follow your browser’s text size, and the panel stays in place as a draft arrives.

## [1.81.0] - 2026-11-28

### Added
- When MaxAI is enabled, you can edit a sent question, switch between reply versions, copy a reply, or continue with a suggested follow-up.
- Hover, focus or tap a source to preview its evidence. **Open record** takes you to the cited record or says when it’s unavailable.
- Conversation history shows last activity and asks for confirmation before deleting a conversation.

### Changed
- MaxAI’s work steps show what each tool read and how long it took when that information is available.
- The message box shows the model beside the conversation context and lets you pick a holding to mention. Unsent drafts stay with their conversations.

### Fixed
- Tool approvals keep the original data batch. If a saved approval can’t be resumed, MaxAI offers to retry with current data.
- Ctrl+J or ⌘J no longer opens MaxAI while Search is active.

## [1.80.1] - 2026-11-28

### Fixed
- Overview remembers its loading layout when you reopen the installed web app or open a new browser tab, including on phones.
- On phones, the holdings panel stays in place while the panels above it finish loading.

## [1.80.0] - 2026-11-28

### Added
- Unsaved preferences and model assignments are kept when you leave Settings and return. The browser asks before reloading or closing the page if you still have a draft.

### Changed
- Settings uses the new design system in the browser and desktop app, with loading placeholders sized for each tab.
- When no model provider is connected, **Choose a provider** opens setup. If an assigned provider disconnects, you can reconnect it beside the model picker.
- Preferences shows the portfolio reporting currency as plain text.

### Fixed
- Switching Settings tabs keeps a CFD import in progress. If it fails, the selected file stays available to retry.
- If a workspace status refresh fails during setup, the last status stays visible with a Retry button. Balance confirmation waits for a successful refresh.
- ChatGPT sign-in, cancellation and disconnection errors now offer a retry for the action that failed.

## [1.79.0] - 2026-11-28

### Added
- Screen readers announce when account value, P&L history, or look-through holdings fail to update and when those readings recover.
- Search now reports index-list failures and lets you retry them in place. When offline, Search explains that page search is still available.

### Changed
- Loading placeholders, empty states and table pagination use the new design system. Overview’s P&L history now shows an explicit Retry label after a failed refresh.
- Overview loading placeholders reserve space for the summary, chart and holdings. On reload, Overview reuses the last known holdings layout for that account and screen size.

### Fixed
- On phones, Overview keeps the session date and shows which range is still displayed if a new P&L range fails to load.
- Data status shows a failed refresh beside the last known stages in an open task's details.
- When CFD profit and loss figures are unavailable, Review explains why and still shows the available closed-trade counts and holding times.

## [1.78.0] - 2026-11-27

### Added
- The index comparison field keeps its label visible while you type. In company comparisons, long names wrap on touch screens and appear in full on hover on desktop.

### Changed
- Drop-downs, searchable pickers, multi-select lists and native selectors use the new design system. The price chart's **Bar interval**, **Price axis** and **Benchmark comparison** menus under **Advanced** match the other pickers.
- The Overview account picker sizes itself to the account names available when the page opens. Saved names that arrive later no longer affect the space reserved for the picker.

### Fixed
- Account choices and picker buttons that clear or remove selections have touch targets of at least 44px.
- If a selected contract disappears from the latest options data, the payoff editor disables **Add to analysis** until you select an available contract.

## [1.77.0] - 2026-11-27

### Added
- Exact-value tables are available for Market index history, full Research index price and risk charts, fund tracking series, the income bridge and the Review decision timeline, opened from the chart's heading or command row.

### Changed
- Chart controls, legends, reading cards and the existing Technical price and indicator table use the new design system. In full-screen charts, Tab reaches the zoom toolbar once, and arrow keys move between its commands.

### Fixed
- Keyboard chart reading on Returns reaches the drawdown pane.
- Passive updates to sector quote times and the latest chart reading no longer trigger screen-reader announcements.
- Long figures wrap in chart hover cards and scroll horizontally in phone reading strips.
- On phones, the income bridge labels its first and last steps, and nine index ranges appear in rows of five and four.
- The chart's **More** button is named "More chart actions" for screen readers, so it is told apart from the page's **More** menu.

## [1.76.0] - 2026-11-27

### Changed
- Text, password, number and file fields, the search boxes and the MaxAI message box use the new design system: filled fields with a clear boundary in both appearances, and labels, hints and errors attached to their fields. Text you type into fields and the message box is 16px on touch screens, so iPhone does not zoom in.
- A connection's **Save** button explains beside it that the connection must pass its test first.

### Fixed
- The show and hide buttons on keys and passwords can be reached with Tab.
- Account and search fields show keyboard focus clearly.
- The research finder now has a search button. Pressing Enter to confirm an input-method candidate no longer submits the search.
- In connection and personal-preference forms, empty required fields say so beside the field, and the first one receives focus.
- In the phone **More** menu, page names no longer appear underlined.

## [1.75.0] - 2026-11-27

### Changed
- Dialogs, side sheets, phone drawers, menus, pop-ups and tooltips use the new design system, with rounded panels and the same depth in both appearances; dialogs, sheets and drawers dim the page behind them. Phone drawers can be swiped down to close and stay above the on-screen keyboard.
- Close buttons are named in the language in use.

### Fixed
- While a full-screen chart or a holding's details are open, the page behind can no longer take keyboard focus or be reached by screen readers.
- Escape closes the innermost layer first: an open list before its dialog, the security finder before the research list, and a chart's actions menu before the chart. Focus returns to the control that opened each layer.
- Tooltips stay open while the pointer moves onto them, are announced once and close with Escape. Help readings open with a tap on touch screens and scroll with the keyboard when long.
- An ETF's data basis, a fund's provenance and holding flags can be read with the keyboard and on touch screens, not only by hovering.
- The P&L help on desktop no longer covers the figure it explains.
- In the docked MaxAI panel, Tab moves on to the page while MaxAI checks its connection; in the narrow MaxAI overlay, focus stays inside.
- The chart actions menu works with the keyboard and closes with Escape or a click outside; copying a reading or exporting shows its result beside **More**.
- On touch screens, a MaxAI citation shows its source, and the **Underlying exposure** sheet shows a security's quote and quote time when available.

## [1.74.0] - 2026-11-27

### Changed
- Checkboxes, switches, segmented choices, tabs and progress bars use the new design system. Tabs and segmented choices show the selection with a sliding highlight, and every control is at least 44px tall on touch screens.
- In the desktop App, Settings sections use the same sliding highlight as the web interface.

### Fixed
- Tabs on Holdings, Returns, Review, Research and Settings each name the section they show, so screen readers announce it and keyboard users can move into it. On Returns and Settings, arrow keys move between tabs and Enter or Space opens one; on Review, only opening a tab adds a Back step, not moving across tabs.
- The selected tab stays marked in high-contrast mode.
- Tab strips too wide for the screen scroll with a visible scrollbar instead of fading out.

## [1.73.3] - 2026-11-27

### Fixed
- On phones, the Holdings summary no longer splits a loss across two lines with its minus sign alone on the first. A figure too wide to share the line moves to the next line whole.

## [1.73.2] - 2026-11-27

### Changed
- Icons across the web interface and the App use the Lucide set at 16, 18 and 20px with one stroke width, clear in both appearances. The MaxAI star and the Trading Max mark are unchanged.
- In the **More** menu on phones, the current page shows a check mark.

### Fixed
- Each destination in the side rail and the phone tab bar draws a single icon, and the current one keeps a contrast of at least 3:1 in both appearances.

## [1.73.1] - 2026-11-27

### Changed
- MaxAI's browser chat now uses AI SDK 7. The stream format is unchanged, so conversations, work steps, stopping, retrying and saved history behave as before.

## [1.73.0] - 2026-11-26

### Changed
- Buttons, icon buttons, close buttons, the copy button and text links use the new design system: rounded pill buttons with a cobalt fill for primary buttons, and outline, ghost, secondary and link styles for the rest. Buttons are 40px tall on desktop and at least 44px on touch screens; the compact 32px size is used only inside table rows. Deletions keep red text and an outline for the final confirmation only.
- A button that is working keeps its width and says what it is doing, such as **Saving…** or **Checking…**, instead of showing only a spinner. Keyboard focus shows one ring, only when you navigate with the keyboard.

### Fixed
- Touch targets reach 44px for the Overview market picker, Help buttons, dialog and drawer close buttons, password reveal buttons and the ETF price proxies disclosure. On the option chain, each contract side is one target instead of a button per figure.
- Password fields use 16px text on touch screens, so iPhone no longer zooms in when you tap them.
- On Markets → Global, **Retry** stays on one line when no contribution estimate is available.

## [1.72.0] - 2026-11-26

### Changed
- Sector and index heat maps, the world map, index constituent tiles and waterfall, sparklines, timeline legends, history coverage bars, percentile bands, the seasonality calendar and the analyst gauges draw from the same palette and 4px spacing as the rest of the page, with text no smaller than 12px. Heat colours blend in a perceptual colour space where the browser supports it, with matching fallbacks elsewhere.
- A tile too small for its label shows no label rather than overflowing; its full name and reading stay available on hover, focus and tap, and in the data table. Compact tiles name their reading as shown, followed by the exact figure when rounding changes it.

### Fixed
- Heat-map tiles and overview tiles show a solid focus outline, including in high-contrast mode.
- Arrow keys on a heat map move to the neighbouring tile by its edges, and scroll the page only when they do not move the selection.

## [1.71.0] - 2026-11-26

### Changed
- Every chart takes its colours, fonts and lines from the page's own palette through one theme layer: muted 12px axis labels, faint horizontal grid lines only, a 2px primary line and 6px hover dots. Cobalt marks only a chart's own primary line; comparisons are neutral, and red and green mean only a fall or a rise.
- Chart readings use the same card as the page's other pop-ups, in both appearances. Switching between dark and light keeps a chart's zoomed range.
- An exported chart PNG uses the appearance on screen.

### Fixed
- On a touch screen, tapping a point on the decision timeline in Review pins its reading in a closable strip above the chart, announced once to screen readers, while still opening the decision. On a phone the strip stays in view below the top bar as the page scrolls. When two securities sold the same day share a ticker, the reading stays with the one tapped after the review refreshes.
- The arrow keys on the decision timeline step only through decisions whose series is shown in the legend.
- On the seasonality chart, the latest year's benchmark path is drawn in the neutral comparison colour, and each benchmark year has a line pattern of its own, so no two paths look alike in either appearance.

## [1.70.0] - 2026-11-26

### Changed
- A new neutral palette across every page: near-black and charcoal surfaces in dark, near-white in light, with no blue-tinted greys. Cobalt now marks only actions, links, keyboard focus and a chart's one primary line; the current navigation item and selected tabs and segments use a neutral highlight. Charts, heat maps and allocation colours draw from the same palette, and text meets WCAG AA contrast in both appearances.
- The web interface opens in dark appearance by default. Light and System remain in Settings, and an appearance you chose before is kept. The desktop App continues to follow macOS.
- The browser's colour scheme, theme colour, scrollbars and native controls, and the installed web app's launch colours follow the appearance in use.

### Fixed
- Text fields, switches and checkboxes have visible boundaries against their panels, and placeholder text is readable in both appearances.
- The number on a selected key moment in a price chart is readable in dark appearance.
- Job and connection states no longer use the profit and loss colours. **Delete all conversations** is styled as a deletion rather than a primary action.

## [1.69.2] - 2026-11-24

### Changed
- The web interface now manages light, dark and system appearance itself rather than through Mantine, and its layout helpers, viewport breakpoints and browser hooks are project code defined in one place. Nothing changes on screen: 576 views across both languages, both themes, desktop, phone and the App window render identically, and your saved appearance carries over. With browser storage blocked, the first paint still follows the system's dark or light setting.

## [1.69.1] - 2026-11-24

### Fixed
- Security news updates again. Yahoo retired the headline endpoint Trading Max used on 23 November, so every news refresh failed and Data status reported the news sources as failed. News now comes from Yahoo's current ticker feed, London listings from its UK feed. A rate-limit response pauses all Yahoo requests for the shared cooldown, and a missing or malformed feed still counts as a failure rather than as no news.

## [1.69.0] - 2026-11-24

### Added
- Each MaxAI question records what was on screen when it was asked: page, account, period, security and the selected row, decision, event or reading, together with the data publication it was read from. A compact label on the question shows it, and it is kept in the conversation history.
- Tool steps appear while MaxAI works and fold into **Work steps** when the answer is ready.

### Changed
- Stopping an answer leaves it marked as stopped, keeps what you typed, and ignores anything that arrives afterwards. **Retry** asks again with the same context and the same data publication. When that publication is no longer kept, MaxAI says so and offers to ask again with current data as a new question.
- Typed questions follow the current selection: a closed drawer or deselected row is no longer sent, and on Review a visible decision takes precedence over the opening card. After **Ask MaxAI** on a reading, follow-up questions on the same page keep that reading until you dismiss it, choose another, or leave the page. Ordinary questions on Markets and on index charts use the page itself.
- A failed retry no longer erases the verified part of a stopped answer, and a reply that cannot be verified offers **Retry**. Error messages follow the service's error code.

## [1.68.3] - 2026-11-24

### Fixed
- The ten-minute valuation collection keeps running while a full reconciliation waits for Trading 212 history exports. Live and intraday collection now run on their own worker lane, which shares the Trading 212 rate limit with the other lanes, so a 40-minute export no longer leaves gaps in the day's valuation points. Reconciliation results and live points published meanwhile are both kept.
- A trade that live collection sees while a reconciliation is already running gets its own follow-up reconciliation, which survives restarts and is retried after a failure.
- Publication is recoverable: a worker that stops between publishing a snapshot and recording it finishes the same run on restart instead of publishing older data again, and a late cancellation no longer discards a published run.
- The desktop App's local workspace uses the same lanes and still stops within its quit deadline.

## [1.68.2] - 2026-11-24

### Changed
- The web interface now builds with Tailwind CSS v4 and a pinned shadcn/ui toolchain (Base UI, Lucide) alongside its current components, ready for a page-by-page migration. Nothing changes on screen: 576 views across both languages, both themes, desktop, phone and the App window render identically. Global styles keep their order through cascade layers, and the architecture check stops new code from adding Mantine or Phosphor imports.

## [1.68.1] - 2026-11-24

### Fixed
- Settings keeps unsaved edits to Preferences and Model assignment when you switch tabs, and still warns before you leave. A save reports success only for the revision it committed. A change made elsewhere in the meantime is no longer overwritten; the save reports a conflict instead. Preferences shows the language currently in use.
- A research note survives closing its editor or pressing Escape, per company and note, until you save or discard it. Fields stay read-only while a save runs. When the note changed elsewhere, the editor offers Load latest or Keep my version.
- Data status no longer shows a healthy headline while an update, news or calendar source has failed. A failed update stays visible through later retries until its scope succeeds again. An unavailable history check reads as unavailable rather than empty. Screen readers hear only status changes, Check now keeps focus, and long diagnostics wrap.
- Show all on Look-through no longer freezes the page with thousands of companies. Rows appear in batches in one list, and printing includes every row.
- VOO, QQQ and VT each have their own colour and dash pattern on Returns, in the chart, legend and reading card, including in forced-colours mode.
- Stopping a MaxAI answer restores the question and its reading card as an unsent draft, and a retry keeps the context it was asked in even after you move to another page. The MaxAI button meets the 44-pixel touch size on landscape phones.

### Changed
- The jobs API reports the latest finished job for each scope, and preference updates accept an expected revision.

## [1.68.0] - 2026-11-24

### Changed
- The macOS App now needs macOS 13.3 or later, whose built-in WebKit matches Safari 16.4. The web interface targets Safari and iOS Safari 16.4 and later and the two latest versions of Chrome and Firefox. Earlier releases already relied on features that macOS 13.0–13.2 cannot run.
- Installed Apps on every macOS version still find and verify this release. On macOS 13.0–13.2 the updater declines to install it, and those Macs keep their current version. The download panel shows the minimum macOS each release needs.

## [1.67.9] - 2026-11-23

### Fixed
- Review never shows another account's figures under the selected account. While a newly selected account loads, the page waits for it instead of keeping the previous account's numbers.
- A decision on Review keeps the comparison window it was opened with. Links from the recent record and the rankings, timeline picks, Back, reload, new tabs and letting the decision go all keep the same window, so an amount no longer flips between its 20-session and to-date figures.
- Overview shows a read failure with Retry instead of "no holdings yet" when the dashboard cannot be read, keeps a timeout's status, and hides the data time it does not know. A transient failure in an enrolled desktop workspace no longer reopens first-time setup. With one account selected, the daily brief says that it covers all investment accounts.
- The holdings preview takes its price and time from the row it opens from, so the same fund held in Invest and Stocks ISA, or read from an earlier publication, shows its own quote. Look-through names its all-accounts scope, and returning to direct holdings restores the selected account.
- The desktop App shows the demo data label under its native title bar.

## [1.67.8] - 2026-11-23

### Security
- The web proxy refuses writes that a browser marks as coming from another site, before it attaches its own authorization. A site visited while connected to the tailnet can no longer change settings, conversations or imports through the owner's browser. Writes must also declare the expected content type.
- Company logos are served only as checked raster images. The proxy asks the logo provider for PNG, follows only known redirect hosts, limits the size, verifies the image bytes, and falls back to the ticker monogram otherwise.
- Every page and API response carries a Content Security Policy, frame protection, a referrer policy and nosniff.

## [1.67.7] - 2026-11-23

### Fixed
- Research data, index search in ⌘K and MaxAI work again in the macOS App on systems whose WebKit predates Safari 17.4. Requests now combine their cancellation and timeout without `AbortSignal.any`, and a valuation draft stream is cancelled once it ends.
- Research pages load in the App on WebKit older than Safari 16.4. Two sentence-splitting expressions no longer use regex lookbehind, which those versions cannot parse.
- Pressing Enter to confirm a Chinese input candidate no longer sends an unfinished MaxAI message or opens a ⌘K result in Safari and the App. Escape and keyboard shortcuts ignore that keystroke too.

## [1.67.6] - 2026-11-23

### Fixed
- The desktop App's Data status window opens again. It returned a server error since MaxAI joined the page, because the App's management windows have no MaxAI workspace. The window now opens normally there without MaxAI's diagnosis entries, and the handoff to it after a CFD import works again.

## [1.67.5] - 2026-11-23

### Fixed
- A full account refresh no longer fails after waiting for slow Trading 212 history exports. It syncs one account after the other, so a long export could leave the two account snapshots more than ten minutes apart, or behind the live values collected meanwhile; the refresh then discarded everything and deposits, withdrawals and trades stayed 出入金待核对 until a later attempt. The refresh now publishes its reconciled accounts without adding that one value point, which the ten-minute collection supplies, and records why. Live collection still rejects such snapshots.

## [1.67.4] - 2026-11-23

### Fixed
- A deposit or withdrawal no longer leaves Overview and Performance at 出入金待核对 until the next full broker reconciliation, which took six minutes or more after the ten-minute value noticed it. When holdings are unchanged and new deposits, withdrawals or transfers in Trading 212's cash history explain the whole change in cash to the penny, the next ten-minute value records them at once. Interest, fees, currency conversions, trades and any other difference still wait for the full reconciliation, which follows and replaces the live record.

## [1.67.3] - 2026-11-22

### Fixed
- Adding Trading Max to a phone home screen shows the Trading Max icon. iOS gets a 180 px touch icon (it ignores SVG icons) and the home-screen title Trading Max; the web app manifest adds 192 px, 512 px and maskable PNG icons for Android and desktop installs.

## [1.67.2] - 2026-11-20

### Fixed
- On Research, Price & technicals, opening the MaxAI sidebar narrows the price chart, its chart-type switch and Full chart with the page; they no longer slide under the technical score and the sidebar.
- MaxAI readings and replies write dates as the rest of the workspace does (18 Nov, 11月18日) instead of ISO dates, and so does a review decision's title. A look-through reading opened from a citation names its sector or country in the interface language.
- The Review settings link and the message asking you to enable MaxAI call it MaxAI instead of the assistant.
- Muted text and Mantine controls take the workspace colours in both appearances. Muted text in light mode rises from 3.3:1 to 6.3:1 contrast.
- On phones, search names pages as the bottom bar does, such as 总览, 持仓 and 复盘.
- The account selector on Overview, Holdings and Performance shows All investment accounts in full in English.
- A holding's broker snapshot time on phones is 12px instead of 10px.
- The smallest market on the Overview world map stays inside the map, and the reading opened from Why on Data status has its overlay shadow in light mode.

## [1.67.1] - 2026-11-18

### Added
- With MaxAI enabled in the Chinese interface, the Business panel on Research Overview offers a Chinese summary (中文摘要) of the company's English description. Each line restates one of its sentences and cites it as a disclosure, without adding anything; its quantities must match the sentence exactly. Following a citation opens the description at that sentence. The summary is written only when opened and kept until the description changes.

## [1.67.0] - 2026-11-18

### Added
- Optional notices of new evidence for saved valuation models, off until turned on under Settings, Update schedule. A dot in the research list, beside See new evidence and in the journal's model versions marks a model whose statements have a newer period or a restatement, or whose consensus has moved a full step since it was saved. Each piece of evidence is announced once, and opening See new evidence settles it. Notices are computed on this machine and never draft, contact a model or save.
- Review links a selected decision to the valuation model saved by the end of that day.

## [1.66.0] - 2026-11-18

### Added
- A saved valuation model offers See new evidence under Adjust assumptions. It shows how each scenario value moved from the saved version to the current proposal in three parts: the new financial base from the latest statements, the current price and exchange rate, and changed assumptions. A restated figure of the saved period, statements that disagree with each other and revised consensus are listed beside it. The review works without MaxAI and saves nothing.
- Lock an assumption beside its field to keep it as saved. Locks are saved with the model version, and MaxAI drafts never propose a locked field.

### Changed
- With a saved model, MaxAI drafts start from the saved assumptions and propose only the fields that the evidence supports changing.

## [1.65.1] - 2026-11-18

### Fixed
- Trailing P/E no longer charts multiples that measure earnings near zero or at the wrong scale. A multiple above 400× or below 1×, or a new EPS reading that opens more than five times away from the previous close's multiple, is a gap marked Not meaningful and stays out of the band and rank. Readings above 400× or after a jump name their reason, which the chart's help explains. A filing that tagged its per-share values in thousands is ignored, so it no longer distorts the following year's trailing EPS.
- Valuation at disclosure shows one line instead of empty axes and a range of dashes when no filing has a multiple.
- The scenario model shows where its assumptions come from, such as the sector template, beside Adjust assumptions.
- Price history through is highlighted only when the history misses more than one of the exchange's trading sessions.
- Earnings times show in your display time zone, London by default, instead of a GMT offset. Expectations & events and Valuation write dates the same way, and the NTM P/E axis names the month and, where needed, the year.

## [1.65.0] - 2026-11-18

### Added
- With MaxAI enabled, Research Overview can open a reading of your position in the selected security, and Price & technicals numbers up to three event-backed price moves on the chart. Each reading follows the subsequent sessions, and follow-ups keep the selected moment. Position readings identify the return basis and the matched market and sector comparison dates. Citations reopen the recorded publication and disclose expiry.
- Financials & business and Estimates & events open with a dated earnings brief that names verified consensus changes. Consented workspaces write it in the background when a held or research-list company reports results or its estimates change.

### Changed
- Per-share valuations tell Nasdaq's listing tiers apart. A catalogue entry under Nasdaq's general market code still applies to the quoted tier. Saved valuations that recorded only the general code are checked again against their own publication, even when the quote names only Nasdaq. They stay unavailable if that publication lists the security on two tiers or in two catalogue entries, or holds no share-class evidence.

### Fixed
- Research keeps unverified listing prices off the chart and shows the reason in place. Keyboard follow-ups move focus to the composer.

## [1.64.2] - 2026-11-18

### Changed
- Research has one search: the magnifier at the top of every page. For a name outside the research list, Search offers **Find in all securities**, which opens the research finder.
- Rating history shows one compact bar per month in the same neutral scale as the consensus gauge. Estimate revision charts span at least 4% of the estimate, so a small revision looks small.

### Fixed
- On Research, the arrow keys, Home and End move between views without opening them; Enter or Space opens the view in focus. Passing over a view no longer loads it or adds a history entry, and each view names the panel it shows.
- Research writes each figure one way. Revenue estimates carry their currency instead of a separate currency label, beats and misses in tables are signed and coloured as in the chart readings, the 90-day estimate change is coloured, and percentiles read P0–P100. The P/E chart's labels use the standard font.

## [1.64.1] - 2026-11-18

### Added
- A “?” beside Review’s 20 trading days / To date switch explains what each buy or sell is compared with, how both windows are measured, why decisions without a result yet sit as hollow points at zero on the timeline, and that amounts under Recently always read to date.

## [1.64.0] - 2026-11-18

### Changed
- Price & technical shows the price chart, technical score and technical diagnosis on one surface, divided by hairlines. The score sits beside the chart and the diagnosis spans the surface below them; on narrow screens they follow each other.
- The floating research section index is frosted glass: the reading shows softly blurred through it, and its text stays faint until you point at it.

## [1.63.3] - 2026-11-18

### Fixed
- The floating research section index has a solid background, so the reading no longer shows through it.

## [1.63.2] - 2026-11-18

### Changed
- On wide screens, the research section index opens as a floating panel above the reading, which keeps its full width. Its text stays faint until you point at it. Pin it to give it its own column. Trading Max remembers both choices.

## [1.63.1] - 2026-11-18

### Changed
- On wide screens, the research section index starts closed so the reading uses the full width. The button at the top right opens it, and Trading Max remembers your choice. Phones keep the index as a strip at the top.

## [1.63.0] - 2026-11-18

### Changed
- Research reads Price & technical and Financials & business as one page with the same section index as Expectations & events. The chart, diagnosis and seasonality follow each other, as do operating analysis, each statement, segments, ownership and dividends, and every reported row. Seasonality and every reported row load as you approach them, and existing links open the same section.

## [1.62.0] - 2026-11-18

### Added
- With MaxAI enabled, select a look-through allocation, performance range or market sector for a sourced reading. Citations reopen the selected object and publication while available. Daily attribution identifies its observed intervals and largest move. Global map cards explain the selected market, and Data status can explain a failed update or stale snapshot.

### Fixed
- Holdings citations keep the dated benchmark weight. Money, Returns and Risk reopen the cited publication and interval. Archived Holdings shows the broker’s GBP amounts. An individual Money account keeps its carried balance on the same published dates after archiving. Its chart and exact rows still open if another account’s ledger is missing. Both become unavailable when the publication expires. Position prices keep their own observation time when a newer broker balance arrives. An undated quote shows “Time unavailable” in Holdings and MaxAI replies. Risk keeps the cited account’s drawdown peak. When updated data loses an endpoint, the phone reading announces the missing interval and returns focus to the range control on dismissal. If Read range disappears, focus returns to the Risk profile tab.

## [1.61.0] - 2026-11-18

### Added
- Review can expand each recorded buy or sell into its dated evidence, subsequent return and hindsight timing gap. A trading habits brief filters the timeline and journal by pre-earnings buys, same-day basket purchases or large falls without a trade. Both horizons use the selected account’s records.

### Fixed
- Broker citations open the decision for the fill’s UTC ledger day, including when the reader’s time zone shows a different date.
- Saved Review citations keep the selected horizon and habit with MaxAI off. Earnings and analyst citations reopen the recorded event or show that it is unavailable. Opening a habit citation on a phone closes the sheet. Clearing the filter returns keyboard focus to the timeline, including when it has to load the current account data.
- Review keeps the provider’s quote currency when FX is missing, measures hindsight against observed GBP closes and excludes headlines on the UTC trade day. Basket counts include net buys with missing settlement. Habits follow-ups can compare both horizons. Briefs from older publications show only the habits those records cover.
- When a consented provider is unavailable, Review links directly to MaxAI settings.

## [1.60.0] - 2026-11-18

### Added
- The read-only assistant can rank daily returns, split held-share gains between price and currency, compare dated look-through exposure, and inspect hindsight decision timing, trading habits and event-backed price moves. Key moments include dated dividend records and headlines for the chart’s listing. A headline published after the exchange closes goes with the next session.
- Holdings can show the currency effect on an Invest or Stocks ISA position when the broker supplies its native purchase cost and current valuation. Exposure history begins with the next dated look-through.

### Fixed
- Valuation summaries, worksheets, saved models and comparisons show pence-denominated values in pounds.
- Historical P/E labels the archived price currency without assigning it to vendor EPS of unverified unit. Valuation fallback quotes keep each ticker's own observation date.
- Research headers show a fallback close with its own currency and date. London pence appear in pounds in price previews, chart readings, technical figures and alert messages.
- Research keeps the price, currency and observation date of an archived quote together. Index charts keep the selected zoom when constituent and holdings data arrives.
- London chart prices, dividends and trade markers retain their supported pound or pence units. Verified London history, news and earnings dates remain available across older ticker spellings. GBP benchmarks wait for both the ETF and currency close on days when both trade.
- Research charts and MaxAI key moments show a broker fill on its traded listing. Bare CSV tickers and older trades share one daily marker when the snapshot identifies one matching listing. Expanding a day shows archived quantities and order counts alongside itemised fills. Average execution prices use the displayed chart’s currency when the recorded rates support conversion.
- Live alerts compare prices and thresholds in the same unit, including London prices quoted in pence. Decision review and research history check the listing before using archived prices.
- Research charts, their technical readings and the assistant’s dated events follow the same listing. Conflicting provider symbols or venues withhold the affected reading. Distributions on the chart can qualify as key moments. Timed headlines follow the published closing auction for their listing. A headline published while the auction can still close at random is marked on that session.
- Settings panels and the MaxAI consent dialog open with their text at full contrast.
- The first day of a chart range can qualify as a key moment when the previous session’s close is available.
- Each assistant follow-up gets its own request, token and tool allowance while keeping the conversation history.

## [1.59.0] - 2026-11-18

### Added
- With MaxAI enabled, choose Draft under Adjust assumptions to see suggested changes for the selected valuation model. Review each change and its sources, accept or reject it, and see how the scenario value changes. Choose Save model version to keep the result. If the price, exchange rate, share count, statements or parent model change, the desk asks you to review the draft again.

## [1.58.0] - 2026-11-18

### Added
- Open MaxAI from the workspace bar or press ⌘J. Conversations follow you between pages, and follow-up questions keep the original account, period and security. The sidebar sits beside the page on wide screens and fills the screen on phones. Opening it while MaxAI is off shows where to enable it in Settings.
- Replies cite the records behind figures, dates and data freshness. You can reopen the original Returns comparison, Broker decision, earnings or dividend record while its publication is retained. Expired records show an unavailable message. Screen readers announce sources, and keyboard users can move through saved conversations.
- Closing the sidebar or losing the model connection temporarily preserves your unsent message. You can keep typing during a background connection check and send once MaxAI is ready again.
- Overview has collapsible daily and weekly portfolio briefs covering performance, trades and upcoming events. Scheduled briefs include dated official releases in your display time zone. With background writing enabled, daily briefs are prepared after full updates and the weekly brief after 02:00 on Saturday in London.

## [1.57.2] - 2026-11-18

### Fixed
- The public release check recognises the upcoming-events API route as source code.

## [1.57.1] - 2026-11-18

### Changed
- Live and saved valuation readings explain when negative equity value reaches the zero floor. When a listing lacks a verified share unit or depositary receipt ratio, the Research Desk identifies the missing input.

## [1.57.0] - 2026-11-18

### Changed
- The Research Desk values banks and insurers from common book value and residual income, trading platforms from earnings, and other companies from equity cash flow. Choose the model in the desk and inspect its period, currency and share basis. A missing quarter falls back to an earlier complete year of statements. Cash-flow and earnings models with reported zero revenue show the year-five revenue implied by price.
- Valuations fall for the eleven cash-burning companies previously modelled from a zero starting margin. Their actual losses now enter the forecast and financing beyond available cash dilutes later returns.
- Per-share valuations check the quoted symbol and exchange before using a catalog share type. Shell’s New York valuation uses two ordinary shares per ADS, and its London valuation uses one ordinary share.
- A saved model can serve as the overview baseline. Model upside uses its five-year base value and the batch price. Clearing the baseline restores the automatic reading.

## [1.56.0] - 2026-11-18

### Changed
- Valuation now opens with trailing P/E, price-implied growth and the base scenario, followed by historical multiples, the editable model, sensitivity and the worksheet.
- Estimates & events opens with ratings and targets on the 12-month price chart. Targets use the chart currency and account for share splits. Targets beyond the split history stay available by date at their announced amounts. The chart plots targets on the share basis of its latest close, and the upside uses the verified basis of the target and quote. Estimates, earnings dates and institutional actions follow on the same page. Both lenses have a section index, and phones show forecasts and events as labelled values.

## [1.55.0] - 2026-11-18

### Added
- The assistant can look up dated headlines, earnings estimates and results, rating changes, dividends, filings and your own trades in a saved data version.
- The upcoming-events API and assistant tool show official macro releases across six markets alongside portfolio and research earnings, dividends and exchange closures. Exact times follow your time zone. Day- and month-only announcements retain the publisher’s precision.
- Data status shows the freshness of security news and official calendars, including the publisher and last attempt when an update fails.

## [1.54.0] - 2026-11-18

### Added
- Settings now has a MaxAI section. Choose a connected model, test its tool calls and review which data the provider receives before enabling it. Background brief writing and sharing saved valuation assumptions each have their own switch.
- Turning MaxAI off or withdrawing consent stops active replies. Local conversations can be deleted separately. Existing users must accept the updated disclosure to enable MaxAI again, and changing the provider or local endpoint requires fresh consent.

## [1.53.1] - 2026-11-18

### Security
- The web dependency audit accepts the picomatch advisory in development tooling until 18 December 2026. Affected production dependencies still block releases.

## [1.53.0] - 2026-11-17

### Changed
- Review is one page for every account. The switch beside its title chooses all accounts, Invest, Stocks ISA or CFD, and earlier links to an account's review open it in that account.
- Review leads with what buys, sells and same-day round trips did, then plots every decision on one timeline; picking a point opens that decision in its account. The decisions that helped and cost the most follow side by side, buys and sells together.
- A recent record replaces the separate recent decisions, no-trade and trade side-effect panels: each day's trades in an account form one entry, with any share their fills moved by a percentage point or more, beside holdings that moved while nothing was done, weight drifts and cash held.
- One account's review adds its attribution, trade quality, behaviour, strategy risk, phases and ending risk below; same-day round trips and the best close while held are under Trade quality.

## [1.52.2] - 2026-11-17

### Fixed
- The decision review timeline draws every buy and sell as its own point again, each with its own reading. Since 1.48.0, days with more than one decision were drawn as numbered boxes that covered the chart of an active account, with a note and a list of those days beneath it.

### Removed
- The AI review card on an account's decision review.

## [1.52.1] - 2026-11-16

### Changed
- Next.js compresses data responses once, with gzip, in place of the workspace's own Brotli step, which the updated Next.js would otherwise have compressed a second time. Large chart histories are up to about a fifth larger to download.

### Security
- Update Next.js and its ESLint configuration from 16.4.3 to 16.4.6 for GHSA-mfr8-8qww-v76h, an information-disclosure advisory in a cache path the workspace does not use. The desktop App bundles the same update.
- Update the development-only typescript-eslint tooling to 8.73.0, which brings minimatch 11.0.9 for GHSA-g3hv-75wg-m249. The dependency audit now reports no advisories.

## [1.52.0] - 2026-11-16

### Changed
- The desktop App is called Trading Max in the menu bar, its About and update windows, and a new download installs Trading Max.app. An App that updates itself keeps its current file name until you rename it in Finder; its data, saved connections and Keychain items stay as they are.
- The App's status messages and guides no longer call it a preview; a stopped workspace service reads "The local service stopped".

## [1.51.0] - 2026-11-16

### Changed
- Every chart reading is one card: the time, one leading figure in gain or loss colour, at most three supporting rows keyed to their lines, and candles led by the close and its change from the previous close. Source, cadence and extended-hours notes moved to each panel's help and exact records, so readings no longer repeat them.
- On desktop the card follows the cursor along the top of the chart, with a dot on each line. On phones the reading appears as a strip while you tap or drag, and help opens as a bottom sheet. Escape closes any reading, and screen readers hear the figures without the source.
- Hover cards, tooltips, help and map inspection cards share one style and timing; every one closes with Escape and opens from the keyboard.
- Research is called Research everywhere and covers stocks, ETFs and indices. Search opens from a magnifier with a single field, indices join the research list, and ⌘K finds them.
- Names are consistent across the app and the desktop App, including account value, period net P&L, unrealised P&L, net deposits, weight, technical score, sector and industry, Data status and Settings, in British English. The phone dock reads Home, Holdings, Returns, Markets, Research and Review, and page titles read "{Page} · Trading Max".
- The desktop App's menus, messages and welcome screens follow the App language.

### Fixed
- Company comparison lines, legend and reading dots use the same colours, research charts no longer show ISO timestamps or unnamed series, EPS revisions keep the third decimal when it differs, and the seasonality path can be read on any date.
- Tapping Japan on the phone world map opens Japan, and hover cards show the same broker price as their row.

## [1.50.2] - 2026-11-16

### Fixed
- The technical diagnosis in Research spans the chart column again instead of shrinking to a narrow strip beside empty space.

## [1.50.1] - 2026-11-16

### Fixed
- Chart readings open as a popup beside the cursor again instead of a line fixed above each chart. Pointer, touch and keyboard selection work as before, and screen readers still announce each reading.
- Company-name search verifies US depositary receipts and other listings whose provider name is abbreviated or carries its listing form, so a foreign company searched by its Chinese name finds its US ticker. A search written only in Chinese characters no longer waits on, or fails with, a name lookup that cannot match it.

## [1.50.0] - 2026-11-16

### Added
- An assistant API, off by default and without an interface yet, answers read-only questions about the current snapshot and cites the evidence behind each figure. Settings can store its model route, reasoning effort and consent, and connect OpenRouter, Ollama or LM Studio for it. Its connection test requires a working tool call.

### Changed
- Research model requests run through Pydantic AI's provider SDKs in Python. Prompts, limits, JSON handling and error codes are unchanged, earlier research is reused, and ChatGPT sign-in still uses its device code.
- The Index & tracking view explains when a fund has no comparable daily NAV and index history. HEMC keeps its one-year factsheet reading, and EQGB keeps separate GBP NAV and USD index views.
- The English company description in Research is marked as English for screen readers and line breaking.

### Fixed
- The backend wheel and source archive include the database migrations, so a package-only setup creates every table.

## [1.49.2] - 2026-11-15

### Changed
- Markets index cards open the index's chart, and the chart's title row holds the single link to the index's research page instead of a link under every card. The ticker and currency moved into the chart's help.

### Fixed
- Fund logos are looked up by ISIN, so London-listed funds show their issuer's mark and a fund no longer borrows the logo of a company that shares its ticker.
- Fund evidence help shows dates and fetch times in your time zone and no longer reads out full source links; each source stays linked on the fund's research page.

## [1.49.1] - 2026-11-15

### Fixed
- Localize the desktop connection-loss notice, make it readable by assistive technology, and offer in-place reconnection that keeps the workspace open.
- Give the last workspace priority at startup, help locate workspaces on disconnected disks, and show installed and available App versions side by side.

## [1.49.0] - 2026-11-15

### Added

- Open indices directly in Research with price history, constituents and grouped tracking funds, and see matching portfolio exposure without sharing it in the link.
- Compare up to three matching index series and explore log scale, drawdown, rolling volatility, constituent breadth and contribution.
- Open registered US ETF peers and other verified securities in read-only research before adding them to the research list.
- Chart daily ETF tracking difference and rolling tracking error. Show premium or discount separately when market price and NAV have verified matching timestamps.
- Record exact share-class benchmark identities and import daily issuer NAV and benchmark returns for supported funds, with currency and hedge checks.
- Archive dated index valuation snapshots separately by source, including covered-weight estimates from SEC filings and issuer holdings.
- Optionally connect EODHD for native daily history on TOPIX, Hang Seng TECH, CSI 300 and KOSPI 200.
- Price charts can show account trades, earnings, dividends and splits in an event track, grouped by day. New trade records retain the original settlement amount and currency.
- Main charts show a fixed reading above the plot, with one shared selection for pointer, touch and keyboard and a count when observations are sparse.
- Portfolio and index drawdowns show the peak, trough and observed recovery, or explain when a data gap prevents confirming recovery.
- Portfolio return heat grids show monthly, quarterly and annual TWR with partial coverage identified. Select a period to inspect that date range in the main chart.
- Quarterly analyst readings show reported EPS, estimates and their difference. Historical firm targets and forward target snapshots are shown separately.
- Main charts support fullscreen inspection and local CSV and PNG export. Copy the current reading from the chart menu.

### Changed

- Research now opens a fixed three-month candlestick preview and uses candlesticks by default in Technicals. The full chart groups advanced controls, and the price chart stays beside the technical score at desktop app widths.
- The P/E history section stays visible when its archive or sample is insufficient and explains why. Its percentile band supports quartiles, a median and an optional mean and standard deviation view.
- Dense time series retain peaks, troughs and gap boundaries while reducing the number of points drawn. Readouts and exports continue to use original observations.

### Fixed

- Portfolio week and month timelines fold the London weekend from Saturday 02:00 through Sunday 22:00 across clock changes. Index one-day history is labeled as five-minute data.
- Preserve the first S&P 500 daily observation in the full history and disclose the actual frequency when a provider returns coarser data.
- Explain why held securities stay in research in the manage menu.

## [1.48.0] - 2026-11-15

### Changed
- On phones, the overview leads with the period's move and its two largest drivers, followed by the portfolio value and balances. An earlier session is named by its date instead of reading as today.
- Separate official market indices from ETF price proxies and show complete index cards on phones.
- Lead holdings look-through with the top-three concentration and the share that could not be resolved to securities. Show the broker quote, cost, and weight first in position details.
- Group same-day trade decisions in the review timeline and show the history needed to review an empty account or CFD account.
- Give each connection a clear next step and place scheduled-update explanations in Data status.

### Fixed
- Keep compatible index comparisons when switching currency, and show each line’s return on the same currency and time basis.
- Date broker snapshot prices and market quote previews separately. Keep published snapshots distinct from the update job log and first-time setup.
- Explain missing sector and contribution data, link licensed index pages to labelled ETF proxies, show saved fund details while research updates, and date archived option chains.
- Keep the last index or research reading available during slow requests, and identify timeouts separately.

## [1.47.4] - 2026-11-14

### Changed
- Updated web dependencies, including Mantine 9.8.0, TanStack Query 5.107.1, React 19.3.1, Playwright 1.65.0, and Vitest 5.1.0.

## [1.47.3] - 2026-11-14

### Fixed

- Research headers show a fund's closing date and daily price change correctly, instead of the previous session's date or a near-zero change.

## [1.47.2] - 2026-11-14

### Fixed

- The global market card and Markets page name a closed global day by its date alone, instead of pairing it with a publication time from the next day.

## [1.47.1] - 2026-11-14

### Fixed

- The Overview net P&L chart keeps its time axis and lowest value label inside the chart on short ranges.

## [1.47.0] - 2026-11-13

### Added

- The Overview sector card can show any market, with the US as the default. Global sizes each market by its share of MSCI ACWI.
- China A on Markets, with CSI 300, SSE Composite, Shenzhen Component and ChiNext index cards and charts. The Overview and Markets maps colour China by the CSI 300 move.

### Changed

- Today’s change now sits under Period net P&L on the Overview, with the holdings that moved it most.
- Hovering a holding on Holdings and Look-through previews today’s price path.
- MSCI ACWI weights count iShares country funds toward the market each one holds.

### Fixed

- The global market card tells a missing quote apart from a closed market and says when kept quotes have not updated.

## [1.46.2] - 2026-11-13

### Fixed

- The Overview holdings table lists every holding again. Holdings beyond the largest eight now show their own rows and readings, and share the donut’s neutral segment.

## [1.46.1] - 2026-11-13

### Fixed

- The Overview holdings table now shows technical scores for funds; they were computed in research but left out of the overview.
- HSBC fund data cached before the factsheet parser update is read again on the next full refresh, so its tracking difference appears without waiting for the cache to expire.

## [1.46.0] - 2026-11-13

### Added

- With Alpaca connected, US sector boards use real-time IEX prices and SIP closes, US index breadth uses SIP history, and supported US ETFs use SIP price history.

### Changed

- US market quotes and account value reconstruction share one Alpaca request budget. Yahoo Finance still serves non-US listings, indices and currencies, and fills in whenever Alpaca cannot return a series.

## [1.45.0] - 2026-11-13

### Added

- UCITS ETFs link to issuer-verified US ETF references, labelled as tracking the same index or a similar one, with source links and verification dates.
- Fund research shows the option chain of the US reference ETF, with the underlying and USD prices clearly identified.

### Changed

- ETF research tabs follow the same order and layout as equity research.
- Daily reconciliation collects option chains for US reference ETFs, within the shared quote budget.

## [1.44.1] - 2026-11-13

### Fixed

- Asian index and sector quotes now use the matching session’s closing price when the daily candle is missing, so Korea’s closing move appears on the global map.
- Global market estimates keep recent quotes through restarts and data-provider limits, and the map tells a missing quote apart from a market that has not opened.
- S&P 500 and Nasdaq 100 breadth history resumes after temporary quote limits instead of restarting its backfill.

## [1.44.0] - 2026-11-13

### Added

- ETF research now shows a daily technical score and explains the trend, momentum, relative performance, and volume behind it.
- HSBC ETFs show one-year tracking difference from the fund and benchmark returns in their monthly factsheets.

### Changed

- The Overview holdings table and mobile list now show Technical and Tracking diff. for funds. Portfolio overlap remains available in fund research and holding details.

## [1.43.0] - 2026-11-13

### Added

- See how many holdings in supported index baskets are above their 50- and 200-day moving averages, with coverage shown for each reading.
- Put VIX in context with its latest close, five-year historical percentile, and typical range in volatility points.

### Changed

- Index details link to valuation sources, distinguish tracking ETF valuations from index valuations, and identify MSCI baskets used for Hang Seng and KOSPI.

## [1.42.0] - 2026-11-13

### Added

- Explore sector moves, breadth, and your look-through exposure in Taiwan, India, Canada, and Australia, with local index charts.
- Switch between trailing and next-twelve-month P/E in the valuation chart. Forward history starts with the first archived observation.
- See UK reporting fund status and effective dates from HMRC in ETF research.
- Compare verified ETF peers and see percentiles for metrics with comparable evidence.

### Changed

- Market boards share one quote request budget and give opening and closing prices priority.
- P/E charts show the latest multiple, its historical percentile when enough comparable observations exist, and the price, EPS, date, and source behind each reading.
- The ETF journal keeps observed benchmark changes with links to the issuer disclosures.

### Fixed

- India follows verified NSE and BSE holidays and special sessions, and flags dates outside the verified calendar.
- Trailing P/E breaks at filing changes and leaves gaps when earnings are not positive.

## [1.41.1] - 2026-11-13

### Fixed

- VanEck holdings load again, so SMGB look-through stays current.
- Look-through classifies holdings that an issuer leaves without a country or
  sector, using the same rules as direct holdings, instead of listing them as
  Unclassified.

## [1.41.0] - 2026-11-13

### Added

- Markets → Global has a Sectors view. The sector map shows how each MSCI
  World sector moved today, its contribution to the MSCI World move, and your
  look-through exposure.
- On phones, tap a sector to open its details. Going back returns you to the
  same place.

### Changed

- Markets opens on Global by default, with Regions and Sectors views. Links to
  a specific market still open that market.

### Fixed

- Funds you hold now open in Research with their fund views. You no longer
  need to add them to your watchlist first.

## [1.40.1] - 2026-11-13

### Fixed

- Look-through no longer lists whole funds as Unclassified when an issuer's
  country or sector breakdown is missing. Invesco breakdowns, including EQGB,
  load again, and a fund without one is classified from its holdings.

## [1.40.0] - 2026-11-13

### Added

- Markets → Europe now has a sector map based on MSCI Europe constituents,
  including the UK and Switzerland. It shows intraday moves, breadth, leaders,
  five-session ranks, and your look-through exposure.
- On phones, Europe opens as a ranked list. Tap a sector to open its details.

## [1.39.1] - 2026-11-13

### Fixed

- Investment Review now flags an untraded move only if it is at least 5% and
  at least 2.5 times the holding's daily volatility over the previous
  60 trading sessions. With too little history, the 5% threshold applies.
- Review shows at most three recent moves per holding.

## [1.39.0] - 2026-11-13

### Added

- The Global tab in Markets now groups global, developed, and emerging
  benchmarks.
- A world heat map and ranked list show each market's estimated contribution
  to the MSCI ACWI move. A separate row accounts for currency effects and
  markets outside the available coverage.
- Hover, focus, or tap a market to see its local move and trading status,
  or open the market for more detail.

### Changed

- Gains and losses have stronger contrast on coloured index cards.

## [1.38.1] - 2026-11-12

### Fixed

- Trading 212 account updates now handle cash waiting to be invested in a
  pie. It appears as cash without changing the account total.

## [1.38.0] - 2026-11-12

### Added

- Investment Review highlights large price moves without a trade, cash that
  stayed high, and changes in holding weights.
- Recent trades show the largest holding, cash share, and share of assets
  quoted in US dollars before and after the trade.

### Changed

- Investment Review opens with the latest buy and sell decisions. Its evidence
  is prepared during account refresh and saved with the account snapshot.

## [1.37.0] - 2026-11-12

### Changed

- The portfolio overview shows today's move beside the total value, with
  unrealised profit and loss and cash below.
- Money & P&L shows net profit and loss for the selected period first, then
  explains how opening value, net deposits, and profit or loss add up to the
  closing value.
- Returns compare against VOO by default. The comparison shows the dates
  both series cover and their difference in percentage points.
- Risk shows both current and maximum drawdown across the full available
  history.

### Fixed

- Money & P&L keeps the last complete figures visible when a refresh fails.

## [1.36.0] - 2026-11-12

### Added

- Market index charts now offer an All range with weekly history where
  available, reaching back to 1970.
- MSCI World ex USA, Emerging Markets, and Emerging Markets IMI now show
  history from one week to one year.

### Changed

- The Sectors tab is now called Markets (市场). Existing links still work.
- The one-week index chart now shows 30-minute points, and the one-month chart
  shows hourly points where intraday data is available.

### Fixed

- Weekend placeholders no longer break MSCI chart lines. Missing data during a
  trading session is still marked with a dotted line.
- Corrected the project contact address and the address sent with SEC requests
  to contact@engramai.co.

## [1.35.1] - 2026-11-12

### Fixed

- The FTSE All-World index card no longer shows another listing's price. No
  licensed index quote is configured, so the card shows none; the FTSE
  All-World ETF price card is unchanged.

## [1.35.0] - 2026-11-12

### Added

- Sectors opens with a row of market index cards. A card opens the index in the
  same tab, with a shareable link: 1D–5Y history in local currency or GBP,
  comparisons rebased to 100, drawdown and volatility, today's breadth and
  contributions where the constituents are known, and the tracking ETFs you
  hold. Research search opens indices too. Indices and sector boards load
  separately, and missing prices stay blank.
- Japanese sectors, built from the holdings of iShares MSCI Japan (IJPN), with
  Tokyo trading hours and the midday break. TOPIX is shown through the 1306.T
  ETF price and labelled as such. Markets beyond the first five move under
  More.

### Fixed

- Hong Kong sector moves are measured against the previous trading session's
  dated close.

## [1.34.2] - 2026-11-12

### Changed

- Holdings show 休市 (Closed) in place of a zero or dash for today's change
  when the listing's exchange had no trading session in the measured window.
  Moves caused by exchange rates still show as figures.

## [1.34.1] - 2026-11-12

### Changed

- The overview holdings table groups stocks and funds, each under its own
  column headings (technical score and model upside for stocks; tracking
  difference and overlap for funds), so cells hold figures only. Missing
  readings show a dash, and signals mark at most four holdings.
- Holding previews on the overview show today's move; the holdings page keeps
  its three-month chart.
- The overview's period P&L opens on 1D on every visit; a link that names a
  range still opens that range.
- The overview's period P&L drops its estimate legend and exact-records table;
  the help explains the dashed line, and Returns & Risk keeps the full detail.

## [1.34.0] - 2026-11-12

### Added

- The research desk gives ETFs six lenses: overview, price and technicals,
  index and tracking, holdings and overlap, peers, and journal. Tracking
  quality, trading cost and portfolio overlap lead the overview, and ETFs show
  no 0–100 technical score. Earlier ETF links still open.
- The holdings drawer shows an ETF's tracked index, ongoing charge,
  distribution policy, one-year tracking difference, portfolio overlap and
  published holdings without contacting the issuer; stocks show their next
  known earnings date.
- In the overview holdings table, ETFs show one-year tracking difference and
  portfolio overlap in place of the stock-only technical score and model
  upside. A signal dot appears when tracking lags by 0.50 pp or more, or when
  overlap reaches 50% with at least 90% coverage on both sides. These readings
  load after the table, so the overview does not wait for them.

### Changed

- The holdings table shows at most four signal dots in total, so each one
  still stands out.

### Fixed

- Issuer data for EQQQ, SWDA and EIMI keeps each share class separate, records
  missing distributions as missing, and converts pence prices once. Stale,
  failed and missing fund holdings are labelled as such.
- Returns & Risk and the Sectors empty state use headings in order, so screen
  readers can move through them.

## [1.33.1] - 2026-11-12

### Changed

- A newer web version loads on your next move to another page, never in the
  middle of an edit: unsaved drafts and saves in progress keep the current
  version until they finish.
- Reopening the dashboard shows the latest portfolio and research figures at
  once, each with its original data time, and refreshes them in the
  background. Only read-only figures from the past 24 hours are kept,
  separately for each connection or workspace; credentials and settings are
  never stored.

### Fixed

- Account review keeps its amounts on screen on phones; wide evidence tables
  scroll inside their own panel instead of widening the page.
- When Data Status fails to load, its retry checks again in place instead of
  reopening the same page.

## [1.33.0] - 2026-11-12

### Added

- The research desk charts daily trailing P/E for covered US stocks: diluted
  EPS from SEC filings, effective from the first close after each filing, with
  split-adjusted Yahoo closes. The chart shows the 25th–75th percentile band and
  median (or mean ±1σ), plus the latest value and its percentile. The yearly
  filing points remain.
- App Settings → General offers 中文 / English for the App's own pages.
  Simplified Chinese is the default, whatever the macOS language.

### Fixed

- The desktop welcome screen marks recent workspaces whose folders were removed
  as unavailable, and opening a removed folder no longer recreates it.

## [1.32.1] - 2026-11-12

### Changed

- Returns & Risk leads with period net P&L, then account value and net
  contributions, then drawdown, matching the figures above the chart.
- The lead colour in holdings allocation is blue slate; cobalt stays reserved
  for controls and selection.

### Fixed

- History legends list only the estimates and gaps actually drawn, and shaded
  areas stop at real gaps instead of bridging them.
- Trading 212 sync paces requests to the broker's documented limits, honours
  Retry-After and retries rate-limited cash history pages, so a sync started
  right after a failure no longer runs into "too many requests".
- Account value rebuilds reuse a confirmed market listing instead of
  downloading other listings again; London fallbacks still work.
- Unavailable Yahoo fundamentals are reported as missing instead of failing,
  and another share class is never substituted.
- The desktop demo's history covers whole weekdays, so its charts no longer
  show a gap every night.

### Added

- A read-only backend foundation for a future valuation agent: listing-scoped
  public evidence, citation checks and deterministic replay of the research
  desk's valuation. No visible change.

## [1.32.0] - 2026-11-12

### Added

- Pages refresh by themselves. While a page is open, Trading Max checks for a
  newly published snapshot about once a minute, and right away when you return
  to the window or reconnect. The page then updates in the background: the
  previous figures stay until matching new ones arrive, and numbers, charts and
  times change together. A chart you are reading and unsaved valuation edits are
  left alone. When two checks in a row fail, the existing "update failed · last
  success" note appears.

## [1.31.2] - 2026-11-12

### Fixed

- Account updates no longer fail after 1.31.1 counted uninvested pie cash
  that Trading 212 leaves out of the account total. Cash reserved for pending
  orders still counts; pie cash counts only when the total includes it. Daily
  values saved by 1.31.1 reconcile on the next update.

## [1.31.1] - 2026-11-11

### Fixed

- The first account sync no longer fails its balance check when Trading 212
  holds cash for pending orders or in pies. That cash now counts as account
  cash, so cash plus holdings matches the broker's account total.

## [1.31.0] - 2026-11-11

### Added

- The Trading 212 connection form explains how to create a read-only API key
  for each account and choose the matching account environment.

### Changed

- The desktop demo labels its synthetic data, shows the snapshot date, and
  includes ten holdings across Invest and Stocks ISA and a US sector board.
- The desktop welcome screen shows the app version and supports English and
  Simplified Chinese.

### Fixed

- Chart labels at the ends of the horizontal axis stay inside the plot in
  smaller windows, and the US sector empty message wraps more evenly.

## [1.30.2] - 2026-11-11

### Changed

- Holding details lead with market value, portfolio weight and gains or losses.
  UK pence quotes show in pounds beside the cost figures, with the original
  quote and conversion under Quote and calculation. Funds link to look-through
  exposure.

### Fixed

- Zero changes use neutral text instead of gain colours.

## [1.30.1] - 2026-11-11

### Changed

- The overview, holdings, returns, research and review use quieter loading
  placeholders. Returns keep the last complete figures and charts in view
  while a new period or account loads.

### Fixed

- Research no longer flashes a missing price while reading a quote. Charts
  update in place and respect the system's reduced motion preference.
- If a refresh fails, the last good readings stay visible with a retry beside
  the data time.

## [1.30.0] - 2026-11-11

### Changed

- Money & P&L leads with signed net profit or loss and shows how opening value,
  contributions and P&L add up to ending value.
- The taller P&L chart shows a zero line and clearer ticks. The drawdown chart
  marks the worst decline and shows when it recovered, if it did.
- The percentage view is now called “% of opening value”, because it divides
  the change by the opening value and is not an investment return.

## [1.29.4] - 2026-11-11

### Added

- Research now keeps a dated record of analysts' earnings estimates for held and
  watched securities, so forward P/E history can be charted later.

### Changed

- Scheduled research updates now cover every security held in Invest and Stocks
  ISA as well as the watchlist. The saved watchlist does not change.

## [1.29.3] - 2026-11-10

### Fixed

- The overview and other pages that load larger data work again in browsers.
  Since 1.29.1 they could fail to read their data and show an error instead.

## [1.29.2] - 2026-11-10

### Fixed

- Centred Chinese messages sit on their visual centre, even when they end in
  full-width punctuation.
- Chinese research and sector text has clearer spacing around Latin letters
  and digits. Short product names stay together across line breaks.

## [1.29.1] - 2026-11-10

### Fixed

- The overview now reports whether each holding is a fund, including after an
  intraday broker refresh. Funds continue to show no company research scores.
- The app closes old log files when logging is reconfigured.
- Updated the PDF reader used for fund documents to fix security issues.

## [1.29.0] - 2026-11-10

### Added

- The overview shows today's US sectors beside the period P&L chart. With a
  mouse, a map sizes each sector by index weight and colours it by the
  session's move; phones and touch screens get one block per sector, largest
  first, each large enough to tap. Every block opens its sector on the Sectors
  page.

### Changed

- The overview's holdings panel combines allocation and research: a donut of
  your largest holdings beside one table of weight, the latest session's move,
  unrealized P&L, technical score and model upside. Each row's dot keys its
  segment, and the remaining holdings share one row. Readings past their
  thresholds are marked on their cells for up to four holdings; the panel's
  help gives the thresholds. Funds show no research scores yet.
- The overview's attention list shows only data problems: failing updates and
  account data that stopped arriving. The Invest and ISA, allocation and
  research panels left the overview; account review keeps per-account figures.
- The dashboard API marks each holding the look-through treats as a fund
  (`isFund`), including a fund whose issuer holdings are unavailable or do not
  reconcile. The look-through records those positions as `fundPositions`.

### Fixed

- In the dark theme, sector colours stop at a slightly lower strength so their
  figures keep their contrast.
- Clicking a security's hover preview no longer opens the link beneath it.

## [1.28.2] - 2026-11-09

### Fixed

- A sector board left without official closing prices no longer stays that way
  when the service starts long after the market's close, as after a restart or
  an outage: the session is tried again a few times and settles once the
  closes arrive. A market whose stored board is from an earlier session is
  filled the same way.

## [1.28.1] - 2026-11-09

### Added

- The research desk's price chart offers YTD between 3M and 1Y without opening
  the full chart. On touch phones the seven ranges keep one row where seven
  44px cells fit and otherwise take rows of four and three.

## [1.28.0] - 2026-11-09

### Added

- A Sectors (板块) page shows how far each sector of one market has moved in
  the current session: US (S&P 500), UK (FTSE 100), Hong Kong (the HKEX-listed
  names of the MSCI AC Far East ex-Japan index) and Korea (MSCI Korea). A map
  sizes sectors by index weight, nests GICS industry groups inside them and
  colours both by the session's move; each sector carries its breadth and how
  many sessions in a row it has ranked in the top three. The selected sector
  shows its intraday line and high, up and down counts, leader, ranks over the
  last five sessions, your look-through exposure, and its industry groups and
  companies, with links into research. Phones get a ranked list that opens a
  sector as its own step.
- The US board can group by your research themes (three or more priced
  members) instead of GICS sectors.
- With Research automatic updates on, sector boards refresh every 10 minutes
  while each market is open and settle on official closing prices after the
  close. Constituents and weights come from iShares fund holdings; prices come
  from Yahoo Finance in batches of twenty symbols. A failed or incomplete
  refresh keeps the last board and is flagged beside its time; Data status
  lists the next sector update.

### Changed

- The mobile dock holds six pages. Its English labels are shorter so they fit
  a 320px phone: Home, Assets, Returns, Sectors, Stocks and Review.
- The Research automatic-update setting now also describes the sector
  refreshes it controls.
- The desktop App opens links to Sectors in its workspace window.

## [1.27.0] - 2026-11-06

### Changed

- Phones (narrower than 768px) use the Quiet Ledger rhythm: 24px between
  sections, 16px inside panels and 12px from a heading to its content. Body,
  table and list text is 13px, labels are 12px, and text uses three weights
  (400, 500, 600). Desktop, tablet and the desktop App window keep the 1.26.0
  spacing and type.
- On phones the overview shows floating P&L and cash side by side, with the
  account selector and data time on one row; a figure too long to share a row
  takes its own, and the portfolio value scales down on the narrowest phones.
  The research identity, the holdings summary and the settings connection
  cards drop their boxes. The overview chart, the research price chart and the
  review angles move up the first screen.
- Phone analytics metrics pair up while their figures fit; an estimated period
  P&L takes the whole row so its tag and help stay on one line.
- The phone account review keeps its account selector beside a short title and
  gives it the full row under a long one, so the account name is never cut.
- Phone controls reach 44px touch targets: selects, buttons, info buttons and
  estimate tags, the overview's attention and day-driver links, disclosure
  summaries and the update-schedule switches.

### Fixed

- On phones, the overview's day drivers, the analytics P&L tag and help, and
  the risk cards' review links no longer share hit areas with neighbouring
  controls.
- The phone analytics returns figure no longer runs past its column.

## [1.26.0] - 2026-11-05

### Changed

- A recent decision on the review index opens the account review on that
  decision. It leads the decisions panel with its effect (or 观察中 and the
  trading days so far), opens on 至今 while its 20-day window is incomplete,
  is ringed on the timeline, takes focus once on arrival and clears with one
  button. A link that no longer matches, or matches two securities, opens the
  normal review.
- The account review keeps its angle in the address (`reviewView`), so a
  refresh, Back or a shared link reopens it, and each decision keeps its own
  horizon.
- Decision counts describe outcomes in the words their effect takes:
  "赚 170 / 325 次" for buys and "少亏 120 / 251 次" for sales. The hindsight
  panel reads 与持有期最高收盘对照. The decisions help is three short
  paragraphs, and the panel title that repeated the selected tab is kept for
  screen readers only.
- Phones: the account review compacts its summary and highlights so the angles
  and their first figures fit the first screen. Look-through leads with
  companies: search sits beside one 筛选 control for country, sector and
  ownership (with a count), and sort beside the view switch ("Rank | Mix" in
  English).
- Settings: one Alpaca 增强 switch replaces the status tag and its button, and
  Alpaca writes run one at a time. The CFD import drops its repeated heading
  and names its file control in every state. A failed reload keeps the page and
  offers 重试.
- Research 财务与业务 drops the period title beside the period picker and the
  second currency label.

### Fixed

- The phone look-through pagers above and below the list have distinct names
  for assistive technology.
- The Alpaca switch and 清除筛选 have 44px touch targets, and saving is
  announced.

## [1.25.0] - 2026-11-04

### Changed

- Decision review leads with the evidence. The 买卖决定 totals, horizon switch and
  timeline come first; the AI review follows as its headline and summary, with
  the evidence, 下次决定前 and 保留意见 behind one disclosure. With no review yet it
  is a single row with 生成复盘. On a phone, 买卖决定 starts about a screen higher.
- A decision's "+N" is a button that lists the events that did not fit, by tap,
  click, Enter or Space; Escape returns focus to it. Each row stays one link to
  the research view, its outcome is announced once, its text can be selected,
  and it keeps keyboard focus when a refresh changes its context.
- The research desk shows the selected security once: its name opens the
  research list, and 更新 and ⋯ share one tool row. On a phone the 3-month price
  chart fits the first screen.
- Touch screens: research tabs, segments and period controls are at least
  44×44 with no gaps between them; the eight periods take two rows of four when
  one row cannot hold them at that size. The look-through list shows 25 rows per
  page on phones, with the pager above and below the list.
- Research figures in Chinese use 亿 and 万 with four significant digits, and
  chart axis ticks stay distinct. English figures are unchanged.
- Fewer repeated labels: valuation reads 营收 and 现金流率 under its TTM heading,
  the 对总分的影响 caption moves into the 技术诊断 help, the journal drops its second
  研究笔记 title, and an empty journal reads 暂无笔记 beside 写笔记. The technical
  lens period 全部记录 reads 全部, like the portfolio periods.

### Fixed

- Help popovers and the regenerate confirmation move keyboard focus inside when
  they open and return it on Escape.

## [1.24.0] - 2026-11-04

### Changed

- Decision review speaks plainly: buys read 赚/亏 and sales 少赚/少亏 against
  holding, with "N / M 次卖对了". The summary shows the round-trip result in place
  of the hindsight figure, which moves to its own panel above the round trips, so
  the page ends on decisions. Round trips and best closes show their five largest
  rows and keep the rest behind one disclosure.
- Decision rows keep the effect, date, amount and later change beside the arrow
  at every width (narrow columns give the details their own line); the S&P 500
  move and company events fit one line that collapses into +N. Analyst ratings
  and SEC filings read in Chinese.
- Decision review counts only completed closes from each listing's exchange
  calendar and final daily exchange rates. Each decision states how many closes
  followed it (`observed_days`, `horizon_complete`, `decisions-v4`). A decision
  with no completed close after it is observing: the review index counts every
  one ("观察中 N 笔", `observingCount`) and they are neither scored nor plotted as £0.
  A price or rate the provider has not published keeps a decision observing for
  up to three later sessions, then settles on the last value before the gap;
  weekends and currency-market holidays use the last business day's final rate.
  Effects may be restated if the data provider corrects its history; the help
  and the data guide say so.
- The S&P 500 comparison runs between the security's own closes on the New York
  calendar and waits until the index has a completed close for the same day.
- The account review states once when its figures were built, with the time
  (`reviewAsOf`). The AI review shows when it was written only when that is
  older than the figures, cannot be generated or replaced while a stored review
  is still loading, asks before replacing one, and writes Chinese dates as
  2025年8月21日.
- Data status names each failure cause with "之后已成功 N 次 · <time>"
  (`succeeded_after` and `last_success_at` on failure causes, ordered by completion)
  and keeps the raw message in a 技术详情 disclosure. A healthy service leads with
  the last successful update and shows the schedule beside the update form.
- Fewer secondary labels across review, data status and settings: 全部账户,
  本次结论, table record counts, 无需 API 密钥, the CSV helper sentence, the
  retired-account tag, the plug icons and the 查看数据状态 button are removed. A
  retired CFD account leaves the review index, connection tags are neutral and
  the ISA has one name. The CFD review's caveat and the estimate tags are inline
  tags that open their explanation from the keyboard and touch.
- Decision prices are cached by completed sessions (cache format 3), take the
  exchange from the history response itself, and fetch a late final bar again
  within six hours. review.tsx is split into smaller modules.

### Fixed

- The account review's evidence area is a labelled section, the decision
  scatter legend shows the gain and loss colours, and behaviour analysis lists
  observations as aligned rows.

## [1.23.0] - 2026-11-04

### Added

- Today is the overview's first answer: the third header cell shows today's net
  P&L in GBP and percent with the positions that moved it most. The previous
  trading day's return moves into its help; on weekends the cell names the
  trading day it shows. While new cash flows await reconciliation it states
  where its figure stops ("截至 09:00", in the display time zone).
- Holdings show each position's change since its account's first observation
  of the trading day (`dayChangeGbp`, `dayChangePct`), measured at the same broker
  observation for the same broker instrument: a sortable today column on
  desktop once values exist, and today and unrealized P&L in GBP on phone cards
  and in the position detail.
- ⌥ (macOS, iOS) or Alt (Windows) with 1–8 switches the overview and
  performance chart ranges; Linux browsers and ChromeOS keep those keys. The
  overview reopens on the range last chosen on the device, and a range in the
  link still wins.
- History requests accept up to two exact attribution openings (`opening=`)
  and answer the cash-flow-adjusted P&L at each, from unthinned observations.

### Changed

- The 1D and 5D "What moved" strips only explain the figure they sit under:
  they wait while the figure is cut off, state a later start ("since 08:10")
  and measure it from the exact P&L at that opening, and hide when openings are
  earlier than the figure or differ between accounts.
- The day attribution (`day-attribution-v4`) records the broker instrument and
  opening value of each contribution and opens each account's trading day at
  that account's own first observation of it.
- Phones reach data status, settings, language and appearance from one More
  menu; the drawer that repeated the dock is gone.
- Quieter overview, holdings and performance pages: duplicate shortcuts, panel
  titles, captions and legend entries are removed; explanations move into help
  and chart controls share one row.
- Tabs and segments animate their selection with transform only, level with
  the tabs.

### Fixed

- When one account syncs into a new trading day before another, the lagging
  account's first observation of that day no longer reports the move since its
  previous trading day as that day's change. Attributions opened on another
  trading day, including ones written before this fix, are left out.
- Today labels change at midnight in the display time zone and when the page
  is shown again; with reduced motion, navigation icons no longer cross-fade.
- Monthly return pills keep 4.5:1 text contrast; top-bar menus contain only
  valid menu items; record pagination is a named navigation landmark; table
  corner headers and holding weights are named correctly; labels with tags no
  longer break Chinese text into a column on phones.

## [1.22.0] - 2026-11-04

### Added

- One price for each held security on the research desk. When the broker line is
  the research quote's listing (same market, symbol and currency), the header,
  holding value, analyst-target upside, spot and multiples use the broker price
  the holdings page shows. Other lines, `.L` aliases and several lines under one
  ticker keep the research quote. The research shell reports `directValueGbp`,
  `brokerPrice`, `brokerPriceCurrency`, `brokerAsOf` and `brokerListing`; valuation
  previews report `spotSource` and `spotAsOf` and keep the research data version
  for edit conflicts.
- Research quotes carry their exchange's session schedule (`listing`, `schedule`,
  `until`). Closes, the daily change and lateness follow each exchange's
  calendar, holidays and early closes; a close that a newer session has passed
  shows as an amber session-close tag instead of "延迟 20 分钟", and times follow
  the display time zone. Exchanges without a known calendar make no session
  claims, and a page that outlives its calendar stays marked out of date and
  fetches the research again.
- One next report date (`nextEarningsDate`) across the research desk, never in the
  past in the exchange's own time zone; open pages refetch as that date turns.

### Changed

- Exposure and portfolio impact use current direct values and revalue fund
  contributions by each fund's current value.
- The look-through page shows one line with its underlying count and data time,
  names coverage only below 98%, drops the portfolio-wide rankings block and the
  details title, keeps its filters in one row, pages by 100 rows with a show-all
  switch, and names countries and GICS classes in Chinese (Taiwan and Taiwan
  Region count as one place).
- The research overview's panel titles open their lens, the business excerpt
  opens the full description, and the technical lens drops the repeated state
  line, per-group tags, the daily label and the single-series legend.
- Valuation edits the selected assumption in its own row. Previews of held
  securities follow a broker price refresh, keep edited assumptions, and keep the
  editor and its last preview with an inline retry when a refresh fails.
- Research lenses use short labels on phones, and J/K step through the research
  list. research.tsx, research-valuation-workbench.tsx and the look-through view
  are split into smaller modules.

### Fixed

- The option chain shows "—" for contracts without a bid or ask, keeps their
  placeholder volatility out of the charts, and names its columns in the reading
  language.
- Estimate periods always show their year, the currency appears once per panel,
  and the growth reference names the fiscal year of its consensus. Seasonality
  shows sample counts only below five, in amber, and marks the selected month in
  the brand colour. Holding value and the median target are no longer coloured
  as gains.
- Statement value buttons and filing links have descriptive accessible names;
  technical diagnosis groups use the accordion heading pattern.
- The look-through details keep a heading for the open dimension, so heading
  levels stay in order after the details title was removed.

## [1.21.3] - 2026-11-04

### Fixed

- A security without a logo no longer produces a failed request in the browser
  console: the logo route answers 204 and the mark shows the ticker monogram.
- The pointer-only security preview no longer puts popup roles on a plain
  wrapper (axe `aria-allowed-attr`), and paginated record tables label a
  navigation landmark instead of a role-less element.

### Changed

- The dashboard lens `detail` parameter now documents its cost in the
  OpenAPI contract and API guide: interactive clients and agents should pass
  `detail=summary`; the compatible `full` default also embeds the complete
  history.
- The installed model-bridge test is skipped with a clear reason when the
  bridge dependencies are not installed locally (`npm run llm:install`); CI
  always runs it.

## [1.21.2] - 2026-11-04

### Changed

- The web stylesheet is split into ordered surface files under
  `apps/web/app/styles/`, formatted one declaration per line; `globals.css`
  only imports them in cascade order. The compiled CSS is unchanged apart from
  whitespace. The architecture check now enforces the manifest, 900 lines per
  file, one declaration per line and 160 characters per line. Two fully
  overridden duplicate rules were removed.

## [1.21.1] - 2026-11-03

### Fixed

- AI review read a sale's positive effect as a rise the owner missed. The
  review now states how every effect is signed (positive means the decision
  helped, whichever the side), names accounts instead of letter codes and
  calls same-day round trips 日内做 T in Chinese.
- A decision whose effect rounds to £0, such as one made today, is no longer
  shown in green as if it had helped.

## [1.21.0] - 2026-11-03

### Added

- Smart decision review. Each decision the review lists now shows the S&P
  500's change over the same window, to separate the market from the
  security, and the company events around it: results with their EPS
  surprise, analyst upgrades, downgrades and initiations, filings and recent
  headlines. Events are cached per listing and limited to a few telling ones.
- AI review on the decision review page: on request, a configured model
  reads this account's decisions, outcomes, market moves and linked events
  and writes the recurring pattern, the evidence, caveats and what to check
  before the next decision. It runs only when the owner asks, independently
  of the automatic analysis switch, and stays readable after later
  snapshots.

## [1.20.0] - 2026-11-03

### Added

- Decision review scores same-day round trips (T): the shares bought and
  sold on one day are one round trip, worth (average sell − average buy) ×
  shares after costs, shown against the day's high-low range on the same
  shares. Only shares bought or sold beyond the round trip still count as a
  buy or sell decision.
- Buy and sell effects include the dividends paid after the decision: a buy
  earns them, a sale gives them up.

### Changed

- The decision price cache also keeps each day's dividend, high and low;
  older caches are fetched again once.

## [1.19.0] - 2026-11-03

### Added

- The overview's 5D range now shows what moved the account, like 1D: the
  largest position contributors, the rest, and an unattributed share when it
  is material. The five trading days' openings are chained, so trades between
  days are attributed from the next opening and only trades within a day stay
  unattributed. Openings missing from earlier snapshots are rebuilt from the
  broker's own observations of that day.

## [1.18.4] - 2026-11-03

### Changed

- The desktop connection screen keeps headings and choices only: the
  duplicate top label, the subtitle, the sidebar tagline and the one-line
  descriptions under each choice are gone. A remote connection no longer
  shows a note about server-side collection while it is failing.
- App Settings no longer leaves "update window opened" on screen after the
  native update window reports an error; that window reports progress and
  errors itself.

### Fixed

- The T and M monogram on the desktop connection and settings screens now
  switches to its dark colours in dark mode instead of relying on the SVG's
  own colour-scheme query.

## [1.18.3] - 2026-11-03

### Fixed

- Performance updates no longer fail at US session boundaries. When prices
  move between the broker's account summary and its position detail, the
  update uses the latest reconciled snapshot from the previous 30 minutes; a
  longer or summary-level mismatch still fails.
- The data page's seven-day failure summary separates causes that share an
  error code: connection failures, broker rate limiting, and positions that
  differ from the account summary.

## [1.18.2] - 2026-11-03

### Changed

- On phones, monthly returns read as one block per year with three months
  to a row instead of a thirteen-column table that scrolls sideways.
- On phones, the overview's attention chips stay on one scrolling line
  with a fading edge instead of stacking one per line above the chart.
- On phones, the full statements table gives line items a narrower,
  wrapping column so more periods fit beside it.

## [1.18.1] - 2026-11-03

### Changed

- The estimates and events lens opens with its conclusions: analyst
  consensus and coverage, the median target against the price, the
  quarter's EPS estimate change over 90 days with recent revisions, and the
  next report date with last quarter's surprise.
- Estimate revisions keep their chart and move the exact readings and
  revision counts under one disclosure; quarterly EPS axes and readings
  show month and year instead of raw dates.
- The financial workbench's headline figures carry their comparison:
  prior-period revenue and growth, the margin change in percentage points
  and free cash flow as a share of revenue. The operating history table
  sits under a disclosure beneath its chart, and the revenue-to-net-income
  bridge labels each step on the chart instead of repeating it below.

## [1.18.0] - 2026-11-03

### Added

- Account review opens on **Decisions**: every buy and sell, one security
  and side per trading day, compared with what the price did next. A sale
  counts against you when the price rose afterwards and for you when it
  fell; a purchase counts the change of the shares bought. Totals are shown
  twenty trading days later or to date, with a timeline of every decision,
  the sales and purchases that mattered most in each direction, and closed
  trades against their best and worst close while held.
- The review index shows each account's sale and purchase results after
  twenty trading days and the most recent decisions across accounts.
- A new full-update stage resolves split-adjusted GBP closes for every
  traded security after reconciling each listing with the broker's own
  fills, caches them outside Git, and remembers each accepted listing.
  Securities without reconcilable prices are listed and left out.

### Changed

- Review figures read as whole days and counts instead of raw decimals,
  trade lists drop the redundant direction and empty fee notes, the
  without-best-trades view no longer draws its table twice, and single-page
  tables no longer print their record count.

## [1.17.3] - 2026-11-03

### Added

- The data page's update history opens with the last seven days: one
  quiet line when every update succeeded, otherwise the failure count and
  rate, and each cause with its update type, count, latest time and latest
  message. Operator cancellations are not counted as failures.

## [1.17.2] - 2026-11-03

### Fixed

- Opening the overview right after a live update no longer waits two to
  three seconds. When a new snapshot is published, the service now builds
  its history index as well as the dashboard, checks for new snapshots
  every three seconds instead of fifteen, and the web server prepares the
  three-month and one-day views of the period chart ahead of time.
- Moving between chart ranges and accounts keeps up to eight prepared
  history views instead of two, so returning to a range is instant.

## [1.17.1] - 2026-11-02

### Fixed

- Live and full account updates now run the day attribution stage, so the
  overview's 1D line appears. The stage was registered in 1.17.0 but left
  out of the job plans.

## [1.17.0] - 2026-11-02

### Added

- On the overview's 1D view, a line under the period P&L shows what moved
  the account today. It lists the three largest position contributors since
  the trading day's first observation, then "Other" for the rest, and the
  parts add up to the account change. Each ticker links to its research
  page. When cash, FX on cash, trades during the day or valuation timing
  explain a large share of the move, an amber "Unattributed" tag says so.
  The trading day follows London time; weekends stay on Friday, as on the
  1D chart.
- Live account collection keeps the day's opening position values, so
  attribution needs no extra market data. Accounts whose position detail
  does not reconcile with the broker summary are left out instead of
  estimated.

## [1.16.4] - 2026-11-02

### Fixed

- The look-through page no longer hits a render loop when the device's
  pointer changes while it is open, for example when a trackpad is
  attached to a tablet. Security previews share one pointer check for the
  whole workspace instead of one per row.
- A selected tab near the edge of a scrolling tab row is scrolled clear of
  the edge fade instead of stopping half faded.

### Changed

- The option chain opens at the money: on narrow screens the strike column
  is centred between calls and puts, and the strike nearest the spot price
  is centred vertically. The Calls and Puts headings sit beside the strike
  column so they stay in view.
- Statement values and look-through ranking headings have larger touch
  targets without changing the layout.

## [1.16.3] - 2026-11-02

### Changed

- The full financial statements view shows the same small trend bars
  beside each line item as the summary table, oldest to newest.
- Performance and review history charts print the year only on dates
  outside the latest year shown, instead of on every axis label.

## [1.16.2] - 2026-11-02

### Changed

- Reconstructed estimates in the overview's period P&L and in performance
  are marked by a small tag beside the figure, drawn with the chart's dashed
  estimate stroke, in place of the full-width banner above the chart. The
  tag names what is estimated (opening value, latest value or share of the
  period), turns amber only when the estimate sets an endpoint or covers
  more than a quarter of the period, and keeps the full explanation on
  hover.

## [1.16.1] - 2026-11-02

### Fixed

- The remaining raw YYYY-MM-DD dates in research and review now read like the
  rest of the workspace: statement period headers, comparison periods, event
  and filing dates, trade and corporate-event headings, short-interest and
  ex-dividend dates, filing-multiple sample windows, research note save times
  and review phase spans and events.

## [1.16.0] - 2026-11-02

### Added

- Resting the pointer on a security in holdings, look-through, the
  overview's holdings research and review trade lists opens a small preview
  with its latest price, a three-month sparkline and change, and your
  position or exposure. Prices load only when the preview opens; touch
  screens keep the plain tap target.
- Financial statement rows show a small trend bar beside each line item,
  oldest to newest, with the latest period solid and losses below the
  baseline.

### Changed

- The research overview and the account review summary are each one
  surface divided by hairlines, so related sections read together instead
  of as separate boxes.
- Monthly returns use rounded pills whose tint follows the size of the
  move, and month tooltips name the month in words.

## [1.15.9] - 2026-11-02

### Changed

- Show real company and ETF logos across the overview, direct holdings,
  look-through rankings and research universe, falling back to a neutral
  monogram tile only when no logo is available.
- Format research price spans, earnings windows, filing dates, analyst
  period headers, consensus dates and account review spans in the reader's
  locale instead of raw YYYY-MM-DD strings.
- Render research price changes in parentheses (`-4.22% (-US$9.02)`),
  format the account review P&L timeline axis in compact pounds (`£3k`),
  and keep healthy service rows in muted text without green status tags.
- Account review shows money reconciliation and record coverage in one
  two-column panel, with the record span on a single row.

### Fixed

- Option chain open-interest totals and the Put/Call OI ratio now sum
  available contracts when individual strikes omit open interest.
- Clamp the valuation scenario comparison axis at -100% so high-upside
  securities never display an impossible downside below zero.

## [1.15.8] - 2026-10-31

### Changed

- Let the layout carry the explanation across the workspace: drop repeated
  captions, currency suffixes, default-state tags, letter tiles and helper
  sentences that restated what the page already shows.
- Timestamps read as "今天 22:00" or "10月28日 22:00", with the year only when
  it differs; the display time zone is no longer repeated on every value.
- Research opens on the security itself: a switcher with the ticker and name,
  previous/next, comparison and add sit in one toolbar, and the quote line
  names the exchange time zone in words.
- Period P&L on the overview and performance pages shows the dates it
  covers, and the percentage is labelled "相对期初". Returns show one
  portfolio TWR figure and a compact return and drawdown table per series.
- Estimated history speaks up only when it matters: an estimated opening or
  latest value, or at least a quarter of the period. Minor estimates appear
  as a quiet tag, and the chart key for recorded, estimated and missing
  segments appears only when such segments exist.
- Holdings merge the position count into "盈利持仓 n / total", show the
  result count only when filtered, and give mobile rows a weight bar.
  Look-through ranking titles open their detail table directly.
- Review account cards are the link themselves; option chains hide the
  default "latest chain" tag, format contract times and flag partially
  captured expirations; the valuation basis lists readable inputs with
  dated filing links instead of provider field paths.

### Fixed

- Holdings totals for invested capital and unrealised P&L now use the
  account totals shared with the overview, so both pages show the same
  figure.
- Chart labels use the workspace font at 12 px. Canvas text could not
  inherit the page font, so some charts fell back to the browser's 10 px
  default.
- Volume bars start at zero with one label at the period high, and stacked
  chart panes no longer print colliding axis labels.
- A queued research update no longer marks the whole research page as
  loading; the update button alone shows its progress.

## [1.15.7] - 2026-10-28

### Fixed

- Data status no longer reports a ready service as all clear when no update
  has completed for over a day; it states how long ago the last update
  finished and points to updating or checking the schedule.
- Keep the research update button labelled while it runs, and show disabled
  schedules in muted text.
- Holding colours in allocation charts and lists no longer reuse the gain
  green or loss red. Review account cards colour TWR and drawdown like the
  rest of the workspace.
- On touch screens, information buttons and text links get a 44 px tap area,
  and disclosure summaries and their links clear the 24 px minimum.

## [1.15.6] - 2026-10-28

### Changed

- Replace the Trading Max symbol with a solid T and M monogram in the
  workspace's own near-black and cobalt. The stem now stands flat on the
  baseline and the letters stay legible at 16 px and in one colour. Update the
  browser, touch and desktop App icons, the sidebar, the desktop connection
  screen, lockups and social preview. The sidebar and browser icon follow the
  dark appearance.

## [1.15.5] - 2026-10-28

### Fixed

- Show persisted account-history reconstructions during collection outages in
  Overview and Performance, including after broker observations have begun.
  Preserve broker observations and existing display sampling.
- Distinguish reconstructed estimates from recorded values and unresolved gaps
  in chart strokes and hover details. Disclose when money P&L and drawdown
  include estimates; time-weighted return calculations are unchanged.

### Security

- Update Next.js and its ESLint configuration to 16.4.3, refresh the Certifi
  certificate bundle, and update affected Vite, Vitest and Zod dependencies
  to resolve the release dependency audit findings.

## [1.15.4] - 2026-10-11

### Changed

- Simplify the Overview and Performance short-range time axes: show compact
  calendar dates in 5D and rounded local hours in 1D, with shared date and
  timezone context. Adapt label density to narrow screens and keep exact
  observation timestamps in tooltips. Sampling, gaps, weekend folding and
  financial calculations are unchanged.

## [1.15.3] - 2026-10-09

### Fixed

- Keep an open desktop workspace and its current page in place during remote
  connection outages. Show a quiet native connection notice without hiding the
  portfolio, closing service windows or reloading the page after recovery.
- Allow slower HTTPS connections and reuse connections for service checks.
  Retry temporary network/server failures with capped backoff until cancelled;
  permission, invalid service and TLS validation errors remain explicit errors.
  Connection recovery does not imply that account data has refreshed.

## [1.15.2] - 2026-10-09

### Fixed

- Show repeated account or performance update failures in Overview's "Needs
  attention" row, even when live valuations are fresh. The warning links to
  update history, survives restarts and clears after the affected update recovers.
  Check a small read-only status endpoint without delaying portfolio loading.
- Keep account history updating when Trading 212 relabels the merchant
  category or merchant name of an existing card transaction. The newest label
  is kept; any change to amount, time, quantity or action still stops the sync.

### Security

- Update Next.js from 16.3.6 to 16.3.8 for GHSA-cjq9-62q9-8jv4 (image
  optimisation SSRF) and the related cache and disclosure advisories fixed in
  the same patch release.
- Repair the pending 1.9.10 release's lint dependency audit with the pinned
  upstream braces depth-limit patch for GHSA-vfj7-8cjw-p6xm. This same-version
  release correction does not change the running application or backup format.

## [1.15.1] - 2026-10-07

### Changed

- Slide figures into their new value when the account, range or data changes.
  First loads stay still.
- Fade new content in when switching tabs.
- Ping the status dot next to "Data as of" when a new snapshot arrives.
- Slide the mobile menu up instead of cutting to it.
- With reduced motion turned on, stop movement only; fades and colour changes
  remain.

## [1.15.0] - 2026-10-07

### Added

- Show what needs a look today under the Overview totals: account data that
  stopped updating, and held securities with a technical score of 30 or
  lower, an RSI past 75 or below 25, model upside of −20% or worse, or a loss
  of 20% or more against cost. Each security appears once with its two
  strongest readings and opens the matching page. The row only appears when
  something crosses a threshold, and uses data the Overview already loads.

## [1.14.0] - 2026-10-07

### Changed

- Move dark mode to a neutral charcoal palette. Blue is now reserved for the
  brand, selection and charts, in the workspace, charts and desktop splash.
- Slide one shared indicator between tabs and segmented controls. Tab rows
  that scroll sideways fade at the edge that has more to show.
- Draw every disclosure with the same chevron, and reveal its content with a
  short slide.
- Raise the smallest text, chart labels and table headers to 12px.
- Keep the top bar in place while scrolling; the page title appears in it
  once the heading scrolls away. Page headings are smaller.
- Let the first figure lead in the summary strips on Holdings, Performance
  and Review; drawdown figures sit in a compact row.
- Shade monthly returns by size, scale holding weight bars to the largest
  position, and space timeline date labels evenly along the axis.
- Keep the strike column of the options chain in view on narrow screens.
- Offer to add an unlisted ticker to the research list from its empty page.
- Group repeated successful refreshes in the update history, with a toggle to
  show every run.
- Show option snapshot and notebook revision times in the chosen time zone.

## [1.13.0] - 2026-10-07

### Changed

- Give the desktop workspace window a transparent title bar. The sidebar
  reaches the top of the window, search moves into the sidebar, and the page
  title appears in the title bar once the large heading scrolls away. Native
  code keeps the band draggable, including double-click to zoom; the page
  still receives no native capabilities. Takes effect with the next desktop
  release; earlier Apps keep their current layout.
- Follow the macOS appearance in the desktop workspace, matching App
  Settings. Language stays in workspace preferences; the browser keeps its
  language and appearance controls.
- Show recent local workspaces by name, with a button to remove an entry from
  the list without touching its folder.
- Remove explanatory notes from App Settings and the workspace picker, and
  match the activity, import and settings window header to the workspace.

## [1.12.4] - 2026-10-07

### Fixed

- Keep the summary and full portfolio projections of a snapshot cached side by
  side. Moving between Overview, Holdings, Performance and Review no longer
  rebuilds the projection the previous page replaced.
- Build both projections in the background as soon as a new snapshot is
  published, so the first visit after a scheduled refresh does not wait for
  them. Set `TRADING_MAX_DASHBOARD_PREWARM_SECONDS=0` to disable the check.

## [1.12.3] - 2026-10-06

### Changed

- Present technical research as a shared daily-state score with auditable
  contributions. Add a compact score and diagnosis entry to the research
  overview, and combine price charts with expandable trend, momentum,
  relative-performance and volume evidence. Keep seasonality independent.
- Preserve the existing scoring weights, chart controls and historical
  navigation. Keep the score's daily date separate from chart navigation,
  disclose missing or unreconciled inputs, and retain original readings.
- Tighten desktop and mobile layouts without removing factor evidence or
  adding market-data requests to the overview.

## [1.12.2] - 2026-10-06

### Changed

- Add a company composition view to ETF look-through, matching the existing
  country allocation doughnut. Show the twelve largest company exposures,
  group the remaining companies, and retain the complete searchable table.
  Selected companies show both direct holdings and exposure through funds.
- Preserve backend allocation weights and show unresolved or non-security
  assets separately. Keep chart rendering bounded, with keyboard, touch and
  reduced-motion support on desktop and mobile.

### Security

- Update the locked sharp image-processing and source-map-js dependencies to
  their compatible upstream security patches, retaining the dependency audit gate.

## [1.12.1] - 2026-10-05

### Changed

- Refine workspace search with direct links to existing security research lenses,
  ETF look-through, return comparison and risk analysis, plus literal match highlights
  and a clearable, session-only recent list. Reuse the research directory cache;
  searching never adds a security or starts a data refresh. Keep search in the
  top bar beside language and appearance controls on both desktop and mobile.
- Consolidate the five primary destinations into an icon-only desktop rail, with
  names on hover or focus, an outline-to-filled selection transition and a short,
  interruptible active-row transition. Keep management destinations at the bottom
  and a matching mobile dock with persistent labels, larger touch controls and
  a bottom-opening navigation menu. Keyboard navigation, history navigation and
  reduced-motion preferences remain immediate.

### Fixed

- Expose keyboard search selection to assistive technology and open search without
  a modal animation. Preserve Chinese composition and focus restoration.
- Distinguish data sync status from desktop application update checks.

## [1.12.0] - 2026-10-05

### Added

- Add explicit in-app macOS updates using Sparkle, with signed feeds and archive
  verification, a native installation/restart window and the manual DMG fallback.
  The first upgrade from 1.11.0 still requires that fallback to install the updater.
- Reopen the active source after an update without changing startup preferences;
  stop only App-owned local services before relaunch.
- Add a resumable maintainer release driver with retained Apple submission IDs,
  artifact/source verification, private command evidence and native acceptance
  gates before publication. Signing credentials remain in Keychain.
- Compile and test the native updater bridge in macOS CI alongside desktop
  packaging, interrupted-release and permission-boundary tests.

### Changed

- Refresh desktop distribution, onboarding and recovery documentation to separate
  signed installers, binary updates and local workspace startup recovery.
- Keep updates user initiated and preserve browser UX, remote services, account
  credentials and existing data ownership.

## [1.11.0] - 2026-10-04

### Added

- Add explicit official desktop DMG downloads with release-manifest, publisher,
  platform and digest checks, separate from source-only repository releases.
- Bundle offline installation, upgrade recovery and uninstall/data-retention
  help in App Settings, with access to existing local workspace recovery files.
- Add a maintainer gate that verifies the signed/notarized DMG and its actual
  application contents before generating desktop release metadata.
- Add isolated macOS packaging commands for signing every bundled native runtime,
  checking minimal entitlements, rehearsing Hardened Runtime with a development
  certificate, and assembling a DMG after the App passes notarization.

### Changed

- Keep desktop upgrades user initiated through the browser and Finder; preserve
  local workspaces and credentials and leave existing HTTPS services unchanged.
  Automatic binary updates remain deferred. The signed preview's installation
  acceptance uses an isolated profile on the release owner's Mac; untouched-OS
  and minimum-OS native UI coverage are not claimed.

### Fixed

- Build desktop Python dependencies from hash-verified macOS 13-compatible wheels
  instead of inheriting the build Mac's newer OS. Reject incompatible native
  components and external absolute library dependencies before signing and when
  verifying the final DMG.

## [1.10.0] - 2026-10-04

### Added

- Separate desktop App preferences, workspace selection, service-owned settings,
  sync activity and CSV imports into focused windows. Reuse the existing account,
  market-data, model and scheduling forms; keep investment reports together.
- Add an explicit desktop presentation contract and routes. Browser navigation,
  appearance and settings remain unchanged; older services stay compatible.
- Show per-scope update failures in desktop activity even when lightweight
  balance refreshes succeed. Keep task details, recovery controls and diagnostics
  available without filling the investment window with service management.

### Fixed

- Preserve unsaved service forms on repeated window opens, close service windows
  on source changes, and keep all external WebViews outside native capabilities.
- Persist only the chosen startup flag when changing App preferences and retain
  saved HTTPS connections while opening temporary synthetic demonstrations.
- Keep a new local workspace's pending first sync neutral in the desktop sidebar,
  and explain that synthetic demonstrations do not run update tasks.
- Return the workspace picker to its list after a successful connection and clear
  obsolete form errors when retrying a workspace action.

### Notes

- This version continues the internal Apple Silicon desktop preview. Public
  signing, notarization, binary auto-updates and background collection are not
  introduced. Desktop presentation on a remote service requires this web version;
  an older service continues to render its existing browser presentation.

## [1.9.15] - 2026-10-04

### Fixed

- Share identical nonempty dependency files below 4 KiB and immutable static web
  assets across retained macOS releases. Verify independent pool copies before
  atomic replacement; preserve executable modes, rollback links, mutable server
  pages, bytecode and application state.

## [1.9.14] - 2026-10-04

### Fixed

- Share identical historical chunks with independently stored recovery packs,
  retaining every original manifest, date and byte. Gate activation on a fresh
  verified backup and all retained readers; compact redundant containers with
  durable locator transactions, readback checks and interruption recovery.
- Group sealed-recovery reads by physical container to avoid repeated
  decompression, without skipping full restore or checksum verification. Keep
  new already-compressed recovery packs available for subsequent shared reads.
- Bound the disposable public filing cache to 64 MB in daily maintenance;
  retain recent cache entries and all original financial records.

## [1.9.13] - 2026-10-03

### Fixed

- Gate lossless sealed-recovery compression on the current and two rollback
  readers. Migrate raw copies in bounded, resumable, verified batches while
  preserving original manifests, dates and bytes; stream large files separately.
  New daily captures reuse compressed objects instead of recreating raw copies.
- Resume unfinished bounded maintenance on the next scheduled check without
  taking another backup. Bind verification proofs to relevant compressed blob
  locations so unrelated manifest catalog appends do not repeat a full scan.
- Include installed Pi dependencies in the existing verified read-only runtime
  pool so retained releases share identical packages without sharing credentials
  or application state.

## [1.9.12] - 2026-10-03

### Fixed

- Reuse an independent recovery verification within one background run only
  while the manifest, file identities and compressed locators remain unchanged.
  Keep explicit verification and restore exhaustive, discard proofs on restart,
  and scan nightly retention reachability once under uninterrupted locks.
- Report current maintenance progress and elapsed time, and resume interrupted
  maintenance without producing another full recovery point. Retention and
  packing use the same verified repository session.

## [1.9.11] - 2026-10-03

### Fixed

- Read API snapshot indexes without expanding every unrelated artifact after
  each publication. Manifest identity remains checked, and payload reads still
  validate their original content, keeping health checks and history selection
  independent of full historical envelope reconstruction.
- Prepare sealed recovery readers to restore original bytes from the existing
  compressed blob and pack pools, with declared-size limits, corruption checks,
  and an independent compatibility probe. Compression remains inactive until
  current and retained rollback recovery tools have passed the rollout gate.

## [1.9.10] - 2026-10-02

### Fixed

- Let daily lossless packing catch up with loose history instead of stopping at
  4,096 files. Bound each live/recovery batch to 65,536 files, 2 GiB and 120
  seconds, yield to deployment requests between complete durable packs, and
  report time and remaining work. Preserve original bytes, independent recovery
  verification and compatibility with retained rollback readers.

### Security

- Pin the upstream braces nesting-depth fix for GHSA-vfj7-8cjw-p6xm in the
  development-only Next.js lint dependency. Validate the patch with malicious
  input and directory-matching regression tests. Keep audit findings visible;
  scope temporary handling to the exact patched source and advisory until
  2026-11-03, while all other high/critical findings continue to block release.

## [1.9.9] - 2026-10-01

### Fixed

- Clear small orphan backup files in bounded, durably journaled batches instead
  of allowing only 64 candidates per night. Keep the 2 GB cap, limit removal to
  60 seconds between batches, yield to deployment requests, and report remaining
  work. Preserve independent recovery verification, current reference checks,
  the 24-hour grace period and all unique-history/rollback protections.

## [1.9.8] - 2026-10-01

### Fixed

- Import operator-created offline emergency checkpoints into the shared recovery
  object store without changing their original date, files or snapshot view.
  Retire the full source copy only after independently restoring and validating
  every file, database and historical reference; preserve a durable receipt and
  resume interrupted imports or removals without discarding the recovery point.

## [1.9.7] - 2026-09-30

### Fixed

- Check shared history and JSON chunk paths once per bounded, immutable recovery
  scan instead of repeating filesystem checks for every retained descriptor.
  Preserve all checksum, descriptor and dependency validation.
- Report progress and honor deployment yields during descriptor-reference
  validation; discard scan caches before the next verification or restore.

### Security

- Update Next.js and its ESLint configuration to 16.3.6 for
  [GHSA-vcvr-r3jv-pc5j](https://github.com/advisories/GHSA-vcvr-r3jv-pc5j).

## [1.9.6] - 2026-09-30

### Fixed

- Keep managed backup history in its existing sealed/chunked representation
  instead of repeatedly expanding and re-encoding every historical JSON value.
  Preserve independent copies, SQLite WAL contents, pinned snapshot pointers,
  full physical checksums and reference validation before publishing recovery.
- Persist incremental archival progress across interruptions. Retain queued
  checkpoints and the last successful recovery point; report backup success,
  pending work and optional maintenance errors separately.
- Capture a short independent pre-migration checkpoint during deployment, then
  let launchd archive and verify it after the new service passes health checks.
  Retry pending work every 15 minutes and yield background work to deployments.

### Security

- Update urllib3 to 2.8.0 for the HTTPS proxy TLS and streaming-response fixes
  reported by the release dependency audit.

### Notes

- Existing archives and logical repository backups remain readable. Sealed
  recovery points require the new backup tool to restore; the restored physical
  state remains readable by runtimes supporting the existing object-pack format.
- Recovery is local; an independent off-host copy is still required for host or
  disk loss. No credentials, financial observations or historical recovery points
  are removed by this maintenance release.

## [1.9.5] - 2026-09-30

### Fixed

- Accept broker display-name revisions for the same identified transaction when
  merging official exports. Keep strict checks for all other transaction fields
  and preserve original source reports.
- Keep ledger reconciliation pending against the last verified cash-flow state
  when research has already refreshed the account summary, so failed account
  updates can recover automatically.
- Distinguish recorded valuations awaiting cash-flow reconciliation from missing
  observations. Keep those records inspectable without inventing P&L values.

### Security

- Update transitive brace-expansion development dependencies to patched versions
  while preserving their existing major versions.

## [1.9.4] - 2026-09-24

### Fixed

- Reuse the deployed Node 22 runtime for unattended Mac mini upgrades when no
  explicit override is set, so a host-level Node upgrade cannot break builds.
- Protect existing local desktop workspaces before a newer App opens them with
  a verified, deduplicated recovery copy. Commit the workspace version only
  after startup checks pass; recover failed or interrupted startup transactions
  without replacing the runtime lock or overwriting credentials.
- Preserve failed-start data separately during recovery, resume interrupted
  restores on next open, and leave post-startup financial records intact after
  ordinary runtime failures. Reopening the same version needs no new backup.

### Notes

- Desktop navigation and settings remain unchanged. Public installers and
  automatic signed binary updates remain deferred.

## [1.9.3] - 2026-09-23

### Fixed

- Accept official cash-only Trading 212 history exports without inventing
  securities fields. Merge overlapping narrow and full reports while preserving
  strict checks for conflicting transactions and incomplete trade schemas.
- Stop retrying deterministic CSV validation and authentication failures. Keep
  broker authentication, permissions, rate limits and outages distinguishable
  in connection settings without returning provider response bodies.
- Sync and compute only the explicitly connected Invest and/or ISA accounts.
  Freeze that selection for each refresh, including refreshes from saved data,
  and preserve absent accounts as unknown in intraday history and charts.
- Show first-sync progress and recovery on an empty local workspace instead of
  implying the service is stopped or an earlier snapshot exists. Disable the
  general update action while a job is already queued or running.
- Reveal reused desktop WebViews before navigating to a workspace so WKWebView
  can paint the new page immediately after a connection switch. Create the
  native settings window visibly and retain it during workspace handoff. Keep
  workspace updates active across window switches and content readable when
  an inactive WebView pauses entrance animations.
- Replace the bundled Node executable atomically when rebuilding the desktop
  payload, avoiding stale macOS executable-signature caches during validation.
- Back up stopped WAL databases on bundled SQLite by permitting sidecar
  initialization with SQL writes disabled; close both backup handles explicitly
  and retain committed rows from active WAL files.

## [1.9.2] - 2026-09-23

### Fixed

- Avoid repeatedly decoding entire cold storage blocks during backup verification
  by reusing verified, individually compressed records in a bounded temporary
  memory cache. Keep full file, database and snapshot recovery checks.
- Report backup capture, verification, publication and maintenance progress as
  it happens, including during deployment. Stop at a safe checkpoint when the
  configurable backup time budget is exceeded instead of waiting indefinitely.

## [1.9.1] - 2026-09-23

### Fixed

- Resolve SMGB and other VanEck UCITS funds through official full holdings.
  Add State Street/SPDR, Amundi, Xtrackers and JPMorgan adapters, and discover
  additional iShares/Vanguard funds through their official catalogues.
- Preserve broker ISINs through constituent discovery, validate downloaded
  identities and dates, and keep unsupported or synthetic substitute baskets
  unexpanded. Retain signed cash/derivatives and expose missing issuer weights.
- Read Invesco's actual fund holdings for the held share class instead of index
  constituents. Isolate issuer failures so other portfolio exposures remain
  available, with stale-cache recovery and bounded retry backoff.
- Document issuer coverage and limits, and show readable source status and
  issuer information in the holdings view.

## [1.9.0] - 2026-09-23

### Added

- Add an internal Apple Silicon desktop preview that bundles the existing web
  app, API, Node and Python runtimes. Create or reopen an independent local
  workspace, connect to an existing HTTPS service, or explicitly try synthetic
  demo data without replacing the saved service connection.
- Guide an empty local workspace through account connection, first-sync progress
  and explicit balance confirmation. Keep credentials in its own Keychain
  namespace and require a successful account refresh before accepting setup.
- Add bounded remote reconnects, local service liveness checks, one-click workspace
  recovery, data-folder access and manual official-version checks. Keep native
  controls separate from portfolio pages, with no native permissions for remote
  content and cleanup limited to the App's owned processes.

### Changed

- Make desktop onboarding the documented user-facing entry and archive the former
  agent/source onboarding material while retaining existing installation scripts.
- Show first-sync guidance for healthy empty local workspaces, while continuing to
  surface failed jobs, unhealthy workers and unexpected snapshot errors.

### Fixed

- Preserve onboarding progress across Settings navigation and saved remote
  preferences across local/demo sessions.
- Keep recovery controls visible after a failed portfolio WebView and reopen the
  original local workspace without resetting records or connections.

### Notes

- The desktop build remains an internal preview. This source release does not
  publish a Developer ID signed/notarized installer or enable automatic updates.
  Real-account first-sync acceptance, signed updates and cross-version recovery
  remain prerequisites for public desktop distribution.

## [1.8.0] - 2026-09-22

### Changed

- Offer ChatGPT/Codex sign-in through Pi’s device-code OAuth, with native credential
  storage, serialized refresh, cancellation, and a separate OpenAI API-key option.
- Refresh fast model recommendations to GPT-5.6 Luna, Claude Haiku 4.5, and
  Gemini 3.8 Flash, keeping existing explicit model selections compatible.
- Consolidate model requests on the pinned Pi AI SDK while retaining the existing
  research workflows and output validation. No agent runtime is introduced.
- Default model assignments to OpenAI and offer a first-connection provider picker
  for OpenAI, Anthropic and Google. Retire legacy DeepSeek/OpenCode defaults without
  deleting their credentials or historical results. Requests never switch to an
  unselected provider when the selected credential is unavailable.
- Require Node.js 22.19 or newer and install the locked model transport alongside
  local setup and Mac mini release builds.
- Keep model use focused on security name resolution. Disable legacy automatic
  portfolio/ticker synthesis and taxonomy by default, including previously queued
  analysis runs, without disabling account or market-data refresh.
- Display overview chart footer P&L as a percentage of opening account value,
  using the same cash-flow-adjusted period calculation as the performance chart.

### Fixed

- Preserve system instructions and declared tools when using Pi's Codex transport,
  and omit the unsupported temperature parameter. Verify real Luna replies and
  schema-validated bilingual analysis before release.
- Restore prior model connection metadata and routing when a macOS upgrade rolls
  back, while retaining newer account records, jobs, broker settings and credentials.

## [1.7.4] - 2026-09-21

### Fixed

- Space 1D and 5D timeline labels according to the chart width and the plotted
  trading-time positions, with room for the latest timestamp. The 5D axis now
  shows a compact date including its year and a separate time in the selected
  display zone. Overview and performance share the same tick selection;
  historical observations, sampling, financial values and longer ranges are unchanged.

## [1.7.3] - 2026-09-21

### Changed

- Move shared portfolio history selection, P&L calculations, display sampling and chart/detail preparation into a framework-independent frontend library with colocated tests.
- Give finite-number parsing and NAV helpers explicit shared owners, updating consumers instead of retaining legacy re-exports.
- Check transitive runtime dependencies so the shared calculation path cannot acquire workspace components or framework adapters.

## [1.7.2] - 2026-09-21

### Changed

- Separate shared NAV, broker-overlay and research projections from dashboard orchestration, with one numeric/CSV decoding module and explicit imports for dashboard, history and research readers.
- Preserve existing financial calculations, provenance, typed responses and cache formats while making the API projection boundary independently testable.

## [1.7.1] - 2026-09-21

### Changed

- Align storage, recovery and architecture documentation with the shipped chunked storage, object packs and on-demand history path. Distinguish fresh defaults from explicit operator activation.
- Add a repository ownership map, generated-file guidance and links from the README and documentation index to current maintenance procedures.
- Preserve the earlier space/time decision as a decision record with an implementation map, removing obsolete pending-rollout claims.

## [1.7.0] - 2026-09-21

### Added

- Load portfolio curves through a snapshot-pinned history endpoint, with a bounded SQLite observation index and exact records fetched only when their table is opened or paged. Reuse immutable observations across cached revisions and exclude only this rebuildable index from backups.

### Changed

- Calculate period P&L and drawdown from all eligible observations on the server before reducing chart transport to the existing display cadence. Preserve original values, source transitions, cash-flow cutoffs, gap connectors and calendar positions across every range and account scope.
- Overview and performance summary requests no longer load the complete intraday artifact. Keep existing full lens responses and raw artifact downloads compatible; cache eviction or failure never changes the underlying financial records.

## [1.6.7] - 2026-09-21

### Fixed

- Keep unchanged logical backup entries reusable when unrelated sealed records are added or the locator index is rebuilt. Bind source identity to the artifact and its exact physical dependencies, so changed record locators or corrupted chunks still invalidate capture and stop publication.

## [1.6.6] - 2026-09-21

### Fixed

- Read an artifact’s sealed chunks in physical block groups before restoring logical order, reducing repeated decompression during backup and history reads. Check the total selected byte budget before loading blocks, retain bounded verified caches, and preserve full original-envelope validation and corruption detection.

## [1.6.5] - 2026-09-21

### Fixed

- Reuse verified source chunks during logical backup capture as well as verification. Keep caches bounded and separate for each operation and storage location, avoiding repeated reads of shared live history without changing independent recovery checks.

## [1.6.4] - 2026-09-21

### Fixed

- Reuse verified logical chunks while checking or restoring packed backups, avoiding repeated decompression of shared history blocks. Keep operation-local memory bounds, source-change detection and complete original-file checksum verification.

## [1.6.3] - 2026-09-21

### Fixed
- Classify the interactive storage working set from published outputs and their physical blocks without re-reading the entire historical provenance graph for every maintenance batch. Preserve all source ancestry in immutable cold storage.

## [1.6.2] - 2026-09-21

### Changed
- Share checksum-verified, read-only installed dependency files across retained macOS releases, independently of external package caches and all business data.
- Keep independent files when hard links are unavailable; reclaim only verified, unreferenced dependency blobs after the existing cleanup grace period.
- Detect content changes while allowing bounded retirement of multiple immutable runtime aliases.
- Route manual tar exports of packed state through a verified independent logical recovery, avoiding mutable index copies during concurrent maintenance.
- Keep original artifact downloads and reads available when background packing retires a loose alias between file inspection and opening; never hide corruption with a fallback.

## [1.6.1] - 2026-09-21

### Changed
- Add bounded, journaled object packing with interrupted-operation recovery and byte-exact validation before retiring loose aliases.
- Gate activation on a fresh independent backup and the active plus two retained rollback readers; leave existing installations opt-in.
- After activation, publish compact incremental recovery catalogs and run bounded nightly packing. Keep frequently accessed records in smaller blocks and sealed history in larger blocks.

## [1.6.0] - 2026-09-21

### Added
- Read self-describing immutable compressed object packs through a rebuildable SQLite location index while preserving original artifact identities and downloads.
- Read compact recovery manifests that reuse immutable file entries and preserve every historical manifest byte without depending on a parent backup.

### Changed
- Prepare a reader-first storage rollout: existing writers and loose files remain supported; conversion is not enabled by installing this release.
- Normalize backups of packed artifacts to independent original envelopes, with corruption checks and original-state restore support.

## [1.5.14] - 2026-09-20

### Fixed

- Allow a verified cleanup batch to retire multiple releases sharing an immutable Node executable. Validate its contents instead of treating another alias being removed as unexpected file modification.

## [1.5.13] - 2026-09-20

### Fixed

- Preserve recovery points that are the last copy of immutable artifacts, published snapshots, import sources or legacy broker records, even when ordinary date-based retention would retire them.

## [1.5.12] - 2026-09-20

### Fixed

- Reduce duplicate physical reads within each backup verification using a bounded, operation-local cache; every verification still re-reads physical chunks and validates full original file checksums.
- Share checksum-verified immutable Node executables across retained macOS releases, and retire aged toolchain objects only after their final runtime link disappears.

## [1.5.11] - 2026-09-20

### Fixed

- Reduce small-file allocation in shared JSON storage with coarser lossless blocks while preserving compatibility with existing descriptors and retained readers.

## [1.5.10] - 2026-09-20

### Fixed

- Reuse one lossless artifact representation across legacy and compact managed backups, avoiding duplicate live chunk copies in daily recovery storage.
- Check source chunk changes before reusing logical backup entries, and inspect each recovery digest once during retention planning.

## [1.5.9] - 2026-09-20

### Fixed

- Account for the complete macOS installation with file and allocated-byte
  totals, a configurable 5 GB budget, bounded daily growth history and capacity
  thresholds visible in operator diagnostics.
- Retire old unprotected runtimes during verified nightly backup maintenance,
  keeping current and both rollback runtimes, age gates and bounded removals.
- Bound retrievable filing caches and omit them from new recovery copies while
  preserving original broker observations, price history and old backup contracts.

## [1.5.8] - 2026-09-20

### Fixed

- Compact existing state and recovery blobs in bounded, resumable batches with
  byte-exact checks, prepared journals and rollback-reader compatibility gates.
  Retain original recovery dates, manifests, observations and artifact IDs.
- Group medium research arrays before storage to avoid excessive small-file
  allocation, and sync physical block and index directory entries on publication.
- Restore the original representation when post-write verification fails;
  preserve valid recovery blobs until their independent replacement is verified.

## [1.5.7] - 2026-09-20

### Fixed

- Add bounded, lossless readers for compressed artifacts, shared research JSON
  subtrees and filing caches. Keep legacy writes as default until the active
  runtime and both protected rollback releases support recovery of the format.
- Include shared physical dependencies in backup verification and restored
  snapshot validation without changing logical artifact identities or downloads.
- Retain only verified standalone web output and production Python dependencies
  in newly built macOS releases; reject incomplete or externally linked runtimes
  before removing build dependencies or switching the active deployment.

## [1.5.6] - 2026-09-20

### Fixed

- Supply known response lengths to streaming Brotli so large chart histories
  retain whole-response compression efficiency without buffering their bodies.
  Preserve unknown-length streams, gzip/identity clients and cancellation.

## [1.5.5] - 2026-09-20

### Fixed

- Negotiate streaming Brotli for private dashboard responses while preserving
  gzip and uncompressed clients, cancellation, error propagation and no-store
  semantics. Reduce transfer bytes without changing the financial payload.
- Read lossless, date-chunked history with separately retained provenance;
  preserve logical artifact IDs, downloads and verified backup restores. Keep
  legacy writes as the default and provide byte-checked shadow writes before
  the separately gated production storage transition.
- Import dated legacy archives into independent deduplicated recovery storage,
  preserving their original recovery date and exact database/file bytes. Reject
  unsafe or oversized archives and leave source archives intact.

## [1.5.4] - 2026-09-19

### Fixed

- Keep unused seasonality matrices out of the overview and unused intraday
  histories out of account-review downloads. Scope chart-history requests by
  account and date range while preserving source transitions, raw extrema,
  complete daily risk history and cash-flow reconciliation boundaries.
- Deduplicate macOS recovery copies into independent compressed file blobs,
  verify database and snapshot integrity before publication, and complete the
  backup before stopping the current application during deployment.
- Add separate, bounded retention planning with protected current/rollback
  runtimes, backup reference checks, stale-plan rejection and deletion journals.
  Keep legacy archives restorable and live account/artifact state untouched.

## [1.5.3] - 2026-09-19

### Fixed

- Treat Trading 212 transaction totals as fee-inclusive settlement cash in
  campaigns, diluted cost and capital recovery. Keep fees as a separate
  breakdown without deducting them again from net cash or closed-campaign P&L.
- Preserve independently known net amounts when fee-conversion evidence is
  missing, and invalidate the affected derived account artifacts.

## [1.5.2] - 2026-09-19

### Fixed

- Normalize foreign-settled transaction and CFD amounts into GBP with dated FX
  evidence. Preserve unavailable values through API, review and household
  projections when a reliable conversion is missing.
- Allocate CFD financing and dividend events once across partial closes, retain
  unassigned costs explicitly, and reconcile attribution to realised totals.
  Keep missing net amounts unavailable when the source omits the fee evidence
  needed to derive them.
- Count cash-flow verification from retained current-snapshot observations,
  independently of historical refresh-job counts.
- Backfill missed account-history dates from available market data, preserve
  identified broker observations, and retain reconciled cash flows when a
  same-day valuation is refreshed. Keep weekend observations on their actual
  dates and assign later cash movements to their actual valuation interval.
  Suppress returns and P&L across uncertain observation timing instead of
  recreating them in dashboard or review projections.
- Measure downside deviation against the return target so repeated equal
  losses do not incorrectly produce an unavailable Sortino ratio.
- Recover cancelled jobs after their worker lease expires, and keep scheduling
  services available when a fresh installation has no published snapshot yet.
- Diagnose bootstrap token mismatches, state-root isolation, source provenance
  and supported Node versions without claiming to have tested live providers.
  Keep schema inspection read-only and report its limits explicitly.
- Supervise all foreground processes and descendants, support linked Git
  worktrees in local service installation, and retain the selected Node path
  for launchd. Deployment readiness now requires a ready JSON result.
- Handle invalid watchlist/job requests, missing analysis resources and
  credential-store failures with controlled errors. Preserve exchange-qualified
  selections and refresh date-sensitive research and alert caches.
- Validate artifact provenance for binary reads and recover interrupted artifact
  metadata writes without changing stored content identities.
- Remove invalidated preview outputs before retries so a failed provider stage
  cannot republish stale results from an earlier checkpoint.
- Match semiannual financial comparisons to the same fiscal half, preserve
  period evidence in valuations, and keep missing filing facts unavailable.
- Use one common 20-session volume window and avoid options signals without
  usable open-interest or gamma evidence. Invalidate affected research caches.
- Validate security identifiers before replacing the durable catalog, reject
  non-finite CFD inputs and conflicting close adjustments, and normalize strict
  structured-output request schemas.

### Security

- Preserve credential isolation for custom installations, remove a secret-bearing
  command-line fallback, and redact validation failures on model-provider routes.
- Exclude environment-file variants from both backup paths, create private
  archives, and reject unsafe backup destinations and retention settings.

### Changed

- Remove unreachable legacy frontend modules and migrate relevant regression
  coverage to the active workspace code.
- Refresh the onboarding skill, installation and diagnostic runbooks, provider
  notices and metric documentation against the current application behavior.
- Update README product screenshots from an isolated simulated broker portfolio
  using current provider data and the current portfolio P&L presentation.
- Align the example intraday retention with the 210-day default, and strengthen
  release gates for deployment checks and validated release tags.

## [1.5.1] - 2026-09-19

### Fixed

- Distribute compact portfolio-chart date labels evenly across the full timeline
  instead of sampling the already-reduced desktop labels a second time. Preserve
  the first and last date, year labels and aligned ticks across linked panels.

## [1.5.0] - 2026-09-18

### Added

- Select allocation-ring slices or category names to keep category, GBP value
  and percentage visible. Inspect grouped categories and use keyboard or touch
  selection across country, industry and GICS views.
- Extend the default intraday retention to 210 days for six-month history;
  reconstruct from available historical market bars while preserving original
  broker observations and genuine daily-only history.

### Changed

- Show cash-flow-adjusted period net P&L on the overview, sharing the detailed
  performance view's accounting basis and verified cutoff.
- Use fixed display intervals of 10 minutes, 30 minutes, one hour, two hours
  and four hours for 1D, 5D, 1M, 3M and 6M. YTD follows its elapsed span; 1Y
  and All display daily observations without reducing calculation precision.
- Give P&L and drawdown charts more height and eight date ticks on wide panels,
  with adaptive spacing on smaller screens.
- Show complete, wrapping allocation names alongside values; all allocation
  bar backgrounds represent 100%, including the largest category.

### Fixed

- Draw dashed connectors only across empty display buckets instead of every
  missed collection slot. Keep original gaps, source metadata and financial
  calculations intact without inventing observations.
- Keep chart fills visually continuous across gaps while suppressing readings
  on connector and fill layers; preserve exact records below the chart.

## [1.4.8] - 2026-09-18

### Fixed

- Keep date and year on separate lines in portfolio history axes so labels fit
  narrow overview cards and mobile screens. Preserve intraday clock labels,
  full timestamps in tooltips, and the shared overview/performance timeline.

## [1.4.7] - 2026-09-18

### Fixed

- Make the overview value chart a compact version of the performance value
  layer, using the same verified accounting cutoff, sampled observations,
  contribution steps, gap connections, tooltips, and exact-record display.
- Preserve account and period when opening performance from the overview;
  keep range choices in the URL across reloads and browser navigation.
- Keep value change distinct from cash-flow-adjusted profit/loss. Show the
  cumulative-contribution baseline at short and long ranges alike.
- Replace the dense coverage strip with a shared, expandable missing-record
  explanation while keeping pending cash-flow cutoffs visible.

## [1.4.6] - 2026-09-18

### Fixed

- Offer optional Alpaca historical SIP and BOATS prices to reduce stale US
  overnight marks during account reconstruction. Yahoo remains the default
  and fallback, including foreign securities and currency conversion.
- Add test-before-save Alpaca settings, reversible enhancement controls, and
  operating-system credential storage without returning keys to the browser.
- Respect delayed-data access, pagination, nominal prices, completed bars,
  exchange holidays and daylight saving. Bound overnight quote carry to ten
  minutes, retain real gaps, and preserve original broker observations.
- Record reconstruction feed coverage and fallback reasons in immutable
  provenance artifacts; reuse incremental caches outside the checkout.

## [1.4.5] - 2026-09-18

### Fixed

- Apply quote freshness from the actual market open, including pre/post-market
  sessions, without giving hourly prices an extra opening-hour grace period.
- Choose the newest completed observation across minute and hourly feeds before
  checking freshness. Keep the existing hourly fallback budget without reverting
  to an older price, and normalize pence consistently for hourly-only history.
- Carry closed-market prices only when the latest completed trading session has
  adequate quote coverage. Replace obsolete model results on a complete replay
  while retaining original broker observations and immutable source artifacts.

## [1.4.4] - 2026-09-17

### Fixed

- Draw missing portfolio observations as dashed endpoint connections without
  estimated values, filled areas or disconnected point markers. Keep hover
  readings tied to recorded observations in overview and performance charts.
- Advance reconciled cash-flow evidence with each live price update when ledger,
  cash and verified position quantities are unchanged. Preserve the last verified
  accounting cutoff when an actual account change needs reconciliation.
- Align value, contributions, profit/loss, drawdown and headline metrics to one
  cutoff; retain orange contribution steps and cash-flow changes at every range.

## [1.4.3] - 2026-09-17

### Fixed

- Stop inserting reconstructed valuations into missed broker collection slots
  after live history begins, preventing artificial spikes in account value,
  period profit/loss and drawdown. Retain earlier reconstructed history and all
  original broker and model evidence without adjusting their values.
- Connect real observations across collection gaps of at most 30 minutes without
  inventing intermediate samples. Preserve longer outages, unknown cash-flow
  values and accurate coverage records in both overview and performance charts.

## [1.4.2] - 2026-09-16

### Fixed

- Keep scheduled live account collection when a half-hour performance task
  reaches the queue first; retry a busy current slot without replaying old slots.
- Read only active jobs and the relevant schedule records for admission and
  status, avoiding repeated loading of thousands of completed jobs.
- Reuse schedule reads for legacy and current refresh-state fields and keep the
  reported next attempt aligned with deferred collection.

## [1.4.1] - 2026-09-16

### Changed
- Rebuild the README around the current portfolio and research workspace, with reviewed broker-only demonstration screenshots and direct installation and guide links.
- Add a documentation index and practical portfolio, research, valuation, options, and data-convention guides.
- Align architecture, privacy, and recovery documentation with unified cash-flow-aware P&L, independent research lenses, source coverage, and retained macOS releases.
- Replace internal iteration names and obsolete interface screenshots with documentation for the shipped 1.x product.

## [1.4.0] - 2026-09-16

### Added

- Extend technical readings with trend, volatility, volume and price-position measures, and add comparable basic/diluted weighted share counts.
- Save model rationale with assumptions and show the source of default scenarios while preserving older model versions.
- Link broker cash-flow evidence to intraday NAV and unify portfolio value, net flows and profit/loss across time ranges.
- Provide closed broker-trade fixtures for preview attribution without mocking market, FX or research data.

### Fixed

- Keep missing cash-flow evidence distinct from zero and align portfolio headlines with the calculations shown in charts and records.

## [1.3.9] - 2026-09-16

### Fixed

- Build macOS upgrades in independent release directories while the active app remains available.
- Retain complete installed runtimes and restore them on cutover failures without rebuilding or downloading dependencies.
- Preserve credentials during deployment, verify a consistent state backup, and cover additional dynamic routes in the production smoke check.
- Record interrupted deployments for explicit recovery and serialize host upgrades with a process lock.
- Retain the supported Node 22 executable per release, isolate Python build environments, and expand service paths safely.

## [1.3.8] - 2026-09-16

### Fixed

- Include years on multi-year timelines and keep intraday labels in the exchange timezone.
- Use consistent dates in axis labels and chart readings while keeping single-session axes compact.
- Dismiss chart readouts before their enclosing dialog and give help dialogs an explicit keyboard focus target.

## [1.3.7] - 2026-09-16

### Fixed

- Stabilize scenario comparisons against the current price and preserve their actual relative distances.
- Edit assumptions in percentage units, preserve intermediate input safely, and compare changes using the same horizon.
- Keep model saves tied to the submitted inputs and prevent stale previews from being saved during recalculation.

## [1.3.6] - 2026-09-16

### Fixed

- Keep overview focused on a three-month price line, with company logos and research-list pinning in context.
- Separate price charts, technical readings and seasonality into navigable sections.
- Keep advanced chart controls in the full chart and enforce valid interval/range combinations.

## [1.3.5] - 2026-09-16

### Fixed

- Format chart percentages and large amounts consistently, including accessible chart readings.
- Show annual dividends as a line and distinguish incomplete years from full-year totals.
- Improve business-segment comparisons and financial-history scales without hiding missing observations.

## [1.3.4] - 2026-09-16

### Fixed

- Reuse research and price requests across views, cancel obsolete navigation requests, and retain only matching security data during refresh.
- Cache immutable research evidence by revision and serve compact overview and document responses without unrelated calculations.
- Limit overview prices to their visible three-month window and expose actual history coverage and server timing.

## [1.3.3] - 2026-09-16

### Fixed

- Correct historical market sessions and technical calculations across exchange holidays and partial trading days.
- Preserve filing evidence and use split-consistent real price histories for research calculations.

## [1.3.2] - 2026-09-16

### Fixed

- Coalesce identical in-flight research and artifact reads without serializing
  unrelated securities behind a network lock. Bound cached entries and avoid
  retaining failed requests as successful results.
- Revalidate immutable artifact and snapshot files when their file metadata
  changes so a previous successful read cannot hide a replaced or corrupt file.

## [1.3.1] - 2026-09-16

### Fixed

- Match company names, tickers, and spelling variants against verified security
  identities. Rank exact and relevant matches ahead of unrelated fuzzy results,
  and show up to three meaningful candidates in the add-security dialog.
- Keep an existing company-name index usable during provider outages, refresh
  it using the correct clock, and bound identity lookups and cache lifetimes.
- Keep displayed search results aligned with the current submitted input;
  cancel obsolete requests and allow an explicit retry of the same search.

## [1.3.0] - 2026-09-16

### Added

- Add financial facts with annual, quarterly, and trailing periods, business
  and geographic segments, filing references, and comparability checks.
- Add independent research workflows for forecasts, analyst evidence, company
  events, options structure, fund exposure, valuation, and research notes.
- Add saved valuation models with source assumptions and financial context,
  plus research comparisons and evidence-linked financial views.
- Add price history and events, seasonality sample selection, exchange-aware
  calendars, and corporate-action context.

### Fixed

- Keep missing evidence and incomplete history visible rather than replacing
  them with fabricated figures, and show the selected seasonality sample.
- Preserve the previous release's security, reference-data packaging, and
  authoritative-classification fixes throughout the research expansion.

## [1.2.0] - 2026-09-16

### Added

- Rebuild the portfolio workspace with account summaries, holdings and ETF
  look-through, performance comparisons, account journals, and independent
  security research views.
- Reconstruct portfolio value on a ten-minute intraday timeline, including
  available extended-hours prices, and preserve collected broker observations.
- Add an isolated broker preview that uses synthetic Trading 212 inputs with
  real market, FX, benchmark, and research providers.
- Expand official Vanguard and iShares holdings adapters while preserving
  bonds, cash, derivatives, and issuer exposure.

### Changed

- Introduce a consistent blue visual identity, light and dark themes,
  bilingual navigation, responsive layouts, and keyboard support.
- Organize research by financial meaning, reduce repeated explanatory copy,
  and keep metric definitions and provenance available in context.
- Display 1D, 5D, 1M, and 3M charts at fixed ten-minute, thirty-minute,
  hourly, and two-hour intervals while retaining ten-minute source records.

### Fixed

- Include reference data once in backend wheels and source distributions so
  rebuilding an installation archive succeeds with current build tooling.
- Preserve official and manually reviewed industry classifications when an
  expired company profile is refreshed from a public market-data provider.
- Keep performance hover cards stable and theme-aware; join compatible broker
  and reconstructed observations without hiding genuine missing-data gaps.
- Preserve exchange-qualified securities, quote and statement currencies,
  financial units, and missing values across research and account views.
- Correct holdings sorting, analyst rating bands, period alignment, account
  history coverage, review units, and classification enrichment.
- Preserve newer settings drafts during saves, report validation failures,
  and restore focus after closing nested overlays.

### Security

- Update Next.js, image-processing and YAML dependencies to patched releases,
  and update the test runner to a supported patched release. Keep the existing
  read-only broker, external-state, and operating-system credential boundaries.

## [1.1.0] - 2026-09-04

### Changed

- Redesign the analyst lens around an interactive five-band recommendation
  consensus, rating trends, recent firm actions, and revenue and EPS forecasts.
- Pair the prior 12 months of actual prices with clearly labelled low, mean,
  and high reference rays for Yahoo's approximately 12-month targets, plus
  target summaries and point-level hover details.

### Fixed

- Remove the repeated research evidence date from the overview signal card;
  the page-level freshness status remains the single source of that context.

## [1.0.8] - 2026-09-04

### Fixed

- Align the overview's account-review and research-signal cards by moving the
  research evidence date into a quiet footer beneath the signal rows.

## [1.0.7] - 2026-09-03

### Fixed

- Prefer the current typed market snapshot throughout the research workbench
  and freshness status, while retaining legacy market data only as a fallback.
- Compare account TWR with auto-adjusted VOO, QQQ, and VT series translated
  into GBP, and calculate VOO benchmark return and information ratio over the
  account's aligned daily valuation intervals.

## [1.0.6] - 2026-09-03

### Added

- Restore optional OpenCode and direct DeepSeek connections in Settings for
  fuzzy security search, automatic classification, and research summaries.

### Changed

- Keep account, market, and deterministic identity sources ahead of model use,
  and fall back to the other configured approved model service before an
  optional research request begins.
- Allow either OpenCode or direct DeepSeek to perform the final bounded entity
  resolution step with one web search, while preserving full operation without
  any model credentials.

## [1.0.5] - 2026-09-02

### Fixed

- Distinguish selected-period and cumulative net P&L in money-chart tooltips,
  keeping range-relative performance intact while making carried CFD results
  visible in the all-account context.

## [1.0.4] - 2026-09-01

### Changed

- Preserve real B, S, and T fill markers for previously held securities while
  they remain in the research watchlist, without adding historical tickers to
  the watchlist automatically.

## [1.0.3] - 2026-09-01

### Added

- Mark real Trading 212 fill days on held-security candlestick charts as B
  (buy only), S (sell only), or T (both directions), with account, order,
  quantity, and weighted-average fill details on hover.

### Fixed

- Keep the research overview candlestick chart fixed to its labelled one-month
  window while reserving draggable history for the dedicated technical view.

## [1.0.2] - 2026-09-01

### Added

- Make the research workbench's technical candlestick chart horizontally
  draggable, so shorter ranges can browse earlier sessions without refetching
  data or driving React updates during the gesture.

## [1.0.1] - 2026-09-01

### Fixed

- Render allocations, weights, shares, rates, volatility, margins, and other
  level percentages without a leading plus sign, while preserving explicit
  positive and negative signs for returns, P&L, drawdowns, growth, and other
  directional changes.

## [1.0.0] - 2026-09-01

### Added

- First public release of the local-first Trading Max portfolio application.
- Added read-only Trading 212 Invest and Stocks ISA ingestion, immutable
  snapshots, cash-flow-aware performance, ETF look-through, Security Master,
  GICS classification, and per-ticker research lenses.
- Added a responsive bilingual Next.js interface backed by FastAPI, durable
  refresh jobs, health/readiness views, backups, and safe restore.
- Added OS credential-store-backed integration settings and an agent-owned
  local onboarding flow that keeps credentials out of chat, files, and logs.
- Added Apache-2.0 licensing, provider attribution, governance, contribution,
  security, privacy, support, and release checks.
- Enforce one SemVer increment and one dated changelog release on every pull
  request, then create an annotated tag and dispatch the complete source
  release pipeline after the protected main-branch CI succeeds.

### Fixed

- Connect internal collection gaps in the overview broker-value chart with
  dashed evidence bridges while keeping leading, trailing, and observed
  intervals visually distinct.
- Resolve historical prices by exact ISIN cross-listing and quote currency,
  preventing sparse broker trade prices from concentrating multi-day returns
  into a false jump on the next trade date.
- Fail historical NAV reconstruction when a held security lacks market prices
  instead of silently carrying a transaction price across unpriced dates.
