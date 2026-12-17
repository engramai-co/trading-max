"""Numeric-only disk readings shared by the private page and the London-week digest."""

from dataclasses import dataclass
from typing import NamedTuple

CATEGORIES = {
    "dataBytes": "业务数据",
    "researchBytes": "研究缓存",
    "deploymentBytes": "程序与部署",
    "logBytes": "运行日志",
    "backupBytes": "备份目录",
}
GB = 1_000_000_000
INVENTORY_FRESH = 8 * 3600


def numbers(raw, keys):
    if not isinstance(raw, dict):
        return None
    values = tuple(raw.get(key) for key in keys)
    return values if all(type(n) is int and 0 <= n < 2**63 for n in values) else None


def size(value):
    if not value:
        return "0 B"
    if value < 1_000_000:
        return f"{value // 1000} KB" if value >= 1000 else f"{value} B"
    if value < GB:
        return f"{value // 1_000_000} MB"
    return f"{value / GB:,.2f} GB"


def change(value):
    if value == 0:
        return "持平"
    return ("增加 " if value > 0 else "减少 ") + size(abs(value))


class Volume(NamedTuple):
    observed: int
    available: int
    capacity: int


class Inventory(NamedTuple):
    measured: int
    sizes: tuple[int, ...]

    @property
    def total(self):
        return sum(self.sizes)


@dataclass(frozen=True)
class Storage:
    volumes: list[Volume]
    inventories: list[Inventory]

    def breakdown(self):
        if not self.inventories:
            return []
        current = self.inventories[-1].sizes
        prior = self.inventories[0].sizes if len(self.inventories) > 1 else None
        rows = [
            (name, n, n - prior[i] if prior else None)
            for i, (name, n) in enumerate(zip(CATEGORIES.values(), current, strict=True))
            if n or (prior and prior[i])
        ]
        return sorted(rows, key=lambda row: -row[1])

    def growth(self):
        if len(self.inventories) < 2:
            return ""
        name, _, delta = max(self.breakdown(), key=lambda row: row[2], default=("", 0, 0))
        return f"{name}增长最多，增加 {size(delta)}" if delta > 0 else ""


def read_storage(db, start, end):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='disk_samples'").fetchone():
        return Storage([], [])
    volumes = []
    for row in db.execute(
        "SELECT observed, available, capacity FROM disk_samples "
        "WHERE observed >= ? AND observed < ? ORDER BY observed",
        (start, end),
    ):
        sample = Volume(*row)
        if volumes and volumes[-1].capacity != sample.capacity:
            volumes.clear()
        volumes.append(sample)
    inventories = [
        Inventory(row[0], tuple(row[1:]))
        for row in db.execute(
            "SELECT measured, data, research, deployment, logs, backups FROM installation_sizes "
            "WHERE measured >= ? AND measured < ? AND received < ? ORDER BY measured",
            (start, end, end),
        )
    ]
    return Storage(volumes, inventories)
