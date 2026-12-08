from __future__ import annotations

from clio.production_selection import ProductionSelectionRequest, filter_production_clips


def test_request_normalizes_style_duration_and_score() -> None:
    request = ProductionSelectionRequest.from_dict(
        {"style": "unknown", "target_duration_sec": "90", "min_score": 9, "categories": [" scenic ", "scenic"]}
    )
    assert request.style == "travel_vlog"
    assert request.target_duration_sec == 90.0
    assert request.min_score == 5
    assert request.categories == ("scenic",)


def test_filter_keeps_locked_clips_even_when_filters_exclude_them() -> None:
    clips = [
        {"index": "001", "categories": ["food"], "score": 2, "quality": "ok"},
        {"index": "002", "categories": ["scenic"], "score": 5, "quality": "ok"},
        {"index": "003", "categories": ["food"], "score": 5, "quality": "dark"},
    ]
    request = ProductionSelectionRequest.from_dict(
        {"categories": ["scenic"], "min_score": 4, "exclude_quality": ["dark"], "locked_indices": ["001"]}
    )
    selected, stats = filter_production_clips(clips, request)
    assert [clip["index"] for clip in selected] == ["001", "002"]
    assert stats == {"input": 3, "selected": 2, "locked": 1, "excluded": 0, "filtered": 1}


def test_locked_clip_survives_explicit_exclude() -> None:
    clips = [{"index": "001", "tags": ["scenic"], "score": 5}, {"index": "002", "tags": ["scenic"], "score": 5}]
    request = ProductionSelectionRequest.from_dict({"exclude_indices": ["001"], "locked_indices": ["001"]})
    selected, stats = filter_production_clips(clips, request)
    assert [clip["index"] for clip in selected] == ["001", "002"]
    assert stats["locked"] == 1
