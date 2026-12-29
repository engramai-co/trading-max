"""Dedicated worker entry point for Trading Max refresh jobs."""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from trading_max.diagnostics import DiagnosticsStore, worker_start_instance_key
from trading_max.infrastructure import get_runtime_build_info, get_sqlite_runtime_info
from trading_max.infrastructure.durable_files import storage_lock

from .agent.tracing import ChatExporter, local_tracing, model_run
from .artifacts import ArtifactStore
from .broker_runtime import broker_account_fingerprints_loader, broker_profiles_loader
from .config import Settings
from .credentials import default_credential_store
from .logging_setup import (
    WORKER_SERVICE_NAME,
    configure_logging,
    emit_fatal_service_error,
    managed_process_output,
)
from .market_data_runtime import reconstruction_loader_factory
from .provider_runtime import make_provider_factory
from .settings import SettingsRepository
from .typed_analysis import TypedAnalysisManager
from .typed_jobs import TypedJobManager
from .valuation_assumptions import ValuationAssumptionsStore
from .watchlist import WatchlistStore

LOGGER = logging.getLogger("trading_max.worker")


def _resolve_worker_id() -> str:
    return os.environ.get("TRADING_MAX_WORKER_ID") or f"worker-{uuid.uuid4().hex[:12]}"


def _record_worker_startup(
    data_root: Path,
    *,
    worker_id: str,
    pid: int | None = None,
    started_at: datetime | None = None,
) -> None:
    resolved_pid = os.getpid() if pid is None else pid
    resolved_started = started_at or datetime.now(UTC)
    try:
        diagnostics_store = DiagnosticsStore(data_root)
        try:
            diagnostics_store.record_service_start(
                "worker",
                started_at=resolved_started,
                pid=resolved_pid,
                worker_id=worker_id,
                instance_key=worker_start_instance_key(
                    worker_id=worker_id,
                    pid=resolved_pid,
                    started_at=resolved_started,
                ),
            )
        finally:
            diagnostics_store.close()
    except Exception:
        LOGGER.warning("failed to record worker startup in diagnostics store")


def _schedule_worker_startup(
    data_root: Path,
    *,
    worker_id: str,
    pid: int | None = None,
    started_at: datetime | None = None,
) -> threading.Thread:
    resolved_pid = os.getpid() if pid is None else pid
    resolved_started = started_at or datetime.now(UTC)
    thread = threading.Thread(
        target=_record_worker_startup,
        args=(data_root,),
        kwargs={
            "worker_id": worker_id,
            "pid": resolved_pid,
            "started_at": resolved_started,
        },
        name="trading-max-diag-worker-start",
        daemon=True,
    )
    thread.start()
    return thread


def _run_typed_worker(settings: Settings) -> None:
    """Run the production stage registry without subprocess imports."""

    with storage_lock(settings.data_root):
        provider, instrumentation = local_tracing(
            ChatExporter(settings.data_root), WORKER_SERVICE_NAME
        )
        try:
            _serve_worker(settings, instrumentation)
        finally:
            provider.shutdown()


def _serve_worker(settings: Settings, instrumentation) -> None:
    sqlite_info = get_sqlite_runtime_info()
    sqlite_log = LOGGER.info if sqlite_info.allowed else LOGGER.warning
    sqlite_log(
        "worker sqlite runtime",
        extra={
            "sqlite_version": sqlite_info.version,
            "sqlite_source_id": sqlite_info.source_id,
            "sqlite_status": sqlite_info.status,
            "sqlite_allowed": sqlite_info.allowed,
            "sqlite_reason": sqlite_info.reason,
        },
    )
    runtime_build = get_runtime_build_info()
    LOGGER.info(
        "worker runtime build",
        extra={
            "app_version": runtime_build.version,
            "git_commit": runtime_build.git_commit,
            "build_time": runtime_build.build_time,
            "lease_seconds": settings.worker_lease_seconds,
        },
    )
    worker_id = _resolve_worker_id()
    worker_started_at = datetime.now(UTC)
    _schedule_worker_startup(
        settings.data_root,
        worker_id=worker_id,
        started_at=worker_started_at,
    )
    store = ArtifactStore(settings.data_root)
    watchlist = WatchlistStore(settings.data_root)
    valuation_assumptions = ValuationAssumptionsStore(settings.data_root)
    preferences = SettingsRepository(settings.data_root)
    credentials = default_credential_store()
    analysis = TypedAnalysisManager(
        store,
        watchlist,
        provider=settings.llm_provider,
        model=settings.llm_model,
        openai_base_url=settings.openai_base_url,
        deepseek_base_url=settings.deepseek_base_url,
        provider_factory=make_provider_factory(
            settings,
            preferences,
            credentials,
            trace_request=lambda model: model_run(instrumentation, "synthesis", model),
        ),
        enabled=settings.llm_analysis_enabled,
    )

    def on_snapshot_published(snapshot, trigger: str) -> None:
        if not analysis.enabled or trigger in {"intraday", "live"}:
            return
        try:
            analysis.submit(
                lenses=(
                    ["watchlist_opportunity_map"] if snapshot.manifest.scope == "research" else None
                ),
                snapshot_run_id=snapshot.manifest.run_id,
                trigger="nightly" if trigger == "nightly" else "snapshot",
            )
        except Exception:
            LOGGER.exception("failed to enqueue additive snapshot synthesis")

    broker_fingerprints = (
        broker_account_fingerprints_loader(
            preferences,
            credentials,
            deployment_mode=settings.deployment_mode,
        )
        if settings.deployment_mode == "local_workstation"
        else None
    )
    jobs = TypedJobManager(
        store,
        watchlist,
        assistant_enabled=lambda: preferences.get_profile().assistant_enabled,
        broker_profiles_loader=broker_profiles_loader(
            preferences,
            credentials,
            deployment_mode=settings.deployment_mode,
        ),
        recompute_broker_profiles_loader=broker_profiles_loader(
            preferences,
            credentials,
            deployment_mode=settings.deployment_mode,
            include_retained_snapshots=True,
        ),
        broker_account_fingerprints_loader=broker_fingerprints,
        intraday_interval_seconds=settings.intraday_interval_seconds,
        intraday_retention_days=settings.intraday_retention_days,
        on_snapshot_published=on_snapshot_published,
        analysis_stage=analysis.stage(),
        valuation_assumptions=valuation_assumptions,
        intraday_history_loader_factory=reconstruction_loader_factory(
            settings.data_root, preferences, credentials
        ),
    )
    stop_requested = False

    def request_stop(_signum, _frame) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    main_lane = jobs.start_worker_lanes(
        worker_id=worker_id,
        lease_seconds=settings.worker_lease_seconds,
        poll_seconds=settings.worker_poll_seconds,
        started_at=worker_started_at,
    )
    LOGGER.info("typed workers started", extra={"worker_id": main_lane.name})
    try:
        while main_lane.is_alive() and not stop_requested:
            time.sleep(0.2)
        if not stop_requested:
            raise RuntimeError("main worker lane stopped unexpectedly")
    finally:
        if jobs.close():
            analysis.close()
            preferences.close()
        LOGGER.info("typed workers stopped")


def main() -> None:
    with managed_process_output(
        service_name=WORKER_SERVICE_NAME,
        restore_on_exit=False,
    ) as raw_stderr:
        try:
            configure_logging(
                service_name=WORKER_SERVICE_NAME,
                log_filename="trading-max-worker.jsonl",
                stderr_stream=raw_stderr,
            )
            settings = Settings.from_env()
            settings.validate_runtime_mode()
            _run_typed_worker(settings)
        except KeyboardInterrupt:
            raise SystemExit(130) from None
        except SystemExit as exc:
            if exc.code is None or isinstance(exc.code, int):
                raise
            emit_fatal_service_error(
                exc,
                service_name=WORKER_SERVICE_NAME,
                raw_stderr=raw_stderr,
                logger_name=LOGGER.name,
                message="worker failed",
            )
            raise SystemExit(1) from None
        except BaseException as exc:
            emit_fatal_service_error(
                exc,
                service_name=WORKER_SERVICE_NAME,
                raw_stderr=raw_stderr,
                logger_name=LOGGER.name,
                message="worker failed",
            )
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
