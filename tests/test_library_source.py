"""Schema and dispatcher coverage using small anonymous files."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import library_runner as runner
from library_source import bind_source, file_identity


class SourceBindingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.disc = self.root / "source.iso"
        self.media = self.root / "episode.mkv"
        self.disc.write_bytes(b"source disc")
        self.media.write_bytes(b"direct file")
        self.plan = {"kind": "disc_plan", "disc_source": str(self.disc),
                     "disc_identity": file_identity(self.disc)}

    def test_pre_extraction_binds_original_disc(self):
        bound = bind_source(self.plan, self.disc)
        self.assertEqual(bound, (self.disc, file_identity(self.disc)))
        self.assertNotIn("source", self.plan)
        self.assertNotIn("identity", self.plan)

    def test_disc_never_falls_back_to_extracted_file(self):
        extracted = dict(source=str(self.media), identity=file_identity(self.media))
        for plan in (dict(kind="disc_plan", **extracted), dict(self.plan, **extracted),
                     {k: v for k, v in self.plan.items() if k != "disc_identity"}):
            with self.subTest(keys=list(plan)), self.assertRaises(ValueError):
                bind_source(plan, self.disc)
        with self.assertRaises(ValueError):
            bind_source(self.plan, self.media)
        with self.assertRaises(ValueError):
            bind_source(self.plan, self.disc, capture_file=True)

    def test_missing_changed_and_malformed_sources(self):
        for invalid in (None, [], "1234", [1, 2, True, 4], [1, 2, -1, 4]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                bind_source(dict(self.plan, disc_identity=invalid), self.disc)
        self.disc.write_bytes(b"changed source disc")
        with self.assertRaises(ValueError):
            bind_source(self.plan, self.disc)
        self.disc.unlink()
        with self.assertRaises(ValueError):
            bind_source(self.plan, self.disc)

    def test_replacement_with_same_size_and_timestamp_has_a_new_file_identity(self):
        stamp = self.disc.stat()
        replacement = self.root / "replacement.iso"
        replacement.write_bytes(b"x" * stamp.st_size)
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        replacement.replace(self.disc)
        self.assertEqual(file_identity(self.disc)[2:], self.plan["disc_identity"][2:])
        with self.assertRaises(ValueError):
            bind_source(self.plan, self.disc)

    def test_direct_file_capture_and_receipt(self):
        row = {"source": str(self.media)}
        with self.assertRaises(ValueError):
            bind_source(row, self.media)
        path, identity = bind_source(row, self.media, capture_file=True)
        self.assertEqual((path, identity), bind_source(dict(row, identity=identity), self.media))
        with self.assertRaises(ValueError):
            bind_source(dict(row, identity=None), self.media, capture_file=True)
        with self.assertRaises(ValueError):
            bind_source({"source": self.root}, self.root, capture_file=True)

    def test_native_worker_binds_item_to_registered_path_before_planning(self):
        queue = runner.LibraryQueue(self.root / "queue.sqlite3")
        item = dict(source=str(self.media), destination=str(self.root / "result.mkv"), kind="movie")
        queue.enqueue([item])
        with queue._db() as db:
            db.execute("UPDATE jobs SET item=?", (json.dumps(dict(item, source=str(self.disc))),))
        planner = Mock(side_effect=AssertionError("unexpected planning"))
        runner.run_queue(queue, planner=planner, render=Mock(), wait_for_space=False)
        planner.assert_not_called()
        self.assertEqual(queue.snapshot()["jobs"][0]["state"], "review")

    def test_native_file_job_uses_same_binding(self):
        queue = runner.LibraryQueue(self.root / "queue.sqlite3")
        item = dict(source=str(self.media), destination=str(self.root / "result.mkv"), kind="movie")
        queue.enqueue([item])
        with patch.object(runner, "bind_source", wraps=bind_source) as bind:
            runner.run_queue(queue, planner=lambda *_: {"keep": True, "reason": "test"},
                             render=Mock(), wait_for_space=False)
        self.assertEqual(bind.call_count, 1)
        self.assertEqual(queue.snapshot()["jobs"][0]["state"], "kept")


if __name__ == "__main__":
    unittest.main()
