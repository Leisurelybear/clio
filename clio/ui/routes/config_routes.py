"""Route handlers: /api/config, /api/config/raw, /api/config/global,
/api/config/project, /api/config/init"""

from __future__ import annotations

import contextlib
import copy
import json
import math
import tempfile
from dataclasses import asdict, is_dataclass
from pathlib import Path
from types import UnionType
from typing import TYPE_CHECKING, Any, get_args, get_type_hints
from urllib.parse import unquote

import yaml

from clio.ai.factory import _clear_provider_cache
from clio.ai.provider_security import (
    normalize_provider_key_env,
    provider_env_name,
    provider_key_env_error,
    provider_rebind_error,
)
from clio.compress import format_analysis_compress_advice
from clio.config import CONFIG_DESCRIPTIONS, deep_merge, load_config, load_global_config
from clio.config.models import (
    AnalyzeConfig,
    ExportConfig,
    GlobalConfig,
    PlanConfig,
    PreviewConfig,
    ProjectAIConfig,
    ProjectCompressConfig,
    ProjectPathsConfig,
    ProjectWhisperConfig,
    ProviderConfig,
    ScriptConfig,
)
from clio.config.parsers import _infer_provider_capabilities
from clio.config.schema import build_config_schema
from clio.credentials import CredentialService
from clio.credentials.stores import serialized_store_write
from clio.i18n import set_active_locale, t
from clio.ui.services.file_service import (
    ArtifactConflictError,
    _coerce_config_types,
    _create_project_yaml,
    _find_texts_dirs,
    _save_atomic,
    content_version,
    request_version,
    save_with_version,
    version_headers,
)
from clio.ui.services.project_service import _project_output_dir, _registry_path, _registry_project_paths
from clio.yaml_io import YAMLError as RoundTripYAMLError
from clio.yaml_io import sync_yaml_document

if TYPE_CHECKING:
    from clio.ui.handler_protocol import HandlerProtocol

_YAML_READ_ERRORS = (OSError, UnicodeDecodeError, yaml.YAMLError, RoundTripYAMLError, TypeError, ValueError)
_YAML_WRITE_ERRORS = (yaml.YAMLError, RoundTripYAMLError, TypeError, ValueError)
_PROVIDER_TYPES = {"gemini", "openai", "openai_compat", "ollama"}
_DEFAULT_PROVIDERS = frozenset({"gemini", "openai", "deepseek"})


def _provider_name_error(name: str) -> str | None:
    if not name or not all(c.isalnum() or c in "_-" for c in name):
        return "provider name must contain only letters, numbers, '_' or '-'"
    return None


def _read_yaml_mapping(path: Path | None) -> dict[str, Any]:
    """Read a YAML file as a mapping; malformed/absent files are ignored here."""
    if not path or not path.is_file():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except _YAML_READ_ERRORS:
        return {}
    return data if isinstance(data, dict) else {}


def _strip_derived_advice(obj: dict[str, Any]) -> None:
    """``plan.advice`` is computed, never persisted from an API payload."""
    plan = obj.get("plan")
    if isinstance(plan, dict):
        plan.pop("advice", None)


def _config_compress_advice(
    handler: HandlerProtocol,
    qs: dict[str, Any],
    *,
    overlay: dict[str, Any] | None = None,
) -> list[str]:
    """Warnings for the effective (global + project + pending save) config."""
    try:
        proj_dir = handler._resolve_project_dir(qs)
    except Exception:  # noqa: BLE001 - advice is advisory, never a save failure
        proj_dir = None
    merged = deep_merge(_read_yaml_mapping(getattr(handler, "config_path", None)), {})
    if proj_dir is not None:
        merged = deep_merge(merged, _read_yaml_mapping(Path(proj_dir) / "project.yaml"))
    if overlay:
        merged = deep_merge(merged, overlay)
    analyze = merged.get("analyze")
    compress = merged.get("compress")
    return format_analysis_compress_advice(
        media_resolution=(analyze or {}).get("media_resolution", "medium") if isinstance(analyze, dict) else "medium",
        max_width=(compress or {}).get("max_width", 0) if isinstance(compress, dict) else 0,
        fps=(compress or {}).get("fps", 0) if isinstance(compress, dict) else 0,
    )


def _advice_response(
    handler: HandlerProtocol,
    payload: dict[str, Any],
    warnings: list[str],
    *,
    version: str | None = None,
) -> None:
    if warnings:
        payload = {**payload, "warnings": warnings}
    handler._send_json(payload, extra_headers=version_headers(version) if version else None)


def _file_version(path: Path | None) -> str | None:
    """Version header value for the file a config endpoint reads/writes (O-21)."""
    if not path or not path.is_file():
        return None
    try:
        return content_version(path.read_bytes())
    except OSError:
        return None


def _send_version_conflict(handler: HandlerProtocol, exc: ArtifactConflictError) -> None:
    handler._send_json(
        {
            "ok": False,
            "code": "artifact_conflict",
            "error": t("api.artifact_conflict"),
            "current_version": exc.current_version,
        },
        409,
        extra_headers=version_headers(exc.current_version) if exc.current_version else None,
    )


# Config fields whose next change makes previously computed artifacts stale.
# Prefixes cover both global and project layers (split sections included).
_INVALIDATE_STEP_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "compress",
        ("compress", "paths.compressed_dir", "analyze.compressed_subdir", "naming"),
    ),
    (
        "analyze",
        (
            "analyze",
            "asr",
            "whisper",
            "paths.texts_dir",
            "paths.transcripts_dir",
            "ai.default_tasks.video_analyze",
            "ai.tasks.video_analyze",
        ),
    ),
    (
        "plan",
        (
            "plan",
            "script",
            "paths.plans_dir",
            "ai.default_tasks.vlog_plan",
            "ai.tasks.vlog_plan",
        ),
    ),
)


def _flatten_config_values(obj: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten a config mapping into dotted paths for change comparison."""
    flat: dict[str, Any] = {}
    if not isinstance(obj, dict):
        return flat
    for key, value in obj.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            flat.update(_flatten_config_values(value, path))
        else:
            flat[path] = value
    return flat


def _config_invalidate_steps(previous: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    """Pipeline steps whose artifacts must be recomputed after this save."""
    old = _flatten_config_values(previous)
    new = _flatten_config_values(candidate)
    changed = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    steps: list[str] = []
    for step, prefixes in _INVALIDATE_STEP_PREFIXES:
        if any(key == prefix or key.startswith(f"{prefix}.") for key in changed for prefix in prefixes):
            steps.append(step)
    return steps


def _task_binding_error(raw: dict[str, Any]) -> str | None:
    """Reject explicitly empty task provider/model values (C-12).

    A task that is absent from the mapping means "follow video analysis" and is
    valid; a present binding with an empty selector is not.
    """
    ai = raw.get("ai")
    if not isinstance(ai, dict):
        return None
    for layer in ("default_tasks", "tasks"):
        tasks = ai.get(layer)
        if not isinstance(tasks, dict):
            continue
        for name, binding in tasks.items():
            if not isinstance(binding, dict):
                continue
            for field in ("provider", "model"):
                value = binding.get(field)
                if field in binding and (not isinstance(value, str) or not value.strip()):
                    return f"ai.{layer}.{name}.{field} must not be empty"
    return None


def handle_get_config(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/config."""
    proj_dir = handler._resolve_project_dir(qs)
    proj_out = handler._get_project_output(proj_dir)
    cfg = handler._get_config(proj_dir)
    texts_subdir = getattr(getattr(cfg, "analyze", None), "texts_subdir", None) or "texts"
    texts = _find_texts_dirs(proj_out, preferred_subdir=str(texts_subdir))
    preferred = cfg.texts_dir
    if preferred.is_dir() and preferred not in texts:
        texts = [preferred, *texts]
    handler._send_json(
        {
            "project_dir": str(proj_dir),
            "output_dir": str(proj_out),
            "compressed_dir": str(cfg.compressed_dir),
            "texts_dirs": [str(d) for d in texts],
            "scripts_dir": str(cfg.scripts_dir),
            "plans_dir": str(cfg.plans_dir),
            "ui": {
                "language": cfg.ui.language,
                "desktop_notifications": cfg.ui.desktop_notifications,
            },
        }
    )


def handle_get_config_raw(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/config/raw."""

    config_path = handler.config_path
    project_dir = handler.project_dir

    if not config_path or not config_path.is_file():
        return handler._send_json({"error": "config file not available"}, 500)
    proj_dir = handler._resolve_project_dir(qs)
    # Always try to load project.yaml if it exists (proj_dir may equal default dir)
    candidate_proj_yaml = proj_dir / "project.yaml"
    proj_yaml: Path | None
    if candidate_proj_yaml.is_file():
        proj_yaml = candidate_proj_yaml
    else:
        # Non-default project without project.yaml => needs init
        if proj_dir != project_dir:
            return handler._send_json({"needs_init": True})
        proj_yaml = None
    # Return the merged effective config
    with open(config_path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if proj_yaml:
        with open(proj_yaml, encoding="utf-8") as f:
            project_raw = yaml.safe_load(f) or {}
        raw = deep_merge(raw, project_raw)
        raw["_config_source"] = "project"
    else:
        raw["_config_source"] = "global_fallback"
    # 确保 ai.context 始终存在（前端需要该字段渲染编辑框）
    raw.setdefault("ai", {})
    raw["ai"].setdefault("context", "")
    raw.setdefault("plan", {})
    if not isinstance(raw["plan"], dict):
        raw["plan"] = {}
    raw["plan"]["advice"] = _config_compress_advice(handler, qs)
    raw["_descriptions"] = CONFIG_DESCRIPTIONS
    version = _file_version(proj_yaml or config_path)
    handler._send_json(
        _mask_secrets_in_raw(raw),
        extra_headers=version_headers(version) if version else None,
    )


@serialized_store_write
def handle_put_config_raw(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle PUT /api/config/raw."""
    config_path = handler.config_path
    project_dir = handler.project_dir
    expected_version = request_version(handler)

    if not config_path:
        return handler._send_json({"ok": False, "error": "config_path not available"}, 500)
    # Support ?project=X writing project-specific config
    proj_dir = handler._resolve_project_dir(qs)
    # Determine target: project.yaml or config.yaml
    proj_yaml = proj_dir / "project.yaml"
    is_project_target = proj_yaml.is_file() or proj_dir != project_dir

    # Layer validation: prevent API key leak
    if is_project_target:
        err = _validate_no_foreign_fields(obj, "project")
    else:
        err = _validate_no_foreign_fields(obj, "global")
    if err:
        return handler._send_json({"ok": False, "error": err}, 400)

    if is_project_target:
        target_path = proj_yaml
        obj = _coerce_config_types(obj, _project_type_reference(target_path))
        warnings = _config_compress_advice(handler, qs, overlay=obj)
        _strip_derived_advice(obj)
        if error := _task_binding_error(obj):
            return handler._send_json({"ok": False, "error": error}, 400)
        invalidate = _config_invalidate_steps(_read_yaml_mapping(target_path), obj)
        try:
            yml = sync_yaml_document(target_path, obj)
        except _YAML_WRITE_ERRORS as e:
            return handler._send_json({"ok": False, "error": f"YAML serialization failed: {e}"}, 400)
        orig_backup = target_path.read_bytes() if target_path.is_file() else None
        try:
            version = save_with_version(target_path, yml.encode("utf-8"), expected_version)
            load_config(config_path, project_dir=proj_dir)
        except ArtifactConflictError as exc:
            return _send_version_conflict(handler, exc)
        except Exception as e:  # noqa: BLE001 - config validation boundary restores the previous file
            if orig_backup is not None:
                target_path.write_bytes(orig_backup)
            else:
                target_path.unlink(missing_ok=True)
            return handler._send_json({"ok": False, "error": f"config validation failed: {e}"}, 400)
        handler.__class__._config_cache.invalidate_key(str(proj_dir.resolve()))
        _clear_provider_cache()
        return _advice_response(
            handler,
            {"ok": True, "path": str(target_path), "version": version, "invalidate": invalidate},
            warnings,
            version=version,
        )
    # Global config.yaml write (original logic)
    try:
        with open(config_path, encoding="utf-8") as f:
            ref_raw = yaml.safe_load(f) or {}
    except _YAML_READ_ERRORS as e:
        return handler._send_json({"ok": False, "error": f"cannot read current config: {e}"}, 500)
    coerced = _coerce_config_types(obj, _global_type_reference(ref_raw))
    warnings = _config_compress_advice(handler, qs, overlay=coerced)
    _strip_derived_advice(coerced)
    _coerce_provider_entries(coerced)
    if error := _validate_provider_bindings(ref_raw, coerced, config_path.parent):
        return handler._send_json({"ok": False, "error": error}, 400)
    if error := _task_binding_error(coerced):
        return handler._send_json({"ok": False, "error": error}, 400)
    invalidate = _config_invalidate_steps(ref_raw, coerced)
    _strip_provider_api_keys(coerced)
    try:
        yml = sync_yaml_document(config_path, coerced)
    except _YAML_WRITE_ERRORS as e:
        return handler._send_json({"ok": False, "error": f"YAML serialization failed: {e}"}, 400)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".yaml", delete=False, dir=str(config_path.parent)) as tmp:
            tmp.write(yml.encode("utf-8"))
            tmp_path = Path(tmp.name)
        load_config(tmp_path)
    except Exception as e:  # noqa: BLE001 - candidate config validation boundary
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return handler._send_json({"ok": False, "error": f"config validation failed: {e}"}, 400)
    affected = _validate_global_against_registry(config_path, tmp_path)
    if affected:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return handler._send_json(
            {"ok": False, "error": t("api.config_global_affects_projects"), "affected": affected},
            409,
        )
    try:
        version = save_with_version(config_path, yml.encode("utf-8"), expected_version)
    except ArtifactConflictError as exc:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return _send_version_conflict(handler, exc)
    if tmp_path and tmp_path.exists():
        tmp_path.unlink()
    handler.__class__._config_cache.invalidate_all()
    _clear_provider_cache()
    _advice_response(
        handler,
        {"ok": True, "path": str(config_path), "version": version, "invalidate": invalidate},
        warnings,
        version=version,
    )


def handle_post_config_init(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle POST /api/config/init."""
    config_path = handler.config_path
    project_dir = handler.project_dir

    proj_dir = handler._resolve_project_dir(qs)
    if proj_dir == project_dir:
        return handler._send_json(
            {"ok": False, "error": "default project already has config.yaml, no init needed"}, 400
        )
    proj_out = _project_output_dir(proj_dir)
    result = _create_project_yaml(proj_dir, config_path, proj_out)
    if result is None:
        return handler._send_json(
            {"ok": False, "error": "failed to create project.yaml (global config.yaml not available)"}, 500
        )
    handler.__class__._config_cache.invalidate_key(str(proj_dir.resolve()))
    handler._send_json({"ok": True, "path": str(result)})


# ---------------------------------------------------------------------------
# /api/config/global and /api/config/project — per-layer endpoints
# ---------------------------------------------------------------------------

# Layer field ownership (mirrors loader.py constants)
_GLOBAL_SECTIONS = {"proxy", "server", "naming", "ui", "credentials"}
_PROJECT_SECTIONS = {"analyze", "script", "plan", "export", "preview"}
_SPLIT_GLOBAL: dict[str, set[str]] = {
    "paths": {"ffmpeg", "ffprobe", "logs_dir"},
    "ai": {"providers", "default_tasks", "debug_print_prompt", "provider_ttl_min"},
    "compress": {"codec", "fps", "remove_audio", "crf"},
    "whisper": {"cache_dir", "hf_endpoint"},
}
_SPLIT_PROJECT: dict[str, set[str]] = {
    "paths": {"output_dir"},
    "compress": {"target_size_mb", "max_width", "min_video_kbps", "max_video_kbps"},
    "ai": {"tasks", "context", "context_file"},
    "whisper": {
        "enabled",
        "model_size",
        "language",
        "device",
        "max_segments_per_clip",
        "transcripts_subdir",
        "engine",
    },
}

_DEPRECATED_FIELDS: dict[str, set[str]] = {
    "compress": {"split_max_min", "splits_subdir", "reencode_split"},
}


def _unwrap_optional(hint: Any) -> Any:
    """Reduce `X | None` to `X` so optional scalars keep their value type."""
    if isinstance(hint, UnionType):
        args = [a for a in get_args(hint) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return hint


def _dataclass_hints(dc: type) -> dict[str, Any]:
    try:
        return get_type_hints(dc)
    except (NameError, TypeError):
        return {}


def _json_safe(value: Any, hint: Any = None) -> Any:
    """Convert dataclass/Path defaults into plain JSON-serializable structures.

    Numeric placeholder types follow the dataclass annotations instead of the
    runtime type of the default: ``target_size_mb: float = 5`` must still
    coerce a saved ``0.5`` as float rather than truncating it to an int.
    """
    if is_dataclass(value) and not isinstance(value, type):
        hints = _dataclass_hints(type(value))
        return {k: _json_safe(v, hints.get(k)) for k, v in asdict(value).items()}
    if isinstance(value, dict) and isinstance(hint, type) and is_dataclass(hint):
        hints = _dataclass_hints(hint)
        return {str(k): _json_safe(v, hints.get(k)) for k, v in value.items()}
    if isinstance(value, Path):
        return str(value)
    hint = _unwrap_optional(hint)
    args = get_args(hint)
    if isinstance(value, dict):
        item_hint = args[1] if len(args) == 2 else None
        return {str(k): _json_safe(v, item_hint) for k, v in value.items()}
    if isinstance(value, list):
        item_hint = args[0] if args else None
        return [_json_safe(v, item_hint) for v in value]
    if hint is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    return value


def _project_config_defaults() -> dict[str, Any]:
    """Full project-layer defaults so UI can show missing sections (e.g. plan)."""
    return {
        "paths": _json_safe(ProjectPathsConfig()),
        "ai": _json_safe(ProjectAIConfig()),
        "compress": _json_safe(ProjectCompressConfig()),
        "analyze": _json_safe(AnalyzeConfig()),
        "script": _json_safe(ScriptConfig()),
        "plan": _json_safe(PlanConfig()),
        "whisper": _json_safe(ProjectWhisperConfig()),
        "export": _json_safe(ExportConfig()),
        "preview": _json_safe(PreviewConfig()),
    }


def _type_reference(defaults: dict[str, Any], existing: Any) -> dict[str, Any]:
    """Dataclass defaults win; on-disk keys the defaults do not know are kept.

    This keeps a quoted number already on disk from poisoning the reference
    type, while still preserving unknown/legacy keys.
    """
    ref = copy.deepcopy(defaults)
    if not isinstance(existing, dict):
        return ref
    for section, val in existing.items():
        if isinstance(val, dict) and isinstance(ref.get(section), dict):
            for key, item in val.items():
                ref[section].setdefault(key, item)
        elif section not in ref:
            ref[section] = val
    return ref


def _read_raw_yaml(path: Path) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except _YAML_READ_ERRORS:
        return None


def _global_type_reference(existing: Any) -> dict[str, Any]:
    defaults = _json_safe(asdict(GlobalConfig()))
    defaults.pop("credential_service", None)
    return _type_reference(defaults, existing)


def _model_price_type_reference() -> dict[str, float]:
    return {
        "prompt_price_per_1m_usd": 0.0,
        "completion_price_per_1m_usd": 0.0,
    }


def _provider_type_reference() -> dict[str, Any]:
    ref = _json_safe(asdict(ProviderConfig(name="", type="")))
    ref["model_prices"] = _model_price_type_reference()
    return ref


def _coerce_model_prices(raw: object) -> object:
    """Coerce prices keyed by arbitrary model ids.

    ``_coerce_config_types`` cannot infer the value type for dynamic dict keys,
    so model-level prices need a dedicated pass.
    """
    if not isinstance(raw, dict):
        return raw
    ref = _model_price_type_reference()
    return {
        model: _coerce_config_types(price, ref) if isinstance(price, dict) else price for model, price in raw.items()
    }


def _coerce_provider_entries(raw: dict[str, Any]) -> None:
    """Coerce provider numeric fields in a full global payload in place."""
    providers = (raw.get("ai") or {}).get("providers")
    if not isinstance(providers, dict):
        return
    ref = _provider_type_reference()
    for name, provider in list(providers.items()):
        if isinstance(provider, dict):
            coerced = _coerce_config_types(provider, ref)
            if isinstance(coerced, dict):
                coerced["model_prices"] = _coerce_model_prices(coerced.get("model_prices", {}))
            providers[name] = coerced


def _project_type_reference(proj_yaml: Path) -> dict[str, Any]:
    """Build a type reference for project-layer coercion."""
    return _type_reference(_project_config_defaults(), _read_raw_yaml(proj_yaml))


def _merge_project_with_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    """Overlay project.yaml on defaults, then keep only project-owned fields."""
    merged = deep_merge(_project_config_defaults(), raw if isinstance(raw, dict) else {})
    result: dict[str, Any] = {}
    for section, val in merged.items():
        if not isinstance(val, dict):
            continue
        if section in _SPLIT_PROJECT:
            kept = {k: v for k, v in val.items() if k in _SPLIT_PROJECT[section]}
            if kept:
                result[section] = kept
        elif _is_project_section(section):
            result[section] = val
    return result


def _is_global_section(section: str) -> bool:
    return section in _GLOBAL_SECTIONS or section in _SPLIT_GLOBAL


def _is_project_section(section: str) -> bool:
    return section in _PROJECT_SECTIONS or section in _SPLIT_PROJECT


def _validate_no_foreign_fields(obj: dict, layer: str) -> str | None:
    """Check obj has no fields belonging to the other layer.
    Returns error string or None."""
    for section, fields in _DEPRECATED_FIELDS.items():
        value = obj.get(section)
        if isinstance(value, dict):
            for key in value:
                if key in fields:
                    return t("api.config_deprecated_key", {"key": f"{section}.{key}"})

    split_sections = set(_SPLIT_GLOBAL.keys()) & set(_SPLIT_PROJECT.keys())

    if layer == "global":
        foreign = _PROJECT_SECTIONS | set(_SPLIT_PROJECT.keys())
    else:
        foreign = _GLOBAL_SECTIONS | set(_SPLIT_GLOBAL.keys())

    # Skip section-level check for split sections (checked at field level below)
    for section in foreign - split_sections:
        if section in obj:
            if layer == "global":
                return t("api.config_section_project_only", {"section": section})
            else:
                return t("api.config_section_global_only", {"section": section})

    # Check split-section field-level violations
    split_table = _SPLIT_PROJECT if layer == "global" else _SPLIT_GLOBAL
    split_layer = t("api.layer.project") if layer == "global" else t("api.layer.global")
    for section, fields in split_table.items():
        val = obj.get(section)
        if isinstance(val, dict):
            for k in val:
                if k in fields:
                    return t(
                        "api.config_section_layer_mismatch",
                        {"section": f"{section}.{k}", "layer": split_layer},
                    )

    return None


def handle_get_config_global(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/config/global."""
    config_path = handler.config_path
    if not config_path or not config_path.is_file():
        return handler._send_json({"error": "config file not available"}, 500)
    with open(config_path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    # Strip project-only fields
    result: dict = {}
    for section, val in raw.items():
        if not isinstance(val, dict):
            result[section] = val
        elif section in _SPLIT_GLOBAL:
            kept = {k: v for k, v in val.items() if k in _SPLIT_GLOBAL.get(section, set())}
            if kept:
                result[section] = kept
        elif _is_global_section(section):
            result[section] = val
    version = _file_version(config_path)
    handler._send_json(
        _mask_secrets_in_raw(result),
        extra_headers=version_headers(version) if version else None,
    )


def handle_get_config_project(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/config/project."""
    config_path = handler.config_path
    project_dir = handler.project_dir
    if not config_path:
        return handler._send_json({"error": "config file not available"}, 500)
    proj_dir = handler._resolve_project_dir(qs)
    proj_yaml = proj_dir / "project.yaml"
    if not proj_yaml.is_file():
        if proj_dir != project_dir:
            return handler._send_json({"needs_init": True})
        return handler._send_json({})

    try:
        with open(proj_yaml, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except _YAML_READ_ERRORS as e:
        return handler._send_json({"error": f"cannot read project.yaml: {e}"}, 500)

    # Merge dataclass defaults so UI always shows plan/analyze/script/... even if
    # the on-disk project.yaml only has a subset of sections (common after migrate).
    payload = _merge_project_with_defaults(raw if isinstance(raw, dict) else {})
    payload["plan"]["advice"] = _config_compress_advice(handler, qs)
    version = _file_version(proj_yaml)
    handler._send_json(payload, extra_headers=version_headers(version) if version else None)


def _inject_asr_choices(schema: dict[str, list[dict[str, Any]]], asr_caps) -> dict[str, list[dict[str, Any]]]:
    schema = copy.deepcopy(schema)
    for layer in ("project", "global"):
        for section in schema.get(layer, []):
            for field in section.get("fields", []):
                if field.get("path") == "whisper.engine":
                    field["choices"] = [c.id for c in asr_caps]
    return schema


def handle_get_config_schema(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    """Handle GET /api/config/schema."""
    from clio.asr.factory import list_providers

    schema = _inject_asr_choices(build_config_schema(), list_providers())
    handler._send_json(schema)


def _validate_global_against_registry(config_path: Path, candidate: Path) -> list[dict[str, str]]:
    """Validate the candidate global config against every registered project.

    Returns a list of {project, error} for projects whose merged config
    (global + project.yaml) fails to load with the candidate. This catches a
    provider rename/removal or task-binding change that would silently break
    other projects (GAP-P1-08).
    """
    reg_file = _registry_path(config_path)
    if not reg_file.is_file():
        return []
    try:
        reg = json.loads(reg_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    failures: list[dict[str, str]] = []
    for raw_proj in _registry_project_paths(reg):
        proj_dir = Path(raw_proj)
        if not (proj_dir / "project.yaml").is_file():
            continue
        try:
            load_config(candidate, project_dir=proj_dir)
        except Exception as e:  # noqa: BLE001 - collect every affected registered project
            failures.append({"project": str(proj_dir), "error": str(e)})
    return failures


@serialized_store_write
def handle_put_config_global(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle PUT /api/config/global."""
    config_path = handler.config_path
    expected_version = request_version(handler)
    if not config_path:
        return handler._send_json({"ok": False, "error": "config_path not available"}, 500)

    err = _validate_no_foreign_fields(obj, "global")
    if err:
        return handler._send_json({"ok": False, "error": err}, 400)

    try:
        with open(config_path, encoding="utf-8") as f:
            ref_raw = yaml.safe_load(f) or {}
    except _YAML_READ_ERRORS as e:
        return handler._send_json({"ok": False, "error": f"cannot read current config: {e}"}, 500)
    coerced = _coerce_config_types(obj, _global_type_reference(ref_raw))
    warnings = _config_compress_advice(handler, qs, overlay=coerced)
    _strip_derived_advice(coerced)
    _coerce_provider_entries(coerced)
    if error := _validate_provider_bindings(ref_raw, coerced, config_path.parent):
        return handler._send_json({"ok": False, "error": error}, 400)
    if error := _task_binding_error(coerced):
        return handler._send_json({"ok": False, "error": error}, 400)
    invalidate = _config_invalidate_steps(ref_raw, coerced)
    _strip_provider_api_keys(coerced)
    try:
        yml = sync_yaml_document(config_path, coerced)
    except _YAML_WRITE_ERRORS as e:
        return handler._send_json({"ok": False, "error": f"YAML serialization failed: {e}"}, 400)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".yaml", delete=False, dir=str(config_path.parent)) as tmp:
            tmp.write(yml.encode("utf-8"))
            tmp_path = Path(tmp.name)
        validated = load_global_config(tmp_path)
    except Exception as e:  # noqa: BLE001 - global config validation boundary
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return handler._send_json({"ok": False, "error": f"config validation failed: {e}"}, 400)
    affected = _validate_global_against_registry(config_path, tmp_path)
    if affected:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return handler._send_json(
            {"ok": False, "error": t("api.config_global_affects_projects"), "affected": affected},
            409,
        )
    try:
        version = save_with_version(config_path, yml.encode("utf-8"), expected_version)
    except ArtifactConflictError as exc:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return _send_version_conflict(handler, exc)
    if tmp_path and tmp_path.exists():
        tmp_path.unlink()
    set_active_locale(getattr(getattr(validated, "ui", None), "language", None))
    handler.__class__._config_cache.invalidate_all()
    _clear_provider_cache()
    _advice_response(
        handler,
        {"ok": True, "path": str(config_path), "version": version, "invalidate": invalidate},
        warnings,
        version=version,
    )


def handle_put_config_project(handler: HandlerProtocol, qs: dict[str, Any], obj: dict) -> None:
    """Handle PUT /api/config/project."""
    config_path = handler.config_path
    expected_version = request_version(handler)
    if not config_path:
        return handler._send_json({"ok": False, "error": "config_path not available"}, 500)
    proj_dir = handler._resolve_project_dir(qs)
    proj_yaml = proj_dir / "project.yaml"

    err = _validate_no_foreign_fields(obj, "project")
    if err:
        return handler._send_json({"ok": False, "error": err}, 400)

    obj = _coerce_config_types(obj, _project_type_reference(proj_yaml))
    warnings = _config_compress_advice(handler, qs, overlay=obj)
    _strip_derived_advice(obj)
    if error := _task_binding_error(obj):
        return handler._send_json({"ok": False, "error": error}, 400)
    invalidate = _config_invalidate_steps(_read_yaml_mapping(proj_yaml), obj)
    try:
        yml = sync_yaml_document(proj_yaml, obj)
    except _YAML_WRITE_ERRORS as e:
        return handler._send_json({"ok": False, "error": f"YAML serialization failed: {e}"}, 400)
    orig_backup = proj_yaml.read_bytes() if proj_yaml.is_file() else None
    try:
        version = save_with_version(proj_yaml, yml.encode("utf-8"), expected_version)
        load_config(config_path, project_dir=proj_dir)
    except ArtifactConflictError as exc:
        return _send_version_conflict(handler, exc)
    except Exception as e:  # noqa: BLE001 - project config validation boundary restores the previous file
        if orig_backup is not None:
            proj_yaml.write_bytes(orig_backup)
        else:
            proj_yaml.unlink()
        return handler._send_json({"ok": False, "error": f"config validation failed: {e}"}, 400)
    handler.__class__._config_cache.invalidate_key(str(proj_dir.resolve()))
    _clear_provider_cache()
    _advice_response(
        handler,
        {"ok": True, "path": str(proj_yaml), "version": version, "invalidate": invalidate},
        warnings,
        version=version,
    )


# ---------------------------------------------------------------------------
# /api/providers — focused CRUD API for global AI provider registry
# ---------------------------------------------------------------------------


def _read_global_config_raw(config_path: Path | None) -> tuple[dict[str, Any] | None, str | None]:
    if not config_path or not config_path.is_file():
        return None, "config file not available"
    try:
        with open(config_path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
    except _YAML_READ_ERRORS as e:
        return None, f"cannot read current config: {e}"
    if not isinstance(raw, dict):
        return None, "config root must be a mapping"
    return raw, None


def _provider_error(name: str, provider: dict[str, Any]) -> str | None:
    if error := _provider_name_error(name):
        return error
    provider_type = provider.get("type", "gemini")
    if provider_type not in _PROVIDER_TYPES:
        return f"unsupported provider type: {provider_type}"
    models = provider.get("models", [])
    if not isinstance(models, list) or any(not isinstance(m, str) for m in models):
        return "models must be a list of strings"
    if any(not m.strip() for m in models):
        return "models must not contain empty values"
    if error := provider_key_env_error(name, provider.get("api_key_env", "")):
        return error
    capabilities = provider.get("capabilities")
    if capabilities is not None and (
        not isinstance(capabilities, list) or any(not isinstance(c, str) for c in capabilities)
    ):
        return "capabilities must be a list of strings"
    return _model_prices_error(provider.get("model_prices"))


def _model_prices_error(prices: object) -> str | None:
    if prices is None:
        return None
    if not isinstance(prices, dict):
        return "model_prices must be a mapping"
    for model, price in prices.items():
        if not isinstance(model, str) or not model.strip():
            return "model_prices model ids must be non-empty strings"
        if not isinstance(price, dict):
            return f"model_prices.{model} must be a mapping"
        for field in ("prompt_price_per_1m_usd", "completion_price_per_1m_usd"):
            value = price.get(field, 0.0)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"model_prices.{model}.{field} must be a number"
            if not math.isfinite(value) or value < 0:
                return f"model_prices.{model}.{field} must be a finite non-negative number"
    return None


def _normalize_provider(name: str, obj: dict[str, Any]) -> dict[str, Any]:
    provider_type = obj.get("type", "gemini")
    data = {
        "type": provider_type,
        "api_key_env": normalize_provider_key_env(obj.get("api_key_env", "")),
        "credential_ref": obj.get("credential_ref", ""),
        "credential_proof": obj.get("credential_proof", ""),
        # Keep the client value only long enough to prove a credential retarget; every write strips it.
        "api_key": obj.get("api_key", ""),
        "base_url": obj.get("base_url", ""),
        "poll_interval_sec": obj.get("poll_interval_sec", 5),
        "retry_attempts": obj.get("retry_attempts", 2),
        "requests_per_minute": obj.get("requests_per_minute", 0),
        "timeout_sec": obj.get("timeout_sec", 120.0),
        "max_tokens": obj.get("max_tokens", 0),
        "video_upload_max_mb": obj.get("video_upload_max_mb", 200),
        "model_prices": obj.get("model_prices", {}),
        "prompt_price_per_1m_usd": obj.get("prompt_price_per_1m_usd", 0.0),
        "completion_price_per_1m_usd": obj.get("completion_price_per_1m_usd", 0.0),
        "models": obj.get("models", []),
        "capabilities": obj.get("capabilities") or _infer_provider_capabilities(provider_type),
    }
    if obj.get("name"):
        data["name"] = name
    coerced = _coerce_config_types(data, _provider_type_reference())
    if not isinstance(coerced, dict):
        return coerced
    model_prices = _coerce_model_prices(coerced.get("model_prices", {}))
    models = coerced.get("models")
    if isinstance(models, list) and isinstance(model_prices, dict):
        model_prices = {model: price for model, price in model_prices.items() if model in models}
    coerced["model_prices"] = model_prices
    return coerced


def _provider_mapping(raw: dict[str, Any]) -> dict[str, Any]:
    providers = (raw.get("ai") or {}).get("providers")
    return providers if isinstance(providers, dict) else {}


def _previous_provider_binding(
    name: str, candidate: dict[str, Any], previous_providers: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Find the previous provider when a global save also renames it."""
    direct = previous_providers.get(name)
    if isinstance(direct, dict):
        return name, direct
    candidate_ref = candidate.get("credential_ref")
    candidate_env = candidate.get("api_key_env")
    for previous_name, previous in previous_providers.items():
        if not isinstance(previous, dict):
            continue
        if candidate_ref and previous.get("credential_ref") == candidate_ref:
            return previous_name, previous
        if candidate_env and previous.get("api_key_env") == candidate_env:
            return previous_name, previous
    return name, {}


def _validate_provider_bindings(
    previous_raw: dict[str, Any], candidate_raw: dict[str, Any], base: Path | None = None
) -> str | None:
    """Reject non-canonical env bindings and unproven credential retargeting."""
    previous_providers = _provider_mapping(previous_raw)
    candidate_providers = _provider_mapping(candidate_raw)
    try:
        previous_service = CredentialService(previous_raw, base)
        service = CredentialService(candidate_raw, base)
        previous_metadata = previous_raw.get("credentials") or {}
        candidate_metadata = candidate_raw.get("credentials") or {}
        for ref, meta in previous_metadata.items():
            if candidate_metadata.get(ref) != meta:
                return "managed credential metadata must be preserved; use the credential API"
        candidate_providers = _provider_mapping(candidate_raw)
        if set(candidate_metadata) - set(previous_metadata):
            return "new managed credential metadata must be written through the credential API"
    except (KeyError, TypeError, ValueError):
        return "invalid credential metadata or reference"
    for raw_name, provider in candidate_providers.items():
        if not isinstance(raw_name, str):
            return "provider names must be strings"
        if not isinstance(provider, dict):
            return f"provider '{raw_name}' must be a mapping"
        if isinstance(provider.get("api_key_env"), str):
            provider["api_key_env"] = normalize_provider_key_env(provider["api_key_env"])
        if error := _provider_error(raw_name, provider):
            return error
        previous_name, previous = _previous_provider_binding(raw_name, provider, previous_providers)
        if error := provider_rebind_error(
            raw_name,
            previous,
            provider,
            service,
            previous_service=previous_service,
            previous_name=previous_name,
        ):
            return error
    return None


def _mask_provider_dict(provider: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy with non-empty api_key masked for API responses."""
    out = dict(provider)
    if out.get("api_key"):
        out["api_key"] = "********"
    return out


def _mask_secrets_in_raw(raw: dict[str, Any]) -> dict[str, Any]:
    """Deep-copy raw config and mask provider api_key fields."""
    import copy

    out = copy.deepcopy(raw)
    providers = (out.get("ai") or {}).get("providers") or {}
    if isinstance(providers, dict):
        for name, p in list(providers.items()):
            if isinstance(p, dict) and p.get("api_key"):
                providers[name] = _mask_provider_dict(p)
    return out


def _strip_provider_api_keys(raw: dict[str, Any]) -> None:
    """Force all provider api_key fields to empty so secrets never persist in yaml (R-033b).

    Covers real keys, UI-masked '********', and any non-empty client value.
    Mutates raw in place.
    """
    providers = (raw.get("ai") or {}).get("providers")
    if not isinstance(providers, dict):
        return
    for p in providers.values():
        if isinstance(p, dict):
            p.pop("credential_proof", None)
            p.pop("credential_status", None)
        if isinstance(p, dict) and p.get("api_key"):
            p["api_key"] = ""


def _write_global_config_raw(handler: HandlerProtocol, raw: dict[str, Any]) -> tuple[bool, str | None]:
    config_path = handler.config_path
    if not config_path:
        return False, "config_path not available"
    _strip_provider_api_keys(raw)
    try:
        yml = sync_yaml_document(config_path, raw)
    except _YAML_WRITE_ERRORS as e:
        return False, f"YAML serialization failed: {e}"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", suffix=".yaml", delete=False, dir=str(config_path.parent)) as tmp:
            tmp.write(yml.encode("utf-8"))
            tmp_path = Path(tmp.name)
        load_global_config(tmp_path)
    except Exception as e:  # noqa: BLE001 - raw global config validation boundary
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return False, f"config validation failed: {e}"
    _save_atomic(config_path, yml.encode("utf-8"))
    if tmp_path and tmp_path.exists():
        tmp_path.unlink()
    handler.__class__._config_cache.invalidate_all()
    _clear_provider_cache()
    return True, None


def _rename_provider_in_projects(
    handler: HandlerProtocol, old_name: str, new_name: str
) -> tuple[list[tuple[Path, bytes]], str | None]:
    """Update project task bindings that refer to a renamed global provider."""
    paths: set[Path] = set()
    current = getattr(handler, "project_dir", None)
    if current:
        paths.add(Path(current))
    registry = _registry_path(handler.config_path)
    if registry.is_file():
        try:
            data = json.loads(registry.read_text(encoding="utf-8"))
            paths.update(Path(value) for value in _registry_project_paths(data))
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            pass

    backups: list[tuple[Path, bytes]] = []
    try:
        for project_dir in sorted(paths, key=lambda p: str(p)):
            project_yaml = project_dir / "project.yaml"
            if not project_yaml.is_file():
                continue
            original = project_yaml.read_bytes()
            raw = yaml.safe_load(original.decode("utf-8")) or {}
            tasks = raw.get("ai", {}).get("tasks", {}) if isinstance(raw, dict) else {}
            changed = False
            if isinstance(tasks, dict):
                for task in tasks.values():
                    if isinstance(task, dict) and task.get("provider") == old_name:
                        task["provider"] = new_name
                        changed = True
            if changed:
                updated = sync_yaml_document(project_yaml, raw).encode("utf-8")
                _save_atomic(project_yaml, updated)
                backups.append((project_yaml, original))
    except (OSError, UnicodeError, yaml.YAMLError, TypeError, ValueError) as exc:
        for path, original in reversed(backups):
            with contextlib.suppress(OSError):
                _save_atomic(path, original)
        return [], f"project provider bindings could not be updated: {exc}"
    return backups, None


def handle_get_providers(handler: HandlerProtocol, qs: dict[str, Any]) -> None:
    raw, error = _read_global_config_raw(handler.config_path)
    if error:
        return handler._send_json({"ok": False, "error": error}, 500)
    providers = raw.get("ai", {}).get("providers", {}) if raw else {}
    masked = {n: _mask_provider_dict(p) if isinstance(p, dict) else p for n, p in providers.items()}
    service = CredentialService(raw, handler.config_path.parent if handler.config_path else None)
    for name, provider in masked.items():
        if isinstance(provider, dict):
            ref = service.provider_refs[name]
            provider.pop("api_key", None)
            provider["credential_ref"] = ref
            provider["credential_status"] = service.status(ref)
    return handler._send_json({"ok": True, "providers": masked})


@serialized_store_write
def handle_post_provider(handler: HandlerProtocol, qs: dict[str, Any], obj: dict[str, Any]) -> None:
    name_value = obj.get("name")
    if not isinstance(name_value, str) or not name_value.strip():
        return handler._send_json({"ok": False, "error": "provider name is required"}, 400)
    name = name_value.strip()
    raw, error = _read_global_config_raw(handler.config_path)
    if error:
        return handler._send_json({"ok": False, "error": error}, 500)
    assert raw is not None
    providers = raw.setdefault("ai", {}).setdefault("providers", {})
    if name in providers:
        return handler._send_json({"ok": False, "error": f"provider already exists: {name}"}, 409)
    provider = _normalize_provider(name, obj)
    error = _provider_error(name, provider) or provider_rebind_error(
        name, {}, provider, CredentialService(raw, handler.config_path.parent if handler.config_path else None)
    )
    if error:
        return handler._send_json({"ok": False, "error": error}, 400)
    providers[name] = provider
    ok, error = _write_global_config_raw(handler, raw)
    if not ok:
        return handler._send_json({"ok": False, "error": error}, 400)
    return handler._send_json({"ok": True, "name": name, "provider": _mask_provider_dict(provider)})


@serialized_store_write
def handle_put_provider(handler: HandlerProtocol, qs: dict[str, Any], obj: dict[str, Any], name: str) -> None:
    name = unquote(name).strip()
    raw, error = _read_global_config_raw(handler.config_path)
    if error:
        return handler._send_json({"ok": False, "error": error}, 500)
    assert raw is not None
    providers = raw.setdefault("ai", {}).setdefault("providers", {})
    previous = providers.get(name, {})
    if not isinstance(previous, dict):
        previous = {}
    new_name = str(obj.get("name", name) or name).strip()
    renamed_project_backups: list[tuple[Path, bytes]] = []
    if new_name != name:
        if _provider_name_error(new_name):
            return handler._send_json({"ok": False, "error": _provider_name_error(new_name)}, 400)
        if new_name in providers:
            return handler._send_json({"ok": False, "error": f"provider already exists: {new_name}"}, 409)
    merged = {**previous, **obj}
    if new_name != name and "api_key_env" not in obj:
        merged["api_key_env"] = provider_env_name(new_name)
    provider = _normalize_provider(new_name, merged)
    error = _provider_error(new_name, provider) or provider_rebind_error(
        new_name,
        previous,
        provider,
        CredentialService(raw, handler.config_path.parent if handler.config_path else None),
        previous_name=name,
    )
    if error:
        return handler._send_json({"ok": False, "error": error}, 400)
    if new_name != name:
        providers.pop(name, None)
        for task in (raw.get("ai", {}).get("default_tasks", {}) or {}).values():
            if isinstance(task, dict) and task.get("provider") == name:
                task["provider"] = new_name
        renamed_project_backups, project_error = _rename_provider_in_projects(handler, name, new_name)
        if project_error:
            return handler._send_json({"ok": False, "error": project_error}, 400)
    providers[new_name] = provider
    ok, error = _write_global_config_raw(handler, raw)
    if not ok:
        for path, original in reversed(renamed_project_backups):
            with contextlib.suppress(OSError):
                _save_atomic(path, original)
        return handler._send_json({"ok": False, "error": error}, 400)
    return handler._send_json({"ok": True, "name": new_name, "provider": _mask_provider_dict(provider)})


@serialized_store_write
def handle_delete_provider(handler: HandlerProtocol, qs: dict[str, Any], name: str) -> None:
    name = unquote(name).strip()
    if error := _provider_name_error(name):
        return handler._send_json({"ok": False, "error": error}, 400)
    if name in _DEFAULT_PROVIDERS:
        return handler._send_json(
            {"ok": False, "error": t("api.config_builtin_provider_undeletable", {"name": name})},
            409,
        )
    raw, error = _read_global_config_raw(handler.config_path)
    if error:
        return handler._send_json({"ok": False, "error": error}, 500)
    assert raw is not None
    providers = raw.setdefault("ai", {}).setdefault("providers", {})
    if name not in providers:
        return handler._send_json({"ok": False, "error": f"provider not found: {name}"}, 404)
    purge_requested = (qs.get("purge_credential") or [""])[0] == "true"
    service: CredentialService | None = None
    ref: str | None = None
    if purge_requested:
        try:
            service = CredentialService(raw, handler.config_path.parent if handler.config_path else None)
        except (KeyError, TypeError, ValueError):
            return handler._send_json({"ok": False, "error": "invalid credential metadata or reference"}, 400)
        ref = service.provider_refs.get(name)
        others = [c for c in service.consumers.get(ref or "", []) if c != f"ai.providers.{name}"]
        if others:
            ref = None  # Shared credential: keep it for the remaining consumers.
    del providers[name]
    if ref:
        metadata = raw.get("credentials")
        if isinstance(metadata, dict):
            # Keep the (possibly empty) section: sync_yaml_document leaves unsent
            # top-level keys untouched, so popping it would retain stale metadata.
            metadata.pop(ref, None)
    ok, error = _write_global_config_raw(handler, raw)
    if not ok:
        return handler._send_json({"ok": False, "error": error}, 400)
    remaining: list[str] = []
    if ref and service is not None:
        remaining = service.purge(ref)
    handler.__class__._config_cache.invalidate_all()
    _clear_provider_cache({name})
    return handler._send_json(
        {"ok": True, "name": name, "credential_purged": bool(ref), "remaining_sources": remaining}
    )
