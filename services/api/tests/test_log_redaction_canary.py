"""OBS-2 CI leak-canary suite covering all seven sensitive classes across every sink.

All canary values are deliberately low-entropy synthetic literals so repository
secret scanners remain green.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import plistlib
import re
import stat
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from trading_max.application import BrokerSyncStage, StageContext, StageRegistry, StageResult
from trading_max.application.errors import StageExecutionError
from trading_max.infrastructure import (
    ALLOWED_CANCEL_REASONS,
    ALLOWED_DIAGNOSTIC_FIELDS,
    ALLOWED_LOG_EXTRA_FIELDS,
    CORE_LOG_FIELDS,
    REDACTED,
    UNMATCHED_ROUTE,
    SqliteDatabase,
    SqliteJobQueue,
    format_task_diagnostic,
    redact_diagnostic_payload,
    redact_event,
    redact_exception,
    redact_mapping,
    redact_route,
    redact_text,
    redact_url,
    sanitize_cancel_reason,
)
from trading_max.infrastructure.job_queue import failure_kind
from trading_max.ingestion.brokers.trading212 import (
    BrokerAccountSummary,
    BrokerPosition,
    BrokerSnapshot,
    Trading212Client,
    Trading212Credentials,
    Trading212Error,
    Trading212HTTPError,
    Trading212RateLimitError,
    Trading212ReconciliationError,
    validate_broker_snapshot,
)
from trading_max.worker import DurableWorker

from services.api.trading_max_api.alert_monitor import AlertMonitor, LiveAlertStore
from services.api.trading_max_api.app import create_app
from services.api.trading_max_api.artifacts import ArtifactStore
from services.api.trading_max_api.config import Settings
from services.api.trading_max_api.logging_setup import (
    HANDLER_ERROR_MARKER,
    SERVICE_NAME,
    WORKER_SERVICE_NAME,
    JsonFormatter,
    configure_logging,
    register_route_templates,
    resolve_route_template,
)
from services.api.trading_max_api.research import ResearchLedger
from services.api.trading_max_api.typed_jobs import TypedJobManager
from services.api.trading_max_api.watchlist import WatchlistStore

ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = ROOT / "backend" / "migrations"

CANARIES: dict[str, str] = {
    "message_secret": "synthetic-secret",
    "presigned_signature": "X-Amz-Signature=syntheticsignature",
    "presigned_credential": "X-Amz-Credential=syntheticcredential",
    "presigned_sig_value": "syntheticsignature",
    "symbols_query": "symbols=SYNT%2CFAKE",
    "symbols_plain": "symbols=SYNT",
    "ticker_inline": "ticker=SYNT",
    "account_id": "ACC-SYNTHETIC-0001",
    "account_suffix": "SYNTH-ACC",
    "iban": "GB00SYNTH000000000001",
    "authorization_extra": "Bearer synthetic-secret-token",
    "authorization_value": "synthetic-secret-token",
    "basic_auth": "Basic syntheticbasicvalue",
    "exception_text": "synthetic-traceback-secret",
    "amount_gbp": "GBP 123456.78",
    "amount_usd": "USD 9876.54",
    "amount_symbol": "£54,321.00",
    "raw_amount_digits": "123456.78",
}


def _flush_managed_handlers() -> None:
    for handler in logging.getLogger().handlers:
        handler.flush()


def _read_all_logs(directory: Path, prefix: str) -> str:
    return "".join(
        path.read_text(encoding="utf-8") for path in sorted(directory.glob(f"{prefix}*"))
    )


def _assert_zero_canaries(text: str, *, sink_label: str) -> None:
    leaked = {name: value for name, value in CANARIES.items() if value in text}
    assert not leaked, f"canary leaked into {sink_label}: {leaked}"


def _emit_all_canaries_to_logger(logger: logging.Logger, *, include_error: bool = True) -> None:
    logger.info("login failed for key %s", CANARIES["message_secret"])
    logger.info("secret %s rejected", CANARIES["message_secret"])
    logger.info(
        "upstream call https://user:%s@export.example.invalid/exports/%s/report.csv?%s&%s&%s#frag",
        CANARIES["message_secret"],
        CANARIES["account_id"],
        CANARIES["presigned_signature"],
        CANARIES["presigned_credential"],
        CANARIES["symbols_query"],
    )
    logger.info(
        "portfolio snapshot %s %s %s %s %s %s %s",
        CANARIES["account_id"],
        CANARIES["account_suffix"],
        CANARIES["iban"],
        CANARIES["amount_gbp"],
        CANARIES["amount_usd"],
        CANARIES["amount_symbol"],
        CANARIES["ticker_inline"],
    )
    logger.info(
        "request completed",
        extra={
            "Authorization": CANARIES["authorization_extra"],
            "authorization": CANARIES["basic_auth"],
            "headers": {"Authorization": CANARIES["authorization_extra"]},
            "account": CANARIES["account_id"],
            "account_id": CANARIES["account_suffix"],
            "value": CANARIES["amount_gbp"],
            "api_key": CANARIES["message_secret"],
            "ticker": "SYNT",
            "request_id": CANARIES["authorization_extra"],
            "sqlite_reason": f"failed {CANARIES['amount_gbp']} {CANARIES['presigned_signature']}",
            "obj": object(),
        },
    )
    if include_error:
        logger.warning(
            "warning with key=%s %s %s %s",
            CANARIES["message_secret"],
            CANARIES["presigned_signature"],
            CANARIES["account_id"],
            CANARIES["amount_gbp"],
            extra={
                "Authorization": CANARIES["authorization_extra"],
                "headers": {"Authorization": CANARIES["authorization_extra"]},
            },
        )
        try:
            raise RuntimeError(
                f"{CANARIES['exception_text']} {CANARIES['presigned_signature']} "
                f"{CANARIES['authorization_extra']} {CANARIES['amount_gbp']}"
            )
        except RuntimeError:
            logger.exception("stage failed", stack_info=True)


def test_leak_canary_across_api_uvicorn_http_clients_and_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every canary class must be absent from API JSONL (including rotated files) and stderr."""
    monkeypatch.setenv("TRADING_MAX_STDERR_LOG_LEVEL", "INFO")
    monkeypatch.setenv("TRADING_MAX_STDERR_PROVIDER_LOGS", "true")
    register_route_templates(
        [
            (re.compile(r"^/v1/research/(?P<ticker>[^/]+)$"), "/v1/research/{ticker}"),
            (re.compile(r"^/v1/dashboard/etfs/(?P<isin>[^/]+)$"), "/v1/dashboard/etfs/{isin}"),
        ]
    )

    api_logger = configure_logging(
        level="INFO",
        stderr_level="INFO",
        log_directory=tmp_path,
        max_bytes=2048,
        backup_count=5,
        service_name=SERVICE_NAME,
        log_filename="trading-max-api.jsonl",
    )

    # 1. App logger
    _emit_all_canaries_to_logger(api_logger)

    # 2. uvicorn.access (pre-formatted string and tuple args matching uvicorn runtime)
    access_logger = logging.getLogger("uvicorn.access")
    prev_access_level = access_logger.level
    monkeypatch.setattr(access_logger, "disabled", False)
    access_logger.setLevel(logging.INFO)
    try:
        access_logger.info(
            '127.0.0.1:50000 - "GET /v1/quotes?%s&%s HTTP/1.1" 200',
            CANARIES["symbols_plain"],
            CANARIES["presigned_signature"],
        )
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:50001",
            "GET",
            f"/v1/research/SYNT?{CANARIES['symbols_query']}",
            "1.1",
            200,
        )
        access_logger.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:50002",
            "GET",
            f"/v1/private/{CANARIES['account_id']}?{CANARIES['presigned_signature']}",
            "1.1",
            404,
        )
    finally:
        access_logger.setLevel(prev_access_level)

    # 3. HTTP client loggers (direct logs + real httpx.Client with MockTransport)
    logging.getLogger("httpx").info(
        'HTTP Request: GET https://export.example.invalid/report.csv?%s&%s&%s "HTTP/1.1 200 OK"',
        CANARIES["presigned_signature"],
        CANARIES["presigned_credential"],
        CANARIES["symbols_query"],
    )
    logging.getLogger("httpx").error(
        "Authorization: %s cookie=session-synthetic-secret",
        CANARIES["authorization_extra"],
    )
    logging.getLogger("httpcore.http11").info(
        "send_request_headers.started request=<Request [b'GET']> "
        "headers=[(b'host', b'export.example.invalid'), (b'authorization', b'%s')]",
        CANARIES["authorization_extra"],
    )
    logging.getLogger("urllib3.connectionpool").warning(
        'https://export.example.invalid:443 "GET /export.csv?%s&%s HTTP/1.1" 200 128',
        CANARIES["presigned_signature"],
        CANARIES["symbols_plain"],
    )
    logging.getLogger("curl_cffi").warning(
        "fetch https://query.example.invalid/chart?%s Authorization=%s",
        CANARIES["symbols_query"],
        CANARIES["basic_auth"],
    )
    logging.getLogger("yfinance").warning(
        "quote failed %s %s %s",
        CANARIES["ticker_inline"],
        CANARIES["amount_gbp"],
        CANARIES["presigned_signature"],
    )

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, text="ok"))
    with httpx.Client(transport=transport) as client:
        response = client.get(
            f"https://export.example.invalid/live.csv?{CANARIES['presigned_signature']}&{CANARIES['symbols_query']}",
            headers={"Authorization": CANARIES["authorization_extra"]},
        )
        assert response.status_code == 200

    _flush_managed_handlers()

    file_text = _read_all_logs(tmp_path, "trading-max-api.jsonl")
    stderr_text = capsys.readouterr().err

    _assert_zero_canaries(file_text, sink_label="api_rotating_jsonl")
    _assert_zero_canaries(stderr_text, sink_label="api_stderr")
    assert "Authorization" not in file_text
    assert "Authorization" not in stderr_text
    assert "Traceback (most recent call last)" not in file_text
    assert "Traceback (most recent call last)" not in stderr_text
    assert "/v1/research/{ticker}" in file_text
    assert "/v1/research/SYNT" not in file_text
    assert UNMATCHED_ROUTE in file_text
    assert "live.csv" not in file_text
    assert "?" not in file_text
    httpx_records = [
        json.loads(line)
        for line in file_text.splitlines()
        if line.strip() and json.loads(line).get("logger") == "httpx"
    ]
    assert any(
        rec.get("message") == "http client request"
        and rec.get("provider") == "external"
        and rec.get("method") == "GET"
        and rec.get("route") == UNMATCHED_ROUTE
        and rec.get("status") == 200
        for rec in httpx_records
    )

    # Every line emitted to JSONL and stderr is valid single-line JSON.
    for sink_text in (file_text, stderr_text):
        for line in sink_text.splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            assert CORE_LOG_FIELDS.issubset(record.keys())
            assert "exception" not in record


def test_leak_canary_across_worker_logger_and_rotated_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Worker rotating JSONL and stderr drop/mask all seven canary classes across rollovers."""
    monkeypatch.delenv("TRADING_MAX_STDERR_LOG_LEVEL", raising=False)
    monkeypatch.delenv("TRADING_MAX_STDERR_PROVIDER_LOGS", raising=False)
    prev_umask = os.umask(0o022)
    try:
        configure_logging(
            level="INFO",
            log_directory=tmp_path,
            max_bytes=1024,
            backup_count=3,
            service_name=WORKER_SERVICE_NAME,
            log_filename="trading-max-worker.jsonl",
        )
        worker_logger = logging.getLogger("trading_max.worker")
        for _ in range(4):
            _emit_all_canaries_to_logger(worker_logger)
        logging.getLogger("httpx").info(
            'HTTP Request: GET https://s3.example.invalid/t212.csv?%s&%s "HTTP/1.1 200 OK"',
            CANARIES["presigned_signature"],
            CANARIES["presigned_credential"],
        )
        _flush_managed_handlers()
    finally:
        os.umask(prev_umask)

    worker_files = sorted(tmp_path.glob("trading-max-worker.jsonl*"))
    assert len(worker_files) >= 2, "expected rotation to create at least .1"
    for path in worker_files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, f"{path.name} mode != 0600"

    file_text = _read_all_logs(tmp_path, "trading-max-worker.jsonl")
    stderr_text = capsys.readouterr().err
    _assert_zero_canaries(file_text, sink_label="worker_rotating_jsonl")
    _assert_zero_canaries(stderr_text, sink_label="worker_stderr")
    assert "Authorization" not in file_text
    assert "Authorization" not in stderr_text


def test_fastapi_request_logging_records_route_templates_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """HTTP request middleware logs route templates, never raw path params or query strings."""
    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MAX_STDERR_LOG_LEVEL", "ERROR")
    app: FastAPI = create_app(
        Settings(
            data_root=tmp_path / "state",
            api_token="synthetic-secret",
            embedded_worker=False,
        )
    )

    @app.get("/v1/canary/{ticker}/boom")
    def boom_route(ticker: str) -> dict[str, str]:
        raise RuntimeError(
            f"{CANARIES['exception_text']} for {ticker} {CANARIES['amount_gbp']} "
            f"{CANARIES['presigned_signature']}"
        )

    with TestClient(app, raise_server_exceptions=False) as client:
        client.get(
            f"/v1/research/SYNT/citation?{CANARIES['symbols_query']}&{CANARIES['presigned_signature']}",
            headers={"Authorization": CANARIES["authorization_extra"]},
        )
        client.get(
            f"/v1/unknown/{CANARIES['account_id']}?{CANARIES['symbols_plain']}",
            headers={"Authorization": CANARIES["authorization_extra"]},
        )
        client.get(
            f"/v1/canary/SYNT/boom?{CANARIES['symbols_query']}",
            headers={"Authorization": CANARIES["authorization_extra"]},
        )

    _flush_managed_handlers()
    file_text = _read_all_logs(tmp_path, "trading-max-api.jsonl")
    stderr_text = capsys.readouterr().err

    _assert_zero_canaries(file_text, sink_label="fastapi_jsonl")
    _assert_zero_canaries(stderr_text, sink_label="fastapi_stderr")
    assert "?" not in file_text

    records = [json.loads(line) for line in file_text.splitlines() if line.strip()]
    server_records = [rec for rec in records if rec.get("logger") == SERVICE_NAME]
    server_text = json.dumps(server_records)
    assert "/v1/research/SYNT/citation" not in server_text
    assert "/v1/canary/SYNT/boom" not in server_text

    request_routes = {
        rec.get("route")
        for rec in server_records
        if rec.get("message") in {"request completed", "request failed"}
    }
    assert "/v1/research/{ticker}/citation" in request_routes
    assert UNMATCHED_ROUTE in request_routes
    assert "/v1/canary/{ticker}/boom" in request_routes
    for rec in server_records:
        if rec.get("message") in {"request completed", "request failed"}:
            assert "path" not in rec


def test_task_diagnostics_redact_all_seven_canary_classes(
    tmp_path: Path, research_root: Path, typed_fixture, seed_watchlist
) -> None:
    """Queue failures, worker stage errors, alert monitor, and job logs scrub every canary."""
    db = SqliteDatabase(tmp_path / "queue.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    try:
        canary_blob = (
            f"login failed for key {CANARIES['message_secret']} "
            f"https://export.example.invalid/x.csv?{CANARIES['presigned_signature']}&{CANARIES['symbols_query']} "
            f"Authorization: {CANARIES['authorization_extra']} "
            f"{CANARIES['account_id']} {CANARIES['account_suffix']} {CANARIES['iban']} "
            f"{CANARIES['amount_gbp']} {CANARIES['amount_usd']} {CANARIES['amount_symbol']} "
            f"{CANARIES['ticker_inline']}"
        )

        # Direct queue fail / set_stage / outcomes
        direct_job = queue.enqueue("live", trigger="live", stages=[("broker.sync", "1")])
        claimed = queue.claim("worker-canary", lease_seconds=60)
        assert claimed is not None and claimed.record.job_id == direct_job.job_id
        queue.set_stage(
            direct_job.job_id,
            "worker-canary",
            "broker.sync",
            "failed",  # type: ignore[arg-type]
            error_code="broker.sync_failed",
            error_message=canary_blob,
        )
        failed = queue.fail(
            direct_job.job_id,
            "worker-canary",
            error_code="broker.sync_failed",
            error_message=canary_blob,
        )
        _assert_zero_canaries(failed.error_message or "", sink_label="job_error_message")
        _assert_zero_canaries(
            failed.stages[0].error_message or "", sink_label="stage_error_message"
        )
        outcomes = queue.outcomes(datetime.now(UTC) - timedelta(days=1))
        _assert_zero_canaries(json.dumps(outcomes, default=str), sink_label="job_outcomes")

        # Worker unhandled exception -> reduced to stable error code and type only
        class CrashingStage:
            name = "stage.crash"
            version = "1"
            dependencies: tuple[str, ...] = ()

            def run(self, context: StageContext) -> StageResult:
                raise RuntimeError(f"{CANARIES['exception_text']} {canary_blob}")

        class TypedFailStage:
            name = "stage.typed"
            version = "1"
            dependencies: tuple[str, ...] = ()

            def run(self, context: StageContext) -> StageResult:
                raise StageExecutionError(
                    "broker.sync_failed",
                    f"invest: request failed {CANARIES['exception_text']} {canary_blob}",
                )

        crash_job = queue.enqueue("live", trigger="live", stages=[("stage.crash", "1")])
        typed_job = queue.enqueue("live", trigger="live", stages=[("stage.typed", "1")])
        worker = DurableWorker(
            queue,
            StageRegistry([CrashingStage(), TypedFailStage()]),
            worker_id="worker-canary",
        )
        try:
            assert worker.run_once() is True
            assert worker.run_once() is True
        finally:
            worker.close()

        crash_rec = queue.get(crash_job.job_id)
        assert crash_rec.error_message == "stage.unhandled (RuntimeError)"
        _assert_zero_canaries(crash_rec.error_message or "", sink_label="worker_unhandled")

        typed_rec = queue.get(typed_job.job_id)
        assert typed_rec.error_message == "invest: broker.sync_failed (StageExecutionError)"
        _assert_zero_canaries(typed_rec.error_message or "", sink_label="worker_typed_stage")
    finally:
        db.close()

    # Alert monitor lastError -> reduced to error_code + error_type
    store = ArtifactStore(tmp_path / "runtime")
    typed_fixture(research_root, store)
    live = LiveAlertStore(tmp_path / "runtime")
    watchlist = WatchlistStore(tmp_path / "runtime")
    seed_watchlist(watchlist, "BE")
    ledger = ResearchLedger(store, watchlist, live)

    class FailingQuotes:
        def fetch(self, _tickers):
            raise RuntimeError(
                f"{CANARIES['exception_text']} {CANARIES['presigned_signature']} "
                f"{CANARIES['amount_gbp']}"
            )

    monitor = AlertMonitor(
        store,
        ledger,
        live,
        enabled=True,
        quote_provider=FailingQuotes(),
        now=lambda: datetime(2026, 8, 3, 15, tzinfo=UTC),
    )
    alert_state = monitor.run_once(force=True)
    assert alert_state["phase"] == "error"
    assert alert_state["lastError"] == "runtime_error (RuntimeError)"
    _assert_zero_canaries(json.dumps(alert_state), sink_label="alert_monitor_state")

    # Legacy job log reader redacts pre-typed files on read; remove temp fixture after check.
    jobs = TypedJobManager(store, watchlist)
    log_file = store.logs_root / "jobs" / "canary-job.log"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(
            f"GET https://export.example.invalid/a.csv?{CANARIES['presigned_signature']}&{CANARIES['symbols_query']}\n"
            f"Authorization: {CANARIES['authorization_extra']}\n"
            f"login failed for key {CANARIES['message_secret']}\n"
            f"{CANARIES['account_id']} {CANARIES['amount_gbp']}\n",
            encoding="utf-8",
        )
        jobs.queue.enqueue(
            "live",
            trigger="live",
            stages=[("broker.sync", "1")],
            job_id="canary-job",
            log_path=str(log_file),
        )
        rendered_log = jobs.log("canary-job")
        _assert_zero_canaries(rendered_log, sink_label="typed_job_log")
    finally:
        log_file.unlink(missing_ok=True)
        jobs.close()

    # Diagnostic payload & event reuse hooks drop unknown/sensitive keys by default
    diag = redact_diagnostic_payload(
        {
            "job_id": "j-1",
            "status": "failed",
            "error_code": "broker.sync_failed",
            "error_message": f"failed {CANARIES['amount_gbp']} {CANARIES['presigned_signature']}",
            "Authorization": CANARIES["authorization_extra"],
            "account_number": CANARIES["account_id"],
            "raw_payload": CANARIES["message_secret"],
        }
    )
    assert set(diag.keys()) <= ALLOWED_DIAGNOSTIC_FIELDS
    assert "Authorization" not in diag
    assert "account_number" not in diag
    assert "raw_payload" not in diag
    _assert_zero_canaries(json.dumps(diag), sink_label="diagnostic_hook")


def test_reusable_redaction_hooks_and_exception_allowlist() -> None:
    """Future sinks (MX-5 traces, OVH admin store, summary email) share one strict hook."""
    event = redact_event(
        {
            "trace_id": "tr-001",
            "span_id": "sp-001",
            "run_id": "run-001",
            "route": "/v1/research/{ticker}",
            "duration_ms": 42.5,
            "Authorization": CANARIES["authorization_extra"],
            "account": CANARIES["account_id"],
            "value": CANARIES["amount_gbp"],
            "prompt": CANARIES["message_secret"],
        }
    )
    assert set(event.keys()) == {"trace_id", "span_id", "run_id", "route", "duration_ms"}
    _assert_zero_canaries(json.dumps(event), sink_label="redact_event")

    exc = RuntimeError(f"safe prefix {CANARIES['presigned_signature']} {CANARIES['amount_gbp']}")
    default_summary = redact_exception(exc)
    assert default_summary == {"error_type": "RuntimeError", "error_code": "runtime_error"}

    opted_in = redact_exception(exc, allow_message_codes=frozenset({"runtime_error"}))
    assert opted_in["error_type"] == "RuntimeError"
    assert opted_in["error_code"] == "runtime_error"
    assert "safe prefix" in opted_in["error_detail"]
    _assert_zero_canaries(opted_in["error_detail"], sink_label="allowlisted_exc_detail")

    assert (
        redact_url(
            f"https://user:{CANARIES['message_secret']}@example.invalid/export.csv?"
            f"{CANARIES['presigned_signature']}#frag"
        )
        == "https://example.invalid/export.csv"
    )
    assert redact_route(f"/v1/unknown?{CANARIES['symbols_query']}") == UNMATCHED_ROUTE
    assert redact_route("/health?foo=bar") == "/health"
    assert "account A:" in redact_text("account A: timeout")

    # Formatter also handles pre-populated exc_text without leaking its body
    rec = logging.LogRecord("app", logging.ERROR, __file__, 1, "boom", (), None)
    rec.exc_text = f"Traceback (most recent call last):\nValueError: {CANARIES['exception_text']}"
    parsed = json.loads(JsonFormatter().format(rec))
    assert parsed["error_type"] == "ValueError"
    assert parsed["error_code"] == "unhandled_error"
    assert CANARIES["exception_text"] not in json.dumps(parsed)
    assert parsed.get("exception") is None

    # Unknown benign extra is masked to REDACTED string (preserves caller contract)
    rec_extra = logging.LogRecord("app", logging.INFO, __file__, 1, "ok", (), None)
    rec_extra.custom_field = CANARIES["account_id"]
    parsed_extra = json.loads(JsonFormatter().format(rec_extra))
    assert parsed_extra["custom_field"] == REDACTED


def test_log_permissions_launchers_plists_and_release_manager(tmp_path: Path) -> None:
    """LaunchAgent plists, shell launchers, and pre-creation enforce mode 0600."""
    for name in (
        "com.engram.trading-max-api.plist",
        "com.engram.trading-max-worker.plist",
        "com.engram.trading-max-web.plist",
    ):
        plist = plistlib.loads((ROOT / "deploy" / "macos" / name).read_bytes())
        assert plist.get("Umask") == 0o077, f"{name} must set Umask to 0o077 (63)"

    for rel in (
        "deploy/macos/run-api.sh",
        "deploy/macos/run-worker.sh",
        "deploy/macos/run-web.sh",
        "deploy/local/run-api.sh",
        "deploy/local/run-worker.sh",
        "deploy/local/run-web.sh",
        "deploy/local/start.sh",
    ):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "umask 077" in text, f"{rel} must set umask 077"

    spec = importlib.util.spec_from_file_location(
        "tm_release_manager_obs2", ROOT / "deploy" / "macos" / "release-manager.py"
    )
    assert spec is not None and spec.loader is not None
    manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager)

    log_dir = tmp_path / "logs"
    target = log_dir / "worker.error.log"
    prev_umask = os.umask(0o022)
    try:
        created = manager.ensure_private_log_file(target)
        assert created is True
        assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        # Calling again never overwrites or removes existing content.
        target.write_bytes(b"existing-line\n" * 20)
        assert manager.ensure_private_log_file(target) is False
        assert target.read_bytes() == b"existing-line\n" * 20
        # Rotation of a 0600 log keeps 0600 on both active replacement and .1.
        summary = manager.rotate_launchd_logs(log_paths=(target,), threshold_bytes=16, keep=3)
        assert summary["rotated"] == [str(target)]
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE((log_dir / "worker.error.log.1").stat().st_mode) == 0o600

        installer_spec = importlib.util.spec_from_file_location(
            "tm_local_installer_obs2", ROOT / "deploy" / "local" / "install-macos-service.py"
        )
        assert installer_spec is not None and installer_spec.loader is not None
        installer = importlib.util.module_from_spec(installer_spec)
        installer_spec.loader.exec_module(installer)
        local_plist = installer._plist(
            label="com.engram.trading-max.local.api",
            program=ROOT / "deploy" / "local" / "run-api.sh",
            state_root=tmp_path / "state",
            log_root=log_dir,
            environment={"PATH": "/usr/bin:/bin"},
            keep_alive=True,
        )
        assert local_plist["Umask"] == 0o077
        local_log = log_dir / "com.engram.trading-max.local.api.err.log"
        installer._ensure_private_log_file(local_log)
        assert stat.S_IMODE(local_log.stat().st_mode) == 0o600

        # Finding 6: existing 0644 product standard-stream log tightens via O_NOFOLLOW fd and rotates as 0600.
        upgrade_dir = tmp_path / "upgrade-logs"
        upgrade_dir.mkdir(mode=0o755)
        legacy_worker_err = upgrade_dir / "worker.error.log"
        legacy_bytes = b"existing-0644-line\n" * 20
        legacy_worker_err.write_bytes(legacy_bytes)
        legacy_worker_err.chmod(0o644)
        assert manager.ensure_private_log_file(legacy_worker_err) is False
        assert stat.S_IMODE(legacy_worker_err.stat().st_mode) == 0o600
        assert legacy_worker_err.read_bytes() == legacy_bytes
        upgrade_summary = manager.rotate_launchd_logs(
            log_paths=(legacy_worker_err,), threshold_bytes=16, keep=3
        )
        assert upgrade_summary["rotated"] == [str(legacy_worker_err)]
        assert stat.S_IMODE(legacy_worker_err.stat().st_mode) == 0o600
        assert stat.S_IMODE((upgrade_dir / "worker.error.log.1").stat().st_mode) == 0o600

        # Deployment.tighten_product_logs() tightens oversized 0644 product logs before rotation.
        deploy_dir = tmp_path / "deploy-upgrade-logs"
        deploy_dir.mkdir(mode=0o755)
        pre_err = deploy_dir / "worker.error.log"
        pre_err.write_bytes(b"oversized-0644-line\n" * 20)
        pre_err.chmod(0o644)
        dir_st = deploy_dir.stat()
        fake_deployment = object.__new__(manager.Deployment)
        fake_deployment.uid = os.geteuid()
        fake_deployment._rotation_plan = (
            (manager.PlannedLogTarget(path=pre_err, dir_dev=dir_st.st_dev, dir_ino=dir_st.st_ino),),
            16,
            3,
        )
        fake_deployment.tighten_product_logs()
        assert stat.S_IMODE(pre_err.stat().st_mode) == 0o600
        fake_deployment.rotate_logs()
        assert stat.S_IMODE(pre_err.stat().st_mode) == 0o600
        assert stat.S_IMODE((deploy_dir / "worker.error.log.1").stat().st_mode) == 0o600

        # Non-product existing file and symlink target remain untouched by ensure_private_log_file.
        other_log = upgrade_dir / "third-party.log"
        other_log.write_bytes(b"keep-mode\n")
        other_log.chmod(0o644)
        assert manager.ensure_private_log_file(other_log) is False
        assert stat.S_IMODE(other_log.stat().st_mode) == 0o644

        ext_target = tmp_path / "external.log"
        ext_target.write_bytes(b"external\n")
        ext_target.chmod(0o644)
        symlink_log = upgrade_dir / "api.error.log"
        symlink_log.symlink_to(ext_target)
        assert manager.ensure_private_log_file(symlink_log) is False
        assert stat.S_IMODE(ext_target.stat().st_mode) == 0o644

        # Local installer also tightens existing 0644 owned local product log.
        local_worker_err = upgrade_dir / "com.engram.trading-max.local.worker.err.log"
        local_worker_err.write_bytes(b"local-existing\n")
        local_worker_err.chmod(0o644)
        installer._ensure_private_log_file(local_worker_err)
        assert stat.S_IMODE(local_worker_err.stat().st_mode) == 0o600
        assert local_worker_err.read_bytes() == b"local-existing\n"
    finally:
        os.umask(prev_umask)


def test_handler_rollover_and_write_failures_emit_only_constant_marker_in_subprocess(
    tmp_path: Path,
) -> None:
    """Finding 1: rollover/write OSError never prints raw LogRecord args or presigned URLs to fd 2."""
    script = """
import logging, os
from pathlib import Path
from services.api.trading_max_api.logging_setup import (
    PrivateRotatingFileHandler,
    SafeStreamHandler,
    configure_logging,
)

log_dir = Path(os.environ["TM_TEST_LOG_DIR"])
sig = "X-Amz-Signature=syntheticsignature"
secret = "synthetic-traceback-secret"
configure_logging(
    level="INFO",
    stderr_level="ERROR",
    log_directory=log_dir,
    max_bytes=64,
    backup_count=2,
    log_filename="trading-max-worker.jsonl",
)
root = logging.getLogger()
rotating = next(h for h in root.handlers if isinstance(h, PrivateRotatingFileHandler))
stream_handler = next(h for h in root.handlers if isinstance(h, SafeStreamHandler))

# 1. Inject rollover OSError (disk full / rename failure)
def broken_rollover():
    raise OSError(28, f"No space left on device {secret}")

rotating.doRollover = broken_rollover
logging.getLogger("httpx").info(
    'HTTP Request: %s %s "HTTP/1.1 200 OK"',
    "GET",
    f"https://s3.example.invalid/export.csv?{sig}&symbols=FIRST,SECOND",
)

# 2. Inject write OSError on rotating file handler
class FailingStream:
    def write(self, _data):
        raise OSError(28, f"write failed {secret}")
    def flush(self):
        pass
    def tell(self):
        return 0
    def seek(self, _offset, _whence=0):
        return 0
    def close(self):
        pass

old_stream = rotating.stream
rotating.stream = FailingStream()
logging.getLogger("httpx").info(
    'HTTP Request: %s %s "HTTP/1.1 200 OK"',
    "GET",
    f"https://s3.example.invalid/second.csv?{sig}",
)
rotating.stream = old_stream

# 3. Inject write OSError on SafeStreamHandler
orig_stream = stream_handler.stream
class FailingConsole:
    def write(self, _data):
        raise OSError(5, f"io error {secret}")
    def flush(self):
        pass

stream_handler.stream = FailingConsole()
logging.getLogger("httpx").error(
    "failed %s %s",
    f"https://s3.example.invalid/third.csv?{sig}",
    secret,
)
stream_handler.stream = orig_stream
"""
    stdout_file = tmp_path / "fd1.log"
    stderr_file = tmp_path / "fd2.log"
    env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT / 'backend' / 'src'}:{ROOT}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TM_TEST_LOG_DIR": str(tmp_path / "logs"),
    }
    with stdout_file.open("wb") as out_fh, stderr_file.open("wb") as err_fh:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            stdout=out_fh,
            stderr=err_fh,
            check=False,
            timeout=30,
        )
    assert proc.returncode == 0
    assert stdout_file.read_text(encoding="utf-8") == ""
    err_text = stderr_file.read_text(encoding="utf-8")
    _assert_zero_canaries(err_text, sink_label="handler_error_fd2")
    assert "Arguments:" not in err_text
    assert "Traceback" not in err_text
    assert "FIRST" not in err_text and "SECOND" not in err_text
    lines = [line for line in err_text.splitlines() if line.strip()]
    assert len(lines) >= 3
    for line in lines:
        assert line + "\n" == HANDLER_ERROR_MARKER
        parsed = json.loads(line)
        assert parsed["error_code"] == "log_handler_error"


def test_broker_http_400_reconciliation_and_cancel_stay_clean_in_sqlite_tables(
    tmp_path: Path,
) -> None:
    """Finding 2: provider HTTP bodies, reconciliation deltas, and cancel reasons never hit SQLite."""
    db = SqliteDatabase(tmp_path / "queue.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    try:
        # 1. Real Trading212Client with synthetic 400 JSON response containing secret & money
        bad_payload = {
            "secret": CANARIES["message_secret"],
            "detail": CANARIES["exception_text"],
            "amount": 123456.78,
            "balance": "9876.54",
            "account_id": CANARIES["account_id"],
        }
        transport = httpx.MockTransport(lambda _req: httpx.Response(400, json=bad_payload))
        creds = Trading212Credentials(
            profile="invest",
            api_key=CANARIES["message_secret"],
            api_secret=CANARIES["authorization_value"],
        )
        with httpx.Client(transport=transport) as http_client:
            client = Trading212Client(creds, environment="demo", http_client=http_client)
            with pytest.raises(Trading212HTTPError) as http_exc:
                client.account_summary()
        assert str(http_exc.value) == "Trading 212 returned HTTP 400"
        _assert_zero_canaries(str(http_exc.value), sink_label="t212_http_error")

        # Even if a Trading212HTTPError manually holds raw body text, BrokerSyncStage drops it.
        raw_body_exc = Trading212HTTPError(
            400,
            f"Trading 212 returned HTTP 400: {json.dumps(bad_payload)}",
        )
        sync_mock = Mock()
        sync_mock.sync.side_effect = raw_body_exc
        stage_400 = BrokerSyncStage(tmp_path, Mock(), sync=sync_mock, profiles=("invest",))
        with pytest.raises(StageExecutionError) as stage_err_400:
            stage_400.run(StageContext(job_id="j-400", scope="all", trigger="on_demand"))
        assert stage_err_400.value.code == "broker.sync_failed"
        assert "HTTP 400" in str(stage_err_400.value)
        _assert_zero_canaries(str(stage_err_400.value), sink_label="broker_stage_400")

        # 2. Real validate_broker_snapshot failure with large deltas
        snapshot = BrokerSnapshot(
            profile="invest",
            environment="demo",
            fetched_at=datetime(2026, 12, 6, 12, tzinfo=UTC),
            account=BrokerAccountSummary(
                account_id=CANARIES["account_id"],
                currency="GBP",
                total_value=Decimal("200000.00"),
                cash_available=Decimal("10000.00"),
                investments_value=Decimal("180123.46"),
                investments_cost=Decimal("150000.00"),
                realized_profit_loss=Decimal("0.00"),
                unrealized_profit_loss=Decimal("30123.46"),
            ),
            positions=[
                BrokerPosition(
                    ticker="SYNT_US_EQ",
                    isin="US0000000001",
                    name="Synthetic",
                    quantity=Decimal("1"),
                    current_price=Decimal("56666.68"),
                    current_value_gbp=Decimal("56666.68"),
                    total_cost_gbp=Decimal("50000.00"),
                    unrealized_profit_loss_gbp=Decimal("6666.68"),
                )
            ],
        )
        with pytest.raises(Trading212ReconciliationError) as recon_exc:
            validate_broker_snapshot(snapshot, require_positions_match=True)
        # redact_text preserves field names and strips delta numbers too
        scrubbed_recon = redact_text(str(recon_exc.value))
        assert "position_delta_gbp=[REDACTED]" in scrubbed_recon
        assert "account_total_delta_gbp=[REDACTED]" in scrubbed_recon
        assert "123456.78" not in scrubbed_recon
        assert "9876.54" not in scrubbed_recon

        sync_recon = Mock()
        sync_recon.sync.side_effect = recon_exc.value
        stage_recon = BrokerSyncStage(tmp_path, Mock(), sync=sync_recon, profiles=("invest",))
        with pytest.raises(StageExecutionError) as stage_err_recon:
            stage_recon.run(StageContext(job_id="j-recon", scope="all", trigger="on_demand"))
        assert "reconciliation failed" in str(stage_err_recon.value)
        assert "positions_match_investments" in str(stage_err_recon.value)
        assert "cash_plus_investments_matches_total" in str(stage_err_recon.value)
        assert failure_kind(str(stage_err_recon.value)) == "reconciliation"
        assert "123456.78" not in str(stage_err_recon.value)
        assert "9876.54" not in str(stage_err_recon.value)

        # 3. Network error and rate-limit preserve failure_kind
        net_cause = httpx.ConnectError(f"dial failed {CANARIES['exception_text']}")
        net_err = Trading212Error(f"GET failed {CANARIES['exception_text']}")
        net_err.__cause__ = net_cause
        sync_net = Mock()
        sync_net.sync.side_effect = net_err
        with pytest.raises(StageExecutionError) as stage_err_net:
            BrokerSyncStage(tmp_path, Mock(), sync=sync_net, profiles=("invest",)).run(
                StageContext(job_id="j-net", scope="all", trigger="on_demand")
            )
        assert "ConnectError" in str(stage_err_net.value)
        assert failure_kind(str(stage_err_net.value)) == "network"
        _assert_zero_canaries(str(stage_err_net.value), sink_label="broker_stage_net")

        sync_rl = Mock()
        sync_rl.sync.side_effect = Trading212RateLimitError("/equity/account/summary", 30.0)
        with pytest.raises(StageExecutionError) as stage_err_rl:
            BrokerSyncStage(tmp_path, Mock(), sync=sync_rl, profiles=("isa",)).run(
                StageContext(job_id="j-rl", scope="all", trigger="on_demand")
            )
        assert "HTTP 429" in str(stage_err_rl.value)
        assert failure_kind(str(stage_err_rl.value)) == "rate_limit"

        # 4. Write all raw errors through real queue fail/set_stage and inspect SQLite tables directly
        cases = [
            ("job-400", "broker.sync_failed", f"invest: {raw_body_exc}", None, "HTTP 400"),
            (
                "job-recon",
                "broker.sync_failed",
                str(recon_exc.value),
                "reconciliation",
                "positions_match_investments",
            ),
            ("job-net", "broker.sync_failed", str(stage_err_net.value), "network", "ConnectError"),
            ("job-rl", "broker.rate_limited", str(stage_err_rl.value), "rate_limit", "HTTP 429"),
        ]
        for jid, code, raw_msg, expected_kind, expected_token in cases:
            queue.enqueue("live", trigger="live", stages=[("broker.sync", "1")], job_id=jid)
            claimed = queue.claim("worker-sqlite", lease_seconds=60)
            assert claimed is not None and claimed.record.job_id == jid
            queue.set_stage(
                jid,
                "worker-sqlite",
                "broker.sync",
                "failed",  # type: ignore[arg-type]
                error_code=code,
                error_message=raw_msg,
            )
            queue.fail(jid, "worker-sqlite", error_code=code, error_message=raw_msg)
            rec = queue.get(jid)
            assert expected_token in (rec.error_message or "")
            assert failure_kind(rec.error_message) == expected_kind

        # 5. Cancellation reason and event JSON for both queued and running jobs
        secret_reason = (
            f"stop {CANARIES['exception_text']} {CANARIES['presigned_signature']} "
            f"{CANARIES['amount_gbp']} {CANARIES['account_id']}"
        )
        queue.enqueue("live", trigger="live", stages=[("broker.sync", "1")], job_id="cancel-queued")
        queue.cancel("cancel-queued", reason=secret_reason)

        queue.enqueue(
            "live", trigger="live", stages=[("broker.sync", "1")], job_id="cancel-running"
        )
        assert queue.claim("worker-sqlite", lease_seconds=60) is not None
        queue.cancel("cancel-running", reason=secret_reason)

        # Direct SQLite queries across jobs, job_stages, and job_events
        with db.read() as conn:
            job_msgs = [
                row["error_message"] or ""
                for row in conn.execute("SELECT error_message FROM jobs").fetchall()
            ]
            stage_msgs = [
                row["error_message"] or ""
                for row in conn.execute("SELECT error_message FROM job_stages").fetchall()
            ]
            event_payloads = [
                row["payload_json"] or ""
                for row in conn.execute("SELECT payload_json FROM job_events").fetchall()
            ]
        for label, values in (
            ("sqlite_jobs", job_msgs),
            ("sqlite_job_stages", stage_msgs),
            ("sqlite_job_events", event_payloads),
        ):
            combined = "\n".join(values)
            _assert_zero_canaries(combined, sink_label=label)
            assert "9876.54" not in combined
        assert queue.get("cancel-queued").error_message == "cancelled by operator"
        assert queue.get("cancel-running").error_message == "cancelled by operator"

        outcomes = queue.outcomes(datetime.now(UTC) - timedelta(days=1))
        _assert_zero_canaries(json.dumps(outcomes, default=str), sink_label="sqlite_outcomes")
        assert "9876.54" not in json.dumps(outcomes, default=str)
        kinds = {item["kind"] for item in outcomes["causes"]}
        assert {"reconciliation", "network", "rate_limit", None}.issubset(kinds)
        assert format_task_diagnostic(
            "broker.sync_failed", "invest: synthetic-traceback-secret"
        ) == ("invest: broker.sync_failed")
    finally:
        db.close()


def test_health_and_ready_reduce_bootstrap_exceptions_while_keeping_empty_store_recovery(
    tmp_path: Path, research_root: Path, typed_fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 3: /health and /ready keep only fixed empty-store text; other errors drop message."""
    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(tmp_path / "logs"))

    # 1. Arbitrary RuntimeError during lifespan bootstrap
    app_err = create_app(
        Settings(
            data_root=tmp_path / "state-err",
            api_token="synthetic-secret",
            embedded_worker=False,
        )
    )
    monkeypatch.setattr(
        app_err.state.store,
        "ensure_bootstrap",
        lambda: (_ for _ in ()).throw(
            RuntimeError(
                f"{CANARIES['exception_text']} {CANARIES['presigned_signature']} "
                f"{CANARIES['amount_gbp']}"
            )
        ),
    )
    with TestClient(app_err) as client:
        health = client.get("/health")
        ready = client.get("/ready")
        assert health.status_code == 200
        assert ready.status_code == 200
        h_json = health.json()
        r_json = ready.json()
        assert h_json["status"] == "degraded"
        assert r_json["status"] == "not_ready"
        assert h_json["bootstrapError"] == "runtime_error (RuntimeError)"
        assert r_json["bootstrapError"] == "runtime_error (RuntimeError)"
        _assert_zero_canaries(json.dumps(h_json), sink_label="health_bootstrap_error")
        _assert_zero_canaries(json.dumps(r_json), sink_label="ready_bootstrap_error")

        # Publishing a snapshot must NOT clear a genuine bootstrap failure.
        typed_fixture(research_root, ArtifactStore(tmp_path / "state-err"))
        assert client.get("/health").json()["bootstrapError"] == "runtime_error (RuntimeError)"
        assert client.get("/ready").json()["status"] == "not_ready"

    # 2. Non-empty-store FileNotFoundError also reduces to code + type
    app_fnf = create_app(
        Settings(
            data_root=tmp_path / "state-fnf",
            api_token="synthetic-secret",
            embedded_worker=False,
        )
    )
    monkeypatch.setattr(
        app_fnf.state.store,
        "ensure_bootstrap",
        lambda: (_ for _ in ()).throw(FileNotFoundError(CANARIES["exception_text"])),
    )
    with TestClient(app_fnf) as client:
        assert (
            client.get("/health").json()["bootstrapError"] == "file_not_found (FileNotFoundError)"
        )
        assert client.get("/ready").json()["bootstrapError"] == "file_not_found (FileNotFoundError)"

    # 3. Fixed empty-store FileNotFoundError keeps exact string and recovers after first publish
    empty_root = tmp_path / "state-empty"
    app_empty = create_app(
        Settings(data_root=empty_root, api_token="synthetic-secret", embedded_worker=True)
    )
    with TestClient(app_empty) as client:
        assert client.get("/health").json()["bootstrapError"] == (
            "FileNotFoundError: no typed snapshot has been published"
        )
        assert client.get("/ready").json()["status"] == "not_ready"
        typed_fixture(research_root, ArtifactStore(empty_root))
        assert client.get("/health").json()["bootstrapError"] is None
        assert client.get("/ready").json()["status"] == "ready"


def test_service_entrypoints_guard_direct_fd_stdout_stderr_warnings_and_startup_failures(
    tmp_path: Path,
) -> None:
    """Finding 4: real fd 1/2 redirection shows zero leaks for prints, warnings, and crashes."""
    base_env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT / 'backend' / 'src'}:{ROOT}",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    # 1. Worker normal execution with third-party print(), sys.stderr.write(), and warnings.warn()
    run_log_dir = tmp_path / "worker-run-logs"
    run_script = """
import sys, warnings
from services.api.trading_max_api import worker_main
from services.api.trading_max_api.config import Settings

def fake_run(_settings):
    print("direct stdout synthetic-secret synthetic-traceback-secret X-Amz-Signature=syntheticsignature GBP 123456.78")
    sys.stderr.write("direct stderr synthetic-traceback-secret ACC-SYNTHETIC-0001 FIRST SECOND\\n")
    warnings.warn(
        "warning synthetic-traceback-secret X-Amz-Signature=syntheticsignature GBP 123456.78",
        UserWarning,
        stacklevel=1,
    )
    worker_main.LOGGER.warning("worker clean warning")

worker_main._run_typed_worker = fake_run
worker_main.main()
"""
    fd1 = tmp_path / "worker-run.out"
    fd2 = tmp_path / "worker-run.err"
    with fd1.open("wb") as out_fh, fd2.open("wb") as err_fh:
        proc = subprocess.run(
            [sys.executable, "-c", run_script],
            env={
                **base_env,
                "TRADING_MAX_LOG_DIR": str(run_log_dir),
                "TRADING_MAX_DATA_ROOT": str(tmp_path / "worker-state"),
            },
            stdout=out_fh,
            stderr=err_fh,
            check=False,
            timeout=30,
        )
    assert proc.returncode == 0
    assert fd1.read_text(encoding="utf-8") == ""
    err_text = fd2.read_text(encoding="utf-8")
    jsonl_text = _read_all_logs(run_log_dir, "trading-max-worker.jsonl")
    for label, text in (("worker_fd2", err_text), ("worker_jsonl", jsonl_text)):
        _assert_zero_canaries(text, sink_label=label)
        assert "FIRST" not in text and "SECOND" not in text
        for line in text.splitlines():
            if line.strip():
                json.loads(line)
    assert any(
        json.loads(line).get("event") == "warning_captured"
        and json.loads(line).get("error_type") == "UserWarning"
        for line in err_text.splitlines()
        if line.strip()
    )

    # 2. Real unmocked startup failure before runtime (invalid integer env carrying canary)
    for module_name, env_key, log_prefix in (
        (
            "services.api.trading_max_api.worker_main",
            "TRADING_MAX_WORKER_LEASE_SECONDS",
            "trading-max-worker.jsonl",
        ),
        (
            "services.api.trading_max_api",
            "TRADING_MAX_API_PORT",
            "trading-max-api.jsonl",
        ),
    ):
        fail_log_dir = tmp_path / f"fail-{env_key}"
        out_path = tmp_path / f"{env_key}.out"
        err_path = tmp_path / f"{env_key}.err"
        with out_path.open("wb") as out_fh, err_path.open("wb") as err_fh:
            fail_proc = subprocess.run(
                [sys.executable, "-m", module_name],
                env={
                    **base_env,
                    "TRADING_MAX_LOG_DIR": str(fail_log_dir),
                    "TRADING_MAX_DATA_ROOT": str(tmp_path / f"state-{env_key}"),
                    env_key: CANARIES["exception_text"],
                },
                stdout=out_fh,
                stderr=err_fh,
                check=False,
                timeout=30,
            )
        assert fail_proc.returncode == 1
        assert out_path.read_text(encoding="utf-8") == ""
        fail_err = err_path.read_text(encoding="utf-8")
        fail_jsonl = _read_all_logs(fail_log_dir, log_prefix)
        _assert_zero_canaries(fail_err, sink_label=f"{module_name}_fail_fd2")
        _assert_zero_canaries(fail_jsonl, sink_label=f"{module_name}_fail_jsonl")
        assert "Traceback" not in fail_err
        err_records = [json.loads(line) for line in fail_err.splitlines() if line.strip()]
        assert len(err_records) == 1
        assert err_records[0]["level"] == "CRITICAL"
        assert err_records[0]["error_type"] == "ValueError"
        assert err_records[0]["error_code"] == "value_error"


def test_http_client_debug_logs_strip_individual_symbols_dicts_and_chart_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Finding 5: yfinance/httpx/httpcore DEBUG logs emit templates only; every symbol is absent."""
    monkeypatch.setenv("TRADING_MAX_STDERR_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("TRADING_MAX_STDERR_PROVIDER_LOGS", "true")
    configure_logging(
        level="DEBUG",
        stderr_level="DEBUG",
        log_directory=tmp_path,
        service_name=WORKER_SERVICE_NAME,
        log_filename="trading-max-worker.jsonl",
    )
    symbols = ("ALPHAONE", "BETATWO", "GAMMATHREE", "DELTACHART", "EPSILONQ")

    yf_logger = logging.getLogger("yfinance")
    yf_logger.setLevel(logging.DEBUG)
    # Exact format emitted by yfinance/data.py:416-419
    yf_logger.debug(f"url=https://query1.finance.yahoo.com/v8/finance/chart/{symbols[3]}")
    yf_logger.debug("url=https://query1.finance.yahoo.com/v7/finance/spark")
    yf_logger.debug(
        "params=%s",
        {"range": "5d", "interval": "5m", "symbols": f"{symbols[0]},{symbols[1]},{symbols[2]}"},
    )
    yf_logger.debug(f"  Entering _make_request(symbol='{symbols[4]}', raw='synthetic-secret')")
    yf_logger.warning(f"${symbols[3]}: possibly delisted; ['{symbols[0]}', '{symbols[1]}']")

    logging.getLogger("httpx").info(
        'HTTP Request: GET https://query1.finance.yahoo.com/v8/finance/chart/%s?period1=1&period2=2 "HTTP/1.1 200 OK"',
        symbols[3],
    )
    logging.getLogger("httpx").debug(
        'HTTP Request: GET https://data.alpaca.markets/v2/stocks/%s/bars?symbols=%s,%s "HTTP/1.1 200 OK"',
        symbols[4],
        symbols[0],
        symbols[1],
    )
    logging.getLogger("httpcore.http11").debug(
        "send_request_headers.started request=<Request [b'GET']> headers=[(b'authorization', b'%s')] symbol=%s",
        CANARIES["authorization_extra"],
        symbols[0],
    )
    _flush_managed_handlers()

    jsonl_text = _read_all_logs(tmp_path, "trading-max-worker.jsonl")
    stderr_text = capsys.readouterr().err
    for label, text in (("http_debug_jsonl", jsonl_text), ("http_debug_stderr", stderr_text)):
        _assert_zero_canaries(text, sink_label=label)
        for sym in symbols:
            assert sym not in text, f"symbol {sym} leaked into {label}"

    records = [json.loads(line) for line in jsonl_text.splitlines() if line.strip()]
    assert any(
        rec.get("provider") == "yahoo"
        and rec.get("route") == "/v8/finance/chart/{symbol}"
        and rec.get("event") == "url"
        for rec in records
    )
    assert any(rec.get("provider") == "yahoo" and rec.get("event") == "params" for rec in records)
    assert any(
        rec.get("provider") == "alpaca"
        and rec.get("route") == "/v2/stocks/{symbol}/bars"
        and rec.get("method") == "GET"
        and rec.get("status") == 200
        for rec in records
    )
    assert any(rec.get("event") == "send_request_headers.started" for rec in records)

    # Direct redact_text checks for bare comma lists, dict forms, and chart paths
    bare = redact_text(f"symbols={symbols[0]},{symbols[1]},{symbols[2]}")
    dict_str = redact_text(f"{{'symbols': '{symbols[0]},{symbols[1]}', 'range': '5d'}}")
    json_list = redact_text(f'{{"symbols": ["{symbols[0]}", "{symbols[1]}"]}}')
    chart_url = redact_text(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbols[3]}?a=1")
    for sym in symbols[:3]:
        assert sym not in bare
    for sym in symbols[:2]:
        assert sym not in dict_str
        assert sym not in json_list
    assert symbols[3] not in chart_url
    assert chart_url == "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"


def test_included_router_static_and_dynamic_routes_resolve_on_both_loggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 7: FastAPI _IncludedRouter static and dynamic routes never collapse to /unmatched."""
    # Standalone APIRouter + nested APIRouter test matching FastAPI 0.141 _IncludedRouter layout
    mini = FastAPI()
    nested = APIRouter(prefix="/nested")

    @nested.get("/items/{item_id}")
    def read_nested(item_id: str) -> dict[str, str]:
        return {"id": item_id}

    branch = APIRouter(prefix="/v1")
    branch.include_router(nested)

    @branch.get("/research/{ticker}/citation")
    def read_citation(ticker: str) -> dict[str, str]:
        return {"ticker": ticker}

    @branch.get("/dashboard")
    def read_dashboard() -> dict[str, str]:
        return {"ok": "true"}

    mini.include_router(branch)
    register_route_templates(mini.routes)
    assert resolve_route_template("/v1/dashboard") == "/v1/dashboard"
    assert resolve_route_template("/v1/research/SYNT/citation") == "/v1/research/{ticker}/citation"
    assert resolve_route_template("/v1/nested/items/42") == "/v1/nested/items/{item_id}"
    assert resolve_route_template("/v1/unknown/ACC-SYNTHETIC-0001") == UNMATCHED_ROUTE

    # Full production create_app() across BOTH trading-max-api middleware and uvicorn.access
    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MAX_STDERR_LOG_LEVEL", "ERROR")
    app = create_app(
        Settings(
            data_root=tmp_path / "state",
            api_token="synthetic-secret",
            embedded_worker=False,
        )
    )
    access_logger = logging.getLogger("uvicorn.access")
    prev_level = access_logger.level
    monkeypatch.setattr(access_logger, "disabled", False)
    access_logger.setLevel(logging.INFO)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            client.get("/v1/jobs?limit=5")
            client.get("/v1/research/SYNT/citation?symbols=SYNT")
            client.get("/v1/does-not-exist/ACC-SYNTHETIC-0001")
        access_logger.info('127.0.0.1:50000 - "GET /v1/jobs?limit=5 HTTP/1.1" 200')
        access_logger.info(
            '127.0.0.1:50001 - "GET /v1/research/SYNT/citation?symbols=SYNT HTTP/1.1" 200'
        )
        access_logger.info('127.0.0.1:50002 - "GET /v1/does-not-exist/SYNT HTTP/1.1" 404')
    finally:
        access_logger.setLevel(prev_level)

    _flush_managed_handlers()
    records = [
        json.loads(line)
        for line in _read_all_logs(tmp_path, "trading-max-api.jsonl").splitlines()
        if line.strip()
    ]
    api_routes = {
        rec.get("route")
        for rec in records
        if rec.get("logger") == SERVICE_NAME and rec.get("message") == "request completed"
    }
    access_routes = {rec.get("route") for rec in records if rec.get("logger") == "uvicorn.access"}
    expected = {"/v1/jobs", "/v1/research/{ticker}/citation", UNMATCHED_ROUTE}
    assert expected.issubset(api_routes)
    assert expected.issubset(access_routes)


def test_maxai_token_counts_operational_codes_and_quoted_json_keys() -> None:
    """Finding 8: keep valid MaxAI token counts, drop credential tokens, fix regex edge cases."""
    rec = logging.LogRecord(
        "trading_max.agent", logging.INFO, __file__, 1, "assistant run finished", (), None
    )
    rec.status = "completed"
    rec.duration_ms = 120
    rec.provider = "openai"
    rec.model = "gpt-test"
    rec.requests = 2
    rec.tool_calls = 3
    rec.input_tokens = 22
    rec.output_tokens = 33
    rec.access_token = CANARIES["authorization_value"]
    rec.token = CANARIES["authorization_value"]
    rec.api_token = CANARIES["message_secret"]
    rec.error_code = "account_sync_failed"

    parsed = json.loads(JsonFormatter().format(rec))
    assert parsed["input_tokens"] == 22
    assert parsed["output_tokens"] == 33
    assert parsed["requests"] == 2
    assert parsed["tool_calls"] == 3
    assert parsed["status"] == "completed"
    assert parsed["error_code"] == "account_sync_failed"
    for dropped in ("access_token", "token", "api_token"):
        assert dropped not in parsed

    # None token counts (when usage is absent) remain allowed; strings/bools/negatives are dropped.
    none_event = redact_event({"input_tokens": None, "output_tokens": None})
    assert none_event == {"input_tokens": None, "output_tokens": None}
    bad_event = redact_event(
        {
            "input_tokens": CANARIES["authorization_extra"],
            "output_tokens": -5,
            "requests": True,
            "tool_calls": 1.5,
        }
    )
    assert bad_event == {}

    # Lowercase snake_case operational identifiers are not masked by account-code regex.
    assert redact_text("account_sync_failed during refresh") == "account_sync_failed during refresh"
    assert redact_text("ACC-SYNTHETIC-0001") == REDACTED
    assert redact_text("acc-12345") == REDACTED

    # Quoted JSON keys for money and secrets are masked.
    quoted_json = (
        '{"amount": 123456.78, "balance": "9876.54", "totalValue": 50000.00, '
        '"secret": "synthetic-secret", "api_key": "synthetic-secret", '
        '"account_id": "ACC-SYNTHETIC-0001"}'
    )
    scrubbed_json = redact_text(quoted_json)
    for forbidden in ("123456.78", "9876.54", "50000.00", "synthetic-secret", "ACC-SYNTHETIC-0001"):
        assert forbidden not in scrubbed_json

    # Every allow-listed field must survive redact_mapping with a valid sample value.
    sample_values: dict[str, object] = {}
    int_fields = {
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
    for key in sorted(ALLOWED_LOG_EXTRA_FIELDS | ALLOWED_DIAGNOSTIC_FIELDS):
        sample_values[key] = 7 if key in int_fields else "ok"
    filtered = redact_mapping(
        sample_values,
        allowlist=ALLOWED_LOG_EXTRA_FIELDS | ALLOWED_DIAGNOSTIC_FIELDS,
        unknown="drop",
    )
    assert set(filtered.keys()) == (ALLOWED_LOG_EXTRA_FIELDS | ALLOWED_DIAGNOSTIC_FIELDS)


def test_uvicorn_lifespan_startup_and_shutdown_failures_redact_tracebacks_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Finding 1: real Uvicorn LifespanOn startup and shutdown failures never write tracebacks."""
    import uvicorn
    from uvicorn.lifespan.on import LifespanOn

    secret_multiline = (
        f"boom {CANARIES['exception_text']} {CANARIES['presigned_signature']}\n"
        f"{CANARIES['amount_gbp']}\n"
        "FakeError: synthetic-secret"
    )

    async def _run_startup_failure(app_obj: object) -> LifespanOn:
        config = uvicorn.Config(app_obj, lifespan="on", log_config=None)  # type: ignore[arg-type]
        lifespan = LifespanOn(config)
        await lifespan.startup()
        return lifespan

    async def _run_shutdown_failure(app_obj: object) -> LifespanOn:
        config = uvicorn.Config(app_obj, lifespan="on", log_config=None)  # type: ignore[arg-type]
        lifespan = LifespanOn(config)
        await lifespan.startup()
        assert not lifespan.startup_failed
        await lifespan.shutdown()
        return lifespan

    # 1. Bare FastAPI lifespan startup failure (no app middleware; tests uvicorn.error boundary)
    stderr_startup = tmp_path / "startup.err.log"
    logs_startup = tmp_path / "logs-startup"
    with stderr_startup.open("w", encoding="utf-8") as err_fh:
        configure_logging(
            level="INFO",
            stderr_level="WARNING",
            log_directory=logs_startup,
            service_name=SERVICE_NAME,
            log_filename="trading-max-api.jsonl",
            stderr_stream=err_fh,
        )

        @asynccontextmanager
        async def failing_startup(_app: FastAPI):
            raise RuntimeError(secret_multiline)
            yield  # pragma: no cover

        bare_start = FastAPI(lifespan=failing_startup)
        state = asyncio.run(_run_startup_failure(bare_start))
        _flush_managed_handlers()
    assert state.startup_failed is True
    assert state.should_exit is True

    start_err_text = stderr_startup.read_text(encoding="utf-8")
    start_jsonl_text = _read_all_logs(logs_startup, "trading-max-api.jsonl")
    for label, text in (
        ("uvicorn_start_stderr", start_err_text),
        ("uvicorn_start_jsonl", start_jsonl_text),
    ):
        _assert_zero_canaries(text, sink_label=label)
        assert "Traceback" not in text
        assert "FakeError" not in text
        recs = [json.loads(line) for line in text.splitlines() if line.strip()]
        assert any(
            rec["logger"] == "uvicorn.error"
            and rec["level"] == "ERROR"
            and rec["message"] == "application lifecycle failed"
            and rec.get("error_type") == "RuntimeError"
            and rec.get("error_code") == "runtime_error"
            for rec in recs
        ), f"missing safe lifecycle failure event in {label}: {recs}"
        assert any(
            rec["logger"] == "uvicorn.error"
            and rec["level"] == "ERROR"
            and rec["message"] == "Application startup failed. Exiting."
            and rec.get("phase") == "startup"
            for rec in recs
        ), f"missing startup failure signal in {label}: {recs}"

    # 2. Bare FastAPI lifespan shutdown failure
    stderr_shutdown = tmp_path / "shutdown.err.log"
    logs_shutdown = tmp_path / "logs-shutdown"
    with stderr_shutdown.open("w", encoding="utf-8") as err_fh:
        configure_logging(
            level="INFO",
            stderr_level="WARNING",
            log_directory=logs_shutdown,
            service_name=SERVICE_NAME,
            log_filename="trading-max-api.jsonl",
            stderr_stream=err_fh,
        )

        @asynccontextmanager
        async def failing_shutdown(_app: FastAPI):
            yield
            raise ValueError(secret_multiline)

        bare_stop = FastAPI(lifespan=failing_shutdown)
        stop_state = asyncio.run(_run_shutdown_failure(bare_stop))
        _flush_managed_handlers()
    assert stop_state.shutdown_failed is True
    assert stop_state.should_exit is True

    stop_err_text = stderr_shutdown.read_text(encoding="utf-8")
    stop_jsonl_text = _read_all_logs(logs_shutdown, "trading-max-api.jsonl")
    for label, text in (
        ("uvicorn_stop_stderr", stop_err_text),
        ("uvicorn_stop_jsonl", stop_jsonl_text),
    ):
        _assert_zero_canaries(text, sink_label=label)
        assert "Traceback" not in text
        assert "FakeError" not in text
        recs = [json.loads(line) for line in text.splitlines() if line.strip()]
        assert any(
            rec["logger"] == "uvicorn.error"
            and rec["level"] == "ERROR"
            and rec.get("error_type") == "ValueError"
            and rec.get("error_code") == "value_error"
            for rec in recs
        )
        assert any(
            rec["logger"] == "uvicorn.error"
            and rec["message"] == "Application shutdown failed. Exiting."
            and rec.get("phase") == "shutdown"
            for rec in recs
        )

    # 3. Full production create_app() failure outside bootstrap try/except (scheduler.start & close)
    prod_err = tmp_path / "prod-lifespan.err.log"
    prod_logs = tmp_path / "logs-prod-lifespan"
    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(prod_logs))
    with prod_err.open("w", encoding="utf-8") as err_fh:
        app_start_fail = create_app(
            Settings(
                data_root=tmp_path / "state-prod-start",
                api_token="synthetic-secret",
                embedded_worker=False,
            )
        )
        configure_logging(
            level="INFO",
            stderr_level="WARNING",
            log_directory=prod_logs,
            service_name=SERVICE_NAME,
            log_filename="trading-max-api.jsonl",
            stderr_stream=err_fh,
        )
        monkeypatch.setattr(
            app_start_fail.state.scheduler,
            "start",
            lambda: (_ for _ in ()).throw(RuntimeError(secret_multiline)),
        )
        sent_messages: list[dict[str, object]] = []

        async def _capture_asgi_startup() -> None:
            received = False

            async def receive() -> dict[str, str]:
                nonlocal received
                if not received:
                    received = True
                    return {"type": "lifespan.startup"}
                return {"type": "lifespan.shutdown"}

            async def send(msg: dict[str, object]) -> None:
                sent_messages.append(dict(msg))

            with pytest.raises(RuntimeError):
                await app_start_fail(
                    {"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send
                )

        asyncio.run(_capture_asgi_startup())
        assert sent_messages == [
            {
                "type": "lifespan.startup.failed",
                "message": "application startup failed (RuntimeError)",
            }
        ]
        prod_start_state = asyncio.run(_run_startup_failure(app_start_fail))
        assert prod_start_state.startup_failed is True

        app_stop_fail = create_app(
            Settings(
                data_root=tmp_path / "state-prod-stop",
                api_token="synthetic-secret",
                embedded_worker=False,
            )
        )
        configure_logging(
            level="INFO",
            stderr_level="WARNING",
            log_directory=prod_logs,
            service_name=SERVICE_NAME,
            log_filename="trading-max-api.jsonl",
            stderr_stream=err_fh,
        )
        monkeypatch.setattr(
            app_stop_fail.state.scheduler,
            "close",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError(secret_multiline)),
        )
        prod_stop_state = asyncio.run(_run_shutdown_failure(app_stop_fail))
        assert prod_stop_state.shutdown_failed is True

        # Plain non-traceback lifespan message and uvicorn.error plain exception logs
        async def raw_asgi(scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.failed", "message": "syntheticsignature"})

        raw_state = asyncio.run(_run_startup_failure(raw_asgi))
        assert raw_state.startup_failed is True
        uv_err = logging.getLogger("uvicorn.error")
        uv_err.error(RuntimeError(CANARIES["exception_text"]))
        uv_err.error("Error loading ASGI app. %s", CANARIES["exception_text"])
        _flush_managed_handlers()

    prod_err_text = prod_err.read_text(encoding="utf-8")
    prod_jsonl_text = _read_all_logs(prod_logs, "trading-max-api.jsonl")
    for label, text in (
        ("prod_lifespan_stderr", prod_err_text),
        ("prod_lifespan_jsonl", prod_jsonl_text),
    ):
        _assert_zero_canaries(text, sink_label=label)
        assert "Traceback" not in text
        assert "FakeError" not in text
        recs = [json.loads(line) for line in text.splitlines() if line.strip()]
        assert any(
            rec.get("message") == "application startup failed"
            and rec.get("phase") == "startup"
            and rec.get("error_type") == "RuntimeError"
            for rec in recs
        )
        assert any(
            rec.get("message") == "application shutdown failed"
            and rec.get("phase") == "shutdown"
            and rec.get("error_type") == "RuntimeError"
            for rec in recs
        )


def test_yfinance_regular_error_redacts_ticker_and_exception_via_real_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round-2 Finding 2: real yfinance TickerBase._fetch_ticker_tz ERROR emits fixed events without DEBUG."""
    import yfinance as yf
    from yfinance.config import YfConfig
    from yfinance.data import YfData

    monkeypatch.delenv("TRADING_MAX_STDERR_LOG_LEVEL", raising=False)
    monkeypatch.delenv("TRADING_MAX_STDERR_PROVIDER_LOGS", raising=False)
    configure_logging(
        level="INFO",
        stderr_level="WARNING",
        log_directory=tmp_path,
        service_name=WORKER_SERVICE_NAME,
        log_filename="trading-max-worker.jsonl",
    )
    yf_logger = logging.getLogger("yfinance")
    prev_level = yf_logger.level
    yf_logger.setLevel(logging.INFO)
    monkeypatch.setattr(YfConfig.debug, "hide_exceptions", True)
    try:
        ticker_plain = yf.Ticker("SYNTHETICTZ")
        monkeypatch.setattr(
            YfData,
            "cache_get",
            lambda _self, *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError(f"{CANARIES['exception_text']} {CANARIES['presigned_signature']}")
            ),
        )
        assert ticker_plain._fetch_ticker_tz(timeout=1) is None

        ticker_http = yf.Ticker("SYNTHETICHTTP")
        monkeypatch.setattr(
            YfData,
            "cache_get",
            lambda _self, *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError(f"HTTP Error 503: {CANARIES['exception_text']} GBP 123456.78")
            ),
        )
        assert ticker_http._fetch_ticker_tz(timeout=1) is None

        # Routine yfinance INFO/WARNING carrying ticker symbols stay suppressed on stderr and fixed in JSONL
        yf_logger.info("Subscribed to symbols: ['SYNTHETICTZ', 'SYNTHETICHTTP']")
        yf_logger.warning("$SYNTHETICTZ: possibly delisted; no price data found")
        _flush_managed_handlers()
    finally:
        yf_logger.setLevel(prev_level)

    jsonl_text = _read_all_logs(tmp_path, "trading-max-worker.jsonl")
    stderr_text = capsys.readouterr().err
    for label, text in (("yf_sdk_jsonl", jsonl_text), ("yf_sdk_stderr", stderr_text)):
        _assert_zero_canaries(text, sink_label=label)
        assert "SYNTHETICTZ" not in text, f"ticker leaked into {label}"
        assert "SYNTHETICHTTP" not in text, f"ticker leaked into {label}"
        assert "Failed to get ticker" not in text, f"raw yfinance error leaked into {label}"
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
        assert any(
            rec["logger"] == "yfinance"
            and rec["level"] == "ERROR"
            and rec["provider"] == "yahoo"
            and rec["message"] == "http client error"
            and rec.get("event") == "ticker_fetch_failed"
            and rec.get("error_code") == "ticker_fetch_failed"
            for rec in records
        ), f"missing fixed ticker_fetch_failed event in {label}: {records}"
        assert any(
            rec["logger"] == "yfinance"
            and rec["level"] == "ERROR"
            and rec["provider"] == "yahoo"
            and rec["message"] == "http client error"
            and rec.get("event") == "http_error"
            and rec.get("status") == 503
            for rec in records
        ), f"missing fixed status=503 http_error event in {label}: {records}"

    jsonl_records = [json.loads(line) for line in jsonl_text.splitlines() if line.strip()]
    assert any(
        rec["logger"] == "yfinance" and rec["level"] == "INFO" and rec.get("event") == "info"
        for rec in jsonl_records
    )
    assert any(
        rec["logger"] == "yfinance"
        and rec["level"] == "WARNING"
        and rec.get("event") == "delisted_or_missing"
        for rec in jsonl_records
    )
    stderr_records = [json.loads(line) for line in stderr_text.splitlines() if line.strip()]
    assert all(rec["level"] in {"ERROR", "CRITICAL"} for rec in stderr_records)


def test_managed_process_output_blocks_raw_os_write_and_child_fds_across_rotation(
    tmp_path: Path,
) -> None:
    """Round-2 Finding 3: OS fd 1/2 redirect to devnull, FD_CLOEXEC protects managed fd, rotation stays 0600."""
    spec = importlib.util.spec_from_file_location(
        "tm_release_manager_obs2_fd", ROOT / "deploy" / "macos" / "release-manager.py"
    )
    assert spec is not None and spec.loader is not None
    manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager)

    base_env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT / 'backend' / 'src'}:{ROOT}",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    log_dir = tmp_path / "launchd-logs"
    out_log = log_dir / "worker.log"
    err_log = log_dir / "worker.error.log"
    assert manager.ensure_private_log_file(out_log) is True
    assert manager.ensure_private_log_file(err_log) is True

    script = """
import errno, os, subprocess, sys
from services.api.trading_max_api import worker_main
from services.api.trading_max_api.logging_setup import _unwrap_raw_stream

def fake_run(_settings):
    managed = _unwrap_raw_stream(sys.stderr)
    managed_fd = managed.fileno()
    assert managed_fd not in (1, 2), f"expected duplicated fd, got {managed_fd}"
    assert os.get_inheritable(managed_fd) is False

    # Direct OS-level fd 1 and fd 2 writes
    os.write(1, b"raw-fd1 synthetic-traceback-secret X-Amz-Signature=syntheticsignature\\n")
    os.write(2, b"raw-fd2 synthetic-traceback-secret ACC-SYNTHETIC-0001 GBP 123456.78\\n")
    # Unflushed direct write to sys.__stderr__ must drain to devnull before fd restore
    sys.__stderr__.write("dunder-stderr synthetic-traceback-secret\\n")

    # Child process inheriting stdio fd 1/2 writes raw bytes and verifies managed_fd is closed
    child_code = (
        "import errno, os, sys; "
        "print('child-print synthetic-traceback-secret'); "
        "sys.stderr.write('child-stderr synthetic-secret\\\\n'); "
        "os.write(1, b'child-fd1 syntheticsignature\\\\n'); "
        "os.write(2, b'child-fd2 syntheticsignature\\\\n'); "
        f"fd = {managed_fd}; "
        "closed = False\\n"
        "try:\\n"
        "    os.fstat(fd)\\n"
        "except OSError as exc:\\n"
        "    closed = exc.errno == errno.EBADF\\n"
        "assert closed, f'managed fd {fd} leaked into child process'\\n"
    )
    child = subprocess.run([sys.executable, "-c", child_code], check=False, timeout=20)
    assert child.returncode == 0

    # Explicit capture_output=True continues to work normally
    captured = subprocess.run(
        [sys.executable, "-c", "print('captured-ok')"],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    assert captured.stdout.strip() == "captured-ok"

    worker_main.LOGGER.info("worker info line")
    worker_main.LOGGER.warning(os.environ["TM_RUN_MARKER"])

worker_main._run_typed_worker = fake_run
worker_main.main()
"""

    for marker in ("worker-run-before-rotate", "worker-run-after-rotate"):
        with out_log.open("ab") as out_fh, err_log.open("ab") as err_fh:
            proc = subprocess.run(
                [sys.executable, "-c", script],
                env={
                    **base_env,
                    "TRADING_MAX_LOG_DIR": str(log_dir),
                    "TRADING_MAX_DATA_ROOT": str(tmp_path / "state"),
                    "TM_RUN_MARKER": marker,
                },
                stdout=out_fh,
                stderr=err_fh,
                check=False,
                timeout=30,
            )
        assert proc.returncode == 0
        assert out_log.read_bytes() == b""
        err_text = err_log.read_text(encoding="utf-8")
        _assert_zero_canaries(err_text, sink_label=f"fd_guard_{marker}")
        for forbidden in (
            "raw-fd1",
            "raw-fd2",
            "dunder-stderr",
            "child-print",
            "child-stderr",
            "child-fd1",
            "child-fd2",
        ):
            assert forbidden not in err_text
        records = [json.loads(line) for line in err_text.splitlines() if line.strip()]
        assert any(rec["message"] == marker for rec in records)

        if marker == "worker-run-before-rotate":
            summary = manager.rotate_launchd_logs(log_paths=(err_log,), threshold_bytes=16, keep=3)
            assert summary["rotated"] == [str(err_log)]
            assert stat.S_IMODE(err_log.stat().st_mode) == 0o600
            rotated = log_dir / "worker.error.log.1"
            assert stat.S_IMODE(rotated.stat().st_mode) == 0o600
            assert "worker-run-before-rotate" in rotated.read_text(encoding="utf-8")
            assert err_log.read_bytes() == b""

    jsonl_text = _read_all_logs(log_dir, "trading-max-worker.jsonl")
    _assert_zero_canaries(jsonl_text, sink_label="fd_guard_jsonl")
    assert "worker-run-before-rotate" in jsonl_text
    assert "worker-run-after-rotate" in jsonl_text

    # Non-integer SystemExit message must never print verbatim to restored fd 2
    sysexit_out = tmp_path / "sysexit.out"
    sysexit_err = tmp_path / "sysexit.err"
    sysexit_script = """
from services.api.trading_max_api import worker_main
def fake_run(_settings):
    raise SystemExit("exit-secret synthetic-traceback-secret syntheticsignature")
worker_main._run_typed_worker = fake_run
worker_main.main()
"""
    with sysexit_out.open("wb") as out_fh, sysexit_err.open("wb") as err_fh:
        sysexit_proc = subprocess.run(
            [sys.executable, "-c", sysexit_script],
            env={
                **base_env,
                "TRADING_MAX_LOG_DIR": str(tmp_path / "sysexit-logs"),
                "TRADING_MAX_DATA_ROOT": str(tmp_path / "sysexit-state"),
            },
            stdout=out_fh,
            stderr=err_fh,
            check=False,
            timeout=30,
        )
    assert sysexit_proc.returncode == 1
    assert sysexit_out.read_bytes() == b""
    sysexit_text = sysexit_err.read_text(encoding="utf-8")
    _assert_zero_canaries(sysexit_text, sink_label="sysexit_fd2")
    assert "exit-secret" not in sysexit_text
    sysexit_records = [json.loads(line) for line in sysexit_text.splitlines() if line.strip()]
    assert len(sysexit_records) == 1
    assert sysexit_records[0]["level"] == "CRITICAL"
    assert sysexit_records[0]["error_type"] == "SystemExit"


def test_service_entrypoints_keep_fds_guarded_across_c_stdio_and_atexit_exit(
    tmp_path: Path,
) -> None:
    """Round-3 P2: dedicated entrypoints keep fd 1/2 on devnull through C stdio flush and atexit."""
    spec = importlib.util.spec_from_file_location(
        "tm_release_manager_obs2_exit_fd", ROOT / "deploy" / "macos" / "release-manager.py"
    )
    assert spec is not None and spec.loader is not None
    manager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(manager)

    base_env = {
        **os.environ,
        "PYTHONPATH": f"{ROOT / 'backend' / 'src'}:{ROOT}",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    log_dir = tmp_path / "launchd-logs"
    worker_out = log_dir / "worker.log"
    worker_err = log_dir / "worker.error.log"
    assert manager.ensure_private_log_file(worker_out) is True
    assert manager.ensure_private_log_file(worker_err) is True

    worker_script = """
import atexit, ctypes, os, sys
from services.api.trading_max_api import worker_main

libc = ctypes.CDLL(None)
libc.printf.argtypes = [ctypes.c_char_p]
libc.printf.restype = ctypes.c_int

def fake_run(_settings):
    libc.printf(b"libc-printf synthetic-traceback-secret syntheticsignature")
    atexit.register(lambda: os.write(1, b"atexit-fd1 synthetic-traceback-secret\\n"))
    atexit.register(lambda: os.write(2, b"atexit-fd2 synthetic-traceback-secret\\n"))
    atexit.register(lambda: print("atexit-print synthetic-secret"))
    atexit.register(lambda: sys.stderr.write("atexit-stderr synthetic-secret\\n"))
    atexit.register(lambda: worker_main.LOGGER.warning("worker-atexit-warning"))
    worker_main.LOGGER.warning(os.environ["TM_RUN_MARKER"])

worker_main._run_typed_worker = fake_run
worker_main.main()
"""

    for marker in ("worker-exit-before-rotate", "worker-exit-after-rotate"):
        with worker_out.open("ab") as out_fh, worker_err.open("ab") as err_fh:
            proc = subprocess.run(
                [sys.executable, "-c", worker_script],
                env={
                    **base_env,
                    "TRADING_MAX_LOG_DIR": str(log_dir),
                    "TRADING_MAX_DATA_ROOT": str(tmp_path / "worker-state"),
                    "TM_RUN_MARKER": marker,
                },
                stdout=out_fh,
                stderr=err_fh,
                check=False,
                timeout=30,
            )
        assert proc.returncode == 0
        assert worker_out.read_bytes() == b""
        err_text = worker_err.read_text(encoding="utf-8")
        _assert_zero_canaries(err_text, sink_label=f"worker_exit_{marker}")
        for forbidden in (
            "libc-printf",
            "atexit-fd1",
            "atexit-fd2",
            "atexit-print",
            "atexit-stderr",
        ):
            assert forbidden not in err_text
        records = [json.loads(line) for line in err_text.splitlines() if line.strip()]
        messages = {rec["message"] for rec in records}
        assert marker in messages
        assert "worker-atexit-warning" in messages

        if marker == "worker-exit-before-rotate":
            summary = manager.rotate_launchd_logs(
                log_paths=(worker_err,), threshold_bytes=16, keep=3
            )
            assert summary["rotated"] == [str(worker_err)]
            assert stat.S_IMODE(worker_err.stat().st_mode) == 0o600
            rotated = log_dir / "worker.error.log.1"
            assert stat.S_IMODE(rotated.stat().st_mode) == 0o600
            rotated_text = rotated.read_text(encoding="utf-8")
            _assert_zero_canaries(rotated_text, sink_label="worker_exit_rotated")
            assert "worker-exit-before-rotate" in rotated_text
            assert worker_err.read_bytes() == b""

    worker_jsonl = _read_all_logs(log_dir, "trading-max-worker.jsonl")
    _assert_zero_canaries(worker_jsonl, sink_label="worker_exit_jsonl")
    assert "worker-exit-before-rotate" in worker_jsonl
    assert "worker-exit-after-rotate" in worker_jsonl

    # API entrypoint (__main__.main) keeps the same exit-time fd guard
    api_log_dir = tmp_path / "api-logs"
    api_out = api_log_dir / "api.log"
    api_err = api_log_dir / "api.error.log"
    assert manager.ensure_private_log_file(api_out) is True
    assert manager.ensure_private_log_file(api_err) is True

    api_script = """
import atexit, ctypes, logging, os
import uvicorn
from services.api.trading_max_api import __main__ as api_main

libc = ctypes.CDLL(None)
libc.printf.argtypes = [ctypes.c_char_p]
libc.printf.restype = ctypes.c_int

def fake_uvicorn_run(*_args, **_kwargs):
    libc.printf(b"api-libc-printf synthetic-traceback-secret")
    atexit.register(lambda: os.write(2, b"api-atexit-fd2 synthetic-traceback-secret\\n"))
    logging.getLogger("trading-max-api").warning("api-exit-warning")

uvicorn.run = fake_uvicorn_run
api_main.main()
"""
    with api_out.open("wb") as out_fh, api_err.open("wb") as err_fh:
        api_proc = subprocess.run(
            [sys.executable, "-c", api_script],
            env={
                **base_env,
                "TRADING_MAX_LOG_DIR": str(api_log_dir),
                "TRADING_MAX_DATA_ROOT": str(tmp_path / "api-state"),
            },
            stdout=out_fh,
            stderr=err_fh,
            check=False,
            timeout=30,
        )
    assert api_proc.returncode == 0
    assert api_out.read_bytes() == b""
    api_err_text = api_err.read_text(encoding="utf-8")
    _assert_zero_canaries(api_err_text, sink_label="api_exit_fd2")
    assert "api-libc-printf" not in api_err_text
    assert "api-atexit-fd2" not in api_err_text
    api_records = [json.loads(line) for line in api_err_text.splitlines() if line.strip()]
    assert any(rec["message"] == "api-exit-warning" for rec in api_records)
    api_jsonl = _read_all_logs(api_log_dir, "trading-max-api.jsonl")
    _assert_zero_canaries(api_jsonl, sink_label="api_exit_jsonl")
    assert "api-exit-warning" in api_jsonl

    # Error exit preserves non-zero exit code while keeping fd 1/2 guarded through exit
    fail_out = tmp_path / "fail-exit.out"
    fail_err = tmp_path / "fail-exit.err"
    fail_script = """
import atexit, ctypes, os
from services.api.trading_max_api import worker_main

libc = ctypes.CDLL(None)
libc.printf.argtypes = [ctypes.c_char_p]
libc.printf.restype = ctypes.c_int

def fake_run(_settings):
    libc.printf(b"fail-libc-printf synthetic-traceback-secret")
    atexit.register(lambda: os.write(2, b"fail-atexit-fd2 synthetic-traceback-secret\\n"))
    raise RuntimeError("boom synthetic-traceback-secret")

worker_main._run_typed_worker = fake_run
worker_main.main()
"""
    with fail_out.open("wb") as out_fh, fail_err.open("wb") as err_fh:
        fail_proc = subprocess.run(
            [sys.executable, "-c", fail_script],
            env={
                **base_env,
                "TRADING_MAX_LOG_DIR": str(tmp_path / "fail-exit-logs"),
                "TRADING_MAX_DATA_ROOT": str(tmp_path / "fail-exit-state"),
            },
            stdout=out_fh,
            stderr=err_fh,
            check=False,
            timeout=30,
        )
    assert fail_proc.returncode == 1
    assert fail_out.read_bytes() == b""
    fail_err_text = fail_err.read_text(encoding="utf-8")
    _assert_zero_canaries(fail_err_text, sink_label="fail_exit_fd2")
    assert "fail-libc-printf" not in fail_err_text
    assert "fail-atexit-fd2" not in fail_err_text
    fail_records = [json.loads(line) for line in fail_err_text.splitlines() if line.strip()]
    assert len(fail_records) == 1
    assert fail_records[0]["level"] == "CRITICAL"
    assert fail_records[0]["error_type"] == "RuntimeError"

    # Default restorable context mode still restores fd 1/2 and sys streams for in-process callers
    restore_out = tmp_path / "restore.out"
    restore_err = tmp_path / "restore.err"
    restore_script = """
import os, sys
from services.api.trading_max_api.logging_setup import managed_process_output

orig_out, orig_err = sys.stdout, sys.stderr
st1_before, st2_before = os.fstat(1), os.fstat(2)
with managed_process_output(service_name="test-restorable"):
    os.write(1, b"suppressed-fd1 synthetic-traceback-secret\\n")
    os.write(2, b"suppressed-fd2 synthetic-traceback-secret\\n")
st1_after, st2_after = os.fstat(1), os.fstat(2)
assert (st1_after.st_dev, st1_after.st_ino) == (st1_before.st_dev, st1_before.st_ino)
assert (st2_after.st_dev, st2_after.st_ino) == (st2_before.st_dev, st2_before.st_ino)
assert sys.stdout is orig_out and sys.stderr is orig_err
os.write(1, b"restored-out\\n")
os.write(2, b"restored-err\\n")
"""
    with restore_out.open("wb") as out_fh, restore_err.open("wb") as err_fh:
        restore_proc = subprocess.run(
            [sys.executable, "-c", restore_script],
            env=base_env,
            stdout=out_fh,
            stderr=err_fh,
            check=False,
            timeout=30,
        )
    assert restore_proc.returncode == 0
    assert restore_out.read_text(encoding="utf-8") == "restored-out\n"
    assert restore_err.read_text(encoding="utf-8") == "restored-err\n"


def test_legacy_sqlite_rows_and_unlisted_cancel_reasons_are_sanitized(tmp_path: Path) -> None:
    """Round-2 Finding 4: legacy SQLite reads use safe summaries and cancel uses ALLOWED_CANCEL_REASONS."""
    from trading_max.domain.contracts import (
        JobRecord as DomainJobRecord,
    )
    from trading_max.domain.contracts import (
        JobStageRecord as DomainJobStageRecord,
    )
    from trading_max.domain.contracts import (
        JobStatus as DomainJobStatus,
    )
    from trading_max.domain.contracts import (
        StageStatus as DomainStageStatus,
    )

    from services.api.trading_max_api.typed_jobs import _api_record

    db = SqliteDatabase(tmp_path / "legacy.db", migrations_dir=MIGRATIONS)
    queue = SqliteJobQueue(db)
    now = datetime.now(UTC)
    now_iso = now.isoformat(timespec="microseconds")
    raw_legacy_msg = (
        f"invest: {CANARIES['exception_text']} {CANARIES['presigned_signature']} "
        f"{CANARIES['amount_gbp']}"
    )
    raw_legacy_recon = (
        f"invest: broker snapshot reconciliation failed: "
        f"position_delta_gbp=123456.78 {CANARIES['exception_text']}"
    )
    raw_legacy_net = (
        f"invest: Trading 212 request failed (ConnectError) {CANARIES['exception_text']}"
    )
    raw_legacy_rl = f"isa: HTTP 429 too many requests {CANARIES['exception_text']}"
    try:
        with db.transaction() as conn:
            conn.executemany(
                "INSERT INTO jobs(job_id, scope, trigger, status, created_at, finished_at, "
                "cancel_requested, error_code, error_message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "leg-plain",
                        "live",
                        "live",
                        "failed",
                        now_iso,
                        now_iso,
                        0,
                        "broker.sync_failed",
                        raw_legacy_msg,
                    ),
                    (
                        "leg-recon",
                        "accounts",
                        "on_demand",
                        "failed",
                        now_iso,
                        now_iso,
                        0,
                        "broker.sync_failed",
                        raw_legacy_recon,
                    ),
                    (
                        "leg-net",
                        "live",
                        "live",
                        "failed",
                        now_iso,
                        now_iso,
                        0,
                        "broker.sync_failed",
                        raw_legacy_net,
                    ),
                    (
                        "leg-rl",
                        "live",
                        "live",
                        "failed",
                        now_iso,
                        now_iso,
                        0,
                        "broker.rate_limited",
                        raw_legacy_rl,
                    ),
                    (
                        "leg-cancel",
                        "live",
                        "live",
                        "interrupted",
                        now_iso,
                        now_iso,
                        1,
                        "job.cancelled",
                        "syntheticsignature",
                    ),
                ],
            )
            conn.execute(
                "INSERT INTO job_stages(job_id, name, version, label, status, error_code, error_message) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "leg-plain",
                    "broker.sync",
                    "1",
                    "Sync broker",
                    "failed",
                    "broker.sync_failed",
                    raw_legacy_msg,
                ),
            )

        # outcomes() preserves failure_kind while scrubbing all legacy last_message values
        outcomes = queue.outcomes(now - timedelta(days=1))
        outcomes_json = json.dumps(outcomes, default=str)
        _assert_zero_canaries(outcomes_json, sink_label="legacy_outcomes")
        by_key = {(c["error_code"], c["kind"]): c["last_message"] for c in outcomes["causes"]}
        assert by_key[("broker.sync_failed", None)] == "invest: broker.sync_failed"
        assert (
            by_key[("broker.sync_failed", "reconciliation")]
            == "invest: broker snapshot reconciliation failed"
        )
        assert (
            by_key[("broker.sync_failed", "network")]
            == "invest: Trading 212 request failed (ConnectError)"
        )
        assert (
            by_key[("broker.rate_limited", "rate_limit")]
            == "isa: Trading 212 returned HTTP 429 (broker.rate_limited)"
        )

        # queue.get() and typed_jobs._api_record() both scrub legacy job and stage rows
        plain_rec = queue.get("leg-plain")
        assert plain_rec.error_message == "invest: broker.sync_failed"
        assert plain_rec.stages[0].error_message == "invest: broker.sync_failed"
        cancel_rec = queue.get("leg-cancel")
        assert cancel_rec.error_message == "cancelled by operator"
        api_rec = _api_record(plain_rec)
        assert api_rec.error == "invest: broker.sync_failed"
        assert api_rec.stages[0].error == "invest: broker.sync_failed"

        # Defense-in-depth: _api_record() also scrubs a directly constructed DomainJobRecord
        direct_domain = DomainJobRecord(
            job_id="direct-legacy",
            scope="live",
            trigger="live",
            skip_sync=False,
            tickers=[],
            status=DomainJobStatus.FAILED,
            attempts=1,
            created_at=now,
            scheduled_for=None,
            started_at=now,
            finished_at=now,
            lease_expires_at=None,
            log_path=None,
            cancel_requested=False,
            snapshot_run_id=None,
            error_code="broker.sync_failed",
            error_message=raw_legacy_msg,
            stages=[
                DomainJobStageRecord(
                    name="broker.sync",
                    version="1",
                    label="Sync broker",
                    status=DomainStageStatus.FAILED,
                    attempt=1,
                    started_at=now,
                    finished_at=now,
                    return_code=1,
                    error_code="broker.sync_failed",
                    error_message=raw_legacy_msg,
                    artifact_ids=[],
                    idempotency_key=None,
                )
            ],
        )
        direct_api = _api_record(direct_domain)
        assert direct_api.error == "invest: broker.sync_failed"
        assert direct_api.stages[0].error == "invest: broker.sync_failed"
        _assert_zero_canaries(direct_api.model_dump_json(), sink_label="direct_api_record")

        # Historical SQLite row was NOT rewritten in place
        with db.read() as conn:
            stored = conn.execute(
                "SELECT error_message FROM jobs WHERE job_id = 'leg-plain'"
            ).fetchone()["error_message"]
        assert stored == raw_legacy_msg

        # Unlisted lowercase cancel reasons (including exact canary 'syntheticsignature') fall back
        for jid, raw_reason in (
            ("c-sig", "syntheticsignature"),
            ("c-words", "arbitrary lowercase words"),
        ):
            queue.enqueue("live", trigger="live", stages=[("broker.sync", "1")], job_id=jid)
            queue.cancel(jid, reason=raw_reason)
            with db.read() as conn:
                row_msg = conn.execute(
                    "SELECT error_message FROM jobs WHERE job_id = ?", (jid,)
                ).fetchone()["error_message"]
                ev_json = conn.execute(
                    "SELECT payload_json FROM job_events WHERE job_id = ? AND event_type = 'cancel_requested'",
                    (jid,),
                ).fetchone()["payload_json"]
            assert row_msg == "cancelled by operator"
            assert json.loads(ev_json) == {"reason": "cancelled by operator"}
            assert raw_reason not in row_msg
            assert raw_reason not in ev_json

        # Explicitly allow-listed cancel reason is preserved
        assert "cancelled during shutdown" in ALLOWED_CANCEL_REASONS
        queue.enqueue("live", trigger="live", stages=[("broker.sync", "1")], job_id="c-allowed")
        queue.cancel("c-allowed", reason="  Cancelled During Shutdown  ")
        assert queue.get("c-allowed").error_message == "cancelled during shutdown"
        assert sanitize_cancel_reason("syntheticsignature") == "cancelled by operator"
        assert (
            format_task_diagnostic("broker.sync_failed", "broker.sync_failed (notanexception)")
            == "broker.sync_failed"
        )
    finally:
        db.close()


def test_hard_linked_product_log_is_skipped_and_reported_without_chmod(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """Round-2 Finding 5: multi-link hard-linked inodes are skipped and reported without chmod."""
    rm_spec = importlib.util.spec_from_file_location(
        "tm_release_manager_obs2_hlink", ROOT / "deploy" / "macos" / "release-manager.py"
    )
    assert rm_spec is not None and rm_spec.loader is not None
    manager = importlib.util.module_from_spec(rm_spec)
    rm_spec.loader.exec_module(manager)

    inst_spec = importlib.util.spec_from_file_location(
        "tm_local_installer_obs2_hlink", ROOT / "deploy" / "local" / "install-macos-service.py"
    )
    assert inst_spec is not None and inst_spec.loader is not None
    installer = importlib.util.module_from_spec(inst_spec)
    inst_spec.loader.exec_module(installer)

    log_dir = tmp_path / "logs"
    log_dir.mkdir(mode=0o755)
    unrelated_rm = tmp_path / "unrelated-rm.txt"
    unrelated_rm.write_bytes(b"unrelated-content\n")
    unrelated_rm.chmod(0o644)
    linked_worker_err = log_dir / "worker.error.log"
    os.link(unrelated_rm, linked_worker_err)
    assert linked_worker_err.stat().st_nlink == 2

    with caplog.at_level(logging.WARNING):
        assert manager.ensure_private_log_file(linked_worker_err) is False
    assert stat.S_IMODE(unrelated_rm.stat().st_mode) == 0o644
    assert stat.S_IMODE(linked_worker_err.stat().st_mode) == 0o644
    assert "multiple hard links" in caplog.text

    caplog.clear()
    dir_st = log_dir.stat()
    fake_deployment = object.__new__(manager.Deployment)
    fake_deployment.uid = os.geteuid()
    fake_deployment._rotation_plan = (
        (
            manager.PlannedLogTarget(
                path=linked_worker_err, dir_dev=dir_st.st_dev, dir_ino=dir_st.st_ino
            ),
        ),
        16,
        3,
    )
    with caplog.at_level(logging.WARNING):
        fake_deployment.tighten_product_logs()
    assert stat.S_IMODE(unrelated_rm.stat().st_mode) == 0o644
    assert stat.S_IMODE(linked_worker_err.stat().st_mode) == 0o644
    assert "multiple hard links" in caplog.text

    unrelated_local = tmp_path / "unrelated-local.txt"
    unrelated_local.write_bytes(b"unrelated-local-content\n")
    unrelated_local.chmod(0o644)
    linked_local_err = log_dir / "com.engram.trading-max.local.worker.err.log"
    os.link(unrelated_local, linked_local_err)
    assert linked_local_err.stat().st_nlink == 2

    capsys.readouterr()
    installer._ensure_private_log_file(linked_local_err)
    inst_stderr = capsys.readouterr().err
    assert stat.S_IMODE(unrelated_local.stat().st_mode) == 0o644
    assert stat.S_IMODE(linked_local_err.stat().st_mode) == 0o644
    assert "multiple hard links" in inst_stderr


def test_documented_allowlist_matches_code() -> None:
    """Every allow-listed log and diagnostic field and cancel reason is documented."""
    doc = (ROOT / "docs" / "operations" / "logging-redaction.md").read_text(encoding="utf-8")
    for field_name in sorted(
        CORE_LOG_FIELDS | ALLOWED_LOG_EXTRA_FIELDS | ALLOWED_DIAGNOSTIC_FIELDS
    ):
        assert f"`{field_name}`" in doc, f"missing field `{field_name}` in logging-redaction.md"
    for reason in sorted(ALLOWED_CANCEL_REASONS):
        assert f"`{reason}`" in doc, f"missing cancel reason `{reason}` in logging-redaction.md"
