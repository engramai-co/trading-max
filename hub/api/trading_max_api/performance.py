"""Private operations aggregates for the authenticated state read."""

import sqlite3
import time
import uuid
from bisect import bisect_left
from collections import defaultdict
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

from trading_max.diagnostics.contracts import Performance
from trading_max.diagnostics.store import open_readonly_sqlite

API = (50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)
JOB = (10, 30, 60, 120, 300, 600, 900, 1800)
GROUPS = {
    "stream": (
        "/v1/assistant/chat",
        "/v1/assistant/roles/",
        "/v1/research/{ticker}/valuation-draft",
    ),
    "holdings": ("/v1/dashboard/etfs",),
    "overview": ("/v1/dashboard",),
    "analysis": ("/v1/analysis", "/v1/artifacts"),
    "review": ("/v1/snapshots",),
    "research": (
        "/v1/research",
        "/v2/research",
        "/v1/valuation",
        "/v1/watchlist",
        "/v1/securities",
    ),
    "sectors": ("/v1/sectors", "/v1/indices"),
    "settings": ("/v1/settings", "/v1/device-sessions", "/v1/profile", "/v1/local-workspace"),
    "jobs": ("/v1/job", "/v1/refresh", "/v1/alerts", "/v1/imports"),
}


def sparse(counts):
    return [n * 10 + i for i, n in enumerate(counts) if n]


def completed_jobs(db, hour):
    totals = defaultdict(lambda: [0, 0, [0] * 9, [0] * 9])
    for scope, trigger, status, created, started, finished in db.execute(
        """SELECT scope, trigger, status, created_at, started_at, finished_at FROM jobs
        WHERE finished_at >= ? AND finished_at < ? AND status IN ('succeeded','failed','interrupted')""",
        tuple(
            datetime.fromtimestamp(h * 3600, UTC).isoformat(timespec="microseconds")
            for h in (hour - 47, hour + 1)
        ),
    ):
        end = datetime.fromisoformat(finished)
        row = totals[scope, trigger, hour - int(end.timestamp()) // 3600]
        row[0] += 1
        row[1] += status == "failed"
        if started:
            start = datetime.fromisoformat(started)
            row[2][bisect_left(JOB, (start - datetime.fromisoformat(created)).total_seconds())] += 1
            row[3][bisect_left(JOB, (end - start).total_seconds())] += 1
    jobs = defaultdict(list)
    for (scope, trigger, age), (count, failed, queue, run) in totals.items():
        jobs[f"{scope}/{trigger}"].append(
            [age, count, failed, *(-n for n in sparse(queue)), *sparse(run)]
        )
    return jobs


class PerformanceMeter:
    def __init__(self):
        self.instance = uuid.uuid4().hex
        self.hours = {}
        self.lock = Lock()

    def record(self, route, status, milliseconds):
        if route.startswith("/admin/v1/") or route in ("/health", "/ready", "/v1/browser-events"):
            return
        group = next(
            (key for key, prefixes in GROUPS.items() if route.startswith(prefixes)), "other"
        )
        hour = int(time.time()) // 3600
        with self.lock:
            if hour not in self.hours:
                self.hours = {h: v for h, v in self.hours.items() if h > hour - 48}
                self.hours[hour] = defaultdict(lambda: [0] * 12)
            row = self.hours[hour][group]
            row[0] += 1
            row[1] += 500 <= status < 600
            row[2 + bisect_left(API, milliseconds)] += 1

    def snapshot(self, root: Path) -> Performance | None:
        now = datetime.now(UTC)
        hour = int(now.timestamp()) // 3600
        api = defaultdict(list)
        with self.lock:
            for h, groups in self.hours.items():
                if 0 <= hour - h < 48:
                    for group, (count, failed, *bins) in groups.items():
                        api[group].append([hour - h, count, failed, *bins])
        with (
            suppress(sqlite3.Error, OSError, TimeoutError, ValueError, TypeError),
            open_readonly_sqlite(
                root / "trading_max.db", busy_timeout_ms=0, deadline=time.monotonic() + 1
            ) as db,
        ):
            if db is not None:
                jobs = completed_jobs(db, hour)
                dates = ((now.date() - timedelta(days=7)).isoformat(), now.date().isoformat())
                db.execute("BEGIN")
                models = [
                    tuple(row)
                    for row in db.execute(
                        """SELECT day,provider,model,count(*),sum(input_tokens),
                        coalesce(sum(output_tokens),0),sum(cost_nano_usd)
                        FROM model_requests WHERE day BETWEEN ? AND ? AND input_tokens IS NOT NULL
                        GROUP BY day,provider,model""",
                        dates,
                    )
                ]
                unsettled = dict(
                    db.execute(
                        """SELECT day,count(*) FROM model_requests
                        WHERE day BETWEEN ? AND ? AND input_tokens IS NULL
                        AND cost_nano_usd > 0 GROUP BY day""",
                        dates,
                    )
                )
                return Performance(
                    instance=self.instance,
                    hour=hour,
                    api=api,
                    jobs=jobs,
                    models=models,
                    unsettled=unsettled,
                )
        return None
