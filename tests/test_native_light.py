"""Native measurement parity, fallback and progress tests."""
from array import array
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import engine
import light_native
import lightlevels


class NativeLight(unittest.TestCase):
    def scan(self, lines, *, total=2, chroma="left", width=3840, failure=None, progress=None):
        def run(cmd, accept, *, collect):
            self.assertEqual(cmd[-1], chroma)
            self.assertFalse(collect)
            for line in lines:
                accept(line)
            if failure:
                raise failure

        with patch.object(Path, "is_file", return_value=True):
            return light_native.scan("test.hevc", (3840, 2160), (0, 0, width, 2160),
                                     chroma, total, run, progress)

    def test_one_record_per_display_frame(self):
        events = []
        lines = ["0 10000 3", "1 5.0 2.1"]
        self.assertEqual(self.scan(lines, progress=lambda *p: events.append(p)), [(10000, 3), (5, 2.1)])
        self.assertEqual(events, [(0, 2, "light"), (2, 2, "light")])
        self.assertEqual(self.scan(lines, chroma="topleft")[0][0], 10000)
        for bad in [lines[:1], lines[::-1], lines + ["2 1 1"], ["0 nan 1", lines[1]],
                    ["0 5 6", lines[1]], ["0 10001 1", lines[1]], ["bad record"]]:
            with self.subTest(bad=bad):
                self.assertIsNone(self.scan(bad))

    def test_fallback_and_cancel(self):
        lines = ["0 20 1", "1 30 2"]
        self.assertIsNone(self.scan(lines, width=3838))
        self.assertIsNone(self.scan(lines, chroma="center"))
        self.assertIsNone(self.scan(lines, failure=RuntimeError("no AVX2")))
        self.assertIsNone(self.scan(lines, failure=FileNotFoundError()))
        with self.assertRaises(InterruptedError):
            self.scan(lines, failure=InterruptedError())

    def test_guard_includes_near_ties_and_both_extrema(self):
        rows = [(100, 2), (99.8, 3), (50, 40), (65, 39.9), (3, 2)]
        self.assertEqual(light_native.candidates(rows, 100, 40), [0, 1, 2, 3])
        rows = [(10000, 2), (10000, 1), (400, 23), (2, 1)]
        self.assertEqual(light_native.candidates(rows, 10000, 23), [0, 2])
        self.assertFalse(light_native.agrees((9999.9999, 23), 10000, 23))
        self.assertFalse(light_native.agrees((400, 20.1), 400, 20))
        self.assertIsNone(light_native.candidates([(10, 5)] * 600, 10, 5))

    @unittest.skipUnless(os.environ.get("LUMAFRAME_TEST_NATIVE_LIGHT") == "1",
                         "requires FFmpeg, native helper and AVX2")
    def test_uhd_reference_parity(self):
        # Synthetic UHD PQ. One highlight changes MaxCLL independently of
        # the brightest average. The second vector is near an integer nit.
        with tempfile.TemporaryDirectory() as folder:
            for chroma, siting, values, pad in [
                ("left", 0, [128, 375, 225, 320], (0, 0, 120, 120)),
                ("topleft", 2, [128, 225, 448, 320], (0, 0, 0, 0)),
            ]:
                with self.subTest(chroma=chroma):
                    src = Path(folder, chroma + ".hevc")
                    n = 3840 * 2160
                    data = bytearray()
                    for i, y in enumerate(values):
                        frame = array("H", [y]) * n
                        if i == 0 and not siting:
                            frame[n // 2] = 940
                        data += frame.tobytes()
                        for c in ((590, 450) if i == 3 and not siting else (512, 512)):
                            data += (array("H", [c]) * (n // 4)).tobytes()
                    subprocess.run([engine._tool("ffmpeg"), "-v", "error", "-f", "rawvideo",
                                    "-pix_fmt", "yuv420p10le", "-s", "3840x2160", "-i", "pipe:0",
                                    "-c:v", "libx265", "-preset", "ultrafast", "-x265-params",
                                    "lossless=1:keyint=1:pools=2:colorprim=9:transfer=16:colormatrix=9:"
                                    f"chromaloc={siting}:log-level=error", src], input=data, check=True)
                    args = (src, (3840, 2160), pad, len(values), folder, engine._Runner(None))
                    audit = {}
                    actual = lightlevels.measure_content_light(*args, audit=audit)
                    self.assertTrue(audit["backend"].startswith("native"), audit)
                    if siting:
                        self.assertEqual(audit["backend"], "native+reference")
                        self.assertEqual(audit["reference_frames"], 1)
                    with patch.object(light_native, "scan", return_value=None):
                        self.assertEqual(actual, lightlevels.measure_content_light(*args))
