"""Focused backend coverage for the 2026-11-28 P3 review fixes.

S-06, S-07, S-08, S-09, C-11 and C-12. S-04/S-05 are covered by
``test_handler_security.py`` and ``test_server.py``.
"""

from __future__ import annotations

import io
import re
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


# ── S-06: relative symlinks in texts/scripts cannot escape the project ──


def _texts_resolver_setup(tmp_path: Path) -> tuple[Path, Path]:
    out = tmp_path / "output"
    texts = out / "texts"
    texts.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}', encoding="utf-8")
    try:
        (texts / "001.json").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable on this host: {exc}")
    return out, outside


def test_resolve_texts_rejects_symlink_escape(tmp_path: Path):
    from clio.ui.services.file_service import resolve_in, resolve_texts

    out, _ = _texts_resolver_setup(tmp_path)
    assert resolve_texts("001.json", None, out) is None
    assert resolve_in("texts", "001.json", None, out) is None
    assert resolve_in("scripts", "001.json", None, out) is None


def test_resolvers_return_none_when_root_validation_fails(tmp_path: Path, monkeypatch):
    import clio.ui.services.file_service as file_service

    out = tmp_path / "output"
    (out / "texts").mkdir(parents=True)
    (out / "texts" / "001.json").write_text("{}", encoding="utf-8")
    (out / "scripts").mkdir()
    (out / "scripts" / "001.json").write_text("{}", encoding="utf-8")

    def _reject(path, root):
        raise ValueError(f"symlink not allowed: {path}")

    monkeypatch.setattr(file_service, "validate_within_root", _reject)
    assert file_service.resolve_texts("001.json", None, out) is None
    assert file_service.resolve_in("texts", "001.json", None, out) is None
    assert file_service.resolve_in("scripts", "001.json", None, out) is None


def test_resolve_texts_accepts_regular_file(tmp_path: Path):
    from clio.ui.services.file_service import resolve_texts

    out = tmp_path / "output"
    texts = out / "texts"
    texts.mkdir(parents=True)
    (texts / "002.json").write_text("{}", encoding="utf-8")
    assert resolve_texts("002.json", None, out) == (texts / "002.json").resolve()


# ── S-07: runtime pip installs use hash-locked requirements ──


def test_pip_install_streaming_uses_hash_locked_requirements(tmp_path: Path, monkeypatch):
    import clio.ui.routes.whisper_download as wd

    captured: dict[str, list[str]] = {}

    class _FakeProc:
        stdout = io.StringIO("")
        returncode = 0

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            return None

    def _fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return _FakeProc()

    monkeypatch.setattr(wd.subprocess, "Popen", _fake_popen)
    ok, _ = wd._pip_install_streaming(
        ["-r", str(wd._WHISPER_REQUIREMENTS)],
        tmp_path / "progress.json",
        "whisper",
        threading.Event(),
    )
    assert ok is True
    cmd = captured["cmd"]
    assert cmd[:4] == [wd._sys.executable, "-m", "pip", "install"]
    assert "--require-hashes" in cmd
    assert "-r" in cmd
    assert str(wd._WHISPER_REQUIREMENTS) in cmd
    assert "--hash=sha256:" in wd._WHISPER_REQUIREMENTS.read_text(encoding="utf-8")
    assert "--hash=sha256:" in wd._CUBLAS_REQUIREMENTS.read_text(encoding="utf-8")


# ── S-08: release workflow pins actions and deps ──


def test_release_workflow_pins_actions_and_hashes():
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert not re.search(r"uses:\s*\S+@v\d+", text), "tag-pinned action remains"
    pinned = re.findall(r"uses:\s*([^\s@]+)@([0-9a-f]{40})", text)
    assert {name for name, _ in pinned} >= {
        "actions/checkout",
        "actions/setup-python",
        "actions/upload-artifact",
        "actions/download-artifact",
        "actions/attest-build-provenance",
    }
    pip_lines = [line for line in text.splitlines() if "pip install" in line]
    assert pip_lines
    for line in pip_lines:
        assert "--require-hashes" in line
        match = re.search(r"-r\s+(\S+)", line)
        assert match, line
        lock = ROOT / match.group(1)
        assert lock.is_file(), lock
        assert "--hash=sha256:" in lock.read_text(encoding="utf-8")


# ── S-09: persisted task payloads mask every secret-named field ──


def test_task_payload_masks_secret_named_fields():
    from clio.task_center.models import sanitize_task_payload

    payload = {
        "api_key": "sk-secret",
        "my_secret": "abc",
        "password": "hunter2",
        "access-token": "tok",
        "credential_ref": "deepseek_api_key",
        "nested": {"client_secret": "nested-secret", "keep": "visible"},
        "prompt": "do not persist",
        "normal": 42,
    }
    cleaned = sanitize_task_payload(payload)
    for key in ("api_key", "my_secret", "password", "access-token", "credential_ref"):
        assert cleaned[key] == "***"
    assert cleaned["nested"]["client_secret"] == "***"
    assert cleaned["nested"]["keep"] == "visible"
    assert "prompt" not in cleaned
    assert cleaned["normal"] == 42


# ── C-11 / C-12: config save responses and empty binding validation ──


def _config_handler(config_path: Path) -> MagicMock:
    class _HandlerClass(MagicMock):
        _config_cache = MagicMock()

    handler = _HandlerClass()
    handler.config_path = config_path
    handler._resolve_project_dir.return_value = config_path.parent
    handler._send_json = MagicMock()
    return handler


def _write_global_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "compress": {"max_width": 1280, "fps": 24},
                "ai": {
                    "providers": {
                        "gemini": {
                            "type": "gemini",
                            "api_key_env": "GEMINI_API_KEY",
                            "models": ["gemini-2.5-flash"],
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_global_config_save_reports_invalidated_steps(tmp_path: Path):
    from clio.ui.routes.config_routes import handle_put_config_global

    config_path = _write_global_config(tmp_path)
    handler = _config_handler(config_path)
    handle_put_config_global(handler, {}, {"compress": {"fps": 30}})
    payload = handler._send_json.call_args[0][0]
    assert handler._send_json.call_args[0][1:] in ((), (200,))
    assert "compress" in payload["invalidate"]
    assert payload["ok"] is True


def test_project_config_save_reports_invalidated_steps(tmp_path: Path):
    from clio.ui.routes.config_routes import handle_put_config_project

    config_path = _write_global_config(tmp_path)
    project_dir = tmp_path / "trip"
    project_dir.mkdir()
    (project_dir / "project.yaml").write_text(yaml.safe_dump({"plan": {"max_clips_per_day": 3}}), encoding="utf-8")
    handler = _config_handler(config_path)
    handler._resolve_project_dir.return_value = project_dir
    handle_put_config_project(handler, {}, {"plan": {"max_clips_per_day": 5}})
    payload = handler._send_json.call_args[0][0]
    assert handler._send_json.call_args[0][1:] in ((), (200,))
    assert "plan" in payload["invalidate"]


@pytest.mark.parametrize(
    ("handler_name", "obj"),
    [
        (
            "project",
            {"ai": {"tasks": {"refine_text": {"provider": "", "model": ""}}}},
        ),
        (
            "global",
            {"ai": {"default_tasks": {"voiceover": {"provider": "gemini", "model": ""}}}},
        ),
    ],
)
def test_config_save_rejects_empty_task_binding(tmp_path: Path, handler_name: str, obj: dict):
    from clio.ui.routes.config_routes import handle_put_config_global, handle_put_config_project

    config_path = _write_global_config(tmp_path)
    handler = _config_handler(config_path)
    if handler_name == "project":
        project_dir = tmp_path / "trip"
        project_dir.mkdir()
        (project_dir / "project.yaml").write_text("{}\n", encoding="utf-8")
        handler._resolve_project_dir.return_value = project_dir
    before = config_path.read_text(encoding="utf-8")
    if handler_name == "project":
        handle_put_config_project(handler, {}, obj)
    else:
        handle_put_config_global(handler, {}, obj)
    payload, status = handler._send_json.call_args[0]
    assert status == 400
    assert "must not be empty" in payload["error"]
    assert config_path.read_text(encoding="utf-8") == before


def test_provider_save_rejects_empty_model_value(tmp_path: Path):
    from clio.ui.routes.config_routes import handle_post_provider

    config_path = _write_global_config(tmp_path)
    handler = _config_handler(config_path)
    before = config_path.read_text(encoding="utf-8")
    handle_post_provider(
        handler,
        {},
        {"name": "custom", "type": "openai", "api_key_env": "CUSTOM_API_KEY", "models": [""]},
    )
    payload, status = handler._send_json.call_args[0]
    assert status == 400
    assert "empty" in payload["error"]
    assert config_path.read_text(encoding="utf-8") == before
