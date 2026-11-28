"""Every shipped example config must load through the production loader.

Regression guard for C-04: an unquoted ``16:9`` is read by PyYAML as the
integer 969, which makes the project example fail config validation.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from clio.config.loader import load_config, load_global_config, load_project_config

REPO_ROOT = Path(__file__).resolve().parents[2]
GLOBAL_EXAMPLE = REPO_ROOT / "config.example.yaml"


def _example_configs() -> list[Path]:
    """All example YAMLs in docs/ plus the global example at the repo root."""
    docs_examples = sorted(path for path in (REPO_ROOT / "docs").rglob("*.yaml") if "example" in path.stem.lower())
    return [*docs_examples, GLOBAL_EXAMPLE]


@pytest.mark.parametrize("source", _example_configs(), ids=lambda path: str(path.relative_to(REPO_ROOT)))
def test_example_configs_load_and_validate(tmp_path: Path, source: Path) -> None:
    assert source.is_file(), f"missing example config: {source}"

    config_file = tmp_path / "config.yaml"
    shutil.copyfile(GLOBAL_EXAMPLE, config_file)

    if source == GLOBAL_EXAMPLE:
        # The global example owns credential metadata, so it can only be
        # loaded as config.yaml (project.yaml must not define credentials).
        global_cfg = load_global_config(config_file)
        assert global_cfg.ui.language == "zh-CN"
        assert load_config(config_file).global_cfg is not None
        return

    project_file = tmp_path / "project.yaml"
    shutil.copyfile(source, project_file)

    raw = yaml.safe_load(project_file.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)

    project_cfg = load_project_config(tmp_path, config_path=config_file)
    assert project_cfg is not None

    # load_config runs the cross-layer validation as well as the dataclass
    # validators, so an invalid example cannot slip through as "loadable".
    cfg = load_config(config_file, project_dir=tmp_path)
    assert cfg.project_cfg is not None


def test_docs_example_configs_are_covered() -> None:
    paths = _example_configs()
    assert GLOBAL_EXAMPLE in paths
    assert any(path.parent == REPO_ROOT / "docs" for path in paths)


def test_project_example_canvas_ratio_is_a_string(tmp_path: Path) -> None:
    source = REPO_ROOT / "docs" / "project.example.yaml"
    shutil.copyfile(GLOBAL_EXAMPLE, tmp_path / "config.yaml")
    shutil.copyfile(source, tmp_path / "project.yaml")

    cfg = load_config(tmp_path / "config.yaml", project_dir=tmp_path)
    assert cfg.project_cfg is not None
    assert cfg.project_cfg.export.canvas_ratio == "16:9"
