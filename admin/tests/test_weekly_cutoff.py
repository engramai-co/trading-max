from contextlib import closing
from datetime import datetime

import pytest

from trading_max_admin import dashboard, probe, store, weekly

WEEK, START, END = weekly.previous_week(datetime(2026, 12, 14, 9, tzinfo=weekly.LONDON))


@pytest.fixture
def db(tmp_path):
    with closing(store.writer(tmp_path / "ops.db")) as connection:
        with connection:
            connection.executemany(
                "INSERT INTO rounds(observed,evaluated,visible,host_guard,api_sqlite,worker_sqlite) "
                "VALUES (?,?,1,'ok','ok','ok')",
                ((t, t) for t in range(START, END - 120, 120)),
            )
        yield connection


def sample(db, observed, count):
    key = "evt_" + "1" * 24
    row = (
        key,
        "data_source_partial",
        "source:performance",
        "degraded",
        END - 600,
        observed,
        count,
        None,
    )
    batch = probe.Batch("cursor", observed, {key}, {key: row}, False, ("ok", "ok", "ok"))
    seq = store.record(db, observed, batch=batch)
    with db:
        db.execute("UPDATE rounds SET visible=1 WHERE id=?", (seq,))


@pytest.mark.parametrize("sunday, monday", [(2, 9), (2, None), (None, 9)])
def test_price_count_at_week_close_is_independent_of_later_samples(db, tmp_path, sunday, monday):
    sample(db, END - 240, 4)
    sample(db, END - 120, sunday)
    before = weekly.summary(db, START, END)
    sample(db, END, monday)
    sample(db, END + 120, monday)
    after = weekly.summary(db, START, END)
    assert before.lead == after.lead and before.sections == after.sections
    for body in weekly.bodies(WEEK, after, "https://example.test/"):
        assert ("（2 只）" if sunday else "收益数据未完全核实") in body
        assert "（9 只）" not in body
    html = dashboard.render(tmp_path / "ops.db", weekly.london(END + 120)).decode()
    assert ("（9 只）" if monday else "收益数据未完全核实") in html


def test_repeated_reads_cannot_extend_diagnostic_freshness(db, tmp_path):
    with db:
        db.execute(
            "INSERT INTO rounds(observed,evaluated,visible,host_guard,api_sqlite,worker_sqlite) "
            "VALUES (?,?,1,'ok','ok','ok')",
            (END - 120, END - 120),
        )
        db.execute("UPDATE rounds SET evaluated=? WHERE observed>=?", (END - 480, END - 480))
    html = dashboard.render(tmp_path / "ops.db", weekly.london(END - 1)).decode()
    assert "Hub 诊断数据过期" in html
    report = weekly.summary(db, START, END)
    assert report.headline == "周末状态待确认"
    assert report.days[-1].gap == 120
    assert "监控缺口 2 分钟" in html
    for body in weekly.bodies(WEEK, report, "https://example.test/"):
        assert "合计 2 分钟" in body and "Hub 诊断数据过期" in body
    with db:
        db.execute("UPDATE rounds SET evaluated=observed WHERE observed=?", (END - 120,))
    assert weekly.summary(db, START, END).headline == "上周未发现异常"


@pytest.mark.parametrize("skew, reason", [(-120, "stale"), (60, "silent")])
def test_earlier_expiry_and_network_failure_share_one_gap(db, skew, reason):
    with db:
        db.execute(
            "UPDATE rounds SET evaluated=observed+? WHERE observed=?",
            (skew, END - 240),
        )
        db.execute(
            "INSERT INTO rounds(observed,visible,fault) VALUES (?,1,'network')", (END + 240,)
        )
        db.execute(
            "INSERT INTO rounds(observed,evaluated,visible) VALUES (?,?,1)", (END + 360, END + 360)
        )
    assert store.recovered_gaps(db) == [
        {"started": END + 120 + min(0, skew), "ended": END + 360, "fault": reason}
    ]
