# ADR-0038: Build-info precedence, WAL publication crash recovery, and LLM transport parity

## Status

Accepted

## Context

Three core backend integrity boundaries exhibit intentional behavior that differs from naive defaults:

- Built releases stamp `.build-info.json` / `build-info.json` alongside optional `TRADING_MAX_BUILD_*` environment variables.
- SQLite snapshot publication now writes `jobs.snapshot_run_id` under `PRAGMA synchronous=FULL`, whereas older builds used WAL `synchronous=NORMAL`.
- Wire-parity tests compare Trading Max's Python LLM transport (Pydantic AI 2.77 / `anthropic>=2`) against historical captured request fixtures from the retired Pi 0.86.1 runtime.

## Decision

1. **Stamped build-info precedence ([`hub/backend/tests/unit/test_build_info.py`](../../hub/backend/tests/unit/test_build_info.py)).** Stamped build-info files always override runtime `TRADING_MAX_BUILD_*` environment variables so runtime environment cannot spoof the version or revision of a built release; environment variables serve only as a fallback when no stamp file is present.
2. **Defense-in-depth WAL publication recovery ([`hub/backend/tests/integration/test_sqlite_queue.py`](../../hub/backend/tests/integration/test_sqlite_queue.py)).** Retain fallback crash recovery (`find_publication` and `snapshot.superseded`) for states where the fsynced latest snapshot pointer survived while `jobs.snapshot_run_id` was lost, keeping coverage for the former WAL `synchronous=NORMAL` durability gap independent of `PRAGMA synchronous=FULL`.
3. **Intentional divergences from historical Pi 0.86.1 LLM request fixtures ([`hub/backend/tests/unit/test_llm_transport_parity.py`](../../hub/backend/tests/unit/test_llm_transport_parity.py)).**
   - **OpenAI GPT-5.6 cache hints:** Pi 0.86.1 emitted `prompt_cache_options={"mode": "explicit"}` even when `cacheRetention=none`; the Python boundary forbids all prompt-cache hints.
   - **Anthropic sampling parameters:** Pi 0.86.1 targeted Anthropic API `2023-06-01`, whereas `anthropic>=2` defaults to `2026-10-21`, which rejects `temperature`, `top_p`, and `top_k` on every model.
   - **Anthropic tool deferral placeholder:** Pi 0.86.1 injected a non-callable `__pi_deferred_placeholder__` tool (`defer_loading=True`) with a trailing system `output_config` message on `claude-fable-5`; omitting it preserves observable tool semantics.
   - **Google Gemini thinking budget:** From 2026-12-01 Google reroutes `gemini-2.5-flash` to `gemini-3.5-flash-lite`, which rejects `thinkingBudget=0`; Pydantic AI 2.77 sends `thinkingBudget=128` instead.

## Consequences

- Operators cannot accidentally misreport a deployed release's build identity by exporting stale `TRADING_MAX_BUILD_*` variables.
- Worker publication recovery remains resilient against partial crashes between filesystem pointer fsync and SQLite acknowledgement.
- Parity tests normalize only those four explicitly recorded transport changes while continuing to detect unintended drift against captured baselines.
