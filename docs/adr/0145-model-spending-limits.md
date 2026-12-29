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

- **Turn counting layer:** `MeteredModel.__aenter__` pre-checks limits read-only; the
  first wire request admits the turn atomically inside `Attempt.reserve`'s immediate
  SQLite transaction (single circuit lookup), and `__aexit__` releases the in-flight slot
  (`3` immediate transactions per single-request turn). Chat turns, page readings,
  scheduled briefs (which reserve their brief slot only after entering `bound.model`),
  valuation drafts and connection probes each count one turn; multi-completion background
  tasks (`TypedAnalysisManager.execute`, `TaxonomyWorkflowManager.execute`,
  `OpenCodeWebSearchResolver.resolve`) use `shared_turn_budget()` so only the first
  admitted completion consumes a per-minute turn while every completion still enforces
  concurrency, spend and circuit checks. A daily or monthly budget refusal, a rate
  or concurrency limit, or an open circuit stops the taxonomy run without a
  `manual_review` vote. The current security keeps its status and decision ID
  until a later run can classify it. Assigned securities
  and those awaiting manual review remain skipped. Direct calls that bypass
  `__aenter__` fall back to per-request turn admission.
- **Concurrency and rate limit (`model_turns`):** an immediate SQLite
  transaction caps active non-expired turns at `2` (`model_concurrency_limit`)
  and turns started within the trailing `60` s at `6` (`model_rate_limit`),
  rejecting excess turns immediately without queuing. Subscription
  (`openai-codex`) and local routes obey both limits. In-flight rows carry an
  expiry (`max(210 s, timeout_s + 30 s)`) so crashed processes release slots
  automatically.
- **Per-provider circuit breaker (`model_circuits`):** transient wire failures
  (`429`, `5xx`, transport/connection errors including mid-stream read errors;
  cancellations excluded) are recorded per provider in a trailing `300` s window.
  Three failures open that provider's circuit for `60` s (`provider_circuit_open`)
  without consuming turns or spend; after `60` s, one atomic half-open probe is
  admitted (`probe_until` lease) with zero retries, closing the circuit only after
  the response body completes cleanly or re-opening it for another `60` s on
  transient failure (releasing `probe_until` on cancellation or non-transient
  failure).
- **Pre-stream retries:** `_ModelTransport` caps pre-stream retries at `1` (at
  most `2` attempts, `0` on probes or after a circuit opens) and never replays
  an opened stream.
