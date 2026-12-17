"""Managed storage observations stay out of the Hub request path."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from trading_max_api import storage_observation as storage


def test_volume_requires_valid_available_space(tmp_path, monkeypatch):
    assert storage.data_volume(tmp_path / "absent") is None
    usage = SimpleNamespace(total=20, free=21)
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: usage)
    assert storage.data_volume(tmp_path) is None
    usage.free = 0
    assert storage.data_volume(tmp_path).model_dump() == {"capacityBytes": 20, "availableBytes": 0}


def managed(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    data = tmp_path / "Library/Application Support/Trading Max"
    app = tmp_path / "Services/trading-max/releases/current"
    sampler = storage.InstallationSampler(data, app)
    assert sampler.enabled
    for root in sampler.roots:
        root.mkdir(parents=True)
    return sampler


def test_inventory_real_du_excludes_links_and_splits_nested_directories(tmp_path, monkeypatch):
    sampler = managed(tmp_path, monkeypatch)
    data, service, logs = sampler.roots
    for folder in (data, data / "research-cache", service, service / "backups", logs):
        folder.mkdir(exist_ok=True)
        (folder / "sample").write_bytes(os.urandom(16384))
    outside = tmp_path / "elsewhere"
    outside.write_bytes(os.urandom(1024 * 512))
    (service / "alias").symlink_to(outside)
    (service / "copy").hardlink_to(service / "sample")
    sampler._next = 0
    sampler.tick()
    assert sampler._job.wait(timeout=5) == 0
    sampler.tick()
    observed = sampler.latest
    assert observed is not None
    for key, amount in observed.model_dump().items():
        if key.endswith("Bytes"):
            assert 16384 <= amount < 32768
    sampler.tick()
    assert sampler._job is None


def test_only_managed_mac_roots_and_no_partial_or_stuck_measurements(tmp_path, monkeypatch):
    sampler = managed(tmp_path, monkeypatch)
    data, service, logs = sampler.roots
    assert not storage.InstallationSampler(tmp_path, service / "releases/current").enabled
    assert not storage.InstallationSampler(data, tmp_path).enabled
    previous = storage.allocated_sizes(
        f"5\t{data}\n8\t{service}\n2\t{logs}\n".encode(), *sampler.roots
    )
    assert previous.backup_bytes == previous.research_bytes == 0
    sampler.latest = previous
    factory = Mock()
    job = factory.return_value
    job.communicate.return_value = (b"partial", None)
    job.poll.return_value = job.returncode = 1
    monkeypatch.setattr(subprocess, "Popen", factory)
    sampler.tick()
    factory.assert_not_called()
    sampler._next = 0
    sampler.tick()
    sampler.tick()
    assert sampler.latest is previous
    sampler._next = 0
    sampler.tick()
    job.poll.return_value = None
    sampler._deadline = 0
    sampler.tick()
    job.kill.assert_called_once()
    assert sampler.latest is previous
    assert sampler._job is None
    logs.rmdir()
    logs.symlink_to(data)
    sampler._next = 0
    sampler.tick()
    assert factory.call_count == 2
    with pytest.raises(ValueError):
        storage.allocated_sizes(b"partial", *sampler.roots)
