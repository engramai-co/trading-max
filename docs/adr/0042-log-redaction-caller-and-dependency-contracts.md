# ADR-0042: Log Redaction Caller Contract and Third-Party Dependency Formats

## Status

Proposed (draft extracted from `services/api/tests/` comment cleanup; pending numbering by maintainer)

## Context

Structured log redaction (overview in [logging-redaction.md](../operations/logging-redaction.md)) must protect credentials and portfolio/symbol identifiers across both application loggers and third-party libraries (`yfinance` and `FastAPI`). Canary tests in [test_log_redaction_canary.py](../../services/api/tests/test_log_redaction_canary.py) encode three external or caller-compatibility details that cannot be read solely from assertion values.

## Decision

1. **Mask vs. drop on unknown extra keys:** `JsonFormatter` masks unknown non-sensitive `extra` keys to `'[REDACTED]'` to preserve key presence for existing structured-log callers (while dropping sensitive credential keys outright). By contrast, `redact_event` and `redact_diagnostic_payload` drop unknown keys by default (`test_reusable_redaction_hooks_and_exception_allowlist`).
2. **`yfinance` debug log format provenance:** `redact_http_client_event` matches the exact `DEBUG` log lines (`url=...` and `params=...`) emitted by `YfData._make_request` in `yfinance/data.py:416-419` (verified on `yfinance` 1.5.2), stripping raw Yahoo Finance chart URLs and symbol parameter dicts (`test_http_client_debug_logs_strip_individual_symbols_dicts_and_chart_paths`).
3. **FastAPI 0.141+ nested router tree expansion:** Starting with FastAPI 0.141, included routers are represented as nested `_IncludedRouter` objects inside `app.routes` rather than flat `APIRoute` lists. `register_route_templates()` recursively walks nested routers so static and dynamic routes resolve to templates rather than collapsing to `/unmatched` (`test_included_router_static_and_dynamic_routes_resolve_on_both_loggers`).

## Consequences

- Upgrading `yfinance` beyond 1.5.2 or `fastapi` across major internal router changes requires checking whether `YfData._make_request` debug formatting or `_IncludedRouter` traversal shifted.
- References: [test_log_redaction_canary.py](../../services/api/tests/test_log_redaction_canary.py), [logging-redaction.md](../operations/logging-redaction.md).
