from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx2
import pytest
from fastapi.testclient import TestClient
from trading_max.credentials import CredentialReadTimeout, CredentialStoreLocked
from trading_max_api.app import create_app
from trading_max_api.config import Settings
from trading_max_api.credentials import (
    CredentialStoreError,
    InMemoryCredentialStore,
    KeyringCredentialStore,
)
from trading_max_api.routes import settings as settings_routes


@pytest.fixture
def boundary_client(tmp_path):
    app = create_app(
        Settings(data_root=tmp_path, api_token="test-token"),
        credential_store=InMemoryCredentialStore(),
    )
    with TestClient(app, base_url="http://127.0.0.1:8421") as client:
        client.headers["Authorization"] = "Bearer test-token"
        yield client


@pytest.mark.parametrize(
    "path,payload",
    [
        (
            "/v1/settings/integrations/trading212/invest/test",
            {"apiKeyId": "id", "secretKey": "synthetic-secret" * 100},
        ),
        (
            "/v1/settings/llm/providers/opencode/test",
            {"apiKey": "synthetic-secret" * 100, "model": "deepseek-v4-flash"},
        ),
        (
            "/v1/settings/llm/providers/deepseek",
            {"apiKey": "synthetic-secret", "validationToken": "receipt"},
        ),
    ],
)
def test_credential_validation_never_echoes_request_fields(boundary_client, path, payload):
    response = boundary_client.request(
        "PUT" if path.endswith("deepseek") else "POST", path, json=payload
    )
    assert response.status_code == 422
    assert "synthetic-secret" not in response.text
    assert all(set(error) == {"loc", "type", "msg"} for error in response.json()["detail"])


def test_malformed_llm_json_does_not_echo_credentials(boundary_client):
    response = boundary_client.post(
        "/v1/settings/llm/providers/opencode/test",
        content='{"apiKey":"synthetic-secret",',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert "synthetic-secret" not in response.text


def test_llm_provider_test_uses_production_settings_rate_limit(boundary_client, monkeypatch):
    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    calls = []
    monkeypatch.setattr(
        settings_routes,
        "_check_openai_compatible_connection",
        lambda **kwargs: calls.append(True) or "synthetic success",
    )
    for _ in range(30):
        response = boundary_client.post(
            "/v1/settings/llm/providers/opencode/test",
            json={"apiKey": "synthetic-secret", "model": "deepseek-v4-flash"},
        )
        assert response.status_code == 200
    limited = boundary_client.post(
        "/v1/settings/llm/providers/opencode/test",
        json={"apiKey": "synthetic-secret", "model": "deepseek-v4-flash"},
    )
    assert limited.status_code == 429
    assert len(calls) == 30


@pytest.mark.parametrize("host", ["[::1]:8421", "localhost:8421", "LOCALHOST:8421"])
def test_production_accepts_supported_loopback_hosts(boundary_client, monkeypatch, host):
    monkeypatch.setenv("TRADING_MAX_ENV", "production")
    assert boundary_client.get("/health", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("provider", ["trading212", "deepseek"])
def test_legacy_credential_save_returns_safe_store_failure(boundary_client, monkeypatch, provider):
    if provider == "trading212":
        path = "/v1/settings/integrations/trading212/invest"
        payload = {"apiKeyId": "synthetic-id", "secretKey": "synthetic-secret"}
        monkeypatch.setattr(settings_routes, "_test_trading212", lambda *args, **kwargs: "OK")
    else:
        path = "/v1/settings/integrations/deepseek"
        payload = {"apiKey": "synthetic-secret", "model": "deepseek-chat"}
        monkeypatch.setattr(settings_routes, "_check_deepseek_connection", lambda **kwargs: "OK")
    tested = boundary_client.post(path + "/test", json=payload)
    assert tested.status_code == 200

    def fail_store(*args):
        raise CredentialStoreError("synthetic credential store failure")

    monkeypatch.setattr(boundary_client.app.state.credential_store, "put", fail_store)
    saved = boundary_client.put(
        path, json={**payload, "validationToken": tested.json()["validationToken"]}
    )
    assert saved.status_code == 503
    assert saved.json()["detail"]["code"] == "credential_store_unavailable"
    assert "synthetic-secret" not in saved.text
    assert (
        boundary_client.app.state.settings_repository.get_integration(
            provider, "invest" if provider == "trading212" else None
        )
        is None
    )


def test_keyring_write_failure_does_not_put_secrets_in_process_arguments(monkeypatch):
    store = object.__new__(KeyringCredentialStore)
    store.service = "synthetic-service"

    def fail_write(*args):
        raise RuntimeError("synthetic keyring failure")

    store._keyring = SimpleNamespace(set_password=fail_write)
    invocations = []
    monkeypatch.setattr(store, "_security", lambda *args: invocations.append(args))
    with pytest.raises(CredentialStoreError, match="credential store is unavailable"):
        store.put("synthetic-reference", "synthetic-secret")
    assert not invocations


def test_invalid_live_refresh_returns_client_error_without_enqueuing(boundary_client):
    response = boundary_client.post("/v1/jobs/refresh", json={"scope": "live", "skipSync": True})
    assert response.status_code == 422
    assert boundary_client.app.state.jobs.list() == []


def test_unknown_job_log_returns_not_found(boundary_client):
    response = boundary_client.get("/v1/jobs/not-a-job/log")
    assert response.status_code == 404
    assert json.loads(response.text)["detail"]


def test_job_outcomes_route_is_not_read_as_a_job_id(boundary_client):
    response = boundary_client.get("/v1/jobs/outcomes?days=7")
    assert response.status_code == 200
    payload = response.json()
    assert payload["totals"] == {"succeeded": 0, "failed": 0, "interrupted": 0, "cancelled": 0}
    assert payload["causes"] == []
    assert boundary_client.get("/v1/jobs/outcomes?days=0").status_code == 422


def test_history_lookup_only_returns_public_refresh_jobs(boundary_client):
    queue = boundary_client.app.state.jobs.queue
    queue.enqueue("research", job_id="synthetic-system", trigger="system")
    queue.enqueue("cfd", job_id="synthetic-refresh")
    legacy = boundary_client.get("/v1/jobs/synthetic-system")
    assert legacy.status_code == 200
    assert legacy.json()["trigger"] == "on_demand"
    assert legacy.json()["stages"] == []
    for job_id in ("synthetic-system", "missing"):
        hidden = boundary_client.get(f"/v1/job-history/{job_id}")
        assert hidden.status_code == 404
        assert hidden.json() == {"detail": {"code": "job_history_not_found"}}
    lookup = boundary_client.get("/v1/job-history/synthetic-refresh")
    assert lookup.status_code == 200
    assert lookup.json()["jobId"] == "synthetic-refresh"


@pytest.mark.parametrize("job_id", ["synthetic.task", "é", "a" * 129])
def test_history_lookup_rejects_invalid_job_ids(boundary_client, monkeypatch, job_id):
    looked_up = []

    def find_job(candidate, **kwargs):
        looked_up.append(candidate)
        raise FileNotFoundError("Synthetic task not found")

    monkeypatch.setattr(boundary_client.app.state.jobs, "get", find_job)
    response = boundary_client.get(f"/v1/job-history/{job_id}")
    assert not looked_up
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["path", "job_id"]


@pytest.mark.parametrize("job_id", ["A", "Z0_-" * 32])
def test_history_lookup_accepts_valid_job_id_boundaries(boundary_client, job_id):
    response = boundary_client.get(f"/v1/job-history/{job_id}")
    assert response.status_code == 404
    assert response.json() == {"detail": {"code": "job_history_not_found"}}


def test_latest_terminal_jobs_are_independent_of_recent_history(boundary_client):
    queue = boundary_client.app.state.jobs.queue

    def latest():
        response = boundary_client.get("/v1/jobs?limit=12")
        assert response.status_code == 200
        payload = response.json()
        return payload["jobs"], {job["scope"]: job for job in payload["latestTerminalJobs"]}

    assert latest() == ([], {})
    queue.enqueue("cfd", job_id="cfd-failed")
    assert queue.claim("test-worker") is not None
    queue.fail(
        "cfd-failed", "test-worker", error_code="cfd.fixture", error_message="Synthetic CFD failure"
    )
    for index in range(13):
        job = queue.enqueue("live", job_id=f"live-{index}", trigger="live")
        assert queue.claim("test-worker") is not None
        queue.complete(job.job_id, "test-worker", snapshot_run_id="synthetic")
    queue.enqueue("cfd", job_id="cfd-retry")

    recent, terminal = latest()
    assert len(recent) == 12 and "cfd-failed" not in {job["jobId"] for job in recent}
    assert terminal["cfd"]["jobId"] == "cfd-failed"
    assert terminal["cfd"]["error"] == "cfd.fixture"
    assert terminal["live"]["jobId"] == "live-12"

    assert queue.claim("test-worker") is not None
    assert latest()[1]["cfd"]["status"] == "failed"
    queue.complete("cfd-retry", "test-worker", snapshot_run_id="synthetic")
    assert latest()[1]["cfd"]["status"] == "succeeded"


def test_empty_installation_can_enable_live_schedule_without_restart(boundary_client, monkeypatch):
    import threading

    app = boundary_client.app
    assert app.state.store.latest_manifest() is None
    for name in ("scheduler", "intraday_scheduler", "performance_scheduler"):
        scheduler = getattr(app.state, name)
        assert scheduler._thread is not None and scheduler._thread.is_alive()
    submitted = threading.Event()
    calls = []

    def submit(scope, **kwargs):
        calls.append((scope, kwargs["trigger"]))
        submitted.set()

    monkeypatch.setattr(app.state.jobs, "submit", submit)
    response = boundary_client.put("/v1/settings/automation", json={"liveEnabled": True})
    assert response.status_code == 200
    assert submitted.wait(2)
    assert calls[0] == ("live", "live")


def test_cached_research_status_ages_without_new_snapshot(
    boundary_client, research_root, typed_fixture, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from trading_max_api import app as app_module
    from trading_max_api import research as research_module

    typed_fixture(research_root, boundary_client.app.state.store)
    clock = [datetime.now(UTC)]

    class ResearchClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(app_module, "datetime", ResearchClock)
    monkeypatch.setattr(research_module, "datetime", ResearchClock)
    for endpoint in ("/v1/research/shell", "/v1/research"):
        first = boundary_client.get(endpoint).json()
        technical = next(a for a in first["status"]["artifacts"] if a["kind"] == "technical")
        assert technical["freshness"] == "fresh"
    clock[0] += timedelta(days=10)
    for endpoint in ("/v1/research/shell", "/v1/research"):
        later = boundary_client.get(endpoint).json()
        technical = next(a for a in later["status"]["artifacts"] if a["kind"] == "technical")
        assert technical["freshness"] == "stale"


def test_research_overview_keeps_exchange_qualified_selection(
    boundary_client, research_root, typed_fixture
):
    from trading_max_api.models import SecuritySearchResult

    app = boundary_client.app
    typed_fixture(research_root, app.state.store)
    for ticker in ("BE", "XUSE.L"):
        app.state.watchlist.add(
            SecuritySearchResult(
                ticker=ticker, name=ticker, exchange="TEST", bloomberg_ticker=ticker, figi=""
            )
        )
    response = boundary_client.get("/v1/research", params={"ticker": "XUSE.L"})
    assert response.status_code == 200
    assert response.json()["selected"]["ticker"] == "XUSE.L"


@pytest.mark.parametrize(
    "endpoint", ["/v1/analysis/runs/unknown", "/v1/analysis/artifacts/unknown"]
)
def test_unknown_analysis_resources_return_not_found(boundary_client, endpoint):
    assert boundary_client.get(endpoint).status_code == 404


def test_zero_valued_bull_scenario_does_not_break_research_alerts(boundary_client, monkeypatch):
    from datetime import UTC, datetime

    from trading_max_api.models import SnapshotManifest

    research = boundary_client.app.state.research
    manifest = SnapshotManifest(
        run_id="synthetic",
        created_at=datetime.now(UTC),
        scope="research",
        source="synthetic",
        artifacts=[],
    )
    monkeypatch.setattr(
        research,
        "ticker_snapshot",
        lambda *args: SimpleNamespace(
            ticker="SYNTH",
            valuation={"modelStatus": "ready", "spot": 10, "valueRange": {"bull": 0}},
            technical=None,
            options=None,
            portfolio_impact=SimpleNamespace(held=False, allocation_pct=0),
        ),
    )
    assert research.alerts("SYNTH", manifest) == []


def test_held_fund_directory_uses_broker_listings_and_published_share_classes(boundary_client):
    from trading_max.analytics.etf_details import ETFDetail, etf_detail_key
    from trading_max.analytics.etf_projection import ETF_SUMMARY_KEY, ETFReading
    from trading_max.research.held_funds import BROKER_SNAPSHOT_KEY, LOOKTHROUGH_KEY

    app = boundary_client.app
    store = app.state.store
    share_class = "IE0000000001"
    alternate = "IE0000000002"
    london = {
        "ticker": "FUND",
        "broker_ticker": "FUNDl_EQ",
        "name": "Synthetic London Fund",
        "isin": share_class,
        "current_value_gbp": 100,
        "current_price": 1000,
        "price_currency": "GBX",
    }
    amsterdam = {**london, "ticker": "FUND.AS", "broker_ticker": "FUND.AS", "current_value_gbp": 70}
    unrelated = {
        **london,
        "broker_ticker": "FUND_US_EQ",
        "name": "Synthetic US Company",
        "isin": "US0000000001",
        "current_value_gbp": 20,
    }
    pending = {**london, "ticker": "NEW", "broker_ticker": "NEWl_EQ", "isin": alternate}
    reading = ETFReading(
        isin=share_class,
        tickers=["FUND", "FUND.AS"],
        issuer="Synthetic issuer",
        holdings_state="available",
        tracking={"state": "missing"},
        overlap={"state": "missing"},
    )

    def publish(positions_a, positions_b):
        payloads = {
            BROKER_SNAPSHOT_KEY: {
                "accounts": {
                    "A": {"positions": positions_a},
                    "B": {"positions": positions_b},
                }
            },
            LOOKTHROUGH_KEY: {
                "fundPositions": [
                    {"ticker": "FUND", "isin": share_class},
                    {"ticker": "NEW", "isin": alternate},
                ]
            },
            ETF_SUMMARY_KEY: {"funds": [reading.model_dump(mode="json")]},
            etf_detail_key(share_class): ETFDetail(reading=reading).model_dump(mode="json"),
        }
        return store.immutable_snapshots.publish(
            scope="all",
            source="fixture",
            artifacts=[
                store.immutable_artifacts.put_json(
                    key=key, payload=payload, kind="fixture", producer_version="fixture"
                )
                for key, payload in payloads.items()
            ],
        )

    publish([london, unrelated], [london, amsterdam, pending])
    instruments = boundary_client.get("/v1/research/shell").json()["instruments"]
    funds = [row for row in instruments if row["isFund"]]
    assert sorted(row["ticker"] for row in funds) == ["FUND.AS", "FUND.L", "NEW.L"]
    assert all(row["held"] and not row["watchlisted"] for row in funds)
    assert {row["ticker"]: row["directValueGbp"] for row in funds} == {
        "FUND.L": 200,
        "FUND.AS": 70,
        "NEW.L": 100,
    }
    assert next(row for row in funds if row["ticker"] == "NEW.L")["status"] == "pending"
    assert app.state.watchlist.tickers() == []
    for ticker in ("FUND.L", "FUND.AS"):
        result = boundary_client.get(f"/v1/research/{ticker}/fund").json()
        assert (result["ticker"], result["isin"], result["issuer"]) == (
            ticker,
            share_class,
            "Synthetic issuer",
        )
    assert boundary_client.get("/v1/research/NEW.L/fund").json()["state"] == "pending"
    pending_snapshot = boundary_client.get("/v1/research/NEW.L").json()
    assert pending_snapshot["fundamentals"]["metrics"]["quoteType"] == "FUND"
    for view, field in (
        ("analyst", "analyst"),
        ("options", "options"),
        ("valuation", "valuation"),
        ("technical", "technical"),
    ):
        lens = boundary_client.get(f"/v1/research/FUND.L/lens/{view}").json()
        assert lens["context"]["assetType"] == "ETF"
        assert lens[field] is None

    publish([unrelated], [])
    assert not boundary_client.get("/v1/research/shell").json()["instruments"]


def test_us_fund_reference_lenses_are_exact_and_do_not_leak_option_rows(
    boundary_client, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from trading_max.infrastructure.sector_prices import SparkSeries
    from trading_max.research.held_funds import BROKER_SNAPSHOT_KEY, LOOKTHROUGH_KEY

    store = boundary_client.app.state.store
    holdings = [
        {"ticker": ticker, "broker_ticker": ticker + "l_EQ", "isin": isin, "price_currency": "GBP"}
        for ticker, isin in (
            ("EQGB", "IE00BYVTMW98"),
            ("SMH", "IE00BMC38736"),
            ("NONE", "IE0000000001"),
        )
    ]
    now = datetime.now(UTC)
    expiry = (now + timedelta(days=10)).date().isoformat()

    def publish(ticker, spot, currency):
        payloads = {
            BROKER_SNAPSHOT_KEY: {"accounts": {"A": {"positions": holdings}}},
            LOOKTHROUGH_KEY: {"fundPositions": holdings},
            "research/options.json": {
                "rows": [
                    {
                        "ticker": ticker,
                        "currency": currency,
                        "spot": spot,
                        "expiry_count": 1,
                        "captured_at": now.isoformat(),
                        "expiries": [{"expiry": expiry}],
                    }
                ]
            },
        }
        store.immutable_snapshots.publish(
            scope="research",
            source="synthetic",
            artifacts=[
                store.immutable_artifacts.put_json(key=key, payload=payload)
                for key, payload in payloads.items()
            ],
        )

    def lens(ticker, view="options"):
        response = boundary_client.get(f"/v1/research/{ticker}/lens/{view}")
        assert response.status_code == 200
        return response.json()

    publish("SMH.L", 93, "GBP")
    shell = boundary_client.get("/v1/research/shell").json()["instruments"]
    by_ticker = {row["ticker"]: row for row in shell}
    assert by_ticker["SMH.L"]["held"]
    assert not by_ticker["SMH"]["held"]
    assert by_ticker["SMH"]["isFund"] and not by_ticker["SMH"]["watchlisted"]
    assert [peer["fund"]["ticker"] for peer in by_ticker["EQGB.L"]["usFundPeers"]] == [
        "QQQ",
        "QQQM",
    ]
    assert lens("SMH.L")["options"] is None
    assert lens("SMH")["options"] is None
    assert lens("SMH.L")["optionsPeer"]["fund"]["ticker"] == "SMH"

    publish("SMH", 120, "USD")
    local = lens("SMH.L")
    us = lens("SMH")
    assert local["options"]["ticker"] == us["options"]["ticker"] == "SMH"
    assert local["options"]["currency"] == "USD"
    assert local["context"]["quote"]["currency"] == "GBP"
    assert us["optionsPeer"] is None
    assert us["options"]["availability"]["currentExpiries"] == [expiry]
    assert lens("SMH.L", "overview")["options"] is None
    assert lens("SMH.L", "fundamentals")["optionsPeer"] is None
    unavailable = lens("NONE.L")
    assert unavailable["options"] is None
    assert (
        next(c for c in unavailable["context"]["capabilities"] if c["task"] == "options")["state"]
        == "notApplicable"
    )

    def prices(ticker):
        assert ticker == "SMH"
        return SparkSeries(
            ticker,
            (int(now.timestamp()),),
            (101.0,),
            fetched_at=now,
            provider_symbol=ticker,
            exchange_name="NMS",
            currency="USD",
        )

    def unavailable(*_args, **_kwargs):
        raise ValueError("no synthetic OHLC")

    monkeypatch.setattr(boundary_client.app.state.security_prices, "get", unavailable)
    monkeypatch.setattr(boundary_client.app.state.market_prices, "history", prices)
    response = boundary_client.get("/v1/research/SMH/prices?interval=60m")
    assert response.status_code == 200
    chart = response.json()
    assert chart["currency"] == "USD"
    assert chart["actualInterval"] == "1d"
    assert chart["adjustment"] == "provider-close"
    assert chart["points"][0]["close"] == 101.0

    foreign = SparkSeries("SMH.L", (int(now.timestamp()),), (85.0,), fetched_at=now)
    monkeypatch.setattr(boundary_client.app.state.market_prices, "history", lambda ticker: foreign)
    assert boundary_client.get("/v1/research/SMH/prices?interval=60m").status_code == 404

    from trading_max.infrastructure import shared_market_prices

    for observed in (
        {"symbol": "SMH", "exchangeName": "LSE"},
        {"symbol": "SMH", "exchangeName": "NMS", "mic": "XLON"},
        {"symbol": "OTHER", "exchangeName": "NMS"},
    ):
        provider_row = {
            "meta": {**observed, "currency": "USD"},
            "timestamp": [int(now.timestamp())],
            "indicators": {"quote": [{"close": [101.0]}]},
        }
        with monkeypatch.context() as patch:
            response = SimpleNamespace(
                status_code=200, json=lambda row=provider_row: {"chart": {"result": [row]}}
            )
            patch.setattr(shared_market_prices, "_yahoo_get", lambda *args, result=response: result)
            patch.setattr(
                boundary_client.app.state,
                "market_prices",
                shared_market_prices.SharedMarketPrices(),
            )
            assert boundary_client.get("/v1/research/SMH/prices?interval=60m").status_code == 404

    from trading_max_api.dashboard_models import ResearchPriceSeries

    def alpaca_etf(ticker, interval):
        assert (ticker, interval) == ("SMH", "1d")
        return ResearchPriceSeries.model_validate(
            {
                **chart,
                "requestedInterval": "1d",
                "source": "Alpaca (SIP)",
            }
        )

    monkeypatch.setattr(boundary_client.app.state.security_prices, "alpaca_etf", alpaca_etf)
    response = boundary_client.get("/v1/research/SMH/prices?interval=1d")
    assert response.status_code == 200
    assert response.json()["source"] == "Alpaca (SIP)"


@pytest.mark.parametrize("ticker", ["QQQ", "QQQM", "SMH", "EEM", "VEA", "MTUM", "SOXX"])
def test_registered_etf_exact_search_is_local(boundary_client, monkeypatch, ticker):
    def unexpected(*_args):
        pytest.fail("A registered ETF must not query fuzzy providers")

    monkeypatch.setattr(boundary_client.app.state.security_search, "_fuzzy_results", unexpected)
    search = boundary_client.get(f"/v1/securities/search?q={ticker.lower()}").json()
    assert search["source"] == "registry"
    [result] = search["results"]
    assert result["ticker"] == ticker and result["securityType"] == "ETF"


def test_eodhd_settings_leave_provider_off_until_enabled(boundary_client, monkeypatch):
    client = boundary_client
    calls = []
    monkeypatch.setattr(client.app.state.eodhd_prices, "test", lambda key, _: calls.append(key))
    path = "/v1/settings/integrations/eodhd"
    key = "synthetic-secret"
    assert client.get("/v1/indices/history").status_code in {404, 422}
    result = client.post(path + "/test", json={"apiKey": key})
    assert result.status_code == 200 and key not in result.text
    token = result.json()["validationToken"]
    saved = client.put(path, json={"apiKey": key, "validationToken": token})
    assert saved.status_code == 200 and not saved.json()["enabled"] and key not in saved.text
    assert client.app.state.credential_store.get("eodhd:default") == key
    default = client.get("/v1/indices/topix-index/history?range=MAX").json()
    assert default["state"] == "unavailable" and not default["index"]["ranges"]
    assert client.patch(path, json={"enabled": True}).json()["enabled"]
    catalogue = client.get("/v1/indices/catalog").json()
    assert "MAX" in next(row for row in catalogue if row["id"] == "topix-index")["ranges"]
    assert client.delete(path).status_code == 204
    assert client.app.state.credential_store.get("eodhd:default") is None
    assert calls == [key]


def test_public_peer_lens_scores_bars_without_publishing_research(boundary_client, monkeypatch):
    from datetime import date, timedelta

    from trading_max_api.dashboard_models import ResearchPriceSeries

    client = boundary_client
    store = client.app.state.store
    artifact = store.immutable_artifacts.put_json(
        key="research/coverage.json", payload={"rows": []}
    )
    immutable = store.immutable_snapshots.publish(
        scope="research",
        source="synthetic",
        artifacts=[artifact],
    )
    points = [
        {
            "date": (date(2026, 1, 5) + timedelta(days=n)).isoformat(),
            "close": 20 + n / 100,
            "open": 20,
            "low": 18,
            "high": 24,
            "volume": 1000,
            "sma20": None,
            "sma50": None,
            "sma200": None,
        }
        for n in range(310)
        if (date(2026, 1, 5) + timedelta(days=n)).weekday() < 5
    ]
    series = ResearchPriceSeries(
        ticker="QQQ",
        published_bar_ticker="QQQ",
        published_bar_exchange="NMS",
        as_of=points[-1]["date"],
        currency="USD",
        timezone="America/New_York",
        exchange_calendar="XNYS",
        available_sessions=len(points),
        points=points,
    )
    monkeypatch.setattr(client.app.state.security_prices, "get", lambda *_a, **_k: series)
    response = client.get("/v1/research/QQQ/lens/overview?detail=summary&preview=true")
    assert response.status_code == 200
    data = response.json()
    assert data["context"]["quote"]["price"] == points[-1]["close"]
    assert data["technicalSummary"]["score"] is not None
    for symbol, exchange in [(None, None), ("QQQ", "LSE"), ("QQQ.L", "NMS")]:
        series.published_bar_ticker, series.published_bar_exchange = symbol, exchange
        refused = client.get("/v1/research/QQQ/lens/overview?detail=summary&preview=true").json()
        assert refused["context"]["quote"]["price"] is None
        assert refused["technicalSummary"] is None
    assert not client.get("/v1/watchlist").json()["items"]
    assert store.latest_manifest().run_id == immutable.manifest.run_id


def test_public_mutual_fund_retains_its_product_type(boundary_client, monkeypatch):
    from trading_max_api.models import SecuritySearchResult

    app = boundary_client.app
    store = app.state.store
    ref = store.immutable_artifacts.put_json(key="research/coverage.json", payload={"rows": []})
    store.immutable_snapshots.publish(scope="research", source="synthetic", artifacts=[ref])
    monkeypatch.setattr(
        app.state.security_search,
        "exact",
        lambda _: SecuritySearchResult(
            ticker="SYN",
            name="Synthetic Mutual Fund",
            security_type="MUTUALFUND",
            exchange="UN",
            exchange_source="openfigi",
            figi="",
            bloomberg_ticker="",
        ),
    )
    result = boundary_client.get("/v1/research/SYN/lens/fundamentals?preview=true").json()
    assert (
        result["context"]["assetType"]
        == result["fundamentals"]["metrics"]["quoteType"]
        == "MUTUALFUND"
    )


@pytest.mark.parametrize("environment", ["development", "production"])
def test_write_body_limit_before_parsing(boundary_client, monkeypatch, environment):
    monkeypatch.setenv("TRADING_MAX_ENV", environment)

    async def exercise():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=boundary_client.app),
            base_url="http://127.0.0.1:8421",
            headers={
                "Authorization": boundary_client.headers["Authorization"],
                "Content-Type": "application/json",
            },
        ) as client:
            for method, path, payload, limit, success in [
                ("PUT", "/v1/settings/cfd", b'{"accountStatus":"retired"}', 1_000_000, 200),
                (
                    "POST",
                    "/v1/browser-events",
                    b'{"route":"/other","code":"LCP","value":1,"version":"1.0.0"}',
                    512,
                    204,
                ),
            ]:

                async def chunks(payload=payload, limit=limit, *, exact=False):
                    yield payload
                    yield b" " * (limit - len(payload))
                    if not exact:
                        yield b"x"
                        pytest.fail("read beyond the first oversized chunk")

                async def unread():
                    pytest.fail("read despite excessive Content-Length")
                    yield b""

                response = await client.request(
                    method, path, headers={"Content-Length": str(limit + 1)}, content=unread()
                )
                assert response.status_code == 413
                for headers in ({}, {"Content-Length": "1"}):
                    response = await client.request(method, path, headers=headers, content=chunks())
                    assert response.status_code == 413
                response = await client.request(method, path, content=chunks(exact=True))
                assert response.status_code == success

    asyncio.run(exercise())


@pytest.mark.parametrize("environment", ["development", "preview"])
def test_preview_requires_loopback_host(boundary_client, monkeypatch, environment):
    monkeypatch.setenv("TRADING_MAX_ENV", environment)
    for host in ("localhost:8421", "127.0.0.1", "[::1]:8421"):
        assert boundary_client.get("/health", headers={"Host": host}).status_code == 200
    for host in ("preview.example.org", "localhost.example.org", "192.0.2.1", "testserver"):
        rejected = boundary_client.get("/health", headers={"Host": host})
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "loopback_host_required"
    assert boundary_client.get("http://testserver/health").status_code == 200


def test_running_api_blocks_offline_storage_maintenance(boundary_client):
    from trading_max.cli import main
    from trading_max.infrastructure.object_packs import ObjectPacks

    from hub.backend.tests.legacy_packs import add_pack

    root = boundary_client.app.state.store.immutable_snapshots.root
    store = ObjectPacks(root / "artifacts/object-packs")
    add_pack(store, {"key": b"original"})
    store.close()
    store.index.unlink()
    assert main(["rebuild-pack-index", "--state-root", str(root)]) == 1
    assert not store.index.exists()


@pytest.mark.parametrize("error", [CredentialReadTimeout, CredentialStoreLocked])
def test_refresh_credential_failure_is_unavailable(boundary_client, monkeypatch, error):
    def unavailable():
        raise error("synthetic-secret")

    monkeypatch.setattr(boundary_client.app.state.jobs, "_active_broker_profiles", unavailable)
    response = boundary_client.post("/v1/jobs/refresh", json={"scope": "all"})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == error.code
    assert "synthetic-secret" not in response.text
