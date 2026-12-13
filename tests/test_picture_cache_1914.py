import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import library_mel as mel
import picture_cache as pc


class PictureCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.src = self.root / "source.mkv"
        self.src.write_bytes(b"input")
        self.work = self.root / "job"
        self.work.mkdir()
        self.binding = dict(source=str(self.src), identity=mel._identity(self.src))
        self.owner = self.work / "source.json"
        self.owner.write_text(json.dumps(self.binding), encoding="utf8")
        self.picture = self.work / "picture.hevc"
        self.receipt = self.work / "picture.json"
        self.cancel = threading.Event()
        self.encode = Mock(side_effect=self.build)

    @staticmethod
    def build(folder, out):
        out.write_bytes(b"encoded")
        return {"frames": 24}

    def load(self, folder, builder):
        return mel._checkpoint(folder, "picture", ".hevc", builder, self.cancel, lambda *_: None, (0, 1))

    def run_cache(self, version="a"):
        cache = pc.Picture(self.owner, self.binding, version * 64)
        cache.checkpoint(self.encode, self.load, lambda: mel.engine._check_cancel(self.cancel))
        return cache

    def test_recipe_ignores_install_path_but_tracks_pixel_settings(self):
        with patch.object(mel.base.ai, "nvenc_exe", return_value=Path(__file__)):
            first = pc.recipe(mel.base, None)
        with patch.object(mel.base.ai, "nvenc_exe", return_value=Path(mel.__file__)):
            self.assertEqual(pc.recipe(mel.base, None), first)
            self.assertNotEqual(pc.recipe(mel.base, {"picture_scaler": "rtx"}), first)
            with patch.object(mel.base, "FIXED_GOP", ["--gop-len", "48"]):
                self.assertNotEqual(pc.recipe(mel.base, None), first)

    def test_legacy_receipt_is_reused_with_full_digest(self):
        self.load(self.work, self.encode)
        ident = mel._identity(self.picture)
        self.run_cache("b")
        self.assertEqual(mel._identity(self.picture), ident)
        self.encode.assert_called_once()
        info = self.picture.stat()
        self.picture.write_bytes(b"changed")
        os.utime(self.picture, ns=(info.st_atime_ns, info.st_mtime_ns))
        with self.assertRaises(ValueError):
            self.run_cache("b")
        self.assertTrue(self.receipt.exists())

    def test_interruption_preserves_both_and_resumes_without_reencoding(self):
        self.run_cache()
        self.run_cache()
        self.encode.assert_called_once()
        old = self.receipt.read_bytes()
        self.encode.side_effect = InterruptedError()
        with self.assertRaises(InterruptedError):
            self.run_cache("b")
        self.assertEqual(old, self.receipt.read_bytes())
        self.encode.side_effect = self.build
        new = self.run_cache("b")
        sibling = new.replacement.folder / "other.mkv"
        sibling.write_bytes(b"unrelated")
        self.assertTrue(self.picture.exists())
        self.assertTrue((sibling.parent / self.picture.name).exists())
        self.encode.reset_mock()
        self.assertTrue(self.run_cache("b").release())
        self.encode.assert_not_called()
        self.assertFalse(list(self.work.rglob("picture.*")))
        self.assertEqual(sibling.read_bytes(), b"unrelated")
        self.assertEqual(self.src.read_bytes(), b"input")

    def test_locked_picture_keeps_receipt_then_resumes_after_restart(self):
        self.run_cache()
        cache = self.run_cache("b")
        pending = cache.pending()
        with self.picture.open("rb") as stream:
            if os.name != "nt":
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_SH)
            self.assertFalse(cache.release())
            self.assertTrue(self.receipt.exists())
            self.assertTrue(self.picture.exists())
        resumed = pc.Picture.resume(self.owner, self.binding, pending)
        self.assertTrue(resumed.release())
        self.assertFalse(self.picture.exists())

    def test_changed_receipt_or_ownership_defers_cleanup(self):
        cache = self.run_cache()
        receipt = self.receipt.read_bytes()
        self.receipt.write_bytes(receipt + b" ")
        self.assertFalse(cache.release())
        self.assertIsNone(pc.Picture.resume(self.owner, self.binding, cache.pending()))
        self.receipt.write_bytes(receipt)
        self.owner.write_bytes(b"{}")
        self.assertFalse(cache.release())
        self.assertTrue(self.picture.is_file())

    def test_changed_source_or_hardlink_is_protected(self):
        cache = self.run_cache()
        link = self.root / "elsewhere"
        os.link(self.picture, link)
        self.assertFalse(cache.release())
        with self.assertRaises(ValueError):
            self.run_cache("b")
        link.unlink()
        self.src.write_bytes(b"new input")
        self.assertFalse(cache.release())
        with self.assertRaises(ValueError):
            self.run_cache()
        self.assertTrue(self.picture.exists())

    def test_untrusted_or_missing_receipt_is_preserved(self):
        self.run_cache()
        record = json.loads(self.receipt.read_bytes())
        record["proof"]["picture_recipe"]["settings"] = "f" * 64
        self.receipt.write_text(json.dumps(record), encoding="utf8")
        with self.assertRaises(ValueError):
            self.run_cache()
        self.receipt.unlink()
        with self.assertRaises(ValueError):
            self.run_cache()
        self.assertEqual(self.picture.read_bytes(), b"encoded")
        self.encode.assert_called_once()

    def test_replacement_wrong_frame_count_leaves_original(self):
        self.run_cache()
        def short(folder, out):
            out.write_bytes(b"short")
            return {"frames": 23}
        self.encode.side_effect = short
        with self.assertRaises(ValueError):
            self.run_cache("b")
        self.assertEqual(self.picture.read_bytes(), b"encoded")
        self.assertTrue(self.receipt.exists())

    def test_export_only_retires_pair_after_verified_base_and_durable_receipt(self):
        self.owner.unlink()
        def build(src, out, progress, cancel, stage):
            stage(self.encode)
            out.write_bytes(b"master")
            return dict(verified=True, width=3840, height=2160, frame_count=24)
        def render():
            mel.render(self.src, self.root / "final.mkv", "auto", lambda *_: None, self.cancel,
                       target="newdv", workspace=self.work)
        save = mel.write_json
        def save_except_base(path, *args, **kwargs):
            if path.name == "base.json":
                raise PermissionError
            return save(path, *args, **kwargs)
        with patch.object(mel.base.ai, "nvenc_exe", return_value=Path(__file__)), patch.object(
                mel.base, "build", side_effect=build), patch.object(mel, "_run_stage", side_effect=InterruptedError):
            with patch.object(mel, "write_json", side_effect=save_except_base):
                with self.assertRaises(PermissionError):
                    render()
                with patch.object(mel.base, "P7_RGB", "new pixel pipeline"), self.assertRaises(PermissionError):
                    render()
            self.assertEqual(len(list(self.work.rglob("picture.hevc"))), 2)
            with patch.object(mel.base, "P7_RGB", "new pixel pipeline"), self.assertRaises(InterruptedError):
                render()
            self.assertEqual(self.encode.call_count, 2)
            self.assertFalse(list(self.work.rglob("picture.*")))
            self.assertTrue((self.work / "base.json").is_file())
