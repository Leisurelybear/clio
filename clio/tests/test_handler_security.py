from __future__ import annotations

import pytest

from clio.ui.handler_security import (
    API_TOKEN_COOKIE,
    api_token_source,
    has_valid_api_token,
    validate_local_session,
    validate_request_origin,
)

ALLOWED_HOSTS = ("127.0.0.1", "localhost", "::1")


@pytest.mark.parametrize(
    ("headers", "path", "token", "expected"),
    [
        ({}, "/api/env", "", True),
        ({}, "/api/env", None, True),
        ({"Authorization": "Bearer secret"}, "/api/env", "secret", True),
        ({}, "/api/env?token=secret", "secret", True),
        ({"Authorization": "Bearer wrong"}, "/api/env", "secret", False),
        ({}, "/api/env?token=wrong", "secret", False),
        ({"Authorization": "Basic secret"}, "/api/env", "secret", False),
    ],
)
def test_has_valid_api_token(headers, path, token, expected):
    assert has_valid_api_token(headers, path, token) is expected


def test_cookie_token_is_accepted_as_alternative():
    headers = {"Cookie": f"other=x; {API_TOKEN_COOKIE}=secret; theme=dark"}
    assert has_valid_api_token(headers, "/api/env", "secret") is True
    assert api_token_source(headers, "/api/env", "secret") == "cookie"


def test_wrong_cookie_token_is_rejected():
    headers = {"Cookie": f"{API_TOKEN_COOKIE}=wrong"}
    assert has_valid_api_token(headers, "/api/env", "secret") is False
    assert api_token_source(headers, "/api/env", "secret") is None


def test_malformed_cookie_header_is_ignored():
    headers: dict[str, str] = {"Cookie": "not-a-cookie"}
    assert has_valid_api_token(headers, "/api/env", "secret") is False


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"Host": "127.0.0.1:8765"}, None),
        ({"Host": "[::1]:8765"}, None),
        ({"Host": "evil.example.com"}, "api.invalid_host"),
        ({"Host": "127.0.0.1:8765", "Origin": "https://evil.example.com"}, "api.invalid_origin"),
        ({"Host": "127.0.0.1:8765", "Origin": "null"}, "api.invalid_origin"),
        ({"Host": "127.0.0.1:8765", "Referer": "https://evil.example.com/page"}, "api.invalid_origin"),
        ({"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}, None),
        ({"Host": "[::1]:8765", "Origin": "http://[::1]:8765"}, None),
        ({"Host": "127.0.0.1:8765", "Origin": "http://localhost:8765"}, "api.invalid_origin"),
        ({"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:9999"}, "api.invalid_origin"),
    ],
)
def test_validate_local_session(headers, expected):
    assert validate_local_session(headers, ALLOWED_HOSTS) == expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Host": "192.168.1.5:8765", "Origin": "http://192.168.1.5:8765"}, None),
        ({"Host": "192.168.1.5:8765", "Referer": "http://192.168.1.5:8765/index.html"}, None),
        ({"Host": "192.168.1.5:8765", "Origin": "http://evil.example.com"}, "api.invalid_origin"),
        ({"Host": "192.168.1.5:8765", "Origin": "http://192.168.1.5:9999"}, "api.invalid_origin"),
        ({"Origin": "http://192.168.1.5:8765"}, "api.invalid_origin"),
        ({"Host": "192.168.1.5:8765", "Origin": "null"}, "api.invalid_origin"),
    ],
)
def test_validate_request_origin_for_lan(headers, expected):
    assert validate_request_origin(headers) == expected


def test_non_loopback_host_must_be_in_allowlist():
    allowed = ("127.0.0.1", "localhost", "::1", "lan.local")
    lan_headers: dict[str, str] = {"Host": "lan.local:8765", "Origin": "http://lan.local:8765"}
    evil_headers: dict[str, str] = {"Host": "evil.example:8765", "Origin": "http://evil.example:8765"}
    assert validate_request_origin(lan_headers, allowed) is None
    assert validate_request_origin(evil_headers, allowed) == "api.invalid_host"


def test_sse_request_authenticates_with_cookie_and_no_query_token():
    path = "/api/tasks/stream?after=12"
    assert "token=" not in path
    headers: dict[str, str] = {"Cookie": f"{API_TOKEN_COOKIE}=secret"}
    assert api_token_source(headers, path, "secret") == "cookie"
