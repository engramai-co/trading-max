import subprocess
import sys

from trading_max.domain import indices as domain_indices
from trading_max.domain.contracts import SecurityListingRecord
from trading_max.domain.etf import FundEvidence, FundListing, FundShareClass
from trading_max.reference import SecurityListingRecord as ReferenceListing
from trading_max.reference import indices, security_master
from trading_max.reference.indices import INDEX_REGISTRY, issuer_benchmark_id


def test_etf_domain_import_does_not_load_reference_services() -> None:
    code = """
import sys
from trading_max.domain.etf import FundEvidence, evidenced_benchmark_id

fact = FundEvidence(
    source_url="https://example.invalid", fetched_at="2026-01-01",
    parser_version="synthetic", coverage="available",
)
assert evidenced_benchmark_id("MSCI World Index (Net)", {"index_name": fact}) == "msci-world"
loaded = {"trading_max.reference", "yfinance", "pandas", "httpx"}.intersection(sys.modules)
assert not loaded, loaded
"""
    subprocess.run([sys.executable, "-I", "-c", code], check=True)  # noqa: S603


def test_reference_exports_share_domain_types_and_registry() -> None:
    assert ReferenceListing is security_master.SecurityListingRecord is SecurityListingRecord
    assert issubclass(FundListing, SecurityListingRecord)
    for name in indices.__all__:
        assert getattr(indices, name) is getattr(domain_indices, name)


def test_benchmark_link_requires_issuer_evidence_and_does_not_claim_same_variant() -> None:
    profile = FundShareClass(
        isin="ZZ0000000001", issuer="Synthetic", index_name="MSCI World Index (Net)"
    )
    assert profile.benchmark_id is None
    profile.evidence["index_name"] = FundEvidence(
        source_url="https://example.invalid",
        fetched_at="2026-01-01",
        parser_version="synthetic",
        coverage="available",
    )
    assert profile.benchmark_id == "msci-world"
    assert INDEX_REGISTRY[profile.benchmark_id].basis == "price"
    assert issuer_benchmark_id("MSCI World GBP Hedged Index") is None
    assert issuer_benchmark_id("S&P 500 Equal Weight Index") is None


def test_issuer_labels_link_visible_benchmarks_only_with_available_evidence() -> None:
    labels = {
        label: spec.benchmark
        for spec in INDEX_REGISTRY.values()
        for name in (spec.name, *spec.aliases)
        if spec.market_visible and name.isascii()
        for label in (name, name + " Index")
    }
    profile = FundShareClass(isin="ZZ0000000001", issuer="Synthetic")
    for coverage in ("available", "missing", "failed"):
        profile.evidence["index_name"] = FundEvidence(
            source_url="https://example.invalid",
            fetched_at="2026-01-01",
            parser_version="synthetic",
            coverage=coverage,
        )
        for label, benchmark in labels.items():
            profile.index_name = label
            assert profile.benchmark_id == (benchmark if coverage == "available" else None)


def test_proxies_and_unavailable_histories_are_explicit() -> None:
    assert INDEX_REGISTRY["topix"].symbol == "1306.T"
    assert INDEX_REGISTRY["topix"].kind == INDEX_REGISTRY["hang-seng-tech"].kind == "etf-price"
    assert INDEX_REGISTRY["ftse-all-world-etf"].benchmark == "ftse-all-world"
    assert INDEX_REGISTRY["ftse-all-world"].history_years == 0
    assert INDEX_REGISTRY["ftse-all-world"].symbol is None
    assert INDEX_REGISTRY["ftse-all-world"].rights == "licensed-source-required"
    assert INDEX_REGISTRY["msci-japan"].symbol is None
    assert INDEX_REGISTRY["dax"].basis == "total-return"


def test_index_quotes_never_come_from_listing_symbols():
    verified_china_indices = {
        "csi-300": "000300.SS",
        "sse-composite": "000001.SS",
        "shenzhen-component": "399001.SZ",
        "chinext": "399006.SZ",
    }
    for spec in INDEX_REGISTRY.values():
        if spec.kind != "index" or spec.symbol is None:
            continue
        if spec.id in verified_china_indices:
            assert spec.symbol == verified_china_indices[spec.id]
        else:
            assert spec.symbol.startswith("^"), (spec.id, spec.symbol)
