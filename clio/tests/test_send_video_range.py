"""Tests for send_video_range — P2-P40 Range / 416 / HEAD."""

from __future__ import annotations

import logging
from http import HTTPStatus
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from clio.ui.services.file_service import send_video_range


def _handler(method: str = "GET", range_hdr: str | None = None) -> MagicMock:
    h = MagicMock()
    h.command = method
    h.headers = {}
    if range_hdr is not None:
        h.headers["Range"] = range_hdr
    h.wfile = MagicMock()
    return h


@pytest.fixture
def video(tmp_path: Path) -> Path:
    p = tmp_path / "clip.mp4"
    p.write_bytes(b"0123456789ABCDEF")  # 16 bytes
    return p


class TestSendVideoRange:
    def test_rejects_trailing_garbage(self, video: Path):
        h = _handler(range_hdr="bytes=0-7;extra")
        send_video_range(h, video)
        # Must be 416 with Content-Range */size, not a partial 206
        assert h.send_response.call_args[0][0] == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
        headers = {c.args[0]: c.args[1] for c in h.send_header.call_args_list}
        assert headers.get("Content-Range") == f"bytes */{video.stat().st_size}"
        h.wfile.write.assert_not_called()

    def test_out_of_range_includes_content_range(self, video: Path):
        h = _handler(range_hdr="bytes=100-200")
        send_video_range(h, video)
        assert h.send_response.call_args[0][0] == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
        headers = {c.args[0]: c.args[1] for c in h.send_header.call_args_list}
        assert headers.get("Content-Range") == f"bytes */{video.stat().st_size}"

    def test_valid_range_returns_206(self, video: Path):
        h = _handler(range_hdr="bytes=0-7")
        send_video_range(h, video)
        assert h.send_response.call_args[0][0] == 206
        written = b"".join(c.args[0] for c in h.wfile.write.call_args_list)
        assert written == b"01234567"

    def test_response_is_browser_cacheable(self, video: Path):
        h = _handler(range_hdr="bytes=0-7")
        send_video_range(h, video)
        headers = {c.args[0]: c.args[1] for c in h.send_header.call_args_list}
        assert headers.get("Cache-Control") == "private, max-age=3600"

    def test_head_sends_headers_without_body(self, video: Path):
        h = _handler(method="HEAD", range_hdr="bytes=0-7")
        send_video_range(h, video)
        assert h.send_response.call_args[0][0] == 206
        h.end_headers.assert_called_once()
        h.wfile.write.assert_not_called()

    def test_head_full_file(self, video: Path):
        h = _handler(method="HEAD")
        send_video_range(h, video)
        assert h.send_response.call_args[0][0] == 200
        headers = {c.args[0]: c.args[1] for c in h.send_header.call_args_list}
        assert headers.get("Content-Length") == str(video.stat().st_size)
        h.wfile.write.assert_not_called()

    def test_records_partial_response_bytes_for_access_log(self, video: Path):
        h = _handler(range_hdr="bytes=0-7")
        send_video_range(h, video)
        assert h._http_response_bytes == 8

    def test_records_full_response_bytes_for_access_log(self, video: Path):
        h = _handler()
        send_video_range(h, video)
        assert h._http_response_bytes == video.stat().st_size


class TestRangeClamping:
    """B-09: an over-large Range end must clamp to EOF, not return 416."""

    @pytest.fixture
    def thousand(self, tmp_path: Path) -> Path:
        p = tmp_path / "thousand.mp4"
        p.write_bytes(b"x" * 1000)
        return p

    def test_end_beyond_eof_clamps(self, thousand: Path):
        h = _handler(range_hdr="bytes=0-9999999999")
        send_video_range(h, thousand)
        assert h.send_response.call_args[0][0] == 206
        headers = {c.args[0]: c.args[1] for c in h.send_header.call_args_list}
        assert headers["Content-Range"] == "bytes 0-999/1000"
        assert headers["Content-Length"] == "1000"
        assert len(b"".join(c.args[0] for c in h.wfile.write.call_args_list)) == 1000

    def test_partial_start_with_huge_end_clamps(self, thousand: Path):
        h = _handler(range_hdr="bytes=200-9999999999")
        send_video_range(h, thousand)
        assert h.send_response.call_args[0][0] == 206
        headers = {c.args[0]: c.args[1] for c in h.send_header.call_args_list}
        assert headers["Content-Range"] == "bytes 200-999/1000"
        assert headers["Content-Length"] == "800"

    def test_start_at_eof_is_416(self, thousand: Path):
        h = _handler(range_hdr="bytes=1000-9999999999")
        send_video_range(h, thousand)
        assert h.send_response.call_args[0][0] == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE

    def test_bare_start_beyond_eof_is_416(self, thousand: Path):
        h = _handler(range_hdr="bytes=2000")
        send_video_range(h, thousand)
        assert h.send_response.call_args[0][0] == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
        headers = {c.args[0]: c.args[1] for c in h.send_header.call_args_list}
        assert headers["Content-Range"] == "bytes */1000"


class TestStreamDisconnect:
    """B-08: slow/stopped clients must not leave a traceback behind."""

    @pytest.mark.parametrize(
        "error",
        [TimeoutError("client stalled"), OSError("socket closed")],
    )
    def test_write_error_logs_once_and_returns(self, video: Path, caplog, error: OSError):
        h = _handler(range_hdr="bytes=0-7")
        h.wfile.write.side_effect = error
        with caplog.at_level(logging.DEBUG, logger="clio.ui.services.file_service"):
            send_video_range(h, video)
        assert "video stream write aborted by client" in caplog.text
        assert "Traceback" not in caplog.text
