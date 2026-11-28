"""Focused regressions for review rows B-16..B-26 (2026-11-28)."""

from __future__ import annotations

import json
import logging
import os
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from clio import session_log
from clio._constants import DESKTOP_FOCUS_HEADER, DESKTOP_FOCUS_MARKER
from clio.ai.base import StructuredOutput
from clio.ai.openai_compat import OpenAICompatProvider
from clio.asr.aliyun import AliyunASRProvider
from clio.config import ProviderConfig, ProxyConfig
from clio.desktop.single_instance import focus_first_instance
from clio.pipeline import run_pipeline_steps
from clio.ui.routes import fs
from clio.ui.routes.fs import handle_get_fs_videos
from clio.ui.routes.videos import handle_get_videos_selected, handle_put_videos_selected
from clio.ui.services.config_cache import ConfigCache
from clio.ui.services.project_service import (
    ProjectResolutionError,
    _remove_from_registry,
    resolve_project_input,
)


@pytest.fixture(autouse=True)
def _allow_tmp_roots(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(fs, "allowed_roots", lambda config=None: [tmp_path.resolve()])


# ---------------------------------------------------------------------------
# B-16 — case folding only on case-insensitive filesystems
# ---------------------------------------------------------------------------


def test_b16_both_case_variants_survive_selection(tmp_path: Path, monkeypatch) -> None:
    from clio.ui.routes import videos

    monkeypatch.setattr(videos, "_fs_is_case_insensitive", lambda path: False)
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    lower = tmp_path / "a.mp4"
    upper = tmp_path / "A.mp4"
    if os.name != "nt":
        # On a case-insensitive filesystem these names are the same file and
        # resolve() would collapse them; offline paths exercise the same key
        # logic on every platform.
        lower.write_bytes(b"x")
        upper.write_bytes(b"x")

    handler = MagicMock()
    handler._resolve_project_dir.return_value = proj_dir
    handle_put_videos_selected(handler, {}, {"videos": [str(lower), str(upper)]})

    assert handler._send_json.call_args[0][0]["count"] == 2
    stored = json.loads((proj_dir / "videos.json").read_text(encoding="utf-8"))
    assert len(stored) == 2

    handler._send_json.reset_mock()
    handle_get_videos_selected(handler, {})
    assert handler._send_json.call_args[0][0]["videos"] == stored


def test_b16_case_folding_still_dedupes_when_probe_says_insensitive(tmp_path: Path, monkeypatch) -> None:
    from clio.ui.routes import videos

    monkeypatch.setattr(videos, "_fs_is_case_insensitive", lambda path: True)
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    lower = tmp_path / "a.mp4"
    lower.write_bytes(b"x")
    upper = tmp_path / "A.mp4"
    upper.write_bytes(b"x")

    handler = MagicMock()
    handler._resolve_project_dir.return_value = proj_dir
    handle_put_videos_selected(handler, {}, {"videos": [str(lower), str(upper)]})

    assert handler._send_json.call_args[0][0]["count"] == 1


# ---------------------------------------------------------------------------
# B-17 — clearing logs keeps the current file writable
# ---------------------------------------------------------------------------


def test_b17_clear_then_write_is_readable(tmp_path: Path) -> None:
    from clio.log import _HourlyFileHandler, clear_disk_logs

    logger = logging.getLogger("clio")
    handler = _HourlyFileHandler(tmp_path)
    logger.addHandler(handler)
    current = tmp_path / f"{datetime.now().strftime('%Y-%m-%d-%H')}.log"
    try:

        def _emit(message: str) -> None:
            handler.emit(logging.LogRecord("clio", logging.INFO, __file__, 1, message, (), None))

        _emit("before-clear")
        assert "before-clear" in current.read_text(encoding="utf-8")
        assert clear_disk_logs(tmp_path) == 1
        assert current.read_text(encoding="utf-8") == ""
        _emit("after-clear")
        assert "after-clear" in current.read_text(encoding="utf-8")
    finally:
        logger.removeHandler(handler)
        handler.close()


# ---------------------------------------------------------------------------
# B-18 — monotonic session-log sequence under lock
# ---------------------------------------------------------------------------


def test_b18_concurrent_writers_get_unique_increasing_sequences() -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(session_log.write, [f"line-{i}" for i in range(200)]))

    entries = session_log.read()["logs"]
    seqs = [entry["seq"] for entry in entries]
    assert len(seqs) == 200
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == 200


def test_b18_old_cursor_reads_lines_written_after_clear() -> None:
    session_log.write("old")
    cursor = session_log.read()["total"]
    session_log.clear()
    for i in range(3):
        session_log.write(f"new-{i}")

    result = session_log.read(offset=cursor)
    assert [entry["text"] for entry in result["logs"]] == ["new-0", "new-1", "new-2"]
    assert result["total"] == cursor + 3


# ---------------------------------------------------------------------------
# B-19 — last_project is keyed by resolved project path
# ---------------------------------------------------------------------------


def test_b19_last_project_survives_when_id_path_remains(tmp_path: Path) -> None:
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    config = tmp_path / "config.yaml"
    config.touch()
    registry = tmp_path / "projects.json"
    registry.write_text(
        json.dumps(
            {
                "projects": [str(dir_a), str(dir_b)],
                "last_project": {"name": "Trip B", "project_dir": str(dir_b)},
            }
        ),
        encoding="utf-8",
    )

    assert _remove_from_registry(str(dir_a), config) is True
    data = json.loads(registry.read_text(encoding="utf-8"))
    assert data["last_project"]["name"] == "Trip B"

    assert _remove_from_registry(str(dir_b), config) is True
    data = json.loads(registry.read_text(encoding="utf-8"))
    assert "last_project" not in data


def test_b19_legacy_last_project_matches_project_name_not_dirname(tmp_path: Path) -> None:
    kept = tmp_path / "dir_b"
    removed = tmp_path / "dir_a"
    kept.mkdir()
    removed.mkdir()
    (kept / "project.json").write_text(json.dumps({"name": "Trip B"}), encoding="utf-8")
    config = tmp_path / "config.yaml"
    config.touch()
    registry = tmp_path / "projects.json"
    registry.write_text(
        json.dumps({"projects": [str(removed), str(kept)], "last_project": "Trip B"}),
        encoding="utf-8",
    )

    _remove_from_registry(str(removed), config)

    data = json.loads(registry.read_text(encoding="utf-8"))
    assert data["last_project"] == "Trip B"


# ---------------------------------------------------------------------------
# B-20 — no bare "zh" hint on auto
# ---------------------------------------------------------------------------


def test_b20_auto_omits_language_hints() -> None:
    provider = AliyunASRProvider(MagicMock())
    success = MagicMock()
    success.json.return_value = {"output": {"task_id": "task-1"}}

    with patch("clio.asr.aliyun.httpx.post", return_value=success) as post:
        assert provider._submit_task("oss://test/file.wav", "auto", "key") == "task-1"

    body = post.call_args.kwargs["json"]
    assert "zh" not in json.dumps(body, ensure_ascii=False)
    assert "language_hints" not in body["parameters"]

    with patch("clio.asr.aliyun.httpx.post", return_value=success) as post:
        provider._submit_task("oss://test/file.wav", "en", "key")
    assert post.call_args.kwargs["json"]["parameters"]["language_hints"] == ["en"]


# ---------------------------------------------------------------------------
# B-21 — one dangling symlink must not fail the whole video listing
# ---------------------------------------------------------------------------


def test_b21_dangling_symlink_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "good.mp4").write_bytes(b"x")
    broken = tmp_path / "broken.mp4"
    try:
        broken.symlink_to(tmp_path / "missing-source.mp4")
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform dependent
        pytest.skip(f"symlinks unavailable: {exc}")

    handler = MagicMock()
    handler.config_path = tmp_path / "config.yaml"
    handler._get_config.return_value = None
    handle_get_fs_videos(handler, {"path": [str(tmp_path)]})

    payload = handler._send_json.call_args.args[0]
    assert [item["name"] for item in payload["files"]] == ["good.mp4"]


# ---------------------------------------------------------------------------
# B-22 — skipped steps are not processed
# ---------------------------------------------------------------------------


def test_b22_disabled_transcribe_is_marked_skipped(tmp_path: Path) -> None:
    config = MagicMock()
    config.paths.output_dir = tmp_path
    config.plan.use_transcripts = False
    transcribe = MagicMock(return_value=1)

    with (
        patch("clio.pipeline.auto_reindex_if_needed"),
        patch("clio.pipeline._STEP_FUNCS", {"transcribe": transcribe}),
        patch("builtins.print"),
    ):
        summary = run_pipeline_steps(config, steps=["transcribe"], tracker=MagicMock())

    transcribe.assert_not_called()
    assert summary["steps"] == [{"name": "transcribe", "processed": 0, "failed": 0, "skipped": True}]
    assert summary["processed"] == 0


# ---------------------------------------------------------------------------
# B-23 — dead handler removed, ambiguity check unaffected
# ---------------------------------------------------------------------------


def test_b23_no_unrouted_project_select_handler() -> None:
    from clio.ui import route_table
    from clio.ui.routes import projects

    assert not hasattr(projects, "handle_project_select")
    assert not hasattr(projects, "handle_post_project_select")
    assert all("project/select" not in route.path for route in route_table.ROUTES)


def test_b23_duplicate_project_names_still_conflict(tmp_path: Path) -> None:
    registry = tmp_path / "projects.json"
    first = tmp_path / "one"
    second = tmp_path / "two"
    first.mkdir()
    second.mkdir()
    for path in (first, second):
        (path / "project.json").write_text(json.dumps({"name": "Same Name"}), encoding="utf-8")
    registry.write_text(json.dumps({"projects": [str(first), str(second)]}), encoding="utf-8")

    with pytest.raises(ProjectResolutionError) as exc_info:
        resolve_project_input({"project": ["Same Name"]}, tmp_path / "default", registry.parent / "config.yaml")
    assert exc_info.value.status == 409


# ---------------------------------------------------------------------------
# B-24 — real LRU and .env fingerprint
# ---------------------------------------------------------------------------


def test_b24_cache_hit_moves_key_to_mru() -> None:
    with patch("clio.ui.services.config_cache.load_config", return_value=MagicMock()):
        cache = ConfigCache(None, maxsize=2)
        p1, p2, p3 = (Path(f"/proj/{i}") for i in (1, 2, 3))
        cache.get(p1)
        cache.get(p2)
        cache.get(p1)  # hit: p1 becomes most-recently-used
        cache.get(p3)  # p2, not p1, must be evicted

    keys = cache.keys()
    assert str(p1.resolve()) in keys
    assert str(p2.resolve()) not in keys
    assert str(p3.resolve()) in keys


def test_b24_env_change_invalidates_cache(tmp_path: Path) -> None:
    config_file = tmp_path / "config.yaml"
    config_file.write_text("ui:\n  language: zh-CN\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("A=1\n", encoding="utf-8")
    with patch("clio.ui.services.config_cache.load_config", side_effect=[MagicMock(), MagicMock()]) as load:
        cache = ConfigCache(config_file)
        cache.get(None)
        cache.get(None)
        assert load.call_count == 1
        env_file.write_text("A=1\nB=2\n", encoding="utf-8")
        cache.get(None)
        assert load.call_count == 2


# ---------------------------------------------------------------------------
# B-25 — retryable JSON validation, structured fallback per model
# ---------------------------------------------------------------------------


def _provider_cfg(**kwargs: object) -> ProviderConfig:
    values: dict[str, object] = dict(
        name="test",
        type="openai",
        api_key="sk-test",
        api_key_env="TEST_KEY",
        base_url="https://api.example.com",
        requests_per_minute=0,
        poll_interval_sec=5,
        retry_attempts=1,
        max_tokens=0,
    )
    values.update(kwargs)
    return ProviderConfig(**values)  # type: ignore[arg-type]


def _response(status: int, body: str) -> httpx.Response:
    return httpx.Response(
        status, text=body, request=httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    )


_JSON_OK = '{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'


def test_b25_html_body_triggers_retry(monkeypatch) -> None:
    monkeypatch.setattr("clio.utils.time.sleep", lambda _seconds: None)
    with patch("clio.ai.openai_compat.httpx.Client") as client_cls:
        client = MagicMock()
        client_cls.return_value = client
        client.post.side_effect = [_response(200, "<html>not json</html>"), _response(200, _JSON_OK)]
        provider = OpenAICompatProvider(_provider_cfg(), ProxyConfig(enabled=False, url=""))
        result = provider.generate_text("hello", "model-a")

    assert result.text == "ok"
    assert client.post.call_count == 2


def test_b25_one_models_400_does_not_disable_others() -> None:
    with patch("clio.ai.openai_compat.httpx.Client") as client_cls:
        client = MagicMock()
        client_cls.return_value = client
        client.post.side_effect = [
            _response(400, '{"error":"response_format is not supported"}'),
            _response(200, _JSON_OK),
            _response(200, _JSON_OK),
        ]
        provider = OpenAICompatProvider(_provider_cfg(retry_attempts=0), ProxyConfig(enabled=False, url=""))
        structured = StructuredOutput("json_object")
        assert provider.generate_text("a", "model-a", structured_output=structured).text == "ok"
        assert provider.generate_text("b", "model-b", structured_output=structured).text == "ok"

    assert "model-a" in provider._structured_output_disabled
    assert "model-b" not in provider._structured_output_disabled
    assert "response_format" in client.post.call_args_list[0].kwargs["json"]  # first model A attempt
    assert "response_format" not in client.post.call_args_list[1].kwargs["json"]  # model A fallback
    assert "response_format" in client.post.call_args_list[2].kwargs["json"]  # model B unaffected


# ---------------------------------------------------------------------------
# B-26 — focus probe requires the Clio marker
# ---------------------------------------------------------------------------


def test_b26_plain_200_is_not_a_running_instance(monkeypatch) -> None:
    class _Resp:
        status = 200
        headers: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
    assert focus_first_instance("127.0.0.1", 9) is False


def test_b26_marked_200_is_a_running_instance(monkeypatch) -> None:
    class _Resp:
        status = 200
        headers = {DESKTOP_FOCUS_HEADER: DESKTOP_FOCUS_MARKER}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
    assert focus_first_instance("127.0.0.1", 9) is True


def test_b26_unmarked_http_error_is_not_an_instance(monkeypatch) -> None:
    def _raise(*args, **kwargs):
        raise urllib.error.HTTPError("url", 500, "unrelated", Message(), None)

    monkeypatch.setattr("urllib.request.urlopen", _raise)
    assert focus_first_instance("127.0.0.1", 9) is False


def test_b26_focus_endpoint_sends_marker() -> None:
    from clio.ui import server

    original = server._desktop_focus_callback
    handler = MagicMock()
    try:
        server.set_desktop_focus_callback(lambda: None)
        server.handle_post_desktop_focus(handler, {}, {})
    finally:
        server.set_desktop_focus_callback(original)

    assert handler._send_json.call_args.kwargs["extra_headers"] == {DESKTOP_FOCUS_HEADER: DESKTOP_FOCUS_MARKER}
