"""Isolated Windows turns and MEL wait telemetry. No media or GPU required."""

from contextlib import nullcontext
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

import gpu_static
import gpu_wait
import library_mel
import library_runner
import light_native
import light_reference
from export_progress import ProgressFile, rate_text, work_text
from mel.base import _light_progress, _write_light


class WaitProgressTests(unittest.TestCase):
    def test_after_metering_track_bytes_and_finish_only_on_success(self):
        with TemporaryDirectory() as tmp:
            src, dst = Path(tmp, "picture.hevc"), Path(tmp, "light.hevc")
            src.write_bytes(b"\0\0\1\x26\x01\x80\x99" * 12)
            size = src.stat().st_size
            stop = threading.Event()
            feed = Mock()
            _write_light(src, dst, (800, 200), feed, stop)
            self.assertTrue(dst.is_file())
            stages = [c.args for c in feed.stage.call_args_list]
            self.assertEqual(stages[0], ("light_write", 0, size, "bytes"))
            self.assertEqual(stages[-1], ("light_write", size, size, "bytes"))
            self.assertEqual(feed.call_args.args[0], 61)
            for invalid in (True, False):
                feed.reset_mock()
                if not invalid:
                    stop.set()
                src.write_bytes(b"\0\0\1\x4e\x01" if invalid else b"\0\0\1\x26\x01\x80\x99")
                out = Path(tmp, "partial.hevc")
                with self.assertRaises(ValueError if invalid else InterruptedError):
                    _write_light(src, out, (800, 200), feed, stop)
                self.assertFalse(out.exists())
                self.assertEqual(feed.stage.call_args.args[1], 0)

    def test_library_heartbeats_have_a_timer_and_no_stale_speed_or_frames(self):
        queue = Mock()
        clock = self.enterContext(patch("export_progress.time.monotonic", return_value=100))
        job = library_runner._Progress(queue, 1)
        report = _light_progress(library_mel._BaseProgress(job.feed))

        def sample(at, key, count=0):
            clock.return_value = at
            report(count, 100, key)
            return queue._try_progress.call_args.args[1]

        sample(100, "gpu_light")
        self.assertEqual(sample(104, "gpu_light", 20)["units_per_second"], 5)
        for at, key in [(105, "gpu_light_wait"), (108, "gpu_light_queue"), (109, "gpu_light_queue")]:
            row = sample(at, key)
            self.assertEqual((row["stage_key"], row["wait_seconds"]), (key, at - 105))
            for field in ("unit", "completed_units", "total_units", "units_per_second",
                          "remaining_seconds", "stage_remaining_seconds"):
                self.assertIsNone(row[field])
        self.assertEqual(work_text(job.tracker.work), "已等待 00:00:04")
        self.assertEqual(rate_text(123, job.tracker.work), "—")
        active = sample(110, "gpu_light")
        self.assertNotIn("wait_seconds", active)
        self.assertEqual((active["completed_units"], active["total_units"]), (0, 100))
        self.assertIsNone(active["units_per_second"])
        self.assertEqual(sample(112, "gpu_light", 12)["units_per_second"], 6)
        self.assertEqual(sample(113, "gpu_light_wait")["wait_seconds"], 0)

    def test_cli_file_and_plain_callbacks_do_not_fake_a_zero_frame_scan(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "status.json"
            status = ProgressFile(path)
            report = _light_progress(status.feed)
            report(0, 100, "gpu_light_queue")
            row = json.loads(path.read_bytes())
            self.assertEqual((row["stage_key"], row["wait_seconds"]), ("gpu_light_queue", 0))
            self.assertIsNone(row["completed_units"])
            status.finish("cancelled", "Cancelled")
            self.assertNotIn("wait_seconds", json.loads(path.read_bytes()))
        plain = Mock(spec=[])
        _light_progress(plain)(0, 100, "gpu_light_queue")
        plain.assert_called_once_with(37, "等待前一项显卡测光")


@unittest.skipUnless(os.name == "nt", "Windows measurement queue")
class RequiredTurnTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(gpu_wait, "MUTEX_NAME", "Local\\LumaFrame.Test." + uuid.uuid4().hex))

    def hold_turn(self):
        entered, release = threading.Event(), threading.Event()

        def owner():
            with gpu_wait.measurement_turn(1, required=True):
                entered.set()
                release.wait(6)

        worker = threading.Thread(target=owner)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(2))
        return release

    def test_required_scan_waits_beyond_optional_budget_without_capacity_backoff(self):
        release = self.hold_turn()
        rect = (0, 0, 3840, 2160)
        run = Mock(gpu_light_required=True, gpu_picture=("a.hevc", "digest"), cancel=threading.Event())
        self.enterContext(patch.object(gpu_static, "eligible", return_value=True))
        self.enterContext(patch.object(gpu_static, "_bundle", return_value=nullcontext(("gpu", "tools"))))
        self.enterContext(patch.object(gpu_static, "verified_picture", return_value=nullcontext()))
        self.enterContext(patch.object(gpu_static, "_known_answers", {("tools", rect, light_reference.SHA256)}))
        self.enterContext(patch.object(gpu_wait, "wait_for_capacity", side_effect=AssertionError("busy sleep")))
        events = []

        def progress(done, total, key):
            events.append(key)
            if events.count("gpu_light_queue") == 2:
                release.set()

        def helper(cmd, callback=None, **kwargs):
            self.assertEqual(cmd[0], "gpu")
            if cmd[1] == "--check-gpu-device":
                return "cuda-static-light-qualified-v1"
            self.assertTrue(release.is_set())
            if cmd[1] == "--check-gpu":
                return "cuda-static-light"
            callback("0 7.1 2.6")

        run.side_effect = helper
        self.assertEqual(light_native.scan("a.hevc", (3840, 2160), rect, "topleft", 1, run, progress),
                         [(7.1, 2.6)])
        self.assertEqual(events[:2], ["gpu_light_queue"] * 2)
        self.assertEqual(events[-1], "gpu_light")

    def test_cancellation_and_failed_callback_leave_owner_exclusive(self):
        release = self.hold_turn()
        cancel = threading.Event()
        with self.assertRaises(InterruptedError):
            with gpu_wait.measurement_turn(1, cancel, cancel.set, required=True):
                self.fail("Unexpected acquisition")
        with self.assertRaises(ValueError):
            with gpu_wait.measurement_turn(1, waiting=Mock(side_effect=ValueError), required=True):
                self.fail("Unexpected acquisition")
        with gpu_wait.measurement_turn(1, try_only=True) as acquired:
            self.assertFalse(acquired)
        release.set()
        with gpu_wait.measurement_turn(1, required=True) as acquired:
            self.assertTrue(acquired)

    def test_abandoned_mutex_passes_to_the_next_worker(self):
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        api.CreateMutexW.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = [wintypes.HANDLE]
        handles = []

        def exit_without_release():
            handles.append(api.CreateMutexW(None, True, gpu_wait.MUTEX_NAME))

        owner = threading.Thread(target=exit_without_release)
        owner.start()
        owner.join(2)
        self.assertFalse(owner.is_alive())
        self.assertTrue(handles[0])
        self.addCleanup(api.CloseHandle, handles[0])
        with gpu_wait.measurement_turn(1, required=True) as acquired:
            self.assertTrue(acquired)
