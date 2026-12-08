# ADR-0046: Pydantic AI 2.77.0 Provider Wire Compatibility Choices

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

[hub/backend/pyproject.toml](../../hub/backend/pyproject.toml) pins `pydantic-ai-slim[anthropic,google,openai]==2.77.0`. Instead of silently regenerating the recorded `2.68.0` golden request fixtures on each SDK upgrade, [test_pydantic_ai_upgrade_baseline.py](../../hub/api/tests/test_pydantic_ai_upgrade_baseline.py) compares live wire payloads against the `2.68.0` baseline and documents only the deliberate compatibility choices Trading Max adopts when crossing from `2.68.0` to `2.77.0`.

## Decision

1. **Use `OllamaProvider` so Ollama receives `max_tokens`:** [model.py](../../hub/backend/src/trading_max/llm/model.py) constructs Ollama models through `OllamaProvider` rather than generic `OpenAIProvider`, inheriting `openai_chat_supports_max_completion_tokens=False` in `2.77.0` (consistent with the explicit `openai_chat_supports_max_completion_tokens: False` profile already set for `deepseek` and `opencode`). Trading Max accepts `max_tokens` in place of `2.68.0`'s `max_completion_tokens` because Ollama reads `max_tokens` and silently ignores `max_completion_tokens` (`test_provider_request_payloads_match_2_68_baseline`).
2. **Accept Anthropic `display="summarized"` on unified thinking:** [runtime.py](../../hub/api/trading_max_api/agent/runtime.py) passes saved reasoning effort via `ModelSettings["thinking"]`, and [completion.py](../../hub/backend/src/trading_max/llm/completion.py) explicitly sends `display="summarized"` for `claude-fable-5`. Trading Max accepts `2.77.0`'s addition of `display="summarized"` on Anthropic unified thinking payloads rather than stripping it back to the `2.68.0` fixture shape, so newer Claude models emit readable thinking summaries instead of empty blocks (`test_provider_request_payloads_match_2_68_baseline`).
3. **Delegate Gemini `2.5-flash` and `2.5-flash-lite` budgets to unified `thinking`:** Trading Max delegates reasoning settings to unified `thinking` (`runtime.py` sets `ModelSettings["thinking"]`; `completion.py` sets `thinking=False` on Google synthesis) and pins a manual per-model override only for `gemini-2.5-pro` (`google_thinking_config={"thinking_budget": 0}`). Rather than maintaining reverse-compatibility overrides back to `2.68.0` defaults, the baseline locks and accepts `2.77.0`'s mapped budgets: `512` (up from `128`) for assistant `thinking="minimal"` on `gemini-2.5-flash-lite`, and for synthesis `thinking=False`, `128` (changed in `2.76+`) on `gemini-2.5-flash` while `gemini-2.5-flash-lite` remains `0` (`test_saved_reasoning_wire_changes_match_2_77_contract`, `test_google_synthesis_thinking_budget_distinguishes_flash_and_flash_lite`).

## Consequences

- Future `pydantic-ai` upgrades stay auditable against the frozen `2.68.0` baseline without hiding unexpected request-shape regressions inside wholesale fixture regeneration.
- Keeping provider-specific reverse overrides to a minimum (`gemini-2.5-pro`, `deepseek`/`opencode`, `claude-fable-5`) reduces maintenance cost while preserving explicit regression assertions for accepted wire deltas.
- References: [test_pydantic_ai_upgrade_baseline.py](../../hub/api/tests/test_pydantic_ai_upgrade_baseline.py), [model.py](../../hub/backend/src/trading_max/llm/model.py), [completion.py](../../hub/backend/src/trading_max/llm/completion.py), [runtime.py](../../hub/api/trading_max_api/agent/runtime.py), [pyproject.toml](../../hub/backend/pyproject.toml).
