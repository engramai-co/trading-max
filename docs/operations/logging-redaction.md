# Log redaction and field allow-list

Structured logs and task diagnostics follow a shared allow-list and redaction contract in [`redaction.py`](../../hub/backend/src/trading_max/infrastructure/redaction.py), enforced by [`logging_setup.py`](../../hub/api/trading_max_api/logging_setup.py) across rotating JSONL files and `stderr`. Re-exported from `trading_max.infrastructure` and `trading_max_api.logging_setup` for reuse by external observability components (including the separate admin dashboard).

## Entry points

| Function | Callers | Unknown-key policy |
|---|---|---|
| `redact_log_record` | API and worker `JsonFormatter` (JSONL + `stderr`) | `mask` (`"[REDACTED]"`; sensitive keys dropped) |
| `redact_event` | Exported for reuse (intended for structured traces, admin event ingestion and summary emails; currently exercised only by canary tests in-repo) | `drop` |
| `redact_diagnostic_payload` | Job, stage and monitor diagnostics | `drop` |
| `redact_mapping` | Custom allow-listed maps | Configurable (`"mask"` or `"drop"`) |
| `redact_text` | Free-text lines, job log reads, stage errors | Scrubs all 7 canary classes |
| `redact_url` | Outbound HTTP URLs | Strips userinfo, query, fragment, sensitive path segments |
| `redact_route` | Inbound request targets | Matched FastAPI route template or `"/unmatched"` |
| `redact_http_client_event` / `redact_http_client_message` | HTTP client loggers (`httpx`, `httpx2`, `httpcore`, `httpcore2`, `urllib3`, `curl_cffi`, `requests`, `aiohttp`, `yfinance`) | Keeps provider, allow-listed route template, method and status; collapses other records to fixed codes |
| `redact_exception` / `format_exception_summary` / `format_lifespan_failure_message` | Caught exceptions, worker stages, ASGI lifespan failures, bootstrap errors | Reduces to `error_code` and `error_type` (no tracebacks) |
| `format_task_diagnostic` / `sanitize_cancel_reason` | Broker stages, `DurableWorker`, `SqliteJobQueue`, `TypedJobManager` | Code-based diagnostics on write and legacy-row read; `sanitize_cancel_reason` allows only `ALLOWED_CANCEL_REASONS` |
| `derive_error_code` | Error classification | Reads `.code` only from internal exception classes |

## Core envelope (`CORE_LOG_FIELDS`)

Every JSONL line carries: `timestamp`, `level`, `logger`, `service` (`trading-max-api` or `trading-max-worker`), `message`.

## Structured log field allow-list (`ALLOWED_LOG_EXTRA_FIELDS`)

- Token count fields (`input_tokens`, `output_tokens`) undergo independent non-negative non-bool `int` / `None` validation **before** sensitive-stem filtering; the other non-negative integer fields (`requests`, `tool_calls`, `count`, `attempt`, `attempts`, `consecutive_failures`, `succeeded_after`, `quote_count`, `active_alert_count`) are validated **after** stem filtering.
- Low-cardinality identifiers (`error_code`, `provider_error_code`, `event`, `phase`, `scope`, etc.) match a safe identifier pattern; remaining strings pass through `redact_text`.
- Keys matching `SENSITIVE_DROP_KEYS` or sensitive stems (`authorization`, `secret`, `password`, `passwd`, `passphrase`, `token`, `cookie`, `credential`, `signature`, `api_key`, `apikey`, `private_key`, `x_amz_`, `x_goog_`) are dropped completely.

| Group | Allowed field names |
|---|---|
| HTTP and access | `request_id`, `method`, `route`, `status`, `duration_ms`, `caller`, `web_route`, `layout_shift_milli` |
| Errors and exceptions | `error_code`, `error_type`, `error_detail`, `provider_error_code`, `return_code`, `kind` |
| Build and runtime | `app_version`, `git_commit`, `build_time`, `lease_seconds`, `directory` |
| SQLite runtime | `sqlite_version`, `sqlite_source_id`, `sqlite_status`, `sqlite_allowed`, `sqlite_reason` |
| Worker, queue, schedulers | `worker_id`, `lane`, `job_id`, `scope`, `trigger`, `stage`, `attempt`, `outcome`, `scheduled_for`, `slot`, `consecutive_failures`, `snapshot_run_id`, `nightly_enabled`, `intraday_enabled`, `performance_enabled` |
| Markets and sources | `market`, `session`, `count`, `source`, `channel` |
| Assistant usage metadata | `llm_provider`, `provider`, `model`, `role_id`, `requests`, `tool_calls`, `input_tokens`, `output_tokens` |
| Correlation and admin (reserved) | `trace_id`, `span_id`, `run_id`, `conversation_id`, `component`, `event`, `phase` |

Excluded by design: raw `path`, `url`, `query`, `params`, `headers`, credentials, account numbers, money amounts, balances, held `ticker`/`symbol`/`symbols`/`isin`, prompt text, response bodies and raw tracebacks.

## Task diagnostic fields (`ALLOWED_DIAGNOSTIC_FIELDS`)

`job_id`, `scope`, `trigger`, `status`, `stage`, `attempt`, `attempts`, `error_code`, `error_type`, `error_message`, `kind`, `return_code`, `last_error`, `last_error_code`, `last_message`, `last_at`, `last_success_at`, `started_at`, `finished_at`, `created_at`, `scheduled_for`, `snapshot_run_id`, `count`, `succeeded_after`, `phase`, `market`, `session_date`, `quote_count`, `active_alert_count`, `consecutive_failures`, `provider`, `model`, `worker_id`, `lane`, `component`, `event`, `reason`.

## Cancellation reasons (`ALLOWED_CANCEL_REASONS`)

- `cancelled by operator`
- `cancelled by system`
- `cancelled during shutdown`
- `superseded by newer refresh`
- `job cancelled`
- `job cancelled at a stage boundary`
- `job cancelled after worker lease expired`

## Runtime enforcement

- **Routes & HTTP clients:** `request_logging` and `uvicorn.access` map paths via `register_route_templates()` (e.g. `/v1/research/{ticker}`) or `"/unmatched"`. Third-party HTTP client and provider loggers run through `redact_http_client_event`; routine `INFO`/`WARNING` messages stay suppressed on `stderr` while remaining redacted in JSONL.
- **Process stdio & handlers:** `__main__` and `worker_main` run under `managed_process_output` (redirecting OS `fd 1`/`2` to `os.devnull`, retaining a private `FD_CLOEXEC` duplicate of `stderr` for managed JSON handlers, logging Python warnings by class only). `SafeStreamHandler` and `PrivateRotatingFileHandler` emit only a constant JSON marker in `handleError`. Uvicorn loggers and `_SafeLifespanMiddleware` strip raw tracebacks.
- **Exception reduction:** `JsonFormatter` emits `error_type` and `error_code` (`ALLOWED_EXCEPTION_MESSAGE_CODES` defaults to empty; `stack_info` omitted). Unhandled worker stages, analysis runs, broker sync and Alpaca fallbacks use `format_exception_summary`; `alert_monitor.py` records fixed strings (`alert_evaluation_failed`, `alert_cycle_failed`) or `_error_summary(...)` codes in `lastError`. `app.state.bootstrap_error` preserves only `FileNotFoundError: no typed snapshot has been published` and reduces all other bootstrap failures via `format_exception_summary`. `SqliteJobQueue` (`fail`, `set_stage`, `_finish`, `cancel`, `_record`, `outcomes`) and `TypedJobManager` apply `format_task_diagnostic` / `sanitize_cancel_reason` on writes and legacy reads; `TypedJobManager.log` applies `redact_text`.

## CI canary gate

[`test_log_redaction_canary.py`](../../hub/api/tests/test_log_redaction_canary.py) runs under `uv run pytest hub/api/tests`. It asserts every allow-listed field and cancel reason appears in this document and checks seven leak classes across API, middleware, HTTP clients, worker and diagnostics:

1. Secrets in free text
2. Pre-signed URL parameters (`X-Amz-Signature`, `X-Amz-Credential`, `X-Amz-Security-Token`)
3. `symbols=` / `ticker=` query strings and inline pairs
4. Account numbers and IBANs
5. `Authorization` values in headers and extras
6. Exception text and stack traces
7. Money amounts

## File permissions (`0600`)

- `configure_logging()` creates missing log directories at mode `0700`; `PrivateRotatingFileHandler` opens JSONL files with `O_CREAT | O_NOFOLLOW` at `0600`, tightens active files via `os.fchmod`, and keeps `0600` across rotations (`backupCount=5`).
- LaunchAgent plists set `Umask` `63` (`0077`); launcher scripts set `umask 077`. `deploy/macos/release-manager.py` (`ensure_private_log_file`, `Deployment.tighten_product_logs`) and `deploy/local/install-macos-service.py` (`_ensure_private_log_file`) pre-create missing stdout/stderr logs at `0600` and tighten active single-link (`st_nlink == 1`) owned regular product logs to `<= 0600` without altering symlinks, foreign files or multi-link inodes.
- Pre-existing rotated archives (`.1`–`.5` JSONL and `.1`–`.N` LaunchAgent logs) are not retroactively re-chmodded; JSONL archives age out via rotation.


## Correlating a refresh or browser error

The refresh POST response carries the server-issued job ID as `X-Request-ID`.
Match that value against `request_id` in the API and worker JSONL files.
Successful polling under one second is sampled once per caller and route
every 15 minutes. Slow requests and errors are always logged. The managed API
disables duplicate Uvicorn access lines. Check daily bytes against the 80 MiB
of closed segments per service to estimate retention.

Browser reports use the same-origin `/api/browser-events` route.
Filter the API log for `message=browser event`, `app_version` and `web_route`.
The event code identifies script or promise failures, LCP, INP, or CLS.
Durations are milliseconds, CLS is in thousandths. No URLs, exception details,
stack traces or account values are collected. Delivery is best effort.

## MaxAI run diagnostics

On the Hub, use the existing external state root. The first command shows the
ten latest failed, interrupted, partial or unable runs. The second shows the
stages of one run in completion order. Use the hex suffix of the chat
`att_` ID or the viewer's `trace_id`. Allow a few seconds for batch export.

```bash
uv run --frozen python -m trading_max_api.agent.diagnostics --state-root "$data_root"
uv run --frozen python -m trading_max_api.agent.diagnostics --state-root "$data_root" --trace-id "$trace_id"
```

Only when authorized to spend, add `--probe` to the first command to test
the configured chat model. This sends a synthetic overview request and
tool result, with at most two streamed model requests and one tool call.
The usual consent and spending checks apply. The command reports a trace ID
and error code and exits nonzero on failure. Configuration readiness stays
offline. See [ADR-0169](../adr/0169-maxai-tracing.md) for retention and fields.
