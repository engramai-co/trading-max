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
