# ADR-0011: Log Redaction Boundaries

## Status

Accepted

## Context

Structured application logs must fail closed against accidental disclosure of credentials, account identifiers, balances, query secrets, file paths, held portfolio holdings, raw prompts, and raw broker payloads. Allow-listed field names alone (such as `route`, `source`, or `provider`) do not tell callers what granularity of value is permitted or what sibling fields must not be added, while blanket substring and case-insensitive pattern matching would strip legitimate operational telemetry:

- Sensitive-stem filtering drops any field name containing `token`, which collides with LLM usage counters (`input_tokens`, `output_tokens`).
- Arbitrary Python exception strings frequently embed sensitive payloads or URLs.
- Case-insensitive matching of `account[_-]<word>` collides with lowercase `snake_case` operational identifiers such as `account_sync_failed` and `account_total_delta_gbp`.

## Decision

Enforce explicit payload-granularity and redaction boundaries in [`hub/backend/src/trading_max/infrastructure/redaction.py`](../../hub/backend/src/trading_max/infrastructure/redaction.py):

- **HTTP and access log granularity** ([`ALLOWED_LOG_EXTRA_FIELDS`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L36-L43), [`redact_route`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L1132-L1155)): HTTP access fields (`request_id`, `method`, `route`, `status`, `duration_ms`, `caller`) record route templates only—never raw request paths or query strings. `redact_route` accepts explicit route templates (stripping query parts), static safe paths (`_STATIC_SAFE_ROUTES`), or configured `(pattern, template)` matches, and falls back to `UNMATCHED_ROUTE` otherwise.
- **Aggregate-only market telemetry** ([`ALLOWED_LOG_EXTRA_FIELDS`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L75-L79)): Market and source fields (`market`, `session`, `count`, `source`, `channel`) carry aggregate operational metadata only and must never include held security symbols or tickers.
- **LLM usage metadata without content** ([`ALLOWED_LOG_EXTRA_FIELDS`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L80-L87)): Assistant and LLM fields (`llm_provider`, `provider`, `model`, `role_id`, `requests`, `tool_calls`, `input_tokens`, `output_tokens`) capture usage counters and model identity only, excluding prompts and response bodies.
- **Reserved correlation and admin identifiers** ([`ALLOWED_LOG_EXTRA_FIELDS`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L88-L94)): `trace_id`, `span_id`, `run_id`, `conversation_id`, `component`, `event`, and `phase` are reserved for cross-component correlation, tracing, the OVH admin store, and summary email metadata.
- **Type-checked numeric exemption for token counts** ([`_TOKEN_COUNT_FIELDS`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L196), [`redact_mapping`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L1585-L1588)): Allow-list `input_tokens` and `output_tokens` before sensitive-stem dropping strictly when the field is present in the active allowlist and its value is `None` or a non-`bool` non-negative `int`; drop any other value (including strings, booleans, and negative numbers).
- **Default-deny free-text exception messages** ([`ALLOWED_EXCEPTION_MESSAGE_CODES`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L251)): Keep `ALLOWED_EXCEPTION_MESSAGE_CODES` empty by default so free-text Python exception messages are never copied into logs unless a caller explicitly opts in for specific stable error codes.
- **Case-asymmetric account code redaction** ([`_ACCOUNT_CODE_RE`](../../hub/backend/src/trading_max/infrastructure/redaction.py#L379-L382)): Require uppercase letters for non-numeric account tokens so lowercase `snake_case` operational identifiers (for example `account_sync_failed` and `account_total_delta_gbp`) remain intact, while matching digit-bearing account codes case-insensitively.

## Consequences

- Adding fields to `ALLOWED_LOG_EXTRA_FIELDS` or emitting values into `route`, market, or LLM keys must preserve template-only URLs, aggregate-only market counts (no held tickers), and metadata-only LLM telemetry (no prompt/reply bodies).
- LLM token usage metrics remain observable without opening a bypass for credential strings placed in `input_tokens` or `output_tokens`.
- Free-text exceptions fail closed by default; callers needing diagnostic context must emit structured error codes or explicitly opt specific stable codes into `ALLOWED_EXCEPTION_MESSAGE_CODES`.
- Operational log names remain readable while uppercase and digit-bearing account identifiers are scrubbed; a purely lowercase non-numeric account code does not match `_ACCOUNT_CODE_RE`.
- Verified by [`hub/api/tests/test_log_redaction_canary.py`](../../hub/api/tests/test_log_redaction_canary.py) (route template enforcement, allowlist contract, `input_tokens`/`output_tokens` type checks, default-deny exception messages, and lowercase identifier preservation) and documented in [`docs/operations/logging-redaction.md`](../operations/logging-redaction.md).
