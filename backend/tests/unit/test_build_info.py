from __future__ import annotations

import json
import subprocess
from pathlib import Path

from trading_max import __version__
from trading_max.infrastructure import RuntimeBuildInfo, get_runtime_build_info


def test_build_info_falls_back_to_package_version_without_git(tmp_path: Path, monkeypatch) -> None:
    def forbid_git(*_args, **_kwargs):
        raise AssertionError("runtime build info must never execute subprocess/git")

    monkeypatch.setattr(subprocess, "run", forbid_git)
    monkeypatch.setattr(subprocess, "check_output", forbid_git)
    monkeypatch.delenv("TRADING_MAX_BUILD_VERSION", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_TIME", raising=False)

    info = get_runtime_build_info(root=tmp_path)
    assert info == RuntimeBuildInfo(version=__version__, git_commit=None, build_time=None)


def test_build_info_reads_release_and_desktop_stamped_files_and_env_overrides(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("TRADING_MAX_BUILD_VERSION", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_TIME", raising=False)

    release_root = tmp_path / "release"
    release_root.mkdir()
    (release_root / ".build-info.json").write_text(
        json.dumps(
            {
                "version": "1.97.10",
                "git_commit": "0123456789abcdef0123456789abcdef01234567",
                "build_time": "2026-12-03T07:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    assert get_runtime_build_info(root=release_root) == RuntimeBuildInfo(
        version="1.97.10",
        git_commit="0123456789abcdef0123456789abcdef01234567",
        build_time="2026-12-03T07:00:00Z",
    )

    desktop_root = tmp_path / "desktop"
    desktop_root.mkdir()
    (desktop_root / "build-info.json").write_text(
        json.dumps(
            {
                "product_version": "1.98.0",
                "source_revision": "fedcba9876543210fedcba9876543210fedcba98",
                "build_time": "2026-12-03T07:15:00Z",
            }
        ),
        encoding="utf-8",
    )
    assert get_runtime_build_info(root=desktop_root) == RuntimeBuildInfo(
        version="1.98.0",
        git_commit="fedcba9876543210fedcba9876543210fedcba98",
        build_time="2026-12-03T07:15:00Z",
    )

    monkeypatch.setenv("TRADING_MAX_BUILD_VERSION", "9.9.9")
    monkeypatch.setenv("TRADING_MAX_BUILD_COMMIT", "aaaa1111")
    monkeypatch.setenv("TRADING_MAX_BUILD_TIME", "1999-01-01T00:00:00Z")
    assert get_runtime_build_info(root=release_root) == RuntimeBuildInfo(
        version="1.97.10",
        git_commit="0123456789abcdef0123456789abcdef01234567",
        build_time="2026-12-03T07:00:00Z",
    )
    assert get_runtime_build_info(root=desktop_root) == RuntimeBuildInfo(
        version="1.98.0",
        git_commit="fedcba9876543210fedcba9876543210fedcba98",
        build_time="2026-12-03T07:15:00Z",
    )

    unstamped_root = tmp_path / "unstamped"
    unstamped_root.mkdir()
    assert get_runtime_build_info(root=unstamped_root) == RuntimeBuildInfo(
        version="9.9.9",
        git_commit="aaaa1111",
        build_time="1999-01-01T00:00:00Z",
    )


def test_build_info_rejects_symlinks_oversized_and_corrupt_files(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("TRADING_MAX_BUILD_VERSION", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_TIME", raising=False)

    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"version": "9.9.9", "git_commit": "bad"}), encoding="utf-8")
    symlink_root = tmp_path / "sym"
    symlink_root.mkdir()
    (symlink_root / ".build-info.json").symlink_to(target)
    assert get_runtime_build_info(root=symlink_root).git_commit is None

    huge_root = tmp_path / "huge"
    huge_root.mkdir()
    (huge_root / ".build-info.json").write_text(" " * (65 * 1024), encoding="utf-8")
    assert get_runtime_build_info(root=huge_root).git_commit is None

    corrupt_root = tmp_path / "corrupt"
    corrupt_root.mkdir()
    (corrupt_root / ".build-info.json").write_text("{not-json", encoding="utf-8")
    assert get_runtime_build_info(root=corrupt_root).version == __version__


def test_build_info_candidate_roots_follow_repository_root_and_wheel_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    import trading_max.infrastructure.build_info as build_info_module

    stamped_repo = tmp_path / "checkout"
    stamped_repo.mkdir()
    (stamped_repo / ".build-info.json").write_text(
        json.dumps(
            {
                "version": "1.97.21",
                "git_commit": "1234567890abcdef1234567890abcdef12345678",
                "build_time": "2026-12-07T16:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    other_cwd = tmp_path / "cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)
    monkeypatch.setattr(build_info_module, "repository_root", lambda _start=None: stamped_repo)
    assert get_runtime_build_info() == RuntimeBuildInfo(
        version="1.97.21",
        git_commit="1234567890abcdef1234567890abcdef12345678",
        build_time="2026-12-07T16:00:00Z",
    )

    monkeypatch.delenv("TRADING_MAX_BUILD_VERSION", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_TIME", raising=False)
    monkeypatch.setattr(build_info_module, "repository_root", lambda _start=None: None)
    assert get_runtime_build_info() == RuntimeBuildInfo(
        version=__version__,
        git_commit=None,
        build_time=None,
    )


def test_build_info_ignores_unrelated_host_uv_workspace_build_stamp(
    tmp_path: Path, monkeypatch
) -> None:
    import trading_max.infrastructure.build_info as build_info_module

    host_project = tmp_path / "unrelated-tool"
    host_project.mkdir()
    (host_project / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    (host_project / "pyproject.toml").write_text(
        '[project]\nname = "unrelated-tool"\n\n[tool.uv.workspace]\nmembers = ["pkg"]\n',
        encoding="utf-8",
    )
    (host_project / ".build-info.json").write_text(
        json.dumps(
            {
                "version": "9.9.9",
                "git_commit": "foreign-stamp",
                "build_time": "2026-12-07T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    installed_module = (
        host_project
        / ".venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "trading_max"
        / "infrastructure"
        / "build_info.py"
    )
    installed_module.parent.mkdir(parents=True)
    installed_module.write_text("", encoding="utf-8")

    outside_cwd = tmp_path / "outside"
    outside_cwd.mkdir()
    monkeypatch.chdir(outside_cwd)
    monkeypatch.delenv("TRADING_MAX_BUILD_VERSION", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_COMMIT", raising=False)
    monkeypatch.delenv("TRADING_MAX_BUILD_TIME", raising=False)
    monkeypatch.setattr(build_info_module, "__file__", str(installed_module))

    assert get_runtime_build_info() == RuntimeBuildInfo(
        version=__version__,
        git_commit=None,
        build_time=None,
    )
