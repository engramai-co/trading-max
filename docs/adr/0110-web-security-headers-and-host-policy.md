# ADR-0110: Web security headers, CSRF checks, and Tailnet Host allowlist

## Status

Accepted

## Context

`apps/web` serves both local loopback HTTP instances (development, preview, and historically the frozen macOS Tauri desktop App) and remote HTTPS ingress deployments (including reverse proxies such as Tailscale Serve that can rewrite the incoming `Host` header without verified `X-Forwarded-*` headers).

Next.js 16 App Router emits inline RSC bootstrap scripts and `RootLayout` injects an inline `ColorSchemeScript` without per-request nonces. React inline style props and chart layout rely on inline styles, chart PNG exports generate `data:`/`blob:` URLs, and copy actions (chart readings, OAuth device codes) require clipboard write access. In `personal_tailnet` mode, Tailscale startup can transiently fail or return partial interface metadata.

## Decision

1. **Nonce-free baseline CSP and headers** (`apps/web/lib/security-headers.ts`, tested in `apps/web/lib/security-headers.test.ts`):
   - Omit HTTPS-only controls (`Strict-Transport-Security`, `upgrade-insecure-requests`) from application responses so loopback HTTP deployments are not broken; apply those controls at HTTPS ingress instead.
   - Allow `script-src 'self' 'unsafe-inline'` (adding `'unsafe-eval'` only in development tooling) because RSC bootstrap scripts and `ColorSchemeScript` run without nonces.
   - Allow `style-src 'self' 'unsafe-inline'` for React inline styles and chart styling.
   - Restrict `img-src` to `'self' data: blob:` (third-party company logos go through the same-origin `/api/company-logo/[ticker]` proxy; `data:` and `blob:` serve chart PNG exports).
   - Restrict `font-src` to `'self' data:` (system font stacks only; no external font CDNs).
   - Restrict `connect-src` to `'self'` so browser fetches (`/api/backend/*`, assistant SSE streams, RSC navigations, and dev HMR sockets) stay same-origin.
   - Disallow framing with `frame-src 'none'` and `frame-ancestors 'none'` paired with `X-Frame-Options: DENY`. (Historically, the frozen macOS desktop App injected its overlay marker via `WKUserScript` outside page CSP and loaded pages in top-level `WKWebView` windows.)
   - Set `Permissions-Policy: camera=(), microphone=(), geolocation=()` while leaving `clipboard-write` permitted for chart reading and OAuth device-code copy.

2. **Write-request CSRF verification** (`apps/web/lib/backend-proxy.ts:139-185`, `validateWriteRequest`, tested in `apps/web/lib/backend-proxy.test.ts:142-222, 270-301`):
   - **`Sec-Fetch-Site` present:** require an exact lowercase `"same-origin"` or `"none"` (`403 fetch_metadata_rejected` otherwise) and skip the `Origin === expectedRequestOrigin(request)` comparison so legitimate browser writes succeed behind Host-rewriting reverse proxies (such as Tailscale Serve) without trusting spoofable forwarded headers (`apps/web/lib/backend-proxy.test.ts:196-209`).
   - **`Sec-Fetch-Site` absent, `Origin` present:** parse `Origin` as a strict HTTP(S) origin (rejecting empty values, `"null"`, credentials, paths, queries, or fragments) and require exact equality against `expectedRequestOrigin(request)` (`403 origin_not_allowed` otherwise; `apps/web/lib/backend-proxy.ts:169-184`, `apps/web/lib/backend-proxy.test.ts:166-173, 211-222`).
   - **Both `Sec-Fetch-Site` and `Origin` absent:** allow the write request through without an `Origin` check so non-browser server-to-server `POST` and `DELETE` requests succeed (`apps/web/lib/backend-proxy.ts:169-184`, `apps/web/lib/backend-proxy.test.ts:142-158`).
   - **Independent supervised loopback `Host` check:** regardless of `Sec-Fetch-Site` and `Origin`, when `supervisedLoopbackOrigin()` is active (`HOSTNAME=127.0.0.1`, `TRADING_MAX_DESKTOP_SUPERVISOR_PID`, and `PORT`), reject any request whose `Host` header (or URL host when `Host` is absent) does not exactly match `http://127.0.0.1:${PORT}` with `403 origin_not_allowed`, ignoring `X-Forwarded-*` headers (`apps/web/lib/backend-proxy.ts:60-65, 156-167`, `apps/web/lib/backend-proxy.test.ts:270-301`).

3. **Host allowlist and `personal_tailnet` policy** (`apps/web/lib/web-entry-policy.mjs`, `parseDnsHostname`, `parseTailnetHostList`, `resolveHostPolicy`, tested in `apps/web/lib/web-entry.test.ts`):
   - Reject all-numeric final DNS labels in `parseDnsHostname` so integer IP aliases and trailing-dot IPv4 addresses (for example `127.0.0.1.`) cannot pass DNS validation.
   - Require complete Tailnet identity discovery — at least one valid DNS name, one IPv4 address, and one IPv6 address, with zero invalid entries or ports — before enforcing the allowlist in `personal_tailnet` mode.
   - If Tailnet discovery fails, Tailscale is not `Running`, or the discovered host set is incomplete or invalid, fail open (`enforced: false`) with an explicit warning even when `TRADING_MAX_ALLOWED_HOSTS` is set, so remote phone and browser access is never locked out. HTTP `CONNECT` remains unconditionally rejected.

## Consequences

- Local loopback HTTP servers work without TLS errors while banning third-party CDNs, plugins, and iframe embedding.
- Tightening `script-src` to remove `'unsafe-inline'` would require end-to-end nonce plumbing for Next.js RSC bootstrap scripts and `ColorSchemeScript`.
- Failing open on incomplete Tailnet discovery trades strict startup-time Host enforcement for remote availability; operators must monitor the logged warning if discovery remains degraded.
- Do not tighten the branch where both `Sec-Fetch-Site` and `Origin` are absent into a mandatory `Origin` check without updating or replacing non-browser server-to-server `POST`/`DELETE` callers covered by `apps/web/lib/backend-proxy.test.ts:142-158`.
- Desktop `WKUserScript` / `WKWebView` compatibility notes are historical until the frozen desktop App is removed.
