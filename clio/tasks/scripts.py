"""Script generation task — generate voiceover scripts from analysis."""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from clio.ai.base import TaskName
from clio.ai.factory import get_task_provider, provider_use
from clio.ai.token_usage import FileTokenUsageStore
from clio.analyze import (
    _call_ai,
    _system_context,
    _task_temperature,
    _usage_meta,
    _wrap_with_context,
    extract_json,
    generate_plan_voiceover,
    generate_voiceover,
)
from clio.artifact_guard import (
    ArtifactOverwriteConfirmationRequired,
    backup_artifacts,
    clear_user_edited,
    is_user_edited,
    read_reusable_artifact,
)
from clio.config import AppConfig
from clio.i18n import t
from clio.log import timed
from clio.processing_state import ProcessingState
from clio.progress import ProgressReporter
from clio.prompt_overrides import format_prompt_template, resolve_prompt_template
from clio.prompts import PLAN_VOICEOVER_PROMPT, PLAN_VOICEOVER_REVIEW_PROMPT, SCRIPT_PROMPT
from clio.resources import find_resource
from clio.schema import add_schema_version
from clio.tasks._helpers import (
    MediaSelection,
    _analysis_source_path,
    _matches_selected_artifact,
    _project_selection_stems,
    _selection_from_files,
    _task_lineage_settings,
)
from clio.utils import plan_day_stem, write_json_atomic, write_text_atomic

_PLAN_VOICEOVER_MAX_CHARS_PER_SEC = 3.5
_PLAN_VOICEOVER_MAX_ISSUES = 20


def _load_script_template(config: AppConfig) -> str:
    path = config.script.template_file
    if path.is_file():
        return path.read_text(encoding="utf-8")
    if path.name == "vlog_template.md":
        default = find_resource("templates/vlog_template.md")
        if default is not None:
            return default.read_text(encoding="utf-8")
    return ""


def _voiceover_lineage_fingerprint(
    config: AppConfig,
    data: dict,
    template: str,
    task_prompts: dict[str, str] | None = None,
    context_override: str | None = None,
) -> str:
    """Fingerprint of everything that can change a cached voiceover script.

    Changing the voiceover prompt (builtin template, override, or runtime task
    prompt) or provider/model invalidates the skip_existing cache so users
    never silently keep a script generated under an older lineage.
    """
    from clio.analyze import _prompt_context_parts
    from clio.prompt_overrides import resolve_prompt_template

    try:
        prompt = resolve_prompt_template("voiceover", SCRIPT_PROMPT, config, task_prompts=task_prompts)
    except (OSError, UnicodeError):
        prompt = SCRIPT_PROMPT
    payload = json.dumps(
        {
            "task": _task_lineage_settings(config, "voiceover"),
            "prompt": prompt,
            "template": template,
            "target_words": getattr(config.script, "target_words", 80),
            "context": _prompt_context_parts(config, context_override),
            "analysis": data,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _voiceover_output_paths(json_file: Path, config: AppConfig) -> tuple[Path, Path]:
    return (
        config.scripts_dir / f"{json_file.stem}_voiceover.json",
        config.scripts_dir / f"{json_file.stem}_voiceover.md",
    )


def _artifact_snapshot(paths: Sequence[Path]) -> dict[Path, bytes]:
    """Remember artifact bytes before the AI call so a later save is visible."""
    snapshot: dict[Path, bytes] = {}
    for path in paths:
        try:
            snapshot[path] = path.read_bytes()
        except OSError:
            continue
    return snapshot


def _guard_late_user_edit(paths: Sequence[Path], snapshot: dict[Path, bytes]) -> list[Path]:
    """Re-read artifacts before writing and preserve saves made during generation.

    An edit that predates the AI call keeps the existing overwrite contract;
    a new or changed edit is backed up and returned so the caller skips the
    replacement and notifies the user.
    """
    edited: list[Path] = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            raw = path.read_bytes()
            data = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not is_user_edited(data) or snapshot.get(path) == raw:
            continue
        edited.append(path)
    if not edited:
        return edited
    backups: list[Path] = []
    for path in edited:
        backups.append(path)
        companion = path.with_suffix(".md")
        if companion.is_file() and companion not in backups:
            backups.append(companion)
    backup_artifacts(backups)
    print(t("task.artifact.late_user_edit_preserved", {"items": ", ".join(p.name for p in edited)}))
    return edited


def _voiceover_needs_overwrite(
    json_file: Path,
    config: AppConfig,
    template: str,
    *,
    overwrite: bool,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
) -> bool:
    """Return whether this input would regenerate a protected voiceover."""
    out, _ = _voiceover_output_paths(json_file, config)
    if not out.is_file():
        return False
    try:
        data = json.loads(json_file.read_text(encoding="utf-8"))
        existing = json.loads(out.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError):
        return True
    if not isinstance(data, dict) or not isinstance(existing, dict):
        return True
    if overwrite or not config.analyze.skip_existing:
        return is_user_edited(existing)
    data["index"] = data.get("index", json_file.stem[:3])
    current = _voiceover_lineage_fingerprint(config, data, template, task_prompts, context_override)
    if existing.get("_lineage") is None:
        return False
    return is_user_edited(existing) and existing.get("_lineage") != current


def voiceover_artifact_overwrite_required(
    config: AppConfig,
    files: list[str] | None = None,
    *,
    single_file: Path | None = None,
    overwrite: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
) -> list[Path]:
    """Return existing voiceover artifacts that this run would replace."""
    # Use the same selected-input resolver as the run itself: an analysis for a
    # video removed from videos.json must not ask for overwrite confirmation.
    input_files = _resolve_script_input_files(config, single_file, files)
    template = _load_script_template(config)
    risky: list[Path] = []
    for json_file in input_files:
        json_file = Path(json_file)
        if not _voiceover_needs_overwrite(
            json_file,
            config,
            template,
            overwrite=overwrite,
            context_override=context_override,
            task_prompts=task_prompts,
        ):
            continue
        out, md_out = _voiceover_output_paths(json_file, config)
        risky.extend(path for path in (out, md_out) if path.is_file())
    return risky


def _process_one_script(
    json_file: Path,
    config: AppConfig,
    template: str,
    token_store: FileTokenUsageStore,
    cancel_event: threading.Event | None,
    overwrite: bool,
    state: ProcessingState,
    tracker: ProgressReporter | None,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
    confirm_artifact_overwrite: bool = False,
) -> bool | str:
    """Process a single voiceover script. Returns True (ok), False (skipped), or error string."""
    if cancel_event and cancel_event.is_set():
        return "cancelled"

    data = json.loads(json_file.read_text(encoding="utf-8"))
    data["index"] = data.get("index", json_file.stem[:3])
    source_path = _analysis_source_path(data, json_file)
    orig_stem = source_path.stem
    out, md_out = _voiceover_output_paths(json_file, config)
    if not overwrite and config.analyze.skip_existing and out.exists():
        current = _voiceover_lineage_fingerprint(config, data, template, task_prompts, context_override)
        existing = read_reusable_artifact(out, current, allow_legacy=True)
        if isinstance(existing, dict):
            if existing.get("_lineage") == current:
                state.mark(source_path, "voiceover", "skipped")
                if tracker:
                    tracker.next(message=t("task.scripts.skip_next", {"name": json_file.stem}))
                    tracker.log(t("task.scripts.skip_exists_log", {"name": json_file.stem}))
                return False
            if existing.get("_lineage") is None:
                # Legacy cache without lineage: accept it (best effort) by
                # stamping a fresh marker so only input/prompt changes skip.
                existing["_lineage"] = current
                write_json_atomic(out, existing)
                state.mark(source_path, "voiceover", "skipped")
                if tracker:
                    tracker.next(message=t("task.scripts.skip_next", {"name": json_file.stem}))
                    tracker.log(t("task.scripts.skip_exists_log", {"name": json_file.stem}))
                return False
            # Mismatched provider/prompt: regenerate below.

    protected_overwrite = _voiceover_needs_overwrite(
        json_file,
        config,
        template,
        overwrite=overwrite,
        context_override=context_override,
        task_prompts=task_prompts,
    )
    if protected_overwrite and not confirm_artifact_overwrite:
        raise ArtifactOverwriteConfirmationRequired(
            t("task.artifact.overwrite_confirmation_required", {"items": out.name}),
            [out, md_out],
        )

    if tracker:
        tracker.next(message=t("task.scripts.next", {"name": json_file.stem}))
    artifact_snapshot = _artifact_snapshot([out, md_out])
    script = generate_voiceover(
        data,
        template,
        config,
        token_store=token_store,
        cancel_event=cancel_event,
        context_override=context_override,
        task_prompts=task_prompts,
    )
    if cancel_event and cancel_event.is_set():
        return "cancelled"
    if _guard_late_user_edit([out, md_out], artifact_snapshot):
        state.mark(source_path, "voiceover", "skipped")
        if tracker:
            tracker.log(t("task.artifact.late_user_edit_preserved", {"items": out.name}))
        return False
    add_schema_version(script)
    clear_user_edited(script)
    script["_lineage"] = _voiceover_lineage_fingerprint(config, data, template, task_prompts, context_override)
    if protected_overwrite:
        backup_artifacts([out, md_out])
    write_json_atomic(out, script)
    state.mark(source_path, "voiceover", "done")
    if tracker:
        tracker.log(t("task.scripts.done_log", {"name": orig_stem}))

    md_content = (
        t("md.script_header", {"title": script.get("title", json_file.stem)})
        + "\n\n"
        + f"{script.get('voiceover', '')}\n\n"
        + t("md.edit_tip", {"tip": script.get("edit_tip", "")})
        + "\n"
    )
    write_text_atomic(md_out, md_content)
    print(f"  -> {md_out.name}")
    return True


def run_generate_scripts(
    config: AppConfig,
    tracker: ProgressReporter | None = None,
    single_file: Path | None = None,
    cancel_event: threading.Event | None = None,
    files: list[str] | None = None,
    overwrite: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
    confirm_artifact_overwrite: bool = False,
    **kwargs: Any,
) -> None:
    config.scripts_dir.mkdir(parents=True, exist_ok=True)
    token_store = FileTokenUsageStore(str(config.paths.output_dir))
    state = ProcessingState(config.paths.output_dir)
    template = _load_script_template(config)

    input_files = _resolve_script_input_files(config, single_file, files)
    if not input_files:
        return
    risky_artifacts = voiceover_artifact_overwrite_required(
        config,
        files,
        single_file=single_file,
        overwrite=overwrite,
        context_override=context_override,
        task_prompts=task_prompts,
    )
    if risky_artifacts and not confirm_artifact_overwrite:
        names = ", ".join(path.name for path in risky_artifacts)
        raise ArtifactOverwriteConfirmationRequired(
            t("task.artifact.overwrite_confirmation_required", {"items": names}),
            risky_artifacts,
        )
    if tracker:
        tracker.update(
            phase="voiceover",
            total=len(input_files),
            current=0,
            message=t("task.scripts.phase_title", {"count": len(input_files)}),
        )

    max_workers = config.analyze.max_workers
    with timed(t("task.scripts.timed_label", {"count": len(input_files), "workers": max_workers})):
        if max_workers <= 1:
            failures = _run_scripts_sequential(
                input_files,
                config=config,
                template=template,
                token_store=token_store,
                state=state,
                tracker=tracker,
                cancel_event=cancel_event,
                overwrite=overwrite,
                context_override=context_override,
                task_prompts=task_prompts,
                confirm_artifact_overwrite=confirm_artifact_overwrite,
            )
        else:
            failures = _run_scripts_parallel(
                input_files,
                max_workers=max_workers,
                config=config,
                template=template,
                token_store=token_store,
                state=state,
                tracker=tracker,
                cancel_event=cancel_event,
                overwrite=overwrite,
                context_override=context_override,
                task_prompts=task_prompts,
                confirm_artifact_overwrite=confirm_artifact_overwrite,
            )
    if failures:
        raise RuntimeError(t("task.scripts.incomplete", {"count": failures}))


def voiceover_analysis_inputs(
    config: AppConfig,
    *,
    single_file: Path | None = None,
    files: list[str] | None = None,
) -> list[Path]:
    """Analysis JSONs the voiceover task will actually see for this run.

    Both the runtime and the pre-run preview call this resolver. Project
    ``videos.json`` is an allowlist, so an analysis left behind for a removed
    video is excluded from counts, estimates and overwrite confirmations.
    """
    input_files = [Path(single_file)] if single_file else sorted(config.texts_dir.glob("*.json"))
    selected: MediaSelection | None
    if files is not None:
        selected = _selection_from_files(files)
    elif single_file is None:
        selected = _project_selection_stems(config)
    else:
        selected = None
    # An empty selection means "not selected yet", not "nothing may run";
    # discovery code treats it the same way to keep legacy projects usable.
    if selected is not None and not len(selected):
        selected = None
    if selected is not None:
        input_files = [f for f in input_files if _matches_selected_artifact(f, selected)]
    return input_files


def _resolve_script_input_files(
    config: AppConfig,
    single_file: Path | None,
    files: list[str] | None,
) -> list[Path]:
    return voiceover_analysis_inputs(config, single_file=single_file, files=files)


def _run_scripts_sequential(
    input_files: list[Path],
    *,
    config: AppConfig,
    template: str,
    token_store: FileTokenUsageStore,
    state: ProcessingState,
    tracker: ProgressReporter | None,
    cancel_event: threading.Event | None,
    overwrite: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    confirm_artifact_overwrite: bool,
) -> int:
    error_count = 0
    for json_file in input_files:
        if cancel_event and cancel_event.is_set():
            print(t("task.scripts.cancelled"))
            break
        print(t("task.scripts.start", {"name": json_file.stem}))
        t0 = time.monotonic()
        try:
            result = _process_one_script(
                json_file,
                config,
                template,
                token_store,
                cancel_event,
                overwrite,
                state,
                tracker,
                context_override,
                task_prompts,
                confirm_artifact_overwrite,
            )
        except Exception as e:  # noqa: BLE001 - isolate one failed script without aborting the batch
            print(t("task.scripts.error", {"name": json_file.stem, "detail": e}))
            error_count += 1
            continue
        elapsed = time.monotonic() - t0
        if isinstance(result, str) and result == "cancelled":
            break
        if isinstance(result, str):
            print(t("task.scripts.error", {"name": json_file.stem, "detail": result}))
            error_count += 1
        elif result is True:
            print(f"  ✓ {elapsed:.1f}s")
    if error_count:
        print(t("task.scripts.error_summary", {"count": error_count}))
    return error_count


def _run_scripts_parallel(
    input_files: list[Path],
    *,
    max_workers: int,
    config: AppConfig,
    template: str,
    token_store: FileTokenUsageStore,
    state: ProcessingState,
    tracker: ProgressReporter | None,
    cancel_event: threading.Event | None,
    overwrite: bool,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    confirm_artifact_overwrite: bool,
) -> int:
    error_count = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        for json_file in input_files:
            if cancel_event and cancel_event.is_set():
                print(t("task.scripts.cancel_submit"))
                break
            future = pool.submit(
                _process_one_script,
                json_file,
                config,
                template,
                token_store,
                cancel_event,
                overwrite,
                state,
                tracker,
                context_override,
                task_prompts,
                confirm_artifact_overwrite,
            )
            futures[future] = json_file

        for future in as_completed(futures):
            json_file = futures[future]
            try:
                result = future.result()
                if isinstance(result, str) and result == "cancelled":
                    print(t("task.scripts.cancel_parallel"))
                    break
                if isinstance(result, str):
                    print(t("task.scripts.error", {"name": json_file.stem, "detail": result}))
                    error_count += 1
            except Exception as e:  # noqa: BLE001 - isolate one failed script without aborting the batch
                print(t("task.scripts.error", {"name": json_file.stem, "detail": e}))
                error_count += 1

        if cancel_event and cancel_event.is_set():
            print(t("task.scripts.cancel_pending"))
            for pending in futures:
                if not pending.done():
                    pending.cancel()
    if error_count:
        print(t("task.scripts.error_summary", {"count": error_count}))
    return error_count


def _plan_voiceover_output_paths(config: AppConfig, day_label: str) -> tuple[Path, Path]:
    safe_day = plan_day_stem(day_label)
    return (
        config.scripts_dir / f"{safe_day}_plan_voiceover.json",
        config.scripts_dir / f"{safe_day}_plan_voiceover.md",
    )


def _index_key(value: Any) -> str:
    try:
        return str(int(str(value).strip()))
    except (TypeError, ValueError):
        return str(value or "").strip().lower()


def _load_plan_voiceover_inputs(
    config: AppConfig,
    plan: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    source_inputs = plan.get("source_inputs", [])
    source_by_index: dict[str, dict[str, Any]] = {}
    if isinstance(source_inputs, list):
        for source in source_inputs:
            if isinstance(source, dict):
                source_by_index[_index_key(source.get("index"))] = source

    analyses: dict[str, dict[str, Any]] = {}
    if config.texts_dir.is_dir():
        for analysis_file in sorted(config.texts_dir.glob("*.json")):
            try:
                data = json.loads(analysis_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeError):
                continue
            if not isinstance(data, dict):
                continue
            raw_index = data.get("index")
            if raw_index is None:
                prefix = analysis_file.stem.split("_", 1)[0]
                raw_index = prefix if prefix.isdigit() else analysis_file.stem
            analyses[_index_key(raw_index)] = data

    transcripts: dict[str, dict[str, Any]] = {}
    if config.transcripts_dir.is_dir():
        for transcript_file in sorted(config.transcripts_dir.glob("*_transcript.json")):
            try:
                data = json.loads(transcript_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError, UnicodeError):
                continue
            if not isinstance(data, dict):
                continue
            file_stem = transcript_file.stem.removesuffix("_transcript")
            transcripts[file_stem.lower()] = data
            source_stem = str(data.get("source_stem") or "").strip()
            if source_stem:
                transcripts[source_stem.lower()] = data
                if "_" in source_stem:
                    transcripts[source_stem.split("_", 1)[1].lower()] = data

    lineage_inputs: list[dict[str, Any]] = []
    sequence = plan.get("sequence", [])
    if isinstance(sequence, list):
        for segment in sequence:
            if not isinstance(segment, dict):
                continue
            key = _index_key(segment.get("index"))
            lineage_inputs.append(
                {
                    "source": source_by_index.get(key, {}),
                    "analysis": analyses.get(key, {}),
                }
            )
    return analyses, transcripts, lineage_inputs


def _plan_voiceover_lineage_fingerprint(
    config: AppConfig,
    plan: dict[str, Any],
    lineage_inputs: list[dict[str, Any]],
    template: str,
    task_prompts: dict[str, str] | None = None,
    context_override: str | None = None,
) -> str:
    """Fingerprint all inputs that can change a daily plan voiceover."""
    from clio.analyze import _prompt_context_parts
    from clio.prompt_overrides import resolve_prompt_template

    try:
        prompt = resolve_prompt_template("plan_voiceover", PLAN_VOICEOVER_PROMPT, config, task_prompts=task_prompts)
    except (OSError, UnicodeError):
        prompt = PLAN_VOICEOVER_PROMPT
    payload = json.dumps(
        {
            "task": _task_lineage_settings(config, "voiceover"),
            "prompt": prompt,
            "plan": plan,
            "analysis_inputs": lineage_inputs,
            "template": template,
            "target_words": getattr(config.script, "target_words", 80),
            "context": _prompt_context_parts(config, context_override),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _plan_voiceover_needs_overwrite(
    config: AppConfig,
    plan: dict[str, Any],
    day_label: str,
    template: str,
    lineage_inputs: list[dict[str, Any]],
    *,
    overwrite: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
) -> bool:
    out_json, out_md = _plan_voiceover_output_paths(config, day_label)
    if not out_json.is_file():
        return False
    try:
        existing = json.loads(out_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError):
        return True
    if not isinstance(existing, dict):
        return True
    edited = is_user_edited(existing)
    if overwrite or not config.analyze.skip_existing:
        return edited
    if not out_md.is_file():
        return edited
    current = _plan_voiceover_lineage_fingerprint(
        config, plan, lineage_inputs, template, task_prompts, context_override
    )
    return edited and existing.get("_lineage") != current


def plan_voiceover_artifact_overwrite_required(
    config: AppConfig,
    day_label: str,
    *,
    overwrite: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
) -> list[Path]:
    """Return daily voiceover artifacts that would replace user edits."""
    safe_day = plan_day_stem(day_label)
    plan_json = config.plans_dir / f"{safe_day}_plan.json"
    if not plan_json.is_file():
        return []
    try:
        plan = json.loads(plan_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError):
        return []
    if not isinstance(plan, dict):
        return []
    _, _, lineage_inputs = _load_plan_voiceover_inputs(config, plan)
    template = _load_script_template(config)
    if not _plan_voiceover_needs_overwrite(
        config,
        plan,
        day_label,
        template,
        lineage_inputs,
        overwrite=overwrite,
        context_override=context_override,
        task_prompts=task_prompts,
    ):
        return []
    out_json, out_md = _plan_voiceover_output_paths(config, day_label)
    return [path for path in (out_json, out_md) if path.is_file()]


def run_generate_plan_voiceovers(
    config: AppConfig,
    day_label: str = "day1",
    tracker: ProgressReporter | None = None,
    cancel_event: threading.Event | None = None,
    files: list[str] | None = None,
    overwrite: bool = False,
    context_override: str | None = None,
    task_prompts: dict[str, str] | None = None,
    confirm_artifact_overwrite: bool = False,
    **kwargs: Any,
) -> dict[str, Any] | None:
    """Generate one voiceover artifact for every segment in a daily plan."""
    del files, kwargs
    config.scripts_dir.mkdir(parents=True, exist_ok=True)
    loaded = _load_plan_voiceover_plan(config, day_label)
    if loaded is None:
        return None
    plan, out_json, out_md = loaded
    sequence = plan.get("sequence", [])
    if not isinstance(sequence, list) or not sequence:
        print(t("task.plan_voiceover.no_segments", {"day": day_label}))
        return None

    analyses, transcripts, lineage_inputs = _load_plan_voiceover_inputs(config, plan)
    template = _load_script_template(config)
    current_lineage = _plan_voiceover_lineage_fingerprint(
        config, plan, lineage_inputs, template, task_prompts, context_override
    )
    source_inputs = _plan_voiceover_source_inputs(plan)
    state_stems = _plan_voiceover_state_stems(source_inputs)
    skipped = _skip_plan_voiceover_if_unchanged(
        config,
        day_label,
        out_json,
        out_md,
        current_lineage,
        state_stems,
        overwrite=overwrite,
    )
    if skipped is not None:
        return skipped

    protected_overwrite = _plan_voiceover_needs_overwrite(
        config,
        plan,
        day_label,
        template,
        lineage_inputs,
        overwrite=overwrite,
        context_override=context_override,
        task_prompts=task_prompts,
    )
    if protected_overwrite and not confirm_artifact_overwrite:
        raise ArtifactOverwriteConfirmationRequired(
            t("task.artifact.overwrite_confirmation_required", {"items": out_json.name}),
            [path for path in (out_json, out_md) if path.is_file()],
        )

    source_by_index = {_index_key(source.get("index")): source for source in source_inputs}
    artifact_snapshot = _artifact_snapshot([out_json, out_md])
    result_segments = _generate_plan_voiceover_segments(
        plan,
        sequence,
        day_label,
        config,
        template,
        analyses,
        transcripts,
        source_by_index,
        tracker,
        cancel_event,
        context_override,
        task_prompts,
    )
    if result_segments is None:
        return None
    if _guard_late_user_edit([out_json, out_md], artifact_snapshot):
        state = ProcessingState(config.paths.output_dir)
        for stem in state_stems:
            state.mark(stem, "voiceover", "skipped")
        return None

    review = _check_plan_voiceover(
        config, plan, result_segments, day_label, context_override, task_prompts, cancel_event
    )
    result: dict[str, Any] = {
        "_schema_version": 2,
        "_lineage": current_lineage,
        "day_label": day_label,
        "segments": result_segments,
        "review": review,
    }
    if protected_overwrite:
        backup_artifacts([out_json, out_md])
    _write_plan_voiceover_artifacts(
        config,
        plan,
        day_label,
        result,
        out_json,
        out_md,
        state_stems,
        tracker,
    )
    print(f"  -> {out_json.name}")
    print(f"  -> {out_md.name}")
    return result


def _load_plan_voiceover_plan(
    config: AppConfig,
    day_label: str,
) -> tuple[dict[str, Any], Path, Path] | None:
    safe_day = plan_day_stem(day_label)
    plan_json = config.plans_dir / f"{safe_day}_plan.json"
    out_json, out_md = _plan_voiceover_output_paths(config, day_label)
    if not plan_json.is_file():
        print(t("task.plan_voiceover.no_plan", {"day": day_label, "path": plan_json.name}))
        return None
    try:
        plan = json.loads(plan_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        raise RuntimeError(t("task.plan_voiceover.plan_unreadable", {"day": day_label, "detail": exc})) from exc
    if not isinstance(plan, dict):
        raise RuntimeError(t("task.plan_voiceover.plan_unreadable", {"day": day_label, "detail": "not an object"}))
    return plan, out_json, out_md


def _plan_voiceover_source_inputs(plan: dict[str, Any]) -> list[dict[str, Any]]:
    source_inputs = plan.get("source_inputs", [])
    if not isinstance(source_inputs, list):
        return []
    return [source for source in source_inputs if isinstance(source, dict)]


def _plan_voiceover_state_stems(source_inputs: list[dict[str, Any]]) -> set[str]:
    stems: set[str] = set()
    for source in source_inputs:
        stem = str(source.get("source_stem") or "").strip()
        if stem:
            stems.add(stem)
    return stems


def _skip_plan_voiceover_if_unchanged(
    config: AppConfig,
    day_label: str,
    out_json: Path,
    out_md: Path,
    current_lineage: str,
    state_stems: set[str],
    *,
    overwrite: bool,
) -> dict[str, Any] | None:
    if overwrite or not config.analyze.skip_existing or not (out_json.is_file() and out_md.is_file()):
        return None
    existing = read_reusable_artifact(out_json, current_lineage)
    if existing is None:
        return None
    state = ProcessingState(config.paths.output_dir)
    for stem in state_stems:
        state.mark(stem, "voiceover", "skipped")
    print(t("task.plan_voiceover.skip_existing", {"day": day_label}))
    return existing


def _generate_plan_voiceover_segments(
    plan: dict[str, Any],
    sequence: list[Any],
    day_label: str,
    config: AppConfig,
    template: str,
    analyses: dict[str, dict[str, Any]],
    transcripts: dict[str, dict[str, Any]],
    source_by_index: dict[str, dict[str, Any]],
    tracker: ProgressReporter | None,
    cancel_event: threading.Event | None,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
) -> list[dict[str, Any]] | None:
    token_store = FileTokenUsageStore(str(config.paths.output_dir))
    result_segments: list[dict[str, Any]] = []
    total = len(sequence)
    if tracker:
        tracker.update(
            phase="voiceover",
            total=total,
            current=0,
            message=t("task.plan_voiceover.progress", {"day": day_label, "current": 0, "total": total}),
        )
    with timed(t("task.plan_voiceover.timed_label", {"day": day_label, "count": total})):
        for position, planned_segment in enumerate(sequence):
            if cancel_event and cancel_event.is_set():
                print(t("task.plan_voiceover.cancelled", {"day": day_label}))
                return None
            if not isinstance(planned_segment, dict):
                raise RuntimeError(t("task.plan_voiceover.invalid_segment", {"position": position}))
            key = _index_key(planned_segment.get("index"))
            clip_data = analyses.get(key)
            if clip_data is None:
                raise RuntimeError(
                    t(
                        "task.plan_voiceover.missing_analysis",
                        {"position": position, "index": planned_segment.get("index", "")},
                    )
                )
            source = source_by_index.get(key, {})
            working_clip, transcript = _plan_voiceover_clip_inputs(clip_data, source, transcripts)
            _update_plan_voiceover_progress(tracker, day_label, position, total)
            print(
                t(
                    "task.plan_voiceover.start_segment",
                    {
                        "day": day_label,
                        "position": position + 1,
                        "total": total,
                        "title": planned_segment.get("title", ""),
                    },
                )
            )
            result_segments.append(
                generate_plan_voiceover(
                    plan,
                    working_clip,
                    position,
                    template,
                    config,
                    transcript=transcript,
                    token_store=token_store,
                    cancel_event=cancel_event,
                    context_override=context_override,
                    task_prompts=task_prompts,
                    day_label=day_label,
                )
            )
            if tracker:
                tracker.next(
                    message=t(
                        "task.plan_voiceover.segment_done",
                        {"position": position + 1, "total": total},
                    )
                )
    return result_segments


def _plan_voiceover_speed_issues(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flag segments whose non-space character rate exceeds the speaking limit."""
    issues: list[dict[str, Any]] = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        text = str(segment.get("voiceover") or "")
        raw_duration = segment.get("duration_sec")
        if raw_duration is None:
            continue
        try:
            duration_sec = float(raw_duration)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(duration_sec) or duration_sec <= 0:
            continue
        char_count = sum(1 for char in text if not char.isspace())
        if not char_count:
            continue
        ratio = char_count / duration_sec
        if ratio <= _PLAN_VOICEOVER_MAX_CHARS_PER_SEC:
            continue
        issues.append(
            {
                "source": "speed",
                "code": "fast_voiceover",
                "position": segment.get("position"),
                "index": segment.get("index", ""),
                "title": segment.get("title", ""),
                "char_count": char_count,
                "duration_sec": round(duration_sec, 2),
                "chars_per_sec": round(ratio, 2),
                "message": t(
                    "task.plan_voiceover.review_speed",
                    {
                        "position": segment.get("position", ""),
                        "chars": char_count,
                        "duration": f"{duration_sec:.1f}",
                        "ratio": f"{ratio:.1f}",
                    },
                ),
            }
        )
    return issues


def _normalize_plan_voiceover_ai_issues(payload: Any, segment_count: int) -> list[dict[str, Any]]:
    """Accept either an issue list or an object with an ``issues`` list."""
    raw = payload.get("issues") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        return []
    issues: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            message = item.strip()
            position = None
            code = "ai_issue"
        elif isinstance(item, dict):
            message = str(item.get("message") or "").strip()
            code = str(item.get("code") or "ai_issue").strip()[:40] or "ai_issue"
            position = item.get("position")
            if isinstance(position, bool) or not isinstance(position, (int, float)):
                position = None
            else:
                position = int(position)
                if not 0 <= position < segment_count:
                    position = None
        else:
            continue
        if not message:
            continue
        issues.append({"source": "ai", "code": code, "position": position, "message": message[:500]})
        if len(issues) >= _PLAN_VOICEOVER_MAX_ISSUES:
            break
    return issues


def _plan_voiceover_ai_issues(
    config: AppConfig,
    plan: dict[str, Any],
    segments: list[dict[str, Any]],
    speed_issues: list[dict[str, Any]],
    day_label: str,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    cancel_event: threading.Event | None,
    token_store: FileTokenUsageStore,
) -> list[dict[str, Any]]:
    """One advisory AI pass that returns issues only, never rewritten text."""
    try:
        template = resolve_prompt_template(
            "plan_voiceover_review", PLAN_VOICEOVER_REVIEW_PROMPT, config, task_prompts=task_prompts
        )
        base = format_prompt_template(
            "plan_voiceover_review",
            template,
            day_label=day_label,
            plan_json=json.dumps(
                {
                    "day_title": plan.get("day_title", day_label),
                    "theme": plan.get("theme", ""),
                    "sequence": plan.get("sequence", []),
                },
                ensure_ascii=False,
            ),
            segments_json=json.dumps(segments, ensure_ascii=False, default=str),
            speed_issues_json=json.dumps(speed_issues, ensure_ascii=False, default=str),
        )
        system = _system_context(config)
        prompt = _wrap_with_context(base, config, context_override=context_override, include_spec=False)
        provider, model = get_task_provider(config, TaskName.REFINE_TEXT)
        with provider_use(provider, acquire=lambda: get_task_provider(config, TaskName.REFINE_TEXT)[0]) as provider:
            text = _call_ai(
                t("analyze.label.plan_voiceover"),
                provider.provider_id,
                model,
                prompt,
                lambda: provider.generate_text(
                    prompt,
                    model,
                    cancel_event=cancel_event,
                    temperature=_task_temperature(config, TaskName.REFINE_TEXT),
                    system=system,
                ),
                token_store=token_store,
                task_name=TaskName.REFINE_TEXT,
                cancel_event=cancel_event,
                system_message=system,
                **_usage_meta(config, TaskName.REFINE_TEXT),
            )
        return _normalize_plan_voiceover_ai_issues(extract_json(text), len(segments))
    except Exception as exc:  # noqa: BLE001 - review is advisory and must not lose generated scripts
        print(t("task.plan_voiceover.review_ai_failed", {"detail": exc}))
        return []


def _check_plan_voiceover(
    config: AppConfig,
    plan: dict[str, Any],
    segments: list[dict[str, Any]],
    day_label: str,
    context_override: str | None,
    task_prompts: dict[str, str] | None,
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    """Run deterministic and AI review after generation, without editing text."""
    speed_issues = _plan_voiceover_speed_issues(segments)
    ai_issues = _plan_voiceover_ai_issues(
        config,
        plan,
        segments,
        speed_issues,
        day_label,
        context_override,
        task_prompts,
        cancel_event,
        FileTokenUsageStore(str(config.paths.output_dir)),
    )
    issues = [*speed_issues, *ai_issues]
    return {"issues": issues, "issue_count": len(issues), "checked_segments": len(segments)}


def _plan_voiceover_clip_inputs(
    clip_data: dict[str, Any],
    source: dict[str, Any],
    transcripts: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    match_stem = str(source.get("match_stem") or "").strip()
    source_stem = str(source.get("source_stem") or "").strip()
    transcript = transcripts.get(match_stem.lower()) if match_stem else None
    if transcript is None and source_stem:
        transcript = transcripts.get(source_stem.lower())
    working_clip = dict(clip_data)
    try:
        working_clip["segment_offset_sec"] = float(source.get("segment_offset_sec", 0.0) or 0.0)
    except (TypeError, ValueError):
        working_clip["segment_offset_sec"] = 0.0
    return working_clip, transcript


def _update_plan_voiceover_progress(
    tracker: ProgressReporter | None,
    day_label: str,
    position: int,
    total: int,
) -> None:
    if not tracker:
        return
    tracker.update(
        phase="voiceover",
        total=total,
        current=position,
        message=t("task.plan_voiceover.progress", {"day": day_label, "current": position + 1, "total": total}),
    )


def _write_plan_voiceover_artifacts(
    config: AppConfig,
    plan: dict[str, Any],
    day_label: str,
    result: dict[str, Any],
    out_json: Path,
    out_md: Path,
    state_stems: set[str],
    tracker: ProgressReporter | None,
) -> None:
    clear_user_edited(result)
    write_json_atomic(out_json, result)
    md_lines = [
        f"# {plan.get('day_title', day_label)}",
        "",
        t("md.plan_voiceover_theme", {"theme": plan.get("theme", "")}),
        "",
    ]
    for segment in result.get("segments", []):
        md_lines.extend(
            [
                f"## {segment.get('position', 0) + 1}. {segment.get('title', '')}",
                t("md.plan_voiceover_timeline", {"timeline": segment.get("use_timeline", "")}),
                t("md.plan_voiceover_hint", {"hint": segment.get("voiceover_hint", "")}),
                "",
                segment.get("voiceover", ""),
                "",
            ]
        )
    issues = (result.get("review") or {}).get("issues") or []
    if issues:
        md_lines.extend(["", t("md.plan_voiceover_review_title"), ""])
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            md_lines.append(f"- {issue.get('message', '')}")
        md_lines.append("")
    write_text_atomic(out_md, "\n".join(md_lines).rstrip() + "\n")
    state = ProcessingState(config.paths.output_dir)
    for stem in state_stems:
        state.mark(stem, "voiceover", "done")
    if tracker:
        tracker.log(t("task.plan_voiceover.done", {"day": day_label, "count": len(result.get("segments", []))}))
