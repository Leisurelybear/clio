"""Tests for clio/config — pure functions and config loading."""

from __future__ import annotations

import os
from pathlib import Path
from typing import cast

import pytest
import yaml

from clio.config import (
    _load_context,
    _path,
    _resolve_api_key,
    _validate_config,
    deep_merge,
    load_config,
    load_project_config,
)
from clio.config.models import (
    AnalyzeConfig,
    AppConfig,
    ExportConfig,
    GlobalAIConfig,
    GlobalCompressConfig,
    GlobalConfig,
    GlobalWhisperConfig,
    PlanConfig,
    ProjectAIConfig,
    ProjectCompressConfig,
    ProjectConfig,
    ProjectPathsConfig,
    ProjectWhisperConfig,
    ProviderConfig,
    ProxyConfig,
    ScriptConfig,
    ServerConfig,
    TaskConfig,
)

# ── deep_merge ──────────────────────────────────────────────────────


def test_analyze_config_enables_gpmf_by_default():
    assert AnalyzeConfig().use_gpmf is True


def test_analyze_config_defaults_to_two_workers():
    assert AnalyzeConfig().max_workers == 2


def test_server_task_retention_defaults_and_validation():
    server = ServerConfig()
    assert server.task_retention_days == 30
    assert server.task_max_terminal_tasks == 1000
    assert server.task_cleanup_interval_min == 60
    with pytest.raises(ValueError, match="task_retention_days"):
        ServerConfig(task_retention_days=-1)


class TestDeepMerge:
    def test_basic_override(self):
        base = {"a": 1, "b": 2}
        override = {"b": 99}
        assert deep_merge(base, override) == {"a": 1, "b": 99}

    def test_nested_dict_merge(self):
        base = {"a": {"x": 1, "y": 2}, "b": 3}
        override = {"a": {"y": 999, "z": 4}}
        result = deep_merge(base, override)
        assert result == {"a": {"x": 1, "y": 999, "z": 4}, "b": 3}

    def test_new_keys_from_override(self):
        base = {"a": 1}
        override = {"b": 2}
        assert deep_merge(base, override) == {"a": 1, "b": 2}

    def test_non_dict_override(self):
        base = {"a": {"nested": "keep"}}
        override = {"a": "replace"}
        assert deep_merge(base, override) == {"a": "replace"}

    def test_none_override(self):
        base = {"a": 1, "b": 2}
        override = {"a": None}
        assert deep_merge(base, override) == {"a": None, "b": 2}

    def test_empty_override(self):
        base = {"a": 1}
        assert deep_merge(base, {}) == {"a": 1}

    def test_empty_base(self):
        assert deep_merge({}, {"a": 1}) == {"a": 1}

    def test_deeply_nested(self):
        base = {"one": {"two": {"three": 3}}}
        override = {"one": {"two": {"three": 99, "four": 4}}}
        result = deep_merge(base, override)
        assert result == {"one": {"two": {"three": 99, "four": 4}}}

    def test_does_not_mutate_inputs(self):
        base = {"a": {"b": 1}}
        override = {"a": {"b": 2}}
        deep_merge(base, override)
        assert base == {"a": {"b": 1}}
        assert override == {"a": {"b": 2}}

    def test_list_replaced_not_merged(self):
        base = {"items": [1, 2, 3]}
        override = {"items": [4, 5]}
        assert deep_merge(base, override) == {"items": [4, 5]}


# ── _path ───────────────────────────────────────────────────────────


class TestPath:
    def test_none_raises(self):
        with pytest.raises(ValueError, match="路径不能为空"):
            _path(None)

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="路径不能为空"):
            _path("")

    def test_absolute_path(self):
        result = _path("/some/absolute/path")
        assert result == Path("/some/absolute/path").resolve()

    def test_relative_with_base(self):
        base = Path("/base")
        result = _path("sub/file.txt", base)
        assert result == (base / "sub/file.txt").resolve()

    def test_relative_without_base(self):
        result = _path("relative/path")
        assert result == Path("relative/path").resolve()


# ── _resolve_api_key ───────────────────────────────────────────────


class TestResolveApiKey:
    def test_env_var_takes_priority(self, monkeypatch):
        monkeypatch.setenv("MY_KEY", "env_value")
        raw = {"api_key_env": "MY_KEY", "api_key": "inline_value"}
        assert _resolve_api_key(raw) == "env_value"

    def test_env_var_missing_falls_to_inline(self):
        raw = {"api_key_env": "NONEXISTENT_VAR", "api_key": "inline_value"}
        assert _resolve_api_key(raw) == "inline_value"

    def test_no_env_var_returns_inline(self):
        raw = {"api_key": "direct_key"}
        assert _resolve_api_key(raw) == "direct_key"

    def test_empty_env_name_returns_inline(self):
        raw = {"api_key_env": "", "api_key": "fallback"}
        assert _resolve_api_key(raw) == "fallback"


# ── _load_context ──────────────────────────────────────────────────


class TestLoadContext:
    def test_inline_takes_priority(self, tmp_path):
        ai_raw = {"context": "inline text", "context_file": "ignored.md"}
        assert _load_context(ai_raw, tmp_path) == "inline text"

    def test_context_file_resolved_from_base(self, tmp_path):
        ctx_file = tmp_path / "mycontext.md"
        ctx_file.write_text("file content", encoding="utf-8")
        ai_raw = {"context_file": "mycontext.md"}
        assert _load_context(ai_raw, tmp_path) == "file content"

    def test_context_file_from_project_dir_first(self, tmp_path):
        base = tmp_path / "config_dir"
        base.mkdir()
        proj = tmp_path / "project_dir"
        proj.mkdir()
        (proj / "ctx.md").write_text("project context", encoding="utf-8")

        ai_raw = {"context_file": "ctx.md"}
        result = _load_context(ai_raw, base, project_dir=proj)
        assert result == "project context"

    def test_fallback_to_base_when_not_in_project(self, tmp_path):
        base = tmp_path / "config_dir"
        base.mkdir()
        (base / "ctx.md").write_text("base context", encoding="utf-8")

        ai_raw = {"context_file": "ctx.md"}
        result = _load_context(ai_raw, base, project_dir=tmp_path / "nonexistent")
        assert result == "base context"

    def test_missing_file_returns_empty(self, tmp_path):
        ai_raw = {"context_file": "does_not_exist.md"}
        assert _load_context(ai_raw, tmp_path) == ""

    def test_no_context_configured(self, tmp_path):
        assert _load_context({}, tmp_path) == ""

    def test_context_file_parent_escape_rejected(self, tmp_path):
        """GAP-P1-01: context_file must not read files outside the trusted root."""
        secret = tmp_path / "secret.md"
        secret.write_text("LEAKED", encoding="utf-8")
        base = tmp_path / "cfg"
        base.mkdir()
        ai_raw = {"context_file": "../secret.md"}
        with pytest.raises(ValueError, match=r"escapes root|symlink not allowed"):
            _load_context(ai_raw, base)

    def test_context_file_absolute_outside_rejected(self, tmp_path):
        secret = tmp_path / "secret.md"
        secret.write_text("LEAKED", encoding="utf-8")
        base = tmp_path / "cfg"
        base.mkdir()
        ai_raw = {"context_file": str(secret)}
        with pytest.raises(ValueError, match=r"escapes root|symlink not allowed"):
            _load_context(ai_raw, base)

    def test_context_file_symlink_rejected(self, tmp_path):
        secret = tmp_path / "secret.md"
        secret.write_text("LEAKED", encoding="utf-8")
        base = tmp_path / "cfg"
        base.mkdir()
        link = base / "ctx.md"
        try:
            link.symlink_to(secret)
        except OSError:
            pytest.skip("symlink creation not permitted on this host")
        ai_raw = {"context_file": "ctx.md"}
        with pytest.raises(ValueError, match=r"^symlink not allowed:"):
            _load_context(ai_raw, base)


# ── _validate_config ────────────────────────────────────────────────


class TestValidateConfig:
    def test_valid_config_passes(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(
                ai=GlobalAIConfig(
                    providers={"gemini": ProviderConfig(name="gemini", type="gemini", api_key="k")},
                ),
            ),
            project_cfg=ProjectConfig(
                ai=ProjectAIConfig(
                    tasks={"task": TaskConfig(provider="gemini", model="m")},
                ),
            ),
        )
        _validate_config(cfg)

    def test_proxy_enabled_no_url_raises(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(
                proxy=ProxyConfig(enabled=True, url=""),
            ),
        )
        with pytest.raises(ValueError, match="proxy"):
            _validate_config(cfg)

    def test_subdir_absolute_escapes_root(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(analyze=AnalyzeConfig(compressed_subdir="/etc/passwd")),
        )
        with pytest.raises(ValueError, match="compressed_subdir"):
            _validate_config(cfg)

    def test_subdir_dotdot_escapes_root(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(plan=PlanConfig(plans_subdir="../outside")),
        )
        with pytest.raises(ValueError, match="plans_subdir"):
            _validate_config(cfg)

    def test_subdir_tilde_accepted_only_as_relative(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(whisper=ProjectWhisperConfig(transcripts_subdir="~/home")),
        )
        with pytest.raises(ValueError, match="transcripts_subdir"):
            _validate_config(cfg)

    def test_subdir_depth_allowed(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(script=ScriptConfig(scripts_subdir="nested/deep")),
        )
        _validate_config(cfg)

    def test_output_subdir_symlink_rejected_at_join(self, tmp_path: Path):
        """GAP-P1-03: join-time containment must reject a planted subdir symlink."""
        out = tmp_path / "out"
        out.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (out / "compressed").symlink_to(outside)
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(paths=ProjectPathsConfig(output_dir=out)),
        )
        with pytest.raises(ValueError, match=r"^symlink not allowed:"):
            _ = cfg.compressed_dir

    def test_output_subdir_join_stays_inside_root(self, tmp_path: Path):
        out = tmp_path / "out"
        out.mkdir()
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(
                paths=ProjectPathsConfig(output_dir=out),
                script=ScriptConfig(scripts_subdir="nested/deep"),
            ),
        )
        assert cfg.scripts_dir == (out / "nested" / "deep").resolve()

    def test_task_refers_to_nonexistent_provider(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(
                ai=GlobalAIConfig(
                    providers={"gemini": ProviderConfig(name="gemini", type="gemini", api_key="k")},
                ),
            ),
            project_cfg=ProjectConfig(
                ai=ProjectAIConfig(
                    tasks={"task": TaskConfig(provider="nonexistent", model="m")},
                ),
            ),
        )
        with pytest.raises(ValueError, match="task"):
            _validate_config(cfg)

    def test_empty_provider_set_with_task(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(
                ai=ProjectAIConfig(
                    tasks={"task": TaskConfig(provider="some_provider", model="m")},
                ),
            ),
        )
        with pytest.raises(ValueError, match="<无>"):
            _validate_config(cfg)

    def test_rejects_out_of_range_task_temperature(self):
        provider = ProviderConfig(
            name="deepseek",
            type="openai",
            api_key="k",
            base_url="https://api.deepseek.com/v1",
            models=["deepseek-chat"],
        )
        cfg = AppConfig(
            global_cfg=GlobalConfig(ai=GlobalAIConfig(providers={"deepseek": provider})),
            project_cfg=ProjectConfig(
                ai=ProjectAIConfig(
                    tasks={
                        "voiceover": TaskConfig(provider="deepseek", model="deepseek-chat", temperature=-0.1),
                    },
                ),
            ),
        )
        with pytest.raises(ValueError, match=r"ai\.tasks\.voiceover\.temperature"):
            _validate_config(cfg)

    def test_rejects_non_positive_task_timeout(self):
        provider = ProviderConfig(
            name="deepseek",
            type="openai",
            api_key="k",
            base_url="https://api.deepseek.com/v1",
            models=["deepseek-chat"],
        )
        cfg = AppConfig(
            global_cfg=GlobalConfig(ai=GlobalAIConfig(providers={"deepseek": provider})),
            project_cfg=ProjectConfig(
                ai=ProjectAIConfig(
                    tasks={
                        "vlog_plan": TaskConfig(provider="deepseek", model="deepseek-chat", timeout_sec=0),
                    },
                ),
            ),
        )
        with pytest.raises(ValueError, match=r"ai\.tasks\.vlog_plan\.timeout_sec"):
            _validate_config(cfg)

    def test_task_model_outside_provider_models_is_warning_not_fatal(self, caplog):
        """R-040 F-2: a bound model outside the provider's declared list must not crash load."""
        provider = ProviderConfig(
            name="deepseek",
            type="openai",
            api_key="k",
            models=["deepseek-chat", "deepseek-reasoner"],
        )
        cfg = AppConfig(
            global_cfg=GlobalConfig(ai=GlobalAIConfig(providers={"deepseek": provider})),
            project_cfg=ProjectConfig(
                ai=ProjectAIConfig(
                    tasks={"voiceover": TaskConfig(provider="deepseek", model="deepseek-v4-flash")},
                ),
            ),
        )
        with caplog.at_level("WARNING", logger="clio.config"):
            _validate_config(cfg)
        assert any("deepseek-v4-flash" in r.message for r in caplog.records), caplog.text

    @pytest.mark.parametrize("fps,crf", [(0, 32), (15, -1), (15, 52)])
    def test_rejects_invalid_global_compress_values(self, fps, crf):
        cfg = AppConfig(global_cfg=GlobalConfig(compress=GlobalCompressConfig(fps=fps, crf=crf)))
        with pytest.raises(ValueError, match="compress"):
            _validate_config(cfg)

    @pytest.mark.parametrize("timeout,poll", [(0, 5), (120, 0)])
    def test_rejects_non_positive_gemini_timing(self, timeout, poll):
        provider = ProviderConfig(
            name="gemini",
            type="gemini",
            api_key="k",
            timeout_sec=timeout,
            poll_interval_sec=poll,
        )
        cfg = AppConfig(global_cfg=GlobalConfig(ai=GlobalAIConfig(providers={"gemini": provider})))
        with pytest.raises(ValueError, match="ai.providers.gemini"):
            _validate_config(cfg)

    def test_rejects_non_positive_gemini_upload_limit(self):
        provider = ProviderConfig(name="gemini", type="gemini", api_key="k", video_upload_max_mb=0)
        cfg = AppConfig(global_cfg=GlobalConfig(ai=GlobalAIConfig(providers={"gemini": provider})))
        with pytest.raises(ValueError, match="video_upload_max_mb"):
            _validate_config(cfg)

    def test_non_gemini_upload_limit_is_not_rejected(self):
        provider = ProviderConfig(
            name="deepseek",
            type="openai",
            api_key="k",
            base_url="https://api.deepseek.com/v1",
            video_upload_max_mb=0,
        )
        cfg = AppConfig(global_cfg=GlobalConfig(ai=GlobalAIConfig(providers={"deepseek": provider})))
        _validate_config(cfg)

    def test_ollama_provider_without_api_key_is_valid(self):
        provider = ProviderConfig(
            name="ollama",
            type="ollama",
            api_key="",
            base_url="http://localhost:11434/v1",
        )
        cfg = AppConfig(global_cfg=GlobalConfig(ai=GlobalAIConfig(providers={"ollama": provider})))
        _validate_config(cfg)

    def test_rejects_unknown_canvas_ratio(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(export=ExportConfig(canvas_ratio="4:3")),
        )
        with pytest.raises(ValueError, match="canvas_ratio"):
            _validate_config(cfg)

    def test_validates_project_whisper_values(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(whisper=ProjectWhisperConfig(device="gpu")),
        )
        with pytest.raises(ValueError, match="whisper.device"):
            _validate_config(cfg)

    # ── load_config ─────────────────────────────────────────────────────

    @pytest.mark.parametrize(
        ("field_name", "mutate"),
        [
            ("analyze.max_workers", lambda cfg: setattr(cfg.project_cfg.analyze, "max_workers", 0)),
            ("compress.target_size_mb", lambda cfg: setattr(cfg.project_cfg.compress, "target_size_mb", -1)),
            ("compress.max_width", lambda cfg: setattr(cfg.project_cfg.compress, "max_width", 0)),
            ("compress.min_video_kbps", lambda cfg: setattr(cfg.project_cfg.compress, "min_video_kbps", 0)),
            ("compress.max_video_kbps", lambda cfg: setattr(cfg.project_cfg.compress, "max_video_kbps", 0)),
            ("naming.index_width", lambda cfg: setattr(cfg.global_cfg.naming, "index_width", 0)),
            ("ai.provider_ttl_min", lambda cfg: setattr(cfg.global_cfg.ai, "provider_ttl_min", -1)),
            (
                "ai.providers.gemini.requests_per_minute",
                lambda cfg: setattr(cfg.global_cfg.ai.providers["gemini"], "requests_per_minute", -1),
            ),
            (
                "ai.providers.gemini.retry_attempts",
                lambda cfg: setattr(cfg.global_cfg.ai.providers["gemini"], "retry_attempts", -1),
            ),
            (
                "ai.providers.gemini.max_tokens",
                lambda cfg: setattr(cfg.global_cfg.ai.providers["gemini"], "max_tokens", -1),
            ),
            (
                "ai.providers.gemini.prompt_price_per_1m_usd",
                lambda cfg: setattr(cfg.global_cfg.ai.providers["gemini"], "prompt_price_per_1m_usd", -1.0),
            ),
            (
                "ai.providers.gemini.completion_price_per_1m_usd",
                lambda cfg: setattr(cfg.global_cfg.ai.providers["gemini"], "completion_price_per_1m_usd", -1.0),
            ),
        ],
    )
    def test_numeric_ranges_are_validated(self, field_name, mutate):
        cfg = AppConfig(
            global_cfg=GlobalConfig(
                ai=GlobalAIConfig(
                    providers={"gemini": ProviderConfig(name="gemini", type="gemini", api_key="k")},
                ),
            ),
            project_cfg=ProjectConfig(
                ai=ProjectAIConfig(
                    tasks={"task": TaskConfig(provider="gemini", model="m")},
                ),
            ),
        )
        mutate(cfg)

        with pytest.raises(ValueError, match=field_name.replace(".", r"\.")):
            _validate_config(cfg)

    def test_zero_target_size_selects_crf_mode(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(compress=GlobalCompressConfig(crf=21)),
            project_cfg=ProjectConfig(compress=ProjectCompressConfig(target_size_mb=0)),
        )

        _validate_config(cfg)

        assert cfg.compress.target_size_mb == 0
        assert cfg.compress.crf == 21

    def test_rejects_min_video_kbps_above_max(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(compress=ProjectCompressConfig(min_video_kbps=9000, max_video_kbps=8000)),
        )

        with pytest.raises(ValueError, match=r"compress\.min_video_kbps.*compress\.max_video_kbps"):
            _validate_config(cfg)

    def test_project_loads_and_exposes_bitrate_limits(self, tmp_path: Path):
        project = tmp_path / "project"
        project.mkdir()
        (project / "project.yaml").write_text(
            "compress:\n  min_video_kbps: 1200\n  max_video_kbps: 6000\n",
            encoding="utf-8",
        )

        project_cfg = load_project_config(project)
        assert project_cfg is not None
        cfg = AppConfig(global_cfg=GlobalConfig(), project_cfg=project_cfg)

        assert cfg.compress.min_video_kbps == 1200
        assert cfg.compress.max_video_kbps == 6000

    def test_rejects_unknown_analyze_media_resolution(self):
        cfg = AppConfig(
            global_cfg=GlobalConfig(),
            project_cfg=ProjectConfig(analyze=AnalyzeConfig(media_resolution="ultra")),
        )

        with pytest.raises(ValueError, match=r"analyze\.media_resolution must be one of low, medium, high"):
            _validate_config(cfg)

    def test_non_numeric_value_raises_value_error(self):
        """A quoted number must not leak a TypeError comparison message."""
        project = ProjectConfig(compress=ProjectCompressConfig(max_width=cast(int, "1280")))
        cfg = AppConfig(global_cfg=GlobalConfig(), project_cfg=project)

        with pytest.raises(ValueError, match=r"compress\.max_width must be a number"):
            _validate_config(cfg)


class TestAppConfigCache:
    def test_replacing_global_config_invalidates_combined_sections(self):
        cfg = AppConfig(global_cfg=GlobalConfig())
        initial_ai = cfg.ai
        initial_compress = cfg.compress
        initial_whisper = cfg.whisper

        cfg.global_cfg = GlobalConfig(
            ai=GlobalAIConfig(providers={"ollama": ProviderConfig(name="ollama", type="ollama")}),
            compress=GlobalCompressConfig(crf=18),
            whisper=GlobalWhisperConfig(hf_endpoint="https://example.invalid"),
        )

        assert cfg.ai is not initial_ai
        assert cfg.compress is not initial_compress
        assert cfg.whisper is not initial_whisper
        assert cfg.compress.crf == 18
        assert cfg.whisper.hf_endpoint == "https://example.invalid"


class TestLoadConfig:
    def test_minimal_config(self, tmp_config):
        cfg = load_config(tmp_config / "config.yaml")
        assert isinstance(cfg, AppConfig)
        assert cfg.compress.fps == 15
        assert cfg.compress.target_size_mb == 5
        assert cfg.compress.remove_audio is False
        assert cfg.analyze.media_resolution == "medium"
        assert cfg.proxy.enabled is False

    def test_explicit_remove_audio_true_is_preserved(self, tmp_config):
        cfg_path = tmp_config / "config.yaml"
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        raw["compress"]["remove_audio"] = True
        cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

        cfg = load_config(cfg_path)

        assert cfg.compress.remove_audio is True
        assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["compress"]["remove_audio"] is True

    def test_missing_defaults_are_not_materialized_into_yaml(self, tmp_config):
        cfg_path = tmp_config / "config.yaml"
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        raw["compress"]["remove_audio"] = True
        raw["compress"].pop("fps", None)
        original = yaml.safe_dump(raw)
        cfg_path.write_text(original, encoding="utf-8")

        cfg = load_config(cfg_path)

        assert cfg.compress.fps == 15
        assert cfg.compress.remove_audio is True
        assert cfg_path.read_text(encoding="utf-8") == original

    def test_missing_file_raises(self, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        missing = blocker / "config.yaml"
        with pytest.raises(FileNotFoundError):
            load_config(missing)

    def test_example_config_path_resolves_repo_root(self):
        from clio.config.loader import _example_config_path

        path = _example_config_path()
        assert path is not None
        assert path.is_file()
        assert path.name == "config.example.yaml"
        example_data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert example_data["config_version"] == "V2"
        assert example_data["ai"]["default_tasks"]["video_analyze"]["temperature"] == 0.2
        assert example_data["ai"]["providers"]["gemini"]["requests_per_minute"] == 30
        assert "ai:" in path.read_text(encoding="utf-8")

    def test_example_configs_use_current_official_model_bindings(self):
        from clio.config.loader import _example_config_path

        global_example = _example_config_path()
        assert global_example is not None
        global_data = yaml.safe_load(global_example.read_text(encoding="utf-8"))
        assert global_data["ai"]["default_tasks"]["voiceover"]["model"] == "deepseek-flash"
        assert global_data["ai"]["default_tasks"]["vlog_plan"]["model"] == "deepseek-v4-pro"
        assert global_data["ai"]["default_tasks"]["vlog_plan"]["timeout_sec"] == 300
        assert "temperature" not in global_data["ai"]["default_tasks"]["vlog_plan"]
        assert global_data["ai"]["providers"]["deepseek"]["models"] == ["deepseek-flash", "deepseek-v4-pro"]

        project_example = global_example.parent / "docs" / "project.example.yaml"
        project_data = yaml.safe_load(project_example.read_text(encoding="utf-8"))
        assert project_data["ai"]["tasks"]["voiceover"]["model"] == "deepseek-flash"
        assert project_data["ai"]["tasks"]["vlog_plan"]["model"] == "deepseek-v4-pro"
        assert project_data["ai"]["tasks"]["vlog_plan"]["timeout_sec"] == 300
        assert project_data["ai"]["tasks"]["video_analyze"]["temperature"] == 0.2
        assert project_data["analyze"]["max_workers"] == 2

    def test_auto_generates_missing_config(self, tmp_path):
        target = tmp_path / "nested" / "config.yaml"
        cfg = load_config(target)
        assert target.is_file()
        assert "ai:" in target.read_text(encoding="utf-8")
        assert cfg.compress.fps == 15
        assert cfg.proxy.enabled is False
        assert not target.with_suffix(".yaml.bak").exists()

    def test_missing_file_raises_when_generation_blocked(self, tmp_path):
        blocker = tmp_path / "blocker"
        blocker.write_text("x", encoding="utf-8")
        missing = blocker / "config.yaml"
        with pytest.raises(FileNotFoundError):
            load_config(missing)

    def test_quoted_scalars_are_coerced_on_load(self, tmp_config):
        raw = yaml.safe_load((tmp_config / "project.yaml").read_text(encoding="utf-8"))
        raw["compress"] = {"target_size_mb": "7", "max_width": "1280"}
        raw["analyze"] = {
            "max_workers": "2",
            "skip_existing": "false",
            "use_gpmf": "true",
            "media_resolution": "high",
        }
        raw["script"] = {"target_words": "100"}
        raw["plan"] = {"max_clips_per_day": "6", "max_segments": "9", "use_transcripts": "false"}
        raw["whisper"] = {"enabled": "false", "max_segments_per_clip": "3"}
        raw["preview"] = {"subtitles": {"max_lines": "3", "pos_x": "25"}}
        (tmp_config / "project.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")

        cfg = load_config(tmp_config / "config.yaml", project_dir=tmp_config)

        assert cfg.project_cfg is not None
        assert cfg.compress.target_size_mb == 7.0
        assert cfg.compress.max_width == 1280
        assert cfg.analyze.max_workers == 2
        assert cfg.analyze.skip_existing is False
        assert cfg.analyze.use_gpmf is True
        assert cfg.analyze.media_resolution == "high"
        assert cfg.script.target_words == 100
        assert cfg.plan.max_clips_per_day == 6
        assert cfg.plan.max_segments == 9
        assert cfg.plan.use_transcripts is False
        assert cfg.whisper.enabled is False
        assert cfg.whisper.max_segments_per_clip == 3
        assert cfg.preview.subtitles.max_lines == 3
        assert cfg.preview.subtitles.pos_x == 25

    def test_quoted_global_scalars_are_coerced_on_load(self, tmp_config):
        raw = yaml.safe_load((tmp_config / "config.yaml").read_text(encoding="utf-8"))
        raw["naming"] = {"index_width": "4"}
        raw["compress"] = {"fps": "20", "crf": "30", "remove_audio": "false"}
        raw["ui"] = {"language": "en", "desktop_notifications": "true"}
        raw["server"] = {"access_log_body_bytes": "1024"}
        raw["ai"]["provider_ttl_min"] = "30"
        raw["ai"]["debug_print_prompt"] = "yes"
        raw["ai"]["providers"]["gemini"].update(
            {
                "timeout_sec": "90",
                "retry_attempts": "3",
                "prompt_price_per_1m_usd": "0.5",
                "completion_price_per_1m_usd": "1.25",
            }
        )
        (tmp_config / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")

        cfg = load_config(tmp_config / "config.yaml", project_dir=tmp_config)

        assert cfg.naming.index_width == 4
        assert cfg.compress.fps == 20
        assert cfg.compress.crf == 30
        assert cfg.compress.remove_audio is False
        assert cfg.ui.language == "en"
        assert cfg.ui.desktop_notifications is True
        assert cfg.server.access_log_body_bytes == 1024
        assert cfg.ai.provider_ttl_min == 30
        assert cfg.ai.debug_print_prompt is True
        gemini = cfg.ai.providers["gemini"]
        assert gemini.timeout_sec == 90.0
        assert gemini.retry_attempts == 3
        assert gemini.prompt_price_per_1m_usd == 0.5
        assert gemini.completion_price_per_1m_usd == 1.25

    def test_uncastable_scalar_still_reports_readable_error(self, tmp_config):
        raw = yaml.safe_load((tmp_config / "project.yaml").read_text(encoding="utf-8"))
        raw["compress"] = {"max_width": "wide"}
        (tmp_config / "project.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")

        with pytest.raises(ValueError, match=r"compress\.max_width must be a number"):
            load_config(tmp_config / "config.yaml", project_dir=tmp_config)

    def test_provider_ttl_min_from_config(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "paths:\n  input_dir: .\n  output_dir: ./output\n"
            "proxy:\n  enabled: false\n"
            "ai:\n  provider_ttl_min: 120\n"
            "  providers:\n    g:\n      type: gemini\n      api_key: k\n"
            "  tasks:\n    t:\n      provider: g\n      model: m\n",
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        assert cfg.ai.provider_ttl_min == 120

    def test_provider_ttl_min_default(self, tmp_config):
        cfg = load_config(tmp_config / "config.yaml")
        assert cfg.ai.provider_ttl_min == 60

    def test_provider_models_list(self, tmp_config):
        cfg = load_config(tmp_config / "config.yaml")
        g = cfg.ai.providers.get("gemini")
        assert g is not None
        assert g.models == ["gemini-2.5-flash", "gemini-2.0-flash"]

    def test_provider_upload_limit_default_and_override(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "proxy:\n  enabled: false\n"
            "ai:\n  providers:\n    g:\n      type: gemini\n      api_key: k\n"
            "  tasks:\n    t:\n      provider: g\n      model: m\n",
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        assert cfg.ai.providers["g"].video_upload_max_mb == 200

        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        raw["ai"]["providers"]["g"]["video_upload_max_mb"] = "300"
        cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        cfg = load_config(cfg_path)
        assert cfg.ai.providers["g"].video_upload_max_mb == 300

    def test_provider_models_defaults_to_empty(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "proxy:\n  enabled: false\n"
            "ai:\n  providers:\n    g:\n      type: gemini\n      api_key: k\n"
            "  tasks:\n    t:\n      provider: g\n      model: m\n",
            encoding="utf-8",
        )
        cfg = load_config(cfg_path)
        assert cfg.ai.providers["g"].models == []

    def test_with_project_dir_no_project_yaml(self, tmp_config):
        """project_dir without project.yaml returns base config."""
        cfg = load_config(tmp_config / "config.yaml", project_dir=tmp_config)
        assert cfg.compress.fps == 15

    def test_with_project_dir_and_project_yaml(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "compress:\n  fps: 15\n  target_size_mb: 5\nproxy:\n  enabled: false\n",
            encoding="utf-8",
        )
        proj_yaml = tmp_path / "project.yaml"
        proj_yaml.write_text("compress:\n  fps: 30\n", encoding="utf-8")

        cfg = load_config(cfg_path, project_dir=tmp_path)
        assert cfg.compress.fps == 15  # global-only field, project override ignored
        assert cfg.compress.target_size_mb == 5  # inherited

    def test_malformed_global_yaml_raises_readable_error(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text("proxy: [\n", encoding="utf-8")

        with pytest.raises(ValueError, match="配置文件解析失败") as exc_info:
            load_config(cfg_path)

        assert str(cfg_path) in str(exc_info.value)

    def test_non_mapping_global_yaml_raises_readable_error(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text("- not-a-mapping\n", encoding="utf-8")

        with pytest.raises(ValueError, match="根节点必须是映射") as exc_info:
            load_config(cfg_path)

        assert str(cfg_path) in str(exc_info.value)

    def test_malformed_project_yaml_raises_readable_error(self, tmp_path):
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text("proxy:\n  enabled: false\n", encoding="utf-8")
        project_path = tmp_path / "project.yaml"
        project_path.write_text("plan: [\n", encoding="utf-8")

        with pytest.raises(ValueError, match="配置文件解析失败") as exc_info:
            load_config(cfg_path, project_dir=tmp_path)

        assert str(project_path) in str(exc_info.value)

    def test_project_context_file_resolved_correctly(self, tmp_path):
        """context_file in project.yaml resolves relative to project_dir."""
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            "ai:\n  providers:\n    g:\n      type: gemini\n      api_key: k\n"
            "  tasks:\n    t:\n      provider: g\n      model: m\n"
            "proxy:\n  enabled: false\n",
            encoding="utf-8",
        )
        proj_dir = tmp_path / "project"
        proj_dir.mkdir()
        (proj_dir / "ctx.md").write_text("project specific", encoding="utf-8")
        (proj_dir / "project.yaml").write_text("ai:\n  context_file: ctx.md\n", encoding="utf-8")

        cfg = load_config(cfg_path, project_dir=proj_dir)
        assert cfg.ai.context == "project specific"


# ── ProjectWhisperConfig ─────────────────────────────────────────────


class TestProjectWhisperConfig:
    def test_defaults(self):
        cfg = ProjectWhisperConfig()
        assert cfg.enabled is True
        assert cfg.model_size == "medium"
        assert cfg.language == "zh"
        assert cfg.device == "auto"
        assert cfg.max_segments_per_clip == 5
        assert cfg.transcripts_subdir == "transcripts"

    def test_custom_values(self):
        cfg = ProjectWhisperConfig(enabled=True, model_size="small", language="en", device="cpu")
        assert cfg.enabled is True
        assert cfg.model_size == "small"
        assert cfg.language == "en"
        assert cfg.device == "cpu"

    def test_invalid_model_size_raises(self):
        with pytest.raises(ValueError):
            ProjectWhisperConfig(model_size="invalid").sanitize()

    def test_invalid_language_raises(self):
        with pytest.raises(ValueError):
            ProjectWhisperConfig(language="fr").sanitize()

    def test_invalid_device_raises(self):
        with pytest.raises(ValueError):
            ProjectWhisperConfig(device="gpu").sanitize()

    def test_zero_clips_raises(self):
        with pytest.raises(ValueError):
            cfg = ProjectWhisperConfig(max_segments_per_clip=0)
            cfg.sanitize()

    def test_auto_language_accepted(self):
        cfg = ProjectWhisperConfig(language="auto")
        cfg.sanitize()
        assert cfg.language == "auto"


# ── _load_dotenv ────────────────────────────────────────────────────


class TestLoadDotenv:
    def test_parse_dotenv_matches_loader_rules(self):
        from clio.config.loader import parse_dotenv

        assert parse_dotenv('export A = "one"\nB=two\n# C=ignored\ninvalid key=x\n') == {
            "A": "one",
            "B": "two",
        }

    def test_override_false_skips_existing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("EXISTING_KEY", "old")
        (tmp_path / ".env").write_text("EXISTING_KEY=new\n", encoding="utf-8")
        from clio.config.loader import _load_dotenv

        _load_dotenv(tmp_path, override=False)
        assert os.environ["EXISTING_KEY"] == "old"

    def test_override_true_preserves_inherited_value(self, tmp_path, monkeypatch):
        monkeypatch.setenv("EXISTING_KEY", "old")
        (tmp_path / ".env").write_text("EXISTING_KEY=new\n", encoding="utf-8")
        from clio.config.loader import _load_dotenv

        _load_dotenv(tmp_path, override=True)
        assert os.environ["EXISTING_KEY"] == "old"

    def test_override_sets_new_keys(self, tmp_path):
        (tmp_path / ".env").write_text("NEW_KEY=val\n", encoding="utf-8")
        from clio.config.loader import _load_dotenv

        _load_dotenv(tmp_path, override=True)
        assert os.environ["NEW_KEY"] == "val"
        del os.environ["NEW_KEY"]


# ── Helpers ─────────────────────────────────────────────────────────


def create_global_ai(
    providers: dict[str, str] | None = None,
) -> GlobalAIConfig:
    """Helper to build a GlobalAIConfig with provider data class objects."""
    ai = GlobalAIConfig()
    if providers:
        for name, ptype in providers.items():
            ai.providers[name] = ProviderConfig(name=name, type=ptype, api_key="k")
    return ai


def test_validate_global_rejects_bad_provider_type():
    import pytest

    from clio.config.models import GlobalAIConfig, GlobalConfig, ProviderConfig
    from clio.config.validators import validate_global_config

    gc = GlobalConfig(ai=GlobalAIConfig(providers={"x": ProviderConfig(name="x", type="nope")}))
    with pytest.raises(ValueError, match="type"):
        validate_global_config(gc)


def test_validate_global_rejects_zero_timeout():
    from clio.config.models import GlobalAIConfig, GlobalConfig, ProviderConfig
    from clio.config.validators import validate_global_config

    gc = GlobalConfig(
        ai=GlobalAIConfig(
            providers={"g": ProviderConfig(name="g", type="gemini", timeout_sec=0)},
            provider_ttl_min=0,
        )
    )
    with pytest.raises(ValueError, match="timeout_sec"):
        validate_global_config(gc)


def test_preview_subtitles_defaults():
    from clio.config.models import PreviewConfig

    pc = PreviewConfig()
    s = pc.subtitles
    assert s.enabled is True
    assert s.mode == "auto"
    assert s.max_lines == 2
    assert s.max_len_per_line == 16
    assert s.min_font_size == 14
    assert s.scroll_speed == 40
    assert s.font_size == 22
    assert s.font_family == ""
    assert s.font_color == "#ffffff"
    assert s.background == "rgba(0,0,0,0.55)"
    assert s.outline == "0 0 2px rgba(0,0,0,0.8)"
    assert s.pos_x == 50
    assert s.pos_y == 8


def test_validate_preview_subtitles_mode():
    from clio.config.models import PreviewConfig, PreviewSubtitlesConfig

    cfg = AppConfig(
        global_cfg=GlobalConfig(),
        project_cfg=ProjectConfig(
            preview=PreviewConfig(subtitles=PreviewSubtitlesConfig(mode="bad")),
        ),
    )
    with pytest.raises(ValueError, match="preview.subtitles.mode"):
        _validate_config(cfg)


def test_validate_preview_subtitles_pos_range():
    from clio.config.models import PreviewConfig, PreviewSubtitlesConfig

    cfg = AppConfig(
        global_cfg=GlobalConfig(),
        project_cfg=ProjectConfig(
            preview=PreviewConfig(subtitles=PreviewSubtitlesConfig(pos_x=150)),
        ),
    )
    with pytest.raises(ValueError, match="preview.subtitles.pos_x"):
        _validate_config(cfg)

    ok = AppConfig(
        global_cfg=GlobalConfig(),
        project_cfg=ProjectConfig(
            preview=PreviewConfig(subtitles=PreviewSubtitlesConfig(pos_x=50, pos_y=8)),
        ),
    )
    _validate_config(ok)


def test_ui_config_defaults_and_roundtrip(tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("ui:\n  language: en\n  desktop_notifications: true\n", encoding="utf-8")

    cfg = load_config(config_path)

    assert cfg.ui.language == "en"
    assert cfg.ui.desktop_notifications is True


def test_ui_config_defaults_when_missing(tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("proxy:\n  enabled: false\n", encoding="utf-8")

    cfg = load_config(config_path)

    assert cfg.ui.language == "zh-CN"
    assert cfg.ui.desktop_notifications is False


def test_ui_config_rejects_unknown_language(tmp_path: Path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("ui:\n  language: fr\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"ui\.language"):
        load_config(config_path)


def test_null_yaml_sections_load_with_defaults(tmp_path: Path):
    """A `section:` with no value must behave like a missing section."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "config_version: V2\npaths:\nproxy:\nserver:\nnaming:\nui:\nai:\ncompress:\nwhisper:\n",
        encoding="utf-8",
    )
    (tmp_path / "project.yaml").write_text(
        "paths:\nai:\ncompress:\nwhisper:\nanalyze:\nscript:\nplan:\nexport:\npreview:\n",
        encoding="utf-8",
    )

    cfg = load_config(config_path, project_dir=tmp_path)

    assert cfg.paths.ffmpeg == ""
    assert cfg.paths.logs_dir == (tmp_path / "logs").resolve()
    assert cfg.compress.codec == "libx264"
    assert cfg.compress.target_size_mb == 5.0
    assert cfg.whisper.model_size == "medium"
    assert cfg.analyze.compressed_subdir == "compressed"
    assert cfg.preview.subtitles.mode == "auto"


def test_non_mapping_yaml_sections_load_with_defaults(tmp_path: Path):
    """Bad section types must not crash the loader; defaults still apply."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "config_version: V2\n"
        "paths: broken\n"
        "proxy: 42\n"
        "server: [1, 2]\n"
        "naming: nope\n"
        "ui: broken\n"
        "ai: {}\n"
        "compress: 42\n"
        "whisper: [1, 2]\n",
        encoding="utf-8",
    )
    (tmp_path / "project.yaml").write_text(
        "paths: broken\n"
        "ai: {}\n"
        "compress: nope\n"
        "whisper: []\n"
        "analyze: bad\n"
        "script: bad\n"
        "plan: bad\n"
        "export: bad\n"
        "preview: bad\n",
        encoding="utf-8",
    )

    cfg = load_config(config_path, project_dir=tmp_path)

    assert cfg.paths.ffmpeg == ""
    assert cfg.compress.codec == "libx264"
    assert cfg.compress.target_size_mb == 5.0
    assert cfg.whisper.model_size == "medium"
    assert cfg.analyze.compressed_subdir == "compressed"
    assert cfg.preview.subtitles.mode == "auto"
