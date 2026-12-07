# ADR-0101: Company logo proxy resolution order and security boundaries

## Status

Accepted

## Context

The web client displays issuer marks for equities and funds through the same-origin proxy `apps/web/app/api/company-logo/[ticker]/route.ts` so `img-src` in the baseline CSP can remain `'self' data: blob:`. Short tickers frequently collide across exchanges and funds, proxying untrusted upstream bytes on the app origin risks active-content XSS (via SVG) and SSRF (via arbitrary URLs or open redirects), and Next.js's fetch cache clones upstream bodies before handler validation can bound their size.

## Decision

1. **Candidate precedence** (`apps/web/lib/company-logo.ts`, `logoCandidates`; verified in `apps/web/lib/company-logo.test.ts` and `apps/web/e2e/etf-lenses.spec.ts`):
   - Query logo sources in order: ISIN (Parqet) → ticker (Parqet) → company site icon (Google `/s2/favicons`).
   - Because an ISIN uniquely identifies one security, passing `isin` resolves a fund's issuer mark even when its short ticker belongs to another company.

2. **Media-type and origin restrictions** (`apps/web/lib/company-logo.ts`, `allowedLogoContentType`, `isAllowedLogoUrl`):
   - Accept only explicit raster image media types (`image/avif`, `image/jpeg`, `image/png`, `image/webp`) confirmed by magic-byte signature validation. Reject SVG so active markup never executes on the app origin.
   - Restrict initial fetches and every redirect hop (`MAX_LOGO_REDIRECTS = 3`) to HTTPS URLs without userinfo or custom ports on trusted logo origins (`assets.parqet.com`, `www.google.com/s2/favicons`, `t<n>.gstatic.com`).

3. **Unbounded body avoidance, manual redirects, and `204` absence** (`apps/web/app/api/company-logo/[ticker]/route.ts`, `fetchLogo`, `GET`):
   - Fetch upstream with `cache: "no-store"` so Next.js does not clone unbounded upstream bodies into its fetch cache before size-limit and signature checks run.
   - Fetch with `redirect: "manual"` and validate every `Location` target through `isAllowedLogoUrl` so redirects cannot escape the trusted logo origins.
   - When no candidate yields a valid raster logo, respond with `204 No Content` rather than `404` so the client falls back to the ticker monogram without logging failed network requests in the browser console.

## Consequences

- Fund rows display the correct issuer mark instead of colliding equity icons.
- SVG XSS, unbounded-memory fetch caching, and redirect-based SSRF are blocked at the proxy boundary.
- Adding a new logo provider requires updating both `isAllowedLogoUrl` and `company-logo.test.ts`; absent marks do not pollute browser console error telemetry.
