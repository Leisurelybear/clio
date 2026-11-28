"""Tests for clio/progress.py — ProgressTracker."""

from __future__ import annotations

from clio.progress import ProgressTracker


class TestProgressTracker:
    def test_keeps_state_in_memory_without_file(self, tmp_path):
        t = ProgressTracker(tmp_path)
        assert t._data["status"] == "running"
        assert not (tmp_path / ".progress.json").exists()

    def test_update_phase(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.update(phase="analyze", total=10, message="analyzing...")
        assert t._data["phase"] == "analyze"
        assert t._data["current"] == 0
        assert t._data["total"] == 10
        assert t._data["message"] == "analyzing..."

    def test_update_current(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.update(phase="compress", total=5)
        t.update(current=3)
        assert t._data["current"] == 3

    def test_next_increments(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.update(phase="compress", total=3)
        t.next()
        t.next(message="done 2")
        assert t._data["current"] == 2
        assert t._data["message"] == "done 2"

    def test_done_sets_status(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.done("all complete")
        assert t._data["status"] == "done"
        assert t._data["message"].endswith("all complete")

    def test_error_sets_status(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.error("something went wrong")
        assert t._data["status"] == "error"
        assert t._data["message"] == "something went wrong"

    def test_eta_computed(self, tmp_path, fake_time):
        # monotonic: __init__, phase-change reset, current=1 compute, current=2 compute
        fake_time("clio.progress", 0.0, 0.0, 2.0, 4.0)
        t = ProgressTracker(tmp_path)
        t.update(phase="compress", total=10, current=1)
        t.update(current=2)
        # elapsed 4s, rate 0.5/s, 8 items left
        assert t._data["eta_sec"] == 16

    def test_eta_is_none_when_no_progress(self, tmp_path, fake_time):
        fake_time("clio.progress", 42.0)  # constant clock
        t = ProgressTracker(tmp_path)
        t.update(phase="compress", total=10)
        t.next()
        assert t._data["eta_sec"] is None  # elapsed = 0 → rate = 0 → eta = None

    def test_starts_at_zero(self, tmp_path):
        t = ProgressTracker(tmp_path)
        assert t._data["current"] == 0
        assert t._data["total"] == 0

    def test_repeated_updates_keep_consistent_state(self, tmp_path):
        t = ProgressTracker(tmp_path)
        for i in range(100):
            t.update(phase="test", current=i)
            assert t._data["current"] == i

    def test_repeated_next_updates_keep_consistent_state(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.update(phase="test", total=5)
        for i in range(20):
            t.next(message=f"step {i}")
        assert t._data["current"] == 20
        assert t._data["message"] == "step 19"

    def test_no_progress_file_is_written(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.update(phase="test", total=2, current=1)
        t.next()
        t.log("line")
        t.done("finished")
        assert not (tmp_path / ".progress.json").exists()
        assert not list(tmp_path.glob(".progress.json.*.tmp"))

    def test_output_dir_is_not_created(self, tmp_path):
        sub = tmp_path / "nested" / "dirs"
        ProgressTracker(sub)
        assert not sub.is_dir()

    def test_log_appends(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.log("first line")
        t.log("second line")
        assert t._data["logs"] == ["first line", "second line"]

    def test_cancelled_sets_status(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.cancelled("用户中断")
        assert t._data["status"] == "cancelled"
        assert t._data["phase"] == "cancelled"
        assert "用户中断" in t._data["message"]

    def test_log_truncates_at_100(self, tmp_path):
        t = ProgressTracker(tmp_path)
        for i in range(105):
            t.log(f"line {i}")
        assert len(t._data["logs"]) == 100
        assert t._data["logs"][0] == "line 5"  # first 5 were dropped
        assert t._data["logs"][-1] == "line 104"

    def test_phase_change_resets_eta_clock(self, tmp_path, fake_time):
        # __init__, phase-a reset, phase-a compute, phase-b reset, current=2 compute
        fake_time("clio.progress", 100.0, 100.0, 110.0, 200.0, 202.0)
        t = ProgressTracker(tmp_path)
        t.update(phase="a", total=10, current=5)
        t.update(phase="b", total=10)
        t.update(current=2)
        # elapsed 2, rate=1, remaining 8
        assert t._data["eta_sec"] == 8

    def test_same_phase_message_update_preserves_current(self, tmp_path):
        """Re-issuing phase with only a message must NOT reset current (regression)."""
        t = ProgressTracker(tmp_path)
        t.update(phase="transcribe", total=142, current=0)
        t.next()
        t.next()
        # Progress callbacks (extract/whisper %) resend phase + message only.
        t.update(phase="transcribe", message="GX010700: 提取音频 (50%)")
        assert t._data["phase"] == "transcribe"
        assert t._data["current"] == 2
        assert t._data["total"] == 142

    def test_phase_reentry_resets_current(self, tmp_path):
        t = ProgressTracker(tmp_path)
        t.update(phase="compress", total=5, current=3)
        t.update(phase="analyze", total=5, current=2)
        t.update(phase="compress", total=5)
        assert t._data["phase"] == "compress"
        assert t._data["current"] == 0
