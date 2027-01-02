from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest
from trading_max.research import technical
from trading_max.research.calendar import (
    completed_daily_bars,
    exchange_session_windows,
    frame_venue,
)
from trading_max.research.venues import VenueClaim
from trading_max_api.alert_monitor import AlertMonitor, LiveAlertStore, convert_quote_row
from trading_max_api.projections.research import technical_rows
from trading_max_api.research_listing import PinnedListing
from trading_max_api.research_prices import SecurityPriceHistory


def synthetic_history(monkeypatch, ticker, bars, **metadata):
    security = SimpleNamespace(
        history=lambda **kwargs: bars,
        _price_history=SimpleNamespace(_history_metadata=metadata),
        get_history_metadata=lambda: {"symbol": ticker, "exchangeName": "LSE", "currency": "GBP"},
    )
    monkeypatch.setattr(technical.yf, "Ticker", lambda ticker: security)
    return technical.history(ticker, minimum_rows=1)


@pytest.mark.parametrize("currency", [None, "", "  "])
def test_missing_price_unit_cannot_publish_unscaled_bars(monkeypatch, currency):
    bars = pd.DataFrame(dict.fromkeys(("Open", "High", "Low", "Close", "Volume"), 1200), index=[0])
    with pytest.raises(technical.MarketDataError, match="currency"):
        synthetic_history(monkeypatch, "SYN.L", bars, exchangeName="LSE", currency=currency)


@pytest.mark.parametrize("interval", ["1d", "60m", "1wk"])
@pytest.mark.parametrize(("unit", "price"), [("GBp", 1200), ("GBP", 12)])
def test_dividends_use_their_own_units_without_changing_prices(
    monkeypatch, tmp_path, interval, unit, price
):
    dates = pd.date_range("2026-11-02", periods=4, freq="7D", tz="Europe/London")
    bars = pd.DataFrame(dict.fromkeys(("Open", "High", "Low", "Close"), price), index=dates)
    bars["Volume"] = 100
    bars["Dividends"] = [0.25, 25, 1, 2]
    dividends = pd.DataFrame(
        {"Dividends": [0.25, 25, 1, 3], "currency": ["GBP", "GBX", "USD", "GBP"]},
        index=dates + timedelta(days=2 if interval == "1wk" else 0, hours=8),
    )
    history = SimpleNamespace(
        _history_metadata={"symbol": "SYN.L", "exchangeName": "LSE", "currency": unit},
        _dividends=dividends,
    )
    security = SimpleNamespace(history=lambda **kwargs: bars.copy(), _price_history=history)
    monkeypatch.setattr(technical.yf, "Ticker", lambda ticker: security)
    if interval == "1d":
        daily = technical.history("SYN.L", minimum_rows=1)
        assert list(daily["Close"]) == [12] * 4
        assert [point["dividend"] for point in technical.price_series(daily, {})] == [
            0.25,
            0.25,
            None,
            None,
        ]
    chart = SecurityPriceHistory(tmp_path).get("SYN.L", interval)
    assert [point.close for point in chart.points] == [12] * 4
    assert [point.dividend for point in chart.points] == [0.25, 0.25, None, None]
    assert [(event["currency"], event["value"]) for event in chart.events] == [("GBP", 0.25)] * 2


def test_only_exchange_evidence_admits_todays_bar_to_technical_scores(monkeypatch):
    dates = pd.bdate_range(end="2026-12-21", periods=90, tz="Europe/London")
    prices = [91.2 + i / 10 for i in range(89)] + [92.0]
    bars = pd.DataFrame(dict.fromkeys(("Open", "High", "Low", "Close"), prices), index=dates)
    bars["Volume"] = 1000
    now = pd.Timestamp("2026-12-21T17:00Z")
    monkeypatch.setattr(pd.Timestamp, "now", lambda tz: now)

    def projected(**metadata):
        frame = synthetic_history(monkeypatch, "SYN.L", bars, currency="GBP", **metadata)
        result = technical.analyze_ticker("SYN.L", "SYN.L", frame, {})
        return technical_rows({"rows": [result.model_dump(by_alias=False)]})[0]

    prior = projected()
    assert (prior["asOf"], prior["price"], prior["rsi"]) == ("2026-12-18", 100, 100)
    assert projected(symbol="SYN.L") == prior
    assert projected(symbol="SYN.L", exchangeName="Unknown") == prior
    assert projected(symbol="SYN.L", exchangeName=" ") == prior
    settled = projected(symbol="SYN.L", exchangeName="LSE")
    assert (settled["asOf"], settled["price"]) == ("2026-12-21", 92)
    assert settled["score"] < prior["score"]
    assert projected(symbol="SYN.L", mic="XLON") == settled
    with pytest.raises(technical.MarketDataError, match="conflicting listing"):
        projected(symbol="SYN.L", exchangeName="NYQ")


def test_extra_calendar_cannot_overrule_unknown_provider_exchange():
    symbol = "SYN.SI"
    pinned = PinnedListing(symbol, symbol, symbol, (VenueClaim("mic", "XSES"),))
    provider = {"symbol": symbol, "exchangeName": "Unknown"}
    row = {"provider_venue": provider, "price": 10, "currency": "SGD", "asOf": "2026-12-21T06:00Z"}
    assert convert_quote_row(symbol, row, pinned=pinned, unit="SGD") is None
    provider["exchangeName"] = "SES"
    assert convert_quote_row(symbol, row, pinned=pinned, unit="SGD") == (10, row["asOf"])


@pytest.mark.parametrize(
    "override",
    [
        {},
        {"provider_venue": {"symbol": "SYN.L"}},
        {"provider_venue": {"symbol": "SYN.L", "exchangeName": "Unknown"}},
        {"provider_venue": {"symbol": "SYN.L", "mic": "XETR"}},
        {"currency": "EUR"},
        {"asOf": "2026-12-21T08:00Z"},
    ],
)
def test_failed_quote_keeps_last_success_and_cannot_trigger_alerts(tmp_path, override):
    symbol = "SYN.L"
    pinned = PinnedListing(symbol, symbol, symbol, (VenueClaim("mic", "XLON"),), quote_unit="GBP")
    now = datetime(2026, 12, 21, 10, tzinfo=UTC)
    row = {
        "provider_venue": {"symbol": symbol, "exchangeName": "LSE"},
        "currency": "GBX",
        "asOf": now.isoformat(),
        "price": 1200,
    }
    triggered = []

    def alerts(ticker, manifest, *, live_quote_row, **kwargs):
        if live_quote_row:
            triggered.append(ticker)
        return []

    live = LiveAlertStore(tmp_path)
    monitor = AlertMonitor(
        SimpleNamespace(latest_manifest=lambda: SimpleNamespace(run_id="synthetic")),
        SimpleNamespace(
            instruments=lambda manifest: [SimpleNamespace(ticker=symbol, held=True)],
            pin_listing=lambda ticker, manifest: pinned,
            alerts=alerts,
        ),
        live,
        enabled=True,
        quote_provider=SimpleNamespace(fetch=lambda tickers: {symbol: row}),
        max_retries=0,
        now=lambda: now,
    )
    initial = monitor.run_once()
    assert initial["validQuoteCount"] == 1
    assert triggered == [symbol]
    assert live.last_valid_quote(symbol, pinned=pinned, unit="GBP") == (12, now.isoformat())
    triggered.clear()
    now += timedelta(minutes=10)
    row = {**row, "asOf": now.isoformat(), "price": 900, **override} if override else {}
    failed = monitor.run_once(force=True)
    assert failed["validQuoteCount"] == 0
    assert failed["lastSuccessAt"] == initial["lastSuccessAt"]
    assert failed["tickerStates"][symbol]["lastSuccessAt"] == initial["lastSuccessAt"]
    assert failed["quotes"][symbol]["price"] == 1200
    assert not triggered

    now = now.replace(hour=17)
    closed = monitor.run_once(force=True)
    assert closed["closedQuoteCount"] == 1
    assert closed["lastSuccessAt"] == initial["lastSuccessAt"]
    assert not triggered


@pytest.mark.parametrize(
    ("pattern", "kind", "exchange", "mic", "calendar", "unit", "currency", "scale"),
    [
        ("SYNGB{}.L", "EQUITY", "LSE", "XLON", "XLON", "GBX", "GBP", 100),
        ("SYNP{}.L", "ETF", "LSE", "XLON", "XLON", "GBp", "GBP", 100),
        ("SYNDE{}.DE", "EQUITY", "GER", "XETR", "XETR", "EUR", "EUR", 1),
        ("SYNNY{}", "EQUITY", "NYQ", "XNYS", "XNYS", "USD", "USD", 1),
        ("SYNNA{}", "EQUITY", "NMS", "XNGS", "XNYS", "USD", "USD", 1),
        ("SYNUS{}", "ETF", "PCX", "ARCX", "XNYS", "USD", "USD", 1),
        ("SYNJP{}.T", "EQUITY", "JPX", "XTKS", "XTKS", "JPY", "JPY", 1),
        ("SYNHK{}.HK", "EQUITY", "HKG", "XHKG", "XHKG", "HKD", "HKD", 1),
        ("SYNUCITS{}.L", "ETF", "LSE", "XLON", "XLON", "USD", "USD", 1),
        ("SYNUCITS{}.DE", "ETF", "XETRA", "XETR", "XETR", "EUR", "EUR", 1),
    ],
)
def test_synthetic_close_delivery_over_twenty_sessions(
    monkeypatch, pattern, kind, exchange, mic, calendar, unit, currency, scale
):
    sessions = exchange_session_windows(calendar, date(2026, 11, 1), date(2026, 12, 21))[-20:]
    assert len(sessions) == 20
    dates = pd.DatetimeIndex([session.session_date for session in sessions])
    closes = pd.DatetimeIndex([session.close_at for session in sessions])
    on_time = 0
    for i in range(10):
        symbol = pattern.format(i)
        prices = [(100 + i + day) * scale for day in range(20)]
        bars = pd.DataFrame(dict.fromkeys(("Open", "High", "Low", "Close"), prices), index=dates)
        bars["Volume"] = 100
        arrivals = closes + timedelta(minutes=30)
        if i == 0:
            arrivals = arrivals.delete(5).insert(5, closes[5] + timedelta(hours=4, seconds=1))
        if i == 1:
            bars = bars.drop(dates[5])
            arrivals = arrivals.delete(5)
        frame = synthetic_history(
            monkeypatch,
            symbol,
            bars,
            symbol=symbol,
            exchangeName=exchange,
            instrumentType=kind,
            currency=unit,
        )
        venue = frame_venue(frame.attrs)
        assert (venue.mic, venue.calendar) == (mic, calendar)
        assert (frame.attrs["currency"], frame.attrs["asset_type"]) == (currency, kind)
        for day, deadline in enumerate(closes + timedelta(hours=4)):
            available = frame.iloc[: arrivals.searchsorted(deadline, side="right")]
            completed = completed_daily_bars(available, now=deadline)
            if dates[day] in completed.index:
                assert completed.at[dates[day], "Close"] == 100 + i + day
                on_time += 1
    assert on_time == 198
