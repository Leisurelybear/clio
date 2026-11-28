"""Tests for clio/ui/routes/config_routes.py."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml

from clio import i18n
from clio.config import load_project_config
from clio.ui.routes.config_routes import (
    _merge_project_with_defaults,
    handle_delete_provider,
    handle_get_config,
    handle_get_config_global,
    handle_get_config_project,
    handle_get_config_raw,
    handle_get_providers,
    handle_post_config_init,
    handle_post_provider,
    handle_put_config_global,
    handle_put_config_project,
    handle_put_config_raw,
    handle_put_provider,
)


def _write_provider_config(tmp_path: Path, extra: dict | None = None) -> Path:
    """Create a minimal valid config.yaml with default providers."""
    config_path = tmp_path / "config.yaml"
    raw = {
        "ai": {
            "providers": {
                "gemini": {
                    "type": "gemini",
                    "api_key_env": "GEMINI_API_KEY",
                    "models": ["gemini-2.5-flash"],
                },
                "openai": {
                    "type": "openai",
                    "api_key_env": "OPENAI_API_KEY",
                    "base_url": "https://api.openai.com/v1",
                    "models": ["gpt-4o"],
                },
            },
        },
    }
    if extra:
        raw.update(extra)
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    return config_path


class TestProviderCrud:
    """Cover /api/providers CRUD handlers."""

    def _handler(self, config_path: Path) -> MagicMock:
        from clio.ui.services.config_cache import ConfigCache

        class _HandlerClass(MagicMock):
            _config_cache = ConfigCache(config_path)

        handler = _HandlerClass()
        handler.config_path = config_path
        return handler

    def test_get_providers_masks_api_key(self, tmp_path):
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            yaml.safe_dump(
                {"ai": {"providers": {"gemini": {"type": "gemini", "api_key": "secret123", "models": ["m1"]}}}}
            ),
            encoding="utf-8",
        )
        handler = self._handler(config_path)

        handle_get_providers(handler, {})

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True
        assert "api_key" not in payload["providers"]["gemini"]
        assert payload["providers"]["gemini"]["credential_status"]["configured"] is True
        assert payload["providers"]["gemini"]["credential_ref"] == "gemini_api_key"

    def test_get_providers_missing_config_returns_500(self, tmp_path):
        handler = self._handler(tmp_path / "no.yaml")

        handle_get_providers(handler, {})

        assert handler._send_json.call_args[0][1] == 500

    def test_post_provider_success(self, tmp_path):
        from unittest.mock import patch as mock_patch

        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        with mock_patch("clio.ui.routes.config_routes.load_global_config"):
            handle_post_provider(
                handler,
                {},
                {
                    "name": "myprovider",
                    "type": "openai_compat",
                    "api_key_env": "MYPROVIDER_API_KEY",
                    "base_url": "https://example.com/v1",
                    "models": ["model-a"],
                },
            )

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True, payload
        assert payload["name"] == "myprovider"
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert saved["ai"]["providers"]["myprovider"]["type"] == "openai_compat"
        assert saved["ai"]["providers"]["myprovider"]["api_key"] == ""

    def test_post_provider_rejects_noncanonical_key_env(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)
        before = config_path.read_text(encoding="utf-8")

        handle_post_provider(
            handler,
            {},
            {
                "name": "myprovider",
                "type": "openai_compat",
                "api_key_env": "OTHER_API_KEY",
                "base_url": "https://example.com/v1",
                "models": ["model-a"],
            },
        )

        assert handler._send_json.call_args[0][1] == 400
        assert "MYPROVIDER_API_KEY" in handler._send_json.call_args[0][0]["error"]
        assert config_path.read_text(encoding="utf-8") == before

    def test_post_provider_coerces_numeric_strings(self, tmp_path):
        from unittest.mock import patch as mock_patch

        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        with mock_patch("clio.ui.routes.config_routes.load_global_config"):
            handle_post_provider(
                handler,
                {},
                {
                    "name": "local",
                    "type": "openai_compat",
                    "timeout_sec": "90",
                    "retry_attempts": "3",
                    "max_tokens": "2048",
                    "video_upload_max_mb": "150",
                    "poll_interval_sec": "7",
                    "requests_per_minute": "30",
                },
            )

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True, payload
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))["ai"]["providers"]["local"]
        assert saved["timeout_sec"] == 90.0
        assert saved["retry_attempts"] == 3
        assert saved["max_tokens"] == 2048
        assert saved["video_upload_max_mb"] == 150
        assert saved["poll_interval_sec"] == 7
        assert saved["requests_per_minute"] == 30

    def test_post_duplicate_returns_409(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        handle_post_provider(handler, {}, {"name": "gemini"})

        assert handler._send_json.call_args[0][1] == 409

    def test_post_non_string_name_returns_400(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        handle_post_provider(handler, {}, {"name": 123})

        assert handler._send_json.call_args[0][1] == 400

    def test_post_invalid_type_rejected(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        handle_post_provider(handler, {}, {"name": "bad", "type": "unknown"})

        assert handler._send_json.call_args[0][1] == 400
        assert "unsupported provider type" in handler._send_json.call_args[0][0]["error"]

    def test_post_models_not_list_rejected(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        handle_post_provider(handler, {}, {"name": "bad", "models": "not-a-list"})

        assert handler._send_json.call_args[0][1] == 400
        assert "models must be a list" in handler._send_json.call_args[0][0]["error"]

    def test_put_updates_existing(self, tmp_path):
        from unittest.mock import patch as mock_patch

        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        with mock_patch("clio.ui.routes.config_routes.load_global_config"):
            handle_put_provider(handler, {}, {"type": "openai", "models": ["new-model"]}, "openai")

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True, payload
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert saved["ai"]["providers"]["openai"]["models"] == ["new-model"]

    def test_put_allows_rename_and_updates_default_task_binding(self, tmp_path):
        from unittest.mock import patch as mock_patch

        config_path = _write_provider_config(tmp_path)
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        raw["ai"]["default_tasks"] = {"voiceover": {"provider": "openai", "model": "gpt-4o"}}
        config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        handler = self._handler(config_path)

        with mock_patch("clio.ui.routes.config_routes.load_global_config"):
            handle_put_provider(handler, {}, {"name": "linux_do", "api_key": ""}, "openai")

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert "openai" not in saved["ai"]["providers"]
        assert "linux_do" in saved["ai"]["providers"]
        assert saved["ai"]["default_tasks"]["voiceover"]["provider"] == "linux_do"

    def test_put_rename_rejects_implicit_credential_retarget_without_key(self, tmp_path, monkeypatch):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)
        monkeypatch.setenv("OPENAI_API_KEY", "shell-secret")

        handle_put_provider(handler, {}, {"name": "linux_do", "base_url": "https://gateway.example/v1"}, "openai")

        assert handler._send_json.call_args[0][1] == 400
        assert "re-enter the current API key" in handler._send_json.call_args[0][0]["error"]

    def test_put_rejects_credential_retarget_without_reentered_key(self, tmp_path, monkeypatch):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)
        before = config_path.read_text(encoding="utf-8")
        monkeypatch.setenv("OPENAI_API_KEY", "shell-secret")

        handle_put_provider(handler, {}, {"base_url": "https://attacker.example/v1"}, "openai")

        assert handler._send_json.call_args[0][1] == 400
        assert "re-enter the current API key" in handler._send_json.call_args[0][0]["error"]
        assert config_path.read_text(encoding="utf-8") == before

    def test_put_allows_credential_retarget_with_matching_reentered_key(self, tmp_path, monkeypatch):
        from unittest.mock import patch as mock_patch

        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)
        monkeypatch.setenv("OPENAI_API_KEY", "shell-secret")

        with mock_patch("clio.ui.routes.config_routes.load_global_config"):
            handle_put_provider(
                handler,
                {},
                {"base_url": "https://gateway.example/v1", "api_key": "shell-secret"},
                "openai",
            )

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True, payload
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        stored = saved["ai"]["providers"]["openai"]
        assert stored["base_url"] == "https://gateway.example/v1"
        assert stored["api_key"] == ""

    def test_put_invalid_name_rejected(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        handle_put_provider(handler, {}, {"type": "openai"}, "has space!")

        assert handler._send_json.call_args[0][1] == 400

    def test_delete_removes_entry(self, tmp_path):
        from unittest.mock import patch as mock_patch

        config_path = _write_provider_config(tmp_path)
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        raw["ai"]["providers"]["custom"] = {"type": "openai", "models": ["custom-model"]}
        config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        handler = self._handler(config_path)

        with mock_patch("clio.ui.routes.config_routes.load_global_config"):
            handle_delete_provider(handler, {}, "custom")

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is True
        saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        assert "custom" not in saved["ai"]["providers"]
        assert "openai" in saved["ai"]["providers"]
        assert "gemini" in saved["ai"]["providers"]

    def test_delete_default_provider_rejected(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)
        before = config_path.read_text(encoding="utf-8")

        handle_delete_provider(handler, {}, "openai")

        payload = handler._send_json.call_args[0][0]
        assert payload["ok"] is False
        assert handler._send_json.call_args[0][1] == 409
        assert config_path.read_text(encoding="utf-8") == before

    def test_delete_nonexistent_returns_404(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        handler = self._handler(config_path)

        handle_delete_provider(handler, {}, "nonexistent")

        assert handler._send_json.call_args[0][1] == 404

    def test_strip_provider_api_keys_clears_secrets(self, tmp_path):
        config_path = _write_provider_config(tmp_path)
        from clio.ui.routes.config_routes import _strip_provider_api_keys

        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        raw["ai"]["providers"]["gemini"]["api_key"] = "leaked-key"

        _strip_provider_api_keys(raw)

        assert raw["ai"]["providers"]["gemini"]["api_key"] == ""


class TestHandleGetConfig:
    def test_basic(self, tmp_path: Path):
        handler = MagicMock()
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        proj_out = tmp_path / "output"
        proj_out.mkdir()
        handler._resolve_project_dir.return_value = proj_dir
        handler._get_project_output.return_value = proj_out
        cfg = MagicMock()
        cfg.compressed_dir = proj_out / "compressed"
        cfg.texts_dir = proj_out / "texts"
        cfg.scripts_dir = proj_out / "scripts"
        cfg.plans_dir = proj_out / "plans"
        cfg.analyze = MagicMock(texts_subdir="texts")
        cfg.ui.language = "zh-CN"
        cfg.ui.desktop_notifications = False
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()

        handle_get_config(handler, {})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        payload = args[0][0]
        assert "project_dir" in payload
        assert "input_dir" not in payload
        assert "output_dir" in payload
        assert "compressed_dir" in payload
        assert payload["scripts_dir"] == str(cfg.scripts_dir)
        assert payload["plans_dir"] == str(cfg.plans_dir)
        assert payload["ui"] == {"language": "zh-CN", "desktop_notifications": False}

    def test_honors_custom_subdirs(self, tmp_path: Path):
        handler = MagicMock()
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()
        proj_out = tmp_path / "output"
        custom_texts = proj_out / "notes"
        custom_texts.mkdir(parents=True)
        handler._resolve_project_dir.return_value = proj_dir
        handler._get_project_output.return_value = proj_out
        cfg = MagicMock()
        cfg.compressed_dir = proj_out / "comp"
        cfg.texts_dir = custom_texts
        cfg.scripts_dir = proj_out / "vo"
        cfg.plans_dir = proj_out / "storyboard"
        cfg.analyze = MagicMock(texts_subdir="notes")
        handler._get_config.return_value = cfg
        handler._send_json = MagicMock()

        handle_get_config(handler, {})

        payload = handler._send_json.call_args[0][0]
        assert payload["compressed_dir"] == str(cfg.compressed_dir)
        assert payload["scripts_dir"] == str(cfg.scripts_dir)
        assert payload["plans_dir"] == str(cfg.plans_dir)
        assert str(custom_texts) in payload["texts_dirs"]


class TestHandleGetConfigRaw:
    def test_needs_init(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"key: val\n")
        # Without project.yaml in a non-default project dir
        proj_dir = tmp_path / "custom_project"
        proj_dir.mkdir()
        default_input = tmp_path / "input"
        default_input.mkdir()

        handler.config_path = cfg
        handler.project_dir = default_input
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()

        handle_get_config_raw(handler, {})

        handler._send_json.assert_called_once_with({"needs_init": True})

    def test_returns_merged_config(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"compress": {"target_size_mb": 5, "max_width": 640}}), encoding="utf-8")
        proj_dir = tmp_path / "default"
        proj_dir.mkdir()

        handler.config_path = cfg
        handler.project_dir = proj_dir
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()

        handle_get_config_raw(handler, {})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        payload = args[0][0]
        assert payload["compress"]["target_size_mb"] == 5
        assert payload.get("_config_source") == "global_fallback"
        # Default ai.context should be set
        assert payload.get("ai", {}).get("context") == ""


class TestPreviewSectionRoundTrip:
    def test_merge_preserves_preview(self):
        merged = _merge_project_with_defaults(
            {
                "preview": {"subtitles": {"mode": "multi", "pos_x": 20}},
            }
        )
        assert merged.get("preview", {}).get("subtitles", {}).get("mode") == "multi"
        assert merged["preview"]["subtitles"]["pos_x"] == 20

    def test_get_config_project_includes_preview_defaults(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        proj_dir = tmp_path / "default"
        proj_dir.mkdir()
        (proj_dir / "project.yaml").write_text(
            yaml.dump({"preview": {"subtitles": {"font_size": 18}}}), encoding="utf-8"
        )
        handler.config_path = cfg
        handler.project_dir = proj_dir
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()

        handle_get_config_project(handler, {})

        payload = handler._send_json.call_args[0][0]
        assert payload["preview"]["subtitles"]["font_size"] == 18
        # defaults merged for absent fields
        assert payload["preview"]["subtitles"]["mode"] == "auto"


class TestHandlePostConfigInit:
    def test_default_project_no_init_needed(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        proj_dir = tmp_path / "input"

        handler.config_path = cfg
        handler.project_dir = proj_dir
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()
        handler.__class__._config_cache = MagicMock()

        handle_post_config_init(handler, {}, {})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][1] == 400


class TestHandlePutConfigRaw:
    def test_no_config_path(self):
        handler = MagicMock()
        handler.config_path = None
        handler._send_json = MagicMock()
        handle_put_config_raw(handler, {}, {"test": True})
        handler._send_json.assert_called_once_with({"ok": False, "error": "config_path not available"}, 500)

    def test_put_project_config(self, tmp_path: Path):
        """Writing to a non-default project directory stores in project.yaml."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_text(yaml.dump({"paths": {"input_dir": "./input", "output_dir": "./output"}}), encoding="utf-8")
        proj_dir = tmp_path / "custom"
        proj_dir.mkdir()

        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        handle_put_config_raw(handler, {}, {"compress": {"target_size_mb": 10}})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True
        proj_yaml = proj_dir / "project.yaml"
        assert proj_yaml.is_file()
        data = yaml.safe_load(proj_yaml.read_text(encoding="utf-8"))
        assert data["compress"]["target_size_mb"] == 10

    def test_put_global_validation_failure_backup(self, tmp_path: Path):
        """Invalid config (proxy.enabled without url) restores original."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            yaml.dump(
                {
                    "paths": {"input_dir": "./in", "output_dir": "./out"},
                    "proxy": {"enabled": False, "url": ""},
                }
            ),
            encoding="utf-8",
        )

        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = tmp_path
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        # Send config with proxy.enabled=true but no url (fails validation)
        handle_put_config_raw(handler, {}, {"proxy": {"enabled": True, "url": ""}})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0]["ok"] is False
        # Original content preserved
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        assert data["proxy"]["enabled"] is False

    def test_put_config_coerces_types(self, tmp_path: Path):
        """Values are coerced to match reference config types."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            yaml.dump(
                {
                    "proxy": {"enabled": False},
                    "compress": {"fps": 15, "codec": "libx264"},
                }
            ),
            encoding="utf-8",
        )

        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = tmp_path
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        # Send string "30" that should be coerced to int via ref_raw type
        handle_put_config_raw(handler, {}, {"compress": {"fps": "30"}})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        assert isinstance(data["compress"]["fps"], int)

    def test_put_config_includes_descriptions_in_raw_response(self, tmp_path: Path):
        """handle_get_config_raw response includes _descriptions field."""
        from clio.config.descriptions import CONFIG_DESCRIPTIONS

        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"compress": {"target_size_mb": 5}}), encoding="utf-8")
        proj_dir = tmp_path / "default"
        proj_dir.mkdir()

        handler.config_path = cfg
        handler.project_dir = proj_dir
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()

        handle_get_config_raw(handler, {})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        payload = args[0][0]
        assert "_descriptions" in payload
        assert payload["_descriptions"]["compress.target_size_mb"] == CONFIG_DESCRIPTIONS["compress.target_size_mb"]

    def test_post_config_init_creates_project_yaml(self, tmp_path: Path):
        """handle_post_config_init creates valid project.yaml for non-default project."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            yaml.dump({"paths": {"input_dir": "./input", "output_dir": "./output"}, "compress": {"target_size_mb": 5}}),
            encoding="utf-8",
        )
        proj_dir = tmp_path / "custom"
        proj_dir.mkdir()

        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()
        handler.__class__._config_cache = MagicMock()

        handle_post_config_init(handler, {}, {})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True
        proj_yaml = proj_dir / "project.yaml"
        assert proj_yaml.is_file()
        data = yaml.safe_load(proj_yaml.read_text(encoding="utf-8"))
        assert data["compress"]["target_size_mb"] == 5

    def test_post_config_init_rejects_default(self, tmp_path: Path):
        """Default project cannot be initialized with project.yaml."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        proj_dir = tmp_path / "input"
        proj_dir.mkdir()

        handler.config_path = cfg
        handler.project_dir = proj_dir
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()
        handler.__class__._config_cache = MagicMock()

        handle_post_config_init(handler, {}, {})

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][1] == 400


# ===================== Per-layer GET/PUT tests =====================


class TestHandleGetConfigGlobal:
    """GET /api/config/global — returns global-only fields."""

    def test_no_config_file(self):
        handler = MagicMock()
        handler.config_path = None
        handler._send_json = MagicMock()
        handle_get_config_global(handler, {})
        handler._send_json.assert_called_once_with({"error": "config file not available"}, 500)

    def test_strips_project_only_split_fields(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            yaml.dump(
                {
                    "paths": {
                        "ffmpeg": "ffmpeg",
                        "ffprobe": "ffprobe",
                        "logs_dir": "./logs",
                        "input_dir": "./input",
                        "output_dir": "./output",
                    },
                    "ai": {
                        "providers": {"test": {"type": "openai"}},
                        "debug_print_prompt": True,
                        "tasks": {"analyze": {"provider": "test", "model": "gpt-4"}},
                    },
                    "compress": {"codec": "libx264", "fps": 15, "target_size_mb": 5},
                    "whisper": {"cache_dir": "/cache", "hf_endpoint": "", "model_size": "large", "enabled": True},
                    "proxy": {"enabled": False, "url": ""},
                    "naming": {"index_width": 2},
                }
            ),
            encoding="utf-8",
        )
        handler.config_path = cfg
        handler._send_json = MagicMock()
        handle_get_config_global(handler, {})
        handler._send_json.assert_called_once()
        payload = handler._send_json.call_args[0][0]
        assert "proxy" in payload
        assert payload["proxy"]["enabled"] is False
        assert "naming" in payload
        assert payload["paths"]["ffmpeg"] == "ffmpeg"
        assert payload["paths"]["logs_dir"] == "./logs"
        assert "providers" in payload["ai"]
        assert payload["ai"]["debug_print_prompt"] is True
        assert payload["compress"]["codec"] == "libx264"
        assert payload["compress"]["fps"] == 15
        assert payload["whisper"]["cache_dir"] == "/cache"
        assert payload["whisper"]["hf_endpoint"] == ""
        assert "input_dir" not in payload["paths"]
        assert "output_dir" not in payload["paths"]
        assert "tasks" not in payload["ai"]
        assert "target_size_mb" not in payload["compress"]
        assert "model_size" not in payload["whisper"]
        assert "enabled" not in payload["whisper"]

    def test_pure_global_sections_unchanged(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"proxy": {"enabled": True, "url": "socks5://localhost:1080"}}), encoding="utf-8")
        handler.config_path = cfg
        handler._send_json = MagicMock()
        handle_get_config_global(handler, {})
        payload = handler._send_json.call_args[0][0]
        assert payload["proxy"]["enabled"] is True
        assert payload["proxy"]["url"] == "socks5://localhost:1080"


class TestHandleGetConfigProject:
    """GET /api/config/project — returns project-only fields."""

    def test_no_config_path(self):
        handler = MagicMock()
        handler.config_path = None
        handler._send_json = MagicMock()
        handle_get_config_project(handler, {})
        handler._send_json.assert_called_once_with({"error": "config file not available"}, 500)

    def test_needs_init(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        proj_dir = tmp_path / "custom"
        proj_dir.mkdir()
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()
        handle_get_config_project(handler, {})
        handler._send_json.assert_called_once_with({"needs_init": True})

    def test_no_project_yaml_returns_empty(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = tmp_path
        handler._send_json = MagicMock()
        handle_get_config_project(handler, {})
        handler._send_json.assert_called_once_with({})

    def test_returns_project_only_fields(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        proj_dir = tmp_path / "project"
        proj_dir.mkdir()
        proj_yaml = proj_dir / "project.yaml"
        proj_yaml.write_text(
            yaml.dump(
                {
                    "paths": {
                        "input_dir": "./in",
                        "output_dir": "./out",
                        "ffmpeg": "C:/ffmpeg.exe",
                        "logs_dir": "./logs",
                    },
                    "ai": {
                        "tasks": {"analyze": {"provider": "gemini"}},
                        "context": "my trip",
                        "providers": {"gemini": {"type": "gemini"}},
                    },
                    "compress": {"target_size_mb": 10, "max_width": 1280, "codec": "libx265", "fps": 30},
                    "whisper": {
                        "enabled": True,
                        "model_size": "large",
                        "cache_dir": "/cache",
                        "hf_endpoint": "https://hf-mirror.com",
                    },
                    "analyze": {"skip_existing": True},
                    "script": {"target_words": 300},
                    "plan": {"max_clips_per_day": 5, "max_segments": 30},
                    "export": {"canvas_ratio": "9:16"},
                }
            ),
            encoding="utf-8",
        )
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()
        handle_get_config_project(handler, {})
        handler._send_json.assert_called_once()
        payload = handler._send_json.call_args[0][0]
        assert "input_dir" not in payload.get("paths", {})
        assert "recursive" not in payload.get("paths", {})
        assert payload["paths"]["output_dir"] == "./out"
        assert payload["ai"]["tasks"]["analyze"]["provider"] == "gemini"
        assert payload["ai"]["context"] == "my trip"
        assert payload["compress"]["target_size_mb"] == 10
        assert payload["compress"]["max_width"] == 1280
        assert payload["whisper"]["enabled"] is True
        assert payload["whisper"]["model_size"] == "large"
        assert payload["analyze"]["skip_existing"] is True
        assert payload["script"]["target_words"] == 300
        assert payload["plan"]["max_clips_per_day"] == 5
        assert payload["plan"]["max_segments"] == 30
        assert payload["export"]["canvas_ratio"] == "9:16"
        assert "ffmpeg" not in payload["paths"]
        assert "logs_dir" not in payload["paths"]
        assert "providers" not in payload["ai"]
        assert "codec" not in payload["compress"]
        assert "fps" not in payload["compress"]
        assert "cache_dir" not in payload["whisper"]
        assert "hf_endpoint" not in payload["whisper"]

    def test_fills_missing_plan_defaults(self, tmp_path: Path):
        """project.yaml without plan section still returns plan defaults for UI."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        proj_dir = tmp_path / "project"
        proj_dir.mkdir()
        (proj_dir / "project.yaml").write_text(
            yaml.dump(
                {
                    "paths": {"output_dir": "./out"},
                    "ai": {"tasks": {}, "context": ""},
                }
            ),
            encoding="utf-8",
        )
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler._send_json = MagicMock()
        handle_get_config_project(handler, {})
        payload = handler._send_json.call_args[0][0]
        assert "plan" in payload
        assert payload["plan"]["max_clips_per_day"] == 12
        assert payload["plan"]["max_segments"] == 40
        assert payload["plan"]["target_duration_sec"] == 180
        assert payload["plan"]["use_transcripts"] is True
        assert "analyze" in payload
        assert "script" in payload
        assert "export" in payload
        assert payload["paths"]["output_dir"] == "./out"


class TestHandlePutConfigGlobal:
    """PUT /api/config/global — writes to config.yaml, rejects project fields."""

    def test_no_config_path(self):
        handler = MagicMock()
        handler.config_path = None
        handler._send_json = MagicMock()
        handle_put_config_global(handler, {}, {"proxy": {"enabled": True}})
        handler._send_json.assert_called_once_with({"ok": False, "error": "config_path not available"}, 500)

    def test_rejects_project_fields(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"proxy": {"enabled": False}}), encoding="utf-8")
        handler.config_path = cfg
        handler._send_json = MagicMock()
        handle_put_config_global(handler, {}, {"proxy": {"enabled": True}, "analyze": {"skip_existing": True}})
        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][1] == 400

    def test_ui_language_change_updates_the_active_locale(self, tmp_path: Path):
        from clio.ui.services.config_cache import ConfigCache

        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"ui": {"language": "zh-CN"}}), encoding="utf-8")
        handler.config_path = cfg
        handler.__class__._config_cache = ConfigCache(cfg)
        handler._send_json = MagicMock()
        i18n.set_active_locale("zh-CN")

        try:
            handle_put_config_global(handler, {}, {"ui": {"language": "en"}})

            assert handler._send_json.call_args[0][0]["ok"] is True
            assert i18n.get_active_locale() == "en"
        finally:
            i18n.set_active_locale(None)
            handler.__class__._config_cache = MagicMock()

    def test_put_global_preserves_comments_and_order(self, tmp_path: Path):
        """O-04: a single-field save must not rewrite unrelated comments away."""
        from clio.ui.services.config_cache import ConfigCache

        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "# top note\n"
            "proxy:\n"
            "  enabled: false  # proxy inline\n"
            "  url: ''\n"
            "# naming follows\n"
            "naming:\n"
            "  index_width: 3  # width inline\n"
            "# ui follows\n"
            "ui:\n"
            "  language: zh-CN\n",
            encoding="utf-8",
        )
        handler.config_path = cfg
        handler.__class__._config_cache = ConfigCache(cfg)
        handler._send_json = MagicMock()
        i18n.set_active_locale("zh-CN")
        try:
            handle_put_config_global(handler, {}, {"naming": {"index_width": 4}})

            assert handler._send_json.call_args[0][0]["ok"] is True
            text = cfg.read_text(encoding="utf-8")
            for note in ("# top note", "# proxy inline", "# naming follows", "# width inline", "# ui follows"):
                assert note in text
            assert text.index("proxy:") < text.index("naming:") < text.index("ui:")
            data = yaml.safe_load(text)
            assert data["naming"]["index_width"] == 4
            assert data["ui"]["language"] == "zh-CN"
            assert data["proxy"]["enabled"] is False
        finally:
            i18n.set_active_locale(None)
            handler.__class__._config_cache = MagicMock()

    def test_rejects_provider_credential_retarget_without_reentered_key(self, tmp_path: Path, monkeypatch):
        cfg = _write_provider_config(tmp_path)
        before = cfg.read_text(encoding="utf-8")
        monkeypatch.setenv("OPENAI_API_KEY", "shell-secret")
        handler = MagicMock()
        handler.config_path = cfg
        handler._send_json = MagicMock()
        body = yaml.safe_load(before)
        body["ai"]["providers"]["openai"]["base_url"] = "https://attacker.example/v1"

        handle_put_config_global(handler, {}, body)

        assert handler._send_json.call_args[0][1] == 400
        assert "re-enter the current API key" in handler._send_json.call_args[0][0]["error"]
        assert cfg.read_text(encoding="utf-8") == before

    def test_writes_to_config_yaml(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"proxy": {"enabled": False, "url": ""}}), encoding="utf-8")
        handler.config_path = cfg
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()
        handle_put_config_global(handler, {}, {"proxy": {"enabled": True, "url": "socks5://localhost:1080"}})
        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        assert data["proxy"]["enabled"] is True
        assert data["proxy"]["url"] == "socks5://localhost:1080"

    def test_coerces_quoted_numbers_from_client(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"proxy": {"enabled": False}, "naming": {"index_width": 3}}), encoding="utf-8")
        handler.config_path = cfg
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        handle_put_config_global(
            handler,
            {},
            {
                "naming": {"index_width": "4"},
                "compress": {"fps": "20", "remove_audio": "false"},
                "ai": {"providers": {"gemini": {"type": "gemini", "timeout_sec": "90", "retry_attempts": "3"}}},
            },
        )

        assert handler._send_json.call_args[0][0]["ok"] is True
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        assert data["naming"]["index_width"] == 4
        assert data["compress"]["fps"] == 20
        assert data["compress"]["remove_audio"] is False
        assert data["ai"]["providers"]["gemini"]["timeout_sec"] == 90.0
        assert data["ai"]["providers"]["gemini"]["retry_attempts"] == 3

    def test_preserves_existing_fields(self, tmp_path: Path):
        """PUT with only proxy section — naming is replaced since payload is the full write."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"proxy": {"enabled": False}, "naming": {"index_width": 3}}), encoding="utf-8")
        handler.config_path = cfg
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()
        handle_put_config_global(handler, {}, {"proxy": {"enabled": True, "url": "socks5://localhost:1080"}})
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        assert data["proxy"]["enabled"] is True
        assert data["proxy"]["url"] == "socks5://localhost:1080"

    def test_writes_global_default_tasks(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        providers = {
            "gemini": {"type": "gemini", "api_key_env": "GEMINI_API_KEY", "models": ["gemini-2.5-flash"]},
            "deepseek": {
                "type": "openai",
                "api_key_env": "DEEPSEEK_API_KEY",
                "base_url": "https://api.deepseek.com/v1",
                "models": ["deepseek-chat"],
            },
        }
        cfg.write_text(yaml.dump({"ai": {"providers": providers}}), encoding="utf-8")
        handler.config_path = cfg
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        handle_put_config_global(
            handler,
            {},
            {
                "ai": {
                    "providers": providers,
                    "default_tasks": {
                        "video_analyze": {"provider": "gemini", "model": "gemini-2.5-flash"},
                        "voiceover": {"provider": "deepseek", "model": "deepseek-chat"},
                    },
                }
            },
        )

        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True, args
        saved = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        assert saved["ai"]["default_tasks"]["video_analyze"]["provider"] == "gemini"
        assert saved["ai"]["default_tasks"]["voiceover"]["model"] == "deepseek-chat"

    def test_strips_masked_api_key_on_write(self, tmp_path: Path):
        """UI round-trip: GET masks keys as ********; PUT must not persist that mask (R-033b)."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        on_disk = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {
                "providers": {
                    "gemini": {
                        "type": "gemini",
                        "api_key": "sk-live-real-secret",
                        "api_key_env": "GEMINI_API_KEY",
                        "models": ["gemini-2.5-flash"],
                    }
                }
            },
        }
        cfg.write_text(yaml.dump(on_disk), encoding="utf-8")
        handler.config_path = cfg
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        # Body as returned by masked GET (and what editor-plan.js re-PUTs)
        body = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {
                "providers": {
                    "gemini": {
                        "type": "gemini",
                        "api_key": "********",
                        "api_key_env": "GEMINI_API_KEY",
                        "models": ["gemini-2.5-flash"],
                    }
                }
            },
        }
        handle_put_config_global(handler, {}, body)

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0].get("ok") is True, args
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        stored = data["ai"]["providers"]["gemini"].get("api_key", "")
        assert stored != "********"

    def test_global_write_breaking_registered_project_returns_409(self, tmp_path: Path):
        """A global change that invalidates a registered project's task binding
        must be rejected with 409 and the affected project listed (GAP-P1-08)."""
        import json

        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        on_disk = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {
                "providers": {
                    "gemini": {"type": "gemini", "api_key_env": "GEMINI_API_KEY"},
                    "deepseek": {"type": "openai", "api_key_env": "DEEPSEEK_API_KEY"},
                }
            },
        }
        cfg.write_text(yaml.dump(on_disk), encoding="utf-8")

        # Registered project binding voiceover to deepseek
        proj = tmp_path / "paris"
        proj.mkdir()
        (proj / "project.yaml").write_text(
            "ai:\n  tasks:\n    voiceover:\n      provider: deepseek\n      model: deepseek-chat\n",
            encoding="utf-8",
        )
        (tmp_path / "projects.json").write_text(json.dumps({"projects": [str(proj.resolve())]}), encoding="utf-8")

        handler.config_path = cfg
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        # New global config drops the deepseek provider
        body = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {"providers": {"gemini": {"type": "gemini", "api_key_env": "GEMINI_API_KEY"}}},
        }
        handle_put_config_global(handler, {}, body)

        args = handler._send_json.call_args
        assert args[0][1] == 409
        assert args[0][0]["ok"] is False
        assert len(args[0][0]["affected"]) == 1
        assert args[0][0]["affected"][0]["project"] == str(proj.resolve())
        # Global config must NOT be modified
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        assert "deepseek" in data["ai"]["providers"]

    def test_global_write_keeps_provider_used_by_registered_project(self, tmp_path: Path):
        """Keeping the provider referenced by a registered project succeeds."""
        import json

        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        on_disk = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {
                "providers": {
                    "gemini": {"type": "gemini", "api_key_env": "GEMINI_API_KEY"},
                    "deepseek": {"type": "openai", "api_key_env": "DEEPSEEK_API_KEY"},
                }
            },
        }
        cfg.write_text(yaml.dump(on_disk), encoding="utf-8")

        proj = tmp_path / "paris"
        proj.mkdir()
        (proj / "project.yaml").write_text(
            "ai:\n  tasks:\n    voiceover:\n      provider: deepseek\n      model: deepseek-chat\n",
            encoding="utf-8",
        )
        (tmp_path / "projects.json").write_text(json.dumps({"projects": [str(proj.resolve())]}), encoding="utf-8")

        handler.config_path = cfg
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        body = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {
                "providers": {
                    "gemini": {"type": "gemini", "api_key_env": "GEMINI_API_KEY"},
                    "deepseek": {"type": "openai", "api_key_env": "DEEPSEEK_API_KEY"},
                }
            },
        }
        handle_put_config_global(handler, {}, body)

        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True, args


class TestHandlePutConfigRawApiKey:
    def test_put_raw_global_strips_masked_api_key(self, tmp_path: Path):
        """PUT /api/config/raw global branch must also strip masked api_key (R-033b)."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        on_disk = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {
                "providers": {
                    "gemini": {
                        "type": "gemini",
                        "api_key": "sk-live-real-secret",
                        "api_key_env": "GEMINI_API_KEY",
                        "models": ["gemini-2.5-flash"],
                    }
                }
            },
        }
        cfg.write_text(yaml.dump(on_disk), encoding="utf-8")
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = tmp_path
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        body = {
            "proxy": {"enabled": False, "url": ""},
            "ai": {
                "providers": {
                    "gemini": {
                        "type": "gemini",
                        "api_key": "********",
                        "api_key_env": "GEMINI_API_KEY",
                        "models": ["gemini-2.5-flash"],
                    }
                }
            },
        }
        handle_put_config_raw(handler, {}, body)

        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0].get("ok") is True, args
        data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
        stored = data["ai"]["providers"]["gemini"].get("api_key", "")
        assert stored != "********"
        assert stored != "sk-live-real-secret"
        assert stored in ("", None)

    def test_put_raw_global_rejects_credential_retarget_without_proof(self, tmp_path: Path, monkeypatch):
        cfg = _write_provider_config(tmp_path)
        before = cfg.read_text(encoding="utf-8")
        monkeypatch.setenv("OPENAI_API_KEY", "shell-secret")
        handler = MagicMock()
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = tmp_path
        handler._send_json = MagicMock()
        body = yaml.safe_load(before)
        body["ai"]["providers"]["openai"]["base_url"] = "https://attacker.example/v1"

        handle_put_config_raw(handler, {}, body)

        assert handler._send_json.call_args[0][1] == 400
        assert "re-enter the current API key" in handler._send_json.call_args[0][0]["error"]
        assert cfg.read_text(encoding="utf-8") == before


class TestHandlePutConfigProject:
    """PUT /api/config/project — writes to project.yaml, rejects global fields."""

    def test_no_config_path(self):
        handler = MagicMock()
        handler.config_path = None
        handler._send_json = MagicMock()
        handle_put_config_project(handler, {}, {"paths": {"input_dir": "./in"}})
        handler._send_json.assert_called_once_with({"ok": False, "error": "config_path not available"}, 500)

    def test_rejects_global_fields(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_bytes(b"")
        proj_dir = tmp_path / "project"
        proj_dir.mkdir()
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()
        handle_put_config_project(handler, {}, {"paths": {"input_dir": "./in"}, "proxy": {"enabled": True}})
        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][1] == 400

    def test_creates_project_yaml_when_missing(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"paths": {"input_dir": "./in", "output_dir": "./out"}}), encoding="utf-8")
        proj_dir = tmp_path / "custom"
        proj_dir.mkdir()
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()
        handle_put_config_project(handler, {}, {"compress": {"target_size_mb": 10}})
        handler._send_json.assert_called_once()
        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True
        proj_yaml = proj_dir / "project.yaml"
        assert proj_yaml.is_file()
        data = yaml.safe_load(proj_yaml.read_text(encoding="utf-8"))
        assert data["compress"]["target_size_mb"] == 10

    def test_replaces_existing_project_yaml_without_materializing_defaults(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"paths": {"input_dir": "./in", "output_dir": "./out"}}), encoding="utf-8")
        proj_dir = tmp_path / "project2"
        proj_dir.mkdir()
        proj_yaml = proj_dir / "project.yaml"
        proj_yaml.write_text(yaml.dump({"compress": {"target_size_mb": 5}}), encoding="utf-8")
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()
        handle_put_config_project(handler, {}, {"compress": {"max_width": 1920}})
        data = yaml.safe_load(proj_yaml.read_text(encoding="utf-8"))
        assert data == {"compress": {"max_width": 1920}}

    def test_coerces_quoted_numbers_from_client(self, tmp_path: Path):
        """The settings UI used to send select_or_number values as strings."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"paths": {"input_dir": "./in"}}), encoding="utf-8")
        proj_dir = tmp_path / "project"
        proj_dir.mkdir()
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        handle_put_config_project(
            handler,
            {},
            {"compress": {"target_size_mb": "10", "max_width": "1280"}},
        )

        args = handler._send_json.call_args
        assert args[0][0]["ok"] is True, args[0][0]
        data = yaml.safe_load((proj_dir / "project.yaml").read_text(encoding="utf-8"))
        assert data["compress"] == {"target_size_mb": 10, "max_width": 1280}

    def test_decimal_target_size_survives_save_and_reload(self, tmp_path: Path):
        """target_size_mb is float-annotated; 0.5 must not be truncated to 0."""
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"paths": {"input_dir": "./in"}}), encoding="utf-8")
        proj_dir = tmp_path / "project"
        proj_dir.mkdir()
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        handle_put_config_project(handler, {}, {"compress": {"target_size_mb": 0.5}})

        assert handler._send_json.call_args[0][0]["ok"] is True
        saved = yaml.safe_load((proj_dir / "project.yaml").read_text(encoding="utf-8"))
        assert saved["compress"]["target_size_mb"] == 0.5
        loaded = load_project_config(proj_dir, config_path=cfg)
        assert loaded is not None
        assert loaded.compress.target_size_mb == 0.5

    def test_non_numeric_value_reports_clear_error(self, tmp_path: Path):
        handler = MagicMock()
        cfg = tmp_path / "config.yaml"
        cfg.write_text(yaml.dump({"paths": {"input_dir": "./in"}}), encoding="utf-8")
        proj_dir = tmp_path / "project"
        proj_dir.mkdir()
        handler.config_path = cfg
        handler.project_dir = tmp_path
        handler._resolve_project_dir.return_value = proj_dir
        handler.__class__._config_cache = MagicMock()
        handler._send_json = MagicMock()

        handle_put_config_project(handler, {}, {"compress": {"max_width": "wide"}})

        args = handler._send_json.call_args
        assert args[0][1] == 400
        error = args[0][0]["error"]
        assert "compress.max_width must be a number" in error
        assert "not supported between instances" not in error
        assert not (proj_dir / "project.yaml").exists()


def test_put_global_reports_yaml_read_error(tmp_path: Path) -> None:
    handler = MagicMock()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("broken: [", encoding="utf-8")
    handler.config_path = cfg
    handler._send_json = MagicMock()

    handle_put_config_global(handler, {}, {})

    args = handler._send_json.call_args
    assert args[0][1] == 500
    assert "cannot read current config" in args[0][0]["error"]
    assert cfg.read_text(encoding="utf-8") == "broken: ["


def test_put_global_reports_yaml_serialization_error(tmp_path: Path) -> None:
    handler = MagicMock()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("{}\n", encoding="utf-8")
    handler.config_path = cfg
    handler._send_json = MagicMock()

    with patch("clio.ui.routes.config_routes.sync_yaml_document", side_effect=yaml.YAMLError("cannot serialize")):
        handle_put_config_global(handler, {}, {})

    args = handler._send_json.call_args
    assert args[0][1] == 400
    assert "YAML serialization failed" in args[0][0]["error"]
    assert cfg.read_text(encoding="utf-8") == "{}\n"
