"""Assert source-backed chronology over historical publications and account boundaries."""

from dataclasses import replace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pydantic_ai import ModelRetry
from trading_max.research.calendars.refresh import MACRO_KEY
from trading_max.research.news import NEWS_KEY
from trading_max_api.agent import events
from trading_max_api.agent.deps import AssistantDepsFactory
from trading_max_api.app import create_app
from trading_max_api.artifacts import ArtifactStore
from trading_max_api.config import Settings
from trading_max_api.credentials import InMemoryCredentialStore


def publish(
    store,
    headline="Synthetic release",
    *,
    eps_currency="USD",
    markers=None,
    earnings_dates=None,
    macro_boundary=False,
):
    from trading_max.research.analyst_evidence import earnings_events

    normalised = earnings_events(
        [
            {
                "Earnings Date": "2026-11-25",
                "EPS Estimate": 1.2,
                "Reported EPS": 1.0,
                "EPS Currency": eps_currency,
                "Fiscal Quarter Ending": "2026-09-30",
            }
        ],
        timezone="America/New_York",
        observed_at="2026-11-26T00:00:00Z",
    )
    raw = {
        "id": "provider-article",
        "title": headline,
        "publisher": "Fixture Press",
        "url": "https://example.org/article",
        "instant": "2026-11-26T00:30:10Z",
    }
    payloads = {
        NEWS_KEY: {
            "securities": {
                "ALFA": {"items": [raw], "as_of": "2026-11-26"},
                "BETA": {
                    "items": [{**raw, "url": raw["url"] + "?via=beta"}],
                    "as_of": "2026-11-26",
                },
                "WATCH": {"items": [], "as_of": "2026-11-26"},
            }
        },
        events.ANALYST: {
            "rows": [
                {
                    "ticker": "ALFA",
                    "analyst": {
                        "earningsEvents": normalised,
                        "reportingCurrency": "USD",
                        "upgradesDowngrades": [
                            {
                                "Firm": "Fixture Broker",
                                "GradeDate": "2026-11-25T11:53:22",
                                "Action": "down",
                                "ToGrade": "neutral",
                            }
                        ],
                    },
                }
            ]
        },
        events.EARNINGS: {
            "rows": [
                {
                    "ticker": "WATCH",
                    "calendar": {
                        "Earnings Date": earnings_dates or ["2026-11-26", "2026-11-27"],
                        "Ex-Dividend Date": "2026-11-26",
                        "Dividend Date": "2026-11-30",
                    },
                }
            ]
        },
        events.TECHNICAL: {
            "rows": [
                {"ticker": t, "exchange": "NMS", "timezone": "America/New_York"}
                for t in ["ALFA", "BETA", "WATCH"]
            ]
        },
        events.FINANCIALS: {
            "rows": [
                {
                    "ticker": "ALFA",
                    "financials": {
                        "evidence": {
                            "filings": [
                                {
                                    "date": "2026-11-25",
                                    "form": "10-Q",
                                    "title": "Synthetic disclosure",
                                    "url": "https://example.org/filing",
                                }
                            ],
                            "news": [
                                {
                                    "title": headline,
                                    "source": "Fixture Press",
                                    "url": raw["url"],
                                    "publishedAt": raw["instant"],
                                }
                            ],
                            "dividends": [
                                {
                                    "date": "2026-11-25",
                                    "amount": 1.5,
                                    "currency": "USD",
                                    "basis": "provider-adjusted-per-share",
                                }
                            ],
                        }
                    },
                }
            ]
        },
        events.MARKERS: {
            "rows": markers
            if markers is not None
            else [
                {
                    "ticker": "ALFA",
                    "fills": [
                        {
                            "at": "2026-11-25T13:00:00Z",
                            "account": "invest",
                            "side": "buy",
                            "quantity": 1,
                            "listing": "LSE:ALFA",
                        },
                        {
                            "at": "2026-11-25T14:00:00Z",
                            "account": "isa",
                            "side": "sell",
                            "quantity": 2,
                            "broker_ticker": "ALFAl_EQ",
                        },
                    ],
                }
            ]
        },
        "account/broker_snapshot_metrics.json": {
            "accounts": {
                code: {"positions": [{"ticker": ticker}]}
                for code, ticker in [("A", "ALFA"), ("B", "BETA")]
            }
        },
        MACRO_KEY: {
            "sources": {
                "hk": {
                    "as_of": "2026-11-25T00:00:00Z",
                    "events": [
                        {
                            "id": "calendar-observation",
                            "market": "HK",
                            "publisher": "C&SD",
                            "title_en": "Consumer prices",
                            "title_zh": "消费者价格",
                            "date": "2026-11-26",
                            "instant": None,
                            "timezone": "Asia/Hong_Kong",
                            "source_url": "https://example.org/calendar",
                            "credit": "C&SD",
                            "status": "provisional",
                        }
                    ],
                }
            }
        },
    }
    if macro_boundary:
        macro = payloads[MACRO_KEY]
        macro.update(window_start="2026-11-26", window_end="2026-11-30")
        macro["sources"]["hk"]["events"][0].update(
            market="US",
            date="2026-11-25",
            instant="2026-11-26T02:00:00+00:00",
            timezone="America/New_York",
        )
    return store.publish_typed(
        scope="research",
        source="synthetic",
        artifacts=[
            store.immutable_artifacts.put_json(key=k, payload=v) for k, v in payloads.items()
        ],
    )


def args(scope="household", **kw):
    return events.EventArgs(scope=scope, start="2026-11-25", end="2026-11-30", limit=20, **kw)


def test_news_and_trades_are_snapshot_and_account_bound(tmp_path):
    store = ArtifactStore(tmp_path)
    old = publish(store)
    deps = AssistantDepsFactory(store).for_run(timezone="America/New_York")
    publish(store, "Newer synthetic headline", eps_currency=None)
    result = events.event_data(deps, args("invest"), upcoming=False)
    rows = result["data"]["items"]
    revised = events.event_data(
        AssistantDepsFactory(store).for_run(), args("invest"), upcoming=False
    )
    missing = next(r for r in revised["data"]["items"] if r["kind"] == "earnings")
    assert missing["currency"] is missing["estimated_eps"] is missing["actual_eps"] is None
    assert "earnings_currency_unavailable" in revised["quality"]["issues"]
    assert result["snapshot_id"] == old.run_id and "leads" in result["data"]["news_basis"]
    assert all(row["evidence_id"].startswith("ev_") for row in rows)
    (headline,) = [r for r in rows if r["kind"] == "news"]
    assert (headline["title_en"], headline["local_date"], headline["role"]) == (
        "Synthetic release",
        "2026-11-25",
        "lead",
    )
    (fill,) = [r for r in rows if r["kind"] == "own_trade"]
    assert fill["account"] == "invest" and fill["quantity"] == 1
    assert fill["listing_verified"] is False
    legacy_exact = events.event_data(deps, args("invest", ticker="ALFA.L"), upcoming=False)
    assert all(r["kind"] != "own_trade" for r in legacy_exact["data"]["items"])
    assert "trade_listing_unresolved" in legacy_exact["quality"]["issues"]
    earnings = next(r for r in rows if r["kind"] == "earnings")
    assert earnings["fiscal_period"] == "2026-09-30"
    assert earnings["source_as_of"] == "2026-11-26T00:00:00Z"
    assert (earnings["estimated_eps"], earnings["actual_eps"], earnings["currency"]) == (
        1.2,
        1.0,
        "USD",
    )
    assert {r["kind"] for r in rows} == {
        "earnings",
        "dividend",
        "filing",
        "own_trade",
        "news",
        "rating_change",
    }
    assert (
        next(r for r in rows if r["kind"] == "rating_change")["instant"]
        == "2026-11-25T11:53:22+00:00"
    )
    household = events.event_data(deps, args(), upcoming=False)
    (story,) = [r for r in household["data"]["items"] if r["kind"] == "news"]
    assert story["tickers"] == ["ALFA", "BETA"]
    assert story["evidence_id"] == headline["evidence_id"]
    london = events.event_data(deps, args("isa", ticker="ALFA.L"), upcoming=False)
    assert [r["side"] for r in london["data"]["items"] if r["kind"] == "own_trade"] == ["sell"]
    with pytest.raises(ModelRetry):
        events.event_data(
            replace(deps, allowed_scopes=frozenset({"isa"})), args("invest"), upcoming=False
        )


def test_pinned_api_calendar_dates_and_early_close(tmp_path):
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    store = app.state.store
    manifest = publish(store)
    url = f"/v1/snapshots/{manifest.run_id}/events/upcoming"
    query = args().model_dump(exclude_none=True)
    with TestClient(app) as client:
        resp = client.get(url, params={**query, "timezone": "America/Los_Angeles"})
        assert resp.status_code == 200, resp.text
        result = resp.json()
        rows = result["data"]["items"]
        hk = next(r for r in rows if r["kind"] == "macro")
        assert hk["local_date"] == "2026-11-26" and hk["local_time"] is None
        assert next(r for r in rows if r["kind"] == "holiday")["date"] == "2026-11-26"
        half = next(r for r in rows if r["kind"] == "half_day")
        assert half["local_time"] == "2026-11-27T10:00:00-08:00"
        watch = [r for r in rows if r.get("ticker") == "WATCH"]
        assert {r["kind"] for r in watch} == {"earnings", "ex_dividend", "dividend_pay"}
        assert next(r for r in watch if r["kind"] == "earnings")["end_date"] == "2026-11-27"
        assert client.get(url, params={**query, "end": "2029-01-01"}).status_code == 422
        assert client.get(url, params={**query, "timezone": "unknown/zone"}).status_code == 422
        assert client.get(url.replace(manifest.run_id, "absent"), params=query).status_code == 404
        local = client.get(url, params={**query, "limit": 1}).json()
        assert (
            local["data"]["timezone"] == ZoneInfo("Europe/London").key
            and local["data"]["next_cursor"] == 1
        )
        assert {"news", "macro"} == {
            r["kind"] for r in client.get("/health").json()["eventRefreshes"]
        }


@pytest.mark.parametrize(
    ("market", "day", "expected"),
    [("US", "2026-11-25", 1), (None, "2026-11-26", 1), ("GB", "2026-11-25", 0)],
)
def test_macro_calendar_matches_full_rows_and_reads_only_macro(
    tmp_path, monkeypatch, market, day, expected
):
    store = ArtifactStore(tmp_path)
    publish(store, macro_boundary=True)
    query = {"scope": "invest", "market": market, "start": day, "end": day, "limit": 20}
    factory = AssistantDepsFactory(store)
    full = events.event_data(factory.for_run(), events.EventArgs(**query), upcoming=True)
    reads = []
    original = store.read_json

    def read(run_id, key):
        reads.append(key)
        return original(run_id, key)

    monkeypatch.setattr(store, "read_json", read)
    narrow = events.UpcomingEventArgs(**query, kinds=["macro"])
    result = events.event_data(factory.for_run(), narrow, upcoming=True)
    filtered = [row for row in full["data"]["items"] if row["kind"] == "macro"]
    assert result["data"]["items"] == filtered
    assert result["data"]["total_items"] == len(filtered) == expected
    assert reads == [MACRO_KEY]
    if market == "US":
        assert result["status"] == "partial"
        assert result["quality"]["issues"] == ["outside_published_macro_window"]
        assert filtered[0]["local_date"] == "2026-11-26"
        assert filtered[0]["status"] == "provisional"


def test_calendar_filters_dividends_and_exchange_before_pagination(tmp_path):
    store = ArtifactStore(tmp_path)
    publish(store)
    deps = AssistantDepsFactory(store).for_run()
    query = args().model_dump()
    with pytest.raises(ValidationError):
        events.UpcomingEventArgs(**query, kinds=["news"])
    full = events.event_data(deps, events.EventArgs(**query), upcoming=True)
    filtered = [
        row
        for row in full["data"]["items"]
        if row["kind"] in {"dividend", "ex_dividend", "dividend_pay", "holiday", "half_day"}
    ]
    selected = events.UpcomingEventArgs(**{**query, "limit": 1}, kinds=["dividend", "exchange"])
    page = events.event_data(deps, selected, upcoming=True)["data"]
    assert page["items"] == filtered[:1]
    assert page["total_items"] == len(filtered) > 1
    second = selected.model_copy(update={"cursor": page["next_cursor"]})
    assert events.event_data(deps, second, upcoming=True)["data"]["items"] == filtered[1:2]


def test_conflicting_fill_instrument_does_not_match_exact_listing(tmp_path):
    import pandas as pd
    from trading_max.analytics.ledger import transaction_marker_rows

    tx = pd.DataFrame(
        [
            {
                "Action": "Market buy",
                "Time": pd.Timestamp("2026-11-25T10:00:00Z"),
                "ISIN": "GB0000000001",
                "Ticker": symbol,
                "Shares": 1,
                "PriceN": 10,
                "TotalN": 10,
                "Currency (Total)": "GBP",
            }
            for symbol in ["ALFA", "ALFAl_EQ"]
        ]
    )
    markers = transaction_marker_rows(
        {"invest": tx}, [{"ticker": "ALFA", "broker_ticker": "ALFA_US_EQ", "isin": "US0000000001"}]
    )
    store = ArtifactStore(tmp_path)
    publish(store, markers=markers)
    deps = AssistantDepsFactory(store).for_run()

    def trades(ticker=None):
        result = events.event_data(deps, args("invest", ticker=ticker), upcoming=False)
        return [r for r in result["data"]["items"] if r["kind"] == "own_trade"], result["quality"][
            "issues"
        ]

    all_rows, _ = trades()
    assert len(all_rows) == 2
    empty, issues = trades("ALFA")
    assert empty == [] and "trade_listing_unresolved" in issues
    (london,), _ = trades("ALFA.L")
    assert london["ticker"] == "ALFA.L"


def test_later_revision_and_cancellation_supersede_outside_window():
    row = {
        "date": "2026-11-20",
        "id": "release",
        "publisher": "ONS",
        "title_en": "Retail",
        "status": "finalised",
    }
    for status in ("cancelled", "finalised"):
        payload = {
            "sources": {
                "old": {"as_of": "2026-11-17T12:00:00Z", "events": [row]},
                "new": {
                    "as_of": "2026-11-18T12:00:00Z",
                    "events": [{**row, "status": status, "date": "2026-11-25"}],
                },
            }
        }
        assert events._macros(payload, "2026-11-19", "2026-11-21", []) == []
        assert events._macros(payload, "2026-11-25", "2026-11-25", [])[0]["status"] == status


def test_ons_month_precision_licence_and_failed_partition_reach_api_and_agent(tmp_path):
    from datetime import UTC, date, datetime
    from pathlib import Path

    from trading_max.domain import ArtifactQuality
    from trading_max.research.calendars.catalog import sources
    from trading_max.research.calendars.refresh import MACRO_STATUS_KEY, refresh_calendar

    fixture = (
        Path(__file__).resolve().parents[3]
        / "hub/backend/tests/fixtures/calendars/ons-precision.json"
    )
    publishers = [s for s in sources(date(2026, 11, 18)) if s.parser == "ons"]

    def fetch(url):
        if "type-cancelled" in url:
            raise ValueError("unavailable")
        return fixture.read_bytes()

    clock = datetime(2026, 11, 18, 11, tzinfo=UTC)
    calendar = refresh_calendar({}, clock, fetch, catalog=lambda _: publishers)
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    store = app.state.store
    ref = store.immutable_artifacts.put_json(key=MACRO_KEY, payload=calendar)
    diag = store.immutable_artifacts.put_json(
        key=MACRO_STATUS_KEY,
        payload={
            "sources": {
                k: {x: y for x, y in r.items() if x != "events"}
                for k, r in calendar["sources"].items()
            }
        },
        quality=ArtifactQuality(status="warning", warnings=["ons-cancelled"]),
    )
    manifest = store.publish_typed(scope="research", source="synthetic", artifacts=[ref, diag])
    query = events.EventArgs(scope="invest", start="2026-12-03", end="2026-12-03")
    direct = events.event_data(AssistantDepsFactory(store).for_run(), query, upcoming=True)
    (agent,) = direct["data"]["items"]
    with TestClient(app) as client:
        result = client.get(
            f"/v1/snapshots/{manifest.run_id}/events/upcoming",
            params=query.model_dump(exclude_none=True),
        ).json()
        (api,) = result["data"]["items"]
        (health,) = client.get("/health").json()["eventRefreshes"]
    for reading in (agent, api):
        assert (
            reading["date"] == reading["local_date"] == "2026-12" and reading["local_time"] is None
        )
        assert reading["licence_url"].endswith("/open-government-licence/version/3/")
    (failure,) = health["failures"]
    assert failure == {
        "source": "Office for National Statistics (ons-cancelled)",
        "checkedAt": "2026-11-18T11:00:00Z",
    }


def test_cfd_symbol_without_a_venue_stays_in_account_chronology(tmp_path):
    store = ArtifactStore(tmp_path)
    rows = [
        {
            "symbol": "ALFA",
            "record_type": "Order",
            "order_status": "EXECUTED",
            "occurred_at": "2026-11-25T10:00:00Z",
            "units": 2,
        }
    ]
    artifact = store.immutable_artifacts.put_json(key=events.CFD_LEDGER, payload={"events": rows})
    store.publish_typed(scope="research", source="synthetic", artifacts=[artifact])
    deps = AssistantDepsFactory(store).for_run()
    whole = events.event_data(deps, args("cfd"), upcoming=False)
    assert [r["ticker"] for r in whole["data"]["items"]] == ["ALFA"]
    exact = events.event_data(deps, args("cfd", ticker="ALFA"), upcoming=False)
    assert exact["data"]["items"] == [] and "trade_listing_unresolved" in exact["quality"]["issues"]


def test_analyst_lens_retains_eps_with_unpublished_currency(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import yfinance as yf
    from trading_max.research.analyst_evidence import earnings_events
    from trading_max.research.fundamentals import _frame_to_records

    html = """<table>
      <thead><tr><th>Symbol</th><th>Company</th><th>Earnings Date</th>
      <th>EPS Estimate</th><th>Reported EPS</th></tr></thead>
      <tbody><tr><td>ALFA</td><td>Synthetic</td><td>November 25, 2026 at 4 PM EST</td>
      <td>1.2</td><td>1.1</td></tr></tbody></table>"""
    proxy = yf.Ticker("ALFA")
    monkeypatch.setattr(
        type(proxy._data), "cache_get", lambda self, url: SimpleNamespace(text=html)
    )
    observations = earnings_events(
        _frame_to_records(proxy.get_earnings_dates(limit=40)), timezone="America/New_York"
    )
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    store = app.state.store
    analyst = {"earningsEvents": observations, "reportingCurrency": "USD"}
    ref = store.immutable_artifacts.put_json(
        key=events.ANALYST, payload={"rows": [{"ticker": "ALFA", "analyst": analyst}]}
    )
    store.publish_typed(scope="research", source="synthetic", artifacts=[ref])
    with TestClient(app) as client:
        lens = client.get("/v1/research/ALFA/lens/analyst")
        assert lens.status_code == 200, lens.text
        (reported,) = lens.json()["analyst"]["earningsEvents"]
    assert (reported["actualEps"], reported["estimatedEps"], reported["currency"]) == (
        1.1,
        1.2,
        None,
    )
    result = events.event_data(
        AssistantDepsFactory(store).for_run(), args(ticker="ALFA"), upcoming=False
    )
    (reading,) = result["data"]["items"]
    assert reading["status"] == "reported"
    assert reading["actual_eps"] is reading["estimated_eps"] is reading["currency"] is None
    assert "earnings_currency_unavailable" in result["quality"]["issues"]


def test_fill_sharing_isin_with_a_different_listing_keeps_its_source_ticker(tmp_path):
    import pandas as pd
    from trading_max.analytics.ledger import transaction_marker_rows

    isin = "GB0000000001"
    tx = pd.DataFrame(
        [
            {
                "Action": "Market buy",
                "Time": pd.Timestamp("2026-11-25T10:00:00Z"),
                "ISIN": isin,
                "Ticker": ticker,
                "Shares": 1,
                "PriceN": 10,
                "TotalN": 10,
                "Currency (Total)": "GBP",
            }
            for ticker in ("ABCEU", "ABCl_EQ", "ABC_US_EQ")
        ]
    )
    markers = transaction_marker_rows(
        {"isa": tx}, [{"ticker": "ABC", "broker_ticker": "ABCl_EQ", "isin": isin}]
    )
    assert sorted([f["broker_ticker"] for f in m["fills"]] for m in markers) == [
        ["ABCEU"],
        ["ABC_US_EQ"],
        ["ABCl_EQ"],
    ]
    store = ArtifactStore(tmp_path)
    publish(store, markers=markers)
    deps = AssistantDepsFactory(store).for_run()
    exact = events.event_data(deps, args("isa", ticker="ABC.L"), upcoming=False)
    assert [r["ticker"] for r in exact["data"]["items"] if r["kind"] == "own_trade"] == ["ABC.L"]
    assert "trade_listing_unresolved" in exact["quality"]["issues"]
    account = events.event_data(deps, args("isa"), upcoming=False)
    assert sorted(
        (r["ticker"], r["listing_verified"])
        for r in account["data"]["items"]
        if r["kind"] == "own_trade"
    ) == [("ABC", True), ("ABC.L", True), ("ABCEU", False)]
    us = events.event_data(deps, args("isa", ticker="ABC"), upcoming=False)
    assert [r["ticker"] for r in us["data"]["items"] if r["kind"] == "own_trade"] == ["ABC"]


@pytest.mark.parametrize("order", ["active-first", "cancelled-first"])
def test_macro_uses_last_success_before_cancellation_tiebreak(order):
    row = {"id": "release", "publisher": "ONS", "title_en": "Retail", "date": "2026-11-25"}
    active = {"as_of": "2026-11-18T12:00:00+00:00", "events": [{**row, "status": "provisional"}]}
    cancelled = {
        "as_of": "2026-11-18T12:30:00+01:00",
        "checked_at": "2026-11-19T12:00:00Z",
        "error": "Timeout",
        "events": [{**row, "status": "cancelled"}],
    }
    sources = {"ons-upcoming": active, "ons-cancelled": cancelled}
    if order == "cancelled-first":
        sources = dict(reversed(sources.items()))

    def status():
        issues = []
        payload = {"sources": sources}
        day = row["date"]
        (result,) = events._macros(payload, day, day, issues)
        records, source_issues = events._macro_table(payload)
        assert list(events._macros_windowed(payload, records, day, day, None)) == [result]
        assert list(source_issues) == issues
        assert issues == ["ons-cancelled_refresh_failed"]
        return result["status"]

    assert status() == "provisional"
    cancelled["as_of"] = "2026-11-18T12:00:00Z"
    assert status() == "cancelled"
    cancelled["as_of"] = None
    assert status() == "provisional"


def publish_headlines(store, feeds):
    data = {
        events.NEWS_KEY: {
            "securities": {t: {"items": rows, "as_of": "2026-11-26"} for t, rows in feeds.items()}
        },
        "account/broker_snapshot_metrics.json": {
            "accounts": {"A": {"positions": [{"ticker": t} for t in feeds]}}
        },
    }
    store.publish_typed(
        scope="research",
        source="synthetic",
        artifacts=[
            store.immutable_artifacts.put_json(key=key, payload=value)
            for key, value in data.items()
        ],
    )


def test_news_merges_shared_urls_and_provider_ids_across_holdings(tmp_path):
    store = ArtifactStore(tmp_path)

    def headline(article, path):
        return {
            "id": article,
            "url": f"https://example.org/{path}",
            "title": "Synthetic release",
            "publisher": "Fixture Press",
            "date": "2026-11-25",
        }

    feeds = {
        "ALFA": [headline("a", "original")],
        "BETA": [headline("b", "syndicated"), headline("unrelated", "other")],
        "GAMMA": [headline("b", "original")],
    }
    publish_headlines(store, feeds)
    result = events.event_data(
        AssistantDepsFactory(store).for_run(), args("invest"), upcoming=False
    )
    stories = [r for r in result["data"]["items"] if r["kind"] == "news"]
    assert sorted(r["tickers"] for r in stories) == [["ALFA", "BETA", "GAMMA"], ["BETA"]]
    assert len({r["evidence_id"] for r in stories}) == 2
    evidence = next(r["evidence_id"] for r in stories if "ALFA" in r["tickers"])
    for ticker in feeds:
        scoped = events.event_data(
            AssistantDepsFactory(store).for_run(), args(ticker=ticker), upcoming=False
        )
        (same,) = [
            r
            for r in scoped["data"]["items"]
            if r["kind"] == "news" and r["source_url"] != "https://example.org/other"
        ]
        assert same["evidence_id"] == evidence and same["tickers"] == [ticker]


@pytest.mark.parametrize("timed_ticker", ["ALFA", "BETA"])
def test_timed_headline_sets_the_merged_articles_local_date(tmp_path, timed_ticker):
    store = ArtifactStore(tmp_path)
    date_only = {
        "id": "synthetic-article",
        "url": "https://example.org/date-only",
        "title": "Date-only copy",
        "publisher": "Fixture Press",
        "date": "2026-11-18",
    }
    timed = {
        **date_only,
        "url": "https://example.org/timed",
        "title": "Timed copy",
        "instant": "2026-11-18T00:30:00Z",
    }
    publish_headlines(
        store, {t: [timed if t == timed_ticker else date_only] for t in ("ALFA", "BETA")}
    )

    def news(day, timezone, ticker=None):
        deps = AssistantDepsFactory(store).for_run(timezone=timezone)
        query = events.EventArgs(scope="invest", start=day, end=day, ticker=ticker)
        result = events.event_data(deps, query, upcoming=False)
        return [r for r in result["data"]["items"] if r["kind"] == "news"]

    (ny,) = news("2026-11-17", "America/New_York")
    assert (ny["local_time"], ny["title_en"], ny["source_url"]) == (
        "2026-11-17T19:30:00-05:00",
        timed["title"],
        timed["url"],
    )
    assert ny["tickers"] == ["ALFA", "BETA"]
    assert news("2026-11-18", "America/New_York") == []
    (london,) = news("2026-11-18", "Europe/London")
    (single,) = news("2026-11-17", "America/New_York", timed_ticker)
    assert london["evidence_id"] == ny["evidence_id"] == single["evidence_id"]
    assert single["tickers"] == [timed_ticker]


def test_cited_earnings_row_survives_replacement_and_expires_after_retention(tmp_path, monkeypatch):
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    writer = ArtifactStore(tmp_path)
    original = publish(writer, earnings_dates=["2026-02-04"])
    query = {"scope": "broker_total", "ticker": "WATCH", "start": "2026-02-01", "end": "2026-02-28"}

    def get(client, publication):
        return client.get(f"/v1/snapshots/{publication.run_id}/events/upcoming", params=query)

    def earnings(response):
        assert response.status_code == 200
        return next(row for row in response.json()["data"]["items"] if row["kind"] == "earnings")

    with TestClient(app) as client:
        cited = earnings(get(client, original))
        replacement = publish(writer, earnings_dates=["2026-02-12"])
        assert earnings(get(client, replacement))["date"] == "2026-02-12"
        assert cited["date"] == "2026-02-04" and earnings(get(client, original)) == cited
        monkeypatch.setenv("TRADING_MAX_SNAPSHOT_KEEP_MONTHLY", "0")
        assert original.run_id in writer.prune_snapshots(keep_recent=1)
        assert get(client, original).status_code == 404


def test_citation_reads_one_matching_published_holding_event(tmp_path, monkeypatch):
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    store = ArtifactStore(tmp_path)
    original = publish(store, earnings_dates=["2026-02-04"])
    with TestClient(app) as client:
        events_url = f"/v1/snapshots/{original.run_id}/events"
        rows = client.get(
            events_url + "/upcoming",
            params={
                "scope": "household",
                "ticker": "WATCH",
                "start": "2026-02-03",
                "end": "2026-02-05",
            },
        ).json()["data"]["items"]
        earned = next(row for row in rows if row["kind"] == "earnings")
        query = {"ticker": "WATCH", "kind": "earnings", "event_id": earned["evidence_id"]}

        def read(params):
            return client.get(events_url + "/cited", params=params)

        assert read(query).json() == earned
        for invalid in (
            {"scope": "household", "start": "2026-01-01", "end": "2026-12-31"},
            {"ticker": "WATCH", "kind": "earnings"},
            {**query, "scope": "household"},
            {**query, "research_event_id": "different"},
        ):
            assert read(invalid).status_code == 422
        for wrong in ({"ticker": "ALFA"}, {"kind": "ex_dividend"}, {"event_id": "ev_wrong"}):
            assert read(query | wrong).status_code == 404
        publish(store, earnings_dates=["2026-02-12"])
        assert read(query).json() == earned
        monkeypatch.setenv("TRADING_MAX_SNAPSHOT_KEEP_MONTHLY", "0")
        assert original.run_id in store.prune_snapshots(keep_recent=1)
        assert read(query).status_code == 404


def test_recorded_event_citation_matches_its_row_listing_and_retained_publication(
    tmp_path, monkeypatch
):
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    writer = ArtifactStore(tmp_path)
    original = publish(writer)
    deps = AssistantDepsFactory(writer).for_run()
    record = events.event_data(
        deps,
        events.EventArgs(scope="invest", ticker="ALFA", start="2026-11-24", end="2026-11-26"),
        upcoming=False,
    )
    rows = [r for r in record["data"]["items"] if r["kind"] in {"earnings", "rating_change"}]
    assert {r["kind"] for r in rows} == {"earnings", "rating_change"}
    newer = publish(writer, headline="Later publication")
    with TestClient(app) as client:
        for row in rows:
            path = f"/v1/snapshots/{original.run_id}/events/cited"
            query = {"ticker": "ALFA", "kind": row["kind"], "event_id": row["evidence_id"]}
            response = client.get(path, params=query)
            assert response.status_code == 200
            assert response.json()["evidence_id"] == row["evidence_id"]
            if row["kind"] == "earnings":
                assert response.json()["actual_eps"] == 1
                assert response.json()["estimated_eps"] == 1.2
                assert response.json()["currency"] == "USD"
            assert client.get(path, params=query | {"ticker": "OTHER"}).status_code == 404
            assert (
                client.get(path.replace(original.run_id, newer.run_id), params=query).status_code
                == 404
            )
        monkeypatch.setenv("TRADING_MAX_SNAPSHOT_KEEP_MONTHLY", "0")
        assert original.run_id in writer.prune_snapshots(keep_recent=1)
        assert client.get(path, params=query).status_code == 404


@pytest.mark.parametrize(
    ("ticker", "kind"),
    [
        ("WATCH", "ex_dividend"),
        ("WATCH", "dividend_pay"),
        ("ALFA", "dividend"),
        ("ALFA", "earnings"),
    ],
)
def test_cited_holding_event_returns_the_original_single_row(tmp_path, ticker, kind):
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    store = ArtifactStore(tmp_path)
    original = publish(store)
    deps = AssistantDepsFactory(store).for_run()
    items = events.event_data(deps, args(ticker=ticker), upcoming=False)["data"]["items"]
    cited = next(row for row in items if row["kind"] == kind)
    query = {"ticker": ticker, "kind": kind, "event_id": cited["evidence_id"]}
    publish(store)
    path = f"/v1/snapshots/{original.run_id}/events/cited"
    with TestClient(app) as client:
        response = client.get(path, params=query)
        assert response.status_code == 200
        assert response.json() == cited
        assert client.get(path, params=query | {"event_id": "ev_missing"}).status_code == 404


@pytest.mark.parametrize("kinds", [None, ["exchange"], ["dividend", "exchange"]])
def test_bound_market_calendar_row_reopens_with_the_original_arguments(tmp_path, kinds):
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    publish(app.state.store)
    deps = app.state.assistant.deps_for_run("research", "Europe/London")
    day = "2026-11-27"
    args = events.UpcomingEventArgs(
        ticker="ALFA", market="US", start=day, end=day, scope="broker_total", kinds=kinds
    )
    response = events.event_data(deps, args, upcoming=True)
    rows = response["data"]["items"]
    assert any(row["kind"] == "half_day" for row in rows), rows
    row = next(row for row in rows if row["kind"] == "half_day")
    params = {
        "tool": "upcoming_events",
        "scope": args.scope,
        "start": day,
        "end": day,
        "timezone": "Europe/London",
        "eventTicker": "ALFA",
        "eventId": row["evidence_id"],
        "market": "US",
        "event": "half_day",
        "evidenceId": response["evidence_id"],
        "snapshotId": deps.snapshot_id,
    }
    if kinds:
        params["kinds"] = kinds
    reopened = TestClient(app).get("/v1/research/MARKET/citation", params=params)
    assert reopened.status_code == 200, (reopened.status_code, row["date"], row["market"])
    assert reopened.json()["output"]["data"]["items"] == rows
    assert (
        TestClient(app)
        .get("/v1/research/MARKET/citation", params={**params, "market": "GB"})
        .status_code
        == 404
    )


def test_earnings_eligibility_survives_the_financials_summary(tmp_path):
    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    publish(app.state.store)
    client = TestClient(app)
    summary = client.get("/v1/research/ALFA/lens/fundamentals?detail=summary").json()
    assert summary["analyst"] is None
    assert summary["earningsBriefEligible"] is True
    assert client.get("/v1/research/ALFA/lens/analyst").json()["earningsBriefEligible"] is True
    assert (
        client.get("/v1/research/BETA/lens/fundamentals?detail=summary").json()[
            "earningsBriefEligible"
        ]
        is False
    )


def test_current_scheduled_publication_reserves_space_for_a_ratings_only_lens(tmp_path):
    import json

    from trading_max_api.agent.research_roles import SecurityContext
    from trading_max_api.agent.roles import role_registry

    from .test_assistant_settings import _enable, _register

    app = create_app(Settings(data_root=tmp_path), credential_store=InMemoryCredentialStore())
    store = app.state.store
    publication = store.publish_typed(
        scope="research",
        source="synthetic",
        artifacts=[
            store.immutable_artifacts.put_json(
                key=events.ANALYST,
                payload={
                    "rows": [
                        {
                            "ticker": "ALFA",
                            "analyst": {"recommendations": [{"period": "0m", "buy": 2}]},
                        }
                    ]
                },
            )
        ],
    )
    repo = app.state.settings_repository
    _register(repo, "openai", "gpt-5.6-luna")
    _enable(repo, "openai/gpt-5.6-luna")
    client = TestClient(app)
    lens = "/v1/research/ALFA/lens/analyst"
    assert not client.get(lens).json()["earningsBriefEligible"]
    role = role_registry()["earnings-brief"]
    context = SecurityContext(ticker="ALFA")
    with app.state.assistant_readings.database.transaction() as db:
        db.execute(
            "INSERT INTO assistant_readings VALUES (?, ?, ?, ?, ?)",
            (
                "scheduled:" + role.cache_id,
                role.object_key(context),
                "observed",
                publication.created_at.isoformat(),
                json.dumps(
                    {
                        "role": role.id,
                        "snapshotId": publication.run_id,
                        "version": "observed",
                        "asOf": publication.created_at.isoformat(),
                        "lines": [
                            {
                                "zh": "观测。",
                                "en": "Observation.",
                                "evidence": {
                                    "tool": "research_earnings",
                                    "source": "financials",
                                    "evidenceId": "ev_observed",
                                },
                            }
                        ],
                    }
                ),
            ),
        )
    ratings = client.get(lens).json()
    assert ratings["analyst"]["recommendations"] == [{"period": "0m", "buy": 2}]
    assert ratings["earningsBriefEligible"]

    async def ready():
        return {"ready": True}

    app.state.assistant.check_ready = ready
    query = {
        "context": {"ticker": "ALFA"},
        "snapshotId": publication.run_id,
        "latest": True,
        "cachedOnly": True,
    }
    response = client.post("/v1/assistant/roles/earnings-brief/reading", json=query)
    assert json.loads(response.text)["type"] == "result"


@pytest.mark.parametrize("mode", ["calendar", "timeline"])
def test_calendar_window_validator_reports_start_end_and_fixed_rule_for_both_tools(tmp_path, mode):
    import asyncio
    import json

    from pydantic import ValidationError
    from pydantic_ai.messages import (
        ModelResponse,
        RetryPromptPart,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
    )
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.settings import ModelSettings
    from trading_max_api.agent import tools as agent_tools
    from trading_max_api.agent.runtime import build_assistant_agent

    with pytest.raises(ValidationError) as exc_info:
        events.EventArgs(scope="invest", start="2023-01-01", end="2026-01-01")
    assert exc_info.value.errors()[0]["type"] == "calendar_window_bounds"

    store = ArtifactStore(tmp_path)
    publish(store)
    deps = AssistantDepsFactory(store).for_run("overview")
    seen_parts: list[object] = []
    step = {"count": 0}

    def scripted(messages, _info):
        step["count"] += 1
        if step["count"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "read_events",
                        {
                            "mode": mode,
                            "scope": "invest",
                            "start": "2023-01-01",
                            "end": "2026-01-01",
                        },
                        tool_call_id="call_cal_bounds",
                    )
                ]
            )
        seen_parts.extend(messages[-1].parts)
        return ModelResponse(parts=[TextPart("Adjusted calendar range.")])

    agent = build_assistant_agent([agent_tools.build_assistant_toolset()])
    result = asyncio.run(
        agent.run(
            "Check events",
            deps=deps,
            model=FunctionModel(scripted),
            model_settings=ModelSettings(tool_choice="auto"),
        )
    )
    assert "Adjusted calendar range." in result.output
    retries = [
        p
        for p in seen_parts
        if (
            isinstance(p, RetryPromptPart)
            or (isinstance(p, ToolReturnPart) and getattr(p, "outcome", None) == "retried")
        )
        and p.tool_call_id == "call_cal_bounds"
    ]
    assert len(retries) == 1
    assert json.loads(str(retries[0].content)) == {
        "error_code": "tool_invalid_arguments",
        "retryable": True,
        "next_action": "correct_arguments",
        "invalid": ["start", "end"],
        "message": "Choose an ordered window of at most 366 calendar days.",
    }
