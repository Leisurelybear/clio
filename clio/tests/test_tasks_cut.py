from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from clio.config import AppConfig
from clio.config.models import (
    AnalyzeConfig,
    GlobalConfig,
    GlobalPathsConfig,
    NamingConfig,
    PlanConfig,
    ProjectConfig,
    ProjectPathsConfig,
    ScriptConfig,
)
from clio.tasks._video_loader import save_selected_videos
from clio.vmeta import SplitInfo, VideoMeta


@pytest.fixture
def cfg(tmp_path) -> AppConfig:
    (tmp_path / "plans").mkdir()
    (tmp_path / "texts").mkdir()
    (tmp_path / "compressed").mkdir()
    (tmp_path / "videos").mkdir()
    return AppConfig(
        global_cfg=GlobalConfig(
            paths=GlobalPathsConfig(ffmpeg="ffmpeg", ffprobe="ffprobe"),
            naming=NamingConfig(index_width=3),
        ),
        project_cfg=ProjectConfig(
            paths=ProjectPathsConfig(output_dir=tmp_path),
            analyze=AnalyzeConfig(
                skip_existing=True,
                texts_subdir="texts",
                compressed_subdir="compressed",
            ),
            script=ScriptConfig(scripts_subdir="scripts"),
            plan=PlanConfig(plans_subdir="plans"),
        ),
        project_dir=tmp_path / "videos",
    )


def _write_plan(cfg: AppConfig, day_label: str = "day1", seq: list | None = None):
    if seq is None:
        seq = [
            {"index": "001", "title": "Intro", "use_timeline": "00:00-00:30"},
            {"index": "002", "title": "Main", "use_timeline": "01:00-02:00"},
        ]
    plan = {"day_title": "Day 1", "theme": "Paris", "total_estimated_sec": 120, "sequence": seq}
    plan_path = cfg.plans_dir / f"{day_label}_plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")


def _write_analysis_identity(
    cfg: AppConfig,
    index: str,
    original_stem: str,
    *,
    segment_index: int | None = None,
    segment_offset_sec: float = 0.0,
    title: str | None = None,
) -> None:
    assert cfg.project_dir is not None
    identity = {
        "original_stem": original_stem,
        "original_path": str(cfg.project_dir / f"{original_stem}.mp4"),
        "compressed_stem": f"{index}_{original_stem}",
        "compressed_path": str(cfg.compressed_dir / f"{index}_{original_stem}.mp4"),
        "index": index,
        "segment_index": segment_index,
        "segment_offset_sec": segment_offset_sec,
        "segment_duration_sec": None,
    }
    data: dict[str, object] = {"index": index, "media_identity": identity}
    if title is not None:
        data["title"] = title
    (cfg.texts_dir / f"{index}_legacy.json").write_text(json.dumps(data), encoding="utf-8")


class TestOrphanedCutBackups:
    def test_list_and_restore_when_target_absent(self, tmp_path):
        from clio.tasks.cut import (
            CUT_BAK_SUFFIX,
            list_orphaned_cut_backups,
            restore_orphaned_cut_backups,
        )

        day = tmp_path / "cuts" / "day1"
        day.mkdir(parents=True)
        target = day / "clip.mp4"
        bak = day / f"clip.mp4{CUT_BAK_SUFFIX}"
        # only backup of old remains; new file never completed
        bak.write_bytes(b"oldgood")

        items = list_orphaned_cut_backups(tmp_path)
        assert len(items) == 1
        assert items[0]["name"] == "clip.mp4"
        assert items[0]["day"] == "day1"
        assert items[0]["conflict"] == "false"

        result = restore_orphaned_cut_backups(tmp_path)
        assert result["count"] == 1
        assert target.read_bytes() == b"oldgood"
        assert not bak.exists()
        assert list_orphaned_cut_backups(tmp_path) == []

    def test_list_and_restore_coexist_requires_decision(self, tmp_path):
        from clio.tasks.cut import (
            CUT_BAK_SUFFIX,
            list_orphaned_cut_backups,
            restore_orphaned_cut_backups,
        )

        day = tmp_path / "cuts" / "day1"
        day.mkdir(parents=True)
        target = day / "clip.mp4"
        bak = day / f"clip.mp4{CUT_BAK_SUFFIX}"
        # completed new cut + leftover backup of old
        target.write_bytes(b"newcut")
        bak.write_bytes(b"oldgood")

        items = list_orphaned_cut_backups(tmp_path)
        assert items[0]["conflict"] == "true"

        # no explicit decision -> conflict reported, nothing changed
        result = restore_orphaned_cut_backups(tmp_path)
        assert result["count"] == 0
        assert len(result["conflicts"]) == 1
        assert target.read_bytes() == b"newcut"
        assert bak.exists()

        # keep new target -> backup deleted
        result = restore_orphaned_cut_backups(tmp_path, keep_target=True)
        assert result["count"] == 1
        assert result["restored"][0]["kept"] == "target"
        assert target.read_bytes() == b"newcut"
        assert not bak.exists()

    def test_restore_when_only_bak(self, tmp_path):
        from clio.tasks.cut import CUT_BAK_SUFFIX, restore_orphaned_cut_backup

        day = tmp_path / "cuts" / "day1"
        day.mkdir(parents=True)
        bak = day / f"only.mp4{CUT_BAK_SUFFIX}"
        bak.write_bytes(b"old")
        restore_orphaned_cut_backup(bak)
        assert (day / "only.mp4").read_bytes() == b"old"
        assert not bak.exists()

    def test_restore_explicit_restore_old_when_coexist(self, tmp_path):
        from clio.tasks.cut import CUT_BAK_SUFFIX, restore_orphaned_cut_backup

        day = tmp_path / "cuts" / "day2"
        day.mkdir(parents=True)
        target = day / "clip.mp4"
        bak = day / f"clip.mp4{CUT_BAK_SUFFIX}"
        target.write_bytes(b"newcut")
        bak.write_bytes(b"oldgood")

        restore_orphaned_cut_backup(bak, keep_target=False)
        assert target.read_bytes() == b"oldgood"
        assert not bak.exists()


class TestReplaceFileSafely:
    def test_writes_new_file(self, tmp_path):
        from clio.tasks.cut import replace_file_safely

        dest = tmp_path / "out.mp4"

        def write(p):
            p.write_bytes(b"new")

        replace_file_safely(dest, write)
        assert dest.read_bytes() == b"new"
        assert not (tmp_path / "out.mp4.clio_bak").exists()

    def test_restores_backup_on_write_failure(self, tmp_path):
        from clio.tasks.cut import replace_file_safely

        dest = tmp_path / "out.mp4"
        dest.write_bytes(b"old")

        def boom(p):
            raise RuntimeError("ffmpeg failed")

        with pytest.raises(RuntimeError, match="ffmpeg failed"):
            replace_file_safely(dest, boom)
        assert dest.read_bytes() == b"old"
        assert not (tmp_path / "out.mp4.clio_bak").exists()

    def test_deletes_backup_after_success(self, tmp_path):
        from clio.tasks.cut import replace_file_safely

        dest = tmp_path / "out.mp4"
        dest.write_bytes(b"old")

        def write(p):
            p.write_bytes(b"new")

        replace_file_safely(dest, write)
        assert dest.read_bytes() == b"new"
        assert not (tmp_path / "out.mp4.clio_bak").exists()

    def test_unlinks_partial_without_bak(self, tmp_path):
        from clio.tasks.cut import replace_file_safely

        dest = tmp_path / "out.mp4"

        def boom(p):
            p.write_bytes(b"partial")
            raise InterruptedError("cancel")

        with pytest.raises(InterruptedError):
            replace_file_safely(dest, boom)
        assert not dest.exists()


class TestListExistingCutVideos:
    def test_lists_video_basenames(self, tmp_path):
        from clio.tasks.cut import list_existing_cut_videos

        (tmp_path / "a.mp4").write_bytes(b"")
        (tmp_path / "b.json").write_bytes(b"")
        (tmp_path / "c.mov").write_bytes(b"")
        assert list_existing_cut_videos(tmp_path) == ["a.mp4", "c.mov"]

    def test_empty_or_missing_dir(self, tmp_path):
        from clio.tasks.cut import list_existing_cut_videos

        assert list_existing_cut_videos(tmp_path / "nope") == []
        assert list_existing_cut_videos(tmp_path) == []


class TestStaleCutArtifacts:
    def test_planned_names_include_only_cuttable_segments(self):
        from clio.tasks.cut import _planned_cut_artifact_names

        names = _planned_cut_artifact_names(
            [
                {"index": "001", "title": "Intro", "use_timeline": "00:00-00:10"},
                {"index": "", "title": "Missing index", "use_timeline": "00:00-00:10"},
                {"index": "002", "title": "Missing timeline", "use_timeline": ""},
            ]
        )

        assert names == {"001_Intro_seg_001.mp4", "001_Intro_seg_001.json"}

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_overwrite_moves_stale_artifacts_before_cutting_and_cleans_success(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "New", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        stale_video = out / "001_Old_seg_001.mp4"
        stale_text = out / "001_Old_seg_001.json"
        unrelated_video = out / "keep_me.mp4"
        unrelated_json = out / "notes.json"
        stale_video.write_bytes(b"old-video")
        stale_text.write_text("{}", encoding="utf-8")
        unrelated_video.write_bytes(b"keep")
        unrelated_json.write_text("{}", encoding="utf-8")
        mock_resolve.return_value = "ffmpeg"
        seen: dict[str, bool] = {}

        def fake_cut(_video_path, output_path, *_args, **_kwargs):
            seen["stale_target_gone"] = not stale_video.exists()
            seen["stale_backup_present"] = stale_video.with_name(stale_video.name + ".clio_bak").exists()
            output_path.write_bytes(b"new-video")

        mock_cut.side_effect = fake_cut
        with patch("clio.utils.get_duration_sec", return_value=100.0):
            from clio.tasks.cut import run_cut_all

            clips = run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        assert seen == {"stale_target_gone": True, "stale_backup_present": True}
        assert clips[0]["output_file"] == "001_New_seg_001.mp4"
        assert (out / "001_New_seg_001.mp4").read_bytes() == b"new-video"
        assert (out / "001_New_seg_001.json").is_file()
        assert not stale_video.exists()
        assert not stale_text.exists()
        assert not stale_video.with_name(stale_video.name + ".clio_bak").exists()
        assert not stale_text.with_name(stale_text.name + ".clio_bak").exists()
        assert unrelated_video.read_bytes() == b"keep"
        assert unrelated_json.is_file()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_failed_overwrite_restores_stale_artifacts(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "New", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        stale_video = out / "001_Old_seg_001.mp4"
        stale_text = out / "001_Old_seg_001.json"
        stale_video.write_bytes(b"old-video")
        stale_text.write_text("{}", encoding="utf-8")
        mock_resolve.return_value = "ffmpeg"
        mock_cut.side_effect = RuntimeError("ffmpeg failed")

        with (
            patch("clio.utils.get_duration_sec", return_value=100.0),
            pytest.raises(RuntimeError, match="ffmpeg failed"),
        ):
            from clio.tasks.cut import run_cut_all

            run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        assert stale_video.read_bytes() == b"old-video"
        assert stale_text.read_text(encoding="utf-8") == "{}"
        assert not stale_video.with_name(stale_video.name + ".clio_bak").exists()
        assert not stale_text.with_name(stale_text.name + ".clio_bak").exists()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_second_cut_failure_restores_all_old_clips(self, mock_resolve, mock_cut, cfg):
        from clio.tasks.cut import CUT_BAK_SUFFIX

        _write_plan(
            cfg,
            seq=[
                {"index": "001", "title": "First", "use_timeline": "00:00-00:10"},
                {"index": "002", "title": "Second", "use_timeline": "00:00-00:10"},
            ],
        )
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "002_src.mp4").write_bytes(b"\x00")
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        old_clips = {
            "001_Old_seg_001.mp4": b"old-one",
            "002_Old_seg_002.mp4": b"old-two",
        }
        for name, content in old_clips.items():
            (out / name).write_bytes(content)
        mock_resolve.return_value = "ffmpeg"

        def fake_cut(_video_path, output_path, *_args, **_kwargs):
            if "002" in str(_video_path):
                raise RuntimeError("second cut failed")
            output_path.write_bytes(b"new-one")

        mock_cut.side_effect = fake_cut
        with (
            patch("clio.utils.get_duration_sec", return_value=100.0),
            pytest.raises(RuntimeError, match="second cut failed"),
        ):
            from clio.tasks.cut import run_cut_all

            run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        for name, content in old_clips.items():
            assert (out / name).read_bytes() == content
            assert not (out / f"{name}{CUT_BAK_SUFFIX}").exists()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_cancelled_overwrite_restores_stale_artifacts(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "New", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        stale_video = out / "001_Old_seg_001.mp4"
        stale_video.write_bytes(b"old-video")
        mock_resolve.return_value = "ffmpeg"
        cancel = threading.Event()
        cancel.set()

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1", source="compressed", overwrite=True, cancel_event=cancel)

        assert result == []
        mock_cut.assert_not_called()
        assert stale_video.read_bytes() == b"old-video"
        assert not stale_video.with_name(stale_video.name + ".clio_bak").exists()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_uncuttable_position_preserves_existing_artifact(self, mock_resolve, mock_cut, cfg):
        _write_plan(
            cfg,
            seq=[
                {"index": "001", "title": "New", "use_timeline": "00:00-00:10"},
                {"index": "", "title": "Keep", "use_timeline": ""},
            ],
        )
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        protected_video = out / "002_Old_seg_002.mp4"
        protected_video.write_bytes(b"keep-video")
        mock_resolve.return_value = "ffmpeg"
        mock_cut.side_effect = lambda _video, output_path, *_args, **_kwargs: output_path.write_bytes(b"new-video")

        with patch("clio.utils.get_duration_sec", return_value=100.0):
            from clio.tasks.cut import run_cut_all

            clips = run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        assert len(clips) == 1
        assert protected_video.read_bytes() == b"keep-video"
        assert not protected_video.with_name(protected_video.name + ".clio_bak").exists()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_partial_run_removes_stale_artifacts(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "New", "use_timeline": "00:00-00:10"}])
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        stale_video = out / "001_Old_seg_001.mp4"
        stale_video.write_bytes(b"old-video")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        clips = run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        assert clips == []
        mock_cut.assert_not_called()
        assert not stale_video.exists()
        assert not stale_video.with_name(stale_video.name + ".clio_bak").exists()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_stale_backup_conflict_stops_before_cutting(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "New", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        stale_video = out / "001_Old_seg_001.mp4"
        stale_video.write_bytes(b"old-video")
        stale_video.with_name(stale_video.name + ".clio_bak").write_bytes(b"older-video")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import CutBackupConflictError, run_cut_all

        with pytest.raises(CutBackupConflictError, match="备份已存在"):
            run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        mock_cut.assert_not_called()
        assert stale_video.read_bytes() == b"old-video"


class TestRunCutAllOverwrite:
    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_refuses_existing_without_overwrite(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        out = cfg.paths.output_dir / "cuts" / "day1"
        out.mkdir(parents=True)
        (out / "old_clip.mp4").write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"
        from clio.tasks.cut import run_cut_all

        with pytest.raises(FileExistsError):
            run_cut_all(cfg, "day1", source="compressed", overwrite=False)
        mock_cut.assert_not_called()

    def test_reads_sanitized_plan_for_unsanitized_day(self, cfg):
        _write_plan(
            cfg, day_label="Ep2_-_agnes-3-flash", seq=[{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}]
        )
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")

        def fake_cut(_video_path, output_path, *_args, **_kwargs):
            output_path.write_bytes(b"clip")

        with (
            patch("clio.tasks.cut.cut_one", side_effect=fake_cut),
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
            patch("clio.tasks.cut.get_duration_sec", return_value=100.0),
        ):
            from clio.tasks.cut import run_cut_all

            clips = run_cut_all(cfg, "Ep2 - agnes-3-flash", source="compressed", overwrite=True)

        assert clips
        assert (cfg.paths.output_dir / "cuts" / "Ep2_-_agnes-3-flash" / "001_A_seg_001.mp4").is_file()

    def test_writes_sidecar_even_without_texts(self, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")

        def fake_cut(_video_path, output_path, *_args, **_kwargs):
            output_path.write_bytes(b"clip")

        with (
            patch("clio.tasks.cut.cut_one", side_effect=fake_cut),
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
            patch("clio.tasks.cut.get_duration_sec", return_value=100.0),
        ):
            from clio.tasks.cut import run_cut_all

            clips = run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        sidecar = cfg.paths.output_dir / "cuts" / "day1" / "001_A_seg_001.json"
        assert clips[0]["text_file"] == sidecar.name
        info = json.loads(sidecar.read_text(encoding="utf-8"))["_cut_info"]
        assert info["plan_start_sec"] == 0
        assert info["plan_end_sec"] == 10
        assert info["start_sec"] == 0
        assert info["end_sec"] == 10

    def test_defaults_to_reencode(self, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")

        with (
            patch("clio.tasks.cut.cut_one") as mock_cut,
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
            patch("clio.utils.resolve_binary", return_value="ffprobe"),
            patch("clio.utils.get_duration_sec", return_value=100.0),
        ):
            from clio.tasks.cut import run_cut_all

            run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        assert mock_cut.call_args.kwargs["reencode"] is True

    def test_skips_segment_when_start_exceeds_media_duration(self, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "late", "use_timeline": "00:10-00:20"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")

        with (
            patch("clio.tasks.cut.cut_one") as mock_cut,
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
            patch("clio.utils.resolve_binary", return_value="ffmpeg"),
            patch("clio.utils.get_duration_sec", return_value=5.0),
        ):
            from clio.tasks.cut import run_cut_all

            clips = run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        assert clips == []
        mock_cut.assert_not_called()

    def test_reports_skip_when_media_shorter_than_start(self, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "late", "use_timeline": "00:10-00:20"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        tracker = MagicMock()

        with (
            patch("clio.tasks.cut.cut_one") as mock_cut,
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
            patch("clio.utils.resolve_binary", return_value="ffmpeg"),
            patch("clio.utils.get_duration_sec", return_value=5.0),
        ):
            from clio.tasks.cut import run_cut_all

            clips = run_cut_all(cfg, "day1", source="compressed", tracker=tracker, overwrite=True)

        assert clips == []
        mock_cut.assert_not_called()
        tracker.next.assert_called_once_with(message="跳过第 1 段：时间范围超出媒体时长")


class TestComputeSegmentOffset:
    def test_no_seg_suffix_returns_zero(self, cfg):
        from clio.tasks.cut import _compute_segment_offset

        result = _compute_segment_offset("001_src", cfg.compressed_dir, Path("/dummy.mp4"), "ffprobe")
        assert result == 0.0

    def test_only_one_segment_returns_zero(self, cfg):
        (cfg.compressed_dir / "001_src_seg1.mp4").write_bytes(b"\x00")
        from clio.tasks.cut import _compute_segment_offset

        result = _compute_segment_offset("001_src_seg1", cfg.compressed_dir, Path("/dummy.mp4"), "ffprobe")
        assert result == 0.0

    def test_computes_offset_for_seg2(self, cfg):
        for s in ["001_src_seg1.mp4", "001_src_seg2.mp4"]:
            (cfg.compressed_dir / s).write_bytes(b"\x00")
        with patch("clio.tasks.cut.get_duration_sec", return_value=120.0):
            from clio.tasks.cut import _compute_segment_offset

            result = _compute_segment_offset("001_src_seg2", cfg.compressed_dir, Path("/dummy.mp4"), "ffprobe")
            assert result == 60.0

    def test_probe_timeout_returns_zero_offset(self, cfg):
        for s in ["001_src_seg1.mp4", "001_src_seg2.mp4"]:
            (cfg.compressed_dir / s).write_bytes(b"\x00")
        with patch("clio.tasks.cut.get_duration_sec", side_effect=TimeoutError("probe timed out")):
            from clio.tasks.cut import _compute_segment_offset

            result = _compute_segment_offset("001_src_seg2", cfg.compressed_dir, Path("/dummy.mp4"), "ffprobe")
        assert result == 0.0

    def test_unexpected_probe_error_propagates(self, cfg):
        for s in ["001_src_seg1.mp4", "001_src_seg2.mp4"]:
            (cfg.compressed_dir / s).write_bytes(b"\x00")
        with (
            patch("clio.tasks.cut.get_duration_sec", side_effect=RuntimeError("unexpected probe bug")),
            pytest.raises(RuntimeError, match="unexpected probe bug"),
        ):
            from clio.tasks.cut import _compute_segment_offset

            _compute_segment_offset("001_src_seg2", cfg.compressed_dir, Path("/dummy.mp4"), "ffprobe")

    @pytest.mark.parametrize("alias", ["part", "pt", "chunk", "PART"])
    def test_computes_offset_for_legacy_aliases(self, cfg, alias):
        for n in (1, 2):
            (cfg.compressed_dir / f"001_src_{alias}{n}.mp4").write_bytes(b"\x00")
        with patch("clio.tasks.cut.get_duration_sec", return_value=120.0):
            from clio.tasks.cut import _compute_segment_offset

            result = _compute_segment_offset(f"001_src_{alias}2", cfg.compressed_dir, Path("/dummy.mp4"), "ffprobe")
            assert result == 60.0

    def test_natural_part_suffix_is_not_a_split_segment(self, cfg):
        for n in (1, 2):
            (cfg.compressed_dir / f"001_holiday_part{n:02d}.mp4").write_bytes(b"\x00")
        with patch("clio.tasks.cut.get_duration_sec", return_value=120.0):
            from clio.tasks.cut import _compute_segment_offset

            result = _compute_segment_offset(
                "001_holiday_part01",
                cfg.compressed_dir,
                cfg.project_dir / "holiday_part01.mov",
                "ffprobe",
            )
            assert result == 0.0


class TestResolveVideoPath:
    def test_resolve_video_path_reads_vmeta(self, cfg):
        """When .vmeta exists, _resolve_video_path returns the original path from vmeta."""
        compressed = cfg.compressed_dir / "001_src.mp4"
        compressed.write_bytes(b"\x00" * 100)
        original = cfg.project_dir / "src.mp4"
        original.write_bytes(b"\x00" * 1000)
        save_selected_videos(cfg.project_dir, [original])
        meta = VideoMeta.build(source=original, target=compressed, source_duration=10, target_duration=10)
        meta.write(compressed)

        # We need to test _resolve_video_path's "original" path logic.
        # Create a wrapper that exposes _resolve_video_path with source="original".
        from clio.tasks.cut import run_cut_all

        seq = [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}]
        _write_plan(cfg, seq=seq)
        with patch("clio.tasks.cut.cut_one"), patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"):
            result = run_cut_all(cfg, "day1", source="original")
        assert len(result) == 1

    def test_resolve_video_path_falls_back_to_rglob(self, cfg):
        """Without .vmeta, _resolve_video_path falls back to rglob matching."""
        compressed = cfg.compressed_dir / "001_src.mp4"
        compressed.write_bytes(b"\x00" * 100)
        original = cfg.project_dir / "src.mp4"
        original.write_bytes(b"\x00" * 1000)
        save_selected_videos(cfg.project_dir, [original])

        seq = [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}]
        _write_plan(cfg, seq=seq)
        with patch("clio.tasks.cut.cut_one"), patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"):
            from clio.tasks.cut import run_cut_all

            result = run_cut_all(cfg, "day1", source="original")
        assert len(result) == 1

    @pytest.mark.parametrize("alias", ["part", "pt", "chunk", "PART"])
    def test_resolve_video_path_accepts_legacy_split_aliases(self, cfg, alias):
        compressed = cfg.compressed_dir / f"001_src_{alias}2.mp4"
        compressed.write_bytes(b"\x00" * 100)
        original = cfg.project_dir / "src.mp4"
        original.write_bytes(b"\x00" * 1000)
        save_selected_videos(cfg.project_dir, [original])

        seq = [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}]
        _write_plan(cfg, seq=seq)
        with (
            patch("clio.tasks.cut.cut_one") as mock_cut,
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
        ):
            from clio.tasks.cut import run_cut_all

            result = run_cut_all(cfg, "day1", source="original")

        assert len(result) == 1
        assert mock_cut.call_args.args[0] == original

    def test_resolve_video_path_prefers_exact_natural_part_stem(self, cfg):
        compressed = cfg.compressed_dir / "001_holiday_part01.mp4"
        compressed.write_bytes(b"\x00" * 100)
        original = cfg.project_dir / "holiday_part01.mov"
        original.write_bytes(b"\x00" * 1000)
        save_selected_videos(cfg.project_dir, [original])

        seq = [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}]
        _write_plan(cfg, seq=seq)
        with (
            patch("clio.tasks.cut.cut_one") as mock_cut,
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
        ):
            from clio.tasks.cut import run_cut_all

            result = run_cut_all(cfg, "day1", source="original")

        assert len(result) == 1
        assert mock_cut.call_args.args[0] == original
        from clio.processing_state import file_state_key

        state = json.loads((cfg.paths.output_dir / ".processing.json").read_text(encoding="utf-8"))
        assert state["files"][file_state_key(original)]["cut"] == "done"


class TestResolveVideoPathLegacyAliases:
    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_maps_unique_legacy_index_to_current_compressed(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "016", "title": "A", "use_timeline": "00:00-00:10"}])
        current = cfg.compressed_dir / "197_GX011275.mp4"
        current.write_bytes(b"\x00")
        _write_analysis_identity(cfg, "016", "GX011275")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        with patch("clio.utils.get_duration_sec", return_value=100.0):
            result = run_cut_all(cfg, "day1", source="compressed")

        assert len(result) == 1
        assert result[0]["video_index"] == "016"
        assert mock_cut.call_args.args[0] == current

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_exact_current_index_wins_over_legacy_alias(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "016", "title": "A", "use_timeline": "00:00-00:10"}])
        exact = cfg.compressed_dir / "016_Other.mp4"
        exact.write_bytes(b"\x00")
        (cfg.compressed_dir / "197_GX011275.mp4").write_bytes(b"\x00")
        _write_analysis_identity(cfg, "016", "GX011275")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        with patch("clio.utils.get_duration_sec", return_value=100.0):
            result = run_cut_all(cfg, "day1", source="compressed")

        assert len(result) == 1
        assert mock_cut.call_args.args[0] == exact

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_sidecar_prefers_current_analysis_after_legacy_index_remap(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "016", "title": "A", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "197_GX011275.mp4").write_bytes(b"\x00")
        _write_analysis_identity(cfg, "016", "GX011275", title="Legacy title")
        _write_analysis_identity(cfg, "197", "GX011275", title="Current title")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        with patch("clio.utils.get_duration_sec", return_value=100.0):
            result = run_cut_all(cfg, "day1", source="compressed")

        sidecar = cfg.paths.output_dir / "cuts" / "day1" / result[0]["text_file"]
        assert json.loads(sidecar.read_text(encoding="utf-8"))["title"] == "Current title"

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_sidecar_falls_back_to_legacy_analysis(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "016", "title": "A", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "197_GX011275.mp4").write_bytes(b"\x00")
        _write_analysis_identity(cfg, "016", "GX011275", title="Legacy title")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        with patch("clio.utils.get_duration_sec", return_value=100.0):
            result = run_cut_all(cfg, "day1", source="compressed")

        sidecar = cfg.paths.output_dir / "cuts" / "day1" / result[0]["text_file"]
        assert json.loads(sidecar.read_text(encoding="utf-8"))["title"] == "Legacy title"

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_sidecar_uses_analysis_identity_with_selected_videos_json(self, mock_resolve, mock_cut, cfg):
        original = cfg.project_dir / "GX011275.mp4"
        original.write_bytes(b"\x00")
        save_selected_videos(cfg.project_dir, [original])
        _write_plan(cfg, seq=[{"index": "016", "title": "A", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "197_GX011275.mp4").write_bytes(b"\x00")
        _write_analysis_identity(cfg, "016", "GX011275", title="Legacy title")
        _write_analysis_identity(cfg, "197", "GX011275", title="Selected title")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        with patch("clio.utils.get_duration_sec", return_value=100.0):
            result = run_cut_all(cfg, "day1", source="compressed")

        sidecar = cfg.paths.output_dir / "cuts" / "day1" / result[0]["text_file"]
        assert json.loads(sidecar.read_text(encoding="utf-8"))["title"] == "Selected title"

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_rejects_legacy_alias_with_multiple_media_owners(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "016", "title": "A", "use_timeline": "00:00-00:10"}])
        (cfg.compressed_dir / "197_GX011275.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "198_GX011275.mp4").write_bytes(b"\x00")
        _write_analysis_identity(cfg, "016", "GX011275")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1", source="compressed")

        assert result == []
        mock_cut.assert_not_called()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_original_source_uses_alias_and_resolved_segment_offset(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "016", "title": "A", "use_timeline": "00:00-00:10"}])
        original = cfg.project_dir / "GX011275.mp4"
        original.write_bytes(b"\x00")
        save_selected_videos(cfg.project_dir, [original])
        compressed = cfg.compressed_dir / "197_GX011275_seg2.mp4"
        compressed.write_bytes(b"\x00")
        VideoMeta.build(
            original,
            compressed,
            120.0,
            10.0,
            split_info=SplitInfo(
                original_stem="GX011275",
                segment_index=2,
                total_segments=2,
                offset_sec=60.0,
                segment_duration_sec=10.0,
            ),
        ).write(compressed)
        _write_analysis_identity(cfg, "016", "GX011275", segment_index=2)
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        with patch("clio.utils.get_duration_sec", return_value=120.0):
            result = run_cut_all(cfg, "day1", source="original")

        assert len(result) == 1
        assert mock_cut.call_args.args[0] == original
        assert mock_cut.call_args.args[2:4] == (60.0, 70.0)


class TestRunCutAll:
    def test_plan_not_found(self, cfg):
        from clio.tasks.cut import run_cut_all

        with pytest.raises(FileNotFoundError, match="规划文件不存在"):
            run_cut_all(cfg, "day1")

    def test_empty_sequence(self, cfg):
        _write_plan(cfg, seq=[])
        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1")
        assert result == []

    @patch("clio.tasks.cut.resolve_binary")
    def test_skips_segment_without_timeline(self, mock_resolve, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "Intro", "use_timeline": ""}])
        mock_resolve.return_value = "ffmpeg"
        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1")
        assert result == []

    @patch("clio.tasks.cut.resolve_binary")
    def test_skips_segment_without_index(self, mock_resolve, cfg):
        _write_plan(cfg, seq=[{"title": "Intro", "use_timeline": "00:00-00:30"}])
        mock_resolve.return_value = "ffmpeg"
        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1")
        assert result == []

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_cuts_compressed_source(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg)
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "002_src.mp4").write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1", source="compressed")
        assert len(result) == 2
        assert result[0]["video_index"] == "001"
        assert mock_cut.call_count == 2

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_defaults_to_original_source(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "Intro", "use_timeline": "00:00-00:30"}])
        original = cfg.project_dir / "src.mp4"
        original.write_bytes(b"\x00")
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        save_selected_videos(cfg.project_dir, [original])
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1")

        assert len(result) == 1
        assert mock_cut.call_args.args[0] == original

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_reports_segment_progress(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg)
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "002_src.mp4").write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"
        tracker = MagicMock()

        from clio.tasks.cut import run_cut_all

        run_cut_all(cfg, "day1", source="compressed", tracker=tracker)

        tracker.update.assert_called_once_with(phase="cut", current=0, total=2, message="准备裁剪 2 个片段")
        assert tracker.next.call_count == 2

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_skips_missing_video(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg)
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1")
        assert result == []
        mock_cut.assert_not_called()

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_resolves_unpadded_plan_index_with_custom_width(self, mock_resolve, mock_cut, cfg):
        cfg.global_cfg.naming.index_width = 4
        _write_plan(cfg, seq=[{"index": "1", "title": "Intro", "use_timeline": "00:00-00:10"}])
        video = cfg.compressed_dir / "0001_src.mp4"
        video.write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1", source="compressed")

        assert len(result) == 1
        assert mock_cut.call_args.args[0] == video

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_skips_invalid_timeline(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg, seq=[{"index": "001", "title": "X", "use_timeline": "invalid"}])
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1", source="compressed")
        assert result == []
        mock_cut.assert_not_called()

    @pytest.mark.parametrize("alias", ["part", "pt", "chunk", "PART"])
    @patch("clio.tasks.cut.resolve_binary")
    def test_skipped_legacy_segment_uses_original_stem(self, mock_resolve, cfg, alias):
        _write_plan(cfg, seq=[{"index": "001", "title": "X", "use_timeline": "invalid"}])
        (cfg.compressed_dir / f"001_src_{alias}2.mp4").write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        run_cut_all(cfg, "day1", source="compressed")

        from clio.processing_state import file_state_key

        state = json.loads((cfg.paths.output_dir / ".processing.json").read_text(encoding="utf-8"))
        legacy_segment = cfg.compressed_dir / f"001_src_{alias}2.mp4"
        assert state["files"][file_state_key(legacy_segment)]["cut"] == "skipped"

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_cancel_event_stops_processing(self, mock_resolve, mock_cut, cfg):
        _write_plan(
            cfg,
            seq=[
                {"index": "001", "title": "A", "use_timeline": "00:00-00:10"},
                {"index": "002", "title": "B", "use_timeline": "00:00-00:10"},
            ],
        )
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "002_src.mp4").write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"
        cancel = threading.Event()

        def _cancel_after_first(*_, **__):
            cancel.set()

        mock_cut.side_effect = _cancel_after_first

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1", source="compressed", cancel_event=cancel)
        assert len(result) == 1

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_creates_manifest(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg)
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "002_src.mp4").write_bytes(b"\x00")
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        out_dir = cfg.paths.output_dir / "cuts" / "day1"
        run_cut_all(cfg, "day1", source="compressed")
        manifest = out_dir / "manifest.md"
        assert manifest.exists()
        content = manifest.read_text(encoding="utf-8")
        assert "Day 1" in content
        assert "Paris" in content

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_copies_text_json(self, mock_resolve, mock_cut, cfg):
        _write_plan(cfg)
        (cfg.compressed_dir / "001_src.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "002_src.mp4").write_bytes(b"\x00")
        (cfg.texts_dir / "001_test.json").write_text('{"title": "Intro clip"}')
        mock_resolve.return_value = "ffmpeg"

        from clio.tasks.cut import run_cut_all

        result = run_cut_all(cfg, "day1", source="compressed")
        assert result[0]["text_file"] != ""
        clip_texts = cfg.paths.output_dir / "cuts" / "day1" / result[0]["text_file"]
        assert clip_texts.exists()
        data = json.loads(clip_texts.read_text(encoding="utf-8"))
        assert "_cut_info" in data
        assert data["title"] == "Intro clip"

    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_original_source_applies_offset(self, mock_resolve, mock_cut, cfg):
        seq = [{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}]
        _write_plan(cfg, seq=seq)
        (cfg.compressed_dir / "001_src_seg1.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "001_src_seg2.mp4").write_bytes(b"\x00")
        (cfg.project_dir / "src.mp4").write_bytes(b"\x00")
        save_selected_videos(cfg.project_dir, [cfg.project_dir / "src.mp4"])
        mock_resolve.return_value = "ffmpeg"
        with patch("clio.tasks.cut.get_duration_sec", return_value=120.0):
            from clio.tasks.cut import run_cut_all

            result = run_cut_all(cfg, "day1", source="original")
            assert len(result) == 1


class TestRunCutProjectSelection:
    @patch("clio.tasks.cut.cut_one")
    @patch("clio.tasks.cut.resolve_binary")
    def test_removed_video_is_not_cut_from_compressed(self, mock_resolve, mock_cut, cfg):
        _write_plan(
            cfg,
            seq=[
                {"index": "001", "title": "A", "use_timeline": "00:00-00:10"},
                {"index": "002", "title": "B", "use_timeline": "00:00-00:10"},
            ],
        )
        (cfg.compressed_dir / "001_A.mp4").write_bytes(b"\x00")
        (cfg.compressed_dir / "002_B.mp4").write_bytes(b"\x00")
        selected = cfg.project_dir / "A.mp4"
        selected.write_bytes(b"\x00")
        save_selected_videos(cfg.project_dir, [selected])
        mock_resolve.return_value = "ffmpeg"

        def fake_cut(_video_path, output_path, *_args, **_kwargs):
            output_path.write_bytes(b"clip")

        mock_cut.side_effect = fake_cut
        with patch("clio.tasks.cut.get_duration_sec", return_value=100.0):
            from clio.tasks.cut import run_cut_all

            clips = run_cut_all(cfg, "day1", source="compressed", overwrite=True)

        assert [clip["video_index"] for clip in clips] == ["001"]
        assert mock_cut.call_count == 1
        out_dir = cfg.paths.output_dir / "cuts" / "day1"
        assert (out_dir / "001_A_seg_001.mp4").is_file()
        assert not (out_dir / "002_B_seg_002.mp4").exists()


class TestResolveCutOutputDir:
    def test_default_under_output(self, cfg):
        from clio.tasks.cut import resolve_cut_output_dir

        out = resolve_cut_output_dir(cfg, "day1")
        assert out == (cfg.paths.output_dir / "cuts" / "day1").resolve()

    def test_rejects_outside(self, cfg, tmp_path):
        from clio.tasks.cut import resolve_cut_output_dir

        outside = tmp_path.parent / "elsewhere_cuts"
        outside.mkdir(exist_ok=True)
        with pytest.raises(ValueError, match="output_dir"):
            resolve_cut_output_dir(cfg, "day1", outside)

    def test_accepts_under_output(self, cfg):
        from clio.tasks.cut import resolve_cut_output_dir

        sub = cfg.paths.output_dir / "custom_cuts"
        sub.mkdir(parents=True, exist_ok=True)
        out = resolve_cut_output_dir(cfg, "day1", sub)
        assert out == sub.resolve()


class TestResolveVideoPathSameStem:
    def test_sidecar_source_outside_selection_is_skipped(self, cfg):
        a_dir = cfg.project_dir / "a"
        b_dir = cfg.project_dir / "b"
        a_dir.mkdir()
        b_dir.mkdir()
        a = a_dir / "clip.mp4"
        b = b_dir / "clip.mp4"
        a.write_bytes(b"a")
        b.write_bytes(b"b")
        save_selected_videos(cfg.project_dir, [a])

        compressed = cfg.compressed_dir / "001_clip.mp4"
        compressed.write_bytes(b"c")
        VideoMeta.build(b, compressed, 10.0, 10.0).write(compressed)
        _write_plan(cfg, seq=[{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}])

        with (
            patch("clio.tasks.cut.cut_one") as mock_cut,
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
        ):
            from clio.tasks.cut import run_cut_all

            result = run_cut_all(cfg, "day1", source="original")

        assert result == []
        mock_cut.assert_not_called()

    def test_ambiguous_same_stem_artifact_is_not_cut(self, cfg):
        a_dir = cfg.project_dir / "a"
        b_dir = cfg.project_dir / "b"
        a_dir.mkdir()
        b_dir.mkdir()
        a = a_dir / "clip.mp4"
        b = b_dir / "clip.mp4"
        a.write_bytes(b"a")
        b.write_bytes(b"b")
        save_selected_videos(cfg.project_dir, [a, b])

        (cfg.compressed_dir / "001_clip.mp4").write_bytes(b"c")
        _write_plan(cfg, seq=[{"index": "001", "title": "A", "use_timeline": "00:00-00:10"}])

        with (
            patch("clio.tasks.cut.cut_one") as mock_cut,
            patch("clio.tasks.cut.resolve_binary", return_value="ffmpeg"),
        ):
            from clio.tasks.cut import run_cut_all

            result = run_cut_all(cfg, "day1", source="original")

        assert result == []
        mock_cut.assert_not_called()
