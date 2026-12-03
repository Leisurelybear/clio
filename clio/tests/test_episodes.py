from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from clio.episodes import (
    EpisodeValidationError,
    episode_files,
    load_episode_catalog,
    save_episode_catalog,
)


def _config(project: Path) -> SimpleNamespace:
    output = project / "output"
    return SimpleNamespace(
        project_dir=project,
        texts_dir=output / "texts",
        compressed_dir=output / "compressed",
    )


def test_missing_manifest_is_empty(tmp_path: Path) -> None:
    assert load_episode_catalog(tmp_path).episodes == ()


def test_manifest_validation_and_member_deduplication(tmp_path: Path) -> None:
    catalog = save_episode_catalog(
        tmp_path,
        {
            "version": 1,
            "episodes": [{"id": "food", "name": "Food", "members": ["A.MP4", "A.MP4", " "]}],
        },
    )
    assert catalog.episodes[0].members == ("A.MP4",)
    with pytest.raises(EpisodeValidationError, match="duplicate episode id"):
        save_episode_catalog(tmp_path, {"episodes": [{"id": "x"}, {"id": "x"}]})
    with pytest.raises(EpisodeValidationError, match="invalid episode id"):
        save_episode_catalog(tmp_path, {"episodes": [{"id": "../x"}]})
    with pytest.raises(EpisodeValidationError, match="members must be a list"):
        save_episode_catalog(tmp_path, {"episodes": [{"id": "x", "members": "A"}]})


def test_episode_members_can_be_shared_and_resolve_before_analysis(tmp_path: Path) -> None:
    first = tmp_path / "GX010680.MP4"
    second = tmp_path / "GX010681.MP4"
    first.write_bytes(b"x")
    second.write_bytes(b"x")
    (tmp_path / "videos.json").write_text(json.dumps([str(first), str(second)]), encoding="utf-8")
    save_episode_catalog(
        tmp_path,
        {
            "episodes": [
                {"id": "food", "name": "Food", "members": ["GX010680", "GX010681"]},
                {"id": "paris", "name": "Paris", "members": ["GX010681.MP4"]},
            ]
        },
    )
    cfg = _config(tmp_path)
    assert episode_files(cfg, "food") == [str(first), str(second)]
    assert episode_files(cfg, "paris") == [str(second)]


def test_episode_resolves_analysis_source_alias(tmp_path: Path) -> None:
    source = tmp_path / "GX010690.MP4"
    source.write_bytes(b"x")
    (tmp_path / "videos.json").write_text(json.dumps([str(source)]), encoding="utf-8")
    texts = tmp_path / "output" / "texts"
    texts.mkdir(parents=True)
    (texts / "001_GX010690.json").write_text(
        json.dumps({"source_file": source.name, "compressed_file": "001_GX010690.mp4"}),
        encoding="utf-8",
    )
    save_episode_catalog(tmp_path, {"episodes": [{"id": "city", "members": ["001_GX010690"]}]})
    assert episode_files(_config(tmp_path), "city") == [str(source)]


def test_unknown_or_unmatched_episode_is_rejected(tmp_path: Path) -> None:
    save_episode_catalog(tmp_path, {"episodes": [{"id": "empty", "members": ["missing"]}]})
    with pytest.raises(EpisodeValidationError, match="unknown episode"):
        episode_files(_config(tmp_path), "missing")
    assert episode_files(_config(tmp_path), "empty") == []


def test_ambiguous_basename_requires_a_path_alias(tmp_path: Path) -> None:
    first_dir = tmp_path / "one"
    second_dir = tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()
    first = first_dir / "same.mp4"
    second = second_dir / "same.mp4"
    first.write_bytes(b"x")
    second.write_bytes(b"x")
    (tmp_path / "videos.json").write_text(json.dumps([str(first), str(second)]), encoding="utf-8")
    save_episode_catalog(
        tmp_path,
        {
            "episodes": [
                {"id": "ambiguous", "members": ["same.mp4"]},
                {"id": "specific", "members": [str(first)]},
            ]
        },
    )
    cfg = _config(tmp_path)
    assert episode_files(cfg, "ambiguous") == []
    assert episode_files(cfg, "specific") == [str(first)]


def test_relative_selected_source_matches_project_relative_manifest_path(tmp_path: Path) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"x")
    (tmp_path / "videos.json").write_text(json.dumps(["clip.mp4"]), encoding="utf-8")
    save_episode_catalog(tmp_path, {"episodes": [{"id": "clip", "members": ["clip.mp4"]}]})
    assert episode_files(_config(tmp_path), "clip") == ["clip.mp4"]
