import hashlib
import io
import json

import pandas as pd
import pytest
from trading_max.analytics import intraday_reconstruction
from trading_max.analytics.historical_nav import (
    HistoricalNavError,
    _nominal_close,
    reconstruct_historical_nav,
)


def replay(tmp_path, closes, *, liquidated=False):
    ledger = tmp_path / "ledger.csv"
    sale = "Market sell,2026-01-07 09:00:00,TEST,sell,5,0,GBP,1,0,GBP\n" if liquidated else ""
    ledger.write_text(
        "Action,Time (UTC),Ticker,ID,No. of shares,Price / share,Currency (Price / share),"
        "Exchange rate,Total,Currency (Total)\n"
        "Deposit,2026-01-05 08:00:00,,deposit,,,,,100,GBP\n"
        "Market buy,2026-01-05 09:00:00,TEST,buy,5,10,GBP,1,50,GBP\n" + sale
    )
    days = pd.bdate_range("2026-01-05", periods=len(closes))

    def history(symbol, start, end):
        if symbol == "GBPUSD=X":
            return pd.DataFrame({"Close": 2.0}, index=pd.bdate_range(start, end))
        return pd.DataFrame(
            {"Open": 10, "High": 11, "Low": 9, "Close": closes, "Volume": 100}, index=days
        )

    broker_value = 0 if liquidated else 50
    return reconstruct_historical_nav(
        export_path=ledger,
        account={
            "fetched_at": f"{days[-1].date()}T16:00:00Z",
            "cash_gbp": 50,
            "investments_value_gbp": broker_value,
            "total_value_gbp": 50 + broker_value,
            "positions": []
            if liquidated
            else [{"ticker": "TEST", "quantity": 5, "price_currency": "GBP"}],
        },
        history_loader=history,
    )


@pytest.mark.parametrize("invalid", [0, -1, float("inf"), -float("inf")])
def test_bad_close_replays_as_missing_without_a_drawdown(tmp_path, invalid):
    result = replay(tmp_path, [10, invalid, 10])
    rows = pd.read_csv(io.BytesIO(result.content))
    assert rows.SyntheticNAVGBP.tolist() == [100, 100, 100]
    assert rows.DailyReturn.iloc[1:].tolist() == [0, 0]
    assert rows.Drawdown.tolist() == [0, 0, 0]
    assert result.performance_eligible
    assert result.content == replay(tmp_path, [10, None, 10]).content


def test_genuine_price_move_and_zero_proceeds_liquidation_are_preserved(tmp_path):
    result = replay(tmp_path, [10, 9, 0], liquidated=True)
    rows = pd.read_csv(io.BytesIO(result.content))
    assert rows.SyntheticNAVGBP.tolist() == [100, 95, 50]
    assert rows.ValuationSource.iloc[-1] == "broker_native"


def test_zero_close_cannot_establish_a_first_valuation(tmp_path):
    with pytest.raises(HistoricalNavError, match="TEST: no usable market history"):
        replay(tmp_path, [0])


def test_zero_close_does_not_reset_price_age(tmp_path):
    result = replay(tmp_path, [10, None, None, None, None, None, 0])
    assert result.stale_prices == ("stale_price:TEST:2026-01-05",)


@pytest.mark.parametrize("invalid", [0, -1, float("inf"), None, "invalid"])
def test_daily_split_survives_an_invalid_close(invalid):
    days = pd.date_range("2026-01-05", periods=3)
    bars = pd.DataFrame({"Close": [5, invalid, 6], "Stock Splits": [0, 2, 0]}, index=days)
    daily = _nominal_close(bars)
    assert daily.tolist() == [10, 6]
    assert daily.index.tolist() == [pd.Timestamp("2026-01-05"), pd.Timestamp("2026-01-07")]


@pytest.mark.parametrize("invalid", [0, -1, float("inf"), None, "invalid"])
def test_intraday_cache_keeps_a_split_without_a_usable_close(tmp_path, monkeypatch, invalid):
    times = pd.date_range("2026-01-05T10:00Z", periods=3, freq="1h")
    bars = pd.DataFrame({"Close": [5, invalid, 6], "Stock Splits": [0, 2, 0]}, index=times)
    end = times[-1] + pd.Timedelta(hours=1)
    legacy = {
        "currency": "GBP",
        "start": times[0].isoformat(),
        "end": end.isoformat(),
        "bars": [
            {"timestamp": times[i].isoformat(), "Close": price, "Stock Splits": 0}
            for i, price in [(0, 5), (2, 6)]
        ],
    }
    key = hashlib.sha256(b"TEST:1h:extended-v2").hexdigest()[:24]
    (tmp_path / f"{key}.json").write_text(json.dumps(legacy))
    calls = []

    class Ticker:
        def history(self, **kwargs):
            calls.append(kwargs)
            return bars.copy()

        def get_history_metadata(self):
            return {"currency": "GBP"}

    monkeypatch.setattr(intraday_reconstruction.yf, "Ticker", lambda symbol: Ticker())
    for _ in range(2):
        load = intraday_reconstruction.CachedIntradayPriceLoader(tmp_path)
        prices = load("TEST", times[0], end, "1h")
        assert prices.close.tolist() == [10, 6]
    assert len(calls) == 1
