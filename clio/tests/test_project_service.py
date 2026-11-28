"""Tests for clio/ui/services/project_service.py."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from clio.ui.services.project_service import (
    ProjectResolutionError,
    _add_to_registry,
    _detect_steps,
    _list_projects,
    _project_output_dir,
    _project_yaml_has_input_dir,
    _read_project_name,
    _read_registry,
    _registry_entry_path,
    _registry_path,
    _registry_project_paths,
    _remove_from_registry,
    _resolve_project_output_path,
    _save_last_project,
    collect_allowed_project_paths,
    resolve_last_project_config,
    resolve_project_input,
)


class TestResolveProjectOutputPath:
    def test_none_returns_none(self, tmp_path):
        assert _resolve_project_output_path(tmp_path, None) is None

    def test_blank_returns_none(self, tmp_path):
        assert _resolve_project_output_path(tmp_path, "  ") is None

    def test_relative_resolved_against_project(self, tmp_path):
        result = _resolve_project_output_path(tmp_path, "out")
        assert result == (tmp_path / "out").resolve()

    def test_absolute_used_as_is(self, tmp_path):
        result = _resolve_project_output_path(tmp_path, tmp_path / "abs")
        assert result == (tmp_path / "abs").resolve()


class TestProjectYamlHasInputDir:
    def test_no_yaml_returns_false(self, tmp_path):
        assert _project_yaml_has_input_dir(tmp_path) is False

    def test_yaml_without_input_dir(self, tmp_path):
        import yaml as yaml_mod

        (tmp_path / "project.yaml").write_text(yaml_mod.safe_dump({"paths": {"output_dir": "out"}}), encoding="utf-8")
        assert _project_yaml_has_input_dir(tmp_path) is False

    def test_yaml_with_input_dir(self, tmp_path):
        import yaml as yaml_mod

        (tmp_path / "project.yaml").write_text(yaml_mod.safe_dump({"paths": {"input_dir": "old"}}), encoding="utf-8")
        assert _project_yaml_has_input_dir(tmp_path) is True

    def test_corrupt_yaml_returns_false(self, tmp_path):
        (tmp_path / "project.yaml").write_text("{{{{", encoding="utf-8")
        assert _project_yaml_has_input_dir(tmp_path) is False


class TestReadProjectName:
    def test_no_project_json(self, tmp_path):
        assert _read_project_name(tmp_path) is None

    def test_reads_name(self, tmp_path):
        (tmp_path / "project.json").write_text(json.dumps({"name": "my-trip"}), encoding="utf-8")
        assert _read_project_name(tmp_path) == "my-trip"

    def test_corrupt_json_returns_none(self, tmp_path):
        (tmp_path / "project.json").write_text("bad", encoding="utf-8")
        assert _read_project_name(tmp_path) is None

    def test_non_object_json_returns_none(self, tmp_path):
        (tmp_path / "project.json").write_text("[]", encoding="utf-8")
        assert _read_project_name(tmp_path) is None


class TestRegistryEntryHelpers:
    def test_dict_entry_with_project_dir(self):
        assert _registry_entry_path({"project_dir": "/a"}) == "/a"

    def test_dict_entry_with_legacy_input_dir(self):
        assert _registry_entry_path({"input_dir": "/b"}) == "/b"

    def test_string_entry(self):
        assert _registry_entry_path("/c") == "/c"

    def test_empty_entry_returns_none(self):
        assert _registry_entry_path("") is None

    def test_registry_project_paths_skips_invalid(self):
        reg = {"projects": [{"project_dir": "/a"}, "", None, {"project_dir": "/b"}]}
        assert _registry_project_paths(reg) == ["/a", "/b"]


class TestReadRegistry:
    def test_missing_returns_empty(self, tmp_path):
        reg = _read_registry(tmp_path / "projects.json")
        assert reg == {"projects": []}

    def test_valid_registry_loaded(self, tmp_path):
        f = tmp_path / "projects.json"
        f.write_text(json.dumps({"projects": ["/a"]}), encoding="utf-8")
        assert _read_registry(f) == {"projects": ["/a"]}

    def test_corrupt_quarantined(self, tmp_path):
        f = tmp_path / "projects.json"
        f.write_text("broken", encoding="utf-8")
        with pytest.raises(ValueError, match="已损坏"):
            _read_registry(f)
        quarantines = list(tmp_path.glob("projects-corrupt-*"))
        assert len(quarantines) == 1

    def test_corrupt_quarantine_is_content_addressed(self, tmp_path):
        f = tmp_path / "projects.json"
        first = b"{broken first"
        second = b"{broken second"
        f.write_bytes(first)
        for _ in range(5):
            with pytest.raises(ValueError):
                _read_registry(f)
        first_name = f"projects-corrupt-{hashlib.sha256(first).hexdigest()}"
        assert sorted(p.name for p in tmp_path.glob("projects-corrupt-*")) == [first_name]
        assert (tmp_path / first_name).read_bytes() == first

        f.write_bytes(second)
        for _ in range(5):
            with pytest.raises(ValueError):
                _read_registry(f)
        second_name = f"projects-corrupt-{hashlib.sha256(second).hexdigest()}"
        assert sorted(p.name for p in tmp_path.glob("projects-corrupt-*")) == sorted([first_name, second_name])

    def test_non_dict_rejected(self, tmp_path):
        f = tmp_path / "projects.json"
        f.write_text("[1,2]", encoding="utf-8")
        with pytest.raises(ValueError, match="结构无效"):
            _read_registry(f)


class TestRemoveFromRegistry:
    def test_missing_registry_returns_false(self, tmp_path):
        assert _remove_from_registry("/a", tmp_path / "config.yaml") is False

    def test_removes_matching_entry(self, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        config = tmp_path / "config.yaml"
        config.touch()
        reg_file = tmp_path / "projects.json"
        reg_file.write_text(json.dumps({"projects": [str(project.resolve()), "/other"]}), encoding="utf-8")

        result = _remove_from_registry(str(project), config)

        assert result is True
        data = json.loads(reg_file.read_text(encoding="utf-8"))
        assert data["projects"] == ["/other"]

    def test_preserves_last_project_when_still_present(self, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        other = tmp_path / "other"
        other.mkdir()
        config = tmp_path / "config.yaml"
        config.touch()
        reg_file = tmp_path / "projects.json"
        reg_file.write_text(
            json.dumps(
                {
                    "projects": [str(project.resolve()), str(other.resolve())],
                    "last_project": {"name": "other"},
                }
            ),
            encoding="utf-8",
        )

        _remove_from_registry(str(project), config)

        data = json.loads(reg_file.read_text(encoding="utf-8"))
        assert data["last_project"] == {"name": "other"}

    def test_drops_last_project_when_removed(self, tmp_path):
        project = tmp_path / "proj"
        project.mkdir()
        config = tmp_path / "config.yaml"
        config.touch()
        reg_file = tmp_path / "projects.json"
        reg_file.write_text(
            json.dumps(
                {
                    "projects": [str(project.resolve())],
                    "last_project": {"name": "proj"},
                }
            ),
            encoding="utf-8",
        )

        _remove_from_registry(str(project), config)

        data = json.loads(reg_file.read_text(encoding="utf-8"))
        assert "last_project" not in data

    def test_corrupt_registry_returns_false(self, tmp_path):
        config = tmp_path / "config.yaml"
        config.touch()
        reg_file = tmp_path / "projects.json"
        reg_file.write_text("broken", encoding="utf-8")
        assert _remove_from_registry("/a", config) is False


class TestProjectOutputDir:
    def test_default_output(self, tmp_path: Path):
        result = _project_output_dir(tmp_path)
        expected = (tmp_path / "output").resolve()
        assert result == expected

    def test_from_project_json_absolute(self, tmp_path: Path):
        proj_file = tmp_path / "project.json"
        abs_dir = Path("/").resolve() / "custom_out"
        proj_file.write_text(json.dumps({"output_dir": str(abs_dir)}), encoding="utf-8")
        result = _project_output_dir(tmp_path)
        assert result == abs_dir

    def test_from_project_json_relative(self, tmp_path: Path):
        proj_file = tmp_path / "project.json"
        proj_file.write_text(json.dumps({"output_dir": "custom_out"}), encoding="utf-8")
        result = _project_output_dir(tmp_path)
        assert result == (tmp_path / "custom_out").resolve()

    def test_corrupted_json_falls_back(self, tmp_path: Path):
        proj_file = tmp_path / "project.json"
        proj_file.write_text("{invalid", encoding="utf-8")
        result = _project_output_dir(tmp_path)
        assert result == (tmp_path / "output").resolve()

    def test_non_object_json_falls_back(self, tmp_path: Path):
        (tmp_path / "project.json").write_text("[]", encoding="utf-8")
        result = _project_output_dir(tmp_path)
        assert result == (tmp_path / "output").resolve()


class TestRegistryPath:
    def test_with_config(self, tmp_path: Path):
        cfg = tmp_path / "sub" / "config.yaml"
        result = _registry_path(cfg)
        assert result == tmp_path / "sub" / "projects.json"

    def test_without_config(self):
        result = _registry_path(None)
        assert result == Path("projects.json")


class TestAddToRegistry:
    def test_creates_new_registry(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_bytes(b"")
        _add_to_registry(str(tmp_path / "projects" / "Paris"), cfg)
        reg = tmp_path / "projects.json"
        assert reg.is_file()
        data = json.loads(reg.read_text(encoding="utf-8"))
        assert "Paris" in data["projects"][0]
        assert data.get("last_project") is None  # not set on first add

    def test_appends_to_existing(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        _add_to_registry(str(tmp_path / "proj1"), cfg)
        _add_to_registry(str(tmp_path / "proj2"), cfg)
        reg = tmp_path / "projects.json"
        data = json.loads(reg.read_text(encoding="utf-8"))
        assert len(data["projects"]) == 2

    def test_does_not_duplicate(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        _add_to_registry(str(tmp_path / "proj"), cfg)
        _add_to_registry(str(tmp_path / "proj"), cfg)
        reg = tmp_path / "projects.json"
        data = json.loads(reg.read_text(encoding="utf-8"))
        assert len(data["projects"]) == 1

    def test_preserves_last_project(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        reg = tmp_path / "projects.json"
        reg.write_text(json.dumps({"projects": [], "last_project": "paris"}), encoding="utf-8")
        _add_to_registry(str(tmp_path / "tokyo"), cfg)
        data = json.loads(reg.read_text(encoding="utf-8"))
        assert data["last_project"] == "paris"

    def test_corrupt_registry_refuses_overwrite(self, tmp_path: Path):
        """GAP-P2-02: corrupt projects.json must not be treated as empty and saved."""
        import pytest

        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        reg = tmp_path / "projects.json"
        good_bak = tmp_path / "projects.json.bak"
        reg.write_text("{not-json", encoding="utf-8")
        good_bak.write_text(json.dumps({"projects": [str(tmp_path / "keep")]}), encoding="utf-8")
        with pytest.raises(ValueError, match="损坏"):
            _add_to_registry(str(tmp_path / "new"), cfg)
        assert reg.read_text(encoding="utf-8") == "{not-json"
        assert "keep" in good_bak.read_text(encoding="utf-8")
        assert any(p.name.startswith("projects-corrupt-") for p in tmp_path.iterdir())


class TestSaveLastProject:
    def test_saves_last_project(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        _save_last_project("paris", cfg)
        reg = tmp_path / "projects.json"
        data = json.loads(reg.read_text(encoding="utf-8"))
        assert data["last_project"] == "paris"
        assert data["projects"] == []


class TestDetectSteps:
    def test_all_false_when_no_output(self, tmp_path: Path):
        steps = _detect_steps(tmp_path / "nonexistent")
        for k in ("compress", "analyze", "scripts", "plan", "label", "cut"):
            assert steps[k] is False

    def test_all_false_empty_output(self, tmp_path: Path):
        out = tmp_path / "output"
        out.mkdir()
        steps = _detect_steps(out)
        for k in ("compress", "analyze", "scripts", "plan", "label", "cut"):
            assert steps[k] is False

    def test_compress_detected(self, tmp_path: Path):
        out = tmp_path / "output"
        comp = out / "compressed"
        comp.mkdir(parents=True)
        (comp / "001_test.mp4").write_bytes(b"")
        steps = _detect_steps(out)
        assert steps["compress"] is True
        assert steps["analyze"] is False

    def test_analyze_detected(self, tmp_path: Path):
        out = tmp_path / "output"
        texts = out / "texts"
        texts.mkdir(parents=True)
        (texts / "001_test.json").write_bytes(b"{}")
        steps = _detect_steps(out)
        assert steps["analyze"] is True

    def test_scripts_detected(self, tmp_path: Path):
        out = tmp_path / "output"
        scripts = out / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "001_test.json").write_bytes(b"{}")
        steps = _detect_steps(out)
        assert steps["scripts"] is True

    def test_plans_detected(self, tmp_path: Path):
        out = tmp_path / "output"
        plans = out / "plans"
        plans.mkdir(parents=True)
        (plans / "day1_plan.json").write_bytes(b"{}")
        steps = _detect_steps(out)
        assert steps["plan"] is True

    def test_custom_subdirs_from_project_yaml(self, tmp_path: Path):
        proj = tmp_path / "proj"
        out = proj / "output"
        plans = out / "storyboard"
        plans.mkdir(parents=True)
        (plans / "day1_plan.json").write_bytes(b"{}")
        (proj / "project.yaml").write_text(
            "plan:\n  plans_subdir: storyboard\n",
            encoding="utf-8",
        )
        steps = _detect_steps(out, project_dir=proj)
        assert steps["plan"] is True
        assert _detect_steps(out)["plan"] is False

    def test_nested_custom_subdirs_from_project_yaml(self, tmp_path: Path):
        proj = tmp_path / "proj"
        out = proj / "output"
        plans = out / "nested" / "deep"
        plans.mkdir(parents=True)
        (plans / "day1_plan.json").write_bytes(b"{}")
        (proj / "project.yaml").write_text(
            "plan:\n  plans_subdir: nested/deep\n",
            encoding="utf-8",
        )
        steps = _detect_steps(out, project_dir=proj)
        assert steps["plan"] is True

    def test_escaping_custom_subdir_falls_back_to_default(self, tmp_path: Path):
        proj = tmp_path / "proj"
        out = proj / "output"
        plans = out / "plans"
        plans.mkdir(parents=True)
        (plans / "day1_plan.json").write_bytes(b"{}")
        (proj / "project.yaml").write_text(
            "plan:\n  plans_subdir: ../outside\n",
            encoding="utf-8",
        )
        steps = _detect_steps(out, project_dir=proj)
        assert steps["plan"] is True

    def test_label_detected(self, tmp_path: Path):
        out = tmp_path / "output"
        labeled = out / "labeled"
        labeled.mkdir(parents=True)
        (labeled / "labels.json").write_bytes(b"{}")
        steps = _detect_steps(out)
        assert steps["label"] is True

    def test_cut_detected(self, tmp_path: Path):
        out = tmp_path / "output"
        cuts = out / "cuts"
        cuts.mkdir(parents=True)
        (cuts / "day1" / "clip.mp4").mkdir(parents=True)
        steps = _detect_steps(out)
        assert steps["cut"] is True


class TestListProjects:
    def test_no_registry_no_siblings_fallback(self, tmp_path: Path):
        """With no registry and no sibling projects, fallback to input_dir."""
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        input_dir = tmp_path / "input"
        input_dir.mkdir()
        projects = _list_projects(cfg, input_dir)
        assert len(projects) == 0

    def test_unregistered_current_project_uses_its_own_directory(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        input_dir = tmp_path / "current"
        input_dir.mkdir()
        (input_dir / "project.json").write_text(json.dumps({"name": "Current"}), encoding="utf-8")
        (input_dir / "project.yaml").write_text(
            "paths:\n  output_dir: output\nanalyze:\n  compressed_subdir: clips\n",
            encoding="utf-8",
        )
        clips = input_dir / "output" / "clips"
        clips.mkdir(parents=True)
        (clips / "001.mp4").write_bytes(b"")

        projects = _list_projects(cfg, input_dir, "Current")

        assert len(projects) == 1
        assert projects[0]["name"] == "Current"
        assert projects[0]["steps"]["compress"] is True

    def test_from_registry(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        reg = tmp_path / "projects.json"
        proj_dir = tmp_path / "paris"
        proj_dir.mkdir()
        (proj_dir / "project.json").write_text(json.dumps({"name": "Paris Trip"}), encoding="utf-8")
        reg.write_text(json.dumps({"projects": [str(proj_dir.resolve())]}), encoding="utf-8")
        projects = _list_projects(cfg, tmp_path / "other")
        names = [p["name"] for p in projects]
        assert "Paris Trip" in names

    def test_registered_project_with_non_object_json_uses_directory_name(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        reg = tmp_path / "projects.json"
        proj_dir = tmp_path / "paris"
        proj_dir.mkdir()
        (proj_dir / "project.json").write_text("[]", encoding="utf-8")
        reg.write_text(json.dumps({"projects": [str(proj_dir.resolve())]}), encoding="utf-8")

        projects = _list_projects(cfg, tmp_path / "other")

        assert [p["name"] for p in projects] == ["paris"]

    def test_non_object_registry_is_quarantined_and_ignored(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        (tmp_path / "projects.json").write_text("[]", encoding="utf-8")

        projects = _list_projects(cfg, tmp_path / "current")

        assert projects == []
        assert any(p.name.startswith("projects-corrupt-") for p in tmp_path.iterdir())

    def test_does_not_auto_discover_sibling(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        projects_root = tmp_path / "projects"
        projects_root.mkdir()
        tokyo = projects_root / "tokyo"
        tokyo.mkdir()
        (tokyo / "project.json").write_text(json.dumps({"name": "Tokyo"}), encoding="utf-8")
        input_dir = projects_root / "current"
        input_dir.mkdir()
        (input_dir / "project.json").write_text(json.dumps({"name": "Current"}), encoding="utf-8")
        reg = tmp_path / "projects.json"
        reg.write_text(json.dumps({"projects": [str(input_dir.resolve())]}), encoding="utf-8")
        projects = _list_projects(cfg, input_dir)
        names = [p["name"] for p in projects]
        assert "Tokyo" not in names
        assert "Current" in names


class TestResolveLastProjectConfig:
    """P2-P47: last-project resume must not silently swallow / corrupt.

    Registry/project.json parse failures and bad legacy-shaped data fall back
    to the default config (logged), while genuine bugs propagate.
    """

    def _cfg_with_registry(self, tmp_path: Path, payload: object) -> Path:
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        reg = tmp_path / "projects.json"
        reg.write_text(json.dumps(payload), encoding="utf-8")
        return cfg

    def test_no_config_returns_passthrough(self):
        base = MagicMock()
        assert resolve_last_project_config(base, None) is base

    def test_no_registry_returns_passthrough(self, tmp_path: Path):
        base = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        assert resolve_last_project_config(base, cfg) is base

    def test_no_last_project_returns_passthrough(self, tmp_path: Path):
        base = MagicMock()
        cfg = self._cfg_with_registry(tmp_path, {"projects": []})
        assert resolve_last_project_config(base, cfg) is base

    @patch("clio.ui.services.project_service.load_config")
    def test_new_dict_format_resolves_direct(self, mock_load, tmp_path: Path):
        proj = tmp_path / "proj"
        proj.mkdir()
        fake = MagicMock()
        mock_load.return_value = fake
        cfg = self._cfg_with_registry(
            tmp_path,
            {"projects": [], "last_project": {"project_dir": str(proj), "name": "x"}},
        )
        result = resolve_last_project_config(MagicMock(), cfg)
        assert result is fake
        mock_load.assert_called_once_with(cfg, project_dir=proj)

    @patch("clio.ui.services.project_service.load_config")
    def test_legacy_string_matches_project_name(self, mock_load, tmp_path: Path):
        proj = tmp_path / "Paris"
        proj.mkdir()
        (proj / "project.json").write_text(json.dumps({"name": "Paris Trip"}), encoding="utf-8")
        fake = MagicMock()
        mock_load.return_value = fake
        cfg = self._cfg_with_registry(
            tmp_path,
            {"projects": [str(proj)], "last_project": "Paris Trip"},
        )
        result = resolve_last_project_config(MagicMock(), cfg)
        assert result is fake
        mock_load.assert_called_once_with(cfg, project_dir=proj)

    def test_corrupt_registry_falls_back_with_warning(self, tmp_path: Path, caplog):
        base = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        (tmp_path / "projects.json").write_text("{not-json", encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="clio.ui.services.project_service"):
            result = resolve_last_project_config(base, cfg)
        assert result is base
        assert any("resolve_last_project_config" in r.message for r in caplog.records)

    def test_legacy_dict_form_broken_project_json_falls_back(self, tmp_path: Path, caplog):
        """A project.json containing a JSON list (not a dict) must fall back to
        the default config instead of corrupting or crashing."""
        base = MagicMock()
        proj = tmp_path / "Paris"
        proj.mkdir()
        (proj / "project.json").write_text("[]", encoding="utf-8")
        cfg = self._cfg_with_registry(tmp_path, {"projects": [str(proj)], "last_project": "Paris Trip"})
        with caplog.at_level(logging.WARNING, logger="clio.ui.services.project_service"):
            result = resolve_last_project_config(base, cfg)
        assert result is base
        assert any("resolve_last_project_config" in r.message for r in caplog.records)


class TestResolveProjectInput:
    def test_rejects_unregistered_input_dir_query(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        default_input = tmp_path / "default"
        default_input.mkdir()
        arbitrary = tmp_path / "arbitrary"
        arbitrary.mkdir()

        with pytest.raises(ProjectResolutionError) as exc:
            resolve_project_input({"input_dir": [str(arbitrary)]}, default_input, cfg)
        assert exc.value.status == 404

    def test_accepts_registered_input_dir_query(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        default_input = tmp_path / "default"
        default_input.mkdir()
        registered = tmp_path / "registered"
        registered.mkdir()
        _add_to_registry(str(registered), cfg)

        result = resolve_project_input({"input_dir": [str(registered)]}, default_input, cfg)

        assert result == registered

    def test_registered_project_name_ignores_same_named_sibling(self, tmp_path: Path):
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        projects = tmp_path / "projects"
        registered = projects / "registered"
        duplicate = projects / "duplicate"
        registered.mkdir(parents=True)
        duplicate.mkdir()
        for project in (registered, duplicate):
            (project / "project.json").write_text(json.dumps({"name": "Trip"}), encoding="utf-8")
        _add_to_registry(str(registered), cfg)

        result = resolve_project_input({"project": ["Trip"]}, registered, cfg)

        assert result == registered


def test_collect_allowed_includes_default_and_registry(tmp_path):
    from clio.ui.services.project_service import collect_allowed_project_paths, is_under_root

    default = tmp_path / "default"
    default.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    reg = tmp_path / "projects.json"
    reg.write_text(json.dumps({"projects": [str(other)]}), encoding="utf-8")
    # config_path parent holds projects.json
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("{}", encoding="utf-8")
    allowed = collect_allowed_project_paths(default, cfg_path)
    assert str(default.resolve()) in allowed
    assert str(other.resolve()) in allowed
    assert is_under_root(other / "nested", other) is True
    assert is_under_root(default, other) is False


class TestCollectAllowedProjectPaths:
    def test_always_includes_default(self, tmp_path):
        allowed = collect_allowed_project_paths(tmp_path, None)
        assert str(tmp_path.resolve()) in allowed

    def test_non_path_config_returns_default_only(self, tmp_path):
        allowed = collect_allowed_project_paths(tmp_path, cast(Any, "not-a-path"))
        assert len(allowed) == 1

    def test_missing_registry_returns_default_only(self, tmp_path):
        config = tmp_path / "config.yaml"
        config.touch()
        allowed = collect_allowed_project_paths(tmp_path / "proj", config)
        assert len(allowed) == 1

    def test_registry_paths_added(self, tmp_path):
        project = tmp_path / "reg_proj"
        project.mkdir()
        config = tmp_path / "config.yaml"
        config.touch()
        (tmp_path / "projects.json").write_text(json.dumps({"projects": [str(project.resolve())]}), encoding="utf-8")
        allowed = collect_allowed_project_paths(tmp_path / "default", config)
        assert str(project.resolve()) in allowed

    def test_corrupt_registry_returns_default_only(self, tmp_path):
        config = tmp_path / "config.yaml"
        config.touch()
        (tmp_path / "projects.json").write_text("bad", encoding="utf-8")
        allowed = collect_allowed_project_paths(tmp_path / "default", config)
        assert len(allowed) == 1
