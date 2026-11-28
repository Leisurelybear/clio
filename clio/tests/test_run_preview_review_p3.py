from __future__ import annotations

import json
from pathlib import Path

from clio.tests.test_run_preview import _config, _row, _write_day_analysis
from clio.ui.services.run_preview import build_run_preview


def test_preview_no_material_day_is_not_applicable_for_consistency_and_plan(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day1")

    preview = build_run_preview(
        config,
        steps=["consistency", "plan"],
        force=False,
        use_transcripts=True,
        day_label="missing-day",
    )

    for name in ("consistency", "plan"):
        row = _row(preview, name)
        assert row["total"] == 0
        assert row["will_run"] == 0
        assert row["planned_calls"] == 0
        assert row["estimate_status"] == "not_applicable"
    assert preview["totals"]["planned_calls"] == 0


def test_preview_ignores_nested_texts_dir_under_output(tmp_path: Path) -> None:
    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    _write_day_analysis(config, "001", "A", "day1")

    # The configured texts dir is gone, but a nested look-alike still holds a
    # valid analysis. Preview must not adopt it as input (R-51).
    nested = output_dir / "cache" / "texts"
    nested.parent.mkdir(parents=True)
    config.texts_dir.rename(nested)
    assert not config.texts_dir.exists()

    preview = build_run_preview(config, steps=["voiceover", "plan"], force=False, use_transcripts=True)
    assert _row(preview, "voiceover")["total"] == 0
    assert preview["totals"]["planned_calls"] == 0


def test_preview_reports_corrupt_video_metadata_as_row_warning(tmp_path: Path) -> None:
    from clio.tasks._video_loader import save_selected_videos

    input_dir = tmp_path / "videos"
    output_dir = tmp_path / "output"
    input_dir.mkdir()
    config = _config(input_dir, output_dir)
    config.compressed_dir.mkdir(parents=True)

    source = input_dir / "clip.mp4"
    source.write_bytes(b"source")
    save_selected_videos(input_dir, [source])
    compressed = config.compressed_dir / "001_clip.mp4"
    compressed.write_bytes(b"a" * 60_000)
    # Syntactically valid JSON with a bad duration type used to raise deep in
    # the analyze row and turn the whole preview into a 500 (R-50).
    (config.compressed_dir / "001_clip.vmeta").write_text(
        json.dumps(
            {
                "source_path": str(source.resolve()),
                "target_path": compressed.name,
                "source_modifyTime": 0,
                "source_size": 1,
                "target_modifyTime": 0,
                "target_size": 1,
                "source_duration_sec": 10,
                "target_duration_sec": "not-a-number",
                "compress_settings": {},
            }
        ),
        encoding="utf-8",
    )

    preview = build_run_preview(config, steps=["analyze"], force=False, use_transcripts=False)

    assert isinstance(preview, dict)
    warnings = preview["steps"][0]["warnings"]
    assert any("001_clip.mp4" in warning for warning in warnings)
