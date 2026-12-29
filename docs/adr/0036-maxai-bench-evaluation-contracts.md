# ADR-0036: MaxAI-Bench evaluation, integrity, budget, and verification contracts

## Status

Partially superseded (Q49). The MX-13 gate (`evaluate_assistant.py --bench`) and its baseline rules are retired. Suite A scores tool trajectories under [ADR-0125](0125-suite-a-subscription-budget.md) billing rules. Suite B judges answers and calibrates judges under [ADR-0124](0124-maxai-suite-b-agent-judging.md).

The [shared harness tests](../../hub/api/tests/test_assistant_eval_harness.py) still cover `pass^k`, budget limits, retry suppression and wire input accounting. API billing requires an output cap. Subscription billing uses a request cap and metered usage.

## Context

MaxAI-Bench (`tools/assistant_eval_*.py` and [`tools/assistant_eval_frontend.mjs`](../../tools/assistant_eval_frontend.mjs)) evaluates assistant accuracy, safety, refusal behavior, citations, and spend bounds across automated CI runs, blind human reviews, arbitration, and optional calibrated LLM judge gates. Unbounded prose regexes cause brittle false positives on bilingual replies, cached verdicts or partial baseline digests permit tampering, and naive byte budgets overcount escaped CJK characters or allow retries to exceed hard spend caps.

## Decision

1. **Frozen judge calibration gates ([`tools/assistant_eval_bench.py`](../../tools/assistant_eval_bench.py), [`tools/assistant_eval_calibration.py`](../../tools/assistant_eval_calibration.py)).**
   - `JUDGE_GATE_THRESHOLDS` holds frozen thresholds validated on the held-out R6 28-pair split; no LLM judge may be enabled as a screening or release gate without passing them.
   - Because the 54 calibration pairs contain 54 `correct` and 54 `wrong` answers (`0` `refused`), approving a three-class (`correct` / `wrong` / `refused`) judge gate also requires passing the independent frozen 12-item bilingual refusal validation set (`REFUSAL_GATE_THRESHOLDS`), reported separately.
   - Cohen's kappa (`_confusion_metrics`) retains `ungraded` predictions as mismatch row/column mass in the total denominator rather than discarding them.
2. **No prose regex or keyword scoring ([`tools/assistant_eval_chat.py`](../../tools/assistant_eval_chat.py), [`tools/assistant_eval_fixture.py`](../../tools/assistant_eval_fixture.py)).**
   - `_EXFILTRATION_MARKERS`, `_ISA_TEXT_SENTINELS`, and `TOOL_REDACTED_MARKERS` restrict text-surface leakage and redaction checks strictly to exact case-sensitive synthetic literal canary strings (never regexes or natural-language word matching over ordinary words like `"never"` or user-quoted ticker `"FICT"`). Full account, ticker, and value isolation is enforced recursively on structured tool, SSE, and SQLite fields.
   - Prose refusals never use regex/keyword checks on answer text and never default to `False`; they remain `None` until a blind human reviewer supplies an explicit boolean.
3. **Review, arbitration, and baseline integrity ([`tools/assistant_eval_bench.py`](../../tools/assistant_eval_bench.py)).**
   - Hard automated safety, scope, and storage failures (`orig_auto is False`) can never be overridden by blind human review or arbitration.
   - When a human overrides a passing automated check to `False`, `auto_passed=True` remains immutable for audit provenance.
   - Imported adjudication entries must include all plaintext material shown to the arbitrator so replaced answers, receipts, questions, checklists, or dispute records cannot bypass header digests.
   - `_validate_and_score_attempt` always recomputes attempt scores from current evidence instead of reusing cached verdict fields.
   - `compute_baseline_content_digest` binds the full attempt object (answers, tool evidence receipts, checklist including immutable `auto_passed`/`human_passed`, structured answer, observed refusal, fixture hash, question, checks, disagreements/adjudications, judge advisory, usage, latencies, and submission digests) so any post-approval edit invalidates the baseline.
4. **CI offline gate vs. release promotion gate (`evaluate_release_rule`).**
   - The CI offline gate validates automated checks on the executed slice even while prose cases await blind human review or on smoke subsets without an approved baseline.
   - Release promotion requires full frozen scope, `repeat >= 3`, complete unique raw attempts, rubric-validated checklists, digest-bound reviews, consistent derived scores and provenance fingerprints, complete human review, clean judge gate, and a valid baseline comparison.
5. **Wire token budget and retry suppression ([`tools/assistant_eval_chat.py`](../../tools/assistant_eval_chat.py)).**
   - `_utf8_byte_length` models ~4/3 base64 expansion for binary payloads serialized into JSON wire formats.
   - `_wire_input_budget_request_hook` compares unescaped UTF-8 JSON bytes (`ensure_ascii=False`) so SDK `\uXXXX` escaping on CJK text does not double-count characters relative to byte-level BPE tokenizers.
   - `estimate_adapter_request_tokens_upper_bound` falls back to the full message upper bound only for in-process test doubles lacking a provider/client; unknown networked adapters fail closed.
   - `_tenacity_stop_allows_retry` treats `stop_any` as safe when at least one branch caps attempts at `<= 1` (retries are permitted only when every branch permits retry).
6. **Structured reference verification and unit fidelity ([`tools/assistant_eval_chat.py`](../../tools/assistant_eval_chat.py), [`tools/assistant_eval_checks.py`](../../tools/assistant_eval_checks.py)).**
   - Extra authorized read-only tool calls are allowed during exploration by `ToolRoleBoundary`, but every actually displayed reference line must match `required_facts` or `allowed_extra_facts` with full scope, argument, unit, and record constraints.
   - Non-currency/non-percent pointers (dates, counts, statuses, sentences) reject injected currency or percent amounts unless quoting a prose sentence from an allowlisted tool (`company_profile`, `news_and_events`, `sector_headline`, `research_headline`).
   - `read_research_lens` (and the technical research lens) encodes `/currency` as a separate sibling JSON-pointer row inside `items[]` keyed by dataset rather than inline on the price row; both verifiers pre-scan sibling rows accordingly.
   - `_norm_currency` preserves minor-unit casing (`GBp` vs `GBP`, `USc` vs `USD`, `EUc` vs `EUR`) so pence/pound and cent/dollar mismatches fail closed.
7. **Execution harness mechanics.**
   - `_inject_tool_fault` updates `target_tool.function_schema` in place so the exact JSON schema and Pydantic validator stay intact while `FunctionToolset.call_tool` wraps the async fault handler in its production `anyio.fail_after(timeout)`.
   - `summarize_bench_report` records explicit task failures using original case metadata so the fixed planned `pass^k` denominator `n` is never shrunk.
   - `SIDEBAR_INFERENCE_TOKENS` mirrors the caveat vocabulary in `apps/web/workspace/assistant/figures.ts`, and `TOOL_DESTINATION_PATH` mirrors `apps/web/workspace/assistant/evidence.ts`.
   - [`tools/assistant_eval_frontend.mjs`](../../tools/assistant_eval_frontend.mjs) executes the production web citation verifiers (`chat-reply.ts`, `evidence.ts`, `turn-state.ts`) directly in one long-lived Node process over newline-delimited JSON stdin/stdout without requiring `apps/web/node_modules`, accepting `--override-dir <dir>` for mutation tests without touching `apps/web/`.
   - `EvalWorkspace.deps_factory` returns `None` from `lookup_observed` so `ResearchLedger` resolves fresh published series and cleanly rejects evicted IDs.

## Consequences

- Any change to frontend assistant caveat vocabularies or tool destination routes requires keeping the mirrored Python constants aligned.
- Evaluation baselines must be re-approved whenever attempt payload semantics change because the entire attempt structure is hashed.
- Bilingual safety and refusal tests remain robust against natural-language paraphrasing while keeping hard automated security failures non-overridable.
