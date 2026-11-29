"""Focused tests for P3 review items O-18..O-23 (plus O-20 caching)."""

from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
import yaml

from clio.config import AppConfig, GlobalConfig, ProviderConfig, ProxyConfig
from clio.ui.services.file_service import content_version, version_headers

# --- O-13 ------------------------------------------------------------------


def test_plan_context_bundles_task_and_ai_inputs():
    from clio.plan_context import PlanContext

    config = AppConfig(global_cfg=GlobalConfig())
    ctx = PlanContext.for_task(config, day_label="day2", overwrite=True, task_prompts={"vlog_plan": "x"})
    assert ctx.config is config
    assert ctx.day_label == "day2"
    assert ctx.overwrite is True

    clips = [{"index": "001"}]
    full_clips = [*clips, {"index": "002"}]
    ai_ctx = ctx.with_ai_inputs(clips=clips, full_clips=full_clips, entity_consistency={"entities": []})
    assert ai_ctx.clips == clips
    assert ai_ctx.validation_clips == full_clips
    assert ai_ctx.task_prompts == {"vlog_plan": "x"}


# --- O-20 ------------------------------------------------------------------


def test_cancel_check_is_cached(tmp_path):
    from clio.task_center.manager import TaskManager
    from clio.task_center.models import TaskKind, TaskStatus
    from clio.task_center.store import TaskStore

    manager = TaskManager(TaskStore(tmp_path / "tasks.sqlite3"), recover_on_start=False)
    manager.register(TaskKind.PIPELINE, lambda context: None)
    task = manager.submit(TaskKind.PIPELINE, "demo", task_id="cached-task")
    manager.wait(task.id)
    assert manager.store.require(task.id).status is TaskStatus.SUCCEEDED

    with patch.object(manager.store, "require", wraps=manager.store.require) as require:
        for _ in range(10_000):
            assert manager.is_cancel_requested(task.id) is False
        assert require.call_count == 0


# --- O-18 ------------------------------------------------------------------


def _openai_cfg(**kwargs) -> ProviderConfig:
    defaults: dict = dict(
        name="openai",
        type="openai",
        api_key="sk-test",
        base_url="https://api.openai.com/v1",
        max_tokens=2048,
        capabilities=["text"],
    )
    defaults.update(kwargs)
    return ProviderConfig(**defaults)


def _mock_openai_client():
    client = MagicMock()
    response = MagicMock(spec=httpx.Response)
    response.status_code = 200
    response.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
    client.post.return_value = response
    return client


def test_reasoning_provider_omits_temperature_and_max_tokens():
    from clio.ai.openai_compat import OpenAICompatProvider

    client = _mock_openai_client()
    cfg = _openai_cfg(capabilities=["text", "reasoning"])
    with patch("clio.ai.openai_compat.httpx.Client", return_value=client):
        provider = OpenAICompatProvider(cfg, ProxyConfig(enabled=False, url=""))
        provider.generate_text("hello", "gpt-5", temperature=0.7)

    body = client.post.call_args.kwargs["json"]
    assert "temperature" not in body
    assert "max_tokens" not in body
    assert body["max_completion_tokens"] == 2048


def test_reasoning_model_tag_applies_to_one_model_only():
    from clio.ai.openai_compat import OpenAICompatProvider

    client = _mock_openai_client()
    cfg = _openai_cfg(capabilities=["text", "reasoning:o3"])
    with patch("clio.ai.openai_compat.httpx.Client", return_value=client):
        provider = OpenAICompatProvider(cfg, ProxyConfig(enabled=False, url=""))
        provider.generate_text("hello", "o3", temperature=0.2)
        reasoning_body = client.post.call_args.kwargs["json"]
        provider.generate_text("hello", "gpt-4o", temperature=0.2)
        normal_body = client.post.call_args.kwargs["json"]

    assert "temperature" not in reasoning_body
    assert normal_body["temperature"] == 0.2
    assert normal_body["max_tokens"] == 2048


# --- O-19 ------------------------------------------------------------------


def test_gemini_uses_configured_base_url_and_wait_timeout():
    from clio.ai.gemini import GeminiProvider

    with patch("clio.ai.gemini.genai.Client") as client_cls:
        provider = GeminiProvider(
            ProviderConfig(
                name="gemini",
                type="gemini",
                api_key="k",
                base_url="https://gemini.example.com/v1/",
                file_wait_timeout_sec=12.5,
            ),
            ProxyConfig(enabled=False, url=""),
        )
    options = client_cls.call_args.kwargs["http_options"]
    assert options.base_url.rstrip("/") == "https://gemini.example.com/v1"
    assert provider._file_wait_timeout_sec == 12.5


def test_gemini_wait_uses_configured_timeout():
    from google.genai import types

    from clio.ai.gemini import GeminiProvider

    with patch("clio.ai.gemini.genai.Client") as client_cls:
        provider = GeminiProvider(
            ProviderConfig(name="gemini", type="gemini", api_key="k", file_wait_timeout_sec=0.02),
            ProxyConfig(enabled=False, url=""),
        )
    provider._poll_interval = 0.005
    uploaded = SimpleNamespace(state=types.FileState.PROCESSING, name="files/abc")
    client_cls.return_value.files.get.return_value = uploaded

    with pytest.raises(TimeoutError):
        provider._wait_for_file(uploaded)


def test_aliyun_poll_timeout_comes_from_config():
    from clio.asr.aliyun import AliyunASRProvider

    provider = AliyunASRProvider(SimpleNamespace(whisper=SimpleNamespace(poll_timeout_sec=42)))
    assert provider._poll_timeout_seconds() == 42.0

    # Legacy/mock configs without the field keep the 30-minute default.
    assert AliyunASRProvider(MagicMock())._poll_timeout_seconds() == 1800.0


# --- O-22 ------------------------------------------------------------------


def test_run_probe_caps_output_while_streaming():
    from clio.utils import run_probe

    script = "import sys; sys.stdout.write('x' * 4_000_000); sys.stdout.flush()"
    result = run_probe([sys.executable, "-c", script], timeout=10, max_output_bytes=256)
    assert len(result.stdout) <= 256
    assert result.returncode == 0


def test_run_probe_checks_cancel_while_running():
    from clio.utils import run_probe

    event = threading.Event()
    threading.Timer(0.1, event.set).start()
    with pytest.raises(InterruptedError):
        run_probe([sys.executable, "-c", "import time; time.sleep(5)"], timeout=10, cancel_event=event)


# --- O-23 ------------------------------------------------------------------


def test_missing_asr_field_names_service_and_keeps_cause():
    from clio.asr.aliyun import _required_field

    with pytest.raises(RuntimeError) as exc_info:
        _required_field({"output": {}}, "task_id")
    message = str(exc_info.value)
    assert "task_id" in message
    assert "aliyun" in message
    assert isinstance(exc_info.value.__cause__, KeyError)


def test_asr_retry_network_error_preserves_cause():
    from clio.asr.retry import request_with_retry

    original = httpx.RequestError("connection refused")

    def fail():
        raise original

    with pytest.raises(RuntimeError) as exc_info:
        request_with_retry(fail, label="cloud", attempts=1, sleep=lambda _: None)
    assert exc_info.value.__cause__ is original


# --- O-21 ------------------------------------------------------------------


def _version(path: Path) -> str:
    return content_version(path.read_bytes())


def _config_handler(config_path: Path, project_dir: Path, *, if_match: str | None = None):
    handler = MagicMock()
    handler.config_path = config_path
    handler.project_dir = project_dir
    handler._resolve_project_dir.return_value = project_dir
    handler._send_json = MagicMock()
    if if_match is not None:
        handler.headers = {"If-Match": if_match}
    return handler


def test_stale_config_version_returns_409_without_change(tmp_path):
    from clio.ui.routes.config_routes import handle_put_config_global

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump({"proxy": {"enabled": False, "url": ""}, "paths": {"output_dir": "./out"}}),
        encoding="utf-8",
    )
    before = config_path.read_bytes()
    handler = _config_handler(config_path, tmp_path, if_match='"0000000000000000"')
    handler.__class__._config_cache = MagicMock()

    handle_put_config_global(handler, {}, {"proxy": {"enabled": True, "url": "http://proxy:8080"}})

    response = handler._send_json.call_args[0][0]
    assert handler._send_json.call_args[0][1] == 409
    assert response["code"] == "artifact_conflict"
    assert config_path.read_bytes() == before
    assert handler._send_json.call_args.kwargs["extra_headers"]["ETag"] == f'"{_version(config_path)}"'


def test_config_get_returns_version_headers(tmp_path):
    from clio.ui.routes.config_routes import handle_get_config_global

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"proxy": {"enabled": False, "url": ""}}), encoding="utf-8")
    handler = _config_handler(config_path, tmp_path)

    handle_get_config_global(handler, {})

    assert handler._send_json.call_args.kwargs["extra_headers"] == version_headers(_version(config_path))


def test_stale_selection_version_returns_409_without_change(tmp_path):
    from clio.ui.routes.videos import handle_get_videos_selected, handle_put_videos_selected

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"")
    handler = _config_handler(tmp_path / "config.yaml", proj_dir)

    handle_put_videos_selected(handler, {}, {"videos": [str(video)]})
    version = handler._send_json.call_args[0][0]["version"]

    handler._send_json.reset_mock()
    handle_get_videos_selected(handler, {})
    assert handler._send_json.call_args.kwargs["extra_headers"] == version_headers(version)

    before = (proj_dir / "videos.json").read_bytes()
    handler.headers = {"If-Match": '"0000000000000000"'}
    handler._send_json.reset_mock()
    handle_put_videos_selected(handler, {}, {"videos": []})

    assert handler._send_json.call_args[0][1] == 409
    assert (proj_dir / "videos.json").read_bytes() == before
