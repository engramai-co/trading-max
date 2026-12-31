"""Probe-to-dashboard and email boundaries for optional storage readings."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from trading_max_admin import dashboard, probe, store, transport, weekly
from trading_max_admin.storage import GB, INVENTORY_FRESH, Inventory, Storage, Volume, read_storage

WEEK, START, END = weekly.previous_week(datetime(2026, 12, 21, 9, tzinfo=weekly.LONDON))
URL = "https://ops.example.test:8443/"


def inventory(when, data=3 * GB):
    return {
        "measuredAt": datetime.fromtimestamp(when, UTC).isoformat(),
        "dataBytes": data,
        "deploymentBytes": GB,
        "logBytes": 500_000_000,
        "researchBytes": 500_000_000,
        "backupBytes": 0,
    }


def feed(db, now, available, census, capacity=500 * GB, **readings):
    cursor = "v1." + "a" * 32 + ".0"
    stamp = datetime.fromtimestamp(now, UTC).isoformat()
    state = {
        "schemaVersion": 1,
        "evaluatedAt": stamp,
        "evaluationStatus": "ok",
        "activeIssues": [],
        "cursor": cursor,
        "dataVolume": {"availableBytes": available, "capacityBytes": capacity},
        "installationSize": census,
        **readings,
    }
    page = {
        "schemaVersion": 1,
        "evaluatedAt": stamp,
        "issues": [],
        "hasMore": False,
        "nextCursor": cursor,
    }
    seq, ok = probe.observe(db, now, lambda url: state if url == transport.STATE else page)
    assert ok
    with db:
        db.execute("UPDATE rounds SET visible=1 WHERE id=?", (seq,))


def test_replayed_census_is_not_growth_or_a_second_snapshot(tmp_path):
    path = tmp_path / "ops.db"
    with closing(store.writer(path)) as db:
        feed(db, START, 20 * GB, inventory(START))
        feed(db, START + 120, 19 * GB, inventory(START, 55 * GB))
        data = read_storage(db, START, END)
        assert len(data.volumes) == 2
        assert len(data.inventories) == 1 and data.inventories[0].total == 5 * GB
        assert not data.growth()
        assert "仅一次统计" in weekly.storage_chart(data)[0]
        feed(db, START + 31 * store.DAY, 22 * GB, None)
        assert read_storage(db, START, END) == Storage([], [])


def test_dashboard_and_weekly_distinguish_free_space_from_growth(tmp_path):
    path = tmp_path / "ops.db"
    with closing(store.writer(path)) as db:
        feed(db, START - 120, 400 * GB, inventory(START - 120))
        first = START + store.DAY
        feed(db, first, 32 * GB, inventory(first))
        feed(db, first + 120, GB, inventory(first))
        feed(db, END - 120, 30 * GB, inventory(END - 140, 4 * GB))
        html = dashboard.render(path, datetime.fromtimestamp(END - 30, UTC)).decode()
        assert "Hub 数据盘" in html and "每日最低余量" in html
        assert "有缺测" in html and "最低 1.00 GB" in html
        assert "合计增加 1.00 GB" in html and "可用 30.00 GB" in html
        assert "400.00 GB" not in html
        assert html.split('class="disk-plot"', 1)[1].split("</svg>", 1)[0].count("M") == 2
        feed(db, END, 80 * GB, inventory(END, 20 * GB))
        report = weekly.summary(db, START, END)
        text, mail = weekly.bodies(WEEK, report, URL)
        for body in (text, mail):
            assert "余量减少 2.00 GB" in body
            assert "最低 1.00 GB" in body
            assert "业务数据增长最多，增加 1.00 GB" in body
            assert "5.00 GB" in body and "6.00 GB" in body
            assert "400.00 GB" not in body and "80.00 GB" not in body
        assert mail.count("<a ") == 1 and "<svg" not in mail and "<img" not in mail
        assert "width:83.33%" in mail and "width:100.00%" in mail


@pytest.mark.parametrize("bad", [None, -1, True, 9.0, 2**63, "sensitive", {}, []])
def test_optional_bad_values_cannot_fail_heartbeats_or_create_zeroes(tmp_path, bad):
    with closing(store.writer(tmp_path / "admin.db")) as db:
        feed(db, START, bad, inventory(START, bad))
        feed(db, START + 120, 700 * GB, inventory(START + 999))
        feed(db, START + 240, 0, dict(inventory(START), measuredAt="2026-01-02"))
        assert read_storage(db, START, END) == Storage([Volume(START + 240, 0, 500 * GB)], [])


def test_old_database_and_stale_readings(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as old:
        assert read_storage(old, START, END) == Storage([], [])
    with closing(store.writer(path)) as db:
        feed(db, START, 20 * GB, inventory(START))
        feed(db, START + 120, 41 * GB, None, 300 * GB)
        assert read_storage(db, START, END).volumes == [Volume(START + 120, 41 * GB, 300 * GB)]
        now = START + INVENTORY_FRESH + 1
        feed(db, now, None, inventory(START))
        page = dashboard.render(path, datetime.fromtimestamp(now, UTC)).decode()
        assert "读数已过期" in page and "上次目录统计，当前未确认" in page
        assert "上次可用 41.00 GB" in page and "首次统计" in page


def test_removed_directory_shows_a_drop_and_no_false_growth():
    storage = Storage([], [Inventory(START, (0, 0, 0, 0, 5 * GB)), Inventory(END - 1, (0,) * 5)])
    assert storage.breakdown() == [("备份目录", 0, -5 * GB)]
    assert not storage.growth()
    assert "减少 5.00 GB" in dashboard.disk_section(storage, END, False)
    assert "减少 5.00 GB" in weekly.storage_chart(storage)[0]


def test_recovery_age_advances_from_evaluation_and_expires_with_visibility(tmp_path):
    path = tmp_path / "admin.db"

    def page(offset):
        return dashboard.render(path, datetime.fromtimestamp(START + offset, UTC)).decode()

    with closing(store.writer(path)) as db:
        feed(db, START, GB, None, backupConfigured=True, recoveryPointAgeSeconds=3600)
        assert '<time datetime="PT3720S">1 小时 2 分钟前</time>' in page(120)
        assert "已验证恢复点 · 未知" in page(361)
        feed(db, START + 400, GB, None, backupConfigured=True)
        assert "已验证恢复点 · 未知" in page(400)
        for age in (None, True, -1, 2**63, "bad", 3.5):
            feed(db, START + 500, GB, None, backupConfigured=True, recoveryPointAgeSeconds=age)
            assert "已验证恢复点 · 未知" in page(500)
        feed(db, START + 600, GB, None, backupConfigured=False, recoveryPointAgeSeconds=0)
        assert "已验证恢复点 · 未知" in page(600)
