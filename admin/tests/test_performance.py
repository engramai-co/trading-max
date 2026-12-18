from contextlib import closing
from datetime import UTC, datetime

import pytest

from trading_max_admin import dashboard, probe, store, transport, weekly
from trading_max_admin.performance import DAY, USD, WEEK, bound, percentile, read_performance, save

WEEK_ID, START, END = weekly.previous_week(datetime(2026, 12, 21, 9, tzinfo=weekly.LONDON))


def sample(when, instance="first", bucket=1, cost=USD):
    bins = [0] * 10
    bins[bucket] = 20
    return {
        "instance": instance,
        "hour": when // 3600,
        "api": {"research": [[0, 20, 1, *bins]]},
        "jobs": {"all/nightly": [[0, 1, 1, -10, 10 + bucket]]},
        "models": [
            [
                datetime.fromtimestamp(when, UTC).date().isoformat(),
                "synthetic",
                "demo",
                1,
                123,
                45,
                cost,
            ]
        ],
    }


def test_percentile():
    assert percentile([]) is percentile([0] * 10) is None
    assert [percentile([50, 45, 5], p) for p in (50, 95, 99)] == [0, 1, 2]
    assert bound(9) == "> 30000 ms"
    assert bound(None) == "未知"


def test_probe_overwrite_restart_and_legacy(tmp_path):
    path = tmp_path / "monitor.db"
    cursor = "v1." + "a" * 32 + ".0"
    stamp = datetime.fromtimestamp(START, UTC).isoformat()
    state = {
        "schemaVersion": 1,
        "evaluatedAt": stamp,
        "evaluationStatus": "ok",
        "cursor": cursor,
        "activeIssues": [],
    }
    page = {
        "schemaVersion": 1,
        "evaluatedAt": stamp,
        "issues": [],
        "hasMore": False,
        "nextCursor": cursor,
    }
    with closing(store.writer(path)) as db:
        for raw in (None, sample(START), sample(START), sample(START, "second", 3), None):
            if raw is not None:
                state["performance"] = raw
            else:
                state.pop("performance", None)
            _, ok = probe.observe(db, START, lambda url: state if url == transport.STATE else page)
            assert ok
            if raw is None and not db.execute("SELECT count(*) FROM api_hours").fetchone()[0]:
                assert (
                    "API · 未知"
                    in dashboard.render(path, datetime.fromtimestamp(START, UTC)).decode()
                )
        report = read_performance(db, START, END)
        assert sum(report.hours[START]) == 40
        assert report.api == [("研究", "≤ 100 ms", "≤ 500 ms", "≤ 500 ms", "未知", "2")]
        assert report.jobs == [("all/nightly", "≤ 120 s", "未知", "1")]
        assert report.models == [("synthetic / demo", "$1.00", "未知")]
        assert not report.alerts
        store.record(db, START + 31 * DAY, fault="silent")
        assert not read_performance(db, START, END).api


@pytest.mark.parametrize(
    ("before", "now", "expensive"), [(4, 5, True), (5, 6, False), (1, 1.5, False)]
)
def test_week_boundaries(tmp_path, before, now, expensive):
    path = tmp_path / "monitor.db"
    with closing(store.writer(path)) as db, db:
        save(db, sample(START - WEEK - 1, cost=100 * USD, bucket=8))
        save(db, sample(START - 1, cost=before * USD))
        save(db, sample(START, bucket=3, cost=int(now * USD)))
        save(db, sample(START + DAY, bucket=3, cost=0))
        save(db, sample(END, bucket=8, cost=100 * USD))
        report = read_performance(db, START, END)
        assert len(report.days) == 2 and sum(report.days.values()) == now * USD
        assert sum("变慢" in s for s in report.alerts) == 2
        assert any("变贵" in s for s in report.alerts) == expensive
        text, html = weekly.bodies(WEEK_ID, weekly.summary(db, START, END), "https://example.test/")
        for body in (text, html):
            assert "什么变慢了、钱花在哪" in body and "p95 ≤ 500 ms" in body
            assert "synthetic / demo" in body and "$0.00" in body
            assert ("变贵" in body) == expensive
        assert "<svg" not in html and "<img" not in html
