# ADR-0145: Reserve model spending before dispatch

## Status

Accepted

## Context

Chat, probes and background analysis can dispatch concurrently from different
processes. A turn can issue several requests. The provider can charge for a
request even when the client never receives its final usage.

## Decision

Share a USD budget per Hub. Settings stores limits in cents, defaulting to $3
per UTC day and $30 per UTC calendar month. Zero blocks paid requests. Each
HTTP attempt, including a retry, reserves both budgets in one immediate SQLite
transaction. The reservation date determines both periods. The first refusal
per period feeds a deduplicated MON-1 event.

Use integer billionths of a dollar. Estimate text input conservatively as the
serialized request byte length plus 1,024 tokens for provider framing. Reserve
uncached input plus the wire output limit. Settle the same row once from final
SDK usage, including cache reads. Replaying saved content does no network work.
Remove unsent connection failures, count explicit provider rejections at zero,
and retain the reservation on interrupted or unmeasured responses. A crash can
therefore reduce available funds until the next period.

ChatGPT device login and local loopback models record requests and usage at
zero. OAuth grants do not count. Reject unpriced paid routes. The Hub uses
[OpenAI](https://developers.openai.com/api/docs/pricing),
[Anthropic](https://platform.claude.com/docs/en/about-claude/pricing),
[Google](https://ai.google.dev/gemini-api/docs/pricing) and
[DeepSeek](https://api-docs.deepseek.com/quick_start/pricing/) text rates
in [spend.py](../../hub/backend/src/trading_max/llm/spend.py), using peak rates
for DeepSeek.

## Consequences

A large prompt can be declined even if its eventual token count would fit.
The limit applies to the Hub's estimate and published rates. Provider price
changes, different tokenization and use of the same key outside this Hub can
make invoices differ. Standalone evaluation tools keep their separate budgets.

## Turn concurrency, rate limit, circuit breaker and retries (SEC-3b)

The same `MeteredModel` chokepoint and `trading_max.db` enforce Hub-wide run
limits across API and worker processes (`0036_model_limits.sql`):

- **Turn counting layer:** `MeteredModel.__aenter__` / `__aexit__` counts one
  turn per entered model context (a full chat turn with tool calls, a page
  reading or background brief, a multi-step valuation draft, a connection probe,
  or one bounded worker completion) rather than per HTTP request. Direct calls
  that bypass `__aenter__` fall back to per-request turn admission.
- **Concurrency and rate limit (`model_turns`):** an immediate SQLite
  transaction caps active non-expired turns at `2` (`model_concurrency_limit`)
  and turns started within the trailing `60` s at `6` (`model_rate_limit`),
  rejecting excess turns immediately without queuing. Subscription
  (`openai-codex`) and local routes obey both limits. In-flight rows carry an
  expiry (`max(210 s, timeout_s + 30 s)`) so crashed processes release slots
  automatically.
- **Per-provider circuit breaker (`model_circuits`):** transient wire failures
  (`429`, `5xx`, transport/connection errors) are recorded per provider in a
  trailing `300` s window. Three failures open that provider's circuit for `60`
  s (`provider_circuit_open`) without consuming turns or spend; after `60` s,
  one atomic half-open probe is admitted (`probe_until` lease), closing the
  circuit on `< 400` or re-opening it for another `60` s on transient failure
  without retrying.
- **Pre-stream retries:** `_ModelTransport` caps pre-stream retries at `1` (at
  most `2` attempts, `0` on probes or after a circuit opens) and never replays
  an opened stream.
