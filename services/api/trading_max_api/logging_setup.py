"""Structured JSON logging for Trading Max services.

Logs are emitted as one JSON object per line so they can be filtered with
`jq` without a log aggregator. A rotating file handler bounds disk usage;
LaunchAgents redirect stdout/stderr to their own files, so the rotating
handler owns the durable, queryable copy while stderr carries warnings, errors,
and crash tracebacks by default.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
from datetime import UTC, datetime
from pathlib import Path

SERVICE_NAME = "trading-max-api"
WORKER_SERVICE_NAME = "trading-max-worker"
DEFAULT_STDERR_LEVEL = "WARNING"
NOISY_THIRD_PARTY_LOGGERS = (
    "yfinance",
    "pypdf",
    "urllib3",
    "curl_cffi",
    "httpx",
    "httpcore",
)

_RESERVED = {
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


class _ThirdPartyStderrFilter(logging.Filter):
    """Suppress noisy third-party provider logs below ERROR on stderr while keeping errors."""

    def __init__(self, prefixes: tuple[str, ...] = NOISY_THIRD_PARTY_LOGGERS) -> None:
        super().__init__()
        self._prefixes = prefixes

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR:
            return True
        if record.exc_info is not None or record.exc_text:
            return True
        name = record.name
        return not any(name == prefix or name.startswith(prefix + ".") for prefix in self._prefixes)


class JsonFormatter(logging.Formatter):
    """Render records as single-line JSON with structured extras preserved."""

    def __init__(self, service_name: str = SERVICE_NAME) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "service": self.service_name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_"):
                continue
            try:
                json.dumps(value)
            except (TypeError, ValueError):
                value = repr(value)
            payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def default_log_directory() -> Path:
    configured = os.environ.get("TRADING_MAX_LOG_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "Library" / "Logs" / "Trading Max"


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def configure_logging(
    *,
    level: str | None = None,
    stderr_level: str | None = None,
    log_directory: Path | None = None,
    max_bytes: int = 16 * 1024 * 1024,
    backup_count: int = 5,
    service_name: str = SERVICE_NAME,
    log_filename: str = "trading-max-api.jsonl",
) -> logging.Logger:
    """Install a size-bounded JSONL rotating file handler plus a WARNING+ stderr handler."""
    resolved_level = (level or os.environ.get("TRADING_MAX_LOG_LEVEL") or "INFO").upper()
    resolved_stderr_level = (
        stderr_level or os.environ.get("TRADING_MAX_STDERR_LOG_LEVEL") or DEFAULT_STDERR_LEVEL
    ).upper()
    root = logging.getLogger()
    root.setLevel(resolved_level)

    for handler in list(root.handlers):
        if getattr(handler, "_trading_max_managed", False):
            root.removeHandler(handler)
            handler.close()

    formatter = JsonFormatter(service_name=service_name)

    console = logging.StreamHandler()
    console.setLevel(resolved_stderr_level)
    console.setFormatter(formatter)
    if console.level >= logging.WARNING and not _truthy_env("TRADING_MAX_STDERR_PROVIDER_LOGS"):
        console.addFilter(_ThirdPartyStderrFilter())
    console._trading_max_managed = True  # type: ignore[attr-defined]
    root.addHandler(console)

    directory = log_directory or default_log_directory()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        rotating = logging.handlers.RotatingFileHandler(
            directory / log_filename,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        rotating.setLevel(resolved_level)
        rotating.setFormatter(formatter)
        rotating._trading_max_managed = True  # type: ignore[attr-defined]
        root.addHandler(rotating)
    except OSError:
        root.warning(
            "rotating log handler unavailable",
            extra={"directory": str(directory)},
        )

    # uvicorn installs its own handlers; route them through ours instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True

    return logging.getLogger(service_name)
