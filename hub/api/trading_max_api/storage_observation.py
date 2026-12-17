"""Low-frequency allocated sizes for the managed Mac installation."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from trading_max.diagnostics.contracts import DataVolume, InstallationSize


def data_volume(data_root: Path) -> DataVolume | None:
    try:
        usage = shutil.disk_usage(data_root)
    except OSError:
        return None
    if usage.total <= 0 or not 0 <= usage.free <= usage.total:
        return None
    return DataVolume(available_bytes=usage.free, capacity_bytes=usage.total)


def allocated_sizes(output: bytes, data: Path, service: Path, logs: Path) -> InstallationSize:
    sizes = {}
    for line in output.splitlines():
        blocks, path = line.split(b"\t", 1)
        sizes[Path(os.fsdecode(path))] = int(blocks) * 1024
    research = sizes.get(data / "research-cache", 0)
    backups = sizes.get(service / "backups", 0)
    return InstallationSize(
        measured_at=datetime.now(UTC),
        data_bytes=sizes[data] - research,
        research_bytes=research,
        deployment_bytes=sizes[service] - backups,
        backup_bytes=backups,
        log_bytes=sizes[logs],
    )


class InstallationSampler:
    def __init__(self, data: Path, app: Path | None) -> None:
        home = Path.home()
        self.roots = data, home / "Services/trading-max", home / "Library/Logs/Trading Max"
        self.enabled = (
            sys.platform == "darwin"
            and data == home / "Library/Application Support/Trading Max"
            and app is not None
            and app.parent == self.roots[1] / "releases"
        )
        self.latest: InstallationSize | None = None
        self._job: subprocess.Popen[bytes] | None = None
        self._next = time.monotonic() + 60

    def tick(self) -> None:
        now = time.monotonic()
        if not self.enabled or (self._job is None and now < self._next):
            return
        if self._job is None:
            self._next = now + 3600
            if any(p.is_symlink() or not p.is_dir() for p in self.roots):
                return
            self._job = subprocess.Popen(  # noqa: S603
                ["/usr/bin/du", "-kx", "-d", "1", *self.roots],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={"LC_ALL": "C"},
            )
            self._deadline = now + 120
        elif self._job.poll() is not None:
            self._next = now + 3600
            job, self._job = self._job, None
            output, _ = job.communicate()
            if job.returncode == 0:
                self.latest = allocated_sizes(output, *self.roots)
                self._next = now + 6 * 3600
        elif now >= self._deadline:
            self._next = now + 3600
            self.close()

    def close(self) -> None:
        if self._job is not None:
            job, self._job = self._job, None
            job.kill()
            job.communicate()
