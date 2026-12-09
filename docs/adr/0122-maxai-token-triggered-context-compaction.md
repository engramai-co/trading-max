# ADR-0122: Token-triggered outbound context compaction for MaxAI

## Status

Accepted

## Context

`TrimOlderToolResults` ([`runtime.py`](../../hub/api/trading_max_api/agent/runtime.py)) bounds raw tool payloads from earlier turns by replacing older tool results with one-line summaries while keeping the recent two turns verbatim. Over 20–32 turns with bilingual questions, detailed answers, and retained tool-call envelopes, those summaries and conversational prose alone still grow linearly past small/local model context windows (e.g. `32,768` tokens) and long per-turn loops can accumulate unreported tokens when local providers omit usage metadata.

Requiring an extra summarization LLM call adds latency, cost, and failure modes, while mutating SQLite history breaks branch edits, conversation replay, and UI provenance.

## Decision

- Run `CompactContext` after `TrimOlderToolResults` on `build_assistant_agent()` with per-run isolated state via `for_run()`.
- Estimate outbound request tokens deterministically from instructions, tool schemas, JSON/text ASCII vs non-ASCII density, and message framing, paired with `TurnLimits` opening diff (`U`) and local fallback accounting in `after_model_request` when provider usage is missing.
- Trigger soft compaction at `E + MAX_OUTPUT_TOKENS >= 0.85 * W` (using the resolved model `context_window` or `DEFAULT_CONTEXT_WINDOW = 32_768`) or `U + E + MAX_OUTPUT_TOKENS >= 340_000`:
  - Read untrimmed earlier turns from `ctx.messages` and project them into a single non-authoritative `历史摘录` `UserPromptPart` (`<= 2_048` tokens) ahead of the latest two verbatim turns, keeping system instructions untouched and stored SQLite history / replay unmodified.
  - Emit atomic evidence citations (`tool`, `evidence_id`, `snapshot`, `scope`, `params`) only for `outcome == "success"` tool returns with `status in {"ok", "partial"}` and non-empty `data`, filtered by `allowed_scopes` and prioritized by current turn scope and recency.
- Enforce hard bounds (`E + R > W` or `U + E + R > 400_000`) by dropping summary text first, then downgrading `turns[-2]` to original question + `turnContext` + citations while preserving the current turn verbatim; raise `ModelContextWindowExceededError` (`assistant_context_too_long`) or `UsageLimitExceeded` (`assistant_limit_reached`) if minimal projection or a single turn still overflows.
- Fix `_direct_code` ordering so `ModelContextWindowExceededError` maps to `assistant_context_too_long` before `ModelRequestRejectedError`, and allow at most one `RetryModelRequest` from `on_model_request_error` on pre-output `ModelContextWindowExceededError` when the multi-turn payload is still shrinkable.

## Consequences

- Long conversations and multi-snapshot/multi-scope workflows remain within both small local windows and hosted limits without extra LLM calls, and branch editing automatically recomputes the outbound projection from stored history.
- Providers with stricter native tokenizers receive one deterministic retry with minimal history before failing explicitly with `assistant_context_too_long`.
- When MX-16 (`protocol_version=2` / `ReadingEvidence`) lands, v2 citation extraction and verified-block reading evidence will extend `_extract_turn_summary` / `_minimal_turn_request` cleanly inside [`runtime.py`](../../hub/api/trading_max_api/agent/runtime.py) without changing the capability flow.
- Covered by [`hub/api/tests/test_assistant_runtime.py`](../../hub/api/tests/test_assistant_runtime.py) and [`hub/api/tests/maxai_it/test_layer2_compaction.py`](../../hub/api/tests/maxai_it/test_layer2_compaction.py).
