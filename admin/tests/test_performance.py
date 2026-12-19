from contextlib import closing
from datetime import UTC, datetime

import pytest

from trading_max_admin import dashboard, probe, store, transport, weekly
from trading_max_admin.performance import DAY, USD, WEEK, bound, percentile, read_performance, save

WEEK_ID, START, END = weekly.previous_week(datetime(2026, 12, 21, 9, tzinfo=weekly.LONDON))


def sample(when, instance="first", bucket=1, cost=USD):
    day = datetime.fromtimestamp(when, UTC).date().isoformat()
    bins = [0] * 10
    bins[bucket] = 20
    return {
        "instance": instance,
        "hour": when // 3600,
        "api": {"research": [[0, 20, 1, *bins]]},
        "jobs": {"all/nightly": [[0, 1, 1, -10, 10 + bucket]]},
        "models": [[day, "synthetic", "demo", 1, 123, 45, cost]],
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
    base = {"schemaVersion": 1, "evaluatedAt": stamp}
    state = {**base, "evaluationStatus": "ok", "cursor": cursor, "activeIssues": []}
    page = {**base, "issues": [], "hasMore": False, "nextCursor": cursor}
    with closing(store.writer(path)) as db:

        def observe():
            _, ok = probe.observe(db, START, lambda url: state if url == transport.STATE else page)
            assert ok

        observe()
        assert "API · 未知" in dashboard.render(path, datetime.fromtimestamp(START, UTC)).decode()
        for raw in (sample(START), sample(START), sample(START, "second", 3)):
            state["performance"] = raw
            observe()
        del state["performance"]
        observe()
        report = read_performance(db, START, END)
        assert sum(report.hours[START]) == 40
        assert report.api == [("研究", "≤ 100 ms", "≤ 500 ms", "≤ 500 ms", "未知", "2")]
        assert report.jobs == [("完整更新 · 夜间", "≤ 120 s", "≤ 10 s", "未知", "1")]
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
        assert len(report.days) == 7 and sum(report.days.values()) == now * USD
        assert sum("变慢" in s for s in report.alerts) == 1
        assert any("变贵" in s for s in report.alerts) == expensive
        text, html = weekly.bodies(WEEK_ID, weekly.summary(db, START, END), "https://example.test/")
        for body in (text, html):
            assert "什么变慢了、钱花在哪" in body and "≤ 500 ms" in body
            assert "synthetic / demo" in body and "本周模型花费合计" in body
            assert "组和前 7 天持平" not in body
            assert ("变贵" in body) == expensive
        assert "<svg" not in html and "<img" not in html


def test_new_model_and_days_without_requests(tmp_path):
    with closing(store.writer(tmp_path / "monitor.db")) as db:
        current = sample(END - 1, cost=40 * USD)
        save(db, current)
        report = read_performance(db, START, END)
        assert not report.alerts and report.days.get(START) == 0
        old = sample(START - 1)
        old["models"][0][2] = "old"
        save(db, old)
        assert read_performance(db, START, END).alerts == ["变贵 · synthetic / demo $0.00 → $40.00"]


@pytest.mark.parametrize(
    ("before", "now", "bucket", "slower"),
    [(3, 3, 1, True), (2, 3, 1, False), (3, 2, 1, False), (3, 3, 0, False)],
)
def test_queue_p95(tmp_path, before, now, bucket, slower):
    with closing(store.writer(tmp_path / "monitor.db")) as db:
        for when, n, index in [(START - 1, before, 0), (START, now, bucket)]:
            raw = sample(when)
            raw["jobs"] = {"all/nightly": [[0, n, 0, -(10 * n + index), 10 * n]]}
            save(db, raw)
        report = read_performance(db, START, END)
        assert report.jobs[0][2] == bound(bucket, (10, 30))
        assert report.alerts == (
            ["变慢 · 完整更新 · 夜间 排队 p95 ≤ 10 s → ≤ 30 s"] if slower else []
        )
        for body in weekly.bodies(WEEK_ID, weekly.summary(db, START, END), "https://example.test/"):
            assert ("排队 p95" in body) == slower


def test_unsettled_daily_counts(tmp_path):
    path = tmp_path / "monitor.db"
    with closing(store.writer(path)) as db:
        raw = sample(END - 1)
        raw["unsettled"] = {"2026-12-14": 2, "2026-12-20": 1}
        with db:
            save(db, raw)
            save(db, raw)
        report = read_performance(db, START, END)
        assert report.unsettled == {START: 2, END - DAY: 1}
        assert sum(report.days.values()) == USD and len(report.models) == 1
        html = dashboard.render(path, datetime.fromtimestamp(END - 1, UTC)).decode()
        assert "$0.00<br>另有 2 次未结算" in html and "$1.00<br>另有 1 次未结算" in html
        raw["unsettled"] = {}
        save(db, raw)
        assert not read_performance(db, START, END).unsettled
