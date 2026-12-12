import hashlib
from io import BytesIO
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

import media_io as io


class MediaIOTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.bin"
        self.data = bytes(range(256)) * 133 + b"last"
        self.path.write_bytes(self.data)
        blocks = patch.object(io, "_BLOCK", 4096)
        blocks.start()
        self.addCleanup(blocks.stop)

    def test_full_digest_and_partial_tail(self):
        progress = []
        self.assertEqual(io.file_sha256(self.path, on_bytes=progress.append),
                         hashlib.sha256(self.data).hexdigest())
        self.assertEqual(progress, list(range(4096, len(self.data), 4096)) + [len(self.data)])

    def test_open_lease_and_nonzero_offset(self):
        out = BytesIO()
        with self.path.open("rb") as reader:
            reader.seek(51)
            self.assertEqual(io.stream_sha256(reader, output=out),
                             hashlib.sha256(self.data[51:]).hexdigest())
            self.assertEqual(reader.tell(), len(self.data))
        self.assertEqual(out.getvalue(), self.data[51:])

    def test_short_reads_reuse_only_consumed_buffers(self):
        class ShortReader:
            def fileno(self):
                return reader.fileno()

            def readinto(self, buf):
                return reader.readinto(buf[:117])
        with self.path.open("rb") as reader:
            self.assertEqual(io.stream_sha256(ShortReader()), hashlib.sha256(self.data).hexdigest())

    def test_small_and_empty(self):
        for data in (b"", b"small", self.data):
            output = BytesIO()
            self.assertEqual(io.stream_sha256(BytesIO(data), output=output), hashlib.sha256(data).hexdigest())
            self.assertEqual(output.getvalue(), data)

    def test_cancel_between_blocks(self):
        progress = []

        def cancel():
            if progress:
                raise InterruptedError()
        with self.assertRaises(InterruptedError):
            io.file_sha256(self.path, check=cancel, on_bytes=progress.append)
        self.assertEqual(progress, [4096])

    def test_write_errors_propagate(self):
        class Writer:
            def write(self, data):
                return len(data) - 1
        with self.path.open("rb") as reader:
            for stream in (reader, BytesIO(self.data)):
                with self.assertRaises(OSError):
                    io.stream_sha256(stream, output=Writer())

    def test_failed_read_does_not_report_completion(self):
        class BrokenReader:
            def fileno(self):
                return reader.fileno()

            def readinto(self, buf):
                if reader.tell():
                    raise OSError("disk")
                return reader.readinto(buf)
        with self.path.open("rb") as reader, self.assertRaisesRegex(OSError, "disk"):
            io.stream_sha256(BrokenReader())

    @unittest.skipUnless(os.name == "nt", "Windows volume scheduling")
    def test_wait_is_cancellable_and_reentrant(self):
        attempts = []
        result = []

        def check():
            attempts.append(1)
            if len(attempts) > 1:
                raise InterruptedError()

        def contender():
            try:
                with io.volume_turn(self.path, check):
                    result.append("acquired")
            except InterruptedError:
                result.append("cancelled")

        with patch.object(io, "_rotating_volume", return_value=uuid.uuid4().hex):
            with io.volume_turn(self.path), io.volume_turn(self.path):
                worker = threading.Thread(target=contender, daemon=True)
                worker.start()
                worker.join(5)
            self.assertEqual(result, ["cancelled"])
            attempts.clear()
            contender()
            self.assertEqual(result, ["cancelled", "acquired"])
