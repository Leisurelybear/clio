from __future__ import annotations

from clio.cut import parse_time_range
from clio.cut_snap import (
    SNAP_MAX_DISTANCE_SEC,
    SnapBoundaries,
    _format_time,
    snap_plan_ranges,
    snap_range,
)


def test_snap_range_prefers_shot_start_and_sentence_end():
    result = snap_range(
        0.4,
        20.5,
        SnapBoundaries(shots=(0.0, 10.0, 20.0), sentence_ends=(9.2, 20.8)),
    )

    assert result.start == 0.0
    assert result.end == 20.8
    assert result.start_snapped is True
    assert result.end_snapped is True


def test_snap_range_leaves_distant_endpoints_unchanged():
    result = snap_range(4.0, 16.0, SnapBoundaries(shots=(0.0, 20.0)))

    assert result.start == 4.0
    assert result.end == 16.0
    assert result.start_snapped is False
    assert result.end_snapped is False


def test_snap_range_rejects_adjustment_that_makes_clip_too_short():
    result = snap_range(9.7, 10.1, SnapBoundaries(shots=(9.9, 10.2)))

    assert result.start == 9.7
    assert result.end == 10.1


def test_snap_plan_ranges_uses_transcript_offset_and_updates_timeline():
    plan = {
        "sequence": [
            {"index": "001", "use_timeline": "00:00.3-00:10.2"},
            {"index": "002", "use_timeline": "00:00-00:10"},
        ]
    }
    clips = [
        {
            "index": "001",
            "match_stem": "A",
            "segment_offset_sec": 30.0,
            "timeline": [{"start": "00:00", "end": "00:10"}],
        }
    ]
    transcripts = {
        "a": {
            "segments": [
                {"start": 30.0, "end": 40.4, "text": "第一句。"},
            ]
        }
    }

    changed = snap_plan_ranges(plan, clips, transcripts)

    assert changed == 1
    assert plan["sequence"][0]["use_timeline"] == "00:00-00:10.4"
    assert plan["sequence"][1]["use_timeline"] == "00:00-00:10"


def test_snap_plan_ranges_ignores_invalid_or_missing_boundaries():
    plan = {"sequence": [{"index": "001", "use_timeline": "invalid"}]}
    clips = [{"index": "001", "timeline": [{"start": "bad", "end": "bad"}]}]

    assert snap_plan_ranges(plan, clips, {}) == 0
    assert plan["sequence"][0]["use_timeline"] == "invalid"


def test_snap_max_distance_is_one_second():
    assert SNAP_MAX_DISTANCE_SEC == 1.0


def test_snap_range_discards_candidates_inside_speech():
    boundaries = SnapBoundaries(
        shots=(0.0, 5.0, 12.0),
        sentence_ends=(8.0,),
        speech=((4.0, 8.0),),
    )

    # The 5s shot cut lies inside speech and must not be used as an end point.
    result = snap_range(3.6, 5.3, boundaries)
    assert result.end == 5.3
    assert result.end_snapped is False

    # A completed sentence boundary is a valid cut even when speech just ended.
    result = snap_range(5.6, 7.7, boundaries)
    assert result.end == 8.0
    assert result.end_snapped is True


def test_snap_range_rejects_moves_into_a_different_shot():
    boundaries = SnapBoundaries(shots=(0.0, 5.0, 12.0))

    result = snap_range(4.2, 9.0, boundaries)

    assert result.start == 4.2
    assert result.start_snapped is False


def test_snap_plan_ranges_preserves_speech_and_same_source_order():
    plan = {
        "sequence": [
            {"index": "001", "use_timeline": "00:03.6-00:05.3"},
            {"index": "001", "use_timeline": "00:05.6-00:08.3"},
        ]
    }
    clips = [
        {
            "index": "001",
            "match_stem": "a",
            "timeline": [
                {"start": "00:00", "end": "00:05"},
                {"start": "00:05", "end": "00:12"},
            ],
        }
    ]
    transcripts = {
        "a": {"segments": [{"start": 4.0, "end": 8.0, "text": "海边聊天。"}]},
    }

    assert snap_plan_ranges(plan, clips, transcripts) == 1
    timelines = [segment["use_timeline"] for segment in plan["sequence"]]
    assert timelines == ["00:03.6-00:05.3", "00:05.6-00:08"]

    # No new cut was moved into the speech span, ranges never overlap, and
    # neither segment became shorter than the snap floor.
    ranges = [parse_time_range(value) for value in timelines]
    assert ranges[0][1] == 5.3  # the 5s shot cut sits inside speech and is rejected
    assert ranges[1][1] == 8.0  # a real sentence end is accepted
    assert ranges[0][1] < ranges[1][0]
    assert all(end - start >= 0.5 for start, end in ranges)


def test_snap_plan_ranges_refines_shot_end_before_transition_frame(monkeypatch):
    import clio.scene

    monkeypatch.setattr(clio.scene, "refine_boundary", lambda video, t, **kwargs: 10.0)
    plan = {"sequence": [{"index": "001", "use_timeline": "00:00-00:10.2"}]}
    clips = [
        {
            "index": "001",
            "timeline": [{"start": "00:00", "end": "00:10"}, {"start": "00:10", "end": "00:20"}],
            "_compressed_path": "clip.mp4",
        }
    ]

    changed = snap_plan_ranges(
        plan,
        clips,
        {},
        video_paths={"1": "clip.mp4"},
        frame_duration_sec=1 / 30,
    )

    assert changed == 1
    start, end = parse_time_range(plan["sequence"][0]["use_timeline"])
    assert start == 0.0
    assert end < 10.0


def test_format_time_keeps_milliseconds_only_when_needed():
    assert _format_time(65.25) == "01:05.25"
    assert _format_time(3661.0) == "01:01:01"
