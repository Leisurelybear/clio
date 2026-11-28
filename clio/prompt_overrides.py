from __future__ import annotations

import string
from pathlib import Path
from typing import Any

from clio.config import AppConfig
from clio.prompts import DEFAULT_MIN_SEGMENT_SEC

PROMPT_PLACEHOLDERS: dict[str, set[str]] = {
    "video_analyze": set(),
    "voiceover": {"index", "title", "summary", "location", "timeline_text", "template", "target_words"},
    "plan_voiceover": {
        "day_title",
        "theme",
        "position",
        "current_segment_json",
        "previous_segment_json",
        "next_segment_json",
        "timeline_text",
        "template",
        "target_words",
        "opening_tip",
        "ending_tip",
    },
    "vlog_plan": {
        "clips_json",
        "max_clips",
        "max_segments",
        "target_duration_sec",
        "example_index",
        "min_segment_sec",
    },
    "vlog_plan_shortlist": {"cards_json", "max_candidates"},
    "plan_outline": {"clips_json", "max_clips", "max_segments", "target_duration_sec", "min_segment_sec"},
    "plan_outline_context": {"outline_json"},
    "transition_review": {"pairs_json"},
    "plan_review": {
        "clips_json",
        "draft_json",
        "validation_issues",
        "max_clips",
        "max_segments",
        "target_duration_sec",
        "min_segment_sec",
    },
    "refine_text": {"existing_json"},
    "refine_text_fix": {"fix_instruction", "existing_json"},
    "window_summary": {"analysis_json"},
    "entity_consistency": {"clips_json"},
    "entity_consistency_context": {"consistency_json"},
    "refine_script": {"analysis_json", "existing_json"},
    "refine_script_fix": {"fix_instruction", "analysis_json", "existing_json"},
    "transcript_context": {"transcripts_json"},
    "analyze_transcript_context": {"transcripts_json"},
}

PROMPT_OPTIONAL_PLACEHOLDERS: dict[str, set[str]] = {
    # Added after custom prompt overrides already existed. Keep these
    # available to new templates without invalidating older ones.
    "vlog_plan": {"max_segments", "min_segment_sec"},
    "plan_outline": {"max_segments", "min_segment_sec"},
    "plan_review": {"max_segments", "min_segment_sec"},
}

PROMPT_ALIASES: dict[str, tuple[str, ...]] = {
    "video_analyze": ("analyze",),
    "voiceover": ("scripts",),
    "vlog_plan": ("plan",),
}


class _PromptFormatError(ValueError):
    pass


def _project_dir(config: AppConfig) -> Path:
    pd = getattr(config, "project_dir", None)
    if isinstance(pd, Path):
        return pd
    template_file = getattr(getattr(config, "script", None), "template_file", None)
    if isinstance(template_file, Path) and template_file.parent.name == "templates":
        return template_file.parent.parent
    if isinstance(template_file, Path):
        return template_file.parent
    return Path.cwd()


def prompt_override_dir(config: AppConfig) -> Path:
    return _project_dir(config) / "templates" / "prompts"


def _used_placeholders(template: str) -> set[str]:
    names: set[str] = set()
    try:
        for _, field_name, _, _ in string.Formatter().parse(template):
            if not field_name:
                continue
            names.add(field_name.split(".", 1)[0].split("[", 1)[0])
    except ValueError as exc:
        raise _PromptFormatError(f"invalid brace syntax: {exc}") from exc
    return names


def validate_prompt_template(prompt_name: str, prompt_template: str, available: set[str] | None = None) -> None:
    available_placeholders = available if available is not None else PROMPT_PLACEHOLDERS.get(prompt_name, set())
    try:
        used = _used_placeholders(prompt_template)
    except _PromptFormatError as exc:
        raise ValueError(f"Prompt '{prompt_name}' has invalid placeholder syntax: {exc}") from exc
    optional = PROMPT_OPTIONAL_PLACEHOLDERS.get(prompt_name, set())
    missing = sorted(available_placeholders - optional - used)
    unknown = sorted(used - available_placeholders)
    if missing:
        fields = ", ".join(f"{{{name}}}" for name in missing)
        raise ValueError(f"Prompt '{prompt_name}' missing required placeholder(s): {fields}")
    if unknown:
        fields = ", ".join(f"{{{name}}}" for name in unknown)
        raise ValueError(f"Prompt '{prompt_name}' has unknown placeholder(s): {fields}")


def resolve_prompt_template(
    prompt_name: str,
    builtin_template: str,
    config: AppConfig,
    *,
    task_prompts: dict[str, str] | None = None,
) -> str:
    if task_prompts:
        for key in (prompt_name, *PROMPT_ALIASES.get(prompt_name, ())):
            runtime = (task_prompts.get(key) or "").strip()
            if runtime:
                return runtime

    override_path = prompt_override_dir(config) / f"{prompt_name}.md"
    if isinstance(override_path, Path) and override_path.is_file():
        from clio.utils import validate_within_root

        root = _project_dir(config)
        try:
            validate_within_root(override_path, root)
        except ValueError:
            return builtin_template
        text = override_path.read_text(encoding="utf-8").strip()
        if text:
            return text
    return builtin_template


def format_prompt_template(prompt_name: str, prompt_template: str, **values: Any) -> str:
    # Custom overrides created before min_segment_sec existed must keep working;
    # only templates that actually use it need (or accept) a value.
    if "{min_segment_sec}" in prompt_template:
        values.setdefault("min_segment_sec", DEFAULT_MIN_SEGMENT_SEC)
    validate_prompt_template(prompt_name, prompt_template, set(values))
    return prompt_template.format(**values)
