from __future__ import annotations

import threading
from pathlib import Path

from clio.processing_state import ProcessingState, file_state_key


class TestProcessingState:
    def test_mark_new_file(self, tmp_path: Path):
        state = ProcessingState(tmp_path)
        state.mark("GL010683", "compress", "done")
        data = state.get_state()
        assert data["version"] == 1
        assert data["steps"] == ["compress", "transcribe", "analyze", "voiceover", "plan", "label"]
        assert data["files"]["GL010683"]["compress"] == "done"

    def test_mark_multiple_steps(self, tmp_path: Path):
        state = ProcessingState(tmp_path)
        state.mark("GL010683", "compress", "done")
        state.mark("GL010683", "transcribe", "running")
        data = state.get_state()
        assert data["files"]["GL010683"]["compress"] == "done"
        assert data["files"]["GL010683"]["transcribe"] == "running"

    def test_mark_second_file(self, tmp_path: Path):
        state = ProcessingState(tmp_path)
        state.mark("GL010683", "compress", "done")
        state.mark("GL010684", "compress", "done")
        data = state.get_state()
        assert len(data["files"]) == 2

    def test_mark_unknown_step(self, tmp_path: Path):
        state = ProcessingState(tmp_path)
        state.mark("GL010683", "compress", "done")
        state.mark("GL010683", "nonexistent", "running")
        data = state.get_state()
        assert data["files"]["GL010683"]["nonexistent"] == "running"

    def test_reset_step(self, tmp_path: Path):
        state = ProcessingState(tmp_path)
        state.mark("GL010683", "compress", "done")
        state.mark("GL010683", "transcribe", "done")
        state.mark("GL010684", "compress", "done")
        state.reset_step("compress")
        data = state.get_state()
        assert data["files"]["GL010683"]["compress"] is None
        assert data["files"]["GL010683"]["transcribe"] == "done"
        assert data["files"]["GL010684"]["compress"] is None

    def test_persistence(self, tmp_path: Path):
        state1 = ProcessingState(tmp_path)
        state1.mark("GL010683", "compress", "done")
        state2 = ProcessingState(tmp_path)
        data = state2.get_state()
        assert data["files"]["GL010683"]["compress"] == "done"

    def test_corrupted_file_fallback(self, tmp_path: Path):
        pf = tmp_path / ".processing.json"
        pf.write_text("{{{corrupted", encoding="utf-8")
        state = ProcessingState(tmp_path)
        data = state.get_state()
        assert data["version"] == 1
        assert data["files"] == {}

    def test_get_state_returns_deep_copy(self, tmp_path: Path):
        state = ProcessingState(tmp_path)
        state.mark("GL010683", "compress", "done")
        data1 = state.get_state()
        data1["files"]["GL010683"]["compress"] = "modified"
        data2 = state.get_state()
        assert data2["files"]["GL010683"]["compress"] == "done"

    def test_background_flush_survives_transient_write_failure(self, tmp_path: Path, monkeypatch):
        state = ProcessingState(tmp_path, flush_interval_sec=0.0)
        state.mark("GL010683", "compress", "done")
        state._dirty = True
        state._flush_timer = threading.Timer(0, lambda: None)

        def _boom() -> None:
            raise OSError("transient failure")

        monkeypatch.setattr(state, "_flush_locked", _boom)

        state._flush_sleeper()

        assert state._dirty is True

    def test_delayed_flushes_share_latest_state_across_instances(self, tmp_path):
        first = ProcessingState(tmp_path, flush_interval_sec=3600)
        first.mark("source", "compress", "running")
        first.mark("source", "compress", "done")
        second = ProcessingState(tmp_path / ".", flush_interval_sec=3600)
        assert second.get_state()["files"]["source"]["compress"] == "done"
        second.mark("source", "transcribe", "done")
        # Either order must preserve both committed outcomes.
        second.flush()
        first.flush()
        import json

        saved = json.loads((tmp_path / ".processing.json").read_text(encoding="utf-8"))
        assert saved["files"]["source"]["compress"] == "done"
        assert saved["files"]["source"]["transcribe"] == "done"

    def test_concurrent_instances_preserve_all_updates_and_resets(self, tmp_path):
        states = [ProcessingState(tmp_path, flush_interval_sec=0) for _ in range(4)]
        threads = [
            threading.Thread(target=state.mark, args=(f"source-{index}", "compress", "done"))
            for index, state in enumerate(states)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
            assert not thread.is_alive()
        states[0].reset_step("compress")
        states[-1].mark("source-0", "analyze", "done")
        states[1].flush()
        saved = states[-1].get_state()["files"]
        assert len(saved) == 4
        assert all(entry["compress"] is None for entry in saved.values())
        assert saved["source-0"]["analyze"] == "done"

    def test_same_named_files_in_different_dirs_are_independent(self, tmp_path: Path):
        """R-10: absolute paths, not filenames, identify processing state."""
        state = ProcessingState(tmp_path, flush_interval_sec=0)
        a = tmp_path / "a" / "clip.mp4"
        b = tmp_path / "b" / "clip.mp4"
        state.mark(a, "compress", "done")
        state.mark(b, "compress", "error")
        files = state.get_state()["files"]
        assert len(files) == 2
        assert files[file_state_key(a)]["compress"] == "done"
        assert files[file_state_key(b)]["compress"] == "error"

    def test_legacy_filename_keys_are_migrated(self, tmp_path: Path):
        import json

        (tmp_path / ".processing.json").write_text(
            json.dumps({"version": 1, "steps": [], "files": {"clip.mp4": {"compress": "done", "analyze": "done"}}}),
            encoding="utf-8",
        )
        state = ProcessingState(tmp_path, flush_interval_sec=0)
        source = tmp_path / "trip" / "clip.mp4"
        state.mark(source, "transcribe", "done")
        files = state.get_state()["files"]
        assert files[file_state_key(source)]["compress"] == "done"
        assert files[file_state_key(source)]["analyze"] == "done"
        assert files[file_state_key(source)]["transcribe"] == "done"
