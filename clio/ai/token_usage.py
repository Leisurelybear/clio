"""Token usage tracking — records AI token consumption and estimated cost per project."""

from __future__ import annotations

import copy
import json
import os
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import TYPE_CHECKING, Any

from clio.utils import write_json_atomic

if TYPE_CHECKING:
    from clio.ai.base import TokenUsage


class TokenUsageStore(ABC):
    @abstractmethod
    def record(
        self,
        task: str,
        model: str,
        usage: TokenUsage,
        *,
        provider: str = "",
        prompt_version: str = "",
        cost_usd: float = 0.0,
        price_known: bool = True,
    ) -> None: ...
    @abstractmethod
    def get_stats(self) -> dict[str, Any]: ...
    @abstractmethod
    def close(self) -> None: ...


_EMPTY_STATS: dict[str, Any] = {
    "total": {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
        "unknown_price_calls": 0,
    },
    "by_model": {},
    "by_task": {},
    "history": [],
}


def estimate_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    prompt_price_per_1m_usd: float = 0.0,
    completion_price_per_1m_usd: float = 0.0,
) -> float:
    cost = (
        prompt_tokens * max(0.0, prompt_price_per_1m_usd) + completion_tokens * max(0.0, completion_price_per_1m_usd)
    ) / 1_000_000
    return round(cost, 8)


def _add_cost(bucket: dict[str, Any], cost_usd: float) -> None:
    bucket["cost_usd"] = round(float(bucket.get("cost_usd", 0.0)) + cost_usd, 8)


def _merge_stats(
    stats: dict[str, Any],
    task: str,
    model: str,
    pt: int,
    ct: int,
    tt: int,
    cost_usd: float = 0.0,
    price_known: bool = True,
) -> None:
    total = stats["total"]
    total["prompt_tokens"] += pt
    total["completion_tokens"] += ct
    total["total_tokens"] += tt
    _add_cost(total, cost_usd)
    if not price_known:
        total["unknown_price_calls"] = int(total.get("unknown_price_calls", 0)) + 1

    model_key = stats["by_model"].setdefault(
        model,
        {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "calls": 0,
            "cost_usd": 0.0,
            "unknown_price_calls": 0,
        },
    )
    model_key["prompt_tokens"] += pt
    model_key["completion_tokens"] += ct
    model_key["total_tokens"] += tt
    model_key["calls"] += 1
    _add_cost(model_key, cost_usd)
    if not price_known:
        model_key["unknown_price_calls"] = int(model_key.get("unknown_price_calls", 0)) + 1

    task_key = stats["by_task"].setdefault(
        task,
        {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "calls": 0,
            "cost_usd": 0.0,
            "unknown_price_calls": 0,
        },
    )
    task_key["prompt_tokens"] += pt
    task_key["completion_tokens"] += ct
    task_key["total_tokens"] += tt
    task_key["calls"] += 1
    _add_cost(task_key, cost_usd)
    if not price_known:
        task_key["unknown_price_calls"] = int(task_key.get("unknown_price_calls", 0)) + 1


_MAX_TOKEN_HISTORY = 500

# The lock belongs to the file, not to a store instance: every task creates its
# own FileTokenUsageStore, so an instance lock lets concurrent read-modify-write
# cycles lose each other's counts (R-10).
_PATH_LOCKS: dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _lock_for_path(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


class FileTokenUsageStore(TokenUsageStore):
    def __init__(self, output_dir: str):
        self._path = Path(output_dir) / ".token_usage.json"
        self._lock = _lock_for_path(self._path)

    def record(
        self,
        task: str,
        model: str,
        usage: TokenUsage,
        *,
        provider: str = "",
        prompt_version: str = "",
        cost_usd: float = 0.0,
        price_known: bool = True,
    ) -> None:
        with self._lock:
            raw = self._read_raw()
            entry = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "task": task,
                "model": model,
                "provider": provider,
                "prompt_version": prompt_version,
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "total_tokens": usage.total_tokens,
                "cost_usd": round(cost_usd, 8),
                "price_known": bool(price_known),
            }
            raw["history"].append(entry)
            if len(raw["history"]) > _MAX_TOKEN_HISTORY:
                raw["history"] = raw["history"][-_MAX_TOKEN_HISTORY:]
            _merge_stats(
                raw,
                task,
                model,
                usage.prompt_tokens,
                usage.completion_tokens,
                usage.total_tokens,
                cost_usd,
                price_known=price_known,
            )
            write_json_atomic(self._path, raw)

    def get_stats(self) -> dict[str, Any]:
        # Release the file lock before handing the snapshot to the caller.
        with self._lock:
            stats = self._read_raw()
        return stats

    def close(self) -> None:
        pass

    def _read_raw(self) -> dict[str, Any]:
        if not self._path.is_file():
            return copy.deepcopy(_EMPTY_STATS)
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return copy.deepcopy(_EMPTY_STATS)
        if not isinstance(data, dict) or "history" not in data or not isinstance(data.get("history"), list):
            return copy.deepcopy(_EMPTY_STATS)
        total = data.setdefault("total", {})
        if isinstance(total, dict):
            total.setdefault("cost_usd", 0.0)
            total.setdefault("unknown_price_calls", 0)
        for bucket_name in ("by_model", "by_task"):
            buckets = data.get(bucket_name)
            if isinstance(buckets, dict):
                for bucket in buckets.values():
                    if isinstance(bucket, dict):
                        bucket.setdefault("cost_usd", 0.0)
                        bucket.setdefault("unknown_price_calls", 0)
        return data
