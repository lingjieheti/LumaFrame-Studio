import os
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import library_mel as mel


class MelCheckpointTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "source.mkv"
        self.source.write_bytes(b"input")
        self.dest = self.root / "final.mkv"
        self.work = self.root / "recovery"
        self.cancel = threading.Event()
        self.encoder_ready = Mock()

    def render(self):
        return mel.render(self.source, self.dest, "auto", lambda *args: None, self.cancel,
                          target="newdv", workspace=self.work, picture_ready=self.encoder_ready)

    @staticmethod
    def base(source, dest, progress, cancel, picture_stage):
        def encode(folder, out):
            out.write_bytes(b"picture")
            return {"frames": 24}
        picture_stage(encode)
        dest.write_bytes(b"base")
        return dict(verified=True, width=3840, height=2160, frame_count=24, rpu_sha256="metadata",
                    audio_count=1, subtitle_count=0)

    @staticmethod
    def stage(name, source, media, out, *args):
        out.write_bytes(name.encode())
        if name == "layers":
            return dict(same_picture_structure=True, metadata_roundtrip=True, frames=24,
                        verified_flat_frames=24, original_rpu_sha256="metadata", rpu_sha256="dual")
        return dict(verified=True, profile=7, enhancement="MEL", frames=24, layer_signatures={"rpu":"dual"})

    def interrupt_mux(self):
        def fail_final(name, *args):
            if name == "mux":
                raise InterruptedError
            return self.stage(name, *args)
        with patch.object(mel.base.ai, "nvenc_exe", return_value=Path(__file__)), \
                patch.object(mel.base, "build", side_effect=self.base), patch.object(mel, "_run_stage", side_effect=fail_final):
            with self.assertRaises(InterruptedError):
                self.render()
        self.assertFalse(self.dest.exists())
        self.encoder_ready.assert_called_once()
        self.encoder_ready.reset_mock()

    def test_recovery_reuses_only_verified_layers(self):
        self.interrupt_mux()
        with patch.object(mel.base, "build", side_effect=AssertionError), patch.object(mel, "_run_stage", side_effect=self.stage) as run:
            self.assertTrue(self.render()["verified"])
        self.assertEqual([call.args[0] for call in run.call_args_list], ["mux"])
        self.encoder_ready.assert_called_once()
        self.assertEqual(self.dest.read_bytes(), b"mux")
        with self.assertRaises(FileExistsError):
            self.render()

    def test_digest_rejects_same_length_and_timestamp_tampering(self):
        self.interrupt_mux()
        data = self.work / "dual.hevc"
        original = data.stat()
        data.write_bytes(b"XXXXXX")
        os.utime(data, ns=(original.st_atime_ns, original.st_mtime_ns))
        with patch.object(mel, "_run_stage", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                self.render()
        self.assertFalse(self.dest.exists())

    def test_changed_input_rejects_existing_checkpoint(self):
        self.interrupt_mux()
        self.source.write_bytes(b"replacement input")
        with self.assertRaises(ValueError):
            self.render()
        self.encoder_ready.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Requires Windows deny-write/delete handles")
    def test_picture_checkpoint_new_and_restart_keep_only_a_transient_lease(self):
        self.work.mkdir()
        def create(folder, path):
            path.write_bytes(b"checkpoint-picture")
            return {"frames": 24}
        def load(locks, builder):
            return mel._checkpoint(self.work, "picture", ".hevc", builder, self.cancel,
                                   lambda *_: None, (0, 1), picture_locks=locks)
        with ExitStack() as fresh:
            artifact, proof = load(fresh, create)
            with self.assertRaises(PermissionError):
                artifact.open("wb")
            issued = proof["_gpu_picture_lease"]
            issued.check(artifact, proof["_gpu_picture_sha256"])
        self.assertTrue(issued.stream.closed)
        receipt = json.loads((self.work / "picture.json").read_bytes())
        self.assertEqual(receipt["proof"], {"frames": 24})
        with ExitStack() as resume:
            _, again = load(resume, Mock(side_effect=AssertionError))
            self.assertIsNot(issued, again["_gpu_picture_lease"])
            self.assertEqual(again["_gpu_picture_sha256"], receipt["sha256"])
        before = artifact.stat()
        artifact.write_bytes(b"!" * before.st_size)
        os.utime(artifact, ns=(before.st_atime_ns, before.st_mtime_ns))
        with ExitStack() as resume, self.assertRaises(ValueError):
            load(resume, Mock(side_effect=AssertionError))
        artifact.write_bytes(b"unlocked after verification failure")
        self.assertFalse(self.dest.exists())


if __name__ == "__main__":
    unittest.main()
