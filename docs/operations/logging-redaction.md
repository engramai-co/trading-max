# Log redaction and field allow-list

Structured service logs and task diagnostics follow a single redaction and
allow-list contract implemented in
[`redaction.py`](../../backend/src/trading_max/infrastructure/redaction.py) and
enforced by
[`logging_setup.py`](../../services/api/trading_max_api/logging_setup.py) on
both the rotating JSONL files and `stderr`.

## Shared reuse hook

Later observability components reuse the same entry points from
`trading_max.infrastructure.redaction` (also re-exported from
`trading_max.infrastructure` and `services.api.trading_max_api.logging_setup`):

| Function | Intended callers | Default unknown-key policy |
| --- | --- | --- |
| `redact_log_record` | API and worker `JsonFormatter` (JSONL and `stderr`) | `mask` (`"[REDACTED]"`, sensitive credential keys dropped) |
| `redact_event` | MX-5 traces, OVH admin store, summary email payloads | `drop` |
| `redact_diagnostic_payload` | Structured job, stage, and monitor diagnostics | `drop` |
| `redact_mapping` | Custom allow-listed maps | Configurable (`"mask"` or `"drop"`) |
| `redact_text` | Free-text log lines, job log reads, stage errors | Scrubs all 7 sensitive classes |
| `redact_url` | Outbound HTTP URLs | Strips userinfo, query, fragment, sensitive path segments |
| `redact_route` | Inbound HTTP request targets | Resolves to route template or `"/unmatched"` |
| `redact_http_client_event` / `redact_http_client_message` | HTTP client loggers (`httpx`, `httpcore`, `urllib3`, `curl_cffi`, `yfinance`, etc.) | Emits provider, allow-listed endpoint template, method, and status for recognized request lines, and collapses all other messages (at every level including `yfinance` `ERROR`) to fixed event and category codes |
| `redact_exception` / `format_exception_summary` / `format_lifespan_failure_message` | Caught exceptions in logs, monitors, worker stages, ASGI lifespan failures, `/health` & `/ready` bootstrap | Reduces to `error_code` and `error_type` (or safe lifespan failure summary without tracebacks) |
| `format_task_diagnostic` / `sanitize_cancel_reason` | Broker stages, worker runner, `SqliteJobQueue` (`jobs`, `job_stages`, `job_events`, `outcomes`), `TypedJobManager` | Constructs code-based safe diagnostics on both write and legacy-row read without provider bodies, numeric amounts, or arbitrary exception text; `sanitize_cancel_reason` allows only `ALLOWED_CANCEL_REASONS` |
| `derive_error_code` | Stable low-cardinality error classification | Reads `.code` only from internal exception classes |

## Core log envelope

Every JSONL line carries `CORE_LOG_FIELDS`:

- `timestamp`: UTC ISO-8601 timestamp
- `level`: Python log level name (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`)
- `logger`: logger name
- `service`: `trading-max-api` or `trading-max-worker`
- `message`: redacted single-line message

## Structured log field allow-list (`ALLOWED_LOG_EXTRA_FIELDS`)

Only keys listed here keep their values. Explicitly allow-listed non-negative
integer counts (including MaxAI `input_tokens` and `output_tokens`) undergo
independent type validation (`None` or non-bool `int >= 0`; any other value is
dropped) before sensitive-stem filtering, and known low-cardinality identifier
fields (`error_code`, `provider_error_code`, `event`, `phase`, `scope`, etc.)
validate against the safe identifier pattern so operational tokens such as
`account_sync_failed` are not altered by free-text regexes. Remaining string
values pass through `redact_text` (including quoted JSON keys). Keys matching
`SENSITIVE_DROP_KEYS` or sensitive stems (`authorization`, `secret`, `password`,
`passwd`, `passphrase`, `token`, `cookie`, `credential`, `signature`, `api_key`,
`apikey`, `private_key`, `x_amz_`, `x_goog_`) are dropped completely so neither
key nor value appears. Other unknown extra keys are masked to `"[REDACTED]"` in
`JsonFormatter` for caller compatibility and dropped by `redact_event` and
`redact_diagnostic_payload`.

| Group | Allowed field names |
| --- | --- |
| HTTP and access | `request_id`, `method`, `route`, `status`, `duration_ms`, `caller` |
| Errors and exceptions | `error_code`, `error_type`, `error_detail`, `provider_error_code`, `return_code`, `kind` |
| Build and runtime | `app_version`, `git_commit`, `build_time`, `lease_seconds`, `directory` |
| SQLite runtime | `sqlite_version`, `sqlite_source_id`, `sqlite_status`, `sqlite_allowed`, `sqlite_reason` |
| Worker, queue, schedulers | `worker_id`, `lane`, `job_id`, `scope`, `trigger`, `stage`, `attempt`, `outcome`, `scheduled_for`, `slot`, `consecutive_failures`, `snapshot_run_id`, `nightly_enabled`, `intraday_enabled`, `performance_enabled` |
| Markets and sources | `market`, `session`, `count`, `source`, `channel` |
| Assistant usage metadata | `llm_provider`, `provider`, `model`, `role_id`, `requests`, `tool_calls`, `input_tokens`, `output_tokens` |
| Reserved correlation and admin fields (MX-5, OVH, email) | `trace_id`, `span_id`, `run_id`, `conversation_id`, `component`, `event`, `phase` |

Excluded by design: raw `path`, `url`, `query`, `params`, `headers`,
`authorization`, `cookie`, credentials, account numbers, money amounts,
balances, held `ticker` / `symbol` / `symbols` / `isin` values, prompt text,
response bodies, and raw `exception` / `traceback` strings.

## Task diagnostic field allow-list (`ALLOWED_DIAGNOSTIC_FIELDS`)

`job_id`, `scope`, `trigger`, `status`, `stage`, `attempt`, `attempts`,
`error_code`, `error_type`, `error_message`, `kind`, `return_code`,
`last_error`, `last_error_code`, `last_message`, `last_at`, `last_success_at`,
`started_at`, `finished_at`, `created_at`, `scheduled_for`, `snapshot_run_id`,
`count`, `succeeded_after`, `phase`, `market`, `session_date`, `quote_count`,
`active_alert_count`, `consecutive_failures`, `provider`, `model`, `worker_id`,
`lane`, `component`, `event`, `reason`.

### Cancellation reason allow-list (`ALLOWED_CANCEL_REASONS`)

`sanitize_cancel_reason` accepts only these exact normalized phrases (falling
back to `"cancelled by operator"` or the caller's allow-listed default):

- `cancelled by operator`
- `cancelled by system`
- `cancelled during shutdown`
- `superseded by newer refresh`
- `job cancelled`
- `job cancelled at a stage boundary`
- `job cancelled after worker lease expired`

## Route templates and HTTP client loggers

- API middleware (`request_logging`) logs `route` from FastAPI's matched route
  template (for example `/v1/research/{ticker}`), never `request.url.path` or
  query strings. Unmatched paths log `"/unmatched"`.
- `create_app()` registers route templates via `register_route_templates()`,
  expanding nested FastAPI `_IncludedRouter` trees (`effective_route_contexts`)
  so both static and parameterized business routes resolve accurately for
  `request_logging` and `uvicorn.access` (unknown paths log `"/unmatched"`).
- Third-party HTTP client and provider loggers (`httpx`, `httpx2`, `httpcore`,
  `httpcore2`, `urllib3`, `curl_cffi`, `requests`, `aiohttp`, `yfinance`) run
  through `redact_http_client_event` on both JSONL and `stderr`. Structured
  request lines emit `provider`, allow-listed outbound endpoint `route` (or
  `"/unmatched"`), `method`, and `status`; `yfinance` `url=`/`params=` and
  `httpcore` trace lines drop parameters and headers; all other third-party
  messages across `DEBUG`, `INFO`, `WARNING`, `ERROR`, and `CRITICAL` (including
  `yfinance` `TickerBase` error records) collapse to fixed event messages with
  `provider`, category `event`/`error_code`, and optional allow-listed HTTP
  `status` so held symbols, parameter dicts, and raw exception bodies never leak.
- Uvicorn runtime and lifecycle loggers (`uvicorn`, `uvicorn.error`,
  `uvicorn.asgi`) allow only fixed operational error strings and collapse
  tracebacks, `lifespan.startup.failed`/`lifespan.shutdown.failed` messages, and
  plain exception logs to fixed events (`error_type` and `error_code`).
  `create_app()` also wraps ASGI `lifespan` responses via
  `_SafeLifespanMiddleware` so startup/shutdown failure protocol messages never
  carry raw tracebacks.
- Managed handlers (`SafeStreamHandler`, `PrivateRotatingFileHandler`) override
  `handleError` to emit only a constant JSON error marker on write or rollover
  failure without ever printing raw `LogRecord` arguments or tracebacks.
  `JsonFormatter` caches one redacted JSON line per record across rollover
  checks and shared sinks.
- Service entrypoints (`services.api.trading_max_api.__main__` and
  `worker_main`) run under `managed_process_output`, configuring logging before
  `Settings` validation, redirecting OS `fd 1` and `fd 2` to `os.devnull` while
  keeping a private `FD_CLOEXEC` duplicate of the launchd `stderr` descriptor
  exclusively for managed JSON handlers (so direct `os.write(1|2, ...)`, native
  libraries, and child processes inheriting stdio cannot reach launchd logs,
  without introducing shell pipes), logging Python warnings by warning class
  only, and formatting uncaught startup, thread, or non-integer `SystemExit`
  errors as redacted JSON.
- Routine third-party `INFO` and `WARNING` messages stay suppressed on `stderr`
  while remaining redacted in the rotating JSONL files.

## Exception reduction

Exceptions logged via `exc_info` or `exc_text` are never serialized with raw
messages or stack traces by default. `JsonFormatter` emits `error_type` and a
stable `error_code`. `ALLOWED_EXCEPTION_MESSAGE_CODES` defaults to empty. Even
when a caller opts into a specific code, the message is still scrubbed through
`redact_text` into `error_detail`. `stack_info` is omitted.

Unhandled worker stage errors, alert monitor `lastError`, analysis run errors,
and Alpaca fallback reasons use `format_exception_summary`. The `"bootstrap
failed"` log record emits only `error_code` and `error_type`; `app.state.bootstrap_error`
(returned by `/health` and `/ready`) preserves only the exact empty-store
`FileNotFoundError: no typed snapshot has been published` needed for
first-snapshot recovery, and reduces every other bootstrap exception to
`format_exception_summary`. Trading 212 HTTP errors omit provider response
bodies; broker stages, `DurableWorker`, `SqliteJobQueue` (`fail`, `set_stage`,
`_finish`, `cancel`, `_record`, and `outcomes`), and `TypedJobManager` apply
`format_task_diagnostic` and `sanitize_cancel_reason` on both new writes and
legacy-row reads (without rewriting historical SQLite data) while preserving
`failure_kind` classification.
`TypedJobManager.log` applies `redact_text` when reading legacy job log files.

## Seven canary classes and CI gate

[`test_log_redaction_canary.py`](../../services/api/tests/test_log_redaction_canary.py)
runs in CI under `uv run pytest services/api/tests` and injects low-entropy
synthetic canaries for all seven classes across app, `uvicorn.access`, FastAPI
middleware, HTTP clients (including a live `httpx.Client` with `MockTransport`),
worker, and task diagnostic paths:

1. Secrets in free-text messages
2. Pre-signed URL parameters (`X-Amz-Signature`, `X-Amz-Credential`, `X-Amz-Security-Token`)
3. `symbols=` / `ticker=` query strings and inline pairs
4. Account numbers and IBANs
5. `Authorization` values in headers and extra fields
6. Exception text and stack traces
7. Money amounts (currency prefixes, suffixes, symbols, financial key-value pairs)

## Log file permissions (`0600`)

- `PrivateRotatingFileHandler` opens JSONL files with `O_CREAT | O_NOFOLLOW` at
  mode `0600`, tightens an existing active `.jsonl` to `0600` via `os.fchmod`,
  creates missing log directories at mode `0700`, and verifies `0600` on each
  newly rotated generation without following symlinks.
- macOS and local LaunchAgent plists set `Umask` to `63` (`0077`), launcher
  scripts set `umask 077`, and both `deploy/local/install-macos-service.py` and
  `deploy/macos/release-manager.py` pre-create missing stdout/stderr log files
  at mode `0600` (`O_CREAT | O_EXCL | O_NOFOLLOW`) before `launchctl bootstrap`.
- For existing active product standard-stream logs (confirmed owned regular
  files matching `KNOWN_LAUNCHD_LOGS` or local service log names),
  `ensure_private_log_file` and `Deployment.tighten_product_logs` (before
  pre-cutover rotation) tighten mode to `<= 0600` via `O_NOFOLLOW | O_NONBLOCK`
  descriptors after re-verifying `(st_dev, st_ino)` and `st_nlink == 1` on the
  open descriptor, skipping and reporting multi-link hard-linked inodes without
  altering file content, symlinks, foreign-owned files, or non-product targets.
- HOST-1 log rotation (`rotate_launchd_logs`) retains its existing mode-preserving
  atomic-swap contract for general targets; once active product logs are `0600`,
  both the fresh active file and `.1` keep `0600`.
- Historical rotated files (pre-existing `.1`–`.5` JSONL backups and previously
  rotated LaunchAgent `.1`–`.N` files) are not deleted, overwritten, or
  retroactively re-chmodded all at once. Old JSONL backups age out through
  rotation; cleaning up or tightening historical files on production hosts
  remains a separate authorized operation.
