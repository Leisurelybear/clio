"""Shared HTTP client policy: configured proxy, env proxy and loopback bypass.

AI providers, ASR and the FFmpeg installer used to disagree on where proxies
come from.  This module is the single place that turns an app/proxy config
into client settings; callers that use env-based libraries get a matching
context manager instead of a client object.
"""

from __future__ import annotations

import os
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from clio.utils import bypass_http_proxy

__all__ = [
    "HttpSettings",
    "build_client",
    "build_transports",
    "configured_proxy",
    "is_loopback_url",
    "open_loopback",
    "proxy_context",
    "resolve_http_settings",
]

_PROXY_ENV_KEYS = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


@dataclass(frozen=True)
class HttpSettings:
    timeout: float | None
    proxy: str | None
    trust_env: bool = True


def configured_proxy(config: Any | None) -> str | None:
    """Return the configured proxy URL, ignoring disabled/blank settings.

    Accepts an ``AppConfig`` (which owns ``config.proxy``), a bare
    ``ProxyConfig``, or any duck-typed object used by tests.  ``None`` means
    "use the environment" — never an explicit empty proxy.
    """
    proxy = getattr(config, "proxy", config)
    enabled = getattr(proxy, "enabled", False)
    url = getattr(proxy, "url", "")
    if enabled is True and isinstance(url, str) and url.strip():
        return url.strip()
    return None


def is_loopback_url(url: str) -> bool:
    """True for localhost/127.0.0.1/::1 endpoints (including Ollama defaults)."""
    try:
        host = (urlsplit(str(url)).hostname or "").lower().strip("[]")
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def resolve_http_settings(
    config: Any | None,
    *,
    timeout: float | None = None,
    loopback: bool = False,
) -> HttpSettings:
    """Resolve timeout/proxy/env-trust for one HTTP client."""
    seconds = timeout if timeout is not None else getattr(config, "timeout_sec", None)
    if seconds is not None:
        seconds = float(seconds)
    if loopback:
        # A loopback call must reach our own process even when a global proxy
        # is configured or inherited from the environment (B-12).
        return HttpSettings(timeout=seconds, proxy=None, trust_env=False)
    return HttpSettings(timeout=seconds, proxy=configured_proxy(config), trust_env=True)


def build_client(
    config: Any | None,
    *,
    loopback: bool = False,
    timeout: float | None = None,
    **kwargs: Any,
) -> httpx.Client:
    """Build an ``httpx.Client`` with the shared proxy/timeout policy."""
    settings = resolve_http_settings(config, timeout=timeout, loopback=loopback)
    if settings.timeout is not None:
        kwargs["timeout"] = settings.timeout
    if settings.proxy:
        kwargs["proxy"] = settings.proxy
    if not settings.trust_env:
        kwargs["trust_env"] = False
    return httpx.Client(**kwargs)


def build_transports(config: Any | None, *, loopback: bool = False) -> dict[str, Any]:
    """Transport kwargs for SDKs such as google-genai that own the client."""
    settings = resolve_http_settings(config, loopback=loopback)
    if settings.proxy is None:
        return {}
    return {
        "client_args": {"transport": httpx.HTTPTransport(proxy=settings.proxy)},
        "async_client_args": {"transport": httpx.AsyncHTTPTransport(proxy=settings.proxy)},
    }


@contextmanager
def proxy_context(config: Any | None = None, *, loopback: bool = False) -> Iterator[None]:
    """Apply the same policy to libraries that only understand env proxies.

    ``urllib``/``requests`` style callers do not take a client object; this
    context manager sets their proxy vars for the duration of a request and
    restores them afterwards.
    """
    if loopback:
        with bypass_http_proxy():
            yield
        return
    url = configured_proxy(config)
    if url is None:
        yield
        return
    previous = {key: os.environ.get(key) for key in _PROXY_ENV_KEYS}
    for key in _PROXY_ENV_KEYS:
        os.environ[key] = url
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextmanager
def open_loopback(request: urllib.request.Request | str, *, timeout: float) -> Iterator[Any]:
    """Open a loopback URL with every proxy bypassed (desktop local IPC)."""
    with bypass_http_proxy(), urllib.request.urlopen(request, timeout=timeout) as response:
        yield response
