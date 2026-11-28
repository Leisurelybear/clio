from __future__ import annotations

import threading
import time
from typing import Any

_lock = threading.Lock()
_MAX = 10000
_logs: list[dict[str, Any]] = []
# Monotonic cursor: never reset on clear so open tabs keep receiving new lines.
_sequence = 0


def write(line: str) -> None:
    global _sequence
    with _lock:
        entry = {"ts": time.time(), "text": line, "seq": _sequence}
        _sequence += 1
        _logs.append(entry)
        if len(_logs) > _MAX:
            del _logs[: len(_logs) - _MAX]


def read(offset: int = 0) -> dict[str, Any]:
    with _lock:
        entries = list(_logs)
        total = _sequence
    result = [e for e in entries if e.get("seq", 0) >= offset] if offset > 0 else entries
    return {"logs": result, "total": total}


def clear() -> None:
    with _lock:
        _logs.clear()
