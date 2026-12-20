from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest
import uvicorn
from trading_max_api.logging_setup import (
    JsonFormatter,
    configure_logging,
    managed_process_output,
)


def _record(**extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="trading_max-api",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="request completed",
        args=(),
        exc_info=None,
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_formatter_emits_single_line_json_with_extras() -> None:
    rendered = JsonFormatter().format(_record(request_id="abc123", status=200, duration_ms=12.5))

    assert "\n" not in rendered
    payload = json.loads(rendered)
    assert payload["message"] == "request completed"
    assert payload["level"] == "INFO"
    assert payload["service"] == "trading-max-api"
    assert payload["request_id"] == "abc123"
    assert payload["status"] == 200
    assert payload["duration_ms"] == 12.5
    assert "timestamp" in payload


def test_formatter_survives_unserialisable_extras() -> None:
    payload = json.loads(JsonFormatter().format(_record(obj=object())))
    assert isinstance(payload["obj"], str)


def test_configure_logging_writes_rotating_jsonl(tmp_path: Path) -> None:
    logger = configure_logging(level="INFO", log_directory=tmp_path)
    logger.info("hello", extra={"request_id": "r-1"})

    for handler in logging.getLogger().handlers:
        handler.flush()

    log_file = tmp_path / "trading-max-api.jsonl"
    assert log_file.is_file()

    lines = [line for line in log_file.read_text(encoding="utf-8").splitlines() if line]
    payload = json.loads(lines[-1])
    assert payload["message"] == "hello"
    assert payload["request_id"] == "r-1"


def test_importing_api_does_not_open_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import subprocess
    import sys

    logs = tmp_path / "logs"
    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(logs))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path / "state"))
    subprocess.run([sys.executable, "-c", "from trading_max_api.app import create_app"], check=True)
    assert not logs.exists()
    assert not (tmp_path / "state").exists()


def test_logging_preserves_uvicorn_access_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "handlers", [])
    monkeypatch.setattr(access, "propagate", True)
    uvicorn.Config(
        "trading_max_api.app:create_app", factory=True, log_config=None, access_log=False
    )
    app_logger = configure_logging(log_directory=tmp_path)
    assert not access.hasHandlers()
    assert app_logger.hasHandlers()


def test_configure_logging_is_idempotent(tmp_path: Path) -> None:
    configure_logging(level="INFO", log_directory=tmp_path)
    first = len(logging.getLogger().handlers)
    old_handler = next(
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, RotatingFileHandler)
    )
    old_stream = old_handler.stream
    assert old_stream is not None and not old_stream.closed
    configure_logging(level="INFO", log_directory=tmp_path)
    assert len(logging.getLogger().handlers) == first
    assert old_handler not in logging.getLogger().handlers
    assert old_stream.closed


def test_stderr_handler_defaults_to_warning_and_is_configurable(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("TRADING_MAX_STDERR_LOG_LEVEL", raising=False)
    monkeypatch.delenv("TRADING_MAX_STDERR_PROVIDER_LOGS", raising=False)
    logger = configure_logging(level="INFO", log_directory=tmp_path)
    logger.info("routine-info")
    logger.warning("service-warning")
    for handler in logging.getLogger().handlers:
        handler.flush()

    captured = capsys.readouterr()
    assert "routine-info" not in captured.err
    assert "service-warning" in captured.err

    jsonl_text = (tmp_path / "trading-max-api.jsonl").read_text(encoding="utf-8")
    assert "routine-info" in jsonl_text
    assert "service-warning" in jsonl_text

    monkeypatch.setenv("TRADING_MAX_STDERR_LOG_LEVEL", "INFO")
    logger = configure_logging(level="INFO", log_directory=tmp_path)
    logger.info("configurable-info")
    for handler in logging.getLogger().handlers:
        handler.flush()
    assert "configurable-info" in capsys.readouterr().err


def test_third_party_provider_noise_is_narrowly_filtered_from_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.delenv("TRADING_MAX_STDERR_LOG_LEVEL", raising=False)
    monkeypatch.delenv("TRADING_MAX_STDERR_PROVIDER_LOGS", raising=False)
    configure_logging(
        level="INFO",
        log_directory=tmp_path,
        service_name="trading-max-worker",
        log_filename="trading-max-worker.jsonl",
    )
    logging.getLogger("yfinance").info("routine provider info")
    logging.getLogger("yfinance").warning("provider warning below error")
    logging.getLogger("pypdf._reader").warning("Ignoring wrong pointing object")
    logging.getLogger("urllib3.connectionpool").warning("Retrying request")
    logging.getLogger("yfinance").error("provider plain error")
    try:
        raise ValueError("provider-boom")
    except ValueError:
        logging.getLogger("yfinance").error("provider error with exc", exc_info=True)
    try:
        raise RuntimeError("provider-fatal")
    except RuntimeError:
        logging.getLogger("yfinance").critical("provider critical", exc_info=True)
    logging.getLogger("trading_max.worker").info("worker-routine-info")
    logging.getLogger("trading_max.worker").warning("worker-warning")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger("trading_max.worker").exception("worker-crash")

    for handler in logging.getLogger().handlers:
        handler.flush()

    stderr = capsys.readouterr().err
    for raw_provider_text in (
        "routine provider info",
        "provider warning below error",
        "Ignoring wrong pointing object",
        "Retrying request",
        "provider plain error",
        "provider error with exc",
        "provider-boom",
        "provider critical",
        "provider-fatal",
    ):
        assert raw_provider_text not in stderr
    assert "worker-routine-info" not in stderr
    assert "worker-warning" in stderr
    assert "worker-crash" in stderr
    assert "Traceback" not in stderr
    stderr_records = [json.loads(line) for line in stderr.splitlines() if line.strip()]
    yf_stderr = [entry for entry in stderr_records if entry["logger"] == "yfinance"]
    assert len(yf_stderr) == 3
    assert [entry["level"] for entry in yf_stderr] == ["ERROR", "ERROR", "CRITICAL"]
    assert all(
        entry["message"] == "http client error" and entry["provider"] == "yahoo"
        for entry in yf_stderr
    )
    assert yf_stderr[0]["error_code"] == "provider_error"
    assert yf_stderr[1]["error_type"] == "ValueError"
    assert yf_stderr[1]["error_code"] == "value_error"
    assert yf_stderr[2]["error_type"] == "RuntimeError"
    assert yf_stderr[2]["error_code"] == "runtime_error"
    worker_crash = next(entry for entry in stderr_records if entry["message"] == "worker-crash")
    assert worker_crash["error_type"] == "RuntimeError"
    assert worker_crash["error_code"] == "runtime_error"

    jsonl_text = (tmp_path / "trading-max-worker.jsonl").read_text(encoding="utf-8")
    for raw_http_text in (
        "routine provider info",
        "provider warning below error",
        "Retrying request",
        "provider plain error",
        "provider error with exc",
        "provider critical",
        "provider-boom",
        "provider-fatal",
    ):
        assert raw_http_text not in jsonl_text
    jsonl_records = [json.loads(line) for line in jsonl_text.splitlines() if line.strip()]
    assert any(
        entry["logger"] == "yfinance"
        and entry["level"] == "INFO"
        and entry["provider"] == "yahoo"
        and entry["event"] == "info"
        for entry in jsonl_records
    )
    assert any(
        entry["logger"] == "yfinance"
        and entry["level"] == "WARNING"
        and entry["provider"] == "yahoo"
        and entry["event"] == "warning"
        for entry in jsonl_records
    )
    assert any(
        entry["logger"] == "urllib3.connectionpool"
        and entry["level"] == "WARNING"
        and entry["provider"] == "urllib3"
        and entry["event"] == "retrying"
        for entry in jsonl_records
    )
    assert any(
        entry["logger"] == "yfinance"
        and entry["level"] == "CRITICAL"
        and entry["error_type"] == "RuntimeError"
        for entry in jsonl_records
    )
    assert "Ignoring wrong pointing object" in jsonl_text
    assert "worker-routine-info" in jsonl_text
    assert '"service": "trading-max-worker"' in jsonl_text

    monkeypatch.setenv("TRADING_MAX_STDERR_PROVIDER_LOGS", "true")
    configure_logging(
        level="INFO",
        log_directory=tmp_path,
        service_name="trading-max-worker",
        log_filename="trading-max-worker.jsonl",
    )
    logging.getLogger("pypdf._reader").warning("restored provider warning")
    for handler in logging.getLogger().handlers:
        handler.flush()
    assert "restored provider warning" in capsys.readouterr().err


def test_worker_main_configures_rotating_worker_log_and_quiet_stderr(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from trading_max_api import worker_main
    from trading_max_api.config import Settings

    monkeypatch.setenv("TRADING_MAX_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("TRADING_MAX_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.delenv("TRADING_MAX_STDERR_LOG_LEVEL", raising=False)
    monkeypatch.delenv("TRADING_MAX_STDERR_PROVIDER_LOGS", raising=False)
    monkeypatch.setattr(
        worker_main.Settings,
        "from_env",
        classmethod(lambda cls: Settings(data_root=tmp_path / "state")),
    )

    def fake_run(_settings: Settings) -> None:
        worker_main.LOGGER.info("typed workers started")
        logging.getLogger("pypdf._reader").warning("Ignoring wrong pointing object")
        try:
            raise RuntimeError("provider crash")
        except RuntimeError:
            logging.getLogger("yfinance").critical("provider fatal", exc_info=True)
        worker_main.LOGGER.warning("worker warning")

    monkeypatch.setattr(worker_main, "_run_typed_worker", fake_run)
    with managed_process_output(service_name=worker_main.WORKER_SERVICE_NAME):
        worker_main.main()
    for handler in logging.getLogger().handlers:
        handler.flush()

    stderr = capsys.readouterr().err
    assert "typed workers started" not in stderr
    assert "Ignoring wrong pointing object" not in stderr
    assert "provider fatal" not in stderr
    assert "provider crash" not in stderr
    fatal_entry = next(
        json.loads(line)
        for line in stderr.splitlines()
        if line.strip()
        and json.loads(line)["logger"] == "yfinance"
        and json.loads(line)["level"] == "CRITICAL"
    )
    assert fatal_entry["message"] == "http client error"
    assert fatal_entry["provider"] == "yahoo"
    assert fatal_entry["error_type"] == "RuntimeError"
    assert fatal_entry["error_code"] == "runtime_error"
    assert "worker warning" in stderr
    worker_jsonl = (tmp_path / "trading-max-worker.jsonl").read_text(encoding="utf-8")
    assert "typed workers started" in worker_jsonl
    assert "Ignoring wrong pointing object" in worker_jsonl
    assert "worker warning" in worker_jsonl
