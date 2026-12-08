"""Performance and parity benchmarks for MX-15 calendar pagination and research cold reads."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from time import perf_counter

from pydantic_ai import RunContext
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage
from trading_max.research.calendars.refresh import MACRO_KEY
from trading_max.research.coverage import LENS_ORDER, row_clocks, row_lenses
from trading_max.research.news import NEWS_KEY, NEWS_STATUS_KEY
from trading_max_api.agent import events, tools
from trading_max_api.agent.cache import turn_cache
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.artifacts import ArtifactStore


def _run_ctx(deps):
    return RunContext(
        deps=deps,
        model=FunctionModel(lambda _messages, _info: ModelResponse(parts=[])),
        usage=RunUsage(),
    )


def _publish_large_calendar(
    store: ArtifactStore, *, macro_count: int = 3600, ticker_count: int = 36
):
    start_day = date(2026, 1, 1)
    markets = ("US", "GB", "EA", "JP", "HK", "KR")
    exchanges = (
        ("NYSE", "XNYS", "America/New_York", "USD", ""),
        ("NASDAQ", "XNAS", "America/New_York", "USD", ""),
        ("LSE", "XLON", "Europe/London", "GBP", ".L"),
        ("HKEX", "XHKG", "Asia/Hong_Kong", "HKD", ".HK"),
    )
    tickers = []
    invest_positions = []
    analyst_rows = []
    earnings_rows = []
    fundamentals_rows = []
    financials_rows = []
    technical_rows = []
    news_securities = {}
    status_securities = {}
    trade_rows = []

    for idx in range(ticker_count):
        exchange, mic, tz_name, currency, suffix = exchanges[idx % len(exchanges)]
        symbol = f"SYN{idx:03d}{suffix}"
        tickers.append(symbol)
        invest_positions.append(
            {
                "ticker": symbol,
                "broker_ticker": f"SYN{idx:03d}_EQ" if suffix != ".L" else f"SYN{idx:03d}l_EQ",
                "name": f"Synthetic Issuer {idx}",
                "quantity": 10,
                "current_price": 100.0 + idx,
                "price_currency": currency,
                "current_value_gbp": 1000.0 + idx,
                "total_cost_gbp": 950.0,
                "unrealized_profit_loss_gbp": 50.0 + idx,
                "fx_impact_gbp": 0.0,
            }
        )
        earnings_events = [
            {
                "id": f"earn-{symbol}-{quarter}",
                "date": (start_day + timedelta(days=20 + quarter * 85 + (idx % 12))).isoformat(),
                "instant": (
                    datetime(2026, 1, 1, 13, 30, tzinfo=UTC)
                    + timedelta(days=20 + quarter * 85 + (idx % 12))
                ).isoformat(),
                "status": "scheduled" if quarter >= 1 else "reported",
                "estimatedEps": 1.25 + quarter * 0.1,
                "actualEps": 1.3 if quarter == 0 else None,
                "currency": currency,
                "fiscalPeriod": f"Q{quarter + 1} 2026",
            }
            for quarter in range(4)
        ]
        upgrades = [
            {
                "Firm": f"Brokerage {step % 7}",
                "Action": "main" if step % 2 == 0 else "up",
                "FromGrade": "Hold",
                "ToGrade": "Buy",
                "epochGradeDate": int(
                    (
                        datetime(2026, 1, 5, 14, 0, tzinfo=UTC)
                        + timedelta(days=(step * 17 + idx) % 350)
                    ).timestamp()
                ),
            }
            for step in range(18)
        ]
        analyst_rows.append(
            {
                "ticker": symbol,
                "exchange": exchange,
                "mic": mic,
                "analyst": {
                    "asOf": "2026-01-01T12:00:00Z",
                    "earningsEvents": earnings_events,
                    "upgradesDowngrades": upgrades,
                },
            }
        )
        earnings_rows.append(
            {
                "ticker": symbol,
                "exchange": exchange,
                "mic": mic,
                "calendar": {
                    "Earnings Date": [(start_day + timedelta(days=45 + idx)).isoformat()],
                    "Ex-Dividend Date": (start_day + timedelta(days=30 + idx * 3)).isoformat(),
                    "Dividend Date": (start_day + timedelta(days=44 + idx * 3)).isoformat(),
                },
            }
        )
        fundamentals_rows.append(
            {
                "ticker": symbol,
                "currency": currency,
                "exchange": exchange,
                "mic": mic,
                "name": f"Synthetic Issuer {idx}",
                "sector": "Technology",
                "metrics": {
                    "fullExchangeName": exchange,
                    "exchangeTimezoneName": tz_name,
                    "currency": currency,
                },
            }
        )
        financials_rows.append(
            {
                "ticker": symbol,
                "exchange": exchange,
                "mic": mic,
                "financials": {
                    "evidence": {
                        "dividends": [
                            {
                                "date": (start_day + timedelta(days=15 + q * 90)).isoformat(),
                                "amount": 0.45,
                                "currency": currency,
                                "basis": "split_adjusted",
                            }
                            for q in range(4)
                        ],
                        "filings": [
                            {
                                "date": (start_day + timedelta(days=10 + q * 88)).isoformat(),
                                "form": "10-Q" if q < 3 else "10-K",
                                "title": f"Form 10-Q filing {q}",
                                "url": f"https://sec.example.invalid/{symbol}/{q}",
                                "accession": f"0000-{idx:04d}-{q}",
                            }
                            for q in range(4)
                        ],
                        "news": [],
                    }
                },
            }
        )
        technical_rows.append(
            {
                "ticker": symbol,
                "currency": currency,
                "exchange": exchange,
                "mic": mic,
                "price": 100.0 + idx,
                "as_of": "2026-01-01T16:00:00Z",
                "candles": [
                    {
                        "date": (start_day + timedelta(days=day_idx)).isoformat(),
                        "open": 100.0,
                        "high": 102.0,
                        "low": 99.0,
                        "close": 101.0 + (day_idx % 5),
                        "volume": 100000 + day_idx,
                    }
                    for day_idx in range(365)
                ],
            }
        )
        news_securities[symbol] = {
            "as_of": "2026-01-01T16:00:00Z",
            "exchange": exchange,
            "mic": mic,
            "items": [
                {
                    "id": f"news-{symbol}-{n}",
                    "title": f"Synthetic market headline {n} for {symbol}",
                    "publisher": "Synthetic Wire",
                    "url": f"https://news.example.invalid/{symbol}/{n}",
                    "instant": (
                        datetime(2026, 1, 2, 10, 0, tzinfo=UTC)
                        + timedelta(days=(n * 19 + idx) % 360, minutes=idx)
                    ).isoformat(),
                }
                for n in range(16)
            ],
        }
        status_securities[symbol] = {"as_of": "2026-01-01T16:00:00Z"}
        trade_rows.append(
            {
                "ticker": symbol,
                "date": "2026-01-10",
                "accounts": ["invest"],
                "fills": [
                    {
                        "account": "invest",
                        "broker_ticker": f"SYN{idx:03d}_US_EQ"
                        if suffix == ""
                        else f"SYN{idx:03d}l_EQ",
                        "at": (
                            datetime(2026, 1, 3, 15, 0, tzinfo=UTC)
                            + timedelta(days=(fill_idx * 9 + idx) % 355, minutes=fill_idx)
                        ).isoformat(),
                        "side": "buy" if fill_idx % 2 == 0 else "sell",
                        "quantity": 2.0,
                        "amount": 200.0,
                        "currency": currency,
                    }
                    for fill_idx in range(40)
                ],
            }
        )

    macro_events = []
    for item_idx in range(macro_count):
        market = markets[item_idx % len(markets)]
        day = start_day + timedelta(days=item_idx % 365)
        hour = 8 + (item_idx % 10)
        minute = (item_idx * 7) % 60
        macro_events.append(
            {
                "id": f"macro-{market}-{item_idx:05d}",
                "market": market,
                "date": day.isoformat(),
                "instant": datetime(
                    day.year, day.month, day.day, hour, minute, tzinfo=UTC
                ).isoformat(),
                "publisher": f"Statistical Office {market}",
                "title_en": f"{market} Economic Release {item_idx}",
                "title_zh": f"{market} 宏观数据发布 {item_idx}",
                "status": "scheduled",
                "source_url": f"https://macro.example.invalid/{market}/{item_idx}",
            }
        )

    payloads = {
        tools.BROKER: {
            "generated_at_utc": "2026-01-01T16:00:00Z",
            "accounts": {
                "A": {
                    "fetched_at": "2026-01-01T16:00:00Z",
                    "total_value_gbp": 50000.0,
                    "cash_gbp": 2000.0,
                    "investments_value_gbp": 48000.0,
                    "positions": invest_positions,
                }
            },
        },
        tools.ANALYST: {"rows": analyst_rows},
        tools.EARNINGS: {"rows": earnings_rows},
        tools.FUNDAMENTALS: {"rows": fundamentals_rows},
        tools.FINANCIALS: {"rows": financials_rows},
        tools.TECHNICAL: {"rows": technical_rows},
        events.FUND_PRICES: {"rows": []},
        NEWS_KEY: {"research_symbols": tickers, "securities": news_securities},
        NEWS_STATUS_KEY: {"securities": status_securities},
        events.MARKERS: {"rows": trade_rows},
        MACRO_KEY: {
            "window_start": "2026-01-01",
            "window_end": "2026-12-31",
            "sources": {
                "synthetic-macro": {
                    "as_of": "2026-01-01T12:00:00Z",
                    "events": macro_events,
                }
            },
        },
    }
    stored = [
        store.immutable_artifacts.put_json(key=key, payload=payload)
        for key, payload in payloads.items()
    ]
    return store.publish_typed(scope="all", source="mx15-bench", artifacts=stored)


def _publish_large_research(store: ArtifactStore, *, ticker_count: int = 120):
    payloads: dict[str, dict] = {
        tools.FUNDAMENTALS: {"rows": []},
        tools.FINANCIALS: {"rows": []},
        tools.TECHNICAL: {"rows": []},
        tools.ANALYST: {"rows": []},
        tools.VALUATION: {"rows": []},
        tools.OPTIONS: {"rows": []},
        tools.EARNINGS: {"rows": []},
    }
    filler_summary = "Synthetic audited business profile narrative segment. " * 280
    for idx in range(ticker_count):
        symbol = f"RSY{idx:03d}"
        payloads[tools.FUNDAMENTALS]["rows"].append(
            {
                "ticker": symbol,
                "name": f"Synthetic Research Co {idx}",
                "sector": "Technology",
                "industry": "Software",
                "country": "United States",
                "currency": "USD",
                "business_summary": filler_summary,
                "metrics": {
                    "fullExchangeName": "NYSE",
                    "exchangeTimezoneName": "America/New_York",
                    "marketCap": 10_000_000_000 + idx * 1000,
                    "trailingPE": 22.5 + (idx % 10),
                    "forwardPE": 19.1,
                    "notes": "m" * 16000,
                },
            }
        )
        payloads[tools.FINANCIALS]["rows"].append(
            {
                "ticker": symbol,
                "financials": {
                    "periods": [
                        {
                            "period": f"20{18 + y}-Q{q}",
                            "revenue": 1_000_000_000 + y * 50_000_000 + q * 10_000_000,
                            "operatingIncome": 240_000_000 + y * 10_000_000,
                            "netIncome": 190_000_000 + y * 8_000_000,
                            "freeCashFlow": 210_000_000 + y * 9_000_000,
                            "eps": 2.4 + y * 0.2,
                            "detail": "x" * 2400,
                        }
                        for y in range(8)
                        for q in range(1, 5)
                    ]
                },
            }
        )
        payloads[tools.TECHNICAL]["rows"].append(
            {
                "ticker": symbol,
                "price": 150.0 + idx,
                "currency": "USD",
                "as_of": "2026-02-03T16:00:00Z",
                "asset_type": "equity",
                "technical_score": 68,
                "technical_state": "uptrend",
                "candles": [
                    {
                        "date": (date(2024, 1, 1) + timedelta(days=day_idx)).isoformat(),
                        "open": 140.0 + (day_idx % 7),
                        "high": 144.0 + (day_idx % 7),
                        "low": 138.0 + (day_idx % 7),
                        "close": 142.0 + (day_idx % 7),
                        "volume": 500_000 + day_idx * 100,
                    }
                    for day_idx in range(730)
                ],
            }
        )
        payloads[tools.ANALYST]["rows"].append(
            {
                "ticker": symbol,
                "analyst": {
                    "asOf": "2026-02-03T16:00:00Z",
                    "priceTargets": {"mean": 175.0, "high": 210.0, "low": 140.0},
                    "earningsEvents": [
                        {
                            "id": f"e-{symbol}-{q}",
                            "date": f"2026-{(q % 12) + 1:02d}-15",
                            "status": "scheduled",
                            "estimatedEps": 1.8,
                            "currency": "USD",
                        }
                        for q in range(8)
                    ],
                    "upgradesDowngrades": [
                        {
                            "Firm": f"Research House {u}",
                            "Action": "main",
                            "FromGrade": "Buy",
                            "ToGrade": "Buy",
                            "commentary": "c" * 700,
                            "epochGradeDate": 1767225600 + u * 86400,
                        }
                        for u in range(40)
                    ],
                },
            }
        )
        payloads[tools.VALUATION]["rows"].append(
            {
                "ticker": symbol,
                "price": 150.0 + idx,
                "currency": "USD",
                "med": 172.0,
                "method": "multiples",
                "model_status": "ready",
                "valuationPolicy": {"summary": "v" * 16000},
            }
        )
        payloads[tools.OPTIONS]["rows"].append(
            {
                "ticker": symbol,
                "spot": 150.0 + idx,
                "currency": "USD",
                "captured_at": "2026-02-03T16:00:00Z",
                "expiry_count": 4,
                "available_expiries": ["2026-03-20", "2026-06-19", "2026-09-18", "2026-12-18"],
                "expiries": [
                    {
                        "expiry": f"2026-{m:02d}-20",
                        "calls": [
                            {"strike": 100 + k * 5, "iv": 0.28, "oi": 1200 + k, "pad": "o" * 450}
                            for k in range(25)
                        ],
                    }
                    for m in (3, 6, 9, 12)
                ],
            }
        )
        payloads[tools.EARNINGS]["rows"].append(
            {
                "ticker": symbol,
                "source": "synthetic",
                "calendar": {
                    "Earnings Date": ["2026-04-28"],
                    "Ex-Dividend Date": "2026-05-10",
                    "Dividend Date": "2026-05-24",
                    "history": [{"quarter": f"Q{q}", "note": "n" * 600} for q in range(16)],
                },
            }
        )

    coverage: dict[str, dict] = {}
    lenses_by_ticker: dict[str, set[str]] = {}
    stored_items = []
    for key, payload in payloads.items():
        stored = store.immutable_artifacts.put_json(key=key, payload=payload)
        stored_items.append(stored)
        name = key.removeprefix("research/").removesuffix(".json")
        for ticker, clock in row_clocks(
            payload, generated_at=stored.ref.generated_at.isoformat()
        ).items():
            coverage.setdefault(ticker, {})[name] = clock
        for ticker, matched in row_lenses(name, payload).items():
            lenses_by_ticker.setdefault(ticker, set()).update(matched)
    coverage_stored = store.immutable_artifacts.put_json(
        key=tools.COVERAGE,
        payload={
            "rows": [
                {
                    "ticker": ticker,
                    "datasets": datasets,
                    "lenses": [
                        lens for lens in LENS_ORDER if lens in lenses_by_ticker.get(ticker, ())
                    ],
                }
                for ticker, datasets in coverage.items()
            ]
        },
        kind="research-coverage",
        producer_version="research-coverage-v1",
    )
    stored_items.append(coverage_stored)
    manifest = store.publish_typed(scope="research", source="mx15-bench", artifacts=stored_items)
    total_bytes = sum(info.size_bytes for info in manifest.artifacts if info.key != tools.COVERAGE)
    coverage_bytes = next(
        info.size_bytes for info in manifest.artifacts if info.key == tools.COVERAGE
    )
    return manifest, total_bytes, coverage_bytes


def test_large_calendar_single_and_five_concurrent_pages_fast_and_identical(tmp_path):
    store = ArtifactStore(tmp_path)
    _publish_large_calendar(store, macro_count=3600, ticker_count=36)
    base_args = events.EventArgs(
        scope="invest",
        start="2026-01-01",
        end="2026-12-31",
        limit=20,
        cursor=0,
    )

    legacy_single_deps = AssistantDepsFactory(store, tool_profile="legacy").for_run("overview")
    t0 = perf_counter()
    legacy_single = events.event_data(legacy_single_deps, base_args, upcoming=True)
    legacy_single_ms = (perf_counter() - t0) * 1000

    tuned_single_deps = AssistantDepsFactory(store, tool_profile="tuned").for_run("overview")
    t0 = perf_counter()
    tuned_single = events.event_data(tuned_single_deps, base_args, upcoming=True)
    tuned_single_ms = (perf_counter() - t0) * 1000

    assert legacy_single["data"]["total_items"] >= 3700
    assert tuned_single["data"] == legacy_single["data"]
    assert tuned_single["sources"] == legacy_single["sources"]
    assert tuned_single["evidence_id"] == legacy_single["evidence_id"]
    assert tuned_single["quality"] == legacy_single["quality"]
    assert tuned_single["status"] == "ok"
    assert tuned_single["data"]["next_cursor"] == 20
    assert tuned_single_ms < 2500.0

    page_args = [base_args.model_copy(update={"cursor": page * 20}) for page in range(5)]

    legacy_multi_deps = AssistantDepsFactory(store, tool_profile="legacy").for_run("overview")
    t0 = perf_counter()
    with ThreadPoolExecutor(max_workers=5) as pool:
        legacy_pages = list(
            pool.map(lambda a: events.event_data(legacy_multi_deps, a, upcoming=True), page_args)
        )
    legacy_concurrent_ms = (perf_counter() - t0) * 1000

    tuned_multi_deps = AssistantDepsFactory(store, tool_profile="tuned").for_run("overview")
    t0 = perf_counter()
    with ThreadPoolExecutor(max_workers=5) as pool:
        tuned_pages = list(
            pool.map(lambda a: events.event_data(tuned_multi_deps, a, upcoming=True), page_args)
        )
    tuned_concurrent_ms = (perf_counter() - t0) * 1000

    for legacy_page, tuned_page in zip(legacy_pages, tuned_pages, strict=True):
        assert tuned_page["data"] == legacy_page["data"]
        assert tuned_page["evidence_id"] == legacy_page["evidence_id"]
        assert tuned_page["status"] == "ok"

    legacy_reads = turn_cache(legacy_multi_deps.store).stats().physical_reads
    tuned_reads = turn_cache(tuned_multi_deps.store).stats().physical_reads
    assert tuned_reads < legacy_reads
    assert tuned_concurrent_ms < 2500.0
    assert tuned_concurrent_ms < legacy_concurrent_ms
    assert legacy_single_ms >= 0.0

    history_args = [
        events.EventArgs(
            scope="invest",
            start="2026-01-01",
            end="2026-12-31",
            limit=20,
            cursor=page * 20,
        )
        for page in range(5)
    ]
    legacy_hist_deps = AssistantDepsFactory(store, tool_profile="legacy").for_run("overview")
    tuned_hist_deps = AssistantDepsFactory(store, tool_profile="tuned").for_run("overview")
    with ThreadPoolExecutor(max_workers=5) as pool:
        legacy_hist = list(
            pool.map(lambda a: events.event_data(legacy_hist_deps, a, upcoming=False), history_args)
        )
        tuned_hist = list(
            pool.map(lambda a: events.event_data(tuned_hist_deps, a, upcoming=False), history_args)
        )
    assert tuned_hist[0]["data"]["total_items"] >= 2000
    for legacy_page, tuned_page in zip(legacy_hist, tuned_hist, strict=True):
        assert tuned_page["data"] == legacy_page["data"]
        assert tuned_page["evidence_id"] == legacy_page["evidence_id"]
        assert tuned_page["status"] == "ok"


def test_large_research_cold_read_avoids_full_seven_file_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_MAX_ARTIFACT_STORAGE", "chunked")
    store = ArtifactStore(tmp_path)
    assert store.immutable_artifacts.storage_mode == "chunked"
    _, total_research_bytes, coverage_bytes = _publish_large_research(store, ticker_count=60)
    assert total_research_bytes > 15 * 1024 * 1024
    assert coverage_bytes < 512 * 1024

    legacy_deps = AssistantDepsFactory(ArtifactStore(tmp_path), tool_profile="legacy").for_run(
        "research"
    )
    t0 = perf_counter()
    legacy_discover = tools.read_research_lens(
        _run_ctx(legacy_deps), tools.ResearchArgs(ticker="RSY010")
    )
    legacy_discover_ms = (perf_counter() - t0) * 1000

    tuned_deps = AssistantDepsFactory(ArtifactStore(tmp_path), tool_profile="tuned").for_run(
        "research"
    )
    t0 = perf_counter()
    tuned_discover = tools.read_research_lens(
        _run_ctx(tuned_deps), tools.ResearchArgs(ticker="RSY010")
    )
    tuned_discover_ms = (perf_counter() - t0) * 1000

    assert legacy_discover["status"] == "ok"
    assert tuned_discover["status"] == "ok"
    assert tuned_discover["data"]["available_lenses"] == legacy_discover["data"]["available_lenses"]
    assert tuned_discover["data"]["index_source"] == "coverage"
    assert turn_cache(legacy_deps.store).stats().physical_reads == 8
    assert turn_cache(tuned_deps.store).stats().physical_reads == 1
    assert tuned_discover_ms < 500.0
    assert tuned_discover_ms < legacy_discover_ms

    cold_lens_deps = AssistantDepsFactory(ArtifactStore(tmp_path), tool_profile="tuned").for_run(
        "research"
    )
    t0 = perf_counter()
    page1 = tools.read_research_lens(
        _run_ctx(cold_lens_deps), tools.ResearchArgs(ticker="RSY010", lens="technical", limit=10)
    )
    cold_lens_ms = (perf_counter() - t0) * 1000
    reads_after_page1 = turn_cache(cold_lens_deps.store).stats().physical_reads
    assert page1["status"] == "ok"
    assert reads_after_page1 == 2
    assert cold_lens_ms < 4000.0

    if page1["data"]["next_cursor"] is not None:
        page2 = tools.read_research_lens(
            _run_ctx(cold_lens_deps),
            tools.ResearchArgs(
                ticker="RSY010",
                lens="technical",
                limit=10,
                cursor=page1["data"]["next_cursor"],
            ),
        )
        assert page2["status"] == "ok"
        assert turn_cache(cold_lens_deps.store).stats().physical_reads == reads_after_page1
