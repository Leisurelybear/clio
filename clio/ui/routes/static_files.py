"""Route handlers: /, /index.html, /favicon.ico, /static/*"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from clio.ui.handler_protocol import HandlerProtocol


def handle_index(handler: HandlerProtocol) -> None:
    """Handle GET / or /index.html."""
    handler._send_static("index.html")


def handle_favicon(handler: HandlerProtocol) -> None:
    """Handle GET /favicon.ico — return a simple SVG favicon, avoid 404."""
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><text y=".9em" font-size="90">📹</text></svg>'
    body = svg.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "image/svg+xml")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "public, max-age=31536000")
    handler.end_headers()
    handler.wfile.write(body)


def handle_static(handler: HandlerProtocol, rel: str) -> None:
    """Handle GET /static/<path>."""
    if ".." in rel or rel.startswith("/"):
        return handler.send_error(HTTPStatus.FORBIDDEN)
    handler._send_static(rel)
