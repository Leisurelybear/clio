"""Behavioral tests for custom compressed/texts/scripts subdirectories.

All requests go through the production handler class and route dispatch, so
listing, playback, waveform and artifact read/write must agree on the same
config-resolved directories.
"""

from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from clio.config import load_config
from clio.tasks.waveform import WAVEFORM_VERSION, cache_key, write_peaks_atomic
from clio.ui.http_server import BoundedThreadingHTTPServer
from clio.ui.server import make_handler
from clio.vmeta import VideoMeta

COMPRESSED_SUBDIR = "clips"
TEXTS_SUBDIR = "notes"
SCRIPTS_SUBDIR = "voiceover"

_COMPRESSED_NAME = "001_sunset.mp4"
_ARTIFACT_NAME = "001_sunset.json"


class _CustomDirServer:
    """Real UI server backed by a project with all three subdirs customized."""

    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "trip"
        self.project.mkdir()
        self.output = tmp_path / "render"
        self.output.mkdir()

        global_yaml = tmp_path / "config.yaml"
        global_yaml.write_text(
            'config_version: V2\npaths:\n  ffmpeg: ""\n  ffprobe: ""\n',
            encoding="utf-8",
        )
        (self.project / "project.yaml").write_text(
            "\n".join(
                (
                    "config_version: V2",
                    "paths:",
                    f"  output_dir: {json.dumps(str(self.output))}",
                    "analyze:",
                    f"  compressed_subdir: {COMPRESSED_SUBDIR}",
                    f"  texts_subdir: {TEXTS_SUBDIR}",
                    "script:",
                    f"  scripts_subdir: {SCRIPTS_SUBDIR}",
                    "whisper:",
                    "  transcripts_subdir: transcripts",
                )
            ),
            encoding="utf-8",
        )
        config = load_config(global_yaml, project_dir=self.project)
        assert config.analyze.compressed_subdir == COMPRESSED_SUBDIR
        assert config.analyze.texts_subdir == TEXTS_SUBDIR
        assert config.script.scripts_subdir == SCRIPTS_SUBDIR
        assert config.compressed_dir == self.output / COMPRESSED_SUBDIR
        assert config.texts_dir == self.output / TEXTS_SUBDIR
        assert config.scripts_dir == self.output / SCRIPTS_SUBDIR

        handler_class = make_handler(config, config_path=global_yaml, api_token="")
        self.server = BoundedThreadingHTTPServer(("127.0.0.1", 0), handler_class)
        host, port = self.server.server_address[:2]
        assert isinstance(host, str) and isinstance(port, int)
        self.host, self.port = host, port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes, Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=10)
        request_headers = dict(headers or {})
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=request_headers)
            response = conn.getresponse()
            raw = response.read()
            status = response.status
            response_headers = dict(response.getheaders())
        finally:
            conn.close()
        # HTTP/1.1 keeps connections alive: a response without Content-Length
        # makes the client wait for EOF instead of finishing the read.
        assert "Content-Length" in response_headers, response_headers
        assert int(response_headers["Content-Length"]) == len(raw)
        try:
            payload: Any = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            payload = None
        return status, response_headers, raw, payload

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def server(tmp_path: Path):
    instance = _CustomDirServer(tmp_path)
    compressed = instance.output / COMPRESSED_SUBDIR
    texts = instance.output / TEXTS_SUBDIR
    scripts = instance.output / SCRIPTS_SUBDIR
    for directory in (compressed, texts, scripts):
        directory.mkdir(parents=True, exist_ok=True)

    source = instance.project / "sunset.mp4"
    source.write_bytes(b"original")
    video = compressed / _COMPRESSED_NAME
    video.write_bytes(b"0123456789")
    VideoMeta.build(source, video, source_duration=2.0, target_duration=2.0).write(video)

    (texts / _ARTIFACT_NAME).write_text(
        json.dumps({"title": "Original title", "summary": "Summary", "timeline": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    (scripts / _ARTIFACT_NAME).write_text(
        json.dumps({"voiceover": "Original voiceover", "title": "Original title"}, ensure_ascii=False),
        encoding="utf-8",
    )
    write_peaks_atomic(
        instance.output,
        cache_key(video),
        {
            "status": "ready",
            "version": WAVEFORM_VERSION,
            "peaks": [0.1, 0.5, 0.2],
            "duration_sec": 2.0,
            "bin_count": 3,
            "audio_source": "compressed",
            "source_path": str(video),
        },
    )
    try:
        yield instance
    finally:
        instance.close()


def test_listing_playback_info_vmeta_and_waveform_use_custom_dirs(server: _CustomDirServer) -> None:
    status, _, _, listing = server.request("GET", "/api/videos?source=compressed")
    assert status == 200
    videos = listing["videos"]
    assert [item["file"] for item in videos] == [_COMPRESSED_NAME]
    assert videos[0]["text_json"] == _ARTIFACT_NAME
    assert videos[0]["script_json"] == _ARTIFACT_NAME

    status, headers, body, _ = server.request(
        "GET",
        f"/api/video?source=compressed&file={_COMPRESSED_NAME}",
        headers={"Range": "bytes=0-3"},
    )
    assert status == 206
    assert headers["Content-Range"] == "bytes 0-3/10"
    assert body == b"0123"

    status, _, _, info = server.request("GET", f"/api/video/info?source=compressed&file={_COMPRESSED_NAME}")
    assert status == 200
    assert info["ok"] is True
    assert info["exists"] is True
    assert Path(info["abs_path"]).parent == server.output / COMPRESSED_SUBDIR

    status, _, _, vmeta = server.request("GET", "/api/vmeta/001_sunset")
    assert status == 200
    assert vmeta["data"]["source_path"] == str(server.project / "sunset.mp4")

    status, _, _, waveform = server.request(
        "GET", f"/api/waveform?source=compressed&file={_COMPRESSED_NAME}&is_segment=1"
    )
    assert status == 200
    assert waveform["status"] == "ready"
    assert waveform["peaks"] == [0.1, 0.5, 0.2]
    assert Path(waveform["source_path"]).parent == server.output / COMPRESSED_SUBDIR


def test_text_and_voiceover_read_write_use_custom_dirs(server: _CustomDirServer) -> None:
    query = f"?file={_ARTIFACT_NAME}"

    status, _, _, text = server.request("GET", f"/api/texts{query}")
    assert status == 200
    assert text["title"] == "Original title"

    updated_text = {"title": "Saved title", "summary": "Saved summary", "timeline": []}
    status, _, _, saved = server.request("PUT", f"/api/texts{query}", body=updated_text)
    assert status == 200
    assert saved["ok"] is True
    on_disk_text = json.loads((server.output / TEXTS_SUBDIR / _ARTIFACT_NAME).read_text(encoding="utf-8"))
    assert on_disk_text["title"] == "Saved title"

    status, _, _, voiceover = server.request("GET", f"/api/voiceover{query}")
    assert status == 200
    assert voiceover["voiceover"] == "Original voiceover"

    updated_voiceover = {"voiceover": "Saved voiceover", "title": "Saved title"}
    status, _, _, saved = server.request("PUT", f"/api/voiceover{query}", body=updated_voiceover)
    assert status == 200
    assert saved["ok"] is True
    on_disk_script = json.loads((server.output / SCRIPTS_SUBDIR / _ARTIFACT_NAME).read_text(encoding="utf-8"))
    assert on_disk_script["voiceover"] == "Saved voiceover"

    # Listing must follow the rewritten artifact in the customized texts dir.
    status, _, _, listing = server.request("GET", "/api/videos?source=compressed")
    assert status == 200
    assert listing["videos"][0]["title"] == "Saved title"


def test_reindex_failure_during_config_load_does_not_stall_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing first-load reindex (e.g. missing ffprobe) must not hang HTTP/1.1 clients."""

    def _raise(config: Any) -> bool:
        raise FileNotFoundError("ffprobe is not installed")

    monkeypatch.setattr("clio.ui.server.auto_reindex_if_needed", _raise)
    instance = _CustomDirServer(tmp_path)
    (instance.output / COMPRESSED_SUBDIR).mkdir(parents=True, exist_ok=True)
    try:
        status, _, _, payload = instance.request("GET", "/api/videos?source=compressed")
    finally:
        instance.close()
    assert status == 200
    assert payload["videos"] == []
