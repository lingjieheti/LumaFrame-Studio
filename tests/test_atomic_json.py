import errno
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from atomic_json import _RETRY_DELAYS, write_json


class AtomicJsonTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.path = Path(root) / "status.json"
        self.old = {"state": "running"}
        self.new = {"state": "completed", "stage": "验收通过"}
        write_json(self.path, self.old)

    @unittest.skipUnless(os.name == "nt", "Windows files opened without delete sharing")
    def test_replace_after_real_reader_releases_snapshot(self):
        reader = self.enterContext(self.path.open("rb"))

        def release(_delay):
            self.assertEqual(json.load(reader), self.old)
            reader.close()

        with patch("atomic_json.time.sleep", side_effect=release) as sleep:
            write_json(self.path, self.new, durable=True)
        sleep.assert_called_once()
        self.assertEqual(json.loads(self.path.read_bytes()), self.new)

    @unittest.skipUnless(os.name == "nt", "Windows files opened without delete sharing")
    def test_busy_file_keeps_previous_snapshot_and_removes_temporary(self):
        with self.path.open("rb"):
            with patch("atomic_json.time.sleep") as sleep, self.assertRaises(PermissionError):
                write_json(self.path, self.new)
            self.assertEqual(sleep.call_count, len(_RETRY_DELAYS))
        self.assertEqual(json.loads(self.path.read_bytes()), self.old)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @unittest.skipUnless(os.name == "nt", "Windows files opened without delete sharing")
    def test_multisecond_readers_release_before_end_of_durable_retry_window(self):
        reader = self.enterContext(self.path.open("rb"))
        elapsed = 0.0

        def release_after_two_seconds(delay):
            nonlocal elapsed
            elapsed += delay
            if elapsed >= 2:
                self.assertEqual(json.load(reader), self.old)
                reader.close()

        with patch("atomic_json.time.sleep", side_effect=release_after_two_seconds):
            write_json(self.path, self.new, durable=True)
        self.assertGreaterEqual(elapsed, 2)
        self.assertEqual(json.loads(self.path.read_bytes()), self.new)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_disk_error_is_immediate_and_preserves_previous_snapshot(self):
        with (
            patch("atomic_json.os.replace", side_effect=OSError(errno.ENOSPC, "Disk full")),
            patch("atomic_json.time.sleep") as sleep,
            self.assertRaises(OSError) as failure,
        ):
            write_json(self.path, self.new)
        self.assertEqual(failure.exception.errno, errno.ENOSPC)
        sleep.assert_not_called()
        self.assertEqual(json.loads(self.path.read_bytes()), self.old)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
