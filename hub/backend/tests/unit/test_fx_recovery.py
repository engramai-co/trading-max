import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pandas as pd
from trading_max.analytics import market_history
from trading_max.analytics.fx import HistoricalFxResolver
from trading_max.analytics.ledger import normalize_transactions_gbp
from trading_max.application.account_stages import AccountDilutedCostStage, AccountPolicyStage
from trading_max.application.stages import StageContext
from trading_max.infrastructure import ContentAddressedArtifactStore

EVENT = datetime(2025, 1, 10, 12, tzinfo=UTC)
NOW = datetime(2026, 2, 2, 12, tzinfo=UTC)


def test_closed_year_recovers_missing_settlement_without_replacing_other_quotes(tmp_path):
    calls = []

    def history(symbol, start, end):
        calls.append((symbol, start, end))
        if len(calls) == 1:
            return pd.DataFrame({"Close": [2]}, index=pd.to_datetime(["2025-12-30"]))
        return pd.DataFrame(
            {"Close": [1.25, 9]}, index=pd.to_datetime(["2025-01-09", "2025-12-30"])
        )

    ledger = pd.DataFrame(
        {
            "Time": [EVENT.replace(month=12, day=31), EVENT],
            "TotalN": [100, 100],
            "Currency (Total)": "USD",
            "FeeN": 0,
            "ResultN": 0,
        }
    )

    def refresh():
        resolver = HistoricalFxResolver(tmp_path, history_loader=history, clock=lambda: NOW)
        return normalize_transactions_gbp(ledger, fx_resolver=resolver)

    assert refresh()["TotalGBP"].tolist() == [50, None]
    assert len(calls) == 1
    recovered = refresh()
    assert recovered["TotalGBP"].tolist() == [50, 80]
    assert recovered.attrs["fx_evidence"][1]["observed_at"] == "2025-01-10T00:00:00+00:00"
    assert refresh()["TotalGBP"].tolist() == [50, 80]
    assert len(calls) == 2
    assert calls[1][2] < date(2025, 12, 30)
    assert json.loads(next(tmp_path.glob("*.json")).read_text())["covered_until"] == "2025-12-31"


def test_gap_retry_is_bounded_and_expires_even_for_a_closed_year(tmp_path):
    now = NOW
    calls = []

    def history(symbol, start, end):
        calls.append((start, end))
        if len(calls) == 1:
            return pd.DataFrame(
                {"Close": [1.1, 3]}, index=pd.to_datetime(["2025-01-02", "2025-01-10"])
            )
        if len(calls) == 2:
            raise RuntimeError("synthetic outage")
        return pd.DataFrame(
            {"Close": [1.25, 9]}, index=pd.to_datetime(["2025-01-09", "2025-01-10"])
        )

    def resolver():
        return HistoricalFxResolver(tmp_path, history_loader=history, clock=lambda: now)

    assert resolver()("USD", EVENT) is None
    again = resolver()
    for _ in range(3):
        assert again("USD", EVENT) is None
    assert len(calls) == 2
    assert calls[1] == (date(2025, 1, 3), date(2025, 1, 9))
    now += timedelta(days=1)
    assert again("USD", EVENT).native_per_gbp == Decimal("1.25")
    assert again("USD", EVENT + timedelta(days=1)).native_per_gbp == 3
    assert len(calls) == 3


def test_account_stages_share_gap_attempts_and_recover_on_next_job(tmp_path, monkeypatch):
    calls = []

    def history(symbol, start, end):
        calls.append((symbol, start, end))
        day = "2025-01-09" if len(calls) > 1 else "2025-12-31"
        return pd.DataFrame({"Close": [1.25]}, index=pd.to_datetime([day]))

    monkeypatch.setattr(market_history, "daily_history", history)
    store = ContentAddressedArtifactStore(tmp_path / "artifacts")
    refs = []
    for profile in ("invest", "isa"):
        root = tmp_path / "trading212" / profile
        (root / "exports").mkdir(parents=True)
        (root / "exports" / "latest.csv").write_text(
            "ID,Action,Time (UTC),Ticker,Name,No. of shares,Price / share,Total,"
            "Currency conversion fee,Result,Currency (Total)\n"
            "1,Market buy,2025-01-10T12:00:00Z,AAA,AAA,1,100,100,0,0,USD\n"
        )
        (root / "latest_export.json").write_text(
            json.dumps({"profile": profile, "csv": {"path": f"{profile}/exports/latest.csv"}})
        )
        stored = store.put_json(
            key=f"account/{profile}.json",
            payload={"positions": [{"ticker": "AAA", "quantity": 1, "current_value_gbp": 90}]},
            kind="account",
            producer_version="fixture",
        )
        refs.append(stored.ref.artifact_id)
    diluted = AccountDilutedCostStage(tmp_path, store)
    policy = AccountPolicyStage(tmp_path, store)
    for job, expected in [("first", None), ("second", 80), ("third", 80)]:
        context = StageContext(job_id=job, scope="accounts", upstream_artifact_ids=tuple(refs))
        result = diluted.run(context)
        payload = store.get_json(result.artifacts[0].artifact_id).payload
        assert [row["diluted_cost_gbp"] for row in payload["holdings"]] == [expected, expected]
        policy.run(context)
        assert len(calls) == (1 if job == "first" else 2)


def test_expanding_year_rechecks_the_missing_part_before_the_tail(tmp_path):
    now = EVENT + timedelta(days=3)
    calls = []

    def history(symbol, start, end):
        calls.append((start, end))
        return pd.DataFrame(
            {"Close": [1.25, 3] if len(calls) > 1 else [0, 3]},
            index=pd.to_datetime(["2025-01-03", "2025-01-10"]),
        )

    resolver = HistoricalFxResolver(tmp_path, history_loader=history, clock=lambda: now)
    assert resolver("USD", EVENT) is None
    now += timedelta(days=1)
    assert resolver("USD", EVENT).native_per_gbp == Decimal("1.25")
    assert calls[1] == (date(2025, 1, 5), date(2025, 1, 13))
    assert calls[2][1] == date(2025, 1, 4)


def test_rechecks_distinct_gaps_without_using_a_later_close_for_an_earlier_event(tmp_path):
    calls = []

    def history(symbol, start, end):
        calls.append((start, end))
        if len(calls) == 1:
            return pd.DataFrame({"Close": [2]}, index=pd.to_datetime(["2025-01-15"]))
        return pd.DataFrame(
            {"Close": [3, 1.25]}, index=pd.to_datetime(["2025-01-10", "2025-01-23"])
        )

    def restart():
        return HistoricalFxResolver(tmp_path, history_loader=history, clock=lambda: NOW)

    assert restart()("USD", EVENT) is None
    again = restart()
    assert again("USD", EVENT) is None
    assert again("USD", EVENT - timedelta(days=1)) is None
    assert again("USD", EVENT + timedelta(days=1)).native_per_gbp == 3
    assert again("USD", EVENT.replace(day=24)).native_per_gbp == Decimal("1.25")
    assert len(calls) == 3
    assert calls[1][1] == date(2025, 1, 14)
    assert calls[2][0] == date(2025, 1, 16)
