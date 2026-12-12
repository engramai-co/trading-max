from __future__ import annotations

from pathlib import Path

from trading_max.analytics.lookthrough import (
    FundHolding,
    FundSnapshot,
    LookthroughService,
)
from trading_max.application import StageContext
from trading_max.application.lookthrough_stages import PortfolioLookthroughStage
from trading_max.infrastructure import ContentAddressedArtifactStore
from trading_max.reference import (
    CatalogSecurityMaster,
    SecurityEntityRecord,
    SecurityMasterCatalog,
    classification_for_code,
)


def _master_with_funds(*tickers: str) -> CatalogSecurityMaster:
    return CatalogSecurityMaster(
        SecurityMasterCatalog(
            records=[
                SecurityEntityRecord(
                    entity_id=f"fund:{ticker.lower()}",
                    canonical_ticker=ticker,
                    entity_name=ticker,
                    security_type="ETF",
                    ticker_aliases=[ticker],
                    source="test-profile",
                )
                for ticker in tickers
            ]
        )
    )


def test_issuer_failure_isolated_and_partial_weights_survive_typed_lookthrough():
    observed = []

    class Provider:
        def fetch_security(self, security):
            observed.append((security.ticker, security.isin))
            if security.ticker == "DOWN":
                raise TimeoutError("issuer unavailable")
            return FundSnapshot(
                ticker="LIVE",
                fund_isin="IE0000000001",
                as_of="2026-09-22",
                unweighted_holdings_count=2,
                holdings=[FundHolding(ticker="FIX", name="Synthetic company", weight_pct=100)],
            )

    result = LookthroughService(Provider(), _master_with_funds("DOWN", "LIVE")).run(
        {
            "invest": {
                "investments_value_gbp": 100,
                "positions": [
                    {"ticker": "DOWN", "isin": "IE0000000002", "current_value_gbp": 40},
                    {"ticker": "LIVE", "isin": "IE0000000001", "current_value_gbp": 60},
                ],
            },
        }
    )
    assert observed == [("DOWN", "IE0000000002"), ("LIVE", "IE0000000001")]
    assert result["lookthroughCoveragePct"] == 0.6
    sources = {row["ticker"]: row for row in result["sources"]}
    assert sources["DOWN"]["status"] == "unavailable"
    assert sources["LIVE"]["status"] == "verified"
    assert sources["LIVE"]["unweightedHoldingsCount"] == 2
    assert any("issuer omits weights" in warning for warning in result["warnings"])


def test_same_ticker_with_different_fund_isins_does_not_merge_portfolios():
    class Provider:
        def fetch_security(self, security):
            first = security.isin == "IE0000000001"
            return FundSnapshot(
                ticker=security.ticker,
                fund_isin=security.isin,
                as_of="2026-09-22",
                holdings=[
                    FundHolding(
                        isin="US0000000001" if first else "US0000000002",
                        ticker="ALPHA" if first else "BETA",
                        name="Synthetic Alpha" if first else "Synthetic Beta",
                        weight_pct=100,
                    )
                ],
            )

    result = LookthroughService(Provider(), _master_with_funds("DUPE")).run(
        {
            "invest": {
                "positions": [
                    {"ticker": "DUPE", "isin": "IE0000000001", "current_value_gbp": 30},
                    {"ticker": "DUPE", "isin": "IE0000000002", "current_value_gbp": 70},
                ],
            }
        }
    )
    assert {row["isin"]: row["positionValueGbp"] for row in result["sources"]} == {
        "IE0000000001": 30,
        "IE0000000002": 70,
    }
    assert {row["isin"]: row["valueGbp"] for row in result["positions"]} == {
        "US0000000001": 30,
        "US0000000002": 70,
    }


class _FixtureProvider:
    def fetch(self, ticker: str) -> FundSnapshot | None:
        if ticker != "XUSE":
            return None
        return FundSnapshot(
            ticker="XUSE",
            as_of="2026-08-07",
            holdings=[
                FundHolding(
                    isin="US0378331005",
                    ticker="AAPL",
                    name="Apple Inc.",
                    country="United States",
                    industry="Information Technology",
                    weight_pct=50,
                ),
                FundHolding(
                    isin="US67066G1040",
                    ticker="NVDA",
                    name="NVIDIA Corp.",
                    country="United States",
                    industry="Information Technology",
                    weight_pct=50,
                ),
            ],
            country_weights={"United States": 100},
            industry_weights={"Information Technology": 100},
            source_url="https://example.test/xuse",
        )


def test_lookthrough_merges_direct_and_fund_exposure() -> None:
    service = LookthroughService(_FixtureProvider(), _master_with_funds("XUSE"))
    accounts = {
        "invest": {
            "fetched_at": "2026-08-07T20:00:00Z",
            "total_value_gbp": 100,
            "cash_gbp": 10,
            "investments_value_gbp": 90,
            "positions": [
                {
                    "ticker": "BE",
                    "name": "Bloom Energy",
                    "isin": "US0937121079",
                    "current_value_gbp": 50,
                },
                {
                    "ticker": "XUSE",
                    "name": "World ex-USA",
                    "isin": "IE000R4ZNTN3",
                    "current_value_gbp": 40,
                },
            ],
        },
        "isa": {
            "fetched_at": "2026-08-07T20:00:00Z",
            "total_value_gbp": 0,
            "cash_gbp": 0,
            "investments_value_gbp": 0,
            "positions": [],
        },
    }

    result = service.run(accounts)

    assert result["investedValueGbp"] == 90.0
    assert result["directValueGbp"] == 50.0
    assert result["etfValueGbp"] == 40.0
    assert result["lookthroughCoveragePct"] == 1.0
    by_ticker = {row["ticker"]: row for row in result["positions"]}
    assert by_ticker["BE"]["directValueGbp"] == 50.0
    assert by_ticker["AAPL"]["indirectValueGbp"] == 20.0
    assert by_ticker["NVDA"]["indirectValueGbp"] == 20.0
    assert result["countryAllocation"][0]["country"] == "United States"
    assert result["schemaVersion"] == 5
    assert result["gicsCoveragePct"] == 0.0
    assert result["gicsPendingValueGbp"] == 90.0
    assert result["gicsNotApplicableValueGbp"] == 0.0
    assert result["gicsSubIndustryAllocation"] == [
        {
            "subIndustryCode": None,
            "subIndustry": "Pending classification",
            "valueGbp": 90.0,
            "allocationPct": 1.0,
            "isNonGics": True,
            "classificationStatus": "pending-identity",
        }
    ]


def test_lookthrough_reports_missing_fund_source_without_fabricating_coverage() -> None:
    service = LookthroughService(
        lambda _ticker: None,
        _master_with_funds("XUSE"),
    )
    accounts = {
        "invest": {
            "total_value_gbp": 100,
            "cash_gbp": 0,
            "investments_value_gbp": 100,
            "positions": [
                {
                    "ticker": "XUSE",
                    "name": "World ex-USA",
                    "isin": "IE000R4ZNTN3",
                    "current_value_gbp": 100,
                }
            ],
        },
        "isa": {
            "total_value_gbp": 0,
            "cash_gbp": 0,
            "investments_value_gbp": 0,
            "positions": [],
        },
    }

    result = service.run(accounts)

    assert result["lookthroughCoveragePct"] == 0.0
    assert result["warnings"]
    assert result["positions"][0]["ticker"] == "XUSE"
    assert result["positions"][0]["gicsStatus"] == "not-applicable"
    assert result["gicsEligibleValueGbp"] == 0.0
    assert result["gicsNotApplicableValueGbp"] == 100.0
    assert result["sources"] == [
        {
            "ticker": "XUSE",
            "status": "unavailable",
            "isin": "IE000R4ZNTN3",
            "asOf": "",
            "sourceUrl": "",
            "issuer": "",
            "holdingsCount": 0,
            "weightTotalPct": 0.0,
            "positionValueGbp": 100.0,
        }
    ]
    assert result["fundPositions"] == [{"ticker": "XUSE", "isin": "IE000R4ZNTN3"}]


def test_fund_holdings_only_treat_confirmed_company_instruments_as_equity() -> None:
    assert FundHolding(
        isin="US0378331005",
        name="Apple Inc",
        weight_pct=1,
        asset_class="Common Stock",
    ).is_equity
    assert (
        FundHolding(
            isin="US74347G3747",
            name="ProShares Treasury ETF",
            weight_pct=1,
            asset_class="Exchange Traded Fund",
        ).is_equity
        is False
    )
    assert (
        FundHolding(
            isin="US912810TM09",
            name="US Treasury",
            weight_pct=1,
            asset_class="Fixed Income",
        ).is_equity
        is False
    )


def test_lookthrough_sums_the_same_etf_across_accounts() -> None:
    service = LookthroughService(_FixtureProvider(), _master_with_funds("XUSE"))
    accounts = {
        "invest": {
            "investments_value_gbp": 40,
            "cash_gbp": 0,
            "positions": [
                {
                    "ticker": "XUSE",
                    "isin": "IE000R4ZNTN3",
                    "current_value_gbp": 25,
                }
            ],
        },
        "isa": {
            "investments_value_gbp": 15,
            "cash_gbp": 0,
            "positions": [
                {
                    "ticker": "XUSE",
                    "isin": "IE000R4ZNTN3",
                    "current_value_gbp": 15,
                }
            ],
        },
    }

    result = service.run(accounts)

    assert result["etfValueGbp"] == 40.0
    assert result["positions"][0]["valueGbp"] == 20.0
    assert result["positions"][1]["valueGbp"] == 20.0


def test_lookthrough_merges_alphabet_share_classes_as_company_exposure() -> None:
    alphabet_fund = FundSnapshot(
        ticker="XUSE",
        as_of="2026-08-07",
        holdings=[
            FundHolding(
                isin="US02079K3059",
                ticker="GOOGL",
                name="Alphabet Inc. Class A",
                country="United States",
                industry="Communication Services",
                weight_pct=40,
            ),
            FundHolding(
                isin="US02079K1079",
                ticker="GOOG",
                name="Alphabet Inc. Class C",
                country="United States",
                industry="Communication Services",
                weight_pct=60,
            ),
        ],
        country_weights={"United States": 100},
        industry_weights={"Communication Services": 100},
    )
    service = LookthroughService(
        lambda _ticker: alphabet_fund,
        CatalogSecurityMaster(
            SecurityMasterCatalog(
                records=[
                    SecurityEntityRecord(
                        entity_id="fund:xuse",
                        canonical_ticker="XUSE",
                        entity_name="World ex-USA",
                        security_type="ETF",
                        ticker_aliases=["XUSE"],
                        isins=["IE000R4ZNTN3"],
                        source="test-profile",
                    ),
                    SecurityEntityRecord(
                        entity_id="issuer:alphabet-inc",
                        canonical_ticker="GOOG",
                        entity_name="Alphabet Inc.",
                        country_of_risk="United States",
                        ticker_aliases=["GOOG", "GOOGL"],
                        name_aliases=[
                            "Alphabet Inc.",
                            "Alphabet Inc. Class A",
                            "Alphabet Inc. Class C",
                        ],
                        isins=["US02079K1079", "US02079K3059"],
                        gics=classification_for_code(
                            "50203010",
                            source="test-profile",
                        ),
                        source="test-profile",
                    ),
                ]
            )
        ),
    )
    accounts = {
        "invest": {
            "investments_value_gbp": 20,
            "cash_gbp": 0,
            "positions": [
                {
                    "ticker": "GOOGL",
                    "name": "Alphabet Inc. Class A",
                    "isin": "US02079K3059",
                    "current_value_gbp": 20,
                }
            ],
        },
        "isa": {
            "investments_value_gbp": 30,
            "cash_gbp": 0,
            "positions": [
                {
                    "ticker": "XUSE",
                    "isin": "IE000R4ZNTN3",
                    "current_value_gbp": 30,
                }
            ],
        },
    }

    result = service.run(accounts)

    assert result["underlyingCount"] == 1
    assert len(result["positions"]) == 1
    alphabet = result["positions"][0]
    assert alphabet["entityId"] == "issuer:alphabet-inc"
    assert alphabet["isin"] is None
    assert alphabet["ticker"] == "GOOG"
    assert alphabet["name"] == "Alphabet Inc."
    assert alphabet["country"] == "United States"
    assert alphabet["valueGbp"] == 50.0
    assert alphabet["allocationPct"] == 1.0
    assert alphabet["directValueGbp"] == 20.0
    assert alphabet["indirectValueGbp"] == 30.0
    assert alphabet["resolutionMethod"] in {"isin", "ticker"}
    assert alphabet["resolutionConfidence"] == 1.0
    assert alphabet["gics"]["subIndustryCode"] == "50203010"
    assert alphabet["etfContributors"] == [{"ticker": "XUSE", "valueGbp": 30.0}]
    assert result["gicsCoveragePct"] == 1.0
    assert result["gicsSubIndustryAllocation"] == [
        {
            "subIndustryCode": "50203010",
            "subIndustry": "Interactive Media & Services",
            "valueGbp": 50.0,
            "allocationPct": 1.0,
            "isNonGics": False,
            "classificationStatus": "classified",
        }
    ]


def test_lookthrough_classifies_constituents_when_issuer_omits_breakdown() -> None:
    fund = FundSnapshot(
        ticker="NQGB",
        as_of="2026-11-11",
        holdings=[
            FundHolding(isin="US0000000011", name="Synthetic Chips Inc.", weight_pct=60),
            FundHolding(isin="NL0000000012", name="Synthetic Grid N.V.", weight_pct=30),
            FundHolding(isin="US0000000013", name="Synthetic Unknown Corp.", weight_pct=8),
            FundHolding(
                name="Cash and/or Derivatives",
                asset_class="Cash & derivatives",
                weight_pct=2,
            ),
        ],
    )
    service = LookthroughService(
        lambda _ticker: fund,
        CatalogSecurityMaster(
            SecurityMasterCatalog(
                records=[
                    SecurityEntityRecord(
                        entity_id="fund:nqgb",
                        canonical_ticker="NQGB",
                        entity_name="Synthetic Nasdaq fund",
                        security_type="ETF",
                        ticker_aliases=["NQGB"],
                        isins=["IE0000000099"],
                        source="test-profile",
                    ),
                    SecurityEntityRecord(
                        entity_id="issuer:synthetic-chips",
                        canonical_ticker="SCHP",
                        entity_name="Synthetic Chips Inc.",
                        country_of_risk="United States",
                        ticker_aliases=["SCHP"],
                        isins=["US0000000011"],
                        gics=classification_for_code("45301020", source="test-profile"),
                        source="test-profile",
                    ),
                    SecurityEntityRecord(
                        entity_id="issuer:synthetic-grid",
                        canonical_ticker="SGRD",
                        entity_name="Synthetic Grid N.V.",
                        country_of_risk="Netherlands",
                        ticker_aliases=["SGRD"],
                        isins=["NL0000000012"],
                        gics=classification_for_code("20104010", source="test-profile"),
                        source="test-profile",
                    ),
                ]
            )
        ),
    )
    accounts = {
        "invest": {"investments_value_gbp": 0, "cash_gbp": 0, "positions": []},
        "isa": {
            "investments_value_gbp": 100,
            "cash_gbp": 0,
            "positions": [
                {"ticker": "NQGB", "isin": "IE0000000099", "current_value_gbp": 100},
            ],
        },
    }

    result = service.run(accounts)

    countries = {row["country"]: row["valueGbp"] for row in result["countryAllocation"]}
    industries = {row["industry"]: row["valueGbp"] for row in result["industryAllocation"]}
    assert countries == {"United States": 68.0, "Netherlands": 30.0, "Cash & derivatives": 2.0}
    assert industries == {
        "Information Technology": 60.0,
        "Industrials": 30.0,
        "Unclassified": 8.0,
        "Cash & derivatives": 2.0,
    }
    assert [row["isNonIndustry"] for row in result["industryAllocation"]] == [
        False,
        False,
        True,
        False,
    ]


def test_lookthrough_keeps_issuer_breakdown_and_constituent_labels() -> None:
    fund = FundSnapshot(
        ticker="NQGB",
        as_of="2026-11-11",
        holdings=[
            FundHolding(
                isin="US0000000011",
                name="Synthetic Chips Inc.",
                country="Ireland",
                weight_pct=100,
            ),
        ],
        industry_weights={"Health Care": 100},
    )
    service = LookthroughService(
        lambda _ticker: fund,
        CatalogSecurityMaster(
            SecurityMasterCatalog(
                records=[
                    SecurityEntityRecord(
                        entity_id="fund:nqgb",
                        canonical_ticker="NQGB",
                        entity_name="Synthetic Nasdaq fund",
                        security_type="ETF",
                        ticker_aliases=["NQGB"],
                        isins=["IE0000000099"],
                        source="test-profile",
                    ),
                    SecurityEntityRecord(
                        entity_id="issuer:synthetic-chips",
                        canonical_ticker="SCHP",
                        entity_name="Synthetic Chips Inc.",
                        country_of_risk="United States",
                        ticker_aliases=["SCHP"],
                        isins=["US0000000011"],
                        gics=classification_for_code("45301020", source="test-profile"),
                        source="test-profile",
                    ),
                ]
            )
        ),
    )
    accounts = {
        "invest": {"investments_value_gbp": 0, "cash_gbp": 0, "positions": []},
        "isa": {
            "investments_value_gbp": 50,
            "cash_gbp": 0,
            "positions": [
                {"ticker": "NQGB", "isin": "IE0000000099", "current_value_gbp": 50},
            ],
        },
    }

    result = service.run(accounts)

    assert [(row["country"], row["valueGbp"]) for row in result["countryAllocation"]] == [
        ("Ireland", 50.0)
    ]
    assert [(row["industry"], row["valueGbp"]) for row in result["industryAllocation"]] == [
        ("Health Care", 50.0)
    ]


def _synthetic_semis_master() -> CatalogSecurityMaster:
    return CatalogSecurityMaster(
        SecurityMasterCatalog(
            records=[
                SecurityEntityRecord(
                    entity_id="fund:nqgb",
                    canonical_ticker="NQGB",
                    entity_name="Synthetic semiconductor fund",
                    security_type="ETF",
                    ticker_aliases=["NQGB"],
                    isins=["IE0000000099"],
                    source="test-profile",
                ),
                SecurityEntityRecord(
                    entity_id="issuer:synthetic-memory",
                    canonical_ticker="SMEM",
                    entity_name="Synthetic Memory Inc.",
                    country_of_risk="South Korea",
                    ticker_aliases=["SMEM"],
                    isins=["US0000000021"],
                    gics=classification_for_code("45301020", source="test-profile"),
                    source="test-profile",
                ),
            ]
        )
    )


def _one_fund_accounts(value: float) -> dict:
    return {
        "invest": {"investments_value_gbp": 0, "cash_gbp": 0, "positions": []},
        "isa": {
            "investments_value_gbp": value,
            "cash_gbp": 0,
            "positions": [
                {"ticker": "NQGB", "isin": "IE0000000099", "current_value_gbp": value},
            ],
        },
    }


def test_lookthrough_fills_constituents_the_issuer_left_unlabelled() -> None:
    fund = FundSnapshot(
        ticker="NQGB",
        as_of="2026-11-12",
        holdings=[
            FundHolding(
                isin="US0000000011",
                name="Synthetic Chips Inc.",
                country="United States",
                industry="Information Technology",
                weight_pct=90,
            ),
            FundHolding(
                isin="US0000000021",
                name="Synthetic Memory Inc.",
                country="South Korea",
                weight_pct=9.98,
            ),
            FundHolding(name="Other/Cash", asset_class="Cash", weight_pct=0.02),
        ],
        country_weights={"United States": 90, "South Korea": 9.98, "Cash & derivatives": 0.02},
        industry_weights={
            "Information Technology": 90,
            "Unclassified": 9.98,
            "Cash & derivatives": 0.02,
        },
    )
    service = LookthroughService(lambda _ticker: fund, _synthetic_semis_master())

    result = service.run(_one_fund_accounts(100))

    industries = {row["industry"]: row["valueGbp"] for row in result["industryAllocation"]}
    assert industries == {"Information Technology": 99.98, "Cash & derivatives": 0.02}
    countries = {row["country"]: row["valueGbp"] for row in result["countryAllocation"]}
    assert countries == {"United States": 90.0, "South Korea": 9.98, "Cash & derivatives": 0.02}


def test_lookthrough_keeps_an_issuer_unclassified_bucket_it_cannot_explain() -> None:
    fund = FundSnapshot(
        ticker="NQGB",
        as_of="2026-11-12",
        holdings=[
            FundHolding(
                isin="US0000000021",
                name="Synthetic Memory Inc.",
                country="South Korea",
                industry="Information Technology",
                weight_pct=100,
            ),
        ],
        industry_weights={"Information Technology": 95, "Unclassified": 5},
    )
    service = LookthroughService(lambda _ticker: fund, _synthetic_semis_master())

    result = service.run(_one_fund_accounts(100))

    industries = {row["industry"]: row["valueGbp"] for row in result["industryAllocation"]}
    assert industries == {"Information Technology": 95.0, "Unclassified": 5.0}


def test_lookthrough_keeps_partial_fund_as_unverified_direct_exposure() -> None:
    partial = FundSnapshot(
        ticker="XUSE",
        as_of="2026-08-07",
        holdings=[
            FundHolding(
                ticker="AAPL",
                name="Apple Inc.",
                country="United States",
                industry="Information Technology",
                weight_pct=40,
            )
        ],
    )
    service = LookthroughService(
        lambda _ticker: partial,
        _master_with_funds("XUSE"),
    )
    accounts = {
        "invest": {
            "investments_value_gbp": 100,
            "cash_gbp": 0,
            "positions": [
                {
                    "ticker": "XUSE",
                    "isin": "IE000R4ZNTN3",
                    "current_value_gbp": 100,
                }
            ],
        },
        "isa": {"investments_value_gbp": 0, "cash_gbp": 0, "positions": []},
    }

    result = service.run(accounts)

    assert result["lookthroughCoveragePct"] == 0.0
    assert result["positions"][0]["ticker"] == "XUSE"
    assert result["positions"][0]["directValueGbp"] == 100.0
    assert result["sources"] == []
    assert result["fundPositions"] == [{"ticker": "XUSE", "isin": "IE000R4ZNTN3"}]


def test_lookthrough_stage_reads_account_artifacts_and_publishes_dependencies(
    tmp_path: Path,
) -> None:
    artifacts = ContentAddressedArtifactStore(tmp_path / "artifacts")
    invest = artifacts.put_json(
        key="account/invest.json",
        payload={
            "fetched_at": "2026-08-07T20:00:00Z",
            "investments_value_gbp": 90,
            "cash_gbp": 10,
            "positions": [
                {
                    "ticker": "BE",
                    "name": "Bloom Energy",
                    "isin": "US0937121079",
                    "current_value_gbp": 50,
                },
                {
                    "ticker": "XUSE",
                    "name": "World ex-USA",
                    "isin": "IE000R4ZNTN3",
                    "current_value_gbp": 40,
                },
            ],
        },
        kind="account",
        producer_version="accounts-v1",
    )
    isa = artifacts.put_json(
        key="account/isa.json",
        payload={
            "fetched_at": "2026-08-07T20:00:00Z",
            "investments_value_gbp": 0,
            "cash_gbp": 0,
            "positions": [],
        },
        kind="account",
        producer_version="accounts-v1",
    )

    stage = PortfolioLookthroughStage(
        tmp_path,
        artifacts,
        LookthroughService(_FixtureProvider(), _master_with_funds("XUSE")),
    )
    result = stage.run(
        StageContext(
            job_id="lookthrough-test",
            scope="accounts",
            upstream_artifact_ids=(
                invest.ref.artifact_id,
                isa.ref.artifact_id,
            ),
        )
    )

    refs = {ref.key: ref for ref in result.artifacts}
    summary = artifacts.get_json(refs["account/etf_summary.json"].artifact_id)
    assert summary.payload["funds"][0]["isin"] == "IE000R4ZNTN3"
    assert "holdings" not in summary.payload["funds"][0]
    assert "account/etf_holdings/IE000R4ZNTN3.json" in refs
    assert "account/etfs/IE000R4ZNTN3.json" in refs
    stored = artifacts.get_json(refs["account/lookthrough_metrics.json"].artifact_id)
    assert stored.ref.key == "account/lookthrough_metrics.json"
    assert stored.ref.dependency_artifact_ids == [
        invest.ref.artifact_id,
        isa.ref.artifact_id,
    ]
    assert stored.payload["lookthroughCoveragePct"] == 1.0


def test_lookthrough_allows_cash_only_funded_account_and_keeps_holding_paths_intact() -> None:
    published_etfs = []
    cash_only = LookthroughService(_FixtureProvider(), _master_with_funds()).run(
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 40.0,
                "cash_gbp": 40.0,
                "investments_value_gbp": 0.0,
                "positions": [],
            }
        },
        publish_etfs=lambda exposure, as_of: published_etfs.append((exposure, as_of)),
    )
    assert cash_only["available"] is True
    assert cash_only["investedValueGbp"] == 0.0
    assert cash_only["cashValueGbp"] == 40.0
    assert cash_only["positions"] == []
    assert cash_only["underlyingCount"] == 0
    assert cash_only["lookthroughCoveragePct"] == 0.0
    assert cash_only["gicsPortfolioCoveragePct"] == 0.0
    assert len(published_etfs) == 1

    positive_holding_negative_cash = LookthroughService(
        _FixtureProvider(), _master_with_funds()
    ).run(
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 99.99,
                "cash_gbp": -0.01,
                "investments_value_gbp": 100.0,
                "positions": [
                    {
                        "ticker": "BE",
                        "name": "Bloom Energy",
                        "isin": "US0937121079",
                        "current_value_gbp": 100.0,
                    }
                ],
            }
        }
    )
    assert positive_holding_negative_cash["investedValueGbp"] == 100.0
    assert positive_holding_negative_cash["cashValueGbp"] == -0.01
    assert positive_holding_negative_cash["lookthroughCoveragePct"] == 1.0

    from decimal import Decimal

    import pytest

    for zero_value in ("0", "0.00", Decimal("0"), Decimal("-0.00")):
        ok_result = LookthroughService(_FixtureProvider(), _master_with_funds()).run(
            {
                "invest": {
                    "fetched_at": "2026-11-05T16:00:00Z",
                    "total_value_gbp": 40.0,
                    "cash_gbp": 40.0,
                    "investments_value_gbp": zero_value,
                    "positions": [],
                }
            }
        )
        assert ok_result["available"] is True
        assert ok_result["investedValueGbp"] == 0.0
        assert ok_result["cashValueGbp"] == 40.0

    for rejected_accounts in (
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 0.0,
                "cash_gbp": 0.0,
                "investments_value_gbp": 0.0,
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": None,
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": "N/A",
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": "",
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": False,
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": "NaN",
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": "Infinity",
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 99.99,
                "cash_gbp": 100.0,
                "investments_value_gbp": -0.01,
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": "-1e-400",
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": "1e-400",
                "positions": [],
            }
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": 0,
                "positions": [],
            },
            "isa": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 0.0,
                "cash_gbp": 0.0,
                "positions": [],
            },
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.0,
                "cash_gbp": 100.0,
                "investments_value_gbp": 0,
                "positions": [],
            },
            "isa": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 0.0,
                "cash_gbp": 0.0,
                "investments_value_gbp": "-1e-400",
                "positions": [],
            },
        },
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 100.01,
                "cash_gbp": 100.0,
                "investments_value_gbp": 0.01,
                "positions": [],
            },
            "isa": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": -0.01,
                "cash_gbp": 0.0,
                "investments_value_gbp": -0.01,
                "positions": [],
            },
        },
    ):
        with pytest.raises(ValueError, match="look-through requires positive invested value"):
            LookthroughService(_FixtureProvider(), _master_with_funds()).run(rejected_accounts)

    fallback_positions = LookthroughService(_FixtureProvider(), _master_with_funds()).run(
        {
            "invest": {
                "fetched_at": "2026-11-05T16:00:00Z",
                "total_value_gbp": 99.99,
                "cash_gbp": 0.0,
                "investments_value_gbp": -0.01,
                "positions": [
                    {
                        "ticker": "BE",
                        "name": "Bloom Energy",
                        "isin": "US0937121079",
                        "current_value_gbp": 100.0,
                    }
                ],
            }
        }
    )
    assert fallback_positions["investedValueGbp"] == 100.0
