"""Factories for the typed worker stage registry."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from threading import Event

from trading_max.analytics.intraday import DEFAULT_INTRADAY_RETENTION_DAYS
from trading_max.analytics.lookthrough import LookthroughService
from trading_max.infrastructure import (
    ContentAddressedArtifactStore,
    SnapshotStore,
    StoredSnapshot,
)
from trading_max.research.disclosures import ResearchEvidenceProvider
from trading_max.research.estimate_history import EstimateHistory
from trading_max.research.fundamentals import YFinanceResearchService
from trading_max.research.market import MarketResearchService

from .account_review_stages import AccountReviewStage
from .account_stages import (
    AccountCapitalRecoveryStage,
    AccountDilutedCostStage,
    AccountPolicyStage,
    AccountSnapshotStage,
)
from .broker_stages import BrokerSyncStage
from .broker_sync import Trading212BrokerSync
from .cfd_stages import CfdAccountStage
from .decision_stages import AccountDecisionStage
from .etf_depth_stage import ETFDepthStage
from .event_stages import MacroCalendarStage, SecurityNewsStage
from .lookthrough_stages import PortfolioLookthroughStage
from .nav_stages import AccountDayAttributionStage, AccountIntradayNavStage, AccountNavStage
from .performance_stages import AccountPerformanceStage
from .reference_stages import SecurityMasterEnrichmentStage
from .research_stages import (
    AdrArtifactStage,
    AnalystArtifactStage,
    EarningsArtifactStage,
    FinancialsArtifactStage,
    FundamentalsArtifactStage,
    FundPriceStage,
    MarketSnapshotStage,
    OptionsArtifactStage,
    TechnicalArtifactStage,
    TypedPublishSnapshotStage,
    ValuationArtifactStage,
)
from .stages import StageRegistry
from .taxonomy_stages import RawTaxonomyCatalogProvider, TaxonomyArtifactStage


class TypedWorkerRuntime:
    """Build a process-local registry with no shell or filesystem discovery."""

    def __init__(
        self,
        state_root: Path,
        *,
        on_snapshot_published: Callable[[StoredSnapshot, str], None] | None = None,
        market_service: MarketResearchService | None = None,
        assistant_enabled: Callable[[], bool] = lambda: False,
        research_service: YFinanceResearchService | None = None,
        lookthrough_service: LookthroughService | None = None,
        taxonomy_provider: RawTaxonomyCatalogProvider | None = None,
        valuation_assumptions=None,
        intraday_interval_seconds: int = 600,
        intraday_retention_days: int = DEFAULT_INTRADAY_RETENTION_DAYS,
        extra_stages: Iterable[object] = (),
        intraday_history_loader_factory=None,
        broker_profiles_loader=None,
        recompute_broker_profiles_loader=None,
        broker_account_fingerprints_loader=None,
        broker_sync: Trading212BrokerSync | None = None,
        stop_event: Event | None = None,
        estimate_history: EstimateHistory | None = None,
    ) -> None:
        self.state_root = state_root.expanduser().resolve()
        self.on_snapshot_published = on_snapshot_published
        self.assistant_enabled = assistant_enabled
        self.market_service = market_service or MarketResearchService(
            assistant_enabled=assistant_enabled
        )
        self.research_service = research_service or YFinanceResearchService(
            evidence_loader=ResearchEvidenceProvider(
                self.state_root / "research-cache" / "disclosures",
                news_request=self.market_service.prices.yahoo_request,
            )
        )
        self.lookthrough_service = lookthrough_service
        self.taxonomy_provider = taxonomy_provider or RawTaxonomyCatalogProvider(self.state_root)
        self.valuation_assumptions = valuation_assumptions
        self.intraday_interval_seconds = intraday_interval_seconds
        self.intraday_retention_days = intraday_retention_days
        self.intraday_history_loader_factory = intraday_history_loader_factory
        self.broker_profiles_loader = broker_profiles_loader
        self.recompute_broker_profiles_loader = recompute_broker_profiles_loader
        self.broker_account_fingerprints_loader = broker_account_fingerprints_loader
        self.broker_sync = broker_sync
        self.stop_event = stop_event
        self.extra_stages = tuple(extra_stages)
        self.estimate_history = estimate_history
        self.artifacts = ContentAddressedArtifactStore(self.state_root / "artifacts")
        self.snapshots = SnapshotStore(self.state_root)

    def registry(self) -> StageRegistry:
        return StageRegistry(
            [
                BrokerSyncStage(
                    self.state_root,
                    self.artifacts,
                    sync=self.broker_sync,
                    stop_event=self.stop_event,
                    profiles_loader=self.broker_profiles_loader,
                    account_fingerprints_loader=self.broker_account_fingerprints_loader,
                ),
                AccountSnapshotStage(
                    self.state_root,
                    self.artifacts,
                    profiles_loader=(
                        self.recompute_broker_profiles_loader or self.broker_profiles_loader
                    ),
                ),
                AccountIntradayNavStage(
                    self.artifacts,
                    self.snapshots,
                    interval_seconds=self.intraday_interval_seconds,
                    retention_days=self.intraday_retention_days,
                    state_root=self.state_root,
                    history_loader_factory=self.intraday_history_loader_factory,
                ),
                AccountDayAttributionStage(
                    self.artifacts, self.snapshots, state_root=self.state_root
                ),
                SecurityMasterEnrichmentStage(self.state_root, self.artifacts),
                PortfolioLookthroughStage(
                    self.state_root,
                    self.artifacts,
                    self.lookthrough_service,
                ),
                AccountDilutedCostStage(self.state_root, self.artifacts),
                AccountPolicyStage(self.state_root, self.artifacts),
                AccountCapitalRecoveryStage(self.state_root, self.artifacts),
                AccountNavStage(
                    self.artifacts,
                    self.snapshots,
                    self.state_root,
                ),
                CfdAccountStage(self.state_root, self.artifacts),
                AccountPerformanceStage(self.artifacts, self.snapshots),
                AccountReviewStage(self.state_root, self.artifacts),
                AccountDecisionStage(self.state_root, self.artifacts),
                MarketSnapshotStage(self.artifacts, self.market_service, self.snapshots),
                FundPriceStage(self.artifacts),
                TaxonomyArtifactStage(self.artifacts, self.taxonomy_provider),
                TechnicalArtifactStage(self.artifacts),
                OptionsArtifactStage(self.artifacts),
                AdrArtifactStage(self.artifacts),
                FundamentalsArtifactStage(self.artifacts, self.research_service),
                FinancialsArtifactStage(self.artifacts, self.research_service),
                AnalystArtifactStage(self.artifacts, self.research_service),
                ValuationArtifactStage(
                    self.artifacts,
                    self.snapshots,
                    fx_loader=self.research_service.fx_loader,
                    assumptions_store=self.valuation_assumptions,
                    state_root=self.state_root,
                ),
                EarningsArtifactStage(self.artifacts, self.research_service),
                MacroCalendarStage(self.artifacts, self.snapshots),
                SecurityNewsStage(
                    self.artifacts, self.snapshots, self.market_service, self.assistant_enabled
                ),
                ETFDepthStage(self.state_root, self.artifacts, self.snapshots),
                TypedPublishSnapshotStage(
                    self.artifacts,
                    self.snapshots,
                    self.on_snapshot_published,
                    estimate_history=self.estimate_history,
                ),
                *self.extra_stages,
            ]
        )


__all__ = ["TypedWorkerRuntime"]
