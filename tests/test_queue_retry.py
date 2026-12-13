"""Queue lock recovery uses the normal dispatcher and the original acceptance gates."""
import errno
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import library_runner as runner


def locked(code=32):
    error = PermissionError(errno.EACCES, "sharing violation")
    error.winerror = code
    return error


def plan(*args):
    return dict(mode="reference", target="newdv", speed="quality", sdr_mapping="expand")


def success(output):
    output.write_bytes(b"verified")
    return dict(verified=True, output_dv_profile=7, enhancement_layer="MEL")


class QueueRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.queue = runner.LibraryQueue(self.root / "jobs.db")
        for name, value in [("_LOCK_RETRY_DELAYS", (.05, .05)), ("_check_space", lambda *_: None),
                            ("_metadata", lambda *a, **kw: {})]:
            mock = patch.object(runner, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def enqueue(self, *names):
        for name in names:
            source = self.root / (name + ".mp4")
            source.write_bytes(b"original")
            self.queue.enqueue([dict(title=name, source=str(source), destination=str(source.with_suffix(".mkv")))])

    def execute(self, render, planner=plan):
        runner.run_queue(self.queue, planner=planner, render=render, wait_for_space=False)
        return {job["title"]: job for job in self.queue.snapshot()["jobs"]}

    @unittest.skipUnless(os.name == "nt", "Windows sharing mode")
    def test_real_windows_lock_on_private_stage(self):
        self.enqueue("A")
        def render(src, output, *args, **kw):
            work = kw["workspace"]
            scratch = work / "scratch"
            if not work.exists():
                work.mkdir()
                scratch.write_bytes(b"stage")
                with runner._locked_file(scratch):
                    scratch.rename(work / "checkpoint")
            scratch.rename(work / "checkpoint")
            return success(output)
        job = self.execute(render)["A"]
        self.assertEqual((job["state"], job["attempts"]), ("completed", 2), job)

    def test_other_job_can_run_during_backoff_then_reuse_checkpoint(self):
        self.enqueue("A", "B")
        calls = []

        def render(src, output, *args, **kw):
            calls.append(src.stem)
            if src.stem == "A":
                work = kw["workspace"]
                if len(calls) == 1:
                    work.mkdir()
                    (work / "checkpoint").write_bytes(b"stage")
                    kw["picture_ready"]()
                    raise locked(33)
                self.assertEqual((work / "checkpoint").read_bytes(), b"stage")
            return success(output)

        with patch.object(runner, "_LOCK_RETRY_DELAYS", (.3,)), patch.object(runner, "_auto_cleanup") as cleanup:
            rows = self.execute(render)
        self.assertEqual(calls, ["A", "B", "A"])
        self.assertEqual(cleanup.call_count, 2)
        self.assertTrue(all(r["state"] == "completed" for r in rows.values()), rows)
        self.assertEqual(rows["A"]["attempts"], 2)

    def test_bounded_even_after_pause_and_worker_restart(self):
        self.enqueue("A")
        def render(*args, **kw):
            self.queue.pause()
            raise locked()
        for attempts in (1, 2, 3):
            self.queue = runner.LibraryQueue(self.queue.path)
            self.queue.resume()
            job = self.execute(render)["A"]
            self.assertTrue(self.queue.snapshot()["manual_pause"])
            self.assertEqual(job["attempts"], attempts)
            self.assertEqual(job["state"], "pending" if attempts < 3 else "failed")
            self.assertIn("sharing violation", job["error"])
            if attempts < 3:
                self.assertIn("自动重试", job["progress"]["stage"])
        self.queue.resume()
        self.assertEqual(self.execute(render)["A"]["attempts"], 3)

    def test_probe_binds_source_before_deferred_retry(self):
        self.enqueue("A")
        def probe(*args):
            self.queue.pause()
            raise locked()
        self.assertEqual(self.execute(None, probe)["A"]["state"], "pending")
        (self.root / "A.mp4").write_bytes(b"different source")
        self.queue.resume()
        job = self.execute(None)["A"]
        self.assertEqual(job["state"], "review")
        self.assertIn("片源已变更", job["error"])

    def test_fail_closed_without_replaying_unsafe_work(self):
        self.enqueue("acl", "invalid", "masked", "cancelled", "staged", "destination", "changed", "unknown")
        def render(src, output, mode, progress, cancel, **kw):
            if src.stem == "acl":
                raise locked(5)
            if src.stem == "invalid":
                raise ValueError("signature mismatch")
            if src.stem == "masked":
                raise locked() from ValueError("verification failed")
            if src.stem == "unknown":
                raise RuntimeError("[WinError 32] sharing violation")
            if src.stem == "cancelled":
                cancel.set()
            if src.stem == "staged":
                output.write_bytes(b"unregistered")
            if src.stem == "destination":
                src.with_suffix(".mkv").write_bytes(b"user file")
            if src.stem == "changed":
                src.write_bytes(b"new version")
            raise locked()
        rows = self.execute(render)
        for name, job in rows.items():
            self.assertEqual(job["attempts"], 1, name)
            self.assertEqual(job["state"], "review" if name in ("invalid", "staged", "destination", "changed")
                             else "failed", name)
        self.assertEqual((self.root / "destination.mkv").read_bytes(), b"user file")

    def test_no_automatic_replay_after_publication(self):
        self.enqueue("A")
        def publish(staged, destination):
            staged.rename(destination)
            raise locked()
        with patch.object(runner, "_publish", side_effect=publish), patch.object(runner, "_auto_cleanup") as cleanup:
            job = self.execute(lambda src, out, *a, **kw: success(out))["A"]
        cleanup.assert_not_called()
        self.assertEqual((job["state"], job["attempts"]), ("failed", 1))
        self.assertEqual((self.root / "A.mkv").read_bytes(), b"verified")
        self.assertEqual((self.root / "A.mp4").read_bytes(), b"original")

    def test_disk_full_waits_for_space(self):
        self.enqueue("A")
        def render(*a, **kw):
            raise OSError(errno.ENOSPC, "disk full")
        job = self.execute(render)["A"]
        self.assertEqual((job["state"], job["attempts"]), ("pending", 1))
        self.assertTrue(self.queue.snapshot()["space"])
        self.assertNotIn("retry_at", job["progress"])
