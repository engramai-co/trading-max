from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage
from trading_max.application import StageContext
from trading_max.application.research_stages import TypedPublishSnapshotStage
from trading_max.infrastructure import (
    ArtifactIntegrityError,
    ContentAddressedArtifactStore,
    SnapshotStore,
)
from trading_max.research.assistant_projection import (
    EVENTS_SLICE_KEY,
    SLICE_INDEX_KEY,
    ticker_slice_key,
)
from trading_max.research.held_funds import BROKER_SNAPSHOT_KEY, FUND_PRICES_KEY
from trading_max.research.news import NEWS_KEY, NEWS_STATUS_KEY
from trading_max.research.valuation_evidence import EvidenceBinding, Metric
from trading_max_api.agent import events, research_tools, tools
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.alert_monitor import LiveAlertStore
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.research import ResearchLedger
from trading_max_api.valuation_evidence import freeze_valuation_evidence
from trading_max_api.watchlist import WatchlistStore

AS_OF = datetime(2026, 2, 12, 18, tzinfo=UTC)
QUOTE_AT = AS_OF - timedelta(hours=1)
ALL_LENSES = ("overview", "fundamentals", "technical", "analyst", "valuation", "options", "ledger")
VALUATION_GROUPS = (None, "basis", "operating", "expectations", "market")
LARGE_SOURCE_KEYS = frozenset(
    {
        "research/fundamentals.json",
        "research/technical.json",
        "research/market_snapshot.json",
        "research/financials.json",
        "research/analyst.json",
        "research/valuation.json",
        "research/options.json",
        "research/earnings.json",
        NEWS_KEY,
    }
)


def _ctx(deps):
    return RunContext(
        deps=deps,
        model=FunctionModel(lambda _messages, _info: ModelResponse(parts=[TextPart("")])),
        usage=RunUsage(),
    )


def _open_deps_factory(root: Path) -> tuple[ArtifactStore, AssistantDepsFactory]:
    store = ArtifactStore(root)
    research = ResearchLedger(store, WatchlistStore(root), LiveAlertStore(root))
    factory = AssistantDepsFactory(
        store=store,
        bind_price_series=research.bind_price_series,
        observed_prices=research.observed_prices,
        listing_markers=research.trade_markers,
        tool_profile="tuned",
    )
    return store, factory


def _build_synthetic_workspace(
    root: Path,
    *,
    duplicate_technical_xlon: bool = False,
    duplicate_fundamentals_xlon: bool = False,
) -> str:
    root.mkdir(parents=True, exist_ok=True)
    (root / "watchlist.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "ticker": "WATCH",
                        "name": "Synthetic WATCH Corp",
                        "exchange": "NYSE",
                        "bloombergTicker": "WATCH US",
                        "figi": "BBG000000001",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    artifacts = ContentAddressedArtifactStore(root / "artifacts")
    snapshots = SnapshotStore(root, artifacts=artifacts)
    tickers = ("HELD", "WATCH", "OTHER")
    as_of_iso = AS_OF.isoformat().replace("+00:00", "Z")
    quarters = ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"]
    price_days = ["2026-02-09", "2026-02-10", "2026-02-11", "2026-02-12"]

    def put(key: str, payload: dict, kind: str = "research") -> str:
        return artifacts.put_json(
            key=key, payload=payload, kind=kind, producer_version="synthetic-test-v1"
        ).ref.artifact_id

    fundamentals_rows = []
    technical_rows = []
    financials_rows = []
    analyst_rows = []
    valuation_rows = []
    options_rows = []
    earnings_rows = []
    for offset, ticker in enumerate(tickers):
        spot = 25.0 + offset * 10.0
        rev = 1000.0 + offset * 200.0
        fundamentals_rows.append(
            {
                "ticker": ticker,
                "currency": "USD",
                "name": f"Synthetic {ticker} Corp",
                "sector": "Technology",
                "industry": "Software",
                "country": "United States",
                "business_summary": f"Synthetic {ticker} Corp builds synthetic widgets.",
                "metrics": {
                    "fullExchangeName": "NYSE",
                    "exchangeTimezoneName": "America/New_York",
                    "quoteType": "EQUITY",
                    "financialCurrency": "USD",
                    "regularMarketPrice": spot,
                    "regularMarketTime": QUOTE_AT.timestamp(),
                    "forwardPE": 18.0 + offset,
                    "forwardEps": 2.5,
                    "targetMedianPrice": spot + 5.0,
                    "exDividendDate": "2026-02-18",
                    "dividendDate": "2026-02-26",
                },
            }
        )
        technical_rows.append(
            {
                "ticker": ticker,
                "price": spot,
                "currency": "USD",
                "as_of": "2026-02-12",
                "asset_type": "equity",
                "exchange": "NYSE",
                "technical_score": 68 + offset,
                "technical_state": "constructive",
                "signals": {"trend": "up"},
                "returns": {"1M": 0.04},
                "price_series": [
                    {"date": day, "close": spot - 2.0 + idx, "volume": 1000 + idx}
                    for idx, day in enumerate(price_days)
                ],
            }
        )
        financials_rows.append(
            {
                "ticker": ticker,
                "financials": {
                    "currency": "USD",
                    "incomeStatement": [
                        {
                            "index": "Total Revenue",
                            **{
                                f"{year}-12-31": rev * 4 * (0.9 ** (2025 - year))
                                for year in range(2022, 2026)
                            },
                        }
                    ],
                    "quarterlyIncomeStatement": [
                        {"index": "Total Revenue", **dict.fromkeys(quarters, rev)}
                    ],
                    "quarterlyCashflow": [
                        {
                            "index": "Operating Cash Flow",
                            **dict.fromkeys(quarters, 180.0 + offset * 20.0),
                        },
                        {"index": "Capital Expenditure", **dict.fromkeys(quarters, -25.0)},
                    ],
                    "periodEvidence": [
                        {
                            "kind": "quarterly",
                            "providerEnd": "2025-12-31",
                            "actualEnd": "2025-12-31",
                            "publishedAt": "2026-02-09T15:00:00Z",
                            "url": f"https://issuer.invalid/{ticker.lower()}-10q",
                            "accession": f"0000000000-26-00000{offset + 1}",
                        }
                    ],
                    "evidence": {
                        "dividends": [
                            {
                                "date": "2026-02-18",
                                "amount": 0.25,
                                "currency": "USD",
                                "title": f"{ticker} dividend",
                            }
                        ],
                        "filings": [
                            {
                                "id": f"filing-{ticker}",
                                "form": "10-Q",
                                "filedAt": "2026-02-10T16:00:00Z",
                                "url": f"https://issuer.invalid/{ticker.lower()}-filing",
                                "title": f"{ticker} 10-Q",
                            }
                        ],
                        "news": [
                            {
                                "id": f"fin-news-{ticker}",
                                "url": "https://news.invalid/cross-market-shared",
                                "title": f"{ticker} cross-market coverage",
                                "publishedAt": "2026-02-11T15:00:00Z",
                                "publisher": "Synthetic Wire",
                            }
                        ],
                    },
                },
                "trailingPeHistory": [{"date": "2026-02-11", "trailingPe": 20.0}],
            }
        )
        analyst_rows.append(
            {
                "ticker": ticker,
                "estimateChanges": [
                    {
                        "period": "+1y",
                        "metric": "eps",
                        "direction": "up",
                        "previous": 2.4,
                        "current": 2.5,
                    }
                ],
                "analyst": {
                    "asOf": as_of_iso,
                    "earningsEvents": [
                        {
                            "id": f"rep-{ticker}",
                            "date": "2026-02-05",
                            "status": "reported",
                            "epsEstimate": 0.6,
                            "epsActual": 0.65,
                            "surprisePct": 8.33,
                        },
                        {
                            "id": f"sched-{ticker}",
                            "date": "2026-02-20",
                            "status": "scheduled",
                        },
                    ],
                    "earningsEstimate": [
                        {
                            "period": "+1y",
                            "endDate": "2027-12-31",
                            "avg": 2.5,
                            "growth": 0.12,
                            "currency": "USD",
                        }
                    ],
                    "revenueEstimate": [
                        {
                            "period": "+1y",
                            "endDate": "2027-12-31",
                            "avg": rev * 4.5,
                            "growth": 0.15,
                            "currency": "USD",
                        }
                    ],
                    "recommendations": [
                        {
                            "date": "2026-02-11",
                            "firm": "Synthetic Research",
                            "toGrade": "Buy",
                            "action": "up",
                        }
                    ],
                },
            }
        )
        valuation_rows.append(
            {
                "ticker": ticker,
                "price": spot,
                "currency": "USD",
                "med": spot + 8.0,
                "method": "dcf",
                "valuationPolicy": "standard",
                "model_status": "ok",
                "assumptions": {
                    "family": "cash-flow",
                    "isAdr": False,
                    "listing": f"US:{ticker}",
                    "shareUnit": "ordinary",
                    "shareUnitVenue": "XNYS",
                    "quotedSharesOutstanding": 100.0,
                    "sharesOutstanding": 100.0,
                    "fxRate": None,
                    "financialFactsVersion": "facts-v1",
                    "discountRate": 0.55,
                    "discountRateInputs": {"costEquity": 0.095, "privateBeta": 1.4},
                    "privateUserThesis": "synthetic-never-expose",
                },
            }
        )
        options_rows.append(
            {
                "ticker": ticker,
                "spot": spot,
                "currency": "USD",
                "captured_at": as_of_iso,
                "expiry_count": 1,
                "expiry_range": ["2026-03-20", "2026-03-20"],
                "aggregate": {"putCallOiRatio": 0.8},
                "expiries": [{"expiry": "2026-03-20", "callOi": 500, "putOi": 400}],
            }
        )
        earnings_rows.append(
            {
                "ticker": ticker,
                "source": "yahoo",
                "calendar": {"Earnings Date": ["2026-02-20"]},
            }
        )

    market_rows = list(technical_rows)
    if duplicate_technical_xlon:
        technical_rows = [
            {
                **technical_rows[0],
                "exchange": "XLON",
                "mic": "XLON",
            },
            *technical_rows,
        ]
    if duplicate_fundamentals_xlon:
        fundamentals_rows = [
            {
                **fundamentals_rows[0],
                "mic": "XLON",
                "metrics": {
                    **fundamentals_rows[0]["metrics"],
                    "fullExchangeName": "LSE",
                    "mic": "XLON",
                },
            },
            *fundamentals_rows,
        ]

    upstream = [
        put("research/fundamentals.json", {"generated_at": as_of_iso, "rows": fundamentals_rows}),
        put("research/technical.json", {"generated_at": as_of_iso, "rows": technical_rows}),
        put(
            "research/market_snapshot.json",
            {
                "generated_at": as_of_iso,
                "technical": {"generated_at": as_of_iso, "rows": market_rows},
            },
        ),
        put("research/financials.json", {"generated_at": as_of_iso, "rows": financials_rows}),
        put(
            "research/analyst.json",
            {
                "generated_at": as_of_iso,
                "rowClocks": {
                    ticker: {"state": "available", "lastSuccessfulAt": as_of_iso}
                    for ticker in tickers
                },
                "rows": analyst_rows,
            },
        ),
        put("research/valuation.json", {"generated_at": as_of_iso, "rows": valuation_rows}),
        put("research/options.json", {"generated_at": as_of_iso, "rows": options_rows}),
        put("research/earnings.json", {"generated_at": as_of_iso, "rows": earnings_rows}),
        put(
            NEWS_KEY,
            {
                "research_symbols": ["HELD", "WATCH"],
                "securities": {
                    "HELD": {
                        "items": [
                            {
                                "id": "z-held-story",
                                "url": "https://news.invalid/cross-market-shared",
                                "title": "HELD shared news",
                                "publishedAt": "2026-02-11T16:00:00Z",
                                "publisher": "Synthetic Wire",
                            }
                        ]
                    },
                    "WATCH": {
                        "items": [
                            {
                                "id": "watch-story",
                                "url": "https://news.invalid/watch-only",
                                "title": "WATCH update",
                                "publishedAt": "2026-02-11T17:00:00Z",
                                "publisher": "Synthetic Wire",
                            }
                        ]
                    },
                    "OTHER": {
                        "items": [
                            {
                                "id": "a-other-canonical",
                                "url": "https://news.invalid/cross-market-shared",
                                "title": "OTHER shared news",
                                "publishedAt": "2026-02-11T18:00:00Z",
                                "publisher": "Synthetic Wire",
                            }
                        ]
                    },
                },
            },
        ),
        put(
            NEWS_STATUS_KEY,
            {"securities": {ticker: {"status": "ok"} for ticker in tickers}},
        ),
        put(FUND_PRICES_KEY, {"rows": []}),
        put(
            BROKER_SNAPSHOT_KEY,
            {
                "generated_at_utc": "2026-02-12T16:00:00Z",
                "accounts": {
                    "A": {
                        "fetched_at": "2026-02-12T16:00:00Z",
                        "total_value_gbp": 1000.0,
                        "cash_gbp": 100.0,
                        "investments_value_gbp": 900.0,
                        "positions": [
                            {
                                "ticker": "HELD",
                                "broker_ticker": "HELD_US_EQ",
                                "name": "Synthetic HELD Corp",
                                "quantity": 10,
                                "current_price": 25.0,
                                "price_currency": "USD",
                                "current_value_gbp": 900.0,
                            }
                        ],
                    }
                },
            },
            kind="account",
        ),
        put(
            "decisions/trade_markers.json",
            {
                "accounts": {
                    "A": {
                        "status": "available",
                        "as_of": as_of_iso,
                        "decisions": [
                            {
                                "ticker": "HELD",
                                "date": "2026-02-10",
                                "side": "buy",
                                "kind": "B",
                                "quantity": 5,
                                "amount_gbp": 120.0,
                            }
                        ],
                    }
                }
            },
            kind="decisions",
        ),
    ]

    TypedPublishSnapshotStage(artifacts, snapshots).run(
        StageContext(job_id="mx2b-parity", scope="all", upstream_artifact_ids=tuple(upstream))
    )
    return snapshots.latest().manifest.run_id


def _write_manifest(root: Path, run_id: str, manifest_data: dict) -> None:
    content = json.dumps(
        manifest_data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest_hash = hashlib.sha256(content).hexdigest()
    (root / "snapshots" / run_id / "manifest.json").write_bytes(content + b"\n")
    latest_path = root / "latest.json"
    pointer = json.loads(latest_path.read_text(encoding="utf-8"))
    pointer["manifest_sha256"] = manifest_hash
    latest_path.write_text(json.dumps(pointer), encoding="utf-8")


def _clone_without_slices(sliced_root: Path, unsliced_root: Path, run_id: str) -> None:
    shutil.copytree(sliced_root, unsliced_root)
    manifest_path = unsliced_root / "snapshots" / run_id / "manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data["artifacts"] = [
        item
        for item in manifest_data["artifacts"]
        if not item["key"].startswith("assistant/research/")
    ]
    _write_manifest(unsliced_root, run_id, manifest_data)


def _assert_integrity_error(result: dict) -> None:
    assert result["status"] == "unavailable"
    assert result["quality"]["reason_code"] == "artifact_integrity_error"
    assert result["quality"]["error_category"] == "integrity"
    assert "artifact_integrity_error" in result["quality"]["issues"]


def test_sliced_and_whole_artifact_paths_match_for_all_affected_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sliced_root = tmp_path / "sliced"
    unsliced_root = tmp_path / "unsliced"
    run_id = _build_synthetic_workspace(sliced_root)
    _clone_without_slices(sliced_root, unsliced_root, run_id)

    sliced_store, sliced_factory = _open_deps_factory(sliced_root)
    _, unsliced_factory = _open_deps_factory(unsliced_root)

    read_log: list[str] = []
    original_read_json = sliced_store.read_json

    def spy_read_json(run_key: str, artifact_key: str):
        read_log.append(artifact_key)
        return original_read_json(run_key, artifact_key)

    monkeypatch.setattr(sliced_store, "read_json", spy_read_json)

    for ticker in ("HELD", "WATCH", "OTHER"):
        read_log.clear()
        sliced_ctx = _ctx(sliced_factory.for_run("research"))
        unsliced_ctx = _ctx(unsliced_factory.for_run("research"))

        sliced_discover = tools.read_research_lens(
            sliced_ctx, tools.ResearchArgs(ticker=ticker, discover=True)
        )
        unsliced_discover = tools.read_research_lens(
            unsliced_ctx, tools.ResearchArgs(ticker=ticker, discover=True)
        )
        assert sliced_discover == unsliced_discover
        assert sliced_discover["status"] in {"ok", "partial"}

        for lens in ALL_LENSES:
            args = tools.ResearchArgs(ticker=ticker, lens=lens)
            sliced_res = tools.read_research_lens(sliced_ctx, args)
            unsliced_res = tools.read_research_lens(unsliced_ctx, args)
            assert sliced_res == unsliced_res
            assert sliced_res["status"] in {"ok", "partial"}

        events_field_args = tools.ResearchArgs(
            ticker=ticker, lens="analyst", field="earningsEvents"
        )
        assert tools.read_research_lens(sliced_ctx, events_field_args) == tools.read_research_lens(
            unsliced_ctx, events_field_args
        )

        earnings_args = research_tools.SecurityArgs(ticker=ticker)
        sliced_earnings = research_tools.research_earnings(sliced_ctx, earnings_args)
        unsliced_earnings = research_tools.research_earnings(unsliced_ctx, earnings_args)
        assert sliced_earnings == unsliced_earnings
        assert sliced_earnings["status"] == "ok"

        for group in VALUATION_GROUPS:
            val_args = tools.ValuationArgs(ticker=ticker, listing=f"US:{ticker}", group=group)
            sliced_val = tools.read_valuation_evidence(sliced_ctx, val_args)
            unsliced_val = tools.read_valuation_evidence(unsliced_ctx, val_args)
            assert sliced_val == unsliced_val
            assert sliced_val["status"] in {"ok", "partial"}
            assert "synthetic-never-expose" not in json.dumps(sliced_val)

        news_args = events.EventArgs(
            scope="household", ticker=ticker, start="2026-02-01", end="2026-02-28"
        )
        sliced_news = events.news_and_events(sliced_ctx, news_args)
        unsliced_news = events.news_and_events(unsliced_ctx, news_args)
        assert sliced_news == unsliced_news
        assert sliced_news["status"] in {"ok", "partial"}
        if ticker == "HELD":
            assert "a-other-canonical" in json.dumps(sliced_news)

        upcoming_args = events.EventArgs(
            scope="household", ticker=ticker, start="2026-02-12", end="2026-03-01"
        )
        sliced_upcoming = events.upcoming_events(sliced_ctx, upcoming_args)
        unsliced_upcoming = events.upcoming_events(unsliced_ctx, upcoming_args)
        assert sliced_upcoming == unsliced_upcoming
        assert sliced_upcoming["status"] in {"ok", "partial"}

        if ticker in {"HELD", "WATCH"}:
            assert ticker_slice_key(ticker) in read_log
            assert EVENTS_SLICE_KEY in read_log
            assert not (set(read_log) & LARGE_SOURCE_KEYS)
        else:
            assert set(read_log) & LARGE_SOURCE_KEYS

    for scope in ("broker_total", "household"):
        read_log.clear()
        sliced_ctx = _ctx(sliced_factory.for_run("overview"))
        unsliced_ctx = _ctx(unsliced_factory.for_run("overview"))

        news_args = events.EventArgs(scope=scope, start="2026-02-01", end="2026-02-28")
        sliced_news = events.news_and_events(sliced_ctx, news_args)
        unsliced_news = events.news_and_events(unsliced_ctx, news_args)
        assert sliced_news == unsliced_news
        assert sliced_news["status"] in {"ok", "partial"}

        upcoming_args = events.EventArgs(scope=scope, start="2026-02-12", end="2026-03-01")
        sliced_upcoming = events.upcoming_events(sliced_ctx, upcoming_args)
        unsliced_upcoming = events.upcoming_events(unsliced_ctx, upcoming_args)
        assert sliced_upcoming == unsliced_upcoming
        assert sliced_upcoming["status"] in {"ok", "partial"}
        assert EVENTS_SLICE_KEY in read_log
        assert not (set(read_log) & LARGE_SOURCE_KEYS)


def test_corrupted_slices_return_artifact_integrity_error(tmp_path: Path) -> None:
    base_root = tmp_path / "base"
    _build_synthetic_workspace(base_root)

    ticker_corrupt = tmp_path / "ticker-corrupt"
    shutil.copytree(base_root, ticker_corrupt)
    store, factory = _open_deps_factory(ticker_corrupt)
    held_ref = next(
        ref for ref in store.latest_manifest().artifacts if ref.key == ticker_slice_key("HELD")
    )
    store.immutable_artifacts.path_for(held_ref.sha256).write_text(
        "{corrupt-ticker-slice", encoding="utf-8"
    )
    ctx = _ctx(factory.for_run("research"))
    _assert_integrity_error(
        tools.read_research_lens(ctx, tools.ResearchArgs(ticker="HELD", discover=True))
    )
    _assert_integrity_error(
        tools.read_research_lens(ctx, tools.ResearchArgs(ticker="HELD", lens="fundamentals"))
    )
    _assert_integrity_error(
        research_tools.research_earnings(ctx, research_tools.SecurityArgs(ticker="HELD"))
    )
    _assert_integrity_error(
        tools.read_valuation_evidence(ctx, tools.ValuationArgs(ticker="HELD", listing="US:HELD"))
    )

    events_corrupt = tmp_path / "events-corrupt"
    shutil.copytree(base_root, events_corrupt)
    store, factory = _open_deps_factory(events_corrupt)
    events_ref = next(
        ref for ref in store.latest_manifest().artifacts if ref.key == EVENTS_SLICE_KEY
    )
    store.immutable_artifacts.path_for(events_ref.sha256).write_text(
        "{corrupt-events-slice", encoding="utf-8"
    )
    ctx = _ctx(factory.for_run("overview"))
    _assert_integrity_error(
        events.news_and_events(
            ctx, events.EventArgs(scope="broker_total", start="2026-02-01", end="2026-02-28")
        )
    )
    _assert_integrity_error(
        events.upcoming_events(
            ctx, events.EventArgs(scope="household", start="2026-02-12", end="2026-03-01")
        )
    )

    index_corrupt = tmp_path / "index-corrupt"
    shutil.copytree(base_root, index_corrupt)
    store, factory = _open_deps_factory(index_corrupt)
    index_ref = next(ref for ref in store.latest_manifest().artifacts if ref.key == SLICE_INDEX_KEY)
    store.immutable_artifacts.path_for(index_ref.sha256).write_text(
        "{corrupt-index", encoding="utf-8"
    )
    ctx = _ctx(factory.for_run("research"))
    _assert_integrity_error(
        tools.read_research_lens(ctx, tools.ResearchArgs(ticker="OTHER", lens="overview"))
    )
    _assert_integrity_error(
        research_tools.research_earnings(ctx, research_tools.SecurityArgs(ticker="HELD"))
    )
    _assert_integrity_error(
        tools.read_valuation_evidence(ctx, tools.ValuationArgs(ticker="HELD", listing="US:HELD"))
    )
    _assert_integrity_error(
        events.news_and_events(
            ctx, events.EventArgs(scope="broker_total", start="2026-02-01", end="2026-02-28")
        )
    )


def test_index_source_mismatch_returns_artifact_integrity_error(tmp_path: Path) -> None:
    root = tmp_path / "source-mismatch"
    run_id = _build_synthetic_workspace(root)
    store, factory = _open_deps_factory(root)

    replacement = store.immutable_artifacts.put_json(
        key="research/fundamentals.json",
        payload={"generated_at": AS_OF.isoformat(), "rows": []},
        kind="research",
        producer_version="tampered-test-v1",
    ).ref
    manifest_path = root / "snapshots" / run_id / "manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data["artifacts"] = [
        replacement.model_dump(mode="json", by_alias=False)
        if item["key"] == "research/fundamentals.json"
        else item
        for item in manifest_data["artifacts"]
    ]
    _write_manifest(root, run_id, manifest_data)

    ctx = _ctx(factory.for_run("research"))
    _assert_integrity_error(
        tools.read_research_lens(ctx, tools.ResearchArgs(ticker="HELD", lens="fundamentals"))
    )
    _assert_integrity_error(
        tools.read_research_lens(ctx, tools.ResearchArgs(ticker="OTHER", lens="overview"))
    )
    _assert_integrity_error(
        research_tools.research_earnings(ctx, research_tools.SecurityArgs(ticker="HELD"))
    )
    _assert_integrity_error(
        tools.read_valuation_evidence(ctx, tools.ValuationArgs(ticker="HELD", listing="US:HELD"))
    )
    _assert_integrity_error(
        events.news_and_events(
            ctx, events.EventArgs(scope="broker_total", start="2026-02-01", end="2026-02-28")
        )
    )
    _assert_integrity_error(
        events.upcoming_events(
            ctx, events.EventArgs(scope="household", start="2026-02-12", end="2026-03-01")
        )
    )


def test_legacy_snapshot_without_slices_uses_original_read_path(tmp_path: Path) -> None:
    sliced_root = tmp_path / "sliced"
    legacy_root = tmp_path / "legacy"
    run_id = _build_synthetic_workspace(sliced_root)
    _clone_without_slices(sliced_root, legacy_root, run_id)

    store, factory = _open_deps_factory(legacy_root)
    assert not any(
        ref.key.startswith("assistant/research/") for ref in store.latest_manifest().artifacts
    )
    ctx = _ctx(factory.for_run("research"))
    assert tools.read_research_lens(ctx, tools.ResearchArgs(ticker="HELD", discover=True))[
        "status"
    ] in {"ok", "partial"}
    assert tools.read_research_lens(ctx, tools.ResearchArgs(ticker="HELD", lens="fundamentals"))[
        "status"
    ] in {"ok", "partial"}
    assert (
        research_tools.research_earnings(ctx, research_tools.SecurityArgs(ticker="HELD"))["status"]
        == "ok"
    )
    assert tools.read_valuation_evidence(
        ctx, tools.ValuationArgs(ticker="HELD", listing="US:HELD")
    )["status"] in {"ok", "partial"}
    assert events.news_and_events(
        ctx, events.EventArgs(scope="broker_total", start="2026-02-01", end="2026-02-28")
    )["status"] in {"ok", "partial"}
    assert events.upcoming_events(
        ctx, events.EventArgs(scope="household", start="2026-02-12", end="2026-03-01")
    )["status"] in {"ok", "partial"}


@pytest.mark.parametrize(
    "flag",
    ["duplicate_technical_xlon", "duplicate_fundamentals_xlon"],
)
def test_duplicate_venue_rows_fall_back_to_full_listing_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    sliced_root = tmp_path / f"sliced-{flag}"
    unsliced_root = tmp_path / f"unsliced-{flag}"
    run_id = _build_synthetic_workspace(sliced_root, **{flag: True})
    _clone_without_slices(sliced_root, unsliced_root, run_id)

    for variant_root in (sliced_root, unsliced_root):
        _, factory = _open_deps_factory(variant_root)
        tuned_ctx = _ctx(factory.for_run("research", tool_profile="tuned"))
        legacy_ctx = _ctx(factory.for_run("research", tool_profile="legacy"))

        earnings_args = research_tools.SecurityArgs(ticker="HELD")
        tuned_earnings = research_tools.research_earnings(tuned_ctx, earnings_args)
        legacy_earnings = research_tools.research_earnings(legacy_ctx, earnings_args)
        assert tuned_earnings["status"] == "unavailable"
        assert tuned_earnings["quality"]["reason_code"] == "listing_calendar_unavailable"
        assert tuned_earnings["status"] == legacy_earnings["status"]
        assert tuned_earnings["quality"]["reason_code"] == legacy_earnings["quality"]["reason_code"]

        val_args = tools.ValuationArgs(ticker="HELD", listing="US:HELD")
        tuned_val = tools.read_valuation_evidence(tuned_ctx, val_args)
        legacy_val = tools.read_valuation_evidence(legacy_ctx, val_args)
        assert tuned_val["status"] == "unavailable"
        assert tuned_val["quality"]["reason_code"] == "listing_calendar_unavailable"
        assert tuned_val["status"] == legacy_val["status"]
        assert tuned_val["quality"]["reason_code"] == legacy_val["quality"]["reason_code"]

    sliced_store, sliced_factory = _open_deps_factory(sliced_root)
    read_log: list[str] = []
    original_read_json = sliced_store.read_json

    def spy_read_json(run_key: str, artifact_key: str):
        read_log.append(artifact_key)
        return original_read_json(run_key, artifact_key)

    monkeypatch.setattr(sliced_store, "read_json", spy_read_json)
    watch_ctx = _ctx(sliced_factory.for_run("research", tool_profile="tuned"))
    assert (
        research_tools.research_earnings(watch_ctx, research_tools.SecurityArgs(ticker="WATCH"))[
            "status"
        ]
        == "ok"
    )
    assert tools.read_valuation_evidence(
        watch_ctx, tools.ValuationArgs(ticker="WATCH", listing="US:WATCH")
    )["status"] in {"ok", "partial"}
    assert ticker_slice_key("WATCH") in read_log
    assert not (set(read_log) & LARGE_SOURCE_KEYS)


def test_valuation_draft_evidence_preparation_ignores_corrupted_slice(tmp_path: Path) -> None:
    root = tmp_path / "draft-corrupt-slice"
    run_id = _build_synthetic_workspace(root)
    store, factory = _open_deps_factory(root)
    manifest = store.latest_manifest()
    binding = EvidenceBinding(
        workspace_id="valuation-workspace",
        ticker="HELD",
        listing="US:HELD",
        cutoff=manifest.created_at,
        snapshot_run_id=run_id,
        permitted_fields=frozenset(Metric),
    )
    clean_frozen = freeze_valuation_evidence(binding, snapshots=store)
    assert clean_frozen.rows

    held_ref = next(ref for ref in manifest.artifacts if ref.key == ticker_slice_key("HELD"))
    store.immutable_artifacts.path_for(held_ref.sha256).write_text(
        "{corrupt-held-slice", encoding="utf-8"
    )

    draft_frozen = freeze_valuation_evidence(binding, snapshots=store)
    assert draft_frozen == clean_frozen

    with pytest.raises(ArtifactIntegrityError):
        freeze_valuation_evidence(binding, snapshots=store, use_slices=True)

    ctx = _ctx(factory.for_run("research", tool_profile="tuned"))
    _assert_integrity_error(
        tools.read_valuation_evidence(ctx, tools.ValuationArgs(ticker="HELD", listing="US:HELD"))
    )


def test_event_index_reuses_resolved_listings_within_single_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "event-listing-reuse"
    _build_synthetic_workspace(root)
    _, factory = _open_deps_factory(root)

    deps = factory.for_run("overview")
    calls: list[str] = []
    original_selected_listing = type(deps).selected_listing

    def spy_selected_listing(self, ticker: str, *, light: bool = False):
        calls.append(ticker)
        return original_selected_listing(self, ticker, light=light)

    monkeypatch.setattr(type(deps), "selected_listing", spy_selected_listing)
    upcoming = events.upcoming_events(
        _ctx(deps), events.EventArgs(scope="household", start="2026-02-12", end="2026-03-01")
    )
    assert upcoming["status"] in {"ok", "partial"}
    assert sorted(calls) == ["HELD", "WATCH"]

    calls.clear()
    broker_news = events.news_and_events(
        _ctx(deps), events.EventArgs(scope="broker_total", start="2026-02-01", end="2026-02-28")
    )
    assert broker_news["status"] in {"ok", "partial"}
    assert calls == ["HELD"]

    calls.clear()
    uncovered = events.upcoming_events(
        _ctx(deps),
        events.EventArgs(scope="household", ticker="OTHER", start="2026-02-12", end="2026-03-01"),
    )
    assert uncovered["status"] in {"ok", "partial"}
    assert calls == ["OTHER"]
