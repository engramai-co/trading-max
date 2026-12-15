"""Synthetic Hub billing and incident examples."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from time import monotonic

from pydantic_ai.usage import RequestUsage
from trading_max.diagnostics import DiagnosticsStore, RuleEvaluationResult
from trading_max.diagnostics.rules import read_model_limit_events
from trading_max.infrastructure.sqlite import SqliteDatabase
from trading_max.llm import spend
from trading_max.llm.spend import CENT, Attempt

BODY = b'{"max_output_tokens":10000}' + b" " * 10000


def test_single_reservation_across_connections(tmp_path):
    stores = [SqliteDatabase(tmp_path / "trading_max.db") for _ in range(2)]
    with stores[0].transaction() as db:
        db.execute("UPDATE llm_route_policy SET daily_limit_cents=15")
    ready = Barrier(2)

    def dispatch(database):
        attempt = Attempt(database, "openai", "gpt-6.2-sol")
        ready.wait()
        attempt.reserve(BODY)
        return attempt

    with ThreadPoolExecutor(2) as pool:
        attempts = list(pool.map(dispatch, stores))
    accepted, blocked = sorted(attempts, key=lambda a: a.request_id is None)
    assert accepted.request_id is not None
    assert blocked.request_id is None and str(blocked.refusal) == "model_daily_limit"
    accepted.settle(RequestUsage(input_tokens=10_000, output_tokens=1000))
    accepted.settle(RequestUsage(input_tokens=1, output_tokens=1))
    after = Attempt(stores[1], "openai", "gpt-6.2-sol")
    after.reserve(b'{"max_output_tokens":10000}')
    assert after.request_id is not None
    with stores[0].read() as db:
        assert (
            db.execute(
                "SELECT cost_nano_usd FROM model_requests WHERE request_id=?",
                (accepted.request_id,),
            ).fetchone()[0]
            == 3 * CENT
        )
    for database in stores:
        database.close()


def test_utc_rollover_and_restart(monkeypatch, tmp_path):
    now = datetime(2026, 12, 30, 23, 59, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(zone):
            assert zone is UTC
            return now

    monkeypatch.setattr(spend, "datetime", Clock)
    path = tmp_path / "trading_max.db"
    database = SqliteDatabase(path)
    with database.transaction() as db:
        db.execute("UPDATE llm_route_policy SET daily_limit_cents=13,monthly_limit_cents=16")

    def dispatch():
        attempt = Attempt(database, "openai", "gpt-6.2-sol")
        attempt.reserve(BODY)
        return attempt

    first = dispatch()
    now += timedelta(minutes=2)
    first.settle(RequestUsage(input_tokens=10000, output_tokens=1000))
    assert dispatch().request_id is not None
    database.close()
    database = SqliteDatabase(path)
    assert str(dispatch().refusal) == "model_monthly_limit"
    assert str(dispatch().refusal) == "model_monthly_limit"
    now += timedelta(days=1)
    assert dispatch().request_id is not None
    events = read_model_limit_events(database, now - timedelta(days=2), monotonic() + 5)
    assert len(events) == 1
    diagnostics = DiagnosticsStore(tmp_path)
    for _ in range(2):
        diagnostics.reconcile_rules(
            rule_results={"assistant": RuleEvaluationResult(point_in_time=events)}, now=now
        )
    assert [(i.issue_code, i.subject) for i in diagnostics.read_issues().issues] == [
        ("model_spend_limit", "model:monthly")
    ]
    diagnostics.close()
    database.close()
