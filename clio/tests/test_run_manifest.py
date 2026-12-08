from __future__ import annotations

from pathlib import Path

from clio.config.models import AppConfig, GlobalConfig, ProjectConfig
from clio.ui.services.run_manifest import run_manifest_fingerprint


def _config(tmp_path: Path) -> AppConfig:
    project = tmp_path / "project"
    project.mkdir()
    project_cfg = ProjectConfig()
    project_cfg.paths.output_dir = project / "output"
    return AppConfig(global_cfg=GlobalConfig(), project_cfg=project_cfg, project_dir=project)


def _fingerprint(config: AppConfig) -> str:
    return run_manifest_fingerprint(
        config,
        steps=["compress", "analyze"],
        day_label="day1",
        all_days=False,
        files=None,
        episode_id=None,
        use_transcripts=True,
    )


def test_manifest_changes_when_source_video_changes(tmp_path: Path) -> None:
    config = _config(tmp_path)
    source = config.project_dir / "clip.mp4"
    source.write_bytes(b"one")
    before = _fingerprint(config)
    source.write_bytes(b"two-two")
    assert _fingerprint(config) != before


def test_manifest_ignores_generated_output_videos(tmp_path: Path) -> None:
    config = _config(tmp_path)
    source = config.project_dir / "clip.mp4"
    source.write_bytes(b"one")
    before = _fingerprint(config)
    config.paths.output_dir.mkdir(parents=True)
    (config.paths.output_dir / "generated.mp4").write_bytes(b"generated")
    assert _fingerprint(config) == before
