"""Read a coherent pair of Hub feeds and verify the committed round through the web process."""

import http.client
import json
import os
import re
import sqlite3
import sys
import time
import zlib
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .storage import CATEGORIES, INVENTORY_FRESH, Inventory, numbers
from .store import CHANGE_LABELS, FRESH, latest, record, writer
from .transport import CURSOR, ISSUES, STATE, Expired, Unavailable, heartbeat, read_hub

EVENT_ID = "evt_[a-f0-9]{24}"
SAFETY_STATES = ("ok", "degraded", "unknown")
DEFAULT_SAFETY = ("unknown", "unknown", "unknown")


@dataclass(frozen=True)
class Batch:
    cursor: str
    evaluated: int
    active: set[str]
    updates: dict[str, tuple | None]
    degraded: bool
    runtime_safety: tuple[str, str, str] = DEFAULT_SAFETY
    volume: tuple[int, int] | None = None
    inventory: Inventory | None = None
    performance: dict | None = None
    changes: list[tuple[float, str]] | None = None
    recovery_at: int | None = None


def safety(raw) -> tuple[str, str, str]:
    if not isinstance(raw, dict):
        raise ValueError
    values = tuple(raw[key] for key in ("hostGuard", "apiSqlite", "workerSqlite"))
    if any(value not in SAFETY_STATES for value in values):
        raise ValueError
    return values


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError
    return moment.timestamp()


def stamp(value):
    return int(timestamp(value))


def inventory(raw, now):
    sizes = numbers(raw, CATEGORIES)
    if sizes is None:
        return None
    try:
        measured = stamp(raw.get("measuredAt"))
    except (ValueError, OverflowError, OSError):
        return None
    return Inventory(measured, sizes) if 0 <= now - measured <= INVENTORY_FRESH else None


def volume(raw):
    pair = numbers(raw, ("availableBytes", "capacityBytes"))
    return pair if pair and pair[1] and pair[0] <= pair[1] else None


def issue(raw, now):
    key, code, subject = raw["eventId"], raw["issueCode"], raw["subject"]
    status, impact = raw["status"], raw["impact"]
    if not (
        re.fullmatch(EVENT_ID, key)
        and re.fullmatch("[a-z_]{1,64}", code)
        and len(subject) <= 128
        and re.fullmatch(r"[a-z0-9]+:[a-z0-9_.-]+", subject)
        and status in ("active", "resolved", "merged")
        and impact in ("minor", "outage", "degraded")
    ):
        raise ValueError
    start, confirmed = stamp(raw["firstSeenAt"]), stamp(raw["lastConfirmedAt"])
    end = stamp(raw["resolvedAt"]) if raw.get("resolvedAt") else None
    if status == "merged":
        target = raw["mergedIntoEventId"]
        if not re.fullmatch(EVENT_ID, target) or target == key:
            raise ValueError
        if end is None:
            end = confirmed
    if (status == "active") != (end is None) or not start <= confirmed <= (
        end or now + 60
    ) <= now + 60:
        raise ValueError
    count = raw.get("stalePriceCount")
    if count is not None and (type(count) is not int or count < 1):
        raise ValueError
    return key, code, subject, impact, start, confirmed, count, end


def read_batch(fetch: Callable, cursor, now: int) -> Batch:
    state = fetch(STATE)
    if state["schemaVersion"] != 1 or state["evaluationStatus"] not in ("ok", "degraded"):
        raise Unavailable("evaluation")
    moment = stamp(state["evaluatedAt"])
    if not -60 <= now - moment <= FRESH:
        raise Unavailable("stale")
    if not isinstance(state["activeIssues"], list):
        raise ValueError
    runtime_safety = safety(state["runtimeSafety"]) if "runtimeSafety" in state else DEFAULT_SAFETY
    active = {}
    for raw in state["activeIssues"]:
        row = issue(raw, now)
        if row[-1] is not None or row[0] in active:
            raise ValueError
        active[row[0]] = row
    updates = {}
    changes = []
    for _ in range(64):
        page = fetch(ISSUES + ("&cursor=" + cursor if cursor else ""))
        if (
            page["schemaVersion"] != 1
            or page["evaluatedAt"] != state["evaluatedAt"]
            or not isinstance(page["issues"], list)
            or type(page["hasMore"]) is not bool
            or not re.fullmatch(CURSOR, page["nextCursor"])
        ):
            raise ValueError
        if "settingsChanges" not in page:
            changes = None
        elif changes is not None:
            for item in page["settingsChanges"]:
                at = timestamp(item["at"])
                if item["code"] in CHANGE_LABELS and 0 < at <= now + 60:
                    changes.append((at, item["code"]))
        for raw in page["issues"]:
            row = issue(raw, now)
            if row[0] in updates or (row[-1] is None and active.get(row[0]) != row):
                raise ValueError
            updates[row[0]] = None if raw["status"] == "merged" else row
        after = page["nextCursor"]
        if not page["hasMore"]:
            if (
                after != state["cursor"]
                or ".c." in after
                or any(key in updates and updates[key] != row for key, row in active.items())
            ):
                raise ValueError
            age = state.get("recoveryPointAgeSeconds")
            captured = None
            if state.get("backupConfigured") is True and type(age) is int and 0 <= age < moment:
                captured = moment - age
            return Batch(
                after,
                moment,
                set(active),
                updates | active,
                state["evaluationStatus"] == "degraded",
                runtime_safety,
                volume(state.get("dataVolume")),
                inventory(state.get("installationSize"), now),
                state.get("performance"),
                changes,
                captured,
            )
        if not (page["issues"] or page.get("settingsChanges")) or after == cursor:
            raise ValueError
        cursor = after
    raise ValueError


def observe(db, now: int, fetch=read_hub):
    last = latest(db)
    resync = db.execute("PRAGMA user_version").fetchone()[0] == 0
    cursor = None if resync or not last else last["cursor"]
    for _ in range(2):
        try:
            batch = read_batch(fetch, cursor, now)
            fault = "partial" if batch.degraded else None
            return record(db, now, batch=batch, resync=resync, fault=fault), True
        except Unavailable as exc:
            fault = str(exc)
            break
        except Expired:
            resync = True
            cursor = None
            fault = "inconsistent"
        except (TypeError, KeyError, ValueError, OverflowError, EOFError, zlib.error):
            cursor = None
            fault = "inconsistent"
        except (http.client.HTTPException, OSError, TimeoutError):
            fault = "network"
            break
    return record(db, now, fault=fault), False


def visible(seq: int):
    with closing(http.client.HTTPConnection("127.0.0.1", 18422, timeout=4)) as conn:
        conn.request("GET", "/round")
        response = conn.getresponse()
        return response.status == 200 and json.loads(response.read(256)) == {"id": seq}


def run(path, check=visible, notify=heartbeat):
    hub = page = False
    try:
        with closing(writer(path)) as db:
            seq, hub = observe(db, int(time.time()))
            if check(seq):
                with db:
                    db.execute("UPDATE rounds SET visible=1 WHERE id=?", (seq,))
                page = True
    except (sqlite3.Error, OSError, ValueError, http.client.HTTPException):
        page = False
    sent = True
    for name, success in (("hc-hub", hub), ("hc-page", page)):
        try:
            notify(name, success)
        except (OSError, ValueError, Unavailable, http.client.HTTPException):
            sent = False
    return sent and page


if __name__ == "__main__":
    sys.exit(0 if run(Path(os.environ["ADMIN_DB"])) else 1)
