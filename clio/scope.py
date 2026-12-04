"""Resolve one immutable processing scope for preview, start, and execution."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clio.episodes import EpisodeValidationError, episode_files


@dataclass(frozen=True)
class ScopeSpec:
    """The exact media set and artifact scope used by one operation."""

    kind: str
    scope_id: str
    label: str
    files: tuple[str, ...] | None
    all_days: bool = False

    @property
    def day_label(self) -> str:
        """Legacy task APIs still call the artifact scope ``day_label``."""
        return self.scope_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "id": self.scope_id,
            "label": self.label,
            "files": list(self.files) if self.files is not None else None,
            "all_days": self.all_days,
        }


def resolve_scope(
    config: Any,
    *,
    kind: str | None = None,
    scope_id: str | None = None,
    day_label: str = "day1",
    files: list[str] | tuple[str, ...] | None = None,
    all_days: bool = False,
) -> ScopeSpec:
    """Resolve and validate a request into one stable scope contract.

    ``episode_id`` callers are represented as ``kind=episode``. Legacy callers
    continue to use capture-day or explicit-selection semantics.
    """
    if all_days and files is not None:
        raise ValueError("all_days cannot be combined with an explicit file selection")
    effective_kind = kind or ("selection" if files is not None else ("all_days" if all_days else "capture_day"))
    effective_id = (scope_id or day_label or "day1").strip()
    if not effective_id:
        raise ValueError("scope id must not be empty")

    if effective_kind == "episode":
        try:
            resolved = episode_files(config, effective_id)
        except EpisodeValidationError as exc:
            raise ValueError(str(exc)) from exc
        if not resolved:
            raise ValueError(f"episode {effective_id!r} has no matching selected media")
        if files is not None:
            allowed = {alias.casefold() for item in resolved for alias in (item, Path(item).name, Path(item).stem)}
            resolved = [
                item
                for item in files
                if any(alias.casefold() in allowed for alias in (item, Path(item).name, Path(item).stem))
            ]
        if not resolved:
            raise ValueError(f"episode {effective_id!r} has no selected media")
        return ScopeSpec("episode", effective_id, effective_id, tuple(dict.fromkeys(resolved)), False)

    if effective_kind == "selection":
        selected = tuple(dict.fromkeys(str(item) for item in (files or ()) if str(item).strip()))
        if not selected:
            raise ValueError("files must not be empty")
        return ScopeSpec("selection", effective_id, effective_id, selected, False)

    if effective_kind == "all_days":
        return ScopeSpec("all_days", effective_id, effective_id, None, True)

    return ScopeSpec("capture_day", effective_id, effective_id, None, False)
