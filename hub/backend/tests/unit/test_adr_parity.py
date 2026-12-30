from datetime import UTC, datetime
from unittest.mock import Mock

import pandas as pd
import pytest
from trading_max.application import StageContext
from trading_max.application.research_stages import AdrArtifactStage, merge_partial_rows
from trading_max.infrastructure import ContentAddressedArtifactStore
from trading_max.research import technical
from trading_max.research.market import MarketResearchService
from trading_max.research.technical import OptionsResearchArtifact


def _bars(closes, tz):
    return pd.DataFrame(
        {"Close": list(closes.values()), "Volume": 1000}, index=pd.DatetimeIndex(closes, tz=tz)
    )


@pytest.mark.parametrize(
    ("ticker", "session", "primary_day", "primary_price", "rate"),
    [
        ("TSM", "2026-06-15", "2026-06-15", 600, 30),
        ("TSM", "2026-02-17", "2026-02-11", 600, 30),
        ("SKHY", "2026-06-15", "2026-06-15", 1_300_000, 1300),
    ],
)
def test_parity_uses_last_home_session_and_fx_due_for_adr_day(
    monkeypatch, ticker, session, primary_day, primary_price, rate
):
    later = "2026-06-16"
    primary = _bars(
        {primary_day: primary_price, later: 900}, "Asia/Taipei" if ticker == "TSM" else "Asia/Seoul"
    )
    fx = _bars({session: rate, later: 20}, "Europe/London")
    monkeypatch.setattr(technical, "history", Mock(side_effect=[primary, fx]))
    adr = technical.adr_research(ticker, _bars({session: 100}, "America/New_York"), "3y")
    assert adr["parity_usd"] == 100
    assert adr["premium_to_parity"] == 0


@pytest.mark.parametrize(
    ("primary_day", "fx_day", "rate"),
    [
        ("2026-06-12", "2026-06-15", 30),
        ("2026-06-15", "2026-01-05", 20),
        ("2026-06-15", "2026-06-12", 30),
        ("2026-06-15", "2026-06-15", 0),
        ("2026-06-15", "2026-06-15", float("inf")),
    ],
)
def test_parity_omits_missing_or_invalid_due_close(monkeypatch, primary_day, fx_day, rate):
    primary = _bars({primary_day: 600}, "Asia/Taipei")
    fx = _bars({fx_day: rate}, "UTC")
    monkeypatch.setattr(technical, "history", Mock(side_effect=[primary, fx]))
    frame = _bars({"2026-06-15": 100}, "America/New_York")
    assert technical.adr_research("TSM", frame, "3y") is None


@pytest.mark.parametrize(
    ("clock", "fx_failure", "session", "has_parity"),
    [
        ("2026-11-27T17:59Z", False, "2026-11-25", True),
        ("2026-11-27T18:01Z", False, "2026-11-27", False),
        ("2026-11-28T00:01Z", False, "2026-11-27", True),
        ("2026-11-28T00:01Z", True, "2026-11-27", False),
    ],
)
def test_parity_follows_completed_technicals_and_preserves_live_options(
    monkeypatch, clock, fx_failure, session, has_parity
):
    now = pd.Timestamp(clock)
    pandas = Mock(wraps=pd)
    pandas.Timestamp.now.return_value = now
    monkeypatch.setattr(technical, "pd", pandas)
    closes = {"2026-11-25": 100, "2026-11-27": 105}
    frame = _bars(closes, "America/New_York")
    frame = frame.assign(Open=frame.Close, High=frame.Close + 1, Low=frame.Close - 1)
    frame.attrs["exchange"] = "NYQ"
    primary = _bars({"2026-11-25": 600, "2026-11-27": 630}, "Asia/Taipei")
    fx = TimeoutError() if fx_failure else _bars(dict.fromkeys(closes, 30), "UTC")
    monkeypatch.setattr(technical, "history", Mock(side_effect=[primary, fx]))

    def options(ticker, symbol, spot):
        return OptionsResearchArtifact(
            ticker=ticker,
            yf_ticker=symbol,
            spot=spot,
            captured_at=datetime.now(UTC),
            expiry_count=0,
            expiry_range=[],
            aggregate={},
            gamma_proxy={},
            expiries=[],
        )

    service = MarketResearchService(history_loader=lambda *_: frame, options_loader=options)
    studies, chains = service.run(["TSM"])
    row = studies.rows[0]
    assert row.as_of == session
    assert row.price == closes[session]
    assert chains.rows[0].spot == 105
    if has_parity:
        assert row.adr_research["adr_spot_usd"] == row.price
        assert row.adr_research["parity_usd"] == row.price
        assert row.adr_research["available_sessions"] == row.history_coverage["available_sessions"]
    else:
        assert row.adr_research is None


def test_partial_refresh_clears_only_the_recomputed_parity(tmp_path):
    artifacts = ContentAddressedArtifactStore(tmp_path)
    source = artifacts.put_json(
        key="research/technical.json",
        kind="technical",
        payload={"rows": [{"ticker": "TSM", "adr_research": None}]},
    )
    context = StageContext(
        job_id="synthetic",
        scope="research",
        tickers=("TSM",),
        upstream_artifact_ids=(source.ref.artifact_id,),
    )
    result = AdrArtifactStage(artifacts).run(context)
    current = artifacts.get_json(result.artifacts[0].artifact_id).payload
    previous = {
        "rows": [
            {"ticker": "TSM", "adr_research": {"parity_usd": 150}},
            {"ticker": "SKHY", "adr_research": {"parity_usd": 100}},
        ]
    }
    merged = merge_partial_rows(previous, current, refreshed=context.tickers)
    assert {row["ticker"]: row["adr_research"] for row in merged["rows"]} == {
        "TSM": None,
        "SKHY": {"parity_usd": 100},
    }
