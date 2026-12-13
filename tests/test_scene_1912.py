"""Scene decode admission, chroma layout and fail-closed frame accounting."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import hdr
import scene_decode as sd


class SceneDecodeTests(unittest.TestCase):
    def test_only_the_qualified_signal_and_geometry(self):
        with TemporaryDirectory() as tmp, patch.object(sd, "_headroom", return_value=True):
            ff = Path(tmp) / "ffmpeg.exe"
            ff.with_name("ffprobe.exe").touch()
            run = Mock()
            def approved(**kwargs):
                run.return_value = json.dumps({"streams": [dict(sd._SIGNAL, **kwargs)]})
                return sd.eligible(ff, "picture.hevc", 480, sd.FULL, run)

            self.assertTrue(approved())
            for key, value in (("height", 2158), ("pix_fmt", "yuv420p"), ("color_transfer", "bt709"),
                               ("chroma_location", "left"), ("field_order", "tt"), ("color_range", "pc")):
                self.assertFalse(approved(**{key: value}))
            run.reset_mock()
            for frames, area in [(None, sd.FULL), (479, sd.FULL), (480, (479, 481, 0, 0))]:
                self.assertFalse(sd.eligible(ff, "picture.hevc", frames, area, run))
            run.assert_not_called()
            run.side_effect = InterruptedError
            with self.assertRaises(InterruptedError):
                sd.eligible(ff, "picture.hevc", 480, sd.PILLARBOX, run)

    @unittest.skipUnless(os.name == "nt", "Windows GPU admission")
    def test_reserve_for_the_desktop(self):
        with patch("scene_decode.subprocess.check_output") as query:
            info = "NVIDIA GeForce RTX 5080, 621.47, 4096, 10, 20, 30, 40"
            query.return_value = info
            self.assertTrue(sd._headroom())
            for row in (info + "\n" + info, info.replace("4096", "4095"), info.replace("30,", "65,"),
                        info.replace("621.47", "999"), info.replace("20,", "[N/A],"), ""):
                query.return_value = row
                self.assertFalse(sd._headroom())

    def test_cropped_scan_preserves_phase_and_original_extent(self):
        n, graph, residual = sd.filters(sd.PILLARBOX)
        self.assertEqual((n, residual), (3, (32, 32, 0, 0)))
        self.assertIn("format=yuv420p10le,setparams=chroma_location=topleft", graph)
        self.assertIn("crop=w=2944:h=2160:x=448:y=0:exact=1", graph)
        self.assertEqual(448 + residual[0], 480)
        self.assertEqual(2944 - sum(residual), 2880)
        self.assertNotIn("crop", sd.filters(sd.FULL)[1])
        with self.assertRaises(ValueError):
            sd.filters((0, 0, 1, 1))

    def test_only_retry_a_decoder_startup_failure(self):
        for fault, retries in [("startup", 1), ("storage", 0), ("partial", 0), ("cancel", 0), ("short", 0)]:
            with (self.subTest(fault=fault), TemporaryDirectory() as tmp,
                  patch.object(sd, "eligible", return_value=True),
                  patch.object(hdr.shutil, "which", return_value="ffmpeg")):
                calls = []
                def run(args, callback, *, collect):
                    graph = args[args.index("-filter_complex") + 1]
                    calls.append(graph)
                    self.assertIn("libplacebo", graph)
                    if "-hwaccel" in args:
                        self.assertIn("format=p010le,setparams=chroma_location=topleft", graph)
                        if fault == "storage":
                            raise OSError("I/O failure")
                        if fault == "cancel":
                            raise InterruptedError
                        if fault == "short":
                            return
                        if fault == "partial":
                            callback("frame:0")
                        raise RuntimeError("Device setup failed for decoder")
                    folder, = Path(tmp).glob("scene_cuts_*")
                    (folder / "cuts.txt").write_text("frame:0\nlavfi.scd.mafd=0\n", encoding="utf8")
                    callback("frame:0")
                    for field in ("YMIN", "VMAX", "UAVG"):
                        callback("lavfi.signalstats." + field + "=5000")

                def measure():
                    return hdr.measure_output("picture.hevc", tmp, run, expected_frames=1)

                if retries:
                    self.assertEqual(measure()[0]["length"], 1)
                    self.assertNotIn("hwdownload,format=p010le", calls[-1])
                else:
                    with self.assertRaises(dict(storage=OSError, cancel=InterruptedError,
                                                short=ValueError, partial=RuntimeError)[fault]):
                        measure()
                self.assertEqual(len(calls), 1 + retries)
