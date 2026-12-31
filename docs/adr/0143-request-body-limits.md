# ADR-0143: Limit write bodies before parsing

## Status

Accepted

## Context

Next.js copies the request stream for its host policy proxy before route handlers run.
FastAPI can parse a JSON body before invoking route dependencies. Chunked uploads
can omit Content-Length.

## Decision

Keep the existing production ceiling of 1,000,000 bytes for JSON and Trading 212
CFD CSV writes, including settings, research and MaxAI. Browser events keep their
512-byte ceiling. Apply both limits in every environment.

The [standalone HTTP guard](../../deploy/local/standalone-http-guard.cjs) checks
declared lengths and counts chunked uploads before Next.js can clone them.
[Web handlers](../../apps/web/lib/backend-proxy.ts) and the
[Hub ASGI middleware](../../hub/api/trading_max_api/asgi_middleware.py) check both
declared and received bytes. Stop at the first excess chunk and return 413.

## Consequences

A valid write may be buffered up to the limit before dispatch. MaxAI responses
still stream. A bare Next.js development server lacks the standalone guard and
can buffer input in the framework before the handler checks it.
