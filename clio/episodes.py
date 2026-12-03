"""Project-defined multi-membership episode collections."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from clio.identity import load_identity
from clio.tasks._video_loader import load_selected_videos
from clio.utils import write_text_atomic
from clio.vmeta import VideoMeta

EPISODES_FILENAME = "episodes.json"
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,59}$")


class EpisodeValidationError(ValueError):
    """The project episode manifest is malformed or unsafe."""


@dataclass(frozen=True)
class Episode:
    id: str
    name: str
    members: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "members": list(self.members)}


@dataclass(frozen=True)
class EpisodeCatalog:
    episodes: tuple[Episode, ...] = ()
    version: int = 1

    def get(self, episode_id: str) -> Episode | None:
        return next((item for item in self.episodes if item.id == episode_id), None)

    def to_dict(self) -> dict[str, Any]:
        return {"version": self.version, "episodes": [item.to_dict() for item in self.episodes]}


def episodes_path(project_dir: Path) -> Path:
    return project_dir / EPISODES_FILENAME


def _text(value: Any, field: str, *, max_len: int = 400) -> str:
    if not isinstance(value, str):
        raise EpisodeValidationError(f"{field} must be a string")
    value = value.strip()
    if not value or len(value) > max_len:
        raise EpisodeValidationError(f"{field} is empty or too long")
    return value


def _parse(raw: Any) -> EpisodeCatalog:
    if raw is None:
        return EpisodeCatalog()
    if not isinstance(raw, dict):
        raise EpisodeValidationError("episodes.json must contain an object")
    version = raw.get("version", 1)
    if version != 1:
        raise EpisodeValidationError("unsupported episodes.json version")
    rows = raw.get("episodes", [])
    if not isinstance(rows, list):
        raise EpisodeValidationError("episodes must be a list")
    result: list[Episode] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise EpisodeValidationError("each episode must be an object")
        episode_id = _text(row.get("id"), "episode.id", max_len=60)
        if not _ID_RE.fullmatch(episode_id):
            raise EpisodeValidationError(f"invalid episode id: {episode_id!r}")
        if episode_id in seen:
            raise EpisodeValidationError(f"duplicate episode id: {episode_id!r}")
        seen.add(episode_id)
        name = _text(row.get("name") or episode_id, "episode.name")
        members = row.get("members", [])
        if not isinstance(members, list) or not all(isinstance(item, str) for item in members):
            raise EpisodeValidationError(f"episode {episode_id!r} members must be a list of strings")
        normalized = tuple(dict.fromkeys(item.strip() for item in members if item.strip()))
        if len(normalized) > 10_000:
            raise EpisodeValidationError(f"episode {episode_id!r} has too many members")
        result.append(Episode(episode_id, name, normalized))
    return EpisodeCatalog(tuple(result), int(version))


def load_episode_catalog(project_dir: Path) -> EpisodeCatalog:
    path = episodes_path(project_dir)
    if not path.is_file():
        return EpisodeCatalog()
    try:
        return _parse(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise EpisodeValidationError(f"cannot read {path.name}: {exc}") from exc


def save_episode_catalog(project_dir: Path, raw: Any) -> EpisodeCatalog:
    catalog = _parse(raw)
    path = episodes_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(catalog.to_dict(), ensure_ascii=False, indent=2) + "\n")
    return catalog


def episode_member_aliases(data: dict[str, Any], path: Path) -> set[str]:
    """Return stable aliases accepted for one analysis artifact."""
    values: set[str] = {path.name, path.stem}
    for key in ("source_file", "source_path", "compressed_file", "compressed_path"):
        value = data.get(key)
        if value:
            item = Path(str(value))
            values.update({item.name, item.stem})
    identity = load_identity(data)
    if identity is not None:
        values.update({identity.original_stem, Path(identity.original_path).name, Path(identity.original_path).stem})
        values.update({identity.compressed_stem, Path(identity.compressed_path).name})
        if identity.segment_index is not None:
            values.add(f"{identity.original_stem}_seg{identity.segment_index:02d}")
    return {value.strip().casefold() for value in values if value and value.strip()}


def episode_matches(data: dict[str, Any], path: Path, members: set[str]) -> bool:
    """Whether an analysis artifact belongs to a resolved member alias set."""
    return bool(members.intersection(episode_member_aliases(data, path)))


def episode_member_set(project_dir: Path, episode_id: str) -> set[str]:
    catalog = load_episode_catalog(project_dir)
    episode = catalog.get(episode_id)
    if episode is None:
        raise EpisodeValidationError(f"unknown episode: {episode_id}")
    return {item.casefold() for item in episode.members}


def episode_files(config: Any, episode_id: str) -> list[str]:
    """Resolve an episode to selected source files for task APIs.

    Resolution starts from ``videos.json`` so a user can build an episode before
    compression or analysis.  Analysis JSON and compressed sidecars add aliases
    for older manifests that refer to generated artifacts.
    """
    project_dir = getattr(config, "project_dir", None)
    if project_dir is None:
        raise EpisodeValidationError("project directory is not configured")
    project_dir = Path(project_dir)
    catalog = load_episode_catalog(project_dir)
    episode = catalog.get(episode_id)
    if episode is None:
        raise EpisodeValidationError(f"unknown episode: {episode_id}")
    wanted = {item.casefold() for item in episode.members}
    result: list[str] = []
    artifact_sources: list[str] = []
    selected = load_selected_videos(project_dir)
    source_by_alias: dict[str, list[Path]] = {}
    for source in selected:
        project_relative = source if source.is_absolute() else project_dir / source
        aliases = (
            source.name,
            source.stem,
            str(source),
            str(project_relative),
            str(project_relative.resolve()),
        )
        for alias in aliases:
            bucket = source_by_alias.setdefault(alias.casefold(), [])
            if source not in bucket:
                bucket.append(source)
    matched: set[Path] = set()

    def resolve_alias(alias: str) -> Path | None:
        candidates = source_by_alias.get(alias.casefold(), [])
        return candidates[0] if len(candidates) == 1 else None

    def add_from_data(data: dict[str, Any], path: Path) -> None:
        aliases = episode_member_aliases(data, path)
        for alias in aliases:
            source = resolve_alias(alias)
            if source is not None:
                matched.add(source)

    texts_dir = Path(getattr(config, "texts_dir", project_dir / "output" / "texts"))
    for path in sorted(texts_dir.glob("*.json")) if texts_dir.is_dir() else ():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not episode_matches(data, path, wanted):
            continue
        add_from_data(data, path)
        source = data.get("source_file") or data.get("source_path")
        if source:
            candidate = resolve_alias(Path(str(source)).name)
            if candidate is not None:
                matched.add(candidate)
            else:
                artifact_sources.append(str(source))

    compressed_dir = Path(getattr(config, "compressed_dir", project_dir / "output" / "compressed"))
    if compressed_dir.is_dir():
        for path in sorted(compressed_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() in {".json", ".vmeta", ".vindex"}:
                continue
            meta = VideoMeta.read(path)
            if meta is None:
                continue
            aliases = {
                path.name.casefold(),
                path.stem.casefold(),
                str(meta.source_path).casefold(),
                Path(meta.source_path).name.casefold(),
                Path(meta.source_path).stem.casefold(),
            }
            if aliases & wanted:
                source = resolve_alias(Path(meta.source_path).name)
                if source is not None:
                    matched.add(source)

    # Direct source members are valid even before derived artifacts exist.
    for alias in wanted:
        source = resolve_alias(alias)
        if source is not None:
            matched.add(source)
    for source in selected:
        if source in matched:
            result.append(str(source))
    if result:
        return result
    # Legacy projects may not have videos.json. Keep day/analysis workflows
    # usable by returning the source reference recorded in the matching artifact.
    return list(dict.fromkeys(Path(item).name for item in artifact_sources if item.strip()))
