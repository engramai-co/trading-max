# ADR-0122: Token-triggered outbound context compaction for MaxAI

## Status

Accepted

## Context

`TrimOlderToolResults` ([`runtime.py`](../../hub/api/trading_max_api/agent/runtime.py)) bounds raw tool payloads from earlier turns by replacing older tool results with one-line summaries while keeping the recent two turns verbatim. Over 20–32 turns with bilingual questions, detailed answers, and retained tool-call envelopes, those summaries and conversational prose alone still grow linearly past small/local model context windows (e.g. `32,768` tokens) and long per-turn loops can accumulate unreported tokens when local providers omit usage metadata.

Requiring an extra summarization LLM call adds latency, cost, and failure modes, while mutating SQLite history breaks branch edits, conversation replay, and UI provenance.

## Decision

- Run `CompactContext` after `TrimOlderToolResults` on `build_assistant_agent()` with per-run isolated state via `for_run()`.
- Estimate outbound request tokens deterministically from current `instruction_parts`, declared tool schemas, visible message/tool content (with ASCII vs non-ASCII density), and output reserve (`MAX_OUTPUT_TOKENS = 8_192`), paired with `TurnLimits` opening diff (`U`) and local fallback accounting in `after_model_request` when provider usage is missing.
- Trigger soft compaction at `E + MAX_OUTPUT_TOKENS >= 0.85 * W` (using the declared `model.context_window` or `DEFAULT_CONTEXT_WINDOW = 32_768` as the soft trigger when the window is unknown) or `U + E + MAX_OUTPUT_TOKENS >= 340_000`:
  - Read untrimmed earlier turns from `ctx.messages` and project them into a single non-authoritative `历史摘录` `UserPromptPart` (`<= 2_048` tokens) ahead of the latest two verbatim turns, keeping system instructions untouched and stored SQLite history / replay unmodified.
  - Inside that same summary message, include a server-side `turnContext` line (`snapshotId`, `scope`, and scalar page selections with full IDs) for each kept recent turn so cross-turn comparisons see the prior turn's origin even without tool calls.
  - Pack earlier turns newest-first alongside their own authorized atomic evidence citations (`tool`, `evidence_id`, `snapshot`, `scope`, `params`) only for `outcome == "success"` tool returns with `status in {"ok", "partial"}` and non-empty `data`, filtered by `allowed_scopes` and dropping whole citations that exceed the budget. Drop free-text answer excerpts on tool turns; retain brief answer excerpts only on non-tool turns.
- Enforce hard bounds in a single check after projection: reject pre-send with `ModelContextWindowExceededError` (`assistant_context_too_long`) only when a known `model.context_window` is exceeded (`E + MAX_OUTPUT_TOKENS > known_window`), and raise `UsageLimitExceeded` (`assistant_limit_reached`) when `U + E + MAX_OUTPUT_TOKENS > 400_000`. Unknown windows never trigger pre-send window rejection.
- Fix `_direct_code` ordering so provider `ModelContextWindowExceededError` maps directly to `assistant_context_too_long` before `ModelRequestRejectedError` without retrying.

## Consequences

- Long conversations and multi-snapshot/multi-scope workflows remain within both small declared windows and hosted limits without extra LLM calls, and branch editing automatically recomputes the outbound projection from stored history.
- Local or aliased models without a declared `context_window` can still complete large single-turn tool continuations above `32,768` tokens unless the provider itself reports a context-window overflow.
- When MX-16 (`protocol_version=2` / `ReadingEvidence`) lands, v2 citation extraction and verified-block reading evidence will extend `_citation_for` / `_build_summary_text` cleanly inside [`runtime.py`](../../hub/api/trading_max_api/agent/runtime.py) without changing the capability flow.
- Covered by [`hub/api/tests/test_assistant_runtime.py`](../../hub/api/tests/test_assistant_runtime.py) and [`hub/api/tests/maxai_it/test_layer2_compaction.py`](../../hub/api/tests/maxai_it/test_layer2_compaction.py).
