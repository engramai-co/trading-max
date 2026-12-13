"""Structured JSON logging for Trading Max services.

Logs are emitted as one JSON object per line so they can be filtered with
`jq` without a log aggregator. Every managed sink (both the rotating JSONL
file and stderr) shares the OBS-2 redaction and field allow-list from
`trading_max.infrastructure.redaction`. New JSONL files are created with mode
`0600` and rotated generations keep `0600`.
"""

from __future__ import annotations

import errno
import io
import itertools
import json
import logging
import logging.handlers
import os
import re
import stat
import sys
import threading
import warnings
from collections.abc import Callable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TextIO

from trading_max.infrastructure.redaction import (
    ALLOWED_CANCEL_REASONS,
    ALLOWED_DIAGNOSTIC_FIELDS,
    ALLOWED_EXCEPTION_MESSAGE_CODES,
    ALLOWED_LOG_EXTRA_FIELDS,
    CORE_LOG_FIELDS,
    HTTP_CLIENT_LOGGER_PREFIXES,
    REDACTED,
    SENSITIVE_DROP_KEYS,
    UNMATCHED_ROUTE,
    derive_error_code,
    format_exception_summary,
    format_lifespan_failure_message,
    format_task_diagnostic,
    redact_diagnostic_payload,
    redact_event,
    redact_exception,
    redact_http_client_event,
    redact_http_client_message,
    redact_log_record,
    redact_mapping,
    redact_route,
    redact_text,
    redact_url,
    sanitize_cancel_reason,
)

SERVICE_NAME = "trading-max-api"
WORKER_SERVICE_NAME = "trading-max-worker"
DEFAULT_STDERR_LEVEL = "WARNING"
LOG_FILE_MODE = 0o600
LOG_DIR_MODE = 0o700
HANDLER_ERROR_MARKER = (
    '{"level":"ERROR","logger":"trading_max.logging",'
    '"message":"log handler error","error_code":"log_handler_error"}\n'
)
_SAFE_CATEGORY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_FORMATTER_COUNTER = itertools.count(1)
NOISY_THIRD_PARTY_LOGGERS = (
    "yfinance",
    "pypdf",
    "urllib3",
    "curl_cffi",
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore2",
)

_REGISTERED_ROUTES: tuple[tuple[re.Pattern[str], str], ...] = ()


def iter_effective_routes(routes: Sequence[object]) -> Iterator[tuple[re.Pattern[str], str]]:
    """Yield `(path_regex, template)` pairs across flat routes and FastAPI `_IncludedRouter` trees."""
    for route in routes:
        if (
            isinstance(route, tuple)
            and len(route) == 2
            and isinstance(route[0], re.Pattern)
            and isinstance(route[1], str)
        ):
            yield route
            continue
        effective_contexts = getattr(route, "effective_route_contexts", None)
        if callable(effective_contexts):
            yield from iter_effective_routes(tuple(effective_contexts()))
            low_priority = getattr(route, "effective_low_priority_routes", None)
            if callable(low_priority):
                yield from iter_effective_routes(tuple(low_priority()))
            continue
        raw_path = getattr(route, "path", None)
        raw_regex = getattr(route, "path_regex", None)
        if isinstance(raw_path, str) and isinstance(raw_regex, re.Pattern):
            yield (raw_regex, raw_path)
            continue
        nested_routes = getattr(route, "routes", None)
        if isinstance(nested_routes, Sequence):
            yield from iter_effective_routes(nested_routes)


def _dynamic_route_sort_key(item: tuple[int, re.Pattern[str], str]) -> tuple[int, int, int]:
    index, _pattern, template = item
    segments = [segment for segment in template.split("/") if segment]
    literal_count = sum(1 for segment in segments if "{" not in segment)
    return (-literal_count, -len(segments), index)


def register_route_templates(routes: Sequence[object]) -> None:
    """Register FastAPI/Starlette routes or `(regex, template)` pairs for access-log redaction."""
    global _REGISTERED_ROUTES
    static_entries: list[tuple[re.Pattern[str], str]] = []
    dynamic_entries: list[tuple[int, re.Pattern[str], str]] = []
    seen: set[str] = set()
    for index, (pattern, template) in enumerate(iter_effective_routes(routes)):
        if template in seen:
            continue
        seen.add(template)
        if "{" in template:
            dynamic_entries.append((index, pattern, template))
        else:
            static_entries.append((pattern, template))
    ordered_dynamic = [
        (pattern, template)
        for _idx, pattern, template in sorted(dynamic_entries, key=_dynamic_route_sort_key)
    ]
    _REGISTERED_ROUTES = tuple(static_entries + ordered_dynamic)


def resolve_route_template(target: str) -> str:
    """Resolve a raw HTTP target path or URL to a registered route template."""
    return redact_route(target, routes=_REGISTERED_ROUTES)


def _enforce_regular_file_mode(path: str, mode: int = LOG_FILE_MODE) -> None:
    """Tighten a regular file's mode via an O_NOFOLLOW descriptor on macOS and Linux."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) != mode:
            os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _unwrap_raw_stream(stream: TextIO | None = None) -> TextIO | None:
    """Return the underlying raw stream even when `sys.stderr` is guarded."""
    current: object = sys.stderr if stream is None else stream
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        inner = getattr(current, "_raw_stream", None)
        if inner is None:
            return current  # type: ignore[return-value]
        current = inner
    return current  # type: ignore[return-value]


def _emit_constant_handler_error(stream: TextIO | None = None) -> None:
    """Write a constant JSON error marker without ever reading raw `LogRecord` fields."""
    if not logging.raiseExceptions:
        return
    target = _unwrap_raw_stream(stream)
    if target is None:
        return
    with suppress(Exception):
        target.write(HANDLER_ERROR_MARKER)
        target.flush()


class SafeStreamHandler(logging.StreamHandler):
    """StreamHandler whose failure exit emits only a constant marker (never raw args)."""

    def handleError(self, record: logging.LogRecord) -> None:
        del record
        fallback = _unwrap_raw_stream(None)
        target = fallback if fallback is not None and fallback is not self.stream else self.stream
        _emit_constant_handler_error(target)


class PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Size-bounded rotating log file handler enforcing owner-only `0600` permissions."""

    def _open(self) -> io.TextIOWrapper:
        flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        flags |= os.O_TRUNC if "w" in self.mode else os.O_APPEND
        fd = os.open(self.baseFilename, flags, LOG_FILE_MODE)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(errno.EINVAL, "refusing to log to non-regular file")
            if stat.S_IMODE(st.st_mode) != LOG_FILE_MODE:
                os.fchmod(fd, LOG_FILE_MODE)
            return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise

    def rotate(self, source: str, dest: str) -> None:
        super().rotate(source, dest)
        with suppress(OSError):
            _enforce_regular_file_mode(dest, LOG_FILE_MODE)

    def handleError(self, record: logging.LogRecord) -> None:
        del record
        _emit_constant_handler_error(None)


def _stream_fileno(stream: object) -> int | None:
    if stream is None:
        return None
    fileno = getattr(stream, "fileno", None)
    if not callable(fileno):
        return None
    try:
        fd = fileno()
    except (io.UnsupportedOperation, OSError, ValueError):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _fd_is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
        return True
    except OSError:
        return False


class _ThirdPartyStreamGuard(io.TextIOBase):
    """Suppress arbitrary direct `stdout`/`stderr` writes from third-party libraries.

    Managed JSON loggers retain a reference to `_raw_stream` (backed by a private
    `FD_CLOEXEC` duplicate of the launchd stderr descriptor when OS stdio is active)
    so structured output writes directly to the launchd-owned regular file without any
    intervening shell pipe, while unmanaged writes to fd 1 and fd 2 go to `os.devnull`.
    """

    def __init__(
        self,
        raw_stream: TextIO | None,
        *,
        stream_name: str,
        encoding: str | None = None,
        errors: str | None = None,
    ) -> None:
        super().__init__()
        self._raw_stream = raw_stream
        self._stream_name = stream_name
        self._encoding = encoding or getattr(raw_stream, "encoding", None) or "utf-8"
        self._errors = errors or getattr(raw_stream, "errors", None) or "replace"
        self._lock = threading.Lock()
        self._suppressed_count = 0
        self._reported = False
        self._in_guard = threading.local()

    @property
    def encoding(self) -> str:
        return self._encoding

    @property
    def errors(self) -> str:
        return self._errors

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def flush(self) -> None:
        return None

    def write(self, s: str) -> int:
        if not isinstance(s, str):
            raise TypeError(f"write() argument must be str, not {type(s).__name__}")
        if not s:
            return 0
        should_report = False
        with self._lock:
            self._suppressed_count += 1
            if not self._reported:
                self._reported = True
                should_report = True
        if should_report and not getattr(self._in_guard, "active", False):
            self._in_guard.active = True
            try:
                with suppress(Exception):
                    logging.getLogger("trading_max.stdio").debug(
                        "suppressed direct stream output",
                        extra={
                            "component": self._stream_name,
                            "event": "direct_stream_suppressed",
                            "count": 1,
                        },
                    )
            finally:
                self._in_guard.active = False
        return len(s)

    def writelines(self, lines: Sequence[str] | Iterator[str]) -> None:  # type: ignore[override]
        for line in lines:
            self.write(line)


def emit_fatal_service_error(
    exc: BaseException,
    *,
    service_name: str,
    raw_stderr: TextIO | None = None,
    logger_name: str = "trading_max.service",
    message: str = "service failed",
) -> None:
    """Emit a single redacted JSON fatal-error line without traceback or exception text."""
    summary = redact_exception(exc)
    root = logging.getLogger()
    managed_handlers = [
        handler for handler in root.handlers if getattr(handler, "_trading_max_managed", False)
    ]
    has_managed_stderr = any(
        isinstance(handler, SafeStreamHandler) and handler.level <= logging.CRITICAL
        for handler in managed_handlers
    )
    if managed_handlers:
        with suppress(Exception):
            logging.getLogger(logger_name).critical(
                message,
                extra={
                    "error_code": summary["error_code"],
                    "error_type": summary["error_type"],
                },
            )
            for handler in managed_handlers:
                with suppress(Exception):
                    handler.flush()
    if not has_managed_stderr:
        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": "CRITICAL",
            "logger": logger_name,
            "service": service_name,
            "message": message,
            "error_code": summary["error_code"],
            "error_type": summary["error_type"],
        }
        target = _unwrap_raw_stream(raw_stderr)
        if target is not None:
            try:
                target.write(json.dumps(payload, ensure_ascii=False) + "\n")
                target.flush()
            except Exception:
                _emit_constant_handler_error(target)


@contextmanager
def managed_process_output(
    *,
    service_name: str,
    restore_on_exit: bool = True,
) -> Iterator[TextIO | None]:
    """Guard Python stdio, OS fd 1/2, warnings, and uncaught exception hooks for services.

    When OS file descriptors 1 and 2 are open, both are redirected to `os.devnull` so
    direct `os.write(1|2, ...)`, native extension writes, and child processes that
    inherit stdio cannot write unmanaged bytes into launchd log files. The original
    stderr descriptor is duplicated with `FD_CLOEXEC` (`inheritable=False`) and yielded
    strictly for managed JSON handlers, leaving child processes without access to it
    while preserving launchd's direct regular-file descriptor for HOST-1 rotation.

    Dedicated process entrypoints pass `restore_on_exit=False` so unmanaged fd 1/2 and
    stream guards stay attached to `os.devnull` until process exit, preventing late C
    stdio buffer flushes and `atexit` callbacks from writing back into launchd logs.
    In-process callers keep the default `restore_on_exit=True` restorable context mode.
    """
    prev_stdout = sys.stdout
    prev_stderr = sys.stderr
    raw_stdout = _unwrap_raw_stream(prev_stdout)
    raw_stderr = _unwrap_raw_stream(prev_stderr)
    already_guarded = isinstance(prev_stdout, _ThirdPartyStreamGuard) or isinstance(
        prev_stderr, _ThirdPartyStreamGuard
    )
    prev_excepthook = sys.excepthook
    prev_threading_excepthook = threading.excepthook
    prev_showwarning = warnings.showwarning

    saved_stdout_fd: int | None = None
    saved_stderr_fd: int | None = None
    owned_stderr_stream: TextIO | None = None
    managed_stderr: TextIO | None = raw_stderr
    stdout_encoding = getattr(raw_stdout, "encoding", None) or "utf-8"
    stdout_errors = getattr(raw_stdout, "errors", None) or "replace"

    if not already_guarded:
        for stream in (prev_stdout, prev_stderr, raw_stdout, raw_stderr):
            if stream is not None:
                with suppress(Exception):
                    stream.flush()
        devnull_fd: int | None = None
        try:
            if _fd_is_open(1):
                saved_stdout_fd = os.dup(1)
                os.set_inheritable(saved_stdout_fd, False)
            if _fd_is_open(2):
                saved_stderr_fd = os.dup(2)
                os.set_inheritable(saved_stderr_fd, False)
                if _stream_fileno(raw_stderr) == 2:
                    managed_fd = os.dup(saved_stderr_fd)
                    try:
                        os.set_inheritable(managed_fd, False)
                        encoding = getattr(raw_stderr, "encoding", None) or "utf-8"
                        errors = getattr(raw_stderr, "errors", None) or "replace"
                        owned_stderr_stream = os.fdopen(
                            managed_fd,
                            "w",
                            encoding=encoding,
                            errors=errors,
                            buffering=1,
                        )
                    except BaseException:
                        with suppress(OSError):
                            os.close(managed_fd)
                        raise
                    managed_stderr = owned_stderr_stream
            if saved_stdout_fd is not None or saved_stderr_fd is not None:
                devnull_fd = os.open(os.devnull, os.O_RDWR)
                if saved_stdout_fd is not None:
                    os.dup2(devnull_fd, 1)
                if saved_stderr_fd is not None:
                    os.dup2(devnull_fd, 2)
        except BaseException:
            if saved_stdout_fd is not None:
                with suppress(OSError):
                    os.dup2(saved_stdout_fd, 1)
                with suppress(OSError):
                    os.close(saved_stdout_fd)
            if saved_stderr_fd is not None:
                with suppress(OSError):
                    os.dup2(saved_stderr_fd, 2)
                with suppress(OSError):
                    os.close(saved_stderr_fd)
            if owned_stderr_stream is not None:
                with suppress(Exception):
                    owned_stderr_stream.close()
            raise
        finally:
            if devnull_fd is not None and devnull_fd not in (1, 2):
                with suppress(OSError):
                    os.close(devnull_fd)
        if not restore_on_exit:
            if saved_stdout_fd is not None:
                with suppress(OSError):
                    os.close(saved_stdout_fd)
                saved_stdout_fd = None
            if saved_stderr_fd is not None:
                with suppress(OSError):
                    os.close(saved_stderr_fd)
                saved_stderr_fd = None

    def safe_showwarning(
        message: Warning | str,
        category: type[Warning],
        filename: str,
        lineno: int,
        file: TextIO | None = None,
        line: str | None = None,
    ) -> None:
        del message, filename, lineno, file, line
        category_name = getattr(category, "__name__", "Warning")
        if not isinstance(category_name, str) or not _SAFE_CATEGORY_RE.fullmatch(category_name):
            category_name = "Warning"
        code = derive_error_code(
            None,
            category
            if isinstance(category, type) and issubclass(category, BaseException)
            else None,
        )
        root = logging.getLogger()
        if any(getattr(h, "_trading_max_managed", False) for h in root.handlers):
            with suppress(Exception):
                logging.getLogger("py.warnings").warning(
                    "runtime warning",
                    extra={
                        "error_code": code,
                        "error_type": category_name,
                        "component": "warnings",
                        "event": "warning_captured",
                    },
                )

    def safe_excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_traceback: object,
    ) -> None:
        del exc_traceback
        if issubclass(exc_type, KeyboardInterrupt):
            return
        emit_fatal_service_error(
            exc_value,
            service_name=service_name,
            raw_stderr=managed_stderr,
            message="unhandled exception",
        )

    def safe_threading_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not None and issubclass(args.exc_type, SystemExit):
            return
        exc = args.exc_value if args.exc_value is not None else RuntimeError("thread exception")
        emit_fatal_service_error(
            exc,
            service_name=service_name,
            raw_stderr=managed_stderr,
            message="unhandled thread exception",
        )

    sys.stdout = _ThirdPartyStreamGuard(
        None,
        stream_name="stdout",
        encoding=stdout_encoding,
        errors=stdout_errors,
    )
    sys.stderr = _ThirdPartyStreamGuard(managed_stderr, stream_name="stderr")
    sys.excepthook = safe_excepthook
    threading.excepthook = safe_threading_excepthook
    warnings.showwarning = safe_showwarning
    try:
        yield managed_stderr
    finally:
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "_trading_max_managed", False):
                with suppress(Exception):
                    handler.flush()
        if owned_stderr_stream is not None:
            with suppress(Exception):
                owned_stderr_stream.flush()
        if restore_on_exit:
            if not already_guarded:
                for underlying in (raw_stdout, raw_stderr, sys.__stdout__, sys.__stderr__):
                    if underlying is not None and underlying is not owned_stderr_stream:
                        with suppress(Exception):
                            if _stream_fileno(underlying) in {1, 2}:
                                underlying.flush()
            if saved_stdout_fd is not None:
                with suppress(OSError):
                    os.dup2(saved_stdout_fd, 1)
                with suppress(OSError):
                    os.close(saved_stdout_fd)
            if saved_stderr_fd is not None:
                with suppress(OSError):
                    os.dup2(saved_stderr_fd, 2)
                with suppress(OSError):
                    os.close(saved_stderr_fd)
            if owned_stderr_stream is not None:
                if raw_stderr is not None:
                    for handler in list(root.handlers):
                        if (
                            isinstance(handler, SafeStreamHandler)
                            and handler.stream is owned_stderr_stream
                        ):
                            with suppress(Exception):
                                handler.setStream(raw_stderr)
                with suppress(Exception):
                    owned_stderr_stream.close()
            sys.stdout = prev_stdout
            sys.stderr = prev_stderr
            sys.excepthook = prev_excepthook
            threading.excepthook = prev_threading_excepthook
            warnings.showwarning = prev_showwarning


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
    """Render records as single-line JSON with OBS-2 redaction and field allow-listing."""

    def __init__(
        self,
        service_name: str = SERVICE_NAME,
        *,
        allowlist: AbstractSet[str] = ALLOWED_LOG_EXTRA_FIELDS,
        unknown: Literal["mask", "drop"] = "mask",
        allow_exception_codes: AbstractSet[str] = ALLOWED_EXCEPTION_MESSAGE_CODES,
        route_resolver: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__()
        self.service_name = service_name
        self.allowlist = allowlist
        self.unknown = unknown
        self.allow_exception_codes = allow_exception_codes
        self.route_resolver = route_resolver
        self._cache_token = next(_FORMATTER_COUNTER)

    def format(self, record: logging.LogRecord) -> str:
        cached = getattr(record, "_tm_json_cache", None)
        if (
            cached is not None
            and cached[0] == self._cache_token
            and cached[1] is record.msg
            and cached[2] is record.args
            and cached[3] == record.levelname
            and cached[4] is record.exc_info
            and cached[5] == record.exc_text
        ):
            return cached[6]
        payload = redact_log_record(
            record,
            service_name=self.service_name,
            allowlist=self.allowlist,
            unknown=self.unknown,
            allow_exception_codes=self.allow_exception_codes,
            route_resolver=self.route_resolver or resolve_route_template,
        )
        rendered = json.dumps(payload, ensure_ascii=False)
        record._tm_json_cache = (  # type: ignore[attr-defined]
            self._cache_token,
            record.msg,
            record.args,
            record.levelname,
            record.exc_info,
            record.exc_text,
            rendered,
        )
        return rendered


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
    stderr_stream: TextIO | None = None,
) -> logging.Logger:
    """Install a `0600` rotating JSONL handler plus a redacted WARNING+ stderr handler."""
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

    console = SafeStreamHandler(_unwrap_raw_stream(stderr_stream))
    console.setLevel(resolved_stderr_level)
    console.setFormatter(formatter)
    if console.level >= logging.WARNING and not _truthy_env("TRADING_MAX_STDERR_PROVIDER_LOGS"):
        console.addFilter(_ThirdPartyStderrFilter())
    console._trading_max_managed = True  # type: ignore[attr-defined]
    root.addHandler(console)

    directory = log_directory or default_log_directory()
    try:
        directory.mkdir(mode=LOG_DIR_MODE, parents=True, exist_ok=True)
        rotating = PrivateRotatingFileHandler(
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

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        logger = logging.getLogger(name)
        if name == "uvicorn.access" and not logger.propagate and not logger.handlers:
            continue
        logger.handlers.clear()
        logger.propagate = True

    return logging.getLogger(service_name)


__all__ = [
    "ALLOWED_CANCEL_REASONS",
    "ALLOWED_DIAGNOSTIC_FIELDS",
    "ALLOWED_EXCEPTION_MESSAGE_CODES",
    "ALLOWED_LOG_EXTRA_FIELDS",
    "CORE_LOG_FIELDS",
    "DEFAULT_STDERR_LEVEL",
    "HANDLER_ERROR_MARKER",
    "HTTP_CLIENT_LOGGER_PREFIXES",
    "LOG_DIR_MODE",
    "LOG_FILE_MODE",
    "NOISY_THIRD_PARTY_LOGGERS",
    "REDACTED",
    "SENSITIVE_DROP_KEYS",
    "SERVICE_NAME",
    "UNMATCHED_ROUTE",
    "WORKER_SERVICE_NAME",
    "JsonFormatter",
    "PrivateRotatingFileHandler",
    "SafeStreamHandler",
    "configure_logging",
    "default_log_directory",
    "derive_error_code",
    "emit_fatal_service_error",
    "format_exception_summary",
    "format_lifespan_failure_message",
    "format_task_diagnostic",
    "iter_effective_routes",
    "managed_process_output",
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
    "register_route_templates",
    "resolve_route_template",
    "sanitize_cancel_reason",
]
