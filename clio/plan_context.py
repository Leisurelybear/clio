"""Shared parameter bundle for daily-vlog planning (O-13).

The planning entry points grew 14–20 keyword parameters as features were added
(outline, shortlist, transcripts, consistency, review...).  Keeping those
parameters in one dataclass makes the call signature stable while letting the
implementation split into focused stages.  Existing positional/keyword callers
are unchanged: they are adapted at the public function boundary.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from clio.config import AppConfig


@dataclass
class PlanContext:
    """Inputs shared by the plan task and the AI planning stages."""

    clips: list[dict]
    config: AppConfig
    day_label: str = "day1"
    tracker: Any | None = None
    cancel_event: threading.Event | None = None
    files: list[str] | None = None
    overwrite: bool = False
    confirm_plan_overwrite: bool = False
    confirm_artifact_overwrite: bool = False
    context_override: str | None = None
    filter_by_day: bool | None = None
    task_prompts: dict[str, str] | None = None
    transcripts_map: dict[str, dict] | None = None
    use_transcripts: bool = True
    token_store: Any | None = None
    full_clips: list[dict] | None = None
    entity_consistency: dict | None = None

    @property
    def validation_clips(self) -> list[dict]:
        return self.full_clips if self.full_clips is not None else self.clips

    @classmethod
    def for_task(
        cls,
        config: AppConfig,
        day_label: str = "day1",
        tracker: Any | None = None,
        cancel_event: threading.Event | None = None,
        files: list[str] | None = None,
        overwrite: bool = False,
        confirm_plan_overwrite: bool = False,
        confirm_artifact_overwrite: bool = False,
        context_override: str | None = None,
        filter_by_day: bool | None = None,
        task_prompts: dict[str, str] | None = None,
        clips: list[dict] | None = None,
    ) -> PlanContext:
        """Build a task-level context; clips are filled in after collection."""
        return cls(
            clips=clips or [],
            config=config,
            day_label=day_label,
            tracker=tracker,
            cancel_event=cancel_event,
            files=files,
            overwrite=overwrite,
            confirm_plan_overwrite=confirm_plan_overwrite,
            confirm_artifact_overwrite=confirm_artifact_overwrite,
            context_override=context_override,
            filter_by_day=filter_by_day,
            task_prompts=task_prompts,
        )

    def with_ai_inputs(
        self,
        *,
        clips: list[dict],
        transcripts_map: dict[str, dict] | None = None,
        use_transcripts: bool = True,
        token_store: Any | None = None,
        full_clips: list[dict] | None = None,
        entity_consistency: dict | None = None,
    ) -> PlanContext:
        """Return a context augmented with the AI planning inputs."""
        return PlanContext(
            clips=clips,
            config=self.config,
            day_label=self.day_label,
            tracker=self.tracker,
            cancel_event=self.cancel_event,
            files=self.files,
            overwrite=self.overwrite,
            confirm_plan_overwrite=self.confirm_plan_overwrite,
            confirm_artifact_overwrite=self.confirm_artifact_overwrite,
            context_override=self.context_override,
            filter_by_day=self.filter_by_day,
            task_prompts=self.task_prompts,
            transcripts_map=transcripts_map,
            use_transcripts=use_transcripts,
            token_store=token_store,
            full_clips=full_clips,
            entity_consistency=entity_consistency,
        )
