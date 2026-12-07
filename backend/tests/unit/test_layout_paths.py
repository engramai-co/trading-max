"""Regression tests for layout-independent repository and migration path resolution."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from trading_max.infrastructure import (
    SqliteDatabase,
    default_migrations_dir,
    is_repository_root,
    repository_root,
)
from trading_max.onboarding import repository_root as onboarding_repository_root

FORBIDDEN_LAYOUT_SEGMENTS = frozenset({"backend", "services"})


def _path_segments(value: str) -> set[str]:
    normalized = value.replace("\\", "/")
    return {segment for segment in normalized.split("/") if segment}


def _contains_forbidden_segment(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return bool(_path_segments(node.value) & FORBIDDEN_LAYOUT_SEGMENTS)
    return False


def _is_parents_subscript(node: ast.AST) -> bool:
    if not isinstance(node, ast.Subscript):
        return False
    return isinstance(node.value, ast.Attribute) and node.value.attr == "parents"


def _flatten_div_chain(node: ast.BinOp) -> list[ast.AST]:
    parts: list[ast.AST] = []

    def visit(expr: ast.AST) -> None:
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            visit(expr.left)
            visit(expr.right)
        else:
            parts.append(expr)

    visit(node)
    return parts


def _collect_parents_bindings(tree: ast.AST) -> set[str]:
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            _is_parents_subscript(sub) for sub in ast.walk(node.value)
        ):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    bound.add(target.id)
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.target, ast.Name)
            and any(_is_parents_subscript(sub) for sub in ast.walk(node.value))
        ):
            bound.add(node.target.id)
    return bound


def _expr_uses_parents(node: ast.AST, parents_bindings: set[str]) -> bool:
    for sub in ast.walk(node):
        if _is_parents_subscript(sub):
            return True
        if isinstance(sub, ast.Name) and sub.id in parents_bindings:
            return True
    return False


def find_forbidden_layout_paths(source: str, filename: str) -> list[str]:
    tree = ast.parse(source, filename=filename)
    parents_bindings = _collect_parents_bindings(tree)
    violations: list[str] = []
    seen_div_nodes: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if id(node) in seen_div_nodes:
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Div):
                    seen_div_nodes.add(id(sub))
            parts = _flatten_div_chain(node)
            has_forbidden_literal = any(_contains_forbidden_segment(part) for part in parts[1:])
            if has_forbidden_literal:
                detail = (
                    "parents[N] + layout literal"
                    if _expr_uses_parents(node, parents_bindings)
                    else "hardcoded layout literal in path join"
                )
                violations.append(f"{filename}:{node.lineno}: {detail}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "joinpath"
            and any(_contains_forbidden_segment(arg) for arg in node.args)
        ):
            detail = (
                "parents[N].joinpath + layout literal"
                if _expr_uses_parents(node.func.value, parents_bindings)
                else "hardcoded layout literal in joinpath"
            )
            violations.append(f"{filename}:{node.lineno}: {detail}")
    return violations


def _product_python_roots(repo: Path) -> list[Path]:
    candidates = (
        repo / "backend" / "src",
        repo / "hub" / "backend" / "src",
        repo / "services" / "api" / "trading_max_api",
        repo / "hub" / "api" / "trading_max_api",
    )
    return [candidate for candidate in candidates if candidate.is_dir()]


def _write_repo_markers(root: Path, *, workspace: bool = True, version: bool = True) -> None:
    root.mkdir(parents=True, exist_ok=True)
    if version:
        (root / "VERSION").write_text("1.97.20\n", encoding="utf-8")
    if workspace:
        (root / "pyproject.toml").write_text(
            '[project]\nname = "trading-max"\n\n[tool.uv.workspace]\nmembers = ["hub/backend", "hub/api"]\n',
            encoding="utf-8",
        )


def test_default_migrations_dir_finds_initial_migration() -> None:
    migrations_dir = default_migrations_dir()
    assert migrations_dir.is_dir()
    assert (migrations_dir / "0001_initial.sql").is_file()


def test_default_migrations_dir_supports_legacy_hub_and_wheel_layouts(tmp_path: Path) -> None:
    legacy_sqlite = (
        tmp_path / "legacy" / "backend" / "src" / "trading_max" / "infrastructure" / "sqlite.py"
    )
    legacy_sqlite.parent.mkdir(parents=True)
    legacy_sqlite.write_text("", encoding="utf-8")
    legacy_migrations = tmp_path / "legacy" / "backend" / "migrations"
    legacy_migrations.mkdir(parents=True)
    (legacy_migrations / "0001_initial.sql").write_text("SELECT 1;", encoding="utf-8")
    assert default_migrations_dir(legacy_sqlite) == legacy_migrations.resolve()

    hub_sqlite = (
        tmp_path
        / "hub-repo"
        / "hub"
        / "backend"
        / "src"
        / "trading_max"
        / "infrastructure"
        / "sqlite.py"
    )
    hub_sqlite.parent.mkdir(parents=True)
    hub_sqlite.write_text("", encoding="utf-8")
    hub_migrations = tmp_path / "hub-repo" / "hub" / "backend" / "migrations"
    hub_migrations.mkdir(parents=True)
    (hub_migrations / "0001_initial.sql").write_text("SELECT 1;", encoding="utf-8")
    assert default_migrations_dir(hub_sqlite) == hub_migrations.resolve()

    wheel_sqlite = (
        tmp_path
        / "venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "trading_max"
        / "infrastructure"
        / "sqlite.py"
    )
    wheel_sqlite.parent.mkdir(parents=True)
    wheel_sqlite.write_text("", encoding="utf-8")
    wheel_migrations = wheel_sqlite.parents[1] / "migrations"
    wheel_migrations.mkdir(parents=True)
    (wheel_migrations / "0001_initial.sql").write_text("SELECT 1;", encoding="utf-8")
    assert default_migrations_dir(wheel_sqlite) == wheel_migrations.resolve()

    broken_wheel = (
        tmp_path
        / "broken-venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "trading_max"
        / "infrastructure"
        / "sqlite.py"
    )
    broken_wheel.parent.mkdir(parents=True)
    broken_wheel.write_text("", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="migrations"):
        default_migrations_dir(broken_wheel)

    empty_dir = tmp_path / "empty-migrations"
    empty_dir.mkdir()
    with pytest.raises(FileNotFoundError, match="migrations"):
        SqliteDatabase(tmp_path / "state.db", migrations_dir=empty_dir)


def test_repository_root_in_current_checkout() -> None:
    root = repository_root()
    assert root is not None
    assert is_repository_root(root)
    assert (root / "VERSION").is_file()
    assert (root / "pyproject.toml").is_file()
    assert onboarding_repository_root() == root


def test_repository_root_works_for_legacy_hub_and_checkout_venv_layouts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _write_repo_markers(repo)

    subpackage = repo / "hub" / "backend"
    subpackage.mkdir(parents=True)
    (subpackage / "pyproject.toml").write_text(
        '[project]\nname = "trading-max-backend"\n',
        encoding="utf-8",
    )
    assert not is_repository_root(subpackage)

    anchors = (
        repo / "backend" / "src" / "trading_max" / "onboarding.py",
        repo / "hub" / "backend" / "src" / "trading_max" / "onboarding.py",
        repo / "services" / "api" / "trading_max_api" / "config.py",
        repo / "hub" / "api" / "trading_max_api" / "config.py",
        repo
        / ".venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "trading_max"
        / "infrastructure"
        / "paths.py",
    )
    for anchor in anchors:
        anchor.parent.mkdir(parents=True, exist_ok=True)
        anchor.write_text("", encoding="utf-8")
        assert repository_root(anchor) == repo.resolve()


def test_repository_root_returns_none_outside_checkout_wheel_install(tmp_path: Path) -> None:
    wheel_file = (
        tmp_path
        / "isolated-venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "trading_max"
        / "infrastructure"
        / "paths.py"
    )
    wheel_file.parent.mkdir(parents=True)
    wheel_file.write_text("", encoding="utf-8")
    assert repository_root(wheel_file) is None

    version_only = tmp_path / "version-only"
    _write_repo_markers(version_only, workspace=False, version=True)
    assert not is_repository_root(version_only)
    assert repository_root(version_only / "nested" / "file.py") is None

    non_workspace = tmp_path / "non-workspace"
    _write_repo_markers(non_workspace, workspace=False, version=True)
    (non_workspace / "pyproject.toml").write_text(
        '[project]\nname = "trading-max-admin"\n',
        encoding="utf-8",
    )
    assert not is_repository_root(non_workspace)
    assert repository_root(non_workspace / "src" / "app.py") is None

    broken_toml = tmp_path / "broken-toml"
    _write_repo_markers(broken_toml, workspace=False, version=True)
    (broken_toml / "pyproject.toml").write_text("[tool.uv.workspace\n", encoding="utf-8")
    assert not is_repository_root(broken_toml)


def test_forbidden_layout_path_detector_catches_regressions() -> None:
    samples = (
        'from pathlib import Path\nMIGRATIONS = Path(__file__).resolve().parents[3] / "backend" / "migrations"\n',
        'from pathlib import Path\nROOT = Path(__file__).parents[3]\nAPI = ROOT / "services" / "api"\n',
        'from pathlib import Path\nP = Path(__file__).resolve().parents[2].joinpath("backend", "migrations")\n',
        'def f(release):\n    return release / "backend/src/trading_max/synthesis/_pi/node_modules"\n',
    )
    for sample in samples:
        assert find_forbidden_layout_paths(sample, "synthetic.py")


def test_product_code_has_no_parents_or_hardcoded_backend_services_paths() -> None:
    repo = repository_root()
    assert repo is not None
    roots = _product_python_roots(repo)
    assert len(roots) >= 2

    files: list[Path] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            files.append(path)
    assert len(files) >= 100

    violations: list[str] = []
    for path in files:
        relative = path.relative_to(repo).as_posix()
        violations.extend(find_forbidden_layout_paths(path.read_text(encoding="utf-8"), relative))
    assert violations == []
