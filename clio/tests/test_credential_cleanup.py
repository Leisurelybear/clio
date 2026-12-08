"""Behavioral coverage of credential cleanup when providers are deleted."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
import yaml

from clio.credentials import CredentialService
from clio.credentials.stores import DotenvStore, KeyringStore
from clio.ui.routes import credentials as routes
from clio.ui.routes.config_routes import handle_delete_provider


class MemoryKeyring:
    def __init__(self):
        self.values = {}

    def get_password(self, service, account):
        return self.values.get((service, account))

    def set_password(self, service, account, value):
        self.values[service, account] = value

    def delete_password(self, service, account):
        self.values.pop((service, account), None)


@pytest.fixture
def backend(monkeypatch):
    keyring = KeyringStore(MemoryKeyring())
    monkeypatch.setattr("clio.credentials.service.KeyringStore", lambda: keyring)
    return keyring


def _write(path, raw):
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")


def _base(providers=None, credentials=None):
    raw = {
        "config_version": "V2",
        "ai": {
            "providers": {
                "gemini": {"type": "gemini", "api_key_env": "GEMINI_API_KEY", "models": ["test"]},
                **(providers or {}),
            }
        },
    }
    if credentials:
        raw["credentials"] = credentials
    return raw


@pytest.fixture
def handler(tmp_path, monkeypatch, backend):
    for name in ("GEMINI_API_KEY", "CUSTOM_API_KEY", "SHARED_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.yaml"
    _write(path, _base())
    instance = MagicMock()
    instance.config_path = path
    instance.__class__._config_cache = MagicMock()
    return instance


def payload(handler):
    return handler._send_json.call_args.args[0]


def status_code(handler):
    args = handler._send_json.call_args.args
    return args[1] if len(args) > 1 else 200


EXPLICIT_META = {"label": "custom", "env_name": "CUSTOM_API_KEY", "backend_account": "custom_api_key"}
EXPLICIT_PROVIDER = {
    "type": "openai",
    "api_key_env": "CUSTOM_API_KEY",
    "credential_ref": "custom_api_key",
    "models": ["m"],
}


def test_purge_clears_every_writable_source(tmp_path, backend):
    raw = _base({"custom": {"type": "openai", "models": ["m"]}})
    backend.set("custom_api_key", "keyring-secret")
    DotenvStore(tmp_path / ".env").set("CUSTOM_API_KEY", "dotenv-secret")
    service = CredentialService(raw, tmp_path, environ={})

    remaining = service.purge("custom_api_key")

    assert remaining == []
    assert backend.get("custom_api_key") is None
    assert DotenvStore(tmp_path / ".env").get("CUSTOM_API_KEY") is None


def test_purge_reports_read_only_environment(tmp_path, backend):
    raw = _base({"custom": {"type": "openai", "models": ["m"]}})
    service = CredentialService(raw, tmp_path, environ={"CUSTOM_API_KEY": "shell-secret"})

    assert service.purge("custom_api_key") == ["environment"]


def test_purge_tolerates_unavailable_keyring(tmp_path, backend):
    raw = _base({"custom": {"type": "openai", "models": ["m"]}})
    DotenvStore(tmp_path / ".env").set("CUSTOM_API_KEY", "dotenv-secret")
    service = CredentialService(raw, tmp_path, environ={})
    service.keyring.backend = None

    assert service.purge("custom_api_key") == []
    assert DotenvStore(tmp_path / ".env").get("CUSTOM_API_KEY") is None


def test_orphaned_dotenv_key_is_listed(handler):
    DotenvStore(handler.config_path.parent / ".env").set("CUSTOM_API_KEY", "orphan-secret")

    routes.handle_get_credentials(handler, {})

    entries = {entry["id"]: entry for entry in payload(handler)["credentials"]}
    assert entries["custom_api_key"]["orphaned"] is True
    assert entries["custom_api_key"]["consumers"] == []
    assert entries["gemini_api_key"]["orphaned"] is False
    assert "orphan-secret" not in str(payload(handler))


def test_orphaned_metadata_is_listed(handler, backend):
    _write(handler.config_path, _base(credentials={"custom_api_key": EXPLICIT_META}))
    backend.set("custom_api_key", "orphan-secret")

    routes.handle_get_credentials(handler, {})

    entries = {entry["id"]: entry for entry in payload(handler)["credentials"]}
    assert entries["custom_api_key"]["orphaned"] is True


def test_delete_all_removes_orphan_secret_and_metadata(handler, backend):
    _write(handler.config_path, _base(credentials={"custom_api_key": EXPLICIT_META}))
    backend.set("custom_api_key", "keyring-secret")
    DotenvStore(handler.config_path.parent / ".env").set("CUSTOM_API_KEY", "dotenv-secret")

    routes.handle_delete_credential(handler, {"scope": ["all"], "confirmed": ["true"]}, "custom_api_key")

    assert payload(handler)["ok"] is True
    assert payload(handler)["removed"] is True
    assert backend.get("custom_api_key") is None
    assert DotenvStore(handler.config_path.parent / ".env").get("CUSTOM_API_KEY") is None
    saved = yaml.safe_load(handler.config_path.read_text(encoding="utf-8"))
    assert "custom_api_key" not in (saved.get("credentials") or {})


def test_delete_all_removes_implicit_orphan_without_metadata(handler):
    DotenvStore(handler.config_path.parent / ".env").set("CUSTOM_API_KEY", "orphan-secret")

    routes.handle_delete_credential(handler, {"scope": ["all"], "confirmed": ["true"]}, "custom_api_key")

    assert payload(handler)["ok"] is True
    assert DotenvStore(handler.config_path.parent / ".env").get("CUSTOM_API_KEY") is None


def test_delete_all_rejects_credential_in_use(handler, backend):
    _write(
        handler.config_path,
        _base({"custom": EXPLICIT_PROVIDER}, credentials={"custom_api_key": EXPLICIT_META}),
    )
    backend.set("custom_api_key", "live-secret")

    routes.handle_delete_credential(handler, {"scope": ["all"], "confirmed": ["true"]}, "custom_api_key")

    assert payload(handler)["ok"] is False
    assert status_code(handler) == 409
    assert backend.get("custom_api_key") == "live-secret"


def test_delete_all_requires_confirmation(handler, backend):
    backend.set("custom_api_key", "orphan-secret")

    routes.handle_delete_credential(handler, {"scope": ["all"]}, "custom_api_key")

    assert payload(handler)["ok"] is False
    assert backend.get("custom_api_key") == "orphan-secret"


def test_delete_provider_purges_unshared_credential(handler, backend):
    _write(
        handler.config_path,
        _base({"custom": EXPLICIT_PROVIDER}, credentials={"custom_api_key": EXPLICIT_META}),
    )
    backend.set("custom_api_key", "keyring-secret")
    DotenvStore(handler.config_path.parent / ".env").set("CUSTOM_API_KEY", "dotenv-secret")

    handle_delete_provider(handler, {"purge_credential": ["true"]}, "custom")

    assert payload(handler)["ok"] is True
    assert payload(handler)["credential_purged"] is True
    assert backend.get("custom_api_key") is None
    assert DotenvStore(handler.config_path.parent / ".env").get("CUSTOM_API_KEY") is None
    saved = yaml.safe_load(handler.config_path.read_text(encoding="utf-8"))
    assert "custom" not in saved["ai"]["providers"]
    assert "custom_api_key" not in (saved.get("credentials") or {})


def test_delete_provider_purges_implicit_credential(handler, backend):
    _write(handler.config_path, _base({"custom": {"type": "openai", "models": ["m"]}}))
    backend.set("custom_api_key", "keyring-secret")

    handle_delete_provider(handler, {"purge_credential": ["true"]}, "custom")

    assert payload(handler)["ok"] is True
    assert backend.get("custom_api_key") is None


def test_delete_provider_keeps_shared_credential(handler, backend):
    shared_meta = {"label": "shared", "env_name": "SHARED_API_KEY", "backend_account": "shared_api_key"}
    provider = {"type": "openai", "credential_ref": "shared_api_key", "models": ["m"]}
    _write(
        handler.config_path,
        _base(
            {
                "custom": {**provider, "api_key_env": "CUSTOM_API_KEY"},
                "other": {**provider, "api_key_env": "OTHER_API_KEY"},
            },
            credentials={"shared_api_key": shared_meta},
        ),
    )
    backend.set("shared_api_key", "shared-secret")

    handle_delete_provider(handler, {"purge_credential": ["true"]}, "custom")

    assert payload(handler)["ok"] is True
    assert payload(handler)["credential_purged"] is False
    assert backend.get("shared_api_key") == "shared-secret"


def test_delete_provider_without_purge_keeps_secret(handler, backend):
    _write(handler.config_path, _base({"custom": {"type": "openai", "models": ["m"]}}))
    backend.set("custom_api_key", "keyring-secret")

    handle_delete_provider(handler, {}, "custom")

    assert payload(handler)["ok"] is True
    assert backend.get("custom_api_key") == "keyring-secret"
