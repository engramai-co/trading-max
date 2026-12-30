"""Assemble the Trading Max API, lifecycle services, and security middleware."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import secrets
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, FastAPI
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from trading_max import __version__ as trading_max_version
from trading_max.diagnostics import AdminErrorDetail, AdminErrorResponse
from trading_max.infrastructure import (
    SqliteDatabase,
    get_runtime_build_info,
    get_sqlite_runtime_info,
)
from trading_max.infrastructure.durable_files import storage_lock
from trading_max.infrastructure.eodhd_index_prices import EodhdIndexPrices
from trading_max.infrastructure.sector_universe import SectorUniverseProvider
from trading_max.infrastructure.shared_market_prices import SharedMarketPrices
from trading_max.infrastructure.singleflight import SingleFlightCache
from trading_max.ingestion.cfd_imports import MAX_CFD_IMPORT_BYTES, CfdImportStore
from trading_max.llm import ProviderError, build_model
from trading_max.research.facts import fingerprint
from trading_max.research.forward_pe import ForwardPeHistory, forward_pe_history
from trading_max.research.market import MarketResearchService

from .agent.background import BriefWriter, completed_publications
from .agent.deps import AssistantDepsFactory
from .agent.page_sources import published_page_sources
from .agent.readings import ReadingService
from .agent.runtime import ChatRouteCapability, build_assistant_agent, run_settings
from .agent.service import AssistantService, AssistantUnavailable, BoundModel
from .agent.store import SqliteConversationStore
from .agent.tools import build_assistant_toolset
from .agent.tracing import chat_tracing, model_run
from .alert_monitor import AlertMonitor, LiveAlertStore
from .artifacts import ArtifactStore
from .assistant_settings import ASSISTANT_CONSENT_REVISION, connected_assistant_routes
from .broker_runtime import broker_account_fingerprints_loader, broker_profiles_loader
from .config import Settings
from .connector.manager import ConnectionManager
from .credentials import (
    CredentialStore,
    CredentialStoreError,
    default_credential_store,
)
from .dashboard import build_dashboard_data
from .dashboard_models import (
    DashboardSnapshot,
    ResearchLensName,
    ResearchLensSnapshot,
    ResearchShell,
)
from .diagnostics import DiagnosticsMonitor, ManagedDiagnosticsStore
from .evidence_notices import EvidenceNoticeStore
from .flow_diagnostics import SnapshotFlowDiagnostics
from .history_reader import HistoryReader
from .index_depth import IndexDepth
from .indices import IndexService
from .intraday_scheduler import IntradayScheduler
from .llm_routing import AssistantTier, ChatRoute, LLMRoute
from .logging_setup import (
    UNMATCHED_ROUTE,
    configure_logging,
    derive_error_code,
    format_exception_summary,
    format_lifespan_failure_message,
    iter_effective_routes,
    register_route_templates,
    resolve_route_template,
)
from .market_data_runtime import market_price_source_factory, reconstruction_loader_factory
from .models import ResearchOverview, SnapshotManifest
from .oauth import OAuthCredentialVault, OAuthLoginManager
from .performance import PerformanceMeter
from .provider_runtime import (
    ProviderRuntimeError,
    make_provider_factory,
    resolve_assistant_connection,
)
from .research import ResearchLedger, refreshed_option_chain
from .research_funds import FundResearchService
from .research_journal import ResearchJournalStore
from .research_prices import SecurityPriceHistory
from .routes.admin import has_browser_session_headers
from .routes.admin import router as admin_router
from .routes.analysis import router as analysis_router
from .routes.assistant import AssistantChatRequest
from .routes.assistant import router as assistant_router
from .routes.connected_ai import router as connected_ai_router
from .routes.device_sessions import require_marked_session, require_product_session
from .routes.device_sessions import router as device_sessions_router
from .routes.events import router as events_router
from .routes.imports import router as imports_router
from .routes.indices import router as indices_router
from .routes.insights import router as insights_router
from .routes.local_workspace import router as local_workspace_router
from .routes.operations import router as operations_router
from .routes.research import router as research_router
from .routes.sectors import router as sectors_router
from .routes.settings import router as settings_router
from .routes.system import _EMPTY_STORE_BOOTSTRAP_ERROR
from .routes.system import router as system_router
from .routes.valuation_draft import router as valuation_draft_router
from .routes.valuation_maintenance import router as valuation_maintenance_router
from .routes.valuation_notices import router as valuation_notices_router
from .scheduler import NightlyScheduler
from .sector_monitor import SectorMonitor
from .security_entity_resolution import OpenCodeWebSearchResolver
from .settings import MIGRATIONS, SettingsRepository
from .typed_analysis import TypedAnalysisManager
from .typed_jobs import TypedJobManager
from .valuation_assumptions import ValuationAssumptionsStore
from .valuation_drafts import ValuationDraftStore
from .watchlist import SecuritySearchService, WatchlistStore

_ASSISTANT_REFUSAL_STATUS = {
    "assistant_disabled": 403,
    "assistant_consent_required": 403,
    "assistant_settings_changed": 403,
    "credential_store_unavailable": 503,
}


def create_app(
    settings: Settings | None = None,
    *,
    credential_store: CredentialStore | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.validate_runtime_mode()
    logger = configure_logging()
    store = ArtifactStore(settings.data_root)
    preferences = SettingsRepository(settings.data_root)
    automation_preferences = preferences.ensure_automation_preferences(
        nightly_enabled=settings.nightly_enabled,
        intraday_enabled=settings.intraday_enabled,
        performance_enabled=settings.performance_enabled,
        research_enabled=settings.research_enabled,
    )
    credentials = credential_store or default_credential_store()
    shutdown_event = threading.Event()
    oauth_login = OAuthLoginManager(
        OAuthCredentialVault(settings.data_root, credentials), preferences
    )
    watchlist = WatchlistStore(settings.data_root)
    valuation_assumptions = ValuationAssumptionsStore(settings.data_root)
    live_alerts = LiveAlertStore(settings.data_root)
    cfd_imports = CfdImportStore(settings.data_root)
    research = ResearchLedger(store, watchlist, live_alerts)
    provider_factory = make_provider_factory(
        settings,
        preferences,
        credentials,
        stop=shutdown_event,
        trace_request=lambda model: model_run(assistant.instrumentation, "synthesis", model),
    )

    async def bind_assistant_model(
        target: AssistantTier | ChatRoute, *, background: bool = False
    ) -> BoundModel:
        chat_route = target if isinstance(target, ChatRoute) else None
        explicit = chat_route is not None and chat_route.route_id is not None
        tier: AssistantTier = "complex" if chat_route is not None else target
        try:
            connection = await asyncio.to_thread(
                resolve_assistant_connection,
                settings,
                preferences,
                credentials,
                chat_route=chat_route,
                tier=tier,
                background=background,
                stop=shutdown_event,
            )
            model = build_model(connection.to_model_connection(), require_finish_reason=True)
        except (ProviderRuntimeError, ProviderError) as exc:
            status = (
                422
                if explicit and exc.code != "credential_store_unavailable"
                else _ASSISTANT_REFUSAL_STATUS.get(exc.code, 409)
            )
            raise AssistantUnavailable(exc.code, status) from None
        return BoundModel(
            model,
            run_settings(connection.reasoning),
            connection.cancellation_token,
            capabilities=()
            if background
            else (
                ChatRouteCapability(
                    LLMRoute(connection.provider, connection.model), connection.reasoning
                ),
            ),
        )

    async def assistant_ready() -> dict[str, object]:
        try:
            connection = await asyncio.to_thread(
                resolve_assistant_connection,
                settings,
                preferences,
                credentials,
                for_readiness=True,
                stop=shutdown_event,
            )
        except ProviderRuntimeError as exc:
            return {
                "ready": False,
                "quick_ready": False,
                "code": exc.code,
                "provider": None,
                "quick_model": None,
                "complex_model": None,
                "models": [],
            }
        default_route = (
            LLMRoute(connection.provider, connection.complex_model)
            if connection.complex_model is not None
            else None
        )
        chat_ready = default_route is not None
        current, integrations = await asyncio.to_thread(
            lambda: (preferences.get_assistant_preferences(), preferences.list_integrations())
        )
        return {
            "ready": chat_ready,
            "quick_ready": connection.quick_model is not None,
            "code": None if chat_ready else "provider_not_configured",
            "provider": connection.provider,
            "quick_model": connection.quick_model,
            "complex_model": connection.complex_model,
            "models": connected_assistant_routes(current, integrations, default_route),
        }

    assistant_database = SqliteDatabase(
        settings.data_root / "trading_max.db", migrations_dir=MIGRATIONS
    )
    assistant = AssistantService(
        agent=build_assistant_agent([build_assistant_toolset()]),
        store=SqliteConversationStore(assistant_database),
        bind_model=bind_assistant_model,
        bind_background_model=partial(bind_assistant_model, "complex", background=True),
        deps_for_run=AssistantDepsFactory(
            store=store,
            bind_price_series=research.bind_price_series,
            bind_page_sources=lambda: published_page_sources(app.state.indices, jobs),
            observed_prices=research.observed_prices,
            listing_markers=research.trade_markers,
            index_history=lambda index, series: app.state.indices.reading_history(index, series),
        ).for_run,
        check_ready=assistant_ready,
    )
    web_entity_resolver = OpenCodeWebSearchResolver(provider_factory)
    security_search = SecuritySearchService(
        watchlist,
        entity_resolver=web_entity_resolver.resolve,
    )

    dashboard_cache: SingleFlightCache[tuple[str, bool], DashboardSnapshot] = SingleFlightCache(4)
    retained_dashboard_cache: SingleFlightCache[tuple[str, bool], DashboardSnapshot] = (
        SingleFlightCache(2)
    )
    research_cache_lock = threading.Lock()
    research_cache_run_id: str | None = None
    research_cache: dict[
        tuple[str, str | None, int, str, str],
        ResearchOverview,
    ] = {}
    research_shell_cache: SingleFlightCache[tuple, ResearchShell] = SingleFlightCache(32)
    research_lens_cache: SingleFlightCache[tuple, ResearchLensSnapshot] = SingleFlightCache(256)
    forward_pe_cache: SingleFlightCache[tuple, ForwardPeHistory | None] = SingleFlightCache(128)
    history_reader = HistoryReader(store)

    def cached_dashboard(
        manifest: SnapshotManifest, *, include_history: bool = True, retained: bool = False
    ) -> DashboardSnapshot:
        cache = retained_dashboard_cache if retained else dashboard_cache
        return cache.get_or_compute(
            (manifest.run_id, include_history),
            lambda: DashboardSnapshot.model_validate(
                build_dashboard_data(store, manifest, include_history=include_history),
            ),
        )

    dashboard_prewarm_stop = threading.Event()

    def prewarm_dashboard() -> None:
        """Build both dashboard projections and the history index for each new run.

        Live collection publishes every few minutes. Without this, whoever opens
        the overview first after each run waits for the projection and for the
        history index of the new revision to be rebuilt.
        """

        diagnostics_monitor.wait_for_initial_round()
        if dashboard_prewarm_stop.is_set():
            return

        warmed: str | None = None
        while True:
            manifest = store.latest_manifest()
            if manifest is not None and manifest.run_id != warmed:
                try:
                    for include_history in (False, True):
                        cached_dashboard(manifest, include_history=include_history)
                    history_reader.read(manifest, "3M", "total")
                except Exception:
                    logger.debug("dashboard prewarm deferred", exc_info=True)
                else:
                    warmed = manifest.run_id
            if dashboard_prewarm_stop.wait(settings.dashboard_prewarm_seconds):
                return

    def cached_research(
        manifest: SnapshotManifest,
        *,
        ticker: str | None,
        limit: int,
    ) -> ResearchOverview:
        nonlocal research_cache_run_id
        watchlist_revision = watchlist.revision()
        key = (
            manifest.run_id,
            ticker,
            limit,
            watchlist_revision,
            datetime.now(UTC).date().isoformat(),
        )
        with research_cache_lock:
            if research_cache_run_id != manifest.run_id:
                research_cache.clear()
                research_cache_run_id = manifest.run_id
            cached = research_cache.get(key)
            if cached is None:
                payload = research.overview(
                    manifest,
                    ticker=ticker,
                    limit=limit,
                )
                if len(research_cache) >= 128:
                    research_cache.clear()
                research_cache[key] = payload
                return payload
        if cached.selected is None:
            return cached
        return cached.model_copy(
            update={"alerts": research.alerts(cached.selected.ticker, manifest)}
        )

    def cached_research_shell(manifest: SnapshotManifest) -> ResearchShell:
        watchlist_revision = watchlist.revision()
        key = (manifest.run_id, watchlist_revision, datetime.now(UTC).date().isoformat())
        return research_shell_cache.get_or_compute(key, lambda: research.shell(manifest))

    def cached_research_lens(
        manifest: SnapshotManifest,
        *,
        ticker: str,
        view: ResearchLensName,
        limit: int,
        detail: str = "full",
        diagnostics: dict | None = None,
    ) -> ResearchLensSnapshot:
        revision = research.lens_revision(manifest, view, detail, ticker)
        key = (revision, ticker.upper(), view, limit, detail)
        lookup = research_lens_cache.resolve(
            key, lambda: research.lens_snapshot(ticker, view, manifest, limit=limit, detail=detail)
        )
        if diagnostics is not None:
            diagnostics["cache"] = lookup.status
        payload = lookup.value
        ledger_alerts = None
        if view == "ledger" and detail == "full" and payload.portfolio_impact is not None:
            ledger_alerts = (
                research.alerts(payload.ticker, manifest)
                if lookup.status != "miss"
                else payload.alerts
            )
            revision = fingerprint(
                [
                    revision,
                    [
                        (item.alert_id, item.severity, item.as_of, item.title, item.message)
                        for item in ledger_alerts
                    ],
                ]
            )
        context = payload.context
        forward_history = None
        if view == "valuation" and context and context.asset_type == "EQUITY":
            quote = context.quote
            if quote.listing and quote.currency:
                market = quote.listing.split(":", 1)[0]
                with suppress(ValueError, ZoneInfoNotFoundError):
                    zone = ZoneInfo(
                        quote.timezone
                        or ("Europe/London" if market == "LSE" else "America/New_York")
                    )
                    cutoff = manifest.created_at
                    watermark, count = jobs.estimate_history.chart_revision(
                        quote.ticker, quote.listing, cutoff=cutoff
                    )
                    if watermark:
                        forward_history = forward_pe_cache.get_or_compute(
                            (
                                quote.ticker,
                                quote.listing,
                                quote.currency,
                                zone.key,
                                watermark,
                                count,
                            ),
                            lambda: forward_pe_history(
                                jobs.estimate_history.chart_observations(
                                    quote.ticker, quote.listing, cutoff=cutoff, revision=watermark
                                ),
                                currency=quote.currency,
                                timezone=zone,
                            ),
                        )
                        revision = fingerprint([revision, watermark, count])
        updates: dict[str, object] = {
            "run_id": manifest.run_id,
            "generated_at": manifest.created_at.isoformat(),
            "data_revision": revision,
            "forward_pe_history": forward_history,
        }
        if view == "options" and payload.options is not None:
            chain = payload.options
            if lookup.status != "miss":
                chain = refreshed_option_chain(chain, context)
                updates["options"] = chain
            if availability := chain.availability:
                updates["data_revision"] = fingerprint(
                    [revision, availability.state, availability.current_expiries]
                )
        if ledger_alerts is not None:
            updates["alerts"] = ledger_alerts
        return payload.model_copy(update=updates)

    def prewarm_research() -> None:
        """Populate the current user-facing projections outside request latency."""

        diagnostics_monitor.wait_for_initial_round()
        if dashboard_prewarm_stop.is_set():
            return

        manifest = store.latest_manifest()
        if manifest is None:
            return
        research.prewarm_history()
        shell = cached_research_shell(manifest)
        instruments = sorted(
            shell.instruments,
            key=lambda i: (i.last_run_id == manifest.run_id, i.held),
            reverse=True,
        )
        for instrument in instruments:
            with suppress(FileNotFoundError):
                cached_research_lens(
                    manifest,
                    ticker=instrument.ticker,
                    view="overview",
                    limit=30,
                    detail="summary",
                )

    analysis = TypedAnalysisManager(
        store,
        watchlist,
        provider=settings.llm_provider,
        model=settings.llm_model,
        openai_base_url=settings.openai_base_url,
        deepseek_base_url=settings.deepseek_base_url,
        provider_factory=provider_factory,
        enabled=settings.llm_analysis_enabled,
    )
    analysis.reload_provider()

    def on_snapshot_published(published, trigger) -> None:
        if not analysis.enabled or trigger in {"intraday", "live"}:
            return
        try:
            analysis.submit(
                lenses=(
                    ["watchlist_opportunity_map"]
                    if published.manifest.scope == "research"
                    else None
                ),
                snapshot_run_id=published.manifest.run_id,
                trigger="nightly" if trigger == "nightly" else "snapshot",
            )
        except ProviderRuntimeError as exc:
            logger.warning(
                "snapshot analysis deferred until a provider is configured",
                extra={"provider_error_code": exc.code},
            )

    alpaca_source = market_price_source_factory(settings.data_root, preferences, credentials)
    market_prices = SharedMarketPrices(alpaca=alpaca_source)

    def assistant_enabled():
        return preferences.get_profile().assistant_enabled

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
        assistant_enabled=assistant_enabled,
        market_service=MarketResearchService(
            prices=market_prices, assistant_enabled=assistant_enabled
        ),
        intraday_interval_seconds=settings.intraday_interval_seconds,
        intraday_retention_days=settings.intraday_retention_days,
        on_snapshot_published=on_snapshot_published,
        embedded_worker=settings.embedded_worker,
        worker_lease_seconds=settings.worker_lease_seconds,
        worker_poll_seconds=settings.worker_poll_seconds,
        analysis_stage=analysis.stage(),
        valuation_assumptions=valuation_assumptions,
        intraday_history_loader_factory=reconstruction_loader_factory(
            settings.data_root, preferences, credentials
        ),
    )
    scheduler = NightlyScheduler(
        jobs,
        enabled=automation_preferences.research_enabled,
        timezone=settings.nightly_timezone,
        local_times=settings.full_refresh_times,
        reconciliation_local_time=settings.daily_reconciliation_time,
    )
    flow_diagnostics = SnapshotFlowDiagnostics(store)
    intraday_scheduler = IntradayScheduler(
        jobs,
        enabled=automation_preferences.live_enabled,
        timezone=settings.intraday_timezone,
        interval_seconds=settings.intraday_interval_seconds,
        window_start=settings.intraday_window_start,
        window_end=settings.intraday_window_end,
        weekdays=settings.intraday_weekdays,
        scope="live",
        trigger="live",
        legacy_triggers=("intraday",),
        flow_diagnostics=flow_diagnostics.status,
    )
    performance_scheduler = IntradayScheduler(
        jobs,
        enabled=automation_preferences.performance_enabled,
        timezone=settings.intraday_timezone,
        interval_seconds=settings.performance_interval_seconds,
        window_start="00:00",
        window_end="00:00",
        weekdays=(1, 2, 3, 4, 5, 6, 7),
        scope="performance",
        trigger="performance",
        performance=True,
        flow_diagnostics=flow_diagnostics.status,
    )
    alert_monitor = AlertMonitor(
        store,
        research,
        live_alerts,
        enabled=settings.alert_monitor_enabled,
        held_interval_seconds=settings.alert_held_interval_seconds,
        watchlist_interval_seconds=settings.alert_watchlist_interval_seconds,
    )
    market_universes = SectorUniverseProvider(settings.data_root)
    index_depth = IndexDepth(settings.data_root, market_prices, market_universes)
    sector_monitor = SectorMonitor(
        settings.data_root,
        store,
        watchlist,
        available=settings.sector_monitor_enabled,
        enabled=automation_preferences.research_enabled,
        prices=market_prices,
        universes=market_universes,
        index_depth=index_depth,
    )
    diagnostics_store = ManagedDiagnosticsStore(settings.data_root)
    diagnostics_monitor = DiagnosticsMonitor(
        diagnostics_store,
        settings=settings,
        store=store,
        jobs=jobs,
        assistant_database=assistant_database,
        intraday_scheduler=intraday_scheduler,
        performance_scheduler=performance_scheduler,
        scheduler=scheduler,
        alert_monitor=alert_monitor,
        sector_monitor=sector_monitor,
        watchlist=watchlist,
        preferences=preferences,
        enabled=settings.diagnostics_enabled,
        interval_seconds=settings.diagnostics_interval_seconds,
    )

    @asynccontextmanager
    async def lifespan(lifespan_app: FastAPI) -> AsyncIterator[None]:
        with storage_lock(settings.data_root):
            async with chat_tracing(settings.data_root) as tracing:
                assistant.instrumentation = tracing
                async with service_lifespan(lifespan_app):
                    yield

    @asynccontextmanager
    async def service_lifespan(lifespan_app: FastAPI) -> AsyncIterator[None]:
        def report_bootstrap_error(exc: Exception) -> None:
            if (
                type(exc) is FileNotFoundError
                and str(exc) == "no typed snapshot has been published"
            ):
                bootstrap_error = _EMPTY_STORE_BOOTSTRAP_ERROR
            else:
                bootstrap_error = format_exception_summary(exc)
            lifespan_app.state.bootstrap_error = bootstrap_error
            logger.error(
                "bootstrap failed",
                extra={
                    "error_code": derive_error_code(exc),
                    "error_type": type(exc).__name__,
                },
                exc_info=exc,
            )

        def submit_initial_analysis(run_id: str) -> None:
            try:
                try:
                    analysis.latest(lens="daily_cio_brief", snapshot_run_id=run_id)
                except FileNotFoundError:
                    if not shutdown_event.is_set():
                        analysis.submit(snapshot_run_id=run_id, trigger="snapshot")
            except ProviderRuntimeError as exc:
                if not shutdown_event.is_set():
                    logger.warning(
                        "initial analysis deferred until a provider is configured",
                        extra={"provider_error_code": exc.code},
                    )
            except Exception as exc:
                if not shutdown_event.is_set():
                    report_bootstrap_error(exc)

        sqlite_info = get_sqlite_runtime_info()
        sqlite_log = logger.info if sqlite_info.allowed else logger.warning
        sqlite_log(
            "api sqlite runtime",
            extra={
                "sqlite_version": sqlite_info.version,
                "sqlite_source_id": sqlite_info.source_id,
                "sqlite_status": sqlite_info.status,
                "sqlite_allowed": sqlite_info.allowed,
                "sqlite_reason": sqlite_info.reason,
            },
        )
        runtime_build = lifespan_app.state.build_info
        logger.info(
            "api runtime build",
            extra={
                "app_version": runtime_build.version,
                "git_commit": runtime_build.git_commit,
                "build_time": runtime_build.build_time,
            },
        )
        bootstrap_worker = None
        try:
            manifest = store.ensure_bootstrap()
            if analysis.enabled:
                worker = threading.Thread(
                    target=submit_initial_analysis,
                    args=(manifest.run_id,),
                    name="trading-max-analysis-bootstrap",
                    daemon=True,
                )
                worker.start()
                bootstrap_worker = worker
            threading.Thread(
                target=prewarm_research,
                name="trading-max-research-prewarm",
                daemon=True,
            ).start()
            if settings.dashboard_prewarm_seconds > 0:
                threading.Thread(
                    target=prewarm_dashboard,
                    name="trading-max-dashboard-prewarm",
                    daemon=True,
                ).start()
            logger.info(
                "service started",
                extra={
                    "snapshot_run_id": manifest.run_id,
                    "llm_provider": settings.llm_provider,
                    "nightly_enabled": scheduler.enabled,
                    "intraday_enabled": intraday_scheduler.enabled,
                    "performance_enabled": performance_scheduler.enabled,
                },
            )
        except Exception as exc:
            report_bootstrap_error(exc)
        scheduler.start()
        intraday_scheduler.start()
        performance_scheduler.start()
        alert_monitor.start()
        sector_monitor.start()
        oauth_login.start_cleanup()
        diagnostics_monitor.schedule_api_start(started_at=lifespan_app.state.started_at)
        diagnostics_monitor.start()

        def background_permitted() -> bool:
            current = preferences.get_assistant_preferences()
            return bool(
                current.enabled
                and current.visible
                and current.accepted_consent_revision == ASSISTANT_CONSENT_REVISION
                and current.background_briefs_enabled
            )

        brief_writer = BriefWriter(
            lifespan_app.state.assistant_readings,
            background_permitted,
            lambda: completed_publications(assistant_database),
        )
        brief_task = asyncio.create_task(brief_writer.run())
        restore_task = asyncio.create_task(lifespan_app.state.connected_ai.start())
        try:
            yield
        finally:
            shutdown_event.set()
            restore_task.cancel()
            with suppress(asyncio.CancelledError):
                await restore_task
            await lifespan_app.state.connected_ai.close()
            logger.info("service stopping")
            dashboard_prewarm_stop.set()
            worker_deadline = jobs.request_stop()
            oauth_login.request_stop(deadline=worker_deadline)
            brief_task.cancel()
            with suppress(asyncio.CancelledError):
                await brief_task
            for service in (
                diagnostics_monitor,
                scheduler,
                intraday_scheduler,
                performance_scheduler,
                alert_monitor,
                sector_monitor,
            ):
                if settings.embedded_worker:
                    service.close(timeout=max(0.0, worker_deadline - time.monotonic()))
                else:
                    service.close()
            workers_stopped = jobs.close(deadline=worker_deadline)
            if bootstrap_worker is not None:
                bootstrap_worker.join(timeout=max(0.0, worker_deadline - time.monotonic()))
                if bootstrap_worker.is_alive():
                    logger.warning("initial analysis is still finishing")
                    workers_stopped = False
            if workers_stopped:
                analysis.close()
            oauth_stopped = oauth_login.close(deadline=worker_deadline)
            assistant_database.close()
            if (
                workers_stopped
                and oauth_stopped
                and not preferences.close(deadline=worker_deadline)
            ):
                logger.warning("Settings database cleanup exceeded the shutdown deadline")

    app = FastAPI(
        title="Trading Max Portfolio API",
        version=trading_max_version,
        lifespan=lifespan,
    )
    base_openapi = app.openapi

    def openapi() -> dict[str, Any]:
        schema = base_openapi()
        components = schema["components"]["schemas"]
        if "AssistantChatRequest" not in components:
            chat = AssistantChatRequest.model_json_schema(
                ref_template="#/components/schemas/{model}"
            )
            for name, definition in chat.pop("$defs").items():
                components.setdefault(name, definition)
            components["AssistantChatRequest"] = chat
        stream_schema = (
            schema.get("paths", {})
            .get("/v1/assistant/chat", {})
            .get("post", {})
            .get("responses", {})
            .get("200", {})
            .get("content", {})
            .get("text/event-stream", {})
            .get("schema")
        )
        if isinstance(stream_schema, dict) and "anyOf" in stream_schema:
            stream_schema.pop("type", None)
        return schema

    app.openapi = openapi

    @app.exception_handler(RequestValidationError)
    async def private_validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith(
            ("/v1/settings/integrations/", "/v1/settings/llm/providers/")
        ):
            return JSONResponse(
                status_code=422,
                content={
                    "detail": [
                        {
                            "loc": item["loc"],
                            "type": item["type"],
                            "msg": "Invalid integration field",
                        }
                        for item in exc.errors()
                    ]
                },
            )
        return await request_validation_exception_handler(request, exc)

    app.state.settings = settings
    app.state.store = store
    app.state.history_reader = history_reader
    app.state.retained_history_reader = HistoryReader(store, retained=True)
    preferences.change_sink = diagnostics_monitor.enqueue_change
    app.state.settings_repository = preferences
    app.state.credential_store = credentials
    app.state.shutdown_event = shutdown_event
    app.state.oauth_login = oauth_login
    app.state.jobs = jobs
    app.state.watchlist = watchlist
    app.state.scheduler = scheduler
    app.state.intraday_scheduler = intraday_scheduler
    app.state.performance_scheduler = performance_scheduler
    app.state.cfd_imports = cfd_imports
    app.state.analysis = analysis
    app.state.alert_monitor = alert_monitor
    app.state.sector_monitor = sector_monitor
    app.state.performance = PerformanceMeter()
    app.state.diagnostics_store = diagnostics_store
    app.state.diagnostics = diagnostics_monitor
    eodhd = EodhdIndexPrices(settings.data_root)

    def eodhd_configuration() -> tuple[int, str] | None:
        integration = preferences.get_integration("eodhd")
        if integration and integration.enabled and integration.configured:
            try:
                key = credentials.get(preferences.credential_reference("eodhd"))
            except CredentialStoreError:
                return None
            if key:
                return integration.revision, key
        return None

    app.state.eodhd_prices = eodhd
    app.state.indices = IndexService(
        settings.data_root,
        store,
        sector_monitor.boards,
        market_prices,
        universes=market_universes,
        depth=index_depth,
        eodhd=eodhd,
        eodhd_configuration=eodhd_configuration,
    )
    app.state.research = research
    app.state.estimate_history = jobs.estimate_history
    app.state.security_search = security_search
    app.state.valuation_assumptions = valuation_assumptions
    app.state.security_prices = SecurityPriceHistory(
        settings.data_root, alpaca=alpaca_source, yahoo_request=market_prices.yahoo_request
    )
    app.state.market_prices = market_prices
    app.state.research_journal = ResearchJournalStore(settings.data_root)
    app.state.evidence_notices = EvidenceNoticeStore(settings.data_root)
    app.state.research_funds = FundResearchService(settings.data_root)
    app.state.valuation_drafts = ValuationDraftStore(settings.data_root)
    app.state.assistant = assistant
    app.state.assistant_readings = ReadingService(assistant, assistant_database)
    app.state.validation_secret = secrets.token_bytes(32)
    app.state.retained_lenses = SingleFlightCache(4)
    app.state.cached_dashboard = cached_dashboard
    app.state.cached_research = cached_research
    app.state.cached_research_shell = cached_research_shell
    app.state.cached_research_lens = cached_research_lens
    app.state.build_info = get_runtime_build_info()
    app.state.connected_ai = ConnectionManager(app)
    app.state.started_at = datetime.now(UTC)
    app.state.bootstrap_error = None
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Trading-Max-Filename"],
    )
    app.add_middleware(_SafeLifespanMiddleware)

    _install_request_guards(app, settings, logger)
    app.include_router(admin_router)
    app.include_router(device_sessions_router)
    app.router.dependencies.append(
        Depends(
            require_product_session if settings.require_device_sessions else require_marked_session
        )
    )
    app.include_router(system_router)
    app.include_router(settings_router)
    app.include_router(local_workspace_router)
    app.include_router(connected_ai_router)
    app.include_router(events_router)
    app.include_router(imports_router)
    app.include_router(analysis_router)
    app.include_router(operations_router)
    app.include_router(research_router)
    app.include_router(valuation_draft_router)
    app.include_router(valuation_maintenance_router)
    app.include_router(valuation_notices_router)
    app.include_router(sectors_router)
    app.include_router(indices_router)
    app.include_router(assistant_router)
    app.include_router(insights_router)
    register_route_templates(app.routes)
    return app


class _SafeLifespanMiddleware:
    """Replace raw tracebacks in ASGI lifespan failure messages with a safe fixed summary."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "lifespan":
            await self.app(scope, receive, send)
            return

        async def safe_send(message: Message) -> None:
            msg_type = message.get("type")
            if msg_type in {"lifespan.startup.failed", "lifespan.shutdown.failed"}:
                phase = "shutdown" if msg_type == "lifespan.shutdown.failed" else "startup"
                raw_text = message.get("message")
                safe_text = format_lifespan_failure_message(
                    phase, raw_text if isinstance(raw_text, str) else None
                )
                await send({"type": msg_type, "message": safe_text})
                return
            await send(message)

        await self.app(scope, receive, safe_send)


_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CFD_IMPORT_PATH = "/v1/imports/trading212/cfd"


class _RequestBodyLimit:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _WRITE_METHODS:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        path = request.url.path
        limit = 512 if path == "/v1/browser-events" else MAX_CFD_IMPORT_BYTES

        def too_large() -> Response:
            if path == "/v1/browser-events":
                return Response(status_code=413)
            if path == _CFD_IMPORT_PATH:
                return JSONResponse(
                    {
                        "detail": {
                            "code": "cfd_import_too_large",
                            "message": "the CFD CSV exceeds the 1 MB import limit",
                        }
                    },
                    status_code=413,
                )
            return JSONResponse(
                {
                    "code": "request_body_too_large",
                    "message": f"request body exceeds the {limit} byte limit",
                },
                status_code=413,
            )

        try:
            declared = int(request.headers.get("content-length", "0"))
        except ValueError:
            await JSONResponse(
                {"code": "invalid_content_length", "message": "invalid request content length"},
                status_code=400,
            )(scope, receive, send)
            return
        if declared > limit:
            await too_large()(scope, receive, send)
            return

        body: bytearray | None = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                await Response(status_code=499)(scope, receive, send)
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > limit:
                await too_large()(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break

        async def replay() -> Message:
            nonlocal body
            if body is None:
                return await receive()
            content = bytes(body)
            body = None
            return {"type": "http.request", "body": content}

        await self.app(scope, replay, send)


def _install_request_guards(
    app: FastAPI,
    settings: Settings,
    logger: logging.Logger,
) -> None:
    rate_limit_window_seconds = 60.0
    rate_limit_max_requests = 30
    rate_limit_state: dict[tuple[str, str], tuple[float, int]] = {}
    rate_limit_lock = threading.Lock()

    def deployment_request_guard(request: Request) -> JSONResponse | None:
        environment = (
            os.environ.get(
                "TRADING_MAX_ENV",
                "development",
            )
            .strip()
            .lower()
        )
        server = request.scope.get("server")
        host = ""
        try:
            host = (request.url.hostname or "").lower()
            host_is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            host_is_loopback = host == "localhost"
        if (
            environment != "production"
            and server
            and server[0] == "testserver"
            and request.headers.get("host") == "testserver"
        ):
            return None
        if not host_is_loopback or len(request.headers.getlist("host")) != 1:
            return JSONResponse(
                status_code=400,
                content={
                    "code": "loopback_host_required",
                    "message": "only loopback API requests are accepted",
                },
            )

        if environment != "production":
            return None

        origin = request.headers.get("origin")
        if origin and origin not in settings.allowed_origins:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "origin_not_allowed",
                    "message": "request origin is not allowed for this deployment",
                },
            )
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site and fetch_site not in {
            "same-origin",
            "same-site",
            "none",
        }:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "fetch_metadata_rejected",
                    "message": "cross-site write requests are not accepted",
                },
            )
        if request.method not in _WRITE_METHODS:
            return None

        if (
            request.url.path == "/v1/profile"
            or request.url.path.startswith("/v1/settings/integrations")
            or request.url.path.startswith("/v1/settings/llm/providers/")
            or request.url.path == _CFD_IMPORT_PATH
        ):
            client_host = request.client.host if request.client else "unknown"
            key = (client_host, request.url.path)
            now = time.monotonic()
            with rate_limit_lock:
                window_started, count = rate_limit_state.get(key, (now, 0))
                if now - window_started >= rate_limit_window_seconds:
                    window_started, count = now, 0
                if count >= rate_limit_max_requests:
                    return JSONResponse(
                        status_code=429,
                        headers={"Retry-After": "60"},
                        content={
                            "code": "settings_rate_limited",
                            "message": "too many Settings writes; retry later",
                        },
                    )
                rate_limit_state[key] = (window_started, count + 1)
        if request.method != "DELETE" and request.headers.get("content-length", "0") != "0":
            content_type = (
                request.headers.get(
                    "content-type",
                    "",
                )
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            cfd_csv_upload = request.url.path == _CFD_IMPORT_PATH and content_type in {
                "text/csv",
                "application/csv",
                "application/vnd.ms-excel",
            }
            if content_type != "application/json" and not cfd_csv_upload:
                return JSONResponse(
                    status_code=415,
                    content={
                        "code": "json_body_required",
                        "message": "write requests must use application/json",
                    },
                )
        return None

    app.add_middleware(_RequestBodyLimit)

    @app.middleware("http")
    async def request_guard(request: Request, call_next):
        if request.url.path == "/admin" or request.url.path.startswith("/admin/"):
            if request.method != "GET":
                return JSONResponse(
                    status_code=405,
                    headers={"Allow": "GET", "Cache-Control": "private, no-store"},
                    content=AdminErrorResponse(
                        detail=AdminErrorDetail(code="admin_method_not_allowed")
                    ).model_dump(mode="json", by_alias=True),
                )
            if has_browser_session_headers(request):
                return JSONResponse(
                    status_code=403,
                    headers={"Cache-Control": "private, no-store"},
                    content=AdminErrorResponse(
                        detail=AdminErrorDetail(code="admin_browser_access_forbidden")
                    ).model_dump(mode="json", by_alias=True),
                )
        rejected = deployment_request_guard(request)
        if rejected is not None:
            return rejected
        return await call_next(request)

    def request_route_template(request: Request) -> str:
        route = request.scope.get("route")
        route_path = getattr(route, "path", None)
        if isinstance(route_path, str):
            return route_path
        resolved = resolve_route_template(request.url.path)
        if resolved != UNMATCHED_ROUTE:
            return resolved
        for candidate_regex, candidate_path in iter_effective_routes(request.app.routes):
            if candidate_regex.match(request.url.path) is not None:
                return candidate_path
        return UNMATCHED_ROUTE

    poll_samples: dict[tuple[str, str], float] = {}
    poll_routes = frozenset(
        {
            "/health",
            "/ready",
            "/admin/v1/issues",
            "/admin/v1/state",
            "/v1/refresh-state",
            "/v1/dashboard/history",
            "/v1/jobs/{job_id}",
            "/v1/research/status",
        }
    )

    @app.middleware("http")
    async def request_logging(request: Request, call_next):
        request.state.request_id = uuid.uuid4().hex
        caller = "web" if request.headers.get("x-trading-max-caller") == "web" else "direct"
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            request.app.state.performance.record(
                request_route_template(request), 500, (time.perf_counter() - started) * 1000
            )
            logger.exception(
                "request failed",
                extra={
                    "request_id": request.state.request_id,
                    "caller": caller,
                    "method": request.method,
                    "route": request_route_template(request),
                    "duration_ms": round(
                        (time.perf_counter() - started) * 1000,
                        2,
                    ),
                },
            )
            raise
        duration_ms = round(
            (time.perf_counter() - started) * 1000,
            2,
        )
        route = request_route_template(request)
        request.app.state.performance.record(route, response.status_code, duration_ms)
        level = logging.INFO
        if response.status_code >= 500:
            level = logging.ERROR
        elif response.status_code >= 400:
            level = logging.WARNING
        elif route == "/v1/browser-events":
            level = logging.DEBUG
        elif route in poll_routes and duration_ms < 1000:
            key = (route, caller)
            if started < poll_samples.get(key, 0):
                level = logging.DEBUG
            else:
                poll_samples[key] = started + 900
        logger.log(
            level,
            "request completed",
            extra={
                "request_id": request.state.request_id,
                "caller": caller,
                "method": request.method,
                "route": route,
                "status": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        response.headers["x-request-id"] = request.state.request_id
        return response
