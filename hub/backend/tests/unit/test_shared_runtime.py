from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
from pathlib import Path

import pytest
from trading_max import shared_runtime
from trading_max.shared_runtime import orphan_dependencies, share_dependencies


def dependency(root: Path, name="package/data.bin", data=b"immutable package fixture" * 500):
    path = root / ".venv/lib/python3.12/site-packages" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _write_release_workspace(release: Path, member: str) -> None:
    release.mkdir(parents=True, exist_ok=True)
    (release / "VERSION").write_text("1.97.20\n", encoding="utf-8")
    (release / "pyproject.toml").write_text(
        f'[project]\nname = "trading-max"\n\n[tool.uv.workspace]\nmembers = ["{member}"]\n',
        encoding="utf-8",
    )
    member_dir = release / member
    member_dir.mkdir(parents=True, exist_ok=True)
    (member_dir / "pyproject.toml").write_text(
        '[project]\nname = "trading-max-backend"\n',
        encoding="utf-8",
    )


def test_releases_share_content_without_mutating_external_cache_and_survive_other_removal(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    original = dependency(first)
    cache = tmp_path / "external-cache"
    os.link(original, cache)
    cache_before = (cache.stat().st_ino, stat.S_IMODE(cache.stat().st_mode))
    other = dependency(second)
    pool = tmp_path / "pool"
    result = share_dependencies(first, pool)
    assert result["linkedFiles"] == 1
    assert original.stat().st_ino != cache.stat().st_ino
    assert (cache.stat().st_ino, stat.S_IMODE(cache.stat().st_mode)) == cache_before
    share_dependencies(second, pool)
    assert original.stat().st_ino == other.stat().st_ino
    assert not original.stat().st_mode & 0o222
    assert share_dependencies(first, pool)["alreadySharedFiles"] == 1
    shutil.rmtree(first)
    shutil.rmtree(pool)
    assert other.read_bytes() == cache.read_bytes()


def test_mode_separation_exclusions_and_full_dependency_roots(tmp_path):
    release, pool = tmp_path / "release", tmp_path / "pool"
    _write_release_workspace(release, "backend")
    readonly = dependency(release, "package/data.bin")
    executable = dependency(release, "package/engine")
    executable.chmod(0o755)
    excluded = [dependency(release, "__pycache__/compiled.pyc"), dependency(release, "a.pth")]
    excluded.append(dependency(release, "package/empty", b""))
    dependency(release, "alias").unlink()
    (readonly.parent.parent / "alias").symlink_to(readonly)
    web = release / "apps/web/.next/standalone/node_modules/pkg/index.js"
    web.parent.mkdir(parents=True)
    web.write_bytes(readonly.read_bytes())
    pi = release / "hub/backend/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    pi.parent.mkdir(parents=True)
    pi.write_bytes(readonly.read_bytes())
    git = release / ".git/objects/pack/data.pack"
    git.parent.mkdir(parents=True)
    git.write_bytes(readonly.read_bytes())
    before = [p.stat().st_ino for p in excluded]
    share_dependencies(release, pool)
    assert readonly.stat().st_ino == web.stat().st_ino == git.stat().st_ino == pi.stat().st_ino
    assert readonly.stat().st_ino != executable.stat().st_ino
    assert stat.S_IMODE(executable.stat().st_mode) == 0o555
    assert [p.stat().st_ino for p in excluded] == before


def test_small_packages_and_static_assets_share_without_touching_server_cache(tmp_path):
    first, second, pool = tmp_path / "first", tmp_path / "second", tmp_path / "pool"
    small = [dependency(root, "package/index.js", b"export default 1") for root in (first, second)]
    assets = []
    caches = []
    for root in (first, second):
        standalone = root / "apps/web/.next/standalone"
        for name in (".next/static/chunks/app.js", "public/icon.svg"):
            path = standalone / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic static asset")
            assets.append(path)
        cache = standalone / ".next/server/app/page.html"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"synthetic mutable page")
        caches.append((cache, cache.stat().st_ino))
        share_dependencies(root, pool)
    assert small[0].stat().st_ino == small[1].stat().st_ino
    assert len({p.stat().st_ino for p in assets}) == 1
    assert all(not p.stat().st_mode & 0o222 for p in [*small, *assets])
    assert all(p.stat().st_ino == inode and p.stat().st_mode & 0o200 for p, inode in caches)
    shutil.rmtree(first)
    shutil.rmtree(pool)
    assert small[1].read_bytes() == b"export default 1"
    assert assets[-1].read_bytes() == b"synthetic static asset"


def test_explicit_minimum_keeps_smaller_files_independent_and_rejects_zero(tmp_path):
    release, pool = tmp_path / "release", tmp_path / "pool"
    small = dependency(release, "small.js", b"export default 1")
    before = small.stat().st_ino
    share_dependencies(release, pool, minimum_bytes=4096)
    assert small.stat().st_ino == before and small.stat().st_mode & 0o200
    with pytest.raises(ValueError, match="positive file threshold"):
        share_dependencies(release, pool, minimum_bytes=0)


def test_cross_filesystem_keeps_independent_source(tmp_path, monkeypatch):
    release, pool = tmp_path / "release", tmp_path / "pool"
    source = dependency(release)
    before = source.stat()

    def unavailable(*args, **kwargs):
        raise OSError(errno.EXDEV, "cross filesystem")

    monkeypatch.setattr(shared_runtime.os, "link", unavailable)
    result = share_dependencies(release, pool)
    assert result["independentFallbackFiles"] == 1
    assert (source.stat().st_ino, source.stat().st_mode) == (before.st_ino, before.st_mode)


def test_changed_source_or_corrupt_pool_is_never_replaced(tmp_path, monkeypatch):
    release, pool = tmp_path / "release", tmp_path / "pool"
    source = dependency(release)
    original_digest = shared_runtime.file_digest
    touched = False

    def change_after_copy(path):
        nonlocal touched
        digest = original_digest(path)
        if path.name.startswith(".pending-") and not touched:
            source.write_bytes(b"new valid owner contents")
            touched = True
        return digest

    monkeypatch.setattr(shared_runtime, "file_digest", change_after_copy)
    with pytest.raises(ValueError, match="source changed"):
        share_dependencies(release, pool)
    assert source.read_bytes() == b"new valid owner contents"
    monkeypatch.setattr(shared_runtime, "file_digest", original_digest)
    source = dependency(release)
    blob = next(p for p in pool.iterdir() if not p.name.startswith("."))
    blob.chmod(0o644)
    blob.write_bytes(b"corruption")
    blob.chmod(0o444)
    before = source.stat().st_ino
    with pytest.raises(ValueError, match="unexpected contents"):
        share_dependencies(release, pool)
    assert source.stat().st_ino == before


def test_pool_symlink_escape_is_rejected_and_only_old_unlinked_content_is_eligible(tmp_path):
    release, pool = tmp_path / "release", tmp_path / "pool"
    source = dependency(release)
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(outside)
    with pytest.raises(ValueError, match="separate"):
        share_dependencies(release, alias / "nested")
    share_dependencies(release, pool)
    blob = next(p for p in pool.iterdir() if not p.name.startswith("."))
    os.utime(blob, (0, 0))
    assert orphan_dependencies(pool, 1) == []
    source.unlink()
    assert orphan_dependencies(pool, 1) == [blob]
    unknown = pool / "personal-file"
    unknown.write_bytes(b"keep")
    recent_data = b"recent immutable dependency"
    recent = pool / (hashlib.sha256(recent_data).hexdigest() + "-444")
    recent.write_bytes(recent_data)
    recent.chmod(0o444)
    assert orphan_dependencies(pool, 1) == [blob]
    blob.chmod(0o644)
    with pytest.raises(ValueError, match="corrupt or writable"):
        orphan_dependencies(pool, 1)


def test_pi_dependencies_are_shared_in_both_legacy_and_hub_layouts(tmp_path):
    legacy_release = tmp_path / "legacy"
    hub_release = tmp_path / "hub"
    pool = tmp_path / "pool"
    payload = b"synthetic pi dependency" * 100
    _write_release_workspace(legacy_release, "backend")
    _write_release_workspace(hub_release, "hub/backend")

    legacy_pi = (
        legacy_release / "hub/backend/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    )
    legacy_pi.parent.mkdir(parents=True)
    legacy_pi.write_bytes(payload)

    hub_pi = hub_release / "hub/backend/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    hub_pi.parent.mkdir(parents=True)
    hub_pi.write_bytes(payload)

    share_dependencies(legacy_release, pool)
    share_dependencies(hub_release, pool)
    assert legacy_pi.stat().st_ino == hub_pi.stat().st_ino


def test_share_dependencies_ignores_non_workspace_pi_copies(tmp_path):
    legacy_release = tmp_path / "legacy-release"
    pool = tmp_path / "pool"
    payload = b"synthetic pi dependency" * 100
    _write_release_workspace(legacy_release, "backend")

    official = (
        legacy_release / "hub/backend/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    )
    official.parent.mkdir(parents=True)
    official.write_bytes(payload)

    backup = (
        legacy_release / "runtime/backup/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    )
    backup.parent.mkdir(parents=True)
    backup.write_bytes(payload)
    backup.chmod(0o600)
    backup_before = (
        backup.stat().st_ino,
        stat.S_IMODE(backup.stat().st_mode),
        backup.stat().st_nlink,
    )

    share_dependencies(legacy_release, pool)

    assert stat.S_IMODE(official.stat().st_mode) == 0o444
    assert official.stat().st_nlink == 2
    assert (
        backup.stat().st_ino,
        stat.S_IMODE(backup.stat().st_mode),
        backup.stat().st_nlink,
    ) == backup_before

    hub_release = tmp_path / "hub-release"
    _write_release_workspace(hub_release, "hub/backend")

    hub_official = (
        hub_release / "hub/backend/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    )
    hub_official.parent.mkdir(parents=True)
    hub_official.write_bytes(payload)

    stale_legacy = (
        hub_release / "hub/backend/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    )
    stale_legacy.parent.mkdir(parents=True)
    stale_legacy.write_bytes(payload)
    stale_legacy.chmod(0o600)
    stale_before = (
        stale_legacy.stat().st_ino,
        stat.S_IMODE(stale_legacy.stat().st_mode),
        stale_legacy.stat().st_nlink,
    )

    hub_backup = (
        hub_release / "runtime/backup/src/trading_max/synthesis/_pi/node_modules/pkg/index.js"
    )
    hub_backup.parent.mkdir(parents=True)
    hub_backup.write_bytes(payload)
    hub_backup.chmod(0o600)
    hub_backup_before = (
        hub_backup.stat().st_ino,
        stat.S_IMODE(hub_backup.stat().st_mode),
        hub_backup.stat().st_nlink,
    )

    share_dependencies(hub_release, pool)

    assert hub_official.stat().st_ino == official.stat().st_ino
    assert stat.S_IMODE(hub_official.stat().st_mode) == 0o444
    assert (
        stale_legacy.stat().st_ino,
        stat.S_IMODE(stale_legacy.stat().st_mode),
        stale_legacy.stat().st_nlink,
    ) == stale_before
    assert (
        hub_backup.stat().st_ino,
        stat.S_IMODE(hub_backup.stat().st_mode),
        hub_backup.stat().st_nlink,
    ) == hub_backup_before
