# Threat model

This page covers the production profile in [Advanced macOS service deployment](../../deploy/macos/README.md)
on the Mac mini with a personal tailnet, the OVH package in [admin](../../admin/README.md) and the
release chain. It was checked against `4f4c326c` (1.98.9) and read-only GitHub settings on
19 December 2026. Update it in the same pull request when an entry point, credential, outbound data
flow or build trust changes.

Each boundary table lists the STRIDE threats that apply (spoofing, tampering, repudiation,
information disclosure, denial of service and elevation of privilege). Risk is H, M or L against the
[review calibration](../../AGENTS.md#scope-and-review). **Verified** records a confirmed control.
**Gap** records a control or evidence gap. TODO IDs refer to the owner's plan. N1 to N5 are
[suggested new items](#suggested-new-items). See the [response exercise](response-exercise.md)
for a synthetic incident involving a Settings change.

## Data flow

```mermaid
flowchart LR
  subgraph Devices["Owner and shared devices"]
    Browser["Browser and PWA"]
    IOS["Internal iPhone app"]
  end
  subgraph Tailnet["Tailnet ingress"]
    ServeMac["Serve on Mac<br/>:443 web, :8443 bridge"]
    ServeVPS["Serve on VPS<br/>:8443 dashboard"]
  end
  subgraph Mac["Mac mini, owner's macOS account"]
    Web["Next.js web<br/>127.0.0.1:3413"]
    API["Hub API<br/>127.0.0.1:8421"]
    Worker["Worker"]
    Bridge["Diagnostic bridge<br/>127.0.0.1:18421"]
    Store[("State root<br/>and Keychain")]
    Runner["ops self-hosted runner"]
  end
  subgraph VPS["OVH VPS, tm-admin"]
    Dash["Dashboard<br/>127.0.0.1:18422"]
    Probe["Probe and weekly mailer"]
  end
  subgraph Third["Third-party services"]
    T212["Trading 212"]
    Market["Yahoo-compatible<br/>and public data"]
    Models["OpenAI, ChatGPT,<br/>Anthropic, Google"]
    Gateway["Max Connect gateway"]
    Agent["External agent<br/>such as Muse"]
    HC["Healthchecks.io"]
    Resend["Resend"]
  end
  subgraph GH["GitHub"]
    Product["trading-max<br/>source, Actions, Releases"]
    Ops["trading-max-ops"]
  end

  Browser -->|B1| ServeMac
  IOS -->|B13 connected only| ServeMac
  ServeMac -->|B2| Web
  Web -->|"B3 shared or device bearer"| API
  API --- Store
  Worker --- Store
  Worker -->|B5| T212
  Worker -->|B6| Market
  API -->|B6| Market
  API -->|B7| Models
  Worker -->|B7| Models
  API -->|"B8 outbound WSS"| Gateway
  Agent -->|B8| Gateway
  Probe -->|"B9 admin bearer<br/>via Serve :8443"| Bridge
  Bridge --> API
  Browser -->|B10| ServeVPS --> Dash
  Probe -->|B11| HC
  Probe -->|B11| Resend
  Ops -->|"B12 job"| Runner
  Product -->|"B12 release"| Runner
  Runner -->|"B4 build, cut over"| Web
```

## B1 · Tailnet and Tailscale Serve

Tailscale sharing is the only admission control for the product (owner decision Q45).

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | An admitted node acts as the owner | WireGuard node keys, tailnet policy and sharing | The product has no user check ([ADR-0140](../adr/0140-device-sessions.md)). **Gap.** Production access is broader than intended and the full policy needs owner review | H | SEC-6, SEC-7 |
| I | Public exposure through Funnel | Bridge and dashboard reject `Tailscale-Funnel-Request` ([bridge.py](../../admin/src/trading_max_admin/bridge.py), [dashboard.py](../../admin/src/trading_max_admin/dashboard.py)) | The product web has no Funnel check. **Verified (2026-12-19).** Serve was private and Funnel was inactive | M | SEC-7 |
| E | Tailscale client flaw on the Hub | Vendor updates | Production Tailscale is behind a security release | M | AUD-4.7 (parked) |
| D | Tailnet or coordination outage | Loopback use on the Mac keeps working | Remote access stops | L | REM-1 (parked) |

## B2 · Browser and PWA to Next.js web

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | DNS rebinding or forged `Host` | Host allowlist from Tailscale discovery, checked before Next.js routing. Duplicate `Host` and `CONNECT` get 403 ([ADR-0033](../adr/0033-local-runtime-and-upgrade-invariants.md), [ADR-0034](../adr/0034-macos-host-deployment-and-release-manager.md), [ADR-0110](../adr/0110-web-security-headers-and-host-policy.md)) | The allowlist fails open when discovery is incomplete, which reopens rebinding. The web then reports `host_guard: "degraded"` and the admin dashboard shows it | M | AUD-3.1 (done) |
| T | Cross-site writes | [`validateWriteRequest`](../../apps/web/lib/backend-proxy.ts) rejects cross-site fetch metadata. In session mode browser writes require same-origin evidence and enrollment requires a valid Origin. Private HTTPS rewrites follow host policy | An admitted non-browser client can present these headers and enroll | M | ARCH-4 |
| E | An admitted device or unlocked phone has full product rights | Opt-in browser sessions are HttpOnly and individually revocable ([backend.ts](../../apps/web/lib/backend.ts)). Connected AI management is loopback-only ([route](../../apps/web/app/api/backend/settings/connected-ai/route.ts)) | Admitted devices can change Trading 212 keys, model keys and routes, ChatGPT login and conversations. They can re-enroll until removed from the network. A route or login set by an intruder outlives removal of the device. The owner kept Settings writable from every address in AUD-3.1. MaxAI stays hidden (MX-24) | H | SEC-6, ARCH-4, N4 |
| I | Cached portfolio data on a lost phone | `localStorage` snapshot cache with 32 entries, 768 KB and a 24-hour age checked on read ([snapshot-cache.ts](../../apps/web/lib/snapshot-cache.ts)). No service worker. Settings secrets stay out of client caches ([ADR-0089](../adr/0089-settings-credential-isolation.md)) | With sessions enabled, active pages clear cached data on a failed session check (401). Offline or suspended devices retain local copies until they reconnect | M | SEC-6 |
| I | Script injection | CSP restricts connections to the same origin, permits same-origin, data and blob images, and blocks framing in both directions. The logo proxy accepts raster images from allowlisted origins ([ADR-0110](../adr/0110-web-security-headers-and-host-policy.md), [ADR-0101](../adr/0101-company-logo-proxy-resolution-and-safety.md)) | `script-src` keeps `'unsafe-inline'` because Next.js bootstrap scripts carry no nonce | L | none |
| E | A Next.js flaw gives code execution in the web process | Daily advisory scan (CI-3), 7-day Dependabot cooldown, known-bad Next.js versions ignored | The default web service holds the shared write token. With sessions enabled, `run-web.sh` withholds both tokens. Node still runs as the same OS user and handles active sessions | H | ARCH-4, DEP-1 (parked) |
| D | Oversized bodies | 1,000,000-byte write ceiling and 512 bytes for browser events, counted before parsing ([ADR-0143](../adr/0143-request-body-limits.md)) | None known | L | AUD-3.8 (done) |
| R | Unattributed changes | The [local Settings audit](../adr/0159-settings-changes.md) records the authenticated session ID or `local`. Diagnostics receive only the change code and UTC time | Multiple people can use one browser session | M | SEC-6, N4 |

## B3 · Next.js web to Hub API

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | A local process calls the API | Loopback bind ([config.py](../../hub/api/trading_max_api/config.py)). In production the API accepts loopback `Host`, allowed origins and same-site fetch metadata ([app.py](../../hub/api/trading_max_api/app.py)). Session-mode browser requests require a valid session. Legacy writes need the shared bearer until Hub-wide cutover ([dependencies.py](../../hub/api/trading_max_api/routes/dependencies.py)) | Direct loopback reads remain open until cutover. A local process can enroll | H | ARCH-4, AUD-3.7 |
| E | Legacy access during rollout | [Device sessions](../adr/0140-device-sessions.md) are opt-in with `TRADING_MAX_WEB_SESSIONS=1`. A five-minute deployment proof authorizes four fixed GET requests | Direct product clients keep legacy access until `TRADING_MAX_REQUIRE_DEVICE_SESSIONS=true` | M | SEC-6 |
| I | Product credentials reach admin data | `/admin/v1/*` rejects product tokens, browser headers and methods other than GET. The web has no route to it ([admin.py](../../hub/api/trading_max_api/routes/admin.py), [ADR-0115](../adr/0115-hub-diagnostics-and-admin-api.md)) | None known | L | none |
| D | Request floods and model cost | Body limits in both tiers. 30 writes a minute per client and path on profile, integration, LLM provider and CFD routes. Model spend reserved before dispatch with $3 a day and $30 a month by default, two concurrent turns and six a minute ([ADR-0145](../adr/0145-model-spending-limits.md)) | The write limiter keys on the client address, which is always the web proxy | L | AUD-3.8 |
| R | Logs leak or lose evidence | JSONL logs in mode 0600 with a field allow-list and redaction ([ADR-0011](../adr/0011-log-redaction-boundaries.md), [ADR-0042](../adr/0042-log-redaction-caller-and-dependency-contracts.md), [log redaction](../operations/logging-redaction.md)) | Logs rotate at 16 MiB × 5 files | L | none |

## B4 · Mac mini host

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| E | A CI job runs with the service account's rights | The deploy controller only accepts a verified release (B12) | **Gap.** The production runner lacks privilege isolation | H | AUD-3.7 |
| I | Another local user reads state or secrets | State root under `~/Library`, `secrets/` at 0700 and its files at 0600 ([deploy/macos](../../deploy/macos/README.md)) | AUD-3.7 recorded `~/Services/trading-max` at 0755. Loopback API and web are open to every local user (B3) | M | AUD-3.7 |
| I | Keychain access | Credentials in the login Keychain under `com.engram.trading-max.credentials`. Writes never put secrets in argv ([ADR-0027](../adr/0027-oauth-credentials-and-redaction.md)) | **Gap.** The credential access policy needs on-host owner verification | M | N2 |
| I | Theft of the Mac | None in the product | **Verified (2026-12-19).** Disk encryption is active. Recheck automatic sign-in after host changes | M | N2 |
| T | State corruption | Content-addressed artifacts with digest checks ([ADR-0120](../adr/0120-artifact-digest-verification-per-file-stamp.md)), SQLite version gate (AUD-3.3), recoverable cutover (AUD-3.6, [ADR-0152](../adr/0152-rollback-hold-and-smoke.md)) | None known | L | none |
| D | Disk failure | Disk headroom alerts ([ADR-0115](../adr/0115-hub-diagnostics-and-admin-api.md)) | Scheduled backups ended in 1.97.16. [Local upgrade backups](../../PRIVACY.md#retention-export-and-deletion) on the same disk cannot recover from its loss | H | BAK-RB (parked) |

## B5 · Hub to Trading 212

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | Requests reach a fake API | Pinned HTTPS base URLs for live and demo with redirects off ([trading212.py](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py)) | Export downloads follow redirects without credentials | L | none |
| I | API key leak | Key in the Keychain and never returned to the browser ([PRIVACY.md](../../PRIVACY.md)). Export links are redacted from logs (OBS-2) | None known | L | none |
| E | A leaked key can trade | The Hub only reads | **Gap.** The owner needs to confirm production credentials are read-only | M | N2 |
| T | Wrong broker figures | Balance reconciliation and strict snapshot checks ([ADR-0018](../adr/0018-trading212-broker-sync-and-reconciliation.md), [ADR-0048](../adr/0048-trading212-csv-and-balance-conventions.md)) | None known | L | none |
| D | Rate limits or outage | Request pacing ([ADR-0018](../adr/0018-trading212-broker-sync-and-reconciliation.md)) and `account_refresh_failed` alerts | Data goes stale | L | none |

## B6 · Hub to market data

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| I | Queries reveal holdings and watchlist | Listed in [PRIVACY.md](../../PRIVACY.md). Logos go through the server proxy | Yahoo-compatible hosts, OpenFIGI, SEC EDGAR, optional Alpaca and EODHD, and logo services see tickers and identifiers | M | accepted |
| T | Wrong or manipulated prices | HTTPS, freshness and coverage clocks ([ADR-0016](../adr/0016-source-freshness-and-coverage-clocks.md)) and quote provenance | Unauthenticated third-party data feeds valuations and alerts | M | MD-2 |
| S | SSRF through the logo proxy | Raster-only, allowlisted HTTPS origins and checked redirects ([ADR-0101](../adr/0101-company-logo-proxy-resolution-and-safety.md)) | None known | L | none |
| D | Throttling | The sector monitor pauses on rate limits. `data_source_stale` alerts ([ADR-0115](../adr/0115-hub-diagnostics-and-admin-api.md)) | Data goes stale | L | none |

## B7 · Hub to model providers

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | Requests reach a lookalike endpoint | Pinned HTTPS base URLs. Local models only on loopback with a port ([llm_routing.py](../../hub/api/trading_max_api/llm_routing.py)). Ambient OpenAI organisation and project headers removed ([ADR-0009](../adr/0009-llm-providers-and-pi-device-login.md)) | None known | L | none |
| S | ChatGPT device login with an intruder's account | Fixed verification page, 15-minute deadline and redirects off ([ADR-0133](../adr/0133-python-device-login.md)). The code shows in Settings ([SECURITY.md](../../SECURITY.md)) | Any admitted device can start and finish a login (B2) | H | SEC-6, N4 |
| I | Portfolio context reaches a provider | Opt-in consent bound to the destination ([ADR-0021](../adr/0021-assistant-consent-routing-and-runtime.md), [ADR-0051](../adr/0051-assistant-consent-lifecycle.md)). Authorization rechecked before headers and body leave ([ADR-0009](../adr/0009-llm-providers-and-pi-device-login.md)) | Providers keep data under their own terms | M | documented |
| T | Prompt injection through news or filings | Tools are read-only ([tools.py](../../hub/api/trading_max_api/agent/tools.py)). CSP blocks beacons | Injected text can steer answers. MaxAI stays hidden until evaluation passes | M | MX-24 |
| I | Credential leak | Keys and OAuth tokens in the Keychain, refresh serialized across processes ([ADR-0027](../adr/0027-oauth-credentials-and-redaction.md)) | Older installations may retain unused provider keys in the secrets file. The product no longer reads them | M | N3 |
| D | Cost exhaustion | Spend reservation, concurrency, rate limit and circuit breaker ([ADR-0145](../adr/0145-model-spending-limits.md)) | None known | L | SEC-3, SEC-3b (done) |

## B8 · Hub to Max Connect and external agents

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | A fake gateway | Outbound WSS to the fixed `connect.tradingmax.engramai.co` origin from `max-connector` 0.2.0, pinned by SHA-256 in `uv.lock` ([ADR-0147](../adr/0147-connected-ai.md)) | None known | L | none |
| E | Remote change of sharing | Management requires direct loopback in the web route and the API ([connected_ai.py](../../hub/api/trading_max_api/routes/connected_ai.py)) | None known | L | none |
| I | An agent learns holdings | Off by default. Grants limited to `portfolio.read` and `ratios`. No amounts, quantities or account IDs ([PRIVACY.md](../../PRIVACY.md)) | Symbols, weights and returns reveal holdings. Agent providers keep replies | M | accepted |
| T | Gateway compromise | Binding rechecked on each call. Pause, revoke or disconnect | A compromised gateway can read every ratio fact while linked. **Gap.** Gateway hosting and access controls need owner verification | M | CON-1b follow-ups |
| R | Disputed agent calls | The gateway keeps call metadata for 30 days. The Hub keeps up to 4,096 shared facts | None known | L | none |
| D | Call floods | Short connection timeouts | No Hub-side limit on connector calls in [manager.py](../../hub/api/trading_max_api/connector/manager.py). **Gap.** Gateway limits need owner verification | L | CON-1b follow-ups |

## B9 · OVH probe to Hub admin API

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | A forged probe | One revocable Hub-local bearer stored as a salted HMAC ([admin credentials](../operations/admin-credentials.md)). The bridge accepts only probe addresses forwarded by Serve over HTTPS, without Funnel or browser headers, on two fixed paths ([bridge.py](../../admin/src/trading_max_admin/bridge.py)) | None known | L | none |
| I | Admin data leaks | Fixed issue codes, impacts and timestamps, latency, model spend and disk, with no amounts or job IDs ([ADR-0115](../adr/0115-hub-diagnostics-and-admin-api.md), [ADR-0151](../adr/0151-performance.md)) | None known | L | none |
| T | False health | A second Healthchecks.io check reports readback even when the Hub is down ([admin](../../admin/README.md)) | A compromised Hub can report healthy | L | none |
| D | Probe failure | Loss of visibility shows after six minutes | None known | L | ARCH-7 |

## B10 · OVH host and dashboard

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | Someone else opens the dashboard | Serve on the VPS. `Tailscale-User-Login` must equal `OWNER_LOGIN`, plus HTTP Basic compared in constant time ([dashboard.py](../../admin/src/trading_max_admin/dashboard.py)) | None known | L | none |
| E | A service compromise spreads | Locked `tm-admin` account, systemd sandboxing, 128 MiB limit and encrypted credentials ([unit](../../admin/deploy/trading-max-admin.service)) | **Verified (2026-12-19).** SSH is restricted to private access and the service listeners were reviewed | M | N2 |
| I | A VPS compromise reaches the Hub | The admin bearer reads diagnostics only | **Gap.** The production ingress isolation check failed (B1) | H | SEC-7 |
| R | Lost incident history | 30 days of incidents in `ops.db` | None known | L | none |

## B11 · OVH to Healthchecks.io and Resend

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | False heartbeats | Ping URLs encrypted with `systemd-creds`, fixed `https://hc-ping.com/` prefix and empty POSTs only ([transport.py](../../admin/src/trading_max_admin/transport.py)) | A leaked URL can mask an outage | L | none |
| I | Mail content | Counts, disk figures and the private dashboard address. The send-only key is limited to `notify.engramai.co`. DKIM and SPF pass (OBS-7) | Resend and the mailbox see the tailnet host name. **Gap.** The sending domain lacks DMARC enforcement | L | N2 |
| D | Lost or duplicate mail | Week-keyed idempotency and a `weekly_reports` receipt ([admin](../../admin/README.md)) | One duplicate is possible after a missing receipt | L | none |

## B12 · GitHub to production

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | A stolen admin account or automated session merges to `main` | [CI required](../adr/0154-ci-required.md) aggregates the required PR jobs. Secret scanning with push protection | Repository admins can change protection. Review approval rules and administrator access separately from CI results | H | AUD-3.7, N5 |
| T | A malicious dependency or action | Actions pinned by SHA, 7-day Dependabot cooldown, gitleaks, `pip-audit`, `npm audit`, CodeQL and a daily advisory scan. Production runs `npm ci --ignore-scripts` with an empty allowlist ([ADR-0034](../adr/0034-macos-host-deployment-and-release-manager.md)) | The build runs on the production host with the service user's access | H | CI-4, AUD-3.7 |
| T | A tampered release | The release holds the source bundle, checksum and SPDX SBOM, with build provenance for the public bundle ([publish-release.yml](../../.github/workflows/publish-release.yml)). The ops deploy accepts only a published, non-prerelease release whose tag matches product `main` | Production rebuilds from Git and checks no signature or attestation | M | CI-4 |
| E | A public pull request reaches the runner | The runner is registered to the private ops repository. The product repository has none. First-time fork contributors need approval | Recheck repository access when runner groups change | M | SEC-11 |
| R | Unknown deploy author | Actions logs, deployment journals under `deployments/` and the rollback hold ([ADR-0152](../adr/0152-rollback-hold-and-smoke.md)) | None known | L | none |
| D | A bad release | Smoke gate and automatic rollback ([ADR-0043](../adr/0043-macos-release-rollback-and-log-rotation.md), [ADR-0152](../adr/0152-rollback-hold-and-smoke.md)) | None known | L | REL-1 |

## B13 · iPhone reader contract

The [internal app](../../apps/ios/README.md) offers a fictional sample without
enrollment or network access. Connecting uses the existing private HTTPS web
origin. The [native route](../../apps/web/app/api/ios/[...path]/route.ts) forwards
enrollment and fixed reads. Reads require the device bearer. The app keeps
portfolio data in memory and uses neither a persistent portfolio cache nor APNs.

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S, E | An admitted device impersonates the owner | [Per-device sessions](../adr/0140-device-sessions.md) can be revoked. The iOS marker distinguishes traffic only | The reader is read-only but its session has full product rights. An admitted device can enroll again | H | SEC-6 |
| T | Summaries mix publications | The [reader](../../apps/ios/HubReader.swift) pins both summaries to one run and checks the returned view and ID. [Contract tests](../../apps/ios/tests/ReadContract.swift) use synthetic replies | Device comparison against the same snapshot is pending | M | IOS-1 |
| R | A change is disputed | Local Settings audit identifies the session | A session cannot identify the person holding the phone | M | SEC-6 |
| I | A lost device exposes portfolio data | The [device-only Keychain item](../../apps/ios/App/Device.swift) requires a passcode and user presence. The app locks in the background. A 401 or missing session triggers [local removal](../../apps/ios/App/Workspace.swift) | Revocation requires connectivity. Verify the lock, Keychain and time to hide figures on hardware | M | IOS-2 |
| D | Storage unavailable | A failed foreground session check hides figures and allows retry on temporary errors. The [Hub](../../hub/api/tests/test_ios_read_contract.py) checks revocation before conditional reads | Fresh summaries are unavailable until recovery | L | IOS-4 |

## High risks

| Risk | Boundaries | TODO |
|---|---|---|
| A merge reaches production through an administrator account with Keychain access | B4, B12 | AUD-3.7, CI-4, N5 |
| An admitted device can read portfolio data and make credential, model-route and login changes that outlive its removal | B1, B2, B7, B13 | SEC-6, ARCH-4, N4 |
| Direct product reads on loopback need no credential before cutover | B3, B4 | ARCH-4, AUD-3.7 |
| Production ingress lacks isolation | B1, B10 | SEC-7 |
| The web process shares the Hub OS account and holds the write token by default | B2, B7 | ARCH-4 |
| No scheduled backups | B4 | BAK-RB (parked) |

## Suggested new items

| ID | Item | Done when |
|---|---|---|
| N1 | Least-privilege tailnet policy | Only owner and shared devices reach Mac `:443`. The VPS reaches only Mac `:8443`. Funnel is off on both hosts. A request from the VPS to Mac `:443` fails |
| N2 | Record production configuration | The owner verifies credential access, automatic sign-in and broker key scopes. The mail authentication policy is enforced |
| N3 | Narrow the web environment | Done (SEC-9). `run-web.sh` passes only the variables the web uses and `provider_runtime.py` no longer reads provider keys from the environment. The production env file holds no provider keys |
| N4 | [Record sensitive Settings changes](../adr/0159-settings-changes.md) (SEC-10) | Changes to broker credentials, model keys and routes, ChatGPT login and device sessions create a diagnostic event with a fixed code and no values, shown on the admin dashboard and in the weekly email |
| N5 | Scope admin and automation credentials | Each repository has the fewest admin accounts needed. Automated sessions use repository-scoped tokens without admin rights |
