# Threat model

This page covers the production profile in [Advanced macOS service deployment](../../deploy/macos/README.md)
on the Mac mini with a personal tailnet, the OVH package in [admin](../../admin/README.md) and the
release chain. It was checked against `4f4c326c` (1.98.9) and read-only GitHub settings on
19 December 2026. Update it in the same pull request when an entry point, credential, outbound data
flow or build trust changes.

Each boundary table lists the STRIDE threats that apply (spoofing, tampering, repudiation,
information disclosure, denial of service and elevation of privilege). Risk is H, M or L against the
[review calibration](../../AGENTS.md#scope-and-review). **Unverified** marks a claim the repository
cannot settle and names the check that settles it. TODO IDs refer to the owner's plan. N1 to N5 are
[suggested new items](#suggested-new-items).

## Data flow

```mermaid
flowchart LR
  subgraph Devices["Owner and shared devices"]
    Browser["Browser and PWA"]
    IOS["iOS App (planned)"]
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
  IOS -.->|B13| ServeMac
  ServeMac -->|B2| Web
  Web -->|"B3 shared bearer"| API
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
| S | An admitted node acts as the owner | WireGuard node keys, tailnet policy and sharing | The product has no user check ([ADR-0140](../adr/0140-device-sessions.md)). **Unverified** which nodes the policy lets reach Mac `:443`, the VPS included (check the admin-console policy and request Mac `:443` from the VPS) | H | SEC-6, N1 |
| I | Public exposure through Funnel | Bridge and dashboard reject `Tailscale-Funnel-Request` ([bridge.py](../../admin/src/trading_max_admin/bridge.py), [dashboard.py](../../admin/src/trading_max_admin/dashboard.py)) | The product web has no Funnel check. **Unverified** Funnel state (run `tailscale funnel status` on both hosts) | M | N1 |
| E | Tailscale client flaw on the Hub | Vendor updates | Production Tailscale is behind a security release | M | AUD-4.7 (parked) |
| D | Tailnet or coordination outage | Loopback use on the Mac keeps working | Remote access stops | L | REM-1 (parked) |

## B2 · Browser and PWA to Next.js web

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | DNS rebinding or forged `Host` | Host allowlist from Tailscale discovery, checked before Next.js routing. Duplicate `Host` and `CONNECT` get 403 ([ADR-0033](../adr/0033-local-runtime-and-upgrade-invariants.md), [ADR-0034](../adr/0034-macos-host-deployment-and-release-manager.md), [ADR-0110](../adr/0110-web-security-headers-and-host-policy.md)) | The allowlist fails open when discovery is incomplete, which reopens rebinding. The web then reports `host_guard: "degraded"` and the admin dashboard shows it | M | AUD-3.1 (done) |
| T | Cross-site writes | [`validateWriteRequest`](../../apps/web/lib/backend-proxy.ts) accepts `same-origin` or `none` fetch metadata, else an exact `Origin`, and JSON media types | Requests with neither header pass by design, so any admitted non-browser client can write | M | ARCH-4 |
| E | An admitted device or unlocked phone uses the shared write bearer | The bearer stays server-side ([backend.ts](../../apps/web/lib/backend.ts)). Connected AI management is loopback-only ([route](../../apps/web/app/api/backend/settings/connected-ai/route.ts)) | Every other read and write is open, including Trading 212 keys, model keys and routes, ChatGPT login and conversation deletion. A route or login set by an intruder outlives removal of the device. The owner kept Settings writable from every address in AUD-3.1. MaxAI stays hidden (MX-24) | H | SEC-6, ARCH-4, N4 |
| I | Cached portfolio data on a lost phone | `localStorage` snapshot cache with 32 entries, 768 KB and a 24-hour age checked on read ([snapshot-cache.ts](../../apps/web/lib/snapshot-cache.ts)). No service worker. Settings secrets stay out of client caches ([ADR-0089](../adr/0089-settings-credential-isolation.md)) | Data stays on the device until the next visit. Accepted in Q45 | M | SEC-6 clears it on revocation |
| I | Script injection | CSP limits `connect-src`, `img-src` and framing to the same origin. The logo proxy accepts raster images from allowlisted origins ([ADR-0110](../adr/0110-web-security-headers-and-host-policy.md), [ADR-0101](../adr/0101-company-logo-proxy-resolution-and-safety.md)) | `script-src` keeps `'unsafe-inline'` because Next.js bootstrap scripts carry no nonce | L | none |
| E | A Next.js flaw gives code execution in the web process | Daily advisory scan (CI-3), 7-day Dependabot cooldown, known-bad Next.js versions ignored | [run-web.sh](../../deploy/macos/run-web.sh) exports the whole secrets env file, so the process holds the write bearer and any provider key left there. **Unverified** which keys remain (list key names in `secrets/trading_max.env` without values) | H | ARCH-4, DEP-1 (parked), N3 |
| D | Oversized bodies | 1,000,000-byte write ceiling and 512 bytes for browser events, counted before parsing ([ADR-0143](../adr/0143-request-body-limits.md)) | None known | L | AUD-3.8 (done) |
| R | Unattributed changes | The API request log records route template, status and `caller` ([app.py](../../hub/api/trading_max_api/app.py)) | No device identity until device sessions are enforced | M | SEC-6, N4 |

## B3 · Next.js web to Hub API

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | A local process calls the API | Loopback bind ([config.py](../../hub/api/trading_max_api/config.py)). In production the API accepts loopback `Host`, allowed origins and same-site fetch metadata ([app.py](../../hub/api/trading_max_api/app.py)). Writes need the shared bearer, compared in constant time ([dependencies.py](../../hub/api/trading_max_api/routes/dependencies.py)) | Product reads need no credential, so any local process or user can read portfolio, research and conversations | H | ARCH-4, AUD-3.7 |
| E | One bearer for every client | Device session table and routes exist ([ADR-0140](../adr/0140-device-sessions.md)). `require_device_sessions` is false and has no setting yet | Rotating the bearer affects every browser | M | SEC-6 |
| I | Product credentials reach admin data | `/admin/v1/*` rejects product tokens, browser headers and methods other than GET. The web has no route to it ([admin.py](../../hub/api/trading_max_api/routes/admin.py), [ADR-0115](../adr/0115-hub-diagnostics-and-admin-api.md)) | None known | L | none |
| D | Request floods and model cost | Body limits in both tiers. 30 writes a minute per client and path on profile, integration, LLM provider and CFD routes. Model spend reserved before dispatch with $3 a day and $30 a month by default, two concurrent turns and six a minute ([ADR-0145](../adr/0145-model-spending-limits.md)) | The write limiter keys on the client address, which is always the web proxy | L | AUD-3.8 |
| R | Logs leak or lose evidence | JSONL logs in mode 0600 with a field allow-list and redaction ([ADR-0011](../adr/0011-log-redaction-boundaries.md), [ADR-0042](../adr/0042-log-redaction-caller-and-dependency-contracts.md), [log redaction](../operations/logging-redaction.md)) | Logs rotate at 16 MiB × 5 files | L | none |

## B4 · Mac mini host

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| E | A CI job runs with the service account's rights | The deploy controller only accepts a verified release (B12) | AUD-3.7 found on 4 December that the runner runs as the service user, an administrator with passwordless `sudo`. A job can read the Keychain and state and become root. **Unverified** current state (check the runner service user and its `sudo -l`) | H | AUD-3.7 |
| I | Another local user reads state or secrets | State root under `~/Library`, `secrets/` at 0700 and its files at 0600 ([deploy/macos](../../deploy/macos/README.md)) | AUD-3.7 recorded `~/Services/trading-max` at 0755. Loopback API and web are open to every local user (B3) | M | AUD-3.7 |
| I | Keychain access | Credentials in the login Keychain under `com.engram.trading-max.credentials`. Writes never put secrets in argv ([ADR-0027](../adr/0027-oauth-credentials-and-redaction.md)) | **Unverified** the item access control list (check Keychain Access) | M | N2 |
| I | Theft of the Mac | None in the product | LaunchAgents need a signed-in session. **Unverified** FileVault and automatic login (check `fdesetup status` and login settings) | M | N2 |
| T | State corruption | Content-addressed artifacts with digest checks ([ADR-0120](../adr/0120-artifact-digest-verification-per-file-stamp.md)), SQLite version gate (AUD-3.3), recoverable cutover (AUD-3.6, [ADR-0152](../adr/0152-rollback-hold-and-smoke.md)) | None known | L | none |
| D | Disk failure | Disk headroom alerts ([ADR-0115](../adr/0115-hub-diagnostics-and-admin-api.md)) | No backups since 1.97.16 ([PRIVACY.md](../../PRIVACY.md)). A failed disk loses all history | H | BAK-RB (parked) |

## B5 · Hub to Trading 212

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | Requests reach a fake API | Pinned HTTPS base URLs for live and demo with redirects off ([trading212.py](../../hub/backend/src/trading_max/ingestion/brokers/trading212.py)) | Export downloads follow redirects without credentials | L | none |
| I | API key leak | Key in the Keychain and never returned to the browser ([PRIVACY.md](../../PRIVACY.md)). Export links are redacted from logs (OBS-2) | None known | L | none |
| E | A leaked key can trade | The Hub only reads | **Unverified** the key's permission scopes in Trading 212 (read scopes suffice) | M | N2 |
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
| I | Credential leak | Keys and OAuth tokens in the Keychain, refresh serialized across processes ([ADR-0027](../adr/0027-oauth-credentials-and-redaction.md)) | Background work still falls back to `OPENAI_API_KEY` and similar variables ([provider_runtime.py](../../hub/api/trading_max_api/provider_runtime.py)) | M | N3 |
| D | Cost exhaustion | Spend reservation, concurrency, rate limit and circuit breaker ([ADR-0145](../adr/0145-model-spending-limits.md)) | None known | L | SEC-3, SEC-3b (done) |

## B8 · Hub to Max Connect and external agents

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | A fake gateway | Outbound WSS to the fixed `connect.tradingmax.engramai.co` origin from `max-connector` 0.2.0, pinned by SHA-256 in `uv.lock` ([ADR-0147](../adr/0147-connected-ai.md)) | None known | L | none |
| E | Remote change of sharing | Management requires direct loopback in the web route and the API ([connected_ai.py](../../hub/api/trading_max_api/routes/connected_ai.py)) | None known | L | none |
| I | An agent learns holdings | Off by default. Grants limited to `portfolio.read` and `ratios`. No amounts, quantities or account IDs ([PRIVACY.md](../../PRIVACY.md)) | Symbols, weights and returns reveal holdings. Agent providers keep replies | M | accepted |
| T | Gateway compromise | Binding rechecked on each call. Pause, revoke or disconnect | A compromised gateway can read every ratio fact while linked. **Unverified** gateway hosting and access control, which sit outside this repository | M | CON-1b follow-ups |
| R | Disputed agent calls | The gateway keeps call metadata for 30 days. The Hub keeps up to 4,096 shared facts | None known | L | none |
| D | Call floods | Short connection timeouts | No Hub-side limit on connector calls in [manager.py](../../hub/api/trading_max_api/connector/manager.py). **Unverified** gateway limits | L | none |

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
| E | A service compromise spreads | Locked `tm-admin` account, systemd sandboxing, 128 MiB limit and encrypted credentials ([unit](../../admin/deploy/trading-max-admin.service)) | **Unverified** other sites and SSH exposure on the VPS (check listening sockets and `sshd` settings) | M | N2 |
| I | A VPS compromise reaches the Hub | The admin bearer reads diagnostics only | If the tailnet policy lets the VPS reach Mac `:443`, a VPS compromise gets full product access (B1) | H | N1 |
| R | Lost incident history | 30 days of incidents in `ops.db` | None known | L | none |

## B11 · OVH to Healthchecks.io and Resend

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | False heartbeats | Ping URLs encrypted with `systemd-creds`, fixed `https://hc-ping.com/` prefix and empty POSTs only ([transport.py](../../admin/src/trading_max_admin/transport.py)) | A leaked URL can mask an outage | L | none |
| I | Mail content | Counts, disk figures and the private dashboard address. The send-only key is limited to `notify.engramai.co`. DKIM and SPF pass (OBS-7) | Resend and the mailbox see the tailnet host name. **Unverified** DMARC policy (check the `_dmarc` TXT record) | L | N2 |
| D | Lost or duplicate mail | Week-keyed idempotency and a `weekly_reports` receipt ([admin](../../admin/README.md)) | One duplicate is possible after a missing receipt | L | none |

## B12 · GitHub to production

| | Threat | Controls | Residual | Risk | TODO |
|---|---|---|---|---|---|
| S | A stolen admin account or automated session merges to `main` | Five required checks, strict and linear, enforced for admins. Secret scanning with push protection | Zero required approvals (owner decisions Q18 and Q24). Three admin accounts on each repository can change protection | H | AUD-3.7, N5 |
| T | A malicious dependency or action | Actions pinned by SHA, 7-day Dependabot cooldown, gitleaks, `pip-audit`, `npm audit`, CodeQL and a daily advisory scan. Production runs `npm ci --ignore-scripts` with an empty allowlist ([ADR-0034](../adr/0034-macos-host-deployment-and-release-manager.md)) | The build runs on the production host with the service user's access | H | CI-4, AUD-3.7 |
| T | A tampered release | The release holds the source bundle, checksum and SPDX SBOM, with build provenance for the public bundle ([publish-release.yml](../../.github/workflows/publish-release.yml)). The ops deploy accepts only a published, non-prerelease release whose tag matches product `main` | Production rebuilds from Git and checks no signature or attestation | M | CI-4 |
| E | A public pull request reaches the runner | The runner is registered to the private ops repository. The product repository has none. First-time fork contributors need approval | **Unverified** organisation runner groups (an org admin can list them) | M | N2 |
| R | Unknown deploy author | Actions logs, deployment journals under `deployments/` and the rollback hold ([ADR-0152](../adr/0152-rollback-hold-and-smoke.md)) | None known | L | none |
| D | A bad release | Smoke gate and automatic rollback ([ADR-0043](../adr/0043-macos-release-rollback-and-log-rotation.md), [ADR-0152](../adr/0152-rollback-hold-and-smoke.md)) | None known | L | REL-1 |

## B13 · iOS App (planned)

No code exists yet. [ADR-0140](../adr/0140-device-sessions.md) plans a device-only Keychain and the
private HTTPS entry point. IOS-1 adds 5-minute access tokens, rotating refresh with DPoP and
revocation within 60 seconds. IOS-2 limits the offline cache to 10 MiB and 24 hours behind Face ID.
IOS-1 still describes QR pairing with an owner check, while ADR-0140 and Q55 choose silent
enrollment, so one of them needs updating before IOS-1 starts.

## High risks

| Risk | Boundaries | TODO |
|---|---|---|
| A merge reaches production through an administrator account with Keychain access | B4, B12 | AUD-3.7, CI-4, N5 |
| Any admitted device reads and writes everything, including credential, model-route and login changes that outlive its removal | B1, B2, B7 | SEC-6, ARCH-4, N4 |
| Product reads on loopback need no credential | B3, B4 | ARCH-4, AUD-3.7 |
| The VPS may reach the product web | B1, B10 | N1 |
| The web process holds the whole secrets env file | B2, B7 | ARCH-4, N3 |
| No backups | B4 | BAK-RB (parked) |

## Suggested new items

| ID | Item | Done when |
|---|---|---|
| N1 | Least-privilege tailnet policy | Only owner and shared devices reach Mac `:443`. The VPS reaches only Mac `:8443`. Funnel is off on both hosts. A request from the VPS to Mac `:443` fails |
| N2 | Record production configuration | Runner user and `sudo`, Keychain item access, FileVault and automatic login, env file key names, Trading 212 key scopes, Serve and Funnel state, VPS sockets and SSH, DMARC and organisation runner groups are recorded and the **Unverified** rows here are updated |
| N3 | Narrow the web environment | `run-web.sh` passes only the variables the web uses. Provider keys leave the env file and the env fallback in `provider_runtime.py` is removed |
| N4 | Record sensitive Settings changes | Changes to broker credentials, model keys and routes, ChatGPT login and device sessions create a diagnostic event with a fixed code and no values, shown on the admin dashboard and in the weekly email |
| N5 | Scope admin and automation credentials | Each repository has the fewest admin accounts needed. Automated sessions use repository-scoped tokens without admin rights |
