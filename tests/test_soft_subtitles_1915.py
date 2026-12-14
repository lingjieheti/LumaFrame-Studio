"""Public export hook, selection, no-overwrite and receipt recovery."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import library_runner as runner
import soft_subtitles as soft


def sub(index, language, title="", **flags):
    return dict(index=index, codec_name="subrip", codec_type="subtitle",
                tags=dict(language=language, title=title), disposition=flags)


class SoftExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.video = self.root/"Show S01E01.mkv"
        self.video.write_bytes(b"\x1aE\xdf\xa3test")
        self.target = self.root/"Show S01E01.Soft-柔光.zh.default.ass"
        self.tracks = [sub(1, "chi")]
        self.probe = self.enterContext(patch.object(soft, "_probe", side_effect=self.read))
        self.read_stream = self.enterContext(patch.object(soft.soft_streams, "packets",
                 return_value=([(320, 1300, "你好".encode())], "")))

    def read(self, path, cancel, codec=None):
        if codec == "ass":
            return [dict(codec_name="ass", nb_read_packets="1")]
        return [dict(codec_type="video"), *self.tracks]

    def test_choose_full_simplified_and_repeat(self):
        self.tracks = [sub(1, "eng", default=1), sub(2, "zho", "繁體", default=1),
                       sub(3, "chi", "简中", forced=1), sub(4, "zh", "简体解说"),
                       sub(5, "chi", "Signs & Songs"), sub(6, "und", "简英双语")]
        before = self.video.read_bytes()
        result = soft.optimize(self.video)
        self.assertEqual(result["status"], "created", result)
        self.assertEqual(self.read_stream.call_args.args[1]["index"], 6)
        self.assertEqual(Path(result["path"]), self.target)
        self.assertTrue(result["preferred"])
        self.assertIn("&H00A6AAAC", self.target.read_text(encoding="utf-8-sig"))
        stamp = self.target.stat().st_mtime_ns
        self.assertEqual(soft.optimize(self.video)["status"], "existing")
        self.assertEqual(self.target.stat().st_mtime_ns, stamp)
        self.assertEqual(self.video.read_bytes(), before)
        self.read_stream.assert_called_once()

    def test_english_and_no_eligible_stream(self):
        self.tracks = [sub(1, "chi", forced=1), sub(2, "eng", "Director Commentary")]
        self.assertEqual(soft.optimize(self.video)["status"], "skipped")
        self.tracks.append(sub(3, "eng"))
        result = soft.optimize(self.video)
        self.assertTrue(result["path"].endswith(".Soft-柔光.en.default.ass"))
        self.assertEqual(result["language"], "en")

    def test_sidecar_from_renamed_source_utf16_and_other_episodes_ignored(self):
        original = self.root/"original.mp4"
        original.write_bytes(b"old")
        folder = self.root/"Subs"
        folder.mkdir()
        for tail in ("02.zh", ".S01E02.zh", ".bak", ".forced.zh"):
            (folder/(self.video.stem+tail+".srt")).write_bytes(b"wrong!")
        ext = folder/"original.zh-Hans.srt"
        text = "1\r\n00:00:00,300 --> 00:00:01,230\r\n<i>原文</i>\r\n"
        ext.write_bytes(text.encode("utf-16"))
        result = soft.optimize(self.video, original)
        self.assertEqual(result["status"], "created", result)
        out = self.target.read_text(encoding="utf-8-sig")
        self.assertIn("0:00:00.30,0:00:01.23", out)
        self.assertIn(r"{\i1}原文{\i0}", out)
        self.assertEqual(ext.read_text(encoding="utf-16"), text.replace("\r\n", "\n"))
        self.read_stream.assert_not_called()

    def test_existing_invalid_sidecar_never_replaced(self):
        self.target.write_bytes(b"user file")
        self.assertEqual(soft.optimize(self.video)["status"], "warning")
        self.assertEqual(self.target.read_bytes(), b"user file")
        self.read_stream.assert_not_called()

    def test_cancel_and_readback_mismatch_are_nonfatal(self):
        cancel = threading.Event()
        cancel.set()
        self.assertEqual(soft.optimize(self.video, cancel=cancel)["status"], "warning")
        self.probe.side_effect = [[dict(codec_type="video"), *self.tracks],
                                  [dict(codec_name="ass", nb_read_packets="2")]]
        result = dict(verified=True, path=str(self.video), metadata={"warnings": []})
        soft.after_export(result, None)
        self.assertTrue(result["verified"])
        self.assertEqual(result["soft_subtitles"]["status"], "warning")
        self.assertIn("柔光字幕", result["metadata"]["warnings"][0])
        self.assertEqual(list(self.root.iterdir()), [self.video])

    def test_target_race_and_replaced_video(self):
        for changed in (self.target, self.video):
            def replace(*args):
                changed.write_bytes(b"other file")
            with patch.object(soft, "_validate", side_effect=replace):
                self.assertEqual(soft.optimize(self.video)["status"], "warning")
            self.assertEqual(changed.read_bytes(), b"other file")
            self.assertFalse(list(self.root.glob(".lf-sub-*")))
            if changed == self.target:
                changed.unlink()
        self.assertFalse(self.target.exists())

    def test_queue_published_name_only_and_no_rerender(self):
        source = self.root/"source.mp4"
        source.write_bytes(b"source")
        self.video.unlink()
        item = dict(source=str(source), destination=str(self.video), kind="movie",
                    relative=source.name, title="movie")
        queue = runner.LibraryQueue(self.root/"queue"/"jobs.sqlite3")
        queue.enqueue([item])
        def render(src, staged, *args, **kwargs):
            staged.write_bytes(b"\x1aE\xdf\xa3test")
            return dict(verified=True, output_dv_profile=7, enhancement_layer="MEL")
        def plan(*args):
            return dict(mode="reference", target="newdv", speed="quality", sdr_mapping="expand")
        with patch.object(runner, "_check_space"), patch.object(runner, "_metadata", return_value={"warnings": []}):
            runner.run_queue(queue, render=render, planner=plan, wait_for_space=False)
            self.assertEqual(queue.enqueue([item]), 0)
        self.assertTrue(queue.is_completed(source, self.video))
        with queue._db() as db:
            proof = json.loads(db.execute("SELECT result FROM jobs").fetchone()[0])
        self.assertEqual(proof["soft_subtitles"]["path"], str(self.target))
        self.assertEqual(list(self.root.rglob("*.ass")), [self.target])
        self.assertEqual(self.read_stream.call_args.args[0], self.video)
        self.read_stream.assert_called_once()
