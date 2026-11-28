"""Comment-preserving YAML writes for user-editable config files.

PyYAML's ``yaml.dump`` rewrites a whole document and discards every comment
and quotation style.  The UI saves one field at a time, so it must load the
existing file in ruamel.yaml's round-trip mode, apply the change, and write the
document back with its comments, ordering and inline notes intact.
"""

from __future__ import annotations

import io
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML, YAMLError
from ruamel.yaml.comments import CommentedMap

__all__ = [
    "YAMLError",
    "dump_yaml_document",
    "dumps_yaml",
    "load_yaml_document",
    "merge_yaml_updates",
    "sync_yaml_document",
]


def _yaml() -> YAML:
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def _to_rt(value: Any) -> Any:
    """Convert plain mappings/lists into round-trip representable values."""
    if isinstance(value, Mapping):
        result = CommentedMap()
        for key, item in value.items():
            result[key] = _to_rt(item)
        return result
    if isinstance(value, list):
        return [_to_rt(item) for item in value]
    return value


def load_yaml_document(path: Path) -> Any:
    """Load *path* in round-trip mode; missing/empty files give a mapping.

    A non-mapping document is returned as-is so callers can reject it with the
    same error they use for malformed config roots.
    """
    if not path.is_file():
        return CommentedMap()
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return CommentedMap()
    return _yaml().load(text)


def dump_yaml_document(document: Any) -> str:
    """Serialize a round-trip document while keeping its comments and order."""
    stream = io.StringIO()
    _yaml().dump(document, stream)
    return stream.getvalue()


def dumps_yaml(data: Mapping[str, Any]) -> str:
    """Serialize a plain mapping as a new round-trip YAML document."""
    return dump_yaml_document(_to_rt(data))


def _merge(target: CommentedMap, updates: Mapping[str, Any]) -> None:
    """Set updated keys recursively, leaving all other keys/comments alone."""
    for key, value in updates.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = _to_rt(value)


def merge_yaml_updates(path: Path, updates: Mapping[str, Any]) -> str:
    """Render *path* with only the supplied keys changed, comments intact."""
    document = load_yaml_document(path)
    _merge(document, updates)
    return dump_yaml_document(document)


def _sync(target: CommentedMap, updates: Mapping[str, Any]) -> None:
    """Replace the fields supplied by *updates*, dropping removed siblings."""
    for key in list(target):
        if key not in updates:
            del target[key]
    for key, value in updates.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _sync(target[key], value)
        else:
            target[key] = _to_rt(value)


def sync_yaml_document(path: Path, updates: Mapping[str, Any]) -> str:
    """Render *path* with the supplied sections synchronized, comments intact.

    Top-level sections the UI did not send are left untouched (so a partial
    save cannot drop unrelated comments); within a section that *was* sent,
    missing keys are removed, preserving the old full-payload semantics for
    provider deletion and replacement saves.
    """
    document = load_yaml_document(path)
    for key, value in updates.items():
        if isinstance(value, Mapping) and isinstance(document.get(key), dict):
            _sync(document[key], value)
        else:
            document[key] = _to_rt(value)
    return dump_yaml_document(document)
