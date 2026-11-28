from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from clio.ai.base import StructuredOutput


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AnalysisTimelineItem(_StrictModel):
    start: str
    end: str
    description: str
    score: int | None = Field(default=None, ge=1, le=5)
    camera: Literal["fixed", "handheld", "pan", "zoom", "follow"] | None = None
    quality: Literal["ok", "shaky", "dark", "blocked"] | None = None
    shot_size: Literal["extreme_wide", "wide", "medium", "close_up", "extreme_close_up"] | None = None
    camera_direction: Literal["static", "left", "right", "forward", "backward", "up", "down", "orbit"] | None = None
    first_frame: str | None = None
    last_frame: str | None = None
    energy: int | None = Field(default=None, ge=1, le=5)
    audio: str | None = None
    tags: list[str] = Field(default_factory=list)


class AnalysisKeyMoment(_StrictModel):
    start: str
    end: str
    title: str
    why: str
    score: int | None = Field(default=None, ge=1, le=5)


class AnalysisHighlight(_StrictModel):
    start: str
    description: str
    reason: str


class VideoAnalysis(_StrictModel):
    title: str
    summary: str
    location: str
    mood: str
    timeline: list[AnalysisTimelineItem]
    key_moments: list[AnalysisKeyMoment] = Field(default_factory=list)
    highlights: list[AnalysisHighlight]
    suggested_use: str
    cover_timestamp: str


class Voiceover(_StrictModel):
    index: str
    title: str
    voiceover: str
    duration_hint_sec: float
    edit_tip: str


class PlanSegment(_StrictModel):
    index: str
    title: str
    reason: str
    use_timeline: str
    voiceover_hint: str
    narrative_beat: str
    transition: str


class VlogPlanShortlist(_StrictModel):
    keep: list[str]
    reason: str


class PlanOutlineBeat(_StrictModel):
    position: int
    narrative_beat: str
    purpose: str
    target_duration_sec: float
    candidate_indices: list[str]


class VlogPlanOutline(_StrictModel):
    day_title: str
    theme: str
    beats: list[PlanOutlineBeat]
    opening_tip: str
    ending_tip: str


class DailyVlogPlan(_StrictModel):
    day_title: str
    theme: str
    total_estimated_sec: float
    sequence: list[PlanSegment]
    opening_tip: str
    ending_tip: str


class PlanReviewIssue(_StrictModel):
    code: str
    message: str
    segment_positions: list[int]


class VlogPlanReview(_StrictModel):
    issues: list[PlanReviewIssue]
    corrected_plan: DailyVlogPlan


class TransitionReviewItem(_StrictModel):
    position: int
    transition: Literal[
        "hard_cut",
        "match_action",
        "b_roll",
        "ambient_audio",
        "dissolve",
    ]
    # Optional micro-adjustments (seconds) applied to the reviewed segment's
    # use_timeline. The caller clamps changes to +/-0.5s.
    start: float | None = None
    end: float | None = None


class TransitionReview(_StrictModel):
    items: list[TransitionReviewItem]


class PlanVoiceoverSegment(_StrictModel):
    position: int
    voiceover: str


class PlanVoiceover(_StrictModel):
    segments: list[PlanVoiceoverSegment]


class EntityConsistencyEntity(_StrictModel):
    canonical_name: str
    kind: str
    aliases: list[str]
    clips: list[str]


class DuplicateSceneClip(_StrictModel):
    index: str
    start: str
    end: str


class DuplicateSceneGroup(_StrictModel):
    canonical_name: str
    clips: list[DuplicateSceneClip]
    reason: str


class EntityConsistency(_StrictModel):
    entities: list[EntityConsistencyEntity]
    duplicate_scenes: list[DuplicateSceneGroup]


class WindowSummary(_StrictModel):
    title: str
    summary: str
    location: str
    mood: str
    suggested_use: str


def _output(name: str, model: type[BaseModel]) -> StructuredOutput:
    schema: dict[str, Any] = model.model_json_schema()
    return StructuredOutput(name=name, schema=schema)


VIDEO_ANALYSIS_OUTPUT = _output("video_analysis", VideoAnalysis)
VOICEOVER_OUTPUT = _output("voiceover", Voiceover)
PLAN_VOICEOVER_OUTPUT = _output("plan_voiceover", PlanVoiceover)
VLOG_PLAN_OUTPUT = _output("vlog_plan", DailyVlogPlan)
VLOG_PLAN_SHORTLIST_OUTPUT = _output("vlog_plan_shortlist", VlogPlanShortlist)
VLOG_PLAN_OUTLINE_OUTPUT = _output("vlog_plan_outline", VlogPlanOutline)
VLOG_PLAN_REVIEW_OUTPUT = _output("vlog_plan_review", VlogPlanReview)
TRANSITION_REVIEW_OUTPUT = _output("transition_review", TransitionReview)
WINDOW_SUMMARY_OUTPUT = _output("window_summary", WindowSummary)
ENTITY_CONSISTENCY_OUTPUT = _output("entity_consistency", EntityConsistency)
JSON_OBJECT_OUTPUT = StructuredOutput(name="json_object")
