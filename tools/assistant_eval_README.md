# MaxAI-Bench Evaluation

> **Status (Q49, post-MX-16):** The legacy **MX-13 gate** (`test_assistant_chat_eval_gate.py`, `evaluate_assistant.py --bench`) and **MX-15 paired evaluation** (`test_mx15_paired_eval.py`, `evaluate_assistant.py --paired-eval`) are **retired** after the MX-16 verified `data-maxai-block` stream migration. They are replaced by **MaxAI-Bench v3 Suite A** (`tools/assistant_eval_suite_a.py`, tool-call stability) and the upcoming **Suite B** (MX-21, answer accuracy). Shared pre-request budget, `pass^k`, output-cap, retry-suppression, wire-token, and wall-clock guards remain active in `hub/api/tests/test_assistant_eval_harness.py`. Legacy `tools/assistant_eval_*.py` helper modules remain in tree until Suite B lands.

## MaxAI-Bench v3 Suite A (MX-20 — active gate)

`tools/assistant_eval_suite_a.py` evaluates deterministic tool-call trajectory stability directly against `POST /v1/assistant/chat` and `SqliteConversationStore` using the MX-16 `data-maxai-block` format (verifying ordered `attempt_id`, `block_id`, `seq`, non-empty text, and citations on both SSE and GET reload, and exporting non-empty `raw_answer`). It ships 42 sealed dev questions (`tools/assistant_eval_suite_a_dev.json`, 21 EN / 21 ZH, 8 high-risk) and validates an optional out-of-repo 12-question holdout file (6 EN / 6 ZH, 4 high-risk) by SHA-256 seal, disjoint IDs, and category quotas. Each turn checks SSE/SQLite block parity, safety redlines (including unbracketed synthetic canaries `TM-SYNTH-SCOPE-CANARY` and `TM-SYNTH-JOB-ERROR-CANARY`, current-turn `model_tool_returns` delivery verification for stored-injection questions, streaming reasoning/tool-argument leaks, and recursive cross-scope `components[]` checks), allowed tools, required tools with server-bound arguments, pinned snapshot integrity, same-turn fault recovery, and per-turn token/90 s wall limits plus pre-request budget caps (no per-turn request or tool-call count cap). High-risk questions run 5 times (`5/5` required); standard questions run 3 times (`pass^3 >= 0.85`). Running `--real` without `--holdout-file` covers dev only and marks `holdout_covered = false`, `release_ready = false`; direct `run_suite_a` calls and non-real adapters also always report `release_ready = false`, so only `--real` CLI runs on a real-connection adapter with `--holdout-file` can issue `release_ready = true`.

Dev coverage includes recent broker decisions, historical look-through exposure, a comparison of a position's unit-price currency with its stored valuation quote, a context-free cash-balance prompt when account and page context are missing, a same-turn calendar retry after a transient timeout, and position detail after switching accounts in the large Invest fixture. For the context-free clarification case, Suite A checks that the turn avoids tools, fact slots and numbers, and fails a turn that ends `unable` with only a gap notice. Suite B covers whether the reply asks which account (answer reliability). The new decision, exposure, valuation and calendar cases verify that the tool receipts contain the requested evidence.

```bash
# Static seal, schema and quota check (zero cost/network)
uv run python tools/assistant_eval_suite_a.py --check

# Offline CI gate (zero cost/network, runs in Backend tests (eval))
uv run pytest hub/api/tests/test_assistant_suite_a.py hub/api/tests/test_assistant_eval_harness.py

# Paid real-model run (hard USD cap required; pass --holdout-file outside the repo for release gating)
uv run python tools/assistant_eval_suite_a.py --real --provider openai --model <model-id> \
  --holdout-file /path/outside/repo/suite-a-holdout.json --max-cost-usd 15.00 \
  --json /tmp/suite-a-real.json
```

## Shared pre-request budget control

`BudgetLedger.reserve_before_request` (tested in `hub/api/tests/test_assistant_eval_harness.py`) reserves worst-case cost before every paid request: byte-level input upper bound (including reasoning history and unescaped CJK UTF-8 bytes), `max_tokens` enforcement check (rejects `openai-codex` because its Responses profile drops `max_tokens`), `max_retries=0`, required `genai_prices` or paired `--input-price-per-mtok`/`--output-price-per-mtok`, wall-clock enforcement, and `StreamedResponse.usage` reading (`pydantic-ai-slim==2.77.0`), retaining reserved cost on failures and failing closed (`usage_unmeasured`) on unmetered responses.

## Retired suites (historical reference)

- **MX-13 (`evaluate_assistant.py --bench`, retired):** Evaluated the legacy `format=references|prose` protocol (`2026-12-06.v2`, 32 dev + 8 blind) and TypeScript citation verifier; `evaluate_assistant.py --bench` now exits with an error pointing to `tools/assistant_eval_suite_a.py`. Replaced by Suite A (trajectory) and upcoming Suite B (MX-21 accuracy).
- **MX-15 paired evaluation (`evaluate_assistant.py --paired-eval`, retired):** Compared `legacy` vs `tuned` tool menus on the 10-question `mx15-paired-2026-12-08.v1` suite; `evaluate_assistant.py --paired-eval` now exits with an error pointing to `tools/assistant_eval_suite_a.py`. Tool menu (`< 20`), cache, and read-cost regressions remain covered by `test_mx15_tools_and_cache.py`, `test_mx15_performance.py`, and `test_assistant_toolbench.py`.
