"""Rebuildable, bounded history index; immutable snapshot artifacts remain authoritative."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import zlib
from collections.abc import Iterable, Iterator
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import Field, ValidationError

from .artifacts import ArtifactStore
from .dashboard_models import NavPoint, ProjectedNavPoint, WindowAttribution
from .history_projection import (
    HistoryRange,
    HistoryScope,
    portfolio_day,
    project_intraday,
    scope_points,
    window_start,
)
from .models import ApiModel, SnapshotManifest
from .projections.broker import overlay_live_broker_snapshot
from .projections.nav import intraday_nav_points, nav_series
from .projections.values import csv_rows

_KEYS = (
    "account/nav/daily_nav_a.csv",
    "account/nav/daily_nav_b.csv",
    "account/nav/daily_nav_c.csv",
    "account/nav/valuation_history.json",
    "account/nav/intraday_anchors.json",
    "account/nav/cash_flows_a.json",
    "account/nav/cash_flows_b.json",
)
_BROKER_KEY = "account/broker_snapshot_metrics.json"
_CFD_SOURCES = {_KEYS[2], "account/cfd_metrics.json", "account/cfd_ledger.json"}
_APPLICATION_ID = 0x544D4801


class CorruptHistoryCache(ValueError):
    """A derived row no longer matches the content that produced its identity."""


class HistorySnapshot(ApiModel):
    run_id: str
    broker_as_of: str
    data_revision: str
    nav: list[ProjectedNavPoint]
    intraday_nav: list[ProjectedNavPoint]
    range_attribution: WindowAttribution | None = None
    unavailable_days: list[str] = Field(default_factory=list)


def _other_ledger_dates(
    store: ArtifactStore, manifest: SnapshotManifest, accounts: dict, scope: HistoryScope | None
) -> Iterator[str]:
    """Carry scoped Money balances onto dates from the other published ledgers."""
    if scope in (None, "household"):
        return
    published = {ref.key for ref in manifest.artifacts}
    for code, account, key in zip("ABC", ("invest", "isa", "cfd"), _KEYS[:3], strict=True):
        if key not in published or (code != "C" and code not in accounts):
            continue
        if scope == account or (scope == "total" and code != "C"):
            continue
        with suppress(FileNotFoundError):
            for row in csv_rows(store.read_text(manifest.run_id, key)):
                if row.get("Date"):
                    yield row["Date"]


def daily_nav(
    store: ArtifactStore,
    manifest: SnapshotManifest,
    accounts: dict,
    *,
    scope: HistoryScope | None = None,
    calendar_dates: Iterable[str] = (),
) -> list[NavPoint]:
    run = manifest.run_id
    c_text = None
    if scope == "cfd" or (
        scope == "household" and any(ref.key in _CFD_SOURCES for ref in manifest.artifacts)
    ):
        c_text = store.read_text(run, _KEYS[2])
    elif scope is None:
        with suppress(FileNotFoundError):
            c_text = store.read_text(run, _KEYS[2])
    statuses = (
        store.read_json(run, "account/nav/status.json")
        if any(ref.key == "account/nav/status.json" for ref in manifest.artifacts)
        else {}
    )
    daily = nav_series(
        store.read_text(run, _KEYS[0]) if "A" in accounts and scope not in ("isa", "cfd") else "",
        store.read_text(run, _KEYS[1])
        if "B" in accounts and scope not in ("invest", "cfd")
        else "",
        c_text,
        calendar_dates=calendar_dates,
        statuses=statuses if scope not in ("invest", "isa", "cfd") else None,
    )
    target = {"invest": "A", "isa": "B"}.get(scope or "")
    if target and statuses.get(target, {}).get("status") == "retained":
        end = statuses[target]["asOf"][:10]
        daily = [point for point in daily if point["date"] <= end]
    return [NavPoint.model_validate(p) for p in daily]


def load_history(
    store: ArtifactStore, manifest: SnapshotManifest, *, scope: HistoryScope | None = None
) -> tuple[list[NavPoint], list[NavPoint]]:
    """Use the existing accounting projection without opening research or review artifacts."""
    run = manifest.run_id
    accounts = store.read_json(run, _BROKER_KEY)["accounts"]
    daily = daily_nav(
        store,
        manifest,
        accounts,
        scope=scope,
        calendar_dates=_other_ledger_dates(store, manifest, accounts, scope),
    )
    if scope == "cfd":
        return daily, []
    raw = None
    for key in _KEYS[3:5]:
        try:
            raw = store.read_json(run, key)
            break
        except (FileNotFoundError, TypeError, ValueError):
            pass
    flows = {}
    account = scope if scope in ("invest", "isa") else None
    for profile, key in zip(("invest", "isa"), _KEYS[5:], strict=True):
        if account is not None and profile != account:
            continue
        with suppress(FileNotFoundError, TypeError, ValueError):
            flows[profile] = store.read_json(run, key)
    return (
        daily,
        [NavPoint.model_validate(p) for p in intraday_nav_points(raw, flows, account=account)],
    )


class HistoryReader:
    """Deduplicate unchanged observations across two cached dataset revisions.

    Only this derived namespace may be reset. Reads and rebuilds share a lock,
    SQLite publishes a dataset atomically, and an oversized dataset is served
    from the original projection without retaining an oversized cache.
    """

    def __init__(
        self, store: ArtifactStore, *, byte_limit: int = 64 * 1024 * 1024, retained: bool = False
    ):
        self.store = store
        namespace = "retained-history-query-cache-v1" if retained else "history-query-cache-v1"
        self.path = store.data_root / "runtime" / namespace / "index.sqlite3"
        self.byte_limit = byte_limit
        self._lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.parent.is_symlink():
            raise ValueError("history cache must not be a symlink")
        if not self.path.exists():
            with NamedTemporaryFile(dir=self.path.parent, delete_on_close=False) as staging:
                staging.close()
                self._open(Path(staging.name), fresh=True).close()
                with suppress(FileExistsError):
                    self.path.hardlink_to(staging.name)
        if self.path.is_symlink():
            raise ValueError("history cache must not be a symlink")
        return self._open(self.path)

    @staticmethod
    def _open(path: Path, *, fresh: bool = False) -> sqlite3.Connection:
        con = sqlite3.connect(f"{path.as_uri()}?mode=rw", timeout=20, uri=True)
        try:
            if fresh:
                con.execute("PRAGMA auto_vacuum=FULL")
                con.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            if con.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID:
                raise ValueError("unrecognized history cache; original file preserved")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS datasets (id TEXT PRIMARY KEY, touched REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS observations (
                    id TEXT PRIMARY KEY, payload BLOB NOT NULL, day TEXT NOT NULL,
                    stamp REAL NOT NULL, observed INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS members (
                    dataset TEXT NOT NULL, kind INTEGER NOT NULL, position INTEGER NOT NULL,
                    observation TEXT NOT NULL, PRIMARY KEY(dataset, kind, position));
                CREATE INDEX IF NOT EXISTS member_observation ON members(observation);
                CREATE INDEX IF NOT EXISTS observation_day ON observations(day);
            """)
            path.chmod(0o600)
            return con
        except BaseException:
            con.close()
            raise

    @staticmethod
    def _decode(payload: bytes, digest: str) -> NavPoint:
        raw = zlib.decompress(payload)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise CorruptHistoryCache("history cache row checksum differs")
        return NavPoint.model_validate_json(raw)

    def _populate(
        self,
        con: sqlite3.Connection,
        revision: str,
        daily: list[NavPoint],
        intraday: list[NavPoint],
    ) -> None:
        with con:
            for kind, points in enumerate((daily, intraday)):
                rows = []
                members = []
                for position, point in enumerate(points):
                    payload = point.model_dump_json().encode()
                    digest = hashlib.sha256(payload).hexdigest()
                    parsed = datetime.fromisoformat(point.date.replace("Z", "+00:00"))
                    stamp = (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()
                    rows.append(
                        (
                            digest,
                            zlib.compress(payload),
                            portfolio_day(point.date).isoformat(),
                            stamp,
                            point.valuation_source != "reconstructed",
                        )
                    )
                    members.append((revision, kind, position, digest))
                con.executemany("INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?, ?)", rows)
                con.executemany("INSERT INTO members VALUES (?, ?, ?, ?)", members)
            con.execute(
                "INSERT INTO datasets VALUES (?, ?)", (revision, datetime.now(UTC).timestamp())
            )
            con.execute(
                "DELETE FROM datasets WHERE id NOT IN (SELECT id FROM datasets ORDER BY touched DESC LIMIT 2)"
            )
            con.execute("DELETE FROM members WHERE dataset NOT IN (SELECT id FROM datasets)")
            con.execute(
                "DELETE FROM observations WHERE id NOT IN (SELECT observation FROM members)"
            )

    def _query(
        self,
        con: sqlite3.Connection,
        revision: str,
        as_of: str,
        range_name: HistoryRange,
        scope: HistoryScope,
    ) -> tuple[list[NavPoint], list[NavPoint]]:
        joined = "FROM members m JOIN observations o ON o.id=m.observation WHERE m.dataset=? AND m.kind=?"
        daily = [
            self._decode(p[0], p[1])
            for p in con.execute(
                "SELECT o.payload,o.id " + joined + " ORDER BY m.position", (revision, 0)
            )
        ]
        if scope == "cfd":
            return daily, []
        anchors = []
        for clause in (
            "ORDER BY o.stamp LIMIT 1",
            "AND o.observed=1 ORDER BY o.stamp LIMIT 1",
            "ORDER BY o.stamp DESC LIMIT 1",
        ):
            row = con.execute(
                "SELECT o.id,o.day " + joined + " " + clause, (revision, 1)
            ).fetchone()
            if row:
                anchors.append(row)
        effective = "total" if scope == "household" else scope
        references = [portfolio_day(as_of)] + [
            portfolio_day(p.date) for p in daily if getattr(p, effective) is not None
        ]
        references += [portfolio_day(row[1]) for row in anchors]
        start = window_start(max(references), range_name)
        params: list = [revision, 1]
        where = ""
        if start is not None:
            where = " AND (o.day>=? OR o.id IN (?, ?, ?))"
            params.extend([start.isoformat(), *([a[0] for a in anchors] + [""] * 3)[:3]])
        rows = con.execute(
            "SELECT o.payload,o.id " + joined + where + " ORDER BY m.position", params
        )
        return daily, [self._decode(row[0], row[1]) for row in rows]

    def read(
        self, manifest: SnapshotManifest, range_name: HistoryRange, scope: HistoryScope
    ) -> HistorySnapshot:
        keys = {_BROKER_KEY, *_KEYS[:3]}
        if scope != "cfd":
            keys.update(_KEYS[3:5])
            if scope != "isa":
                keys.add(_KEYS[5])
            if scope != "invest":
                keys.add(_KEYS[6])
        if scope == "household":
            keys.update(_CFD_SOURCES)
        references = sorted((a.key, a.sha256) for a in manifest.artifacts if a.key in keys)
        identity = [5, references, scope]
        revision = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        broker = self.store.read_json(manifest.run_id, _BROKER_KEY)
        live = None
        with suppress(FileNotFoundError, TypeError, ValueError):
            live = self.store.read_json(manifest.run_id, "account/intraday/broker_values.json")
        as_of = str(
            overlay_live_broker_snapshot(broker, live).get("generated_at_utc")
            or manifest.created_at.isoformat()
        )
        try:
            with self._lock, closing(self._connect()) as con:
                if not con.execute("SELECT 1 FROM datasets WHERE id=?", (revision,)).fetchone():
                    daily, intraday = load_history(self.store, manifest, scope=scope)
                    self._populate(con, revision, daily, intraday)
                with con:
                    con.execute(
                        "UPDATE datasets SET touched=? WHERE id=?",
                        (datetime.now(UTC).timestamp(), revision),
                    )
                daily, intraday = self._query(con, revision, as_of, range_name, scope)
                if self.path.stat().st_size > self.byte_limit:
                    with con:
                        con.execute("DELETE FROM members")
                        con.execute("DELETE FROM observations")
                        con.execute("DELETE FROM datasets")
        except (OSError, sqlite3.DatabaseError, zlib.error, ValidationError, CorruptHistoryCache):
            logging.getLogger(__name__).warning(
                "History query index unavailable; reading immutable source"
            )
            daily, intraday = load_history(self.store, manifest, scope=scope)
            intraday = project_intraday(
                intraday, daily, as_of=as_of, range_name=range_name, scope=scope
            )
        return HistorySnapshot(
            run_id=manifest.run_id,
            broker_as_of=as_of,
            data_revision=revision,
            nav=scope_points(daily, scope),
            intraday_nav=scope_points(intraday, scope),
        )
