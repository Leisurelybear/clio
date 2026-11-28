"""O-08: one proxy/timeout/loopback policy for every HTTP caller."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch

from clio.ai.client import (
    build_client,
    build_transports,
    is_loopback_url,
    proxy_context,
    resolve_http_settings,
)
from clio.config import ProxyConfig


def _config(proxy: ProxyConfig) -> SimpleNamespace:
    return SimpleNamespace(proxy=proxy, timeout_sec=7.0)


def test_configured_proxy_is_used():
    cfg = _config(ProxyConfig(enabled=True, url="http://proxy:8080"))
    settings = resolve_http_settings(cfg)
    assert settings.proxy == "http://proxy:8080"
    assert settings.timeout == 7.0
    with patch("clio.ai.client.httpx.Client") as client_cls:
        build_client(cfg)
    client_cls.assert_called_once_with(timeout=7.0, proxy="http://proxy:8080")


def test_env_proxy_is_honoured_when_no_proxy_configured():
    cfg = _config(ProxyConfig(enabled=False, url=""))
    settings = resolve_http_settings(cfg, timeout=5)
    assert settings.proxy is None
    assert settings.trust_env is True  # httpx/urllib read HTTP(S)_PROXY
    with patch("clio.ai.client.httpx.Client") as client_cls:
        build_client(cfg, timeout=5)
    client_cls.assert_called_once_with(timeout=5.0)
    assert build_transports(cfg) == {}


def test_loopback_bypasses_configured_and_env_proxies():
    cfg = _config(ProxyConfig(enabled=True, url="http://proxy:8080"))
    assert is_loopback_url("http://localhost:11434/v1")
    assert is_loopback_url("http://127.0.0.1:8765/api")
    assert not is_loopback_url("https://api.deepseek.com/v1")
    settings = resolve_http_settings(cfg, loopback=True)
    assert settings.proxy is None
    assert settings.trust_env is False
    with patch("clio.ai.client.httpx.Client") as client_cls:
        build_client(cfg, loopback=True)
    client_cls.assert_called_once_with(timeout=7.0, trust_env=False)


def test_proxy_context_sets_and_restores_env(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://env-proxy:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy:3128")
    cfg = _config(ProxyConfig(enabled=True, url="http://config-proxy:8080"))
    with proxy_context(cfg):
        assert os.environ["HTTP_PROXY"] == "http://config-proxy:8080"
        assert os.environ["HTTPS_PROXY"] == "http://config-proxy:8080"
    assert os.environ["HTTP_PROXY"] == "http://env-proxy:3128"
    assert os.environ["HTTPS_PROXY"] == "http://env-proxy:3128"

    with proxy_context(cfg, loopback=True):
        assert "*" in os.environ["no_proxy"]
    assert os.environ["HTTP_PROXY"] == "http://env-proxy:3128"
