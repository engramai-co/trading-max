# ADR-0122: Token-triggered outbound context compaction for MaxAI

## Status

Accepted

## Context

Even after [tool result trimming](../../hub/api/trading_max_api/agent/runtime.py), questions, answers and tool envelopes grow with conversation length. Long turns can also accumulate unreported tokens when local providers omit usage metadata.

Requiring an extra summarization LLM call adds latency, cost, and failure modes, while mutating SQLite history breaks branch edits, conversation replay, and UI provenance.

## Decision

- Run `TrimOlderToolResults` before `CompactContext` with isolated state per run. In the outbound copy, merge adjacent v2 answer blocks for the same turn and omit terminal outcomes and rejected draft text. Summarize older tool results and any prior turn's [slotted reads](0130-maxai-intent-tool-surface.md), including the immediately preceding turn. The current turn retains its slots.
- Estimate input tokens `E` from instructions, tool schemas and visible messages. Reserve `MAX_OUTPUT_TOKENS = 8,192` separately. Turn usage `U` combines reported tokens since the turn opened with local estimates for requests missing usage.
- When more than two turns remain, compact at `E + MAX_OUTPUT_TOKENS >= 0.85 * W` (using the declared model window or `32,768` if unknown) or `U + E + MAX_OUTPUT_TOKENS >= 340,000`.
  - Keep the latest two turns in their outbound form. For earlier turns, use the untrimmed run history when turn counts agree. Replay the latest instructions for each still-active manual from the folded turns, followed by a non-authoritative `历史摘录` user message (up to 2,048 tokens) before the recent turns.
  - Give recent questions and available `turnContext` fields such as snapshot, scope and page selections priority in the summary budget.
  - Consider earlier turns newest first. Include whole citations for successful tool returns with an evidence ID, `ok` or `partial` status, non-empty data and an authorized scope. Retain answer excerpts only for turns without tools.
- Enforce hard bounds in a single check after projection: reject pre-send with `ModelContextWindowExceededError` (`assistant_context_too_long`) only when a known `model.context_window` is exceeded (`E + MAX_OUTPUT_TOKENS > known_window`), and raise `UsageLimitExceeded` (`assistant_limit_reached`) when `U + E + MAX_OUTPUT_TOKENS > 400_000`. Unknown windows never trigger pre-send window rejection.
- Fix `_direct_code` ordering so provider `ModelContextWindowExceededError` maps directly to `assistant_context_too_long` before `ModelRequestRejectedError` without retrying.

## Consequences

- SQLite retains the original tool evidence, verified blocks and terminal outcomes for UI replay. Branch edits recompute the model context from stored history without an extra model call.
- Local or aliased models without a declared `context_window` can still complete large single-turn tool continuations above `32,768` tokens unless the provider itself reports a context-window overflow.
- Covered by [`hub/api/tests/test_assistant_runtime.py`](../../hub/api/tests/test_assistant_runtime.py) and [`hub/api/tests/maxai_it/test_layer2_compaction.py`](../../hub/api/tests/maxai_it/test_layer2_compaction.py).
