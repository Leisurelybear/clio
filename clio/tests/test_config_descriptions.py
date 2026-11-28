"""Tests for clio/config/descriptions.py — schema integrity checks."""

from __future__ import annotations

import re
from typing import Any

from clio.config.descriptions import CONFIG_DESCRIPTIONS
from clio.config.models import (
    AnalyzeConfig,
    ExportConfig,
    GlobalAIConfig,
    GlobalCompressConfig,
    GlobalPathsConfig,
    GlobalWhisperConfig,
    NamingConfig,
    PlanConfig,
    PreviewSubtitlesConfig,
    ProjectAIConfig,
    ProjectCompressConfig,
    ProjectPathsConfig,
    ProjectWhisperConfig,
    ProviderConfig,
    ProxyConfig,
    ScriptConfig,
    ServerConfig,
    TaskConfig,
    UiConfig,
)

_KEY_PATTERN = re.compile(r"\{name\}")

# Valid description keys that don't map to a specific dataclass field.
# ``paths.project_dir`` is a legacy alias; ``whisper.engine`` is resolved at
# load time; the credential fields are runtime-only root config members.
_EXTRA_DESCRIPTION_KEYS = {
    "paths.project_dir",
    "whisper.engine",
    "credentials",
    "credential_service",
}

# Map of config field name → dataclass type (hardcoded to avoid annotation resolution issues)
_CONFIG_DC_MAP: list[tuple[str, type[Any]]] = [
    ("paths", GlobalPathsConfig),
    ("paths", ProjectPathsConfig),
    ("proxy", ProxyConfig),
    ("server", ServerConfig),
    ("ai", GlobalAIConfig),
    ("ai", ProjectAIConfig),
    ("compress", GlobalCompressConfig),
    ("compress", ProjectCompressConfig),
    ("analyze", AnalyzeConfig),
    ("naming", NamingConfig),
    ("ui", UiConfig),
    ("script", ScriptConfig),
    ("plan", PlanConfig),
    ("export", ExportConfig),
    ("whisper", GlobalWhisperConfig),
    ("whisper", ProjectWhisperConfig),
    ("preview.subtitles", PreviewSubtitlesConfig),
]


def _all_dc_fields() -> list[tuple[str, list[str]]]:
    """Return (prefix, field_names) for each sub-dataclass in AppConfig."""
    return [(prefix, list(dc_type.__dataclass_fields__)) for prefix, dc_type in _CONFIG_DC_MAP]


def _flatten_descriptions_keys() -> set[str]:
    """Return all concrete (non-pattern) description keys."""
    return {k for k in CONFIG_DESCRIPTIONS if not _KEY_PATTERN.search(k)}


def _pattern_keys() -> set[str]:
    """Return description keys that contain {name} pattern."""
    return {k for k in CONFIG_DESCRIPTIONS if _KEY_PATTERN.search(k)}


def _description_for(path: str) -> str | None:
    """Exact description lookup, including ai.providers/tasks dynamic keys."""
    if path in CONFIG_DESCRIPTIONS:
        return CONFIG_DESCRIPTIONS[path]
    match = re.fullmatch(r"(ai\.(?:providers|tasks))\.[^.]+(\..+)", path)
    if match:
        return CONFIG_DESCRIPTIONS.get(f"{match.group(1)}.{{name}}{match.group(2)}")
    return None


class TestSchemaCoverage:
    def test_all_model_fields_have_descriptions(self):
        """Every field in every config dataclass has an exact description."""
        for prefix, field_names in _all_dc_fields():
            for name in field_names:
                expected_key = f"{prefix}.{name}"
                assert _description_for(expected_key), f"Missing description for {expected_key}"

    def test_every_schema_field_has_a_description(self):
        """Schema fields shown in the UI must all resolve to a description."""
        from clio.config.schema import build_config_schema

        for layer in ("project", "global"):
            for section in build_config_schema()[layer]:
                for field in section["fields"]:
                    path = field["path"]
                    assert _description_for(path), f"Missing description for schema path {path}"

    def test_no_extra_descriptions(self):
        """Every concrete description key maps to an actual dataclass field."""
        flat = _flatten_descriptions_keys()
        field_set: set[str] = set()
        for prefix, field_names in _all_dc_fields():
            for name in field_names:
                field_set.add(f"{prefix}.{name}")
        for key in flat:
            assert key in field_set or key in _EXTRA_DESCRIPTION_KEYS, f"Description key {key} does not match any field"

    def test_descriptions_non_empty(self):
        """All descriptions must have non-empty text content."""
        for key, desc in CONFIG_DESCRIPTIONS.items():
            assert desc and desc.strip(), f"Empty description for {key}"

    def test_no_sensitive_info_in_descriptions(self):
        """Descriptions must not contain API keys, local paths, or IPs."""
        sensitive_patterns = [
            re.compile(r"sk-[a-zA-Z0-9]+", re.IGNORECASE),
            re.compile(r"AIza[0-9A-Za-z_-]+"),
            re.compile(r"[A-Za-z]:\\"),  # Windows drive letter paths
            re.compile(r"/home/"),  # Unix home paths
            re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}"),  # IP addresses
        ]
        for key, desc in CONFIG_DESCRIPTIONS.items():
            for pat in sensitive_patterns:
                assert not pat.search(desc), f"Sensitive content in description for {key}: {desc}"

    def test_pattern_keys_are_plausible(self):
        """{name} pattern keys should match likely dynamic paths from models."""
        patterns = _pattern_keys()
        # ai.providers.{name}.type -> check ProviderConfig fields
        prov_fields = set(ProviderConfig.__dataclass_fields__)
        for pkey in patterns:
            if "providers.{name}" in pkey:
                attr = pkey.split(".{name}.")[-1]
                assert attr in prov_fields, f"Pattern {pkey} doesn't match ProviderConfig field"
            if "tasks.{name}" in pkey:
                attr = pkey.split(".{name}.")[-1]
                assert attr in TaskConfig.__dataclass_fields__, f"Pattern {pkey} doesn't match TaskConfig field"


class TestDescriptionContent:
    def test_provider_timeout_is_not_openai_only(self):
        text = CONFIG_DESCRIPTIONS["ai.providers.{name}.timeout_sec"]
        assert "所有 HTTP 请求" in text
        assert "OpenAI 兼容接口" not in text

    def test_compress_fps_hint_matches_default_and_three_tiers(self):
        from clio.config.models import GlobalCompressConfig

        text = CONFIG_DESCRIPTIONS["compress.fps"]
        assert str(GlobalCompressConfig().fps) in text
        for hint in ("5", "15", "30"):
            assert hint in text
        assert "2-5" not in text
