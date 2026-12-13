"""The queue status can be read losslessly through Windows code-page pipes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class LibraryStatusTests(unittest.TestCase):
    def test_unicode_paths_roundtrip_with_legacy_and_utf8_pipes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            library = root / "library"
            source = library / "影片🎬 (2026)" / "影片🎬 (2026).mkv"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"catalog fixture")
            command = [sys.executable, "-B", str(ROOT / "main.py"), "--library",
                       "--state", str(root / "queue.sqlite3")]
            env = dict(os.environ, LOCALAPPDATA=folder, PYTHONIOENCODING="cp936:strict")
            added = subprocess.run([*command, "add", str(library), "--output", str(root / "out"),
                                    "--kind", "movies"], env=env, capture_output=True, check=True, timeout=30)
            self.assertEqual(json.loads(added.stdout), {"enqueued": 1})
            for encoding in ("cp936", "utf-8"):
                with self.subTest(encoding=encoding):
                    status = subprocess.run([*command, "status"], capture_output=True, timeout=30, check=True,
                                            env=dict(env, PYTHONIOENCODING=f"{encoding}:strict"))
                    for decoder in ("cp936", "utf-8"):
                        job, = json.loads(status.stdout.decode(decoder))["jobs"]
                        self.assertEqual(Path(job["source"]), source.resolve())
