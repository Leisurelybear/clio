"""Tests for bounded planning-input projection."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import MagicMock

from clio.config import AppConfig
from clio.config.models import PlanConfig
from clio.plan_input import (
    build_plan_clips,
    build_plan_shortlist_cards,
    resolve_plan_candidates,
    should_shortlist_plan_clips,
)


def _config(row_limit: int = 8, moment_limit: int = 6, candidate_limit: int = 60) -> AppConfig:
    cfg = MagicMock(spec=AppConfig)
    cfg.plan = PlanConfig(
        max_timeline_rows_per_clip=row_limit,
        max_key_moments_per_clip=moment_limit,
        max_candidate_clips=candidate_limit,
    )
    return cast(AppConfig, cfg)


def _row(start: str, end: str, description: str = "", **extra: Any) -> dict[str, Any]:
    return {"start": start, "end": end, "description": description, **extra}


def test_projection_removes_inline_transcripts_and_unknown_fields() -> None:
    clips = [
        {
            "index": "001",
            "title": "Arrival",
            "source_stem": "GL010683",
            "transcript": "INLINE_SECRET",
            "transcript_segments": [{"start": 0, "end": 1, "text": "SECRET"}],
            "timeline": [
                _row(
                    "00:00",
                    "00:10",
                    transcript_segments=[{"start": 0, "end": 1, "text": "SECRET"}],
                    internal_note="drop me",
                )
            ],
        }
    ]

    projected = build_plan_clips(clips, _config())

    assert "transcript" not in projected[0]
    assert "transcript_segments" not in projected[0]
    assert "transcript_segments" not in projected[0]["timeline"][0]
    assert "internal_note" not in projected[0]["timeline"][0]


def test_projection_removes_internal_media_paths() -> None:
    clips = [
        {
            "index": "001",
            "_original_path": "/private/original.mp4",
            "_compressed_path": "/private/compressed.mp4",
            "timeline": [_row("00:00", "00:10")],
        }
    ]

    projected = build_plan_clips(clips, _config())

    assert "_original_path" not in projected[0]
    assert "_compressed_path" not in projected[0]


def test_timeline_rows_are_bounded_sorted_and_keep_endpoints() -> None:
    rows = [_row(f"00:{second:02d}", f"00:{second + 1:02d}", str(second)) for second in range(20)]

    projected = build_plan_clips([{"index": "001", "timeline": list(reversed(rows))}], _config(row_limit=8))

    timeline = projected[0]["timeline"]
    starts = [row["start"] for row in timeline]
    assert len(timeline) == 8
    assert starts == sorted(starts)
    assert starts[0] == "00:00"
    assert starts[-1] == "00:19"


def test_key_moment_overlap_is_prioritized_over_raw_score() -> None:
    rows = [
        _row(
            f"{index * 10 // 60:02d}:{index * 10 % 60:02d}",
            f"{(index + 1) * 10 // 60:02d}:{(index + 1) * 10 % 60:02d}",
            f"row-{index}",
            score=1,
        )
        for index in range(20)
    ]
    clips = [
        {
            "index": "001",
            "timeline": rows,
            "highlights": [],
            "key_moments": [{**rows[10], "title": "important", "score": 1}],
        }
    ]

    projected = build_plan_clips(clips, _config(row_limit=8))

    descriptions = [row["description"] for row in projected[0]["timeline"]]
    assert len(descriptions) == 8
    assert descriptions[0] == "row-0"
    assert descriptions[-1] == "row-19"
    assert "row-10" in descriptions  # key-moment row wins a bucket over higher raw scores


def test_timeline_score_and_quality_break_middle_ties() -> None:
    rows = [
        _row(
            f"{index * 10 // 60:02d}:{index * 10 % 60:02d}",
            f"{(index + 1) * 10 // 60:02d}:{(index + 1) * 10 % 60:02d}",
            f"row-{index}",
            score=1,
        )
        for index in range(20)
    ]
    rows[10] = _row("01:40", "01:50", "shaky", score=5, quality="shaky")
    rows[11] = _row("01:50", "02:00", "clean", score=5, quality="ok")

    projected = build_plan_clips([{"index": "001", "timeline": rows}], _config(row_limit=8))

    descriptions = [row["description"] for row in projected[0]["timeline"]]
    assert len(descriptions) == 8
    assert descriptions[0] == "row-0"
    assert descriptions[-1] == "row-19"
    assert "clean" in descriptions
    assert "shaky" not in descriptions


def test_moments_are_capped_by_score_then_restored_to_time_order() -> None:
    clip = {
        "index": "001",
        "timeline": [_row("00:00", "01:00")],
        "key_moments": [
            {"start": "00:10", "end": "00:12", "title": "late-high", "score": 5},
            {"start": "00:20", "end": "00:22", "title": "early-low", "score": 2},
            {"start": "00:30", "end": "00:32", "title": "earliest-high", "score": 5},
        ],
    }

    projected = build_plan_clips([clip], _config(moment_limit=2))

    assert [item["title"] for item in projected[0]["key_moments"]] == ["late-high", "earliest-high"]


def test_zero_limits_disable_budgeting() -> None:
    clip = {
        "index": "001",
        "timeline": [_row(f"00:{minute:02d}", f"00:{minute + 1:02d}") for minute in range(1, 10)],
        "key_moments": [
            {"start": f"00:{minute:02d}", "end": f"00:{minute + 1:02d}", "title": str(minute)}
            for minute in range(1, 10)
        ],
    }

    projected = build_plan_clips([clip], _config(row_limit=0, moment_limit=0))

    assert len(projected[0]["timeline"]) == 9
    assert len(projected[0]["key_moments"]) == 9


def test_missing_key_moments_falls_back_to_highlights() -> None:
    clip = {
        "index": "001",
        "timeline": [_row("00:00", "01:00")],
        "highlights": [{"start": "00:10", "end": "00:20", "description": "highlight", "score": 4}],
    }

    projected = build_plan_clips([clip], _config())

    assert projected[0]["key_moments"] == projected[0]["highlights"]
    assert projected[0]["key_moments"][0]["title"] == "highlight"


def test_duration_prefers_collected_duration_then_analyze_windows() -> None:
    explicit = {"index": "001", "duration_sec": 42.5, "timeline": [_row("00:00", "00:10")]}
    windows = {
        "index": "002",
        "timeline": [],
        "analyze_windows": [{"start_sec": 0, "end_sec": 25.5}, {"start_sec": 25.5, "end_sec": 60}],
    }

    projected = build_plan_clips([explicit, windows], _config())

    assert projected[0]["duration_sec"] == 42.5
    assert projected[1]["duration_sec"] == 60.0


def test_duration_falls_back_to_timeline_then_clip_duration() -> None:
    with_timeline = {"index": "001", "timeline": [_row("00:00", "00:12.5")]}
    with_duration = {"index": "002", "duration_sec": "00:42.5", "timeline": []}

    projected = build_plan_clips([with_timeline, with_duration], _config())

    assert projected[0]["duration_sec"] == 12.5
    assert projected[1]["duration_sec"] == 42.5


def test_empty_invalid_reversed_and_zero_duration_rows_are_dropped() -> None:
    clip = {
        "index": "001",
        "timeline": [
            _row("", "00:10"),
            _row("00:20", "00:20"),
            _row("00:40", "00:30"),
            _row("bad", "00:50"),
        ],
    }

    projected = build_plan_clips([clip], _config())

    assert projected[0]["timeline"] == []
    assert projected[0]["duration_sec"] == 0.0


def test_list_and_dict_timestamp_values_do_not_crash() -> None:
    clip = {
        "index": "001",
        "timeline": [
            {"start": [1], "end": [2], "description": "list"},
            {"start": {"value": 1}, "end": {"value": 2}, "description": "dict"},
            _row("00:00", "00:01", "valid"),
        ],
    }

    projected = build_plan_clips([clip], _config())

    assert [row["description"] for row in projected[0]["timeline"]] == ["valid"]


def test_missing_end_uses_one_second_span() -> None:
    projected = build_plan_clips(
        [{"index": "001", "timeline": [{"start": "01:02:03.5", "description": "point"}]}],
        _config(),
    )

    assert projected[0]["timeline"][0] == {
        "start": "01:02:03.5",
        "end": "01:02:04.5",
        "description": "point",
    }


def test_projection_sanitizes_structured_fields() -> None:
    clip = {
        "index": "001",
        "timeline": [
            _row(
                "00:00",
                "00:10",
                score=9,
                camera="drone",
                quality="blurry",
                tags=["  scenic ", "", "scenic", 3],
            )
        ],
    }

    row = build_plan_clips([clip], _config())[0]["timeline"][0]

    assert row["score"] == 5
    assert "camera" not in row
    assert "quality" not in row
    assert row["tags"] == ["scenic"]


def test_projection_is_deterministic_and_does_not_mutate_input() -> None:
    clip = {
        "index": "001",
        "timeline": [_row("00:20", "00:30", "later"), _row("00:00", "00:10", "earlier")],
        "key_moments": [{"start": "00:20", "end": "00:21", "title": "later"}],
    }
    original = {"index": "001", "timeline": list(clip["timeline"]), "key_moments": list(clip["key_moments"])}

    first = build_plan_clips([clip], _config(row_limit=1))
    second = build_plan_clips([clip], _config(row_limit=1))

    assert first == second
    assert clip == original


def _shortlist_clip(index: str, score: int, duration: float, moment_start: str = "00:01") -> dict[str, Any]:
    return {
        "index": index,
        "title": f"title-{index}",
        "summary": f"summary-{index}",
        "location": f"location-{index}",
        "duration_sec": duration,
        "key_moments": [
            {"start": moment_start, "end": "00:02", "title": "one", "score": score},
            {"start": "00:03", "end": "00:04", "title": "two", "score": score - 1},
            {"start": "00:05", "end": "00:06", "title": "three", "score": score - 2},
            {"start": "00:07", "end": "00:08", "title": "four", "score": score - 3},
        ],
        "timeline": [_row("00:00", f"00:{int(duration):02d}")],
    }


def test_shortlist_trigger_respects_threshold_and_zero_disables() -> None:
    clips = [_shortlist_clip(str(i), 3, 10) for i in range(4)]

    assert should_shortlist_plan_clips(clips, _config()) is False
    assert should_shortlist_plan_clips(clips, _config(candidate_limit=0)) is False
    assert should_shortlist_plan_clips(clips, _config(candidate_limit=4)) is False
    assert should_shortlist_plan_clips(clips, _config(candidate_limit=3)) is True


def test_shortlist_cards_only_send_compact_fields_and_three_moments() -> None:
    clip = _shortlist_clip("001", 5, 12)
    clip["timeline"][0]["private"] = "hidden"
    cards = build_plan_shortlist_cards([clip])

    assert cards == [
        {
            "index": "001",
            "title": "title-001",
            "summary": "summary-001",
            "location": "location-001",
            "duration_sec": 12.0,
            "key_moments": clip["key_moments"][:3],
        }
    ]
    assert clip["timeline"][0]["private"] == "hidden"


def test_resolve_plan_candidates_keeps_valid_model_selection_in_source_order() -> None:
    clips = [_shortlist_clip("001", 1, 10), _shortlist_clip("002", 5, 20), _shortlist_clip("003", 3, 30)]

    selected, source = resolve_plan_candidates(clips, ["003", "001"], 2)

    assert [clip["index"] for clip in selected] == ["001", "003"]
    assert source == "model"


def test_resolve_plan_candidates_falls_back_on_invalid_duplicate_empty_and_overflow() -> None:
    clips = [
        _shortlist_clip("001", 3, 10),
        _shortlist_clip("002", 5, 5),
        _shortlist_clip("003", 5, 20),
    ]
    for keep in (["001", "999"], ["001", "001"], [], ["001", "002", "003"], [1]):
        selected, source = resolve_plan_candidates(clips, keep, 2)
        assert [clip["index"] for clip in selected] == ["003", "002"]
        assert source == "fallback"


def test_resolve_plan_candidates_fallback_uses_score_then_duration_then_source_order() -> None:
    clips = [
        _shortlist_clip("001", 4, 10),
        _shortlist_clip("002", 5, 8),
        _shortlist_clip("003", 5, 20),
        _shortlist_clip("004", 0, 100),
    ]

    selected, source = resolve_plan_candidates(clips, ["bad"], 3)

    assert [clip["index"] for clip in selected] == ["003", "002", "001"]
    assert source == "fallback"


def test_resolve_plan_candidates_noop_when_disabled_or_below_threshold() -> None:
    clips = [_shortlist_clip("001", 3, 10)]

    assert resolve_plan_candidates(clips, [], 0) == (clips, "disabled")
    selected, source = resolve_plan_candidates(clips, [], 2)
    assert selected is not clips
    assert selected == clips
    assert source == "not_needed"


def test_resolve_plan_candidates_accepts_exact_limit_and_trims_index_whitespace() -> None:
    clips = [_shortlist_clip("001", 1, 10), _shortlist_clip("002", 2, 20), _shortlist_clip("003", 3, 30)]

    selected, source = resolve_plan_candidates(clips, [" 003 ", "001"], 2)

    assert [clip["index"] for clip in selected] == ["001", "003"]
    assert source == "model"


def test_row_limit_scales_with_duration_and_fifteen_minutes_yields_many_rows() -> None:
    rows = [
        _row(f"{index // 6:02d}:{(index % 6) * 10:02d}", f"{index // 6:02d}:{((index % 6) + 1) * 10:02d}")
        for index in range(90)
    ]
    clip = {"index": "001", "duration_sec": 900, "timeline": rows}

    short = build_plan_clips([{**clip, "duration_sec": 60}], _config(row_limit=8))
    long = build_plan_clips([clip], _config(row_limit=8))

    assert len(short[0]["timeline"]) == 8
    assert len(long[0]["timeline"]) == 30
    assert len(long[0]["timeline"]) > len(short[0]["timeline"]) * 3


def test_projection_keeps_full_timeline_visual_fields() -> None:
    clip = {
        "index": "001",
        "timeline": [
            _row(
                "00:00",
                "00:10",
                "walk",
                shot_size="wide",
                camera_direction="forward",
                first_frame="street corner",
                last_frame="cafe entrance",
                energy=4,
                audio="footsteps",
            )
        ],
    }

    row = build_plan_clips([clip], _config())[0]["timeline"][0]

    assert row["shot_size"] == "wide"
    assert row["camera_direction"] == "forward"
    assert row["first_frame"] == "street corner"
    assert row["last_frame"] == "cafe entrance"
    assert row["energy"] == 4
    assert row["audio"] == "footsteps"
