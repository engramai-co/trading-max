"""Versioned security research modules."""

from .taxonomy import (
    UNCLASSIFIED_THEME_ID,
    GrowingTaxonomy,
    TaxonomyApplyResult,
    TaxonomyAssignmentRecord,
    TaxonomyCatalog,
    TaxonomyTheme,
    TaxonomyWorkflowDecision,
    TaxonomyWorkflowEngine,
    TaxonomyWorkflowJudgment,
)
from .technical import (
    ADR_CONFIG,
    MarketDataError,
    OptionsResearchArtifact,
    TechnicalResearchArtifact,
    analyze_options,
    analyze_ticker,
    history,
)

__all__ = [
    "ADR_CONFIG",
    "UNCLASSIFIED_THEME_ID",
    "GrowingTaxonomy",
    "MarketDataError",
    "OptionsResearchArtifact",
    "TaxonomyApplyResult",
    "TaxonomyAssignmentRecord",
    "TaxonomyCatalog",
    "TaxonomyTheme",
    "TaxonomyWorkflowDecision",
    "TaxonomyWorkflowEngine",
    "TaxonomyWorkflowJudgment",
    "TechnicalResearchArtifact",
    "analyze_options",
    "analyze_ticker",
    "history",
]
from .market import MarketResearchService, OptionsResearchBatch, TechnicalResearchBatch

__all__ += [
    "MarketResearchService",
    "OptionsResearchBatch",
    "TechnicalResearchBatch",
]
