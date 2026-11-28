"""Dependency metadata guards: CLI installs must not pull the GUI stack."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _project_metadata() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def _production_sources() -> list[Path]:
    return [path for path in (REPO_ROOT / "clio").rglob("*.py") if "tests" not in path.parts]


def test_pywebview_is_only_in_the_desktop_extra() -> None:
    project = _project_metadata()
    assert not any(dep.startswith("pywebview") for dep in project["dependencies"])
    assert any(dep.startswith("pywebview") for dep in project["optional-dependencies"]["desktop"])


def test_no_production_module_imports_requests() -> None:
    for path in _production_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "requests" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert (node.module or "").split(".")[0] != "requests", path


def test_webview_imports_are_confined_to_the_desktop_package() -> None:
    for path in _production_sources():
        if path.parts[-2:] == ("desktop", "app.py") or path.parts[-2:] == ("desktop", "api.py"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "webview" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert (node.module or "").split(".")[0] != "webview", path
