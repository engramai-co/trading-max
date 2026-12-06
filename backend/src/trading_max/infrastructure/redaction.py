"""Shared log, telemetry, and task-diagnostic redaction with explicit allow-lists.

This module is the single source of truth for OBS-2 redaction rules. The API
and worker structured loggers use it directly, and future components (MX-5
traces, the OVH admin store, and summary email builders) reuse the same
functions and field allow-lists (`redact_event`, `redact_diagnostic_payload`,
`redact_mapping`, `redact_text`, `redact_url`, `redact_route`,
`redact_exception`, `format_exception_summary`).
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

REDACTED = "[REDACTED]"
UNMATCHED_ROUTE = "/unmatched"

CORE_LOG_FIELDS: frozenset[str] = frozenset(
    {
        "timestamp",
        "level",
        "logger",
        "service",
        "message",
    }
)

ALLOWED_LOG_EXTRA_FIELDS: frozenset[str] = frozenset(
    {
        # HTTP / access logging (route templates only, never raw paths or queries)
        "request_id",
        "method",
        "route",
        "status",
        "duration_ms",
        "caller",
        # Structured error summaries
        "error_code",
        "error_type",
        "error_detail",
        "provider_error_code",
        "return_code",
        "kind",
        # Build and runtime metadata
        "app_version",
        "git_commit",
        "build_time",
        "lease_seconds",
        "directory",
        # SQLite runtime metadata
        "sqlite_version",
        "sqlite_source_id",
        "sqlite_status",
        "sqlite_allowed",
        "sqlite_reason",
        # Worker, queue, and scheduler metadata
        "worker_id",
        "lane",
        "job_id",
        "scope",
        "trigger",
        "stage",
        "attempt",
        "outcome",
        "scheduled_for",
        "slot",
        "consecutive_failures",
        "snapshot_run_id",
        "nightly_enabled",
        "intraday_enabled",
        "performance_enabled",
        # Market and source metadata (aggregate only, no held security symbols)
        "market",
        "session",
        "count",
        "source",
        "channel",
        # Assistant / LLM usage metadata (no prompts or response content)
        "llm_provider",
        "provider",
        "model",
        "role_id",
        "requests",
        "tool_calls",
        "input_tokens",
        "output_tokens",
        # Reserved correlation, trace, and admin fields (MX-5, OVH admin store, summary email)
        "trace_id",
        "span_id",
        "run_id",
        "conversation_id",
        "component",
        "event",
        "phase",
    }
)

ALLOWED_DIAGNOSTIC_FIELDS: frozenset[str] = frozenset(
    {
        "job_id",
        "scope",
        "trigger",
        "status",
        "stage",
        "attempt",
        "attempts",
        "error_code",
        "error_type",
        "error_message",
        "kind",
        "return_code",
        "last_error",
        "last_error_code",
        "last_message",
        "last_at",
        "last_success_at",
        "started_at",
        "finished_at",
        "created_at",
        "scheduled_for",
        "snapshot_run_id",
        "count",
        "succeeded_after",
        "phase",
        "market",
        "session_date",
        "quote_count",
        "active_alert_count",
        "consecutive_failures",
        "provider",
        "model",
        "worker_id",
        "lane",
        "component",
        "event",
        "reason",
    }
)

SENSITIVE_DROP_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "cookie",
        "cookies",
        "set_cookie",
        "x_api_key",
        "x_auth_token",
        "api_key",
        "apikey",
        "access_key",
        "secret",
        "secret_key",
        "client_secret",
        "private_key",
        "signing_key",
        "encryption_key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "session_token",
        "session_id",
        "csrf_token",
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "credential",
        "credentials",
        "x_amz_signature",
        "x_amz_credential",
        "x_amz_security_token",
        "signature",
    }
)

_SENSITIVE_KEY_STEMS: tuple[str, ...] = (
    "authorization",
    "secret",
    "password",
    "passwd",
    "passphrase",
    "token",
    "cookie",
    "credential",
    "signature",
    "api_key",
    "apikey",
    "private_key",
    "x_amz_",
    "x_goog_",
)

# Explicitly allow-listed non-negative integer usage counts whose names contain
# the substring "token" (for example MaxAI input_tokens / output_tokens). Each
# field is validated strictly as None or a non-bool non-negative int before
# sensitive-stem dropping; any other value (such as a credential string) is dropped.
_TOKEN_COUNT_FIELDS: frozenset[str] = frozenset({"input_tokens", "output_tokens"})

_NONNEGATIVE_INT_FIELDS: frozenset[str] = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "requests",
        "tool_calls",
        "count",
        "attempt",
        "attempts",
        "consecutive_failures",
        "succeeded_after",
        "quote_count",
        "active_alert_count",
    }
)

_CODE_IDENTIFIER_FIELDS: frozenset[str] = frozenset(
    {
        "error_code",
        "provider_error_code",
        "last_error_code",
        "event",
        "phase",
        "outcome",
        "kind",
        "scope",
        "trigger",
        "lane",
        "stage",
        "component",
        "source",
        "channel",
        "sqlite_status",
        "role_id",
    }
)

_HTTP_METHODS: frozenset[str] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)

HTTP_CLIENT_LOGGER_PREFIXES: tuple[str, ...] = (
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
    "urllib3",
    "curl_cffi",
    "requests",
    "aiohttp",
    "yfinance",
)

# Default empty: free-text exception messages are never copied to logs unless
# a caller opts in for specific stable error codes.
ALLOWED_EXCEPTION_MESSAGE_CODES: frozenset[str] = frozenset()

_STATIC_SAFE_ROUTES: frozenset[str] = frozenset({"/health", "/ready"})

_RESERVED_RECORD_ATTRS: frozenset[str] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)

_SAFE_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_SAFE_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_SAFE_EXC_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_CAMEL_BOUNDARY_1_RE = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2_RE = re.compile(r"([a-z0-9])([A-Z])")

_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_URL_RE = re.compile(r"\b(?:https?|wss?)://[^\s\"'<>()\[\]{}]+", re.IGNORECASE)
_HEADERS_LIST_RE = re.compile(r"\bheaders\s*=\s*\[[^\]]*\]", re.IGNORECASE)
_HEADERS_DICT_RE = re.compile(r"\bheaders\s*=\s*\{[^}]*\}", re.IGNORECASE)
_PARAMS_DICT_RE = re.compile(r"\bparams\s*[:=]\s*\{[^}]*\}", re.IGNORECASE)
_BYTE_HEADER_TUPLE_RE = re.compile(
    r"\(\s*b?['\"](?:authorization|proxy-authorization|cookie|set-cookie|"
    r"x-api-key|api-key|x-auth-token)['\"]\s*,\s*b?(?:'[^']*'|\"[^\"]*\")\s*\)",
    re.IGNORECASE,
)
_HTTP_TARGET_QUERY_RE = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[^?\s\"'#]*)\?[^\s\"']*"
)
_PRESIGNED_PARAM_RE = re.compile(
    r"\b(?:X-Amz-(?:Signature|Credential|Security-Token|Algorithm|Date|SignedHeaders|Expires)|"
    r"X-Goog-(?:Signature|Credential|Algorithm|Date|SignedHeaders|Expires)|"
    r"AWSAccessKeyId)\s*=\s*[^\s&\"';\]})]+",
    re.IGNORECASE,
)
_QUERY_SENSITIVE_PARAM_RE = re.compile(
    r"([?&])(?:symbols?|tickers?|isin|token|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|secret|password|passwd|auth|authorization|sig|signature|key|"
    r"account(?:[_-]?(?:id|no|number))?)=[^\s&\"';\]})]+",
    re.IGNORECASE,
)
_INLINE_TICKER_KV_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<q>[\"']?)(?P<k>symbols?|tickers?|isin)(?P=q)"
    r"\s*(?P<sep>[:=])\s*"
    r"(?:\[[^\]]*\]|\([^)]*\)|\"[^\"]*\"|'[^']*'|[^\s&\"';\]}),]+(?:,[^\s&\"';\]}),]+)*)",
    re.IGNORECASE,
)
_DOLLAR_TICKER_RE = re.compile(r"(?<![A-Za-z0-9_])\$[A-Z][A-Z0-9._^-]{0,11}:")
_AUTH_HEADER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<q>[\"']?)(?:proxy-)?authorization(?P=q)\s*[:=]\s*"
    r"(?:(?:bearer|basic|digest|token|apikey)\s+)?"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;'\"}\])]+)",
    re.IGNORECASE,
)
_COOKIE_HEADER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<q>[\"']?)(?:set-cookie|cookie|x-api-key|x-auth-token)(?P=q)\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\r\n,;'\"}\])]+)",
    re.IGNORECASE,
)
_AUTH_SCHEME_RE = re.compile(
    r"\b(?:bearer|basic)\s+(?!auth(?:entication)?\b)[A-Za-z0-9._~+/=-]{4,}",
    re.IGNORECASE,
)
_SECRET_KV_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<q>[\"']?)(?P<k>api[_-]?key|access[_-]?key|secret(?:[_-]?key)?|"
    r"client[_-]?secret|private[_-]?key|signing[_-]?key|encryption[_-]?key|"
    r"auth[_-]?token|access[_-]?token|refresh[_-]?token|id[_-]?token|session[_-]?token|"
    r"session[_-]?id|csrf[_-]?token|password|passwd|pwd|passphrase|credential|credentials|"
    r"signature|token|key)(?P=q)\s*(?P<sep>[:=])\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;'\"}\])]+)",
    re.IGNORECASE,
)
_SECRET_PHRASE_RE = re.compile(
    r"\b(for|with|using|invalid|expired|bad|revoked|rejected|unknown|missing)\s+"
    r"(api[_ -]?key|access[_ -]?key|secret(?:[_ -]?key)?|token|password|passwd|"
    r"passphrase|credential|key)\s+(?:is\s+)?(?P<val>\"[^\"]*\"|'[^']*'|[^\s,;'\"}\])]+)",
    re.IGNORECASE,
)
_SECRET_NOUN_VALUE_RE = re.compile(
    r"\b(api[_ -]?key|access[_ -]?key|client[_ -]?secret|private[_ -]?key|signing[_ -]?key|"
    r"access[_ -]?token|refresh[_ -]?token|auth[_ -]?token|session[_ -]?token|password|"
    r"passwd|passphrase|secret)\s+(?:is\s+)?(?P<val>\"[^\"]*\"|'[^']*'|[^\s,;'\"}\])]+)",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*)?\b")
_PREFIXED_TOKEN_RE = re.compile(
    r"\b(?:(?:sk|pk|rk|ak|pat|ghp|gho|ghu|ghs|ghr|glpat|xox[baprs])[-_][A-Za-z0-9._-]{8,}|"
    r"github_pat_[A-Za-z0-9_]{8,}|AKIA[0-9A-Z]{16})\b"
)

_ACCOUNT_KV_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<q>[\"']?)(?P<k>account(?:[_-]?(?:id|no|num|number))?|"
    r"acct(?:[_-]?(?:id|no|num|number))?|iban|sort[_-]?code)(?P=q)\s*(?P<sep>[:=#])\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;'\"}\])]+)",
    re.IGNORECASE,
)
_ACCOUNT_PHRASE_RE = re.compile(
    r"\baccount\s+(?:id|no\.?|number|#)\s*[:=#]?\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;'\"}\])]+)",
    re.IGNORECASE,
)
_ACCOUNT_NUMBER_RE = re.compile(
    r"\baccount\s*[:=#]?\s*(?:[A-Z]{2,6}[-_][A-Z0-9_-]{2,}|\d{5,})\b",
    re.IGNORECASE,
)
# Require uppercase for non-numeric account tokens so lowercase snake_case
# operational identifiers (e.g. account_sync_failed, account_total_delta_gbp)
# are preserved, while digit-bearing account codes match case-insensitively.
_ACCOUNT_CODE_RE = re.compile(
    r"\b(?:(?:ACC|ACCT|ACCOUNT)[-_][A-Z0-9][A-Z0-9_-]{2,}|[A-Z0-9]{2,}[-_](?:ACC|ACCT))\b"
    r"|\b(?i:acc|acct|account)[-_](?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{3,}\b"
)
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_ISIN_SEGMENT_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}\d$")
_UK_SORT_CODE_RE = re.compile(r"(?<![\d-])\b\d{2}-\d{2}-\d{2}\b(?![\d-])")

_CURRENCY_CODES = r"(?:GBP|USD|EUR|CHF|JPY|CAD|AUD|NZD|HKD|SGD|SEK|NOK|DKK|CNY|CNH|INR|KRW|GBX|GBp)"
_AMOUNT_NUMBER = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_MONEY_PREFIX_RE = re.compile(rf"\b{_CURRENCY_CODES}\s*{_AMOUNT_NUMBER}\b")
_MONEY_SUFFIX_RE = re.compile(rf"\b{_AMOUNT_NUMBER}\s*{_CURRENCY_CODES}\b")
_MONEY_SYMBOL_RE = re.compile(rf"(?:US\$|CA\$|HK\$|A\$|[$£€¥₹])\s*{_AMOUNT_NUMBER}\b")
_MONEY_KV_RE = re.compile(
    rf"(?<![A-Za-z0-9_])(?P<q>[\"']?)(?P<k>"
    rf"position_?delta|account_?total_?delta|cash_?delta|nav_?delta|"
    rf"pie_?cash_?in_?investments|pie_?cash|realized_?profit_?loss|unrealized_?profit_?loss|"
    rf"total_?value|total_?cost|current_?value|market_?value|available_?to_?trade|"
    rf"reserved_?for_?orders|position_?value|free_?cash|cost_?basis|"
    rf"amount|balance|cash|nav|notional|pnl|equity|invested|withdrawal|deposit|dividend|price"
    rf")(?P<unit>_(?:gbp|usd|eur|minor))?(?P=q)\s*(?P<sep>[:=])\s*"
    rf"(?P<vq>[\"']?){_AMOUNT_NUMBER}(?P=vq)(?![A-Za-z0-9_.])",
    re.IGNORECASE,
)

_HTTPX_REQUEST_RE = re.compile(
    r"^HTTP Request:\s+(?P<method>[A-Z]+)\s+(?P<url>\S+)"
    r'(?:\s+"HTTP/[0-9.]+\s+(?P<status>\d{3})[^"]*")?\s*$'
)
_URLLIB3_REQUEST_RE = re.compile(
    r'^(?P<origin>https?://[^\s"]+)\s+"(?P<method>[A-Z]+)\s+(?P<target>\S+)'
    r'\s+HTTP/[0-9.]+"\s+(?P<status>\d{3})(?:\s+\S+)?\s*$'
)
_YF_URL_DEBUG_RE = re.compile(r"^\s*url\s*=\s*(?P<url>https?://\S+)\s*$", re.IGNORECASE)
_YF_PARAMS_DEBUG_RE = re.compile(r"^\s*params\s*=\s*.*$", re.IGNORECASE | re.DOTALL)
_HTTPCORE_EVENT_RE = re.compile(
    r"^\s*(?P<event>[a-z][a-z0-9_]{1,40}\.(?:started|complete|failed))\b"
)

_OUTBOUND_STATIC_ENDPOINTS: frozenset[str] = frozenset(
    {
        "/api/v0/equity/account/summary",
        "/api/v0/equity/account/cash",
        "/api/v0/equity/positions",
        "/api/v0/equity/portfolio",
        "/api/v0/equity/metadata/instruments",
        "/api/v0/equity/metadata/exchanges",
        "/api/v0/equity/history/exports",
        "/api/v0/equity/history/orders",
        "/api/v0/equity/history/dividends",
        "/api/v0/equity/history/transactions",
        "/api/v0/history/exports",
        "/api/v0/history/orders",
        "/api/v0/history/dividends",
        "/api/v0/history/transactions",
        "/v1/test/getcrumb",
        "/v1/responses",
        "/v1/chat/completions",
        "/v1/messages",
        "/v1/models",
        "/oauth/token",
        "/v2/stocks/bars",
        "/v2/stocks/bars/latest",
        "/v2/stocks/quotes",
        "/v2/stocks/quotes/latest",
        "/v2/stocks/trades",
        "/v2/stocks/trades/latest",
        "/v2/stocks/snapshots",
    }
)

_OUTBOUND_TEMPLATE_RULES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    (
        re.compile(r"^/v(\d+)/finance/(spark|quote|search|insights)$"),
        lambda m: f"/v{m.group(1)}/finance/{m.group(2)}",
    ),
    (
        re.compile(
            r"^/v(\d+)/finance/(chart|quoteSummary|options|recommendationsbysymbol|download)/[^/]+/?$"
        ),
        lambda m: f"/v{m.group(1)}/finance/{m.group(2)}/{{symbol}}",
    ),
    (
        re.compile(r"^/ws/fundamentals-timeseries/v(\d+)/finance/timeseries/[^/]+/?$"),
        lambda m: f"/ws/fundamentals-timeseries/v{m.group(1)}/finance/timeseries/{{symbol}}",
    ),
    (
        re.compile(r"^/v2/stocks/[^/]+/(bars|quotes|trades|snapshot)/?$"),
        lambda m: f"/v2/stocks/{{symbol}}/{m.group(1)}",
    ),
    (
        re.compile(r"^/api/(fundamentals|eod|real-time|div|splits|intraday|news)/[^/]+/?$"),
        lambda m: f"/api/{m.group(1)}/{{symbol}}",
    ),
    (
        re.compile(r"^/api/v0/equity/portfolio/[^/]+/?$"),
        lambda _m: "/api/v0/equity/portfolio/{ticker}",
    ),
    (
        re.compile(r"^/v1beta/models/[^/:]+(?::[A-Za-z]+)?$"),
        lambda _m: "/v1beta/models/{model}",
    ),
    (
        re.compile(r"^(/cache/v\d+/accounts/[^/]+/shareclasses)/[^/]+/?$"),
        lambda m: f"{m.group(1)}/{{isin}}",
    ),
    (
        re.compile(r"^(/amundi/[^/]+/[^/]+/instit)/[^/]+/?$"),
        lambda m: f"{m.group(1)}/{{isin}}",
    ),
    (
        re.compile(r"^(/en/api/v\d+/download/document)/[^/]+(/.*)$"),
        lambda m: f"{m.group(1)}/{{isin}}{m.group(2)}",
    ),
)

_SAFE_DIAGNOSTIC_PREFIX_RE = re.compile(r"\b(invest|isa|account\s+[AB])\s*:", re.IGNORECASE)
_DIAG_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+([1-5]\d{2})\b", re.IGNORECASE)
_ALLOWED_NETWORK_MARKERS: tuple[tuple[str, str], ...] = (
    ("connecterror", "ConnectError"),
    ("connecttimeout", "ConnectTimeout"),
    ("readtimeout", "ReadTimeout"),
    ("writetimeout", "WriteTimeout"),
    ("pooltimeout", "PoolTimeout"),
    ("remoteprotocolerror", "RemoteProtocolError"),
    ("networkerror", "NetworkError"),
    ("timeouterror", "TimeoutError"),
    ("connectionerror", "ConnectionError"),
    ("connection reset", "connection reset"),
    ("server disconnected", "server disconnected"),
    ("timed out", "timed out"),
)
_RECONCILIATION_CHECK_NAMES: tuple[str, ...] = (
    "positions_match_investments",
    "cash_plus_investments_matches_total",
)
_RECONCILIATION_STATUS_TOKENS: frozenset[str] = frozenset(
    {"unverified", "partial", "incomplete", "mismatch", "missing", "unreconciled"}
)
_ALLOWED_RECONCILIATION_ITEMS: frozenset[str] = (
    frozenset(_RECONCILIATION_CHECK_NAMES) | _RECONCILIATION_STATUS_TOKENS
)
ALLOWED_CANCEL_REASONS: frozenset[str] = frozenset(
    {
        "cancelled by operator",
        "cancelled by system",
        "cancelled during shutdown",
        "superseded by newer refresh",
        "job cancelled",
        "job cancelled at a stage boundary",
        "job cancelled after worker lease expired",
    }
)

_SAFE_EXC_TYPE_SUFFIXES: tuple[str, ...] = (
    "Error",
    "Exception",
    "Warning",
    "Exit",
    "Interrupt",
    "Failure",
)
_SAFE_EXACT_EXC_TYPES: frozenset[str] = frozenset(
    {
        "BaseException",
        "Exception",
        "GeneratorExit",
        "KeyboardInterrupt",
        "StopAsyncIteration",
        "StopIteration",
        "SystemExit",
    }
)
_CAPITALIZED_EXC_TYPE_RE = re.compile(r"^[A-Z][A-Za-z0-9_]{0,63}$")
_HTTP_CLIENT_STATUS_RE = re.compile(
    r"(?:\bHTTP(?:/[0-9.]+)?\s+(?:Error\s+)?(?P<s1>[1-5]\d{2})\b"
    r"|\b(?P<s2>[45]\d{2})\s+(?:Client|Server)\s+Error\b"
    r"|\bstatus(?:_code|\s+code)?\s*[:=]\s*(?P<s3>[1-5]\d{2})\b)",
    re.IGNORECASE,
)
_UVICORN_ERROR_LOGGERS: frozenset[str] = frozenset({"uvicorn", "uvicorn.error", "uvicorn.asgi"})
_SAFE_LIFESPAN_SUMMARY_RE = re.compile(
    r"^application (?P<phase>startup|shutdown) failed"
    r"(?:\s+\((?P<exc_type>[A-Z][A-Za-z0-9_]{0,63})\))?$"
)
_UVICORN_SAFE_ERROR_MESSAGES: dict[str, tuple[str, dict[str, object]]] = {
    "Application startup failed. Exiting.": (
        "Application startup failed. Exiting.",
        {
            "event": "lifespan_startup_failed",
            "phase": "startup",
            "error_code": "lifespan_startup_failed",
        },
    ),
    "Application shutdown failed. Exiting.": (
        "Application shutdown failed. Exiting.",
        {
            "event": "lifespan_shutdown_failed",
            "phase": "shutdown",
            "error_code": "lifespan_shutdown_failed",
        },
    ),
    "Exception in 'lifespan' protocol": (
        "Exception in 'lifespan' protocol",
        {"event": "lifespan_error", "error_code": "lifespan_error"},
    ),
    "Exception in ASGI application": (
        "Exception in ASGI application",
        {"event": "asgi_error", "error_code": "asgi_error"},
    ),
    "ASGI callable returned without sending handshake.": (
        "ASGI callable returned without sending handshake.",
        {"event": "asgi_protocol_error", "error_code": "asgi_protocol_error"},
    ),
    "ASGI callable returned without completing handshake.": (
        "ASGI callable returned without completing handshake.",
        {"event": "asgi_protocol_error", "error_code": "asgi_protocol_error"},
    ),
    "ASGI callable returned without starting response.": (
        "ASGI callable returned without starting response.",
        {"event": "asgi_protocol_error", "error_code": "asgi_protocol_error"},
    ),
    "ASGI callable returned without completing response.": (
        "ASGI callable returned without completing response.",
        {"event": "asgi_protocol_error", "error_code": "asgi_protocol_error"},
    ),
    "Invalid UTF-8 sequence received from client.": (
        "Invalid UTF-8 sequence received from client.",
        {"event": "websocket_protocol_error", "error_code": "websocket_protocol_error"},
    ),
}
_UVICORN_CHILD_START_FAIL_RE = re.compile(
    r"^Child process \[\d+\] failed to start, stopping the parent process\.$"
)
_UVICORN_SHUTDOWN_TIMEOUT_RE = re.compile(
    r"^Cancel \d+ running task\(s\), timeout graceful shutdown exceeded$"
)

_UVICORN_ACCESS_RE = re.compile(
    r'^(?P<prefix>.*?")(?P<method>[A-Z]+)\s+(?P<target>\S+)'
    r'(?P<suffix>\s+HTTP/[0-9.]+")(?:\s+(?P<status>\d{3}))?(?P<tail>.*)$'
)

_BENIGN_PHRASE_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "at",
        "be",
        "been",
        "configured",
        "detected",
        "disabled",
        "empty",
        "enabled",
        "failed",
        "found",
        "from",
        "has",
        "have",
        "in",
        "is",
        "missing",
        "not",
        "of",
        "on",
        "or",
        "present",
        "required",
        "set",
        "the",
        "to",
        "unavailable",
        "unset",
        "was",
        "were",
    }
)

_BENIGN_SECRET_FOLLOWERS: frozenset[str] = _BENIGN_PHRASE_WORDS | frozenset(
    {
        "check",
        "checks",
        "directory",
        "env",
        "field",
        "fields",
        "file",
        "files",
        "header",
        "headers",
        "key",
        "keys",
        "manager",
        "permission",
        "permissions",
        "policy",
        "rotation",
        "store",
        "tightening",
        "token",
        "tokens",
        "value",
        "values",
    }
)

_EXC_CODE_OVERRIDES: dict[str, str] = {
    "FileNotFoundError": "file_not_found",
    "PermissionError": "permission_denied",
    "TimeoutError": "timeout_error",
    "ConnectionError": "connection_error",
    "OperationalError": "sqlite_operational_error",
    "DatabaseError": "sqlite_database_error",
    "IntegrityError": "sqlite_integrity_error",
}

_OWN_CODE_MODULE_PREFIXES: tuple[str, ...] = (
    "trading_max.",
    "services.api.",
    "trading_max_api.",
)


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def _is_sensitive_key(key: str) -> bool:
    normalized = _normalize_key(key)
    if normalized in SENSITIVE_DROP_KEYS:
        return True
    return any(stem in normalized for stem in _SENSITIVE_KEY_STEMS)


def is_http_client_logger(logger_name: str) -> bool:
    """Return True when the logger belongs to an HTTP client or market provider."""
    return any(
        logger_name == prefix or logger_name.startswith(prefix + ".")
        for prefix in HTTP_CLIENT_LOGGER_PREFIXES
    )


def _match_outbound_template(path: str) -> str | None:
    if path in _OUTBOUND_STATIC_ENDPOINTS:
        return path
    for pattern, render in _OUTBOUND_TEMPLATE_RULES:
        matched = pattern.match(path)
        if matched is not None:
            return render(matched)
    return None


def _classify_outbound_provider(hostname: str | None, *, logger_name: str = "") -> str:
    host = (hostname or "").strip().lower().rstrip(".")
    if host:
        if host == "trading212.com" or host.endswith(".trading212.com"):
            return "trading212"
        if host.endswith(".amazonaws.com"):
            return "s3"
        if host == "yahoo.com" or host.endswith(".yahoo.com"):
            return "yahoo"
        if host == "alpaca.markets" or host.endswith(".alpaca.markets"):
            return "alpaca"
        if host == "eodhd.com" or host.endswith(".eodhd.com"):
            return "eodhd"
        if host in {"api.openai.com", "auth.openai.com", "chatgpt.com"}:
            return "openai"
        if host == "api.anthropic.com":
            return "anthropic"
        if host == "generativelanguage.googleapis.com":
            return "google"
        if host == "api.deepseek.com":
            return "deepseek"
        if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
            return "openrouter"
        if host == "opencode.ai" or host.endswith(".opencode.ai"):
            return "opencode"
        if host == "sec.gov" or host.endswith(".sec.gov"):
            return "sec"
        if host in {"127.0.0.1", "localhost", "::1", "testserver"}:
            return "local"
        return "external"
    root = logger_name.split(".", maxsplit=1)[0].lower()
    if root == "yfinance":
        return "yahoo"
    if root in {
        "httpx",
        "httpx2",
        "httpcore",
        "httpcore2",
        "urllib3",
        "curl_cffi",
        "requests",
        "aiohttp",
    }:
        return root.rstrip("2")
    return "external"


def _outbound_endpoint_template(
    raw_url_or_path: str,
    *,
    hostname: str | None = None,
    local_route_resolver: Callable[[str], str] | None = None,
) -> tuple[str, str]:
    core = raw_url_or_path.strip()
    if core.endswith("..."):
        core = core[:-3]
    try:
        parts = urlsplit(core)
        parsed_host = parts.hostname or hostname
        path = parts.path or ""
    except ValueError:
        return _classify_outbound_provider(hostname), UNMATCHED_ROUTE
    provider = _classify_outbound_provider(parsed_host)
    if provider == "local" and local_route_resolver is not None:
        return provider, local_route_resolver(path)
    matched = _match_outbound_template(path)
    if matched is not None:
        return provider, matched
    return provider, UNMATCHED_ROUTE


def _redact_url_path(path: str) -> str:
    if not path:
        return ""
    matched_template = _match_outbound_template(path)
    if matched_template is not None:
        return matched_template
    segments = path.split("/")
    cleaned: list[str] = []
    for segment in segments:
        if not segment:
            cleaned.append("")
            continue
        if (
            _ACCOUNT_CODE_RE.search(segment)
            or _IBAN_RE.search(segment)
            or _ISIN_SEGMENT_RE.fullmatch(segment)
            or _JWT_RE.search(segment)
            or _PREFIXED_TOKEN_RE.search(segment)
            or _PRESIGNED_PARAM_RE.search(segment)
            or _SECRET_KV_RE.search(segment)
        ):
            cleaned.append(REDACTED)
        else:
            cleaned.append(segment)
    return "/".join(cleaned)


def redact_url(url: str) -> str:
    """Strip userinfo, query strings, fragments, and sensitive path segments from a URL."""
    trailing = ""
    core = url
    while core and core[-1] in ",;.:!?":
        trailing = core[-1] + trailing
        core = core[:-1]
    if not core:
        return url
    try:
        parts = urlsplit(core)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return REDACTED + trailing
    if not parts.scheme or not hostname:
        return REDACTED + trailing
    formatted_host = f"[{hostname}]" if ":" in hostname else hostname
    netloc = f"{formatted_host}:{port}" if port is not None else formatted_host
    safe_path = _redact_url_path(parts.path)
    return urlunsplit((parts.scheme, netloc, safe_path, "", "")) + trailing


def _replace_secret_phrase(match: re.Match[str]) -> str:
    raw_value = match.group("val")
    unquoted = raw_value.strip("\"'").lower()
    if unquoted in _BENIGN_PHRASE_WORDS or raw_value == REDACTED:
        return match.group(0)
    return f"{match.group(1)} {match.group(2)} {REDACTED}"


def _replace_secret_noun_value(match: re.Match[str]) -> str:
    raw_value = match.group("val")
    unquoted = raw_value.strip("\"'").lower()
    if unquoted in _BENIGN_SECRET_FOLLOWERS or raw_value == REDACTED:
        return match.group(0)
    return f"{match.group(1)} {REDACTED}"


def _replace_kv_redacted(match: re.Match[str]) -> str:
    quote = match.group("q")
    key = match.group("k")
    unit = match.groupdict().get("unit") or ""
    sep = match.group("sep")
    if quote:
        return (
            f"{quote}{key}{unit}{quote}{sep} {REDACTED}"
            if sep == ":"
            else f"{quote}{key}{unit}{quote}={REDACTED}"
        )
    return f"{key}{unit}={REDACTED}"


def redact_text(text: str) -> str:
    """Scrub secrets, pre-signed URLs, queries, symbols, account IDs, and money amounts."""
    if not text:
        return text
    cleaned = _PEM_KEY_RE.sub(REDACTED, text)
    cleaned = _URL_RE.sub(lambda match: redact_url(match.group(0)), cleaned)
    cleaned = _HEADERS_LIST_RE.sub(f"headers={REDACTED}", cleaned)
    cleaned = _HEADERS_DICT_RE.sub(f"headers={REDACTED}", cleaned)
    cleaned = _PARAMS_DICT_RE.sub(f"params={REDACTED}", cleaned)
    cleaned = _BYTE_HEADER_TUPLE_RE.sub(REDACTED, cleaned)
    cleaned = _HTTP_TARGET_QUERY_RE.sub(r"\1 \2", cleaned)
    cleaned = _PRESIGNED_PARAM_RE.sub(REDACTED, cleaned)
    cleaned = _QUERY_SENSITIVE_PARAM_RE.sub(rf"\1{REDACTED}", cleaned)
    cleaned = _INLINE_TICKER_KV_RE.sub(_replace_kv_redacted, cleaned)
    cleaned = _DOLLAR_TICKER_RE.sub(f"{REDACTED}:", cleaned)
    cleaned = _AUTH_HEADER_RE.sub(REDACTED, cleaned)
    cleaned = _COOKIE_HEADER_RE.sub(REDACTED, cleaned)
    cleaned = _AUTH_SCHEME_RE.sub(REDACTED, cleaned)
    cleaned = _SECRET_KV_RE.sub(_replace_kv_redacted, cleaned)
    cleaned = _SECRET_PHRASE_RE.sub(_replace_secret_phrase, cleaned)
    cleaned = _SECRET_NOUN_VALUE_RE.sub(_replace_secret_noun_value, cleaned)
    cleaned = _JWT_RE.sub(REDACTED, cleaned)
    cleaned = _PREFIXED_TOKEN_RE.sub(REDACTED, cleaned)
    cleaned = _ACCOUNT_KV_RE.sub(_replace_kv_redacted, cleaned)
    cleaned = _ACCOUNT_PHRASE_RE.sub(f"account {REDACTED}", cleaned)
    cleaned = _ACCOUNT_NUMBER_RE.sub(f"account {REDACTED}", cleaned)
    cleaned = _ACCOUNT_CODE_RE.sub(REDACTED, cleaned)
    cleaned = _IBAN_RE.sub(REDACTED, cleaned)
    cleaned = _UK_SORT_CODE_RE.sub(REDACTED, cleaned)
    cleaned = _MONEY_PREFIX_RE.sub(REDACTED, cleaned)
    cleaned = _MONEY_SUFFIX_RE.sub(REDACTED, cleaned)
    cleaned = _MONEY_SYMBOL_RE.sub(REDACTED, cleaned)
    return _MONEY_KV_RE.sub(_replace_kv_redacted, cleaned)


def _extract_http_client_status(message: str) -> int | None:
    match = _HTTP_CLIENT_STATUS_RE.search(message)
    if match is None:
        return None
    raw = match.group("s1") or match.group("s2") or match.group("s3")
    if raw is None:
        return None
    status = int(raw)
    return status if 100 <= status <= 599 else None


def _classify_http_client_category(
    message: str,
    *,
    status: int | None,
    default: str,
) -> str:
    lowered = message.lower()
    if (
        status == 429
        or "too many requests" in lowered
        or "toomanyrequests" in lowered
        or "rate limit" in lowered
    ):
        return "rate_limited"
    if "timeout" in lowered or "timed out" in lowered:
        return "timeout"
    if _extract_network_marker(message) is not None:
        return "network_error"
    if status is not None and 400 <= status <= 599:
        return "http_error"
    if "exchangetimezonename" in lowered:
        return "timezone_fetch_failed"
    if "failed to get ticker" in lowered:
        return "ticker_fetch_failed"
    if "failed to get fund" in lowered:
        return "fund_fetch_failed"
    if "failed to get industry" in lowered or "failed to get sector" in lowered:
        return "domain_fetch_failed"
    if "failed download" in lowered:
        return "download_failed"
    if (
        "delisted" in lowered
        or "no timezone" in lowered
        or "no price data" in lowered
        or "no data found" in lowered
    ):
        return "delisted_or_missing"
    if (
        "failed to parse" in lowered
        or "failed to decode" in lowered
        or "jsondecode" in lowered
        or "faulty" in lowered
    ):
        return "parse_error"
    if "websocket" in lowered:
        return "websocket_error"
    if "retrying" in lowered:
        return "retrying"
    return default


def redact_http_client_event(
    message: str,
    *,
    logger_name: str = "",
    levelno: int = logging.INFO,
    route_resolver: Callable[[str], str] | None = None,
) -> tuple[str, dict[str, object]]:
    """Convert HTTP client log messages into fixed, allow-listed structured events.

    Recognized request lines emit `provider`, allow-listed `route` template, `method`,
    and `status`. All other third-party client and provider records (at every level,
    including `yfinance` ERROR records) collapse to a fixed message and category code
    so held symbols, parameter dictionaries, crumbs, headers, and raw exception text
    never reach logs.
    """
    stripped = message.strip()
    httpx_match = _HTTPX_REQUEST_RE.match(stripped)
    if httpx_match is not None:
        provider, route = _outbound_endpoint_template(
            httpx_match.group("url"),
            local_route_resolver=route_resolver,
        )
        extras: dict[str, object] = {
            "provider": provider,
            "method": httpx_match.group("method"),
            "route": route,
        }
        status_raw = httpx_match.group("status")
        if status_raw is not None:
            extras["status"] = int(status_raw)
        return "http client request", extras

    urllib3_match = _URLLIB3_REQUEST_RE.match(stripped)
    if urllib3_match is not None:
        origin_host: str | None = None
        try:
            origin_host = urlsplit(urllib3_match.group("origin")).hostname
        except ValueError:
            origin_host = None
        provider, route = _outbound_endpoint_template(
            urllib3_match.group("target"),
            hostname=origin_host,
            local_route_resolver=route_resolver,
        )
        return "http client request", {
            "provider": provider,
            "method": urllib3_match.group("method"),
            "route": route,
            "status": int(urllib3_match.group("status")),
        }

    yf_url_match = _YF_URL_DEBUG_RE.match(message)
    if yf_url_match is not None:
        provider, route = _outbound_endpoint_template(
            yf_url_match.group("url"),
            local_route_resolver=route_resolver,
        )
        return "http client request", {
            "provider": provider,
            "route": route,
            "event": "url",
        }

    if _YF_PARAMS_DEBUG_RE.match(message) is not None:
        return "http client request", {
            "provider": _classify_outbound_provider(None, logger_name=logger_name),
            "event": "params",
        }

    logger_root = logger_name.split(".", maxsplit=1)[0].lower()
    if logger_root in {"httpcore", "httpcore2"}:
        httpcore_match = _HTTPCORE_EVENT_RE.match(message)
        if httpcore_match is not None:
            event_name = httpcore_match.group("event")
            if not _is_sensitive_key(event_name):
                return (
                    "http client debug" if levelno <= logging.DEBUG else "http client event",
                    {
                        "provider": _classify_outbound_provider(None, logger_name=logger_name),
                        "event": event_name,
                    },
                )

    url_match = _URL_RE.search(stripped)
    route_extra: str | None = None
    if url_match is not None:
        provider, route_extra = _outbound_endpoint_template(
            url_match.group(0),
            local_route_resolver=route_resolver,
        )
    else:
        provider = _classify_outbound_provider(None, logger_name=logger_name)

    if levelno <= logging.DEBUG:
        return "http client debug", {
            "provider": provider,
            "event": "debug",
        }

    status = _extract_http_client_status(stripped)
    extras = {"provider": provider}
    if route_extra is not None:
        extras["route"] = route_extra
    if status is not None:
        extras["status"] = status

    if levelno < logging.WARNING:
        extras["event"] = "info"
        return "http client event", extras

    if levelno < logging.ERROR:
        extras["event"] = _classify_http_client_category(
            stripped,
            status=status,
            default="warning",
        )
        return "http client warning", extras

    default_error = "provider_error" if logger_root == "yfinance" else "client_error"
    category = _classify_http_client_category(
        stripped,
        status=status,
        default=default_error,
    )
    extras["event"] = category
    extras["error_code"] = category
    return "http client error", extras


def redact_http_client_message(
    message: str,
    *,
    logger_name: str = "",
    levelno: int = logging.INFO,
) -> str:
    """Sanitize a message from an HTTP client logger into a safe single-line summary."""
    summary, extras = redact_http_client_event(
        message,
        logger_name=logger_name,
        levelno=levelno,
    )
    if not extras:
        return summary
    parts = [summary]
    for key in ("provider", "method", "route", "status", "event"):
        if key in extras:
            parts.append(f"{key}={extras[key]}")
    return " ".join(parts)


def redact_route(
    target: str,
    *,
    route_template: str | None = None,
    routes: Sequence[tuple[re.Pattern[str], str]] | None = None,
) -> str:
    """Resolve a request target to a route template, never returning raw paths or query strings."""
    if route_template:
        template_path = urlsplit(route_template).path.strip()
        if template_path.startswith("/") and "?" not in template_path:
            return redact_text(template_path)
    raw = target.strip()
    if not raw:
        return UNMATCHED_ROUTE
    parsed_path = urlsplit(raw).path
    if not parsed_path.startswith("/"):
        return UNMATCHED_ROUTE
    if parsed_path in _STATIC_SAFE_ROUTES:
        return parsed_path
    if routes:
        for pattern, template in routes:
            if pattern.match(parsed_path) is not None:
                return template
    return UNMATCHED_ROUTE


def _camel_to_snake(name: str) -> str:
    first = _CAMEL_BOUNDARY_1_RE.sub(r"\1_\2", name)
    return _CAMEL_BOUNDARY_2_RE.sub(r"\1_\2", first).lower()


def _is_safe_exc_type_name(name: str) -> bool:
    return (
        bool(_CAPITALIZED_EXC_TYPE_RE.fullmatch(name))
        and (name in _SAFE_EXACT_EXC_TYPES or name.endswith(_SAFE_EXC_TYPE_SUFFIXES))
        and not _is_sensitive_key(name)
        and not _ACCOUNT_CODE_RE.search(name)
    )


def _derive_error_code_from_type_name(type_name: str) -> str:
    override = _EXC_CODE_OVERRIDES.get(type_name)
    if override is not None:
        return override
    candidate = _camel_to_snake(type_name)
    if _SAFE_CODE_RE.fullmatch(candidate) and not _is_sensitive_key(candidate):
        return candidate
    return "unhandled_error"


def derive_error_code(
    exc: BaseException | None,
    exc_type: type[BaseException] | None = None,
) -> str:
    """Return a stable, low-cardinality error code for an exception."""
    if exc is not None:
        module = exc.__class__.__module__
        raw_code = getattr(exc, "code", None)
        if (
            module.startswith(_OWN_CODE_MODULE_PREFIXES)
            and isinstance(raw_code, str)
            and _SAFE_CODE_RE.fullmatch(raw_code)
            and not _is_sensitive_key(raw_code)
        ):
            return raw_code
    resolved_type = exc_type or (type(exc) if exc is not None else None)
    if resolved_type is None:
        return "unhandled_error"
    return _derive_error_code_from_type_name(resolved_type.__name__)


def redact_exception(
    exc: BaseException | tuple[type[BaseException], BaseException, object] | None,
    *,
    error_code: str | None = None,
    allow_message_codes: AbstractSet[str] = ALLOWED_EXCEPTION_MESSAGE_CODES,
) -> dict[str, str]:
    """Reduce an exception or `exc_info` tuple to `error_type` and stable `error_code`."""
    exc_type: type[BaseException] | None = None
    exc_value: BaseException | None = None
    if isinstance(exc, tuple):
        if len(exc) >= 2:
            exc_type = exc[0]
            exc_value = exc[1]
    elif isinstance(exc, BaseException):
        exc_type = type(exc)
        exc_value = exc

    type_name = exc_type.__name__ if exc_type is not None else "Exception"
    if not _SAFE_EXC_TYPE_RE.fullmatch(type_name):
        type_name = "Exception"

    if (
        error_code is not None
        and _SAFE_CODE_RE.fullmatch(error_code)
        and not _is_sensitive_key(error_code)
    ):
        resolved_code = error_code
    else:
        resolved_code = derive_error_code(exc_value, exc_type)

    summary: dict[str, str] = {
        "error_type": type_name,
        "error_code": resolved_code,
    }
    if exc_value is not None and resolved_code in allow_message_codes:
        detail = redact_text(str(exc_value)).strip()
        if detail:
            summary["error_detail"] = detail
    return summary


def format_exception_summary(
    exc: BaseException,
    *,
    error_code: str | None = None,
    allow_message_codes: AbstractSet[str] = ALLOWED_EXCEPTION_MESSAGE_CODES,
) -> str:
    """Format an exception as a stable code and type without leaking its message."""
    summary = redact_exception(
        exc,
        error_code=error_code,
        allow_message_codes=allow_message_codes,
    )
    base = f"{summary['error_code']} ({summary['error_type']})"
    detail = summary.get("error_detail")
    return f"{base}: {detail}" if detail else base


def _normalize_diagnostic_prefix(raw: str) -> str | None:
    collapsed = " ".join(raw.strip().split())
    lowered = collapsed.lower()
    if lowered in {"invest", "isa"}:
        return lowered
    if lowered == "account a":
        return "account A"
    if lowered == "account b":
        return "account B"
    return None


def _extract_network_marker(
    text: str,
    exc: BaseException | None = None,
) -> str | None:
    if exc is not None:
        for candidate in (exc.__cause__, exc):
            if candidate is None:
                continue
            name_lower = type(candidate).__name__.lower()
            for needle, canonical in _ALLOWED_NETWORK_MARKERS:
                if name_lower == needle:
                    return canonical
    lowered = text.lower()
    for needle, canonical in _ALLOWED_NETWORK_MARKERS:
        if needle in lowered:
            return canonical
    return None


def _extract_failed_reconciliation_items(
    text: str,
    explicit_checks: Sequence[str] | None = None,
) -> list[str]:
    if explicit_checks is not None:
        return [
            item for item in dict.fromkeys(explicit_checks) if item in _ALLOWED_RECONCILIATION_ITEMS
        ]
    found: list[str] = []
    for check_name in _RECONCILIATION_CHECK_NAMES:
        if re.search(rf"['\"]?{check_name}['\"]?\s*:\s*False\b", text) or re.search(
            rf"\b{check_name}\b(?!['\"]?\s*:\s*True\b)", text
        ):
            found.append(check_name)
    lowered = text.lower()
    if "strict broker reconciliation failed" in lowered:
        tail = lowered.split("strict broker reconciliation failed", maxsplit=1)[1]
        for token in sorted(_RECONCILIATION_STATUS_TOKENS):
            if re.search(rf"\b{token}\b", tail) and token not in found:
                found.append(token)
    return found


def _summarize_diagnostic_segment(
    code: str,
    segment: str,
    *,
    exc: BaseException | None = None,
    status_code: int | None = None,
    failed_checks: Sequence[str] | None = None,
) -> str:
    lowered = segment.lower()
    if failed_checks is not None or "reconciliation failed" in lowered:
        items = _extract_failed_reconciliation_items(segment, failed_checks)
        label = (
            "strict broker reconciliation failed"
            if "strict broker reconciliation failed" in lowered
            else "broker snapshot reconciliation failed"
        )
        return f"{label}: {', '.join(items)}" if items else label

    resolved_status = status_code
    if resolved_status is None:
        http_match = _DIAG_HTTP_STATUS_RE.search(segment)
        if http_match is not None:
            resolved_status = int(http_match.group(1))
    if resolved_status is not None and 100 <= resolved_status <= 599:
        if "trading 212" in lowered or code.startswith("broker."):
            return f"Trading 212 returned HTTP {resolved_status} ({code})"
        return f"HTTP {resolved_status} ({code})"

    if code == "broker.rate_limited" or "toomanyrequests" in lowered or "rate limit" in lowered:
        return f"HTTP 429 ({code})"

    network_marker = _extract_network_marker(segment, exc=exc)
    if network_marker is not None:
        if "trading 212" in lowered or code.startswith("broker."):
            return f"Trading 212 request failed ({network_marker})"
        return f"{code} ({network_marker})"

    if exc is not None:
        cause = exc.__cause__
        resolved_exc = cause if isinstance(cause, BaseException) else exc
        exc_type = type(resolved_exc).__name__
        if not _SAFE_EXC_TYPE_RE.fullmatch(exc_type):
            exc_type = "Exception"
        return f"{code} ({exc_type})"
    stripped_segment = segment.strip().rstrip(";").strip()
    if stripped_segment.startswith(f"{code} (") and stripped_segment.endswith(")"):
        candidate_type = stripped_segment[len(code) + 2 : -1]
        if _is_safe_exc_type_name(candidate_type):
            return f"{code} ({candidate_type})"
    return code


def format_task_diagnostic(
    error_code: str | None,
    message: str | None = None,
    *,
    exc: BaseException | None = None,
    profile: str | None = None,
    status_code: int | None = None,
    failed_checks: Sequence[str] | None = None,
) -> str:
    """Build a safe task diagnostic from error code and allow-listed failure metadata.

    Preserves safe account/profile tags (`invest`, `isa`, `account A`, `account B`),
    HTTP status codes, allow-listed network error classes, and failed reconciliation
    check names while dropping provider bodies, numeric amounts, and arbitrary text.
    """
    if (
        isinstance(error_code, str)
        and _SAFE_CODE_RE.fullmatch(error_code)
        and not _is_sensitive_key(error_code)
    ):
        safe_code = error_code
    elif exc is not None:
        safe_code = derive_error_code(exc)
    else:
        safe_code = "task_failed"

    safe_profile = _normalize_diagnostic_prefix(profile) if profile else None
    text = message or ""
    if safe_profile is None and text:
        matches = list(_SAFE_DIAGNOSTIC_PREFIX_RE.finditer(text))
        if len(matches) >= 2 and all((m.group(1).lower().startswith("account ")) for m in matches):
            rendered_parts: list[str] = []
            seen_prefixes: set[str] = set()
            for idx, match in enumerate(matches):
                prefix = _normalize_diagnostic_prefix(match.group(1))
                if prefix is None or prefix in seen_prefixes:
                    continue
                seen_prefixes.add(prefix)
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
                part_body = text[match.end() : end]
                summary = _summarize_diagnostic_segment(safe_code, part_body, exc=exc)
                rendered_parts.append(f"{prefix}: {summary}")
            if rendered_parts:
                return "; ".join(rendered_parts)
        if matches and matches[0].start() == 0:
            safe_profile = _normalize_diagnostic_prefix(matches[0].group(1))
            text = text[matches[0].end() :]

    summary = _summarize_diagnostic_segment(
        safe_code,
        text,
        exc=exc,
        status_code=status_code,
        failed_checks=failed_checks,
    )
    return f"{safe_profile}: {summary}" if safe_profile else summary


def sanitize_cancel_reason(
    reason: str | None,
    *,
    default: str = "cancelled by operator",
) -> str:
    """Return only an explicitly allow-listed cancellation reason, else a fixed default."""
    safe_default = default if default in ALLOWED_CANCEL_REASONS else "cancelled by operator"
    if not isinstance(reason, str):
        return safe_default
    cleaned = " ".join(reason.strip().split()).lower()
    if cleaned in ALLOWED_CANCEL_REASONS:
        return cleaned
    return safe_default


def _extract_exc_type_from_text(exc_text: str) -> str:
    lines = exc_text.splitlines()
    last_frame_idx = -1
    for idx, line in enumerate(lines):
        if line.startswith((" ", "\t")) or line.startswith("Traceback ("):
            last_frame_idx = idx
    for line in lines[last_frame_idx + 1 :]:
        stripped = line.strip()
        if not stripped or line[0].isspace():
            continue
        head = stripped.split(":", maxsplit=1)[0].strip().rsplit(".", maxsplit=1)[-1]
        if _is_safe_exc_type_name(head):
            return head
        break
    return "Exception"


def format_lifespan_failure_message(
    phase: Literal["startup", "shutdown"],
    raw_message: str | None = None,
) -> str:
    """Build a safe ASGI lifespan failure message without tracebacks or exception bodies."""
    safe_phase = "shutdown" if phase == "shutdown" else "startup"
    base = f"application {safe_phase} failed"
    if isinstance(raw_message, str) and "Traceback (" in raw_message:
        exc_type = _extract_exc_type_from_text(raw_message)
        return f"{base} ({exc_type})"
    return base


def _sanitize_allowed_value(
    value: object,
    *,
    allowlist: AbstractSet[str],
    unknown: Literal["mask", "drop"],
    drop_keys: AbstractSet[str],
    allow_exception_codes: AbstractSet[str],
    depth: int = 0,
) -> object:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Path):
        return redact_text(str(value))
    if isinstance(value, BaseException):
        return format_exception_summary(value, allow_message_codes=allow_exception_codes)
    if depth >= 4:
        return REDACTED
    if isinstance(value, Mapping):
        return redact_mapping(
            value,
            allowlist=allowlist,
            unknown=unknown,
            drop_keys=drop_keys,
            allow_exception_codes=allow_exception_codes,
            _depth=depth + 1,
        )
    if isinstance(value, list | tuple):
        return [
            _sanitize_allowed_value(
                item,
                allowlist=allowlist,
                unknown=unknown,
                drop_keys=drop_keys,
                allow_exception_codes=allow_exception_codes,
                depth=depth + 1,
            )
            for item in value
        ]
    return REDACTED


def _is_nonnegative_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _sanitize_field_value(
    key: str,
    value: object,
    *,
    allowlist: AbstractSet[str],
    unknown: Literal["mask", "drop"],
    drop_keys: AbstractSet[str],
    allow_exception_codes: AbstractSet[str],
    depth: int = 0,
) -> tuple[bool, object]:
    """Validate known numeric counts and identifier enums before free-text redaction."""
    if key in _NONNEGATIVE_INT_FIELDS:
        if value is None or _is_nonnegative_int(value):
            return True, value
        return False, None
    if key == "status":
        if value is None or _is_nonnegative_int(value):
            return True, value
        if isinstance(value, str):
            if (
                _SAFE_CODE_RE.fullmatch(value)
                and not _is_sensitive_key(value)
                and not _ACCOUNT_CODE_RE.search(value)
            ):
                return True, value
            return True, redact_text(value)
        return False, None
    if key == "method" and isinstance(value, str) and value in _HTTP_METHODS:
        return True, value
    if key == "error_type" and isinstance(value, str):
        return True, value if _SAFE_EXC_TYPE_RE.fullmatch(value) else "Exception"
    if key in _CODE_IDENTIFIER_FIELDS and isinstance(value, str):
        if (
            _SAFE_CODE_RE.fullmatch(value)
            and not _is_sensitive_key(value)
            and not _ACCOUNT_CODE_RE.search(value)
            and not _PREFIXED_TOKEN_RE.search(value)
        ):
            return True, value
        return True, redact_text(value)
    return True, _sanitize_allowed_value(
        value,
        allowlist=allowlist,
        unknown=unknown,
        drop_keys=drop_keys,
        allow_exception_codes=allow_exception_codes,
        depth=depth,
    )


def redact_mapping(
    mapping: Mapping[object, object],
    *,
    allowlist: AbstractSet[str] = ALLOWED_LOG_EXTRA_FIELDS,
    unknown: Literal["mask", "drop"] = "mask",
    drop_keys: AbstractSet[str] = SENSITIVE_DROP_KEYS,
    allow_exception_codes: AbstractSet[str] = ALLOWED_EXCEPTION_MESSAGE_CODES,
    _depth: int = 0,
) -> dict[str, object]:
    """Filter a mapping against an explicit field allow-list and scrub retained values."""
    cleaned: dict[str, object] = {}
    for raw_key, value in mapping.items():
        if not isinstance(raw_key, str):
            continue
        if raw_key in _TOKEN_COUNT_FIELDS and raw_key in allowlist:
            if value is None or _is_nonnegative_int(value):
                cleaned[raw_key] = value
            continue
        normalized = _normalize_key(raw_key)
        if normalized in drop_keys or _is_sensitive_key(raw_key):
            continue
        if raw_key in allowlist:
            keep, sanitized = _sanitize_field_value(
                raw_key,
                value,
                allowlist=allowlist,
                unknown=unknown,
                drop_keys=drop_keys,
                allow_exception_codes=allow_exception_codes,
                depth=_depth,
            )
            if keep:
                cleaned[raw_key] = sanitized
        elif unknown == "mask" and _SAFE_KEY_RE.fullmatch(raw_key):
            cleaned[raw_key] = REDACTED
    return cleaned


def redact_event(
    payload: Mapping[str, object],
    *,
    allowlist: AbstractSet[str] = ALLOWED_LOG_EXTRA_FIELDS,
    unknown: Literal["mask", "drop"] = "drop",
    allow_exception_codes: AbstractSet[str] = ALLOWED_EXCEPTION_MESSAGE_CODES,
) -> dict[str, object]:
    """Reusable hook for traces (MX-5), OVH admin storage, and summary emails."""
    return redact_mapping(
        payload,
        allowlist=allowlist,
        unknown=unknown,
        allow_exception_codes=allow_exception_codes,
    )


def redact_diagnostic_payload(
    payload: Mapping[str, object],
    *,
    allowlist: AbstractSet[str] = ALLOWED_DIAGNOSTIC_FIELDS,
    unknown: Literal["mask", "drop"] = "drop",
    allow_exception_codes: AbstractSet[str] = ALLOWED_EXCEPTION_MESSAGE_CODES,
) -> dict[str, object]:
    """Filter and scrub a structured task-diagnostic mapping."""
    return redact_mapping(
        payload,
        allowlist=allowlist,
        unknown=unknown,
        allow_exception_codes=allow_exception_codes,
    )


def _format_uvicorn_access_message(
    raw_message: str,
    route_resolver: Callable[[str], str],
) -> tuple[str, dict[str, object]]:
    match = _UVICORN_ACCESS_RE.match(raw_message)
    if match is None:
        return redact_text(raw_message), {}
    method = match.group("method")
    route = route_resolver(match.group("target"))
    status_raw = match.group("status")
    status_suffix = f" {status_raw}" if status_raw is not None else ""
    rebuilt = f"{match.group('prefix')}{method} {route}{match.group('suffix')}{status_suffix}{match.group('tail')}"
    extras: dict[str, object] = {"method": method, "route": route}
    if status_raw is not None:
        extras["status"] = int(status_raw)
    return redact_text(rebuilt), extras


def _is_uvicorn_error_logger(logger_name: str) -> bool:
    return (
        logger_name in _UVICORN_ERROR_LOGGERS
        or logger_name.startswith("uvicorn.error.")
        or logger_name.startswith("uvicorn.asgi.")
    )


def _format_uvicorn_error_message(
    record: logging.LogRecord,
    raw_message: str,
) -> tuple[str, dict[str, object]]:
    stripped = raw_message.strip()
    allowed = _UVICORN_SAFE_ERROR_MESSAGES.get(stripped)
    if allowed is not None:
        return allowed[0], dict(allowed[1])

    lifespan_summary = _SAFE_LIFESPAN_SUMMARY_RE.fullmatch(stripped)
    if lifespan_summary is not None:
        phase = lifespan_summary.group("phase")
        exc_type = lifespan_summary.group("exc_type")
        event_name = f"lifespan_{phase}_failed"
        extras: dict[str, object] = {"event": event_name, "phase": phase}
        if exc_type is not None and _is_safe_exc_type_name(exc_type):
            extras["error_type"] = exc_type
            extras["error_code"] = _derive_error_code_from_type_name(exc_type)
        else:
            extras["error_code"] = event_name
        return f"application {phase} failed", extras

    if _UVICORN_CHILD_START_FAIL_RE.fullmatch(stripped) is not None:
        return stripped, {"event": "child_start_failed", "error_code": "child_start_failed"}
    if _UVICORN_SHUTDOWN_TIMEOUT_RE.fullmatch(stripped) is not None:
        return stripped, {"event": "shutdown_timeout", "error_code": "shutdown_timeout"}

    has_traceback = "Traceback (" in raw_message
    if record.levelno < logging.ERROR and not has_traceback:
        return redact_text(raw_message), {}

    norm_path = (record.pathname or "").replace("\\", "/")
    if stripped.startswith("Error loading ASGI app"):
        message = "asgi app load failed"
        event_name = "asgi_app_load_failed"
    elif stripped.startswith("Error loading custom loop setup function"):
        message = "asgi loop setup failed"
        event_name = "asgi_loop_setup_failed"
    elif stripped.startswith("ASGI callable should return None"):
        message = "asgi callable invalid return"
        event_name = "asgi_invalid_return"
    elif "/uvicorn/lifespan/" in norm_path or norm_path.endswith("lifespan/on.py"):
        message = "application lifecycle failed"
        event_name = "lifespan_failed"
    else:
        message = "uvicorn error"
        event_name = "uvicorn_error"

    extras = {"event": event_name}
    if isinstance(record.msg, BaseException):
        summary = redact_exception(record.msg)
        extras["error_type"] = summary["error_type"]
        extras["error_code"] = summary["error_code"]
    elif has_traceback:
        exc_type = _extract_exc_type_from_text(raw_message)
        extras["error_type"] = exc_type
        extras["error_code"] = _derive_error_code_from_type_name(exc_type)
    else:
        extras["error_code"] = event_name
    return message, extras


def redact_log_record(
    record: logging.LogRecord,
    *,
    service_name: str,
    allowlist: AbstractSet[str] = ALLOWED_LOG_EXTRA_FIELDS,
    unknown: Literal["mask", "drop"] = "mask",
    allow_exception_codes: AbstractSet[str] = ALLOWED_EXCEPTION_MESSAGE_CODES,
    route_resolver: Callable[[str], str] | None = None,
) -> dict[str, object]:
    """Convert a `logging.LogRecord` into a redacted, allow-listed JSON-ready dict."""
    resolve_route = route_resolver or redact_route
    raw_message = record.getMessage()
    derived_extras: dict[str, object] = {}

    if record.name == "uvicorn.access" or record.name.startswith("uvicorn.access."):
        message, derived_extras = _format_uvicorn_access_message(raw_message, resolve_route)
    elif _is_uvicorn_error_logger(record.name):
        message, derived_extras = _format_uvicorn_error_message(record, raw_message)
    elif is_http_client_logger(record.name):
        message, derived_extras = redact_http_client_event(
            raw_message,
            logger_name=record.name,
            levelno=record.levelno,
            route_resolver=resolve_route,
        )
    else:
        message = redact_text(raw_message)

    payload: dict[str, object] = {
        "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
        "level": record.levelname,
        "logger": record.name,
        "service": service_name,
        "message": message,
    }

    raw_extras = {
        key: value
        for key, value in record.__dict__.items()
        if key not in _RESERVED_RECORD_ATTRS and not key.startswith("_")
    }
    if "route" in raw_extras and isinstance(raw_extras["route"], str):
        candidate_route = raw_extras["route"]
        if "{" in candidate_route and "}" in candidate_route:
            raw_extras["route"] = redact_route(candidate_route, route_template=candidate_route)
        else:
            raw_extras["route"] = resolve_route(candidate_route)

    cleaned_extras = redact_mapping(
        raw_extras,
        allowlist=allowlist,
        unknown=unknown,
        allow_exception_codes=allow_exception_codes,
    )
    derived_error_code = derived_extras.pop("error_code", None)
    for key, value in derived_extras.items():
        cleaned_extras.setdefault(key, value)
    payload.update(cleaned_extras)

    explicit_error_code = (
        payload["error_code"] if isinstance(payload.get("error_code"), str) else None
    )
    if record.exc_info and record.exc_info[0] is not None:
        exc_summary = redact_exception(
            record.exc_info,  # type: ignore[arg-type]
            error_code=explicit_error_code,
            allow_message_codes=allow_exception_codes,
        )
        payload["error_type"] = exc_summary["error_type"]
        payload["error_code"] = exc_summary["error_code"]
        if "error_detail" in exc_summary:
            payload["error_detail"] = exc_summary["error_detail"]
    elif record.exc_text:
        payload.setdefault("error_type", _extract_exc_type_from_text(record.exc_text))
        payload.setdefault("error_code", "unhandled_error")

    if isinstance(derived_error_code, str):
        payload.setdefault("error_code", derived_error_code)

    return payload


__all__ = [
    "ALLOWED_CANCEL_REASONS",
    "ALLOWED_DIAGNOSTIC_FIELDS",
    "ALLOWED_EXCEPTION_MESSAGE_CODES",
    "ALLOWED_LOG_EXTRA_FIELDS",
    "CORE_LOG_FIELDS",
    "HTTP_CLIENT_LOGGER_PREFIXES",
    "REDACTED",
    "SENSITIVE_DROP_KEYS",
    "UNMATCHED_ROUTE",
    "derive_error_code",
    "format_exception_summary",
    "format_lifespan_failure_message",
    "format_task_diagnostic",
    "is_http_client_logger",
    "redact_diagnostic_payload",
    "redact_event",
    "redact_exception",
    "redact_http_client_event",
    "redact_http_client_message",
    "redact_log_record",
    "redact_mapping",
    "redact_route",
    "redact_text",
    "redact_url",
    "sanitize_cancel_reason",
]
