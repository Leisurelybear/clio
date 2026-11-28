from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import threading
import time
import weakref
from dataclasses import dataclass, field
from pathlib import Path

from clio.schema import ARTIFACT_SCHEMA_VERSION

_STEPS = ["compress", "transcribe", "analyze", "voiceover", "plan", "label"]
_DEFAULT_FLUSH_INTERVAL_SEC = 0.5
_DEFAULT_MAX_PENDING_FLUSHES = 20
_STATE_INSTANCES: weakref.WeakSet = weakref.WeakSet()
_STATE_REGISTRY_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False


@dataclass
class _SharedState:
    data: dict
    lock: threading.Lock = field(default_factory=threading.Lock)


_STATE_DATA: weakref.WeakValueDictionary[str, _SharedState] = weakref.WeakValueDictionary()


def file_state_key(source: str | Path) -> str:
    """Return the persisted state key for one source file.

    ``Path`` inputs are keyed by a hash of the resolved absolute path so two
    same-named videos in different directories stay independent. Plain strings
    remain legacy filename keys and are still read from existing state files.
    """
    if isinstance(source, Path):
        digest = hashlib.sha256(os.path.normcase(str(source.resolve())).encode("utf-8")).hexdigest()
        return f"path:{digest[:20]}"
    return str(source)


def _flush_all_states() -> None:
    for state in list(_STATE_INSTANCES):
        state.flush()


def _register_state(state: ProcessingState) -> None:
    global _ATEXIT_REGISTERED
    with _STATE_REGISTRY_LOCK:
        _STATE_INSTANCES.add(state)
        if not _ATEXIT_REGISTERED:
            atexit.register(_flush_all_states)
            _ATEXIT_REGISTERED = True


class ProcessingState:
    """Per-file pipeline state matrix, persisted to output/.processing.json.

    Schema:
      version   — 1
      steps     — ordered step list
      files     — {state_key: {step: status|null}}

    New keys are ``path:<sha256 of absolute path>``; legacy filename keys
    written by older versions are still read and migrated on first use.
    """

    def __init__(
        self,
        output_dir: Path,
        *,
        flush_interval_sec: float = _DEFAULT_FLUSH_INTERVAL_SEC,
        max_pending_flushes: int = _DEFAULT_MAX_PENDING_FLUSHES,
    ):
        self._path = output_dir.resolve() / ".processing.json"
        # All instances in this process mutate the same snapshot under one lock.
        # A delayed flush from an earlier stage must never restore older statuses.
        with _STATE_REGISTRY_LOCK:
            key = os.path.normcase(str(self._path))
            shared = _STATE_DATA.get(key)
            if shared is None:
                shared = _SharedState(self._load())
                _STATE_DATA[key] = shared
            self._shared = shared
            self._lock = shared.lock
            self._data = shared.data
        self._flush_interval_sec = flush_interval_sec
        self._max_pending_flushes = max_pending_flushes
        self._dirty = False
        self._pending_flushes = 0
        self._last_flush_at = time.monotonic()
        self._flush_timer: threading.Thread | None = None
        _register_state(self)

    def _load(self) -> dict:
        default = {
            "_schema_version": ARTIFACT_SCHEMA_VERSION,
            "version": 1,
            "steps": list(_STEPS),
            "files": {},
        }
        if self._path.is_file():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                return default
            if not isinstance(data, dict):
                return default
            if not isinstance(data.get("files"), dict):
                return default
            data.setdefault("_schema_version", ARTIFACT_SCHEMA_VERSION)
            return data
        return default

    def _flush_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        suffix = os.urandom(4).hex()
        tmp = self._path.parent / f"{self._path.name}.{suffix}.tmp"
        tmp.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)
        self._dirty = False
        self._pending_flushes = 0
        self._last_flush_at = time.monotonic()

    def _should_flush_now_locked(self) -> bool:
        if not self._path.exists():
            return True
        if self._flush_interval_sec <= 0:
            return True
        if self._max_pending_flushes <= 0:
            return True
        if self._pending_flushes >= self._max_pending_flushes:
            return True
        return time.monotonic() - self._last_flush_at >= self._flush_interval_sec

    def _schedule_flush_locked(self) -> None:
        if self._flush_interval_sec <= 0 or self._flush_timer is not None:
            return
        t = threading.Thread(target=self._flush_sleeper, daemon=True)
        self._flush_timer = t
        t.start()

    def _flush_sleeper(self) -> None:
        time.sleep(self._flush_interval_sec)
        with self._lock:
            if self._flush_timer is None:
                return
            self._flush_timer = None
            if self._dirty:
                # Best-effort background flush: a transient write failure (locked or
                # delete-pending directory on Windows) must not kill this thread or
                # surface as an unhandled thread exception. State stays dirty, so the
                # next mark()/flush() retries.
                with contextlib.suppress(OSError):
                    self._flush_locked()

    def flush(self) -> None:
        with self._lock:
            self._flush_timer = None
            if self._dirty:
                self._flush_locked()

    def mark(self, source: str | Path, step: str, status: str) -> None:
        key = file_state_key(source)
        with self._lock:
            files = self._data.setdefault("files", {})
            if key not in files:
                files[key] = {s: None for s in _STEPS}
                if isinstance(source, Path):
                    # Legacy state files used the bare filename/stem. Carry
                    # their step statuses forward instead of losing history.
                    legacy = files.get(source.name) or files.get(source.stem)
                    if isinstance(legacy, dict):
                        files[key].update({name: value for name, value in legacy.items() if name in _STEPS})
            files[key][step] = status
            self._dirty = True
            self._pending_flushes += 1
            if self._should_flush_now_locked():
                self._flush_timer = None
                self._flush_locked()
            else:
                self._schedule_flush_locked()

    def reset_step(self, step: str) -> None:
        with self._lock:
            for entry in self._data.setdefault("files", {}).values():
                if step in entry:
                    entry[step] = None
            self._dirty = True
            self._flush_locked()

    def get_state(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._data))
