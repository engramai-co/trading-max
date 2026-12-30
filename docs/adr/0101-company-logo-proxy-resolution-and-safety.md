# ADR-0101: Company logo proxy resolution order and security boundaries

## Status

Accepted

## Context

The web client displays issuer marks for equities and funds through the same-origin proxy `apps/web/app/api/company-logo/[ticker]/route.ts` so `img-src` in the baseline CSP can remain `'self' data: blob:`. Short tickers frequently collide across exchanges and funds, proxying untrusted upstream bytes on the app origin risks active-content XSS (via SVG) and SSRF (via arbitrary URLs or open redirects), and Next.js's fetch cache clones upstream bodies before handler validation can bound their size.

## Decision

1. **Candidate precedence** (`apps/web/lib/company-logo.ts`, `logoCandidates`; verified in `apps/web/lib/company-logo.test.ts` and `apps/web/e2e/etf-lenses.spec.ts`):
   - Try a well-formed ISIN on Parqet first when supplied. If it is absent or yields no usable image, try the ticker on Parqet, then Google's `/s2/favicons` if a valid domain was supplied.

2. **Media-type and origin restrictions** (`apps/web/lib/company-logo.ts`, `allowedLogoContentType`, `isAllowedLogoUrl`):
   - Accept only explicit raster image media types (`image/avif`, `image/jpeg`, `image/png`, `image/webp`) confirmed by magic-byte signature validation. Reject SVG so active markup never executes on the app origin.
   - Restrict initial fetches and every redirect hop (`MAX_LOGO_REDIRECTS = 3`) to HTTPS URLs without userinfo or custom ports on trusted logo origins (`assets.parqet.com`, `www.google.com/s2/favicons`, `t<n>.gstatic.com`).

3. **Unbounded body avoidance, manual redirects, and `204` absence** (`apps/web/app/api/company-logo/[ticker]/route.ts`, `fetchLogo`, `GET`):
   - Fetch upstream with `cache: "no-store"` so Next.js does not clone unbounded upstream bodies into its fetch cache before size-limit and signature checks run.
   - Fetch with `redirect: "manual"` and validate every `Location` target through `isAllowedLogoUrl` so redirects cannot escape the trusted logo origins.
   - Reject invalid tickers with `400`. With [`TRADING_MAX_BROKER_PREVIEW=1`](0156-offline-broker-preview.md), return `204 No Content` for valid tickers before contacting any provider.
   - Otherwise return `204 No Content` when no candidate yields a valid raster image. For example, an SVG-only response leaves the [ticker monogram](../../apps/web/workspace/foundation.tsx) visible.

## Consequences

- ISIN preference reduces ambiguity. A short ticker fallback can still return another issuer's logo.
- SVG XSS, unbounded-memory fetch caching, and redirect-based SSRF are blocked at the proxy boundary.
- Adding a new logo provider requires updating both `isAllowedLogoUrl` and `company-logo.test.ts`; absent marks do not pollute browser console error telemetry.
