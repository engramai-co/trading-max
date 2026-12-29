"""Recorded incidents and probe gaps in half-open time intervals."""

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise

SINGLE_EVENTS = {"model_spend_limit", "assistant_turn_failed", "assistant_tool_partial_failure"}


def is_recovered(row):
    return row["ended"] is not None and row["code"] not in SINGLE_EVENTS


@dataclass(frozen=True)
class Interval:
    start: int
    end: int
    opened: int
    recovered: int
    gap: int

    def count(self, value):
        if not self.gap:
            return str(value)
        return f"{value}*" if value else "—"


def calendar_edges(start, end, zone):
    midnight = datetime.fromtimestamp(start, zone).replace(hour=0, minute=0, second=0)
    edges = [start]
    while True:
        midnight += timedelta(days=1)
        if midnight.timestamp() >= end:
            return [*edges, end]
        edges.append(int(midnight.timestamp()))


def intervals(issues, gaps, edges):
    starts = sorted(r["started"] for r in issues)
    ends = sorted(r["ended"] for r in issues if is_recovered(r))
    return [
        Interval(
            start,
            end,
            bisect_left(starts, end) - bisect_left(starts, start),
            bisect_left(ends, end) - bisect_left(ends, start),
            sum(max(0, min(g["ended"], end) - max(g["started"], start)) for g in gaps),
        )
        for start, end in pairwise(edges)
    ]
