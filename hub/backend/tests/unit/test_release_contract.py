import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tools import check_public_history, check_release_scope, check_repository_hygiene
from tools.release_contract import (
    ROOT,
    ReleaseContractError,
    extract_release_notes,
    find_changelog_release,
    project_versions,
    resolve_release_policy,
    validate_initial_version,
    validate_project_versions,
    validate_version_increment,
)
from tools.release_scope import is_non_product_path, normalize_version_surface, release_required


def test_desktop_brand_icon_does_not_allow_other_binary_history(monkeypatch) -> None:
    monkeypatch.setattr(
        check_public_history,
        "historical_paths",
        lambda: {
            "apps/desktop/src-tauri/icons/icon.png",
            "apps/desktop/src-tauri/icons/account.png",
            "apps/desktop/screenshot.png",
        },
    )
    assert check_public_history.path_violations() == [
        "apps/desktop/screenshot.png: binary or data artifact exists in history",
        "apps/desktop/src-tauri/icons/account.png: binary or data artifact exists in history",
    ]


def test_dated_events_route_does_not_allow_other_snapshot_files(monkeypatch) -> None:
    handler = "apps/web/app/api/backend/snapshots/[runId]/events/upcoming/route.ts"
    data = "apps/web/app/api/backend/snapshots/[runId]/events/upcoming/events.json"
    other_handler = "apps/web/app/api/backend/snapshots/[runId]/positions/route.ts"
    monkeypatch.setattr(
        check_public_history, "historical_paths", lambda: {handler, data, other_handler}
    )
    assert check_public_history.path_violations() == [
        f"{data}: runtime or generated material exists in history",
        f"{other_handler}: runtime or generated material exists in history",
    ]


def test_public_history_keeps_route_filenames_verbatim(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(check_public_history, "ROOT", tmp_path)
    git = check_public_history.git
    git("init", "--quiet")
    git("config", "core.ignorecase", "false")
    (tmp_path / "source").write_text("export {};\n")
    blob = git("hash-object", "-w", "source").strip()
    handler = "apps/web/app/api/backend/snapshots/[runId]/events/upcoming/route.ts"
    variants = [handler + " ", handler.replace("route.ts", "Route.ts"), handler + "\r\ncopy"]

    for path in [handler, *variants]:
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        "Record snapshot route variants",
    )

    assert check_public_history.historical_paths() == {handler, *variants}
    assert check_public_history.path_violations() == [
        f"{path}: runtime or generated material exists in history" for path in sorted(variants)
    ]


@pytest.mark.parametrize("domain", ["Gmail", "hotmail", "icloud", "outlook"])
def test_public_history_matches_email_markers_after_long_or_single_character_names(domain):
    suffix = f"@{domain}.com"
    for name in ("x", "synthetic+test", "a" * 10_000):
        assert check_public_history.PRIVATE_CONTENT_PATTERN.search(name + suffix)
    for name in ("", "synthetic ", "synthetic/"):
        assert not check_public_history.PRIVATE_CONTENT_PATTERN.search(name + suffix)


def test_public_history_checks_the_released_commit_unless_all_refs_are_requested(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(check_public_history, "ROOT", tmp_path)
    git = check_public_history.git

    def commit(email: str, message: str) -> None:
        git(
            "-c",
            "user.name=Test",
            "-c",
            f"user.email={email}",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "--allow-empty",
            "-m",
            message,
        )

    git("init", "--quiet", "--initial-branch=main")
    commit("test@users.noreply.github.com", "Release")
    git("switch", "--quiet", "-c", "contributor")
    commit("contributor@example.net", "Contributor work")
    git("switch", "--quiet", "main")

    assert check_public_history.author_violations() == []
    monkeypatch.setattr(check_public_history, "HISTORY", ("--all",))
    assert check_public_history.author_violations() == [
        "history: 1 commit(s) use non-public author domain 'example.net'"
    ]


def test_public_release_baseline_is_exactly_one_zero_zero() -> None:
    validate_initial_version("1.0.0")
    with pytest.raises(ReleaseContractError):
        validate_initial_version("0.1.0")


@pytest.mark.parametrize(
    ("base", "head"),
    [("1.2.0", "1.2.1"), ("1.2.9", "1.3.0"), ("1.9.9", "2.0.0")],
)
def test_accepts_one_conventional_semver_increment(base: str, head: str) -> None:
    validate_version_increment(base, head)


@pytest.mark.parametrize(
    ("base", "head"),
    [("1.2.0", "1.2.0"), ("1.2.0", "1.2.2"), ("1.2.0", "1.3.1"), ("1.2.0", "2.1.0")],
)
def test_rejects_missing_or_skipped_semver_increments(base: str, head: str) -> None:
    with pytest.raises(ReleaseContractError):
        validate_version_increment(base, head)


def test_requires_the_top_formal_changelog_release_to_match() -> None:
    text = """# Changelog

## [Unreleased]

## [1.2.1] - 2026-09-01

### Fixed

- Preserve visible evidence gaps.

## [1.2.0] - 2026-08-30
"""

    release = find_changelog_release(text, "1.2.1")

    assert release.released_on == "2026-09-01"
    assert extract_release_notes(text, "1.2.1") == (
        "### Fixed\n\n- Preserve visible evidence gaps.\n"
    )


def test_rejects_an_empty_or_uncategorized_changelog_release() -> None:
    with pytest.raises(ReleaseContractError):
        find_changelog_release(
            "# Changelog\n\n## [1.2.1] - 2026-09-01\n\n- Missing category.\n",
            "1.2.1",
        )


def test_repository_version_surfaces_match_version_file() -> None:
    expected = (ROOT / "VERSION").read_text(encoding="utf-8").strip()

    versions = validate_project_versions(expected)

    assert len(versions) >= 10
    assert set(project_versions().values()) == {expected}


def test_ci_publishes_releases_in_same_run_and_manual_release_is_dispatch_only() -> None:
    assert not (ROOT / ".github" / "workflows" / "auto-release.yml").exists()

    ci_workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    release_workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    publish_workflow = (ROOT / ".github" / "workflows" / "publish-release.yml").read_text(
        encoding="utf-8"
    )

    assert "branches: [main]" in ci_workflow
    assert "name: Backend (pytest)" in ci_workflow
    assert "name: Secret and artifact scan" in ci_workflow
    assert "name: Dependency audit" in ci_workflow
    assert "name: Migration and deployment contracts" in ci_workflow
    assert "python tools/prepare_release.py" in ci_workflow
    assert "uses: ./.github/workflows/publish-release.yml" in ci_workflow
    assert "workflow_run" not in ci_workflow

    assert "workflow_dispatch:" in release_workflow
    assert "tags:" not in release_workflow
    assert "uses: ./.github/workflows/publish-release.yml" in release_workflow

    assert "workflow_call:" in publish_workflow
    assert "tools/check_release_readiness.py --public" in publish_workflow


def test_release_contract_supports_non_product_changes_and_explicit_hotfixes() -> None:
    workflow = (ROOT / ".github" / "workflows" / "release-contract.yml").read_text(encoding="utf-8")

    assert "hotfix:no-release" in workflow
    assert "Resolve release scope" in workflow
    assert "steps.scope.outputs.release_required" in workflow
    assert "Preserve the product version for non-product changes" in workflow
    assert 'test "$BASE_VERSION" = "$HEAD_VERSION"' in workflow
    assert "python tools/check_unreleased_changelog.py" in workflow


def test_ordinary_documentation_changes_still_do_not_release():
    assert (
        resolve_release_policy(base="1.4.0", head="1.4.0", product=False, documentation=True)
        == "non-product"
    )


def test_explicit_documentation_patch_uses_normal_release_gates():
    assert (
        resolve_release_policy(
            base="1.4.0",
            head="1.4.1",
            product=False,
            documentation=True,
            documentation_release=True,
        )
        == "release"
    )
    workflow = (ROOT / ".github/workflows/release-contract.yml").read_text()
    assert "release:documentation" in workflow
    assert "Require aligned package versions" in workflow
    assert "Validate release notes and tag availability" in workflow


@pytest.mark.parametrize(
    "head,product,documentation,hotfix",
    [
        ("1.4.0", False, True, False),
        ("1.4.2", False, True, False),
        ("1.5.0", False, True, False),
        ("1.4.1", True, True, False),
        ("1.4.1", False, False, False),
        ("1.4.1", False, True, True),
    ],
)
def test_documentation_label_cannot_bypass_scope_or_patch_rules(
    head, product, documentation, hotfix
):
    with pytest.raises(ReleaseContractError):
        resolve_release_policy(
            base="1.4.0",
            head=head,
            product=product,
            documentation=documentation,
            hotfix=hotfix,
            documentation_release=True,
        )


RUNTIME_TEST_ROUTES_AND_MANUALS = (
    "apps/web/app/api/backend/settings/integrations/alpaca/test/route.ts",
    "apps/web/app/api/backend/settings/integrations/deepseek/test/route.ts",
    "apps/web/app/api/backend/settings/integrations/eodhd/test/route.ts",
    "apps/web/app/api/backend/settings/integrations/trading212/[profile]/test/route.ts",
    "apps/web/app/api/backend/settings/llm/providers/[provider]/assistant/test/route.ts",
    "apps/web/app/api/backend/settings/llm/providers/[provider]/test/route.ts",
    "hub/api/trading_max_api/agent/skills/decision-review/SKILL.md",
    "hub/api/trading_max_api/agent/skills/earnings-comparison/SKILL.md",
    "hub/api/trading_max_api/agent/skills/return-attribution/SKILL.md",
)


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "docs/assets/research-overview-1080p.png",
        "docs/architecture/maxai-prompt-zh.md",
        ".github/workflows/release-contract.yml",
        ".agents/skills/delete-comment/SKILL.md",
        "tools/check_release_scope.py",
        "deploy/macos/production-smoke.sh",
        "backend/tests/unit/test_release_contract.py",
        "services/api/tests/test_release_workflow_scripts.py",
        "hub/backend/tests/unit/test_release_contract.py",
        "hub/api/tests/test_release_workflow_scripts.py",
        "hub/api/tests/agent/skills/decision-review/SKILL.md",
        "hub/api/trading_max_api/agent/skills/README.md",
        "hub/api/trading_max_api/agent/skills/decision-review/README.md",
        "hub/api/trading_max_api/agent/skills/decision-review/notes.md",
        "hub/api/trading_max_api/agent/skills/../SKILL.md",
        "hub/api/trading_max_api/agent/skills/decision-review/sub/SKILL.md",
        "apps/web/lib/chart-domain.test.ts",
        "apps/web/app/account-analysis/route.test.ts",
        "apps/web/app/manifest.webmanifest/route.test.ts",
        "apps/web/app/api/backend/settings/integrations/alpaca/test/route.test.ts",
        "apps/web/app/api/backend/settings/integrations/trading212/[profile]/test/route.spec.ts",
        "apps/web/app/api/backend/settings/integrations/alpaca/test/helpers.ts",
        "apps/web/app/api/backend/settings/integrations/alpaca/test/README.md",
        "apps/web/app/AGENTS.md",
        "apps/web/e2e/routes.spec.ts",
        "apps/web/tests/fixtures/historical-events.json",
        "admin/pyproject.toml",
        "admin/uv.lock",
        "admin/src/trading_max_admin/__init__.py",
        "admin/tests/test_isolation.py",
        "apps/ios/Package.swift",
        "apps/ios/TradingMax/App.swift",
        ".git-blame-ignore-revs",
        "hub/backend/AGENTS.md",
        "hub/api/AGENTS.md",
        "apps/web/AGENTS.md",
        "admin/AGENTS.md",
    ],
)
def test_non_product_paths_do_not_require_a_release(path: str) -> None:
    assert is_non_product_path(path)
    assert not release_required([path])


@pytest.mark.parametrize(
    "path",
    [
        "apps/web/components/portfolio-charts.tsx",
        "backend/src/trading_max/analytics/performance.py",
        "services/api/trading_max_api/app.py",
        "hub/backend/src/trading_max/analytics/performance.py",
        "hub/api/trading_max_api/app.py",
        "deploy/macos/deploy.sh",
        "apps/web/package.json",
        *RUNTIME_TEST_ROUTES_AND_MANUALS,
        "./apps/web/app/api/backend/settings/integrations/alpaca/test/route.ts",
        "apps\\web\\app\\api\\backend\\settings\\integrations\\alpaca\\test\\route.ts",
        "apps/web/app/api/backend/settings/integrations/alpaca/test/Route.ts",
        "apps/web/app/api/backend/settings/integrations/new-provider/test/route.ts",
        "apps/web/app/test/page.tsx",
        "apps/web/app/tests/route.ts",
        "apps/web/app/e2e/route.ts",
        "apps/web/app/fixtures/route.ts",
        "hub/api/trading_max_api/agent/skills/new-manual/SKILL.md",
        "hub/api/trading_max_api/agent/skills/test/SKILL.md",
        "hub/api/trading_max_api/agent/skills/decision-review/../return-attribution/SKILL.md",
        "hub/api/trading_max_api/agent/skills/decision-review/skill.md",
    ],
)
def test_product_paths_require_a_release(path: str) -> None:
    assert not is_non_product_path(path)
    assert release_required(["README.md", path])


def test_all_web_routes_and_agent_manuals_require_a_release() -> None:
    web_routes = sorted(
        path.relative_to(ROOT).as_posix() for path in (ROOT / "apps/web/app").rglob("route.ts")
    )
    manuals = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "hub/api/trading_max_api/agent/skills").glob("*/SKILL.md")
    )
    runtime_paths = [*web_routes, *manuals]
    assert set(RUNTIME_TEST_ROUTES_AND_MANUALS) <= set(runtime_paths)
    assert [path for path in runtime_paths if is_non_product_path(path)] == []


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        ("VERSION", "1.0.4\n", "1.0.5\n"),
        (
            "package.json",
            '{"name":"trading-max","version":"1.0.4","private":true}',
            '{"name":"trading-max","version":"1.0.5","private":true}',
        ),
        (
            "pyproject.toml",
            '[project]\nname = "trading-max"\nversion = "1.0.4"\n',
            '[project]\nname = "trading-max"\nversion = "1.0.5"\n',
        ),
        (
            "backend/pyproject.toml",
            '[project]\nname = "trading-max-backend"\nversion = "1.0.4"\n',
            '[project]\nname = "trading-max-backend"\nversion = "1.0.5"\n',
        ),
        (
            "hub/backend/pyproject.toml",
            '[project]\nname = "trading-max-backend"\nversion = "1.0.4"\n',
            '[project]\nname = "trading-max-backend"\nversion = "1.0.5"\n',
        ),
        (
            "hub/api/pyproject.toml",
            '[project]\nname = "trading-max-api"\nversion = "1.0.4"\n',
            '[project]\nname = "trading-max-api"\nversion = "1.0.5"\n',
        ),
        (
            "services/api/pyproject.toml",
            '[project]\nname = "trading-max-api"\nversion = "1.0.4"\n',
            '[project]\nname = "trading-max-api"\nversion = "1.0.5"\n',
        ),
        (
            "backend/src/trading_max/__init__.py",
            '__version__ = "1.0.4"\n',
            '__version__ = "1.0.5"\n',
        ),
        (
            "hub/backend/src/trading_max/__init__.py",
            '__version__ = "1.0.4"\n',
            '__version__ = "1.0.5"\n',
        ),
        (
            "uv.lock",
            (
                '[[package]]\nname = "trading-max"\nversion = "1.0.4"\n'
                '[[package]]\nname = "trading-max-backend"\nversion = "1.0.4"\n'
                '[[package]]\nname = "trading-max-api"\nversion = "1.0.4"\n'
            ),
            (
                '[[package]]\nname = "trading-max"\nversion = "1.0.5"\n'
                '[[package]]\nname = "trading-max-backend"\nversion = "1.0.5"\n'
                '[[package]]\nname = "trading-max-api"\nversion = "1.0.5"\n'
            ),
        ),
    ],
)
def test_version_only_surface_changes_do_not_create_product_scope(
    path: str,
    before: str,
    after: str,
) -> None:
    assert normalize_version_surface(path, before) == normalize_version_surface(path, after)


def test_release_actions_are_pinned_to_full_commit_shas() -> None:
    workflow_paths = (
        ROOT / ".github" / "workflows" / "ci.yml",
        ROOT / ".github" / "workflows" / "publish-release.yml",
        ROOT / ".github" / "workflows" / "release-contract.yml",
        ROOT / ".github" / "workflows" / "release.yml",
        ROOT / ".github" / "workflows" / "security.yml",
    )
    for workflow_path in workflow_paths:
        for line in workflow_path.read_text(encoding="utf-8").splitlines():
            if "uses:" not in line:
                continue
            target = line.split("uses:", maxsplit=1)[1].strip()
            if target.startswith("./"):
                continue
            reference = target.split("@", maxsplit=1)[-1].split()[0]
            assert len(reference) == 40
            assert all(character in "0123456789abcdef" for character in reference)
            assert "# v" in target


def test_historical_releases_use_the_current_public_history_policy() -> None:
    publish_workflow = (ROOT / ".github" / "workflows" / "publish-release.yml").read_text(
        encoding="utf-8"
    )
    release_workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    assert "Validate current public-history policy" in publish_workflow
    assert 'git worktree add --detach "$policy_root" origin/main' in publish_workflow
    assert 'python "$policy_root/tools/check_public_history.py"' in publish_workflow
    assert "uses: ./.github/workflows/publish-release.yml" in release_workflow


def _git_run(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    completed = subprocess.run(  # noqa: S603
        [git, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _write_file(repo: Path, rel_path: str, content: str) -> None:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _commit_all(repo: Path, message: str) -> str:
    _git_run(repo, "add", "-A")
    _git_run(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--quiet",
        "-m",
        message,
    )
    return _git_run(repo, "rev-parse", "HEAD")


def _init_repo(repo: Path) -> None:
    _git_run(repo, "init", "--quiet", "-b", "main")


def test_check_release_scope_handles_old_layout_new_layout_add_delete_and_renames(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    _write_file(tmp_path, "VERSION", "1.97.20\n")
    _write_file(
        tmp_path,
        "backend/pyproject.toml",
        '[project]\nname = "trading-max-backend"\nversion = "1.97.20"\n',
    )
    _write_file(
        tmp_path,
        "backend/src/trading_max/__init__.py",
        '__version__ = "1.97.20"\n',
    )
    _write_file(tmp_path, "backend/src/trading_max/mod.py", "VALUE = 1\n")
    _write_file(tmp_path, "backend/tests/unit/test_mod.py", "def test_ok(): pass\n")
    base_old = _commit_all(tmp_path, "old layout baseline")

    _write_file(tmp_path, "VERSION", "1.97.21\n")
    _write_file(
        tmp_path,
        "backend/pyproject.toml",
        '[project]\nname = "trading-max-backend"\nversion = "1.97.21"\n',
    )
    _write_file(
        tmp_path,
        "backend/src/trading_max/__init__.py",
        '__version__ = "1.97.21"\n',
    )
    _write_file(tmp_path, "admin/src/trading_max_admin/__init__.py", '__version__ = "0.1.0"\n')
    _write_file(tmp_path, "apps/ios/TradingMax/App.swift", "struct App {}\n")
    old_non_product = _commit_all(tmp_path, "old layout version bump plus admin and ios")
    paths = check_release_scope.changed_paths(base_old, old_non_product, cwd=tmp_path)
    assert check_release_scope.product_paths(base_old, old_non_product, paths, cwd=tmp_path) == []

    _write_file(
        tmp_path,
        "services/api/pyproject.toml",
        '[project]\nname = "trading-max-api"\nversion = "1.97.21"\n',
    )
    added_surface = _commit_all(tmp_path, "add services api pyproject")
    added_paths = check_release_scope.changed_paths(old_non_product, added_surface, cwd=tmp_path)
    assert check_release_scope.product_paths(
        old_non_product, added_surface, added_paths, cwd=tmp_path
    ) == ["services/api/pyproject.toml"]

    (tmp_path / "hub/backend/tests/unit").mkdir(parents=True, exist_ok=True)
    _git_run(tmp_path, "mv", "backend/tests/unit/test_mod.py", "hub/backend/tests/unit/test_mod.py")
    test_move = _commit_all(tmp_path, "move backend test to hub")
    test_move_paths = check_release_scope.changed_paths(added_surface, test_move, cwd=tmp_path)
    assert (
        check_release_scope.product_paths(added_surface, test_move, test_move_paths, cwd=tmp_path)
        == []
    )

    (tmp_path / "hub/backend/src/trading_max").mkdir(parents=True, exist_ok=True)
    (tmp_path / "hub/api").mkdir(parents=True, exist_ok=True)
    _git_run(tmp_path, "mv", "backend/pyproject.toml", "hub/backend/pyproject.toml")
    _git_run(
        tmp_path,
        "mv",
        "backend/src/trading_max/__init__.py",
        "hub/backend/src/trading_max/__init__.py",
    )
    _git_run(tmp_path, "mv", "services/api/pyproject.toml", "hub/api/pyproject.toml")
    moved_surfaces = _commit_all(tmp_path, "move version surfaces into hub")
    moved_paths = check_release_scope.changed_paths(test_move, moved_surfaces, cwd=tmp_path)
    assert sorted(
        check_release_scope.product_paths(test_move, moved_surfaces, moved_paths, cwd=tmp_path)
    ) == [
        "backend/pyproject.toml",
        "backend/src/trading_max/__init__.py",
        "hub/api/pyproject.toml",
        "hub/backend/pyproject.toml",
        "hub/backend/src/trading_max/__init__.py",
        "services/api/pyproject.toml",
    ]

    _write_file(tmp_path, "VERSION", "1.97.22\n")
    _write_file(
        tmp_path,
        "hub/backend/pyproject.toml",
        '[project]\nname = "trading-max-backend"\nversion = "1.97.22"\n',
    )
    _write_file(
        tmp_path,
        "hub/backend/src/trading_max/__init__.py",
        '__version__ = "1.97.22"\n',
    )
    _write_file(
        tmp_path,
        "hub/api/pyproject.toml",
        '[project]\nname = "trading-max-api"\nversion = "1.97.22"\n',
    )
    _write_file(tmp_path, "hub/api/tests/test_api.py", "def test_api(): pass\n")
    new_layout_version_only = _commit_all(tmp_path, "new layout version only and hub api test")
    new_paths = check_release_scope.changed_paths(
        moved_surfaces, new_layout_version_only, cwd=tmp_path
    )
    assert (
        check_release_scope.product_paths(
            moved_surfaces, new_layout_version_only, new_paths, cwd=tmp_path
        )
        == []
    )

    _write_file(
        tmp_path,
        "hub/api/pyproject.toml",
        '[project]\nname = "trading-max-api"\nversion = "1.97.22"\ndependencies = ["httpx"]\n',
    )
    new_layout_dep = _commit_all(tmp_path, "new layout hub api dependency change")
    dep_paths = check_release_scope.changed_paths(
        new_layout_version_only, new_layout_dep, cwd=tmp_path
    )
    assert check_release_scope.product_paths(
        new_layout_version_only, new_layout_dep, dep_paths, cwd=tmp_path
    ) == ["hub/api/pyproject.toml"]

    _git_run(tmp_path, "rm", "hub/api/pyproject.toml")
    deleted_surface = _commit_all(tmp_path, "delete hub api pyproject")
    deleted_paths = check_release_scope.changed_paths(new_layout_dep, deleted_surface, cwd=tmp_path)
    assert check_release_scope.product_paths(
        new_layout_dep, deleted_surface, deleted_paths, cwd=tmp_path
    ) == ["hub/api/pyproject.toml"]

    _git_run(tmp_path, "mv", "backend/src/trading_max/mod.py", "admin/src/trading_max_admin/mod.py")
    moved_out_of_product = _commit_all(tmp_path, "move product module into admin")
    moved_out_paths = check_release_scope.changed_paths(
        deleted_surface, moved_out_of_product, cwd=tmp_path
    )
    assert check_release_scope.product_paths(
        deleted_surface, moved_out_of_product, moved_out_paths, cwd=tmp_path
    ) == ["backend/src/trading_max/mod.py"]

    github_output = tmp_path / "github_output.txt"
    cli_result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(ROOT / "tools" / "check_release_scope.py"),
            "--base",
            moved_surfaces,
            "--head",
            new_layout_version_only,
            "--github-output",
            str(github_output),
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "non-product change; release skipped" in cli_result.stdout
    assert "release_required=false\n" in github_output.read_text(encoding="utf-8")


def test_check_release_scope_handles_non_ascii_paths_in_admin_and_ios(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _write_file(repo, "VERSION", "1.97.20\n")
    _write_file(repo, "README.md", "# Trading Max\n")
    base = _commit_all(repo, "baseline")

    _write_file(repo, "apps/ios/资产.swift", "struct Asset {}\n")
    ios_commit = _commit_all(repo, "add non-ascii ios source")
    ios_out = tmp_path / "ios_output.txt"
    ios_cli = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(ROOT / "tools" / "check_release_scope.py"),
            "--base",
            base,
            "--head",
            ios_commit,
            "--github-output",
            str(ios_out),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "non-product change; release skipped" in ios_cli.stdout
    assert "release_required=false\n" in ios_out.read_text(encoding="utf-8")

    _write_file(repo, "admin/探针.py", "PROBE = True\n")
    admin_commit = _commit_all(repo, "add non-ascii admin source")
    admin_out = tmp_path / "admin_output.txt"
    admin_cli = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(ROOT / "tools" / "check_release_scope.py"),
            "--base",
            ios_commit,
            "--head",
            admin_commit,
            "--github-output",
            str(admin_out),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "non-product change; release skipped" in admin_cli.stdout
    assert "release_required=false\n" in admin_out.read_text(encoding="utf-8")

    _write_file(repo, "hub/backend/src/资产.py", "VALUE = 1\n")
    product_commit = _commit_all(repo, "add non-ascii product source")
    product_out = tmp_path / "product_output.txt"
    product_cli = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(ROOT / "tools" / "check_release_scope.py"),
            "--base",
            admin_commit,
            "--head",
            product_commit,
            "--github-output",
            str(product_out),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "product release required" in product_cli.stdout
    assert "- hub/backend/src/资产.py" in product_cli.stdout
    assert "release_required=true\n" in product_out.read_text(encoding="utf-8")


def test_check_release_scope_requires_release_for_each_runtime_route_or_manual(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _write_file(repo, "VERSION", "1.107.15\n")
    _write_file(repo, "pyproject.toml", '[project]\nname = "trading-max"\nversion = "1.107.15"\n')
    for rel_path in RUNTIME_TEST_ROUTES_AND_MANUALS:
        _write_file(repo, rel_path, "baseline\n")
    base = _commit_all(repo, "baseline")

    for index, rel_path in enumerate(RUNTIME_TEST_ROUTES_AND_MANUALS):
        _git_run(repo, "switch", "--quiet", "-c", f"alone-{index}", base)
        _write_file(repo, rel_path, "updated\n")
        alone_commit = _commit_all(repo, f"update {rel_path}")
        alone_paths = check_release_scope.changed_paths(base, alone_commit, cwd=repo)
        assert check_release_scope.product_paths(base, alone_commit, alone_paths, cwd=repo) == [
            rel_path
        ]
        alone_out = tmp_path / f"alone-{index}.txt"
        alone_cli = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(ROOT / "tools" / "check_release_scope.py"),
                "--base",
                base,
                "--head",
                alone_commit,
                "--github-output",
                str(alone_out),
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "product release required" in alone_cli.stdout
        assert f"- {rel_path}" in alone_cli.stdout
        assert alone_out.read_text(encoding="utf-8") == (
            "release_required=true\ndocumentation_changed=false\n"
        )
        assert (
            resolve_release_policy(
                base="1.107.15", head="1.107.15", product=True, documentation=False
            )
            == "release"
        )

        _git_run(repo, "switch", "--quiet", "-c", f"versioned-{index}", alone_commit)
        _write_file(repo, "VERSION", "1.107.16\n")
        _write_file(
            repo, "pyproject.toml", '[project]\nname = "trading-max"\nversion = "1.107.16"\n'
        )
        versioned_commit = _commit_all(repo, f"bump version with {rel_path}")
        versioned_paths = check_release_scope.changed_paths(base, versioned_commit, cwd=repo)
        assert check_release_scope.product_paths(
            base, versioned_commit, versioned_paths, cwd=repo
        ) == [rel_path]
        versioned_out = tmp_path / f"versioned-{index}.txt"
        versioned_cli = subprocess.run(  # noqa: S603
            [
                sys.executable,
                str(ROOT / "tools" / "check_release_scope.py"),
                "--base",
                base,
                "--head",
                versioned_commit,
                "--github-output",
                str(versioned_out),
            ],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "product release required" in versioned_cli.stdout
        assert f"- {rel_path}" in versioned_cli.stdout
        assert versioned_out.read_text(encoding="utf-8") == (
            "release_required=true\ndocumentation_changed=false\n"
        )
        assert (
            resolve_release_policy(
                base="1.107.15", head="1.107.16", product=True, documentation=False
            )
            == "release"
        )
        with pytest.raises(ReleaseContractError):
            resolve_release_policy(
                base="1.107.15",
                head="1.107.16",
                product=True,
                documentation=False,
                documentation_release=True,
            )


def test_check_release_scope_accepts_blame_ignore_and_nested_agents_docs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _write_file(repo, "VERSION", "1.97.20\n")
    _write_file(repo, "AGENTS.md", "# Root\n")
    base = _commit_all(repo, "baseline")

    _write_file(repo, ".git-blame-ignore-revs", f"{base}\n")
    _write_file(repo, "hub/backend/AGENTS.md", "# Hub Backend\n")
    _write_file(repo, "hub/api/AGENTS.md", "# Hub API\n")
    _write_file(repo, "apps/web/AGENTS.md", "# Web\n")
    followup = _commit_all(repo, "add blame ignore and subdirectory agents docs")
    github_output = tmp_path / "followup_output.txt"
    cli_result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(ROOT / "tools" / "check_release_scope.py"),
            "--base",
            base,
            "--head",
            followup,
            "--github-output",
            str(github_output),
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "non-product change; release skipped" in cli_result.stdout
    assert "release_required=false\n" in github_output.read_text(encoding="utf-8")


def test_public_history_accepts_hub_admin_ios_allowlists_and_rejects_violations(
    monkeypatch,
) -> None:
    paths = {
        "backend/src/trading_max/reference/data/gics-nodes-2026.json",
        "hub/backend/src/trading_max/reference/data/gics-nodes-2026.json",
        "hub/backend/src/trading_max/reference/data/leak.sqlite",
        "hub/backend/data/private.json",
        "hub/api/.env",
        "admin/.env.example",
        "admin/.env",
        "admin/.env.ovh",
        "admin/data/state.json",
        "admin/probes.sqlite",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/icon.png",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/leak.sqlite",
        "apps/ios/screenshot.png",
        "apps/ios/DerivedData/build.txt",
        "apps/ios/TradingMax.xcodeproj/xcuserdata/dev.plist",
        "apps/ios/signing.p12",
        "apps/ios/dev.mobileprovision",
        "apps/ios/cert.cer",
    }
    monkeypatch.setattr(check_public_history, "historical_paths", lambda: paths)
    assert check_public_history.path_violations() == [
        "admin/.env: environment file exists in history",
        "admin/.env.ovh: environment file exists in history",
        "admin/data/state.json: runtime or generated material exists in history",
        "admin/probes.sqlite: binary or data artifact exists in history",
        "apps/ios/DerivedData/build.txt: runtime or generated material exists in history",
        "apps/ios/TradingMax.xcodeproj/xcuserdata/dev.plist: runtime or generated material exists in history",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/leak.sqlite: binary or data artifact exists in history",
        "apps/ios/cert.cer: signing material exists in history",
        "apps/ios/dev.mobileprovision: signing material exists in history",
        "apps/ios/screenshot.png: binary or data artifact exists in history",
        "apps/ios/signing.p12: signing material exists in history",
        "hub/api/.env: environment file exists in history",
        "hub/backend/data/private.json: runtime or generated material exists in history",
        "hub/backend/src/trading_max/reference/data/leak.sqlite: runtime or generated material exists in history",
    ]


def test_public_history_unconditionally_rejects_signing_material_in_asset_dirs(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        check_public_history,
        "historical_paths",
        lambda: {
            "docs/assets/overview.png",
            "docs/assets/signing.p12",
            "apps/web/public/brand/logo.png",
            "apps/web/public/brand/profile.mobileprovision",
            "apps/desktop/src-tauri/icons/icon.png",
            "apps/desktop/src-tauri/icons/cert.cer",
            "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/icon.png",
            "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/cert.cer",
            "backend/src/trading_max/reference/data/signing.p12",
        },
    )
    assert check_public_history.path_violations() == [
        "apps/desktop/src-tauri/icons/cert.cer: signing material exists in history",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/cert.cer: signing material exists in history",
        "apps/web/public/brand/profile.mobileprovision: signing material exists in history",
        "backend/src/trading_max/reference/data/signing.p12: signing material exists in history",
        "docs/assets/signing.p12: signing material exists in history",
    ]


def test_public_history_preserves_legacy_reference_data_prefix_while_restricting_hub_data(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        check_public_history,
        "historical_paths",
        lambda: {
            "backend/src/trading_max/reference/data/README.md",
            "backend/src/trading_max/reference/data/gics-nodes-2026.json",
            "hub/backend/src/trading_max/reference/data/gics-nodes-2026.json",
            "hub/backend/src/trading_max/reference/data/README.md",
            "hub/backend/src/trading_max/reference/data/leak.sqlite",
        },
    )
    assert check_public_history.path_violations() == [
        "hub/backend/src/trading_max/reference/data/README.md: runtime or generated material exists in history",
        "hub/backend/src/trading_max/reference/data/leak.sqlite: runtime or generated material exists in history",
    ]


def test_repository_hygiene_covers_hub_admin_and_ios_while_preserving_legacy_rules(
    tmp_path: Path,
    monkeypatch,
) -> None:
    assert "backend/" in check_repository_hygiene.PRODUCT_ROOTS
    assert "services/" in check_repository_hygiene.PRODUCT_ROOTS
    assert "hub/" in check_repository_hygiene.PRODUCT_ROOTS
    assert "admin/" in check_repository_hygiene.PRODUCT_ROOTS
    assert "apps/" in check_repository_hygiene.PRODUCT_ROOTS

    files = [
        "backend/src/trading_max/reference/data/gics-nodes-2026.json",
        "hub/backend/src/trading_max/reference/data/gics-nodes-2026.json",
        "hub/backend/src/trading_max/reference/data/leak.sqlite",
        "hub/backend/data/private.json",
        "hub/api/.env.local",
        "admin/.env.example",
        "admin/.env",
        "admin/.env.ovh",
        "admin/runtime/probe.json",
        "admin/state.sqlite3",
        "apps/web/public/brand/logo.png",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/icon.png",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/leak.db",
        "apps/ios/screenshot.png",
        "apps/ios/DerivedData/cache.txt",
        "apps/ios/TradingMax.xcodeproj/xcuserdata/user.plist",
        "apps/ios/release.p12",
        "apps/ios/profile.mobileprovision",
        "apps/ios/apple.cer",
    ]
    for rel_path in files:
        _write_file(tmp_path, rel_path, "ok\n")

    monkeypatch.setattr(check_repository_hygiene, "ROOT", tmp_path)
    monkeypatch.setattr(check_repository_hygiene, "tracked_files", lambda: files)

    assert check_repository_hygiene.violations() == [
        "admin/.env",
        "admin/.env.ovh",
        "admin/runtime/probe.json",
        "admin/state.sqlite3: blocked binary/data artifact",
        "apps/ios/DerivedData/cache.txt",
        "apps/ios/TradingMax.xcodeproj/xcuserdata/user.plist",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/leak.db: blocked binary/data artifact",
        "apps/ios/apple.cer: blocked signing artifact",
        "apps/ios/profile.mobileprovision: blocked signing artifact",
        "apps/ios/release.p12: blocked signing artifact",
        "apps/ios/screenshot.png: blocked binary/data artifact",
        "hub/api/.env.local",
        "hub/backend/data/private.json",
        "hub/backend/src/trading_max/reference/data/leak.sqlite",
    ]


def test_repository_hygiene_unconditionally_rejects_signing_material_in_asset_dirs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    files = [
        "docs/assets/overview.png",
        "docs/assets/signing.p12",
        "apps/web/public/brand/logo.png",
        "apps/web/public/brand/profile.mobileprovision",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/icon.png",
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/cert.cer",
    ]
    for rel_path in files:
        _write_file(tmp_path, rel_path, "ok\n")

    monkeypatch.setattr(check_repository_hygiene, "ROOT", tmp_path)
    monkeypatch.setattr(check_repository_hygiene, "tracked_files", lambda: files)

    assert check_repository_hygiene.violations() == [
        "apps/ios/TradingMax/Assets.xcassets/AppIcon.appiconset/cert.cer: blocked signing artifact",
        "apps/web/public/brand/profile.mobileprovision: blocked signing artifact",
        "docs/assets/signing.p12: blocked signing artifact",
    ]


def test_local_installation_first_sync_guide_matches_empty_workspace_actions() -> None:
    guide = (ROOT / "docs" / "installation" / "local-installation.md").read_text(encoding="utf-8")
    section = guide.split("## First sync and local verification", maxsplit=1)[1].split(
        "## ", maxsplit=1
    )[0]
    onboarding_panel = (
        ROOT / "apps" / "web" / "workspace" / "local-onboarding-panel.tsx"
    ).read_text(encoding="utf-8")
    updates_view = (ROOT / "apps" / "web" / "workspace" / "settings-updates.tsx").read_text(
        encoding="utf-8"
    )

    assert "Start first sync" in onboarding_panel
    assert "Continue account setup" in updates_view
    assert "Settings → Accounts & data → Start first sync" in section
    assert "Continue account setup" in section
    assert "Data status** (**Start update**)" not in section
