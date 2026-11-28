"""Tests for clio.config.schema: field grouping, UI types, and codec validation."""

import pytest

from clio.config.models import GlobalCompressConfig
from clio.config.schema import (
    ADVANCED,
    ANALYSIS_QUALITY,
    ANALYSIS_QUALITY_PRESETS,
    BASIC,
    HIDDEN,
    build_config_schema,
)


def _all_fields(layer: str) -> dict[str, dict]:
    schema = build_config_schema()
    out = {}
    for sec in schema[layer]:
        for f in sec["fields"]:
            out[f["path"]] = f
    return out


class TestConfigSchema:
    def test_project_has_expected_sections(self):
        schema = build_config_schema()
        keys = [s["key"] for s in schema["project"]]
        assert "paths" in keys
        assert "compress" in keys
        assert "export" in keys

    def test_global_has_expected_sections(self):
        schema = build_config_schema()
        keys = [s["key"] for s in schema["global"]]
        assert "proxy" in keys
        assert "server" in keys
        assert "compress" in keys
        assert "ui" in keys

    def test_ui_fields_are_basic(self):
        fields = _all_fields("global")
        language = fields["ui.language"]
        assert language["group"] == BASIC
        assert language["ui"] == "select"
        assert language["choices"] == ["zh-CN", "en"]
        assert fields["ui.desktop_notifications"]["group"] == BASIC

    def test_canvas_ratio_is_basic_select(self):
        fields = _all_fields("project")
        f = fields["export.canvas_ratio"]
        assert f["group"] == BASIC
        assert f["ui"] == "select"
        assert "16:9" in f["choices"]

    def test_whisper_language_is_basic_select(self):
        fields = _all_fields("project")
        f = fields["whisper.language"]
        assert f["group"] == BASIC
        assert f["ui"] == "select"

    def test_max_width_is_basic_select_or_number(self):
        fields = _all_fields("project")
        f = fields["compress.max_width"]
        assert f["group"] == BASIC
        assert f["ui"] == "select_or_number"
        assert 640 in f["choices"]

    def test_analyze_window_is_a_basic_quality_field(self):
        fields = _all_fields("project")
        assert fields["analyze.window_max_min"]["group"] == ANALYSIS_QUALITY

    def test_analyze_media_resolution_is_a_basic_quality_select(self):
        fields = _all_fields("project")
        field = fields["analyze.media_resolution"]
        assert field["group"] == ANALYSIS_QUALITY
        assert field["ui"] == "select"
        assert field["choices"] == ["low", "medium", "high"]

    def test_key_quality_fields_do_not_require_the_advanced_toggle(self):
        project = _all_fields("project")
        global_ = _all_fields("global")
        for path in (
            "compress.max_width",
            "compress.min_video_kbps",
            "compress.max_video_kbps",
            "analyze.window_max_min",
            "analyze.window_overlap_sec",
            "analyze.media_resolution",
            "plan.use_transcripts",
        ):
            assert project[path]["group"] in (BASIC, ANALYSIS_QUALITY), path
        assert global_["compress.fps"]["group"] == ANALYSIS_QUALITY

    def test_three_quality_presets_are_exposed_in_the_schema(self):
        schema = build_config_schema()
        presets = schema["presets"]
        assert [p["id"] for p in presets] == ["fast", "balanced", "detailed"]
        for preset in presets:
            assert preset["label_key"].startswith("settings.quality_preset.")
            assert set(preset["values"]) == {"project", "global"}
            assert "compress.fps" in preset["values"]["global"]
            for path in preset["values"]["project"]:
                assert path in _all_fields("project")
            assert "compress.fps" in _all_fields("global")
        assert ANALYSIS_QUALITY_PRESETS is presets

    def test_preview_subtitles_hidden(self):
        fields = _all_fields("project")
        assert fields["preview.subtitles.enabled"]["group"] == HIDDEN
        assert fields["preview.subtitles.font_size"]["group"] == HIDDEN

    def test_compress_codec_is_global_select(self):
        fields = _all_fields("global")
        f = fields["compress.codec"]
        assert f["group"] == ADVANCED
        assert f["ui"] == "select"
        assert f["choices"] == ["libx264", "libx265"]

    def test_proxy_url_visible_when_enabled(self):
        fields = _all_fields("global")
        f = fields["proxy.url"]
        assert f["visible_when"] == {"field": "proxy.enabled", "equals": True}

    def test_schema_is_cached(self):
        assert build_config_schema() is build_config_schema()


class TestCodecValidation:
    def test_accepts_libx264(self):
        GlobalCompressConfig(codec="libx264")  # no exception = valid

    def test_rejects_unknown_codec(self):
        from clio.config.validators import _require_choice

        with pytest.raises(ValueError, match="codec"):
            _require_choice("compress.codec", "mpeg4", ("libx264", "libx265"))
