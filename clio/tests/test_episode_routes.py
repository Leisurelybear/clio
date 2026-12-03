from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from clio.ui.routes.plan import handle_get_episodes, handle_put_episodes


def _handler(project: Path) -> MagicMock:
    handler = MagicMock()
    handler._resolve_project_dir.return_value = project
    return handler


def test_episode_routes_round_trip(tmp_path: Path) -> None:
    handler = _handler(tmp_path)
    handle_get_episodes(handler, {})
    assert handler._send_json.call_args.args[0] == {"ok": True, "version": 1, "episodes": []}

    handle_put_episodes(
        handler,
        {},
        {"version": 1, "episodes": [{"id": "food", "name": "Food", "members": ["A.MP4"]}]},
    )
    payload = handler._send_json.call_args.args[0]
    assert payload["ok"] is True
    assert (tmp_path / "episodes.json").is_file()

    handle_get_episodes(handler, {})
    assert handler._send_json.call_args.args[0]["episodes"][0]["id"] == "food"


def test_episode_routes_reject_malformed_manifest(tmp_path: Path) -> None:
    handler = _handler(tmp_path)
    handle_put_episodes(handler, {}, {"episodes": [{"id": "../bad"}]})
    assert handler._send_json.call_args.args[1] == 400
    assert not (tmp_path / "episodes.json").exists()

    (tmp_path / "episodes.json").write_text("[]", encoding="utf-8")
    handle_get_episodes(handler, {})
    assert handler._send_json.call_args.args[1] == 400
