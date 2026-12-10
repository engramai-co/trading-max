# ADR-0039: Offline MaxAI-Bench Evaluation Calibration Provenance and CJK Wire Budgeting

## Status

Partially superseded (Q49): the MX-13 gate (`test_assistant_chat_eval_gate.py`, `evaluate_assistant.py --bench`) is retired after MX-16 and replaced by MaxAI-Bench v3 Suite A and upcoming Suite B (MX-21). The CJK wire-input budget guarantee remains enforced in [`hub/api/tests/test_assistant_eval_harness.py`](../../hub/api/tests/test_assistant_eval_harness.py).

## Context

The MaxAI evaluation harness ([assistant_eval_chat.py](../../tools/assistant_eval_chat.py) and [assistant_eval_calibration.py](../../tools/assistant_eval_calibration.py), wire-budget tests now in [test_assistant_eval_harness.py](../../hub/api/tests/test_assistant_eval_harness.py)) enforces two independent harness guarantees that do not affect production assistant chat routing:

- Pre-transmit input budgeting guards outbound evaluation and judge requests against exceeding reserved byte-level token upper bounds, while the OpenAI SDK serializes JSON with `ensure_ascii=True`.
- The 54-pair judge calibration gate validates judge-gate eligibility against historical failure counts from the retired regex rule grader recorded during external review rounds 5 and 6 (`hot1203/mx13-review.md`).

## Decision

1. **Measure unescaped UTF-8 JSON bytes in the eval wire-input budget hook:** Because the OpenAI SDK serializes outbound JSON with `ensure_ascii=True` (for example expanding each 3-byte BMP UTF-8 CJK character into a 6-byte `\uXXXX` escape sequence), `_wire_input_budget_request_hook` in `assistant_eval_chat.py` parses UTF-8 JSON request bodies and re-serializes them with `ensure_ascii=False` before comparing byte length against `max_input_tokens`. Valid Chinese prompts are therefore not falsely rejected for SDK ASCII escaping (`test_r3_p1_1_reasoning_history_counted_in_input_budget_and_blocks_before_send`).
2. **Preserve legacy Round 5 and Round 6 rule-grader baselines in calibration checks:** Hardcoded integrity figures in `assistant_eval_calibration.py` and `test_assistant_chat_eval_gate.py` record two historical external-review baselines from `hot1203/mx13-review.md`:
   - **Round 5 (`R5_TUNE_PAIRS`, 26 pairs; `mx13-review.md` line 117):** `22/26` correct passed, `11/26` wrong blocked, `7/26` both right (`LEGACY_R5_RULE_GRADER_SUMMARY`).
   - **Round 6 (`R6_VALIDATE_PAIRS`, 28 pairs):** `12` wrong false accepts and `14` correct false rejects (`LEGACY_R6_RULE_GRADER_SUMMARY`: `14` correct passed, `16` wrong blocked, `2` both right), replayed in tests to ensure the calibrated 3-class judge gate rejects the historical regex rule-grader error rate (`test_54_pair_calibration_set_integrity_and_metrics`).

## Consequences

- Chinese evaluation prompts stay fairly budgeted without weakening pre-transmit token-reservation enforcement.
- Calibration metrics retain traceable provenance explaining why free-text regex prose grading was replaced by structured evidence references, blind human review, and a calibrated 3-class judge gate.
- Changes to calibration datasets or eval budgeting evolve independently from production provider SDK wiring and company-summary verification rules.
- References: [test_assistant_eval_harness.py](../../hub/api/tests/test_assistant_eval_harness.py), [assistant_eval_chat.py](../../tools/assistant_eval_chat.py), [assistant_eval_calibration.py](../../tools/assistant_eval_calibration.py).
