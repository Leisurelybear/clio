"""User-facing selection and story preferences for production planning."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

DEFAULT_STYLE = "travel_vlog"
SUPPORTED_STYLES = frozenset({"travel_vlog", "scenic_documentary", "city_walk", "food_trip", "short_highlight"})
SUPPORTED_QUALITIES = frozenset({"ok", "shaky", "dark", "blocked"})


def _clean_values(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple, set)):
        return ()
    result: list[str] = []
    for item in value:
        if isinstance(item, str) and (text := item.strip()) and text not in result:
            result.append(text)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ProductionSelectionRequest:
    style: str = DEFAULT_STYLE
    target_duration_sec: float = 180.0
    categories: tuple[str, ...] = ()
    min_score: int | None = None
    exclude_quality: tuple[str, ...] = ()
    include_indices: tuple[str, ...] = ()
    exclude_indices: tuple[str, ...] = ()
    locked_indices: tuple[str, ...] = ()
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Any) -> ProductionSelectionRequest:
        data = raw if isinstance(raw, dict) else {}
        style = str(data.get("style") or DEFAULT_STYLE).strip().lower()
        if style not in SUPPORTED_STYLES:
            style = DEFAULT_STYLE
        try:
            target = float(data.get("target_duration_sec", 180.0))
        except (TypeError, ValueError):
            target = 180.0
        if not math.isfinite(target) or target <= 0:
            target = 180.0
        score = data.get("min_score")
        try:
            min_score = max(1, min(5, int(score))) if score is not None else None
        except (TypeError, ValueError):
            min_score = None
        qualities = tuple(
            value
            for value in (v.lower() for v in _clean_values(data.get("exclude_quality")))
            if value in SUPPORTED_QUALITIES
        )
        known = {
            "style",
            "target_duration_sec",
            "categories",
            "min_score",
            "exclude_quality",
            "include_indices",
            "exclude_indices",
            "locked_indices",
        }
        return cls(
            style=style,
            target_duration_sec=round(target, 3),
            categories=_clean_values(data.get("categories")),
            min_score=min_score,
            exclude_quality=qualities,
            include_indices=_clean_values(data.get("include_indices")),
            exclude_indices=_clean_values(data.get("exclude_indices")),
            locked_indices=_clean_values(data.get("locked_indices")),
            extras={key: value for key, value in data.items() if key not in known},
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "style": self.style,
            "target_duration_sec": self.target_duration_sec,
            "categories": list(self.categories),
            "exclude_quality": list(self.exclude_quality),
            "include_indices": list(self.include_indices),
            "exclude_indices": list(self.exclude_indices),
            "locked_indices": list(self.locked_indices),
        }
        if self.min_score is not None:
            result["min_score"] = self.min_score
        result.update(self.extras)
        return result


def _clip_index(clip: dict[str, Any]) -> str:
    return str(clip.get("index") or "").strip()


def _clip_categories(clip: dict[str, Any]) -> set[str]:
    raw = clip.get("categories") or clip.get("tags") or []
    return (
        {item.strip().lower() for item in raw if isinstance(item, str) and item.strip()}
        if isinstance(raw, list)
        else set()
    )


def _clip_score(clip: dict[str, Any]) -> int | None:
    value = clip.get("score")
    if value is None and isinstance(clip.get("key_moments"), list):
        scores: list[float] = []
        for item in clip["key_moments"]:
            if not isinstance(item, dict):
                continue
            score = item.get("score")
            if isinstance(score, (int, float)):
                scores.append(float(score))
        value = max(scores, default=None)
    try:
        return max(1, min(5, int(round(float(value))))) if value is not None else None
    except (TypeError, ValueError):
        return None


def filter_production_clips(
    clips: list[dict[str, Any]], request: ProductionSelectionRequest
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Filter analyzed clips deterministically while preserving locked clips."""
    include, exclude, locked = set(request.include_indices), set(request.exclude_indices), set(request.locked_indices)
    wanted_categories = {item.lower() for item in request.categories}
    selected: list[dict[str, Any]] = []
    stats = {"input": 0, "selected": 0, "locked": 0, "excluded": 0, "filtered": 0}
    for clip in clips:
        if not isinstance(clip, dict):
            continue
        stats["input"] += 1
        index = _clip_index(clip)
        if index and index in locked:
            selected.append(clip)
            stats["locked"] += 1
            continue
        if index in exclude:
            stats["excluded"] += 1
            continue
        if include and index not in include:
            stats["filtered"] += 1
            continue
        if wanted_categories and not (wanted_categories & _clip_categories(clip)):
            stats["filtered"] += 1
            continue
        quality = str(clip.get("quality") or "").strip().lower()
        if quality and quality in request.exclude_quality:
            stats["filtered"] += 1
            continue
        score = _clip_score(clip)
        if request.min_score is not None and (score is None or score < request.min_score):
            stats["filtered"] += 1
            continue
        selected.append(clip)
    stats["selected"] = len(selected)
    return selected, stats
