from __future__ import annotations

import ast
from pathlib import Path

import pytest

import trading_max_admin

ADMIN_SRC = Path(__file__).resolve().parents[1] / "src"
FORBIDDEN_MODULES = frozenset({"trading_max", "trading_max_api"})


def _contains_forbidden_module(dotted: str) -> bool:
    return any(part in FORBIDDEN_MODULES for part in dotted.split("."))


def find_forbidden_imports(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _contains_forbidden_module(alias.name):
                    violations.append(f"{label}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _contains_forbidden_module(module):
                violations.append(f"{label}:{node.lineno}: from {module} import ...")
            else:
                for alias in node.names:
                    if _contains_forbidden_module(alias.name):
                        violations.append(
                            f"{label}:{node.lineno}: from {module} import {alias.name}"
                        )
    return violations


def test_admin_package_exposes_version() -> None:
    assert isinstance(trading_max_admin.__version__, str)
    assert trading_max_admin.__version__


def test_admin_source_never_imports_hub_packages() -> None:
    source_files = sorted(ADMIN_SRC.rglob("*.py"))
    assert source_files
    violations: list[str] = []
    for path in source_files:
        violations.extend(
            find_forbidden_imports(
                path.read_text(encoding="utf-8"),
                path.relative_to(ADMIN_SRC.parent).as_posix(),
            )
        )
    assert violations == []


@pytest.mark.parametrize(
    ("source", "should_fail"),
    [
        ("import trading_max\n", True),
        ("import trading_max.domain.models\n", True),
        ("import trading_max as tm\n", True),
        ("from trading_max import cli\n", True),
        ("import trading_max_api\n", True),
        ("from trading_max_api.app import create_app\n", True),
        ("import services.api.trading_max_api\n", True),
        ("from services.api import trading_max_api\n", True),
        ("import trading_max_admin\n", False),
        ("from trading_max_admin import __version__\n", False),
    ],
)
def test_ast_scanner_enforces_hub_import_boundary(source: str, should_fail: bool) -> None:
    violations = find_forbidden_imports(source, "synthetic.py")
    assert bool(violations) is should_fail
