"""Validate authored shot boundaries in the RPU read back from the HEVC."""
import json
import os
from array import array
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

import dovi
import engine
import hdr


class AdaptiveShotStartTests(unittest.TestCase):
    def test_dark_edits_need_quiet_motion_and_a_persistent_level_step(self):
        def starts(means, edits):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "cuts.txt"
                path.write_text("".join(f"frame:{i}  pts:{i}\nlavfi.scd.mafd={edits.get(i, .1)}\n"
                                        for i in range(len(means))), "utf-8")
                levels = array("d", (v for mean in means for v in (0, 65535, mean)))
                return hdr._shot_starts(path, levels)

        low, high = 6440, 7636
        edit = [low]*8 + [high]*8
        for frames in (edit, edit[::-1]):
            self.assertEqual(starts(frames, {8: 1.953}), [8])
            self.assertEqual(starts(frames, {8: 4.2}), [8])
        self.assertEqual(starts(edit, {8: 1.953, 5: .6}), [])
        self.assertEqual(starts(edit, {8: 1.953, 12: .6}), [])
        self.assertEqual(starts(edit, {8: 1.2}), [])
        self.assertEqual(starts([low]*16, {8: 1.953}), [])
        self.assertEqual(starts([30000]*8 + [31200]*8, {8: 1.953}), [])
        self.assertEqual(starts([low]*5 + [high]*8, {5: 1.953}), [])
        self.assertEqual(starts([low]*8 + [high]*5, {8: 1.953}), [])
        self.assertEqual(starts([low]*8 + [high+100*i for i in range(8)], {8: 1.953}), [])
        for n in range(1, 6):
            self.assertEqual(starts([low]*8 + [high]*n + [low]*8, {8: 1.953, 8+n: 1.953}), [])

    def test_weak_transitions_need_local_contrast_and_a_sustained_pq_change(self):
        def starts(differences, means):
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "cuts.txt"
                path.write_text("".join(f"frame:{i}  pts:{i}\nlavfi.scd.mafd={v}\n"
                                        for i, v in enumerate(differences)), "utf-8")
                levels = array("d", (v for mean in means for v in (mean, mean, mean)))
                return hdr._shot_starts(path, levels)

        self.assertEqual(starts([0]*5 + [5.47] + [0]*5, [8000]*5 + [11700]*6), [5])
        # A short flash has two nearby peaks; camera motion has little effect
        # on frame-average MaxRGB despite a pronounced RGB difference.
        self.assertEqual(starts([0]*5 + [6.25, 0, 6.25] + [0]*4,
                                [19000]*5 + [22500]*2 + [19000]*5), [])
        self.assertEqual(starts([0]*5 + [6.25, 0, 0, 6.25] + [0]*4,
                                [19000]*5 + [22500]*3 + [19000]*5), [])
        self.assertEqual(starts([0]*5 + [6.78] + [0]*5, [30000]*5 + [30100]*6), [])
        self.assertEqual(starts([0]*3 + [4]*8, [10000 + 3000*i for i in range(11)]), [])


@unittest.skipUnless(os.environ.get("LUMAFRAME_TEST_VULKAN") == "1",
                     "requires Vulkan, bundled FFmpeg and dovi_tool")
class HDRShotBoundaries(unittest.TestCase):
    def test_dark_edit_and_brief_flash_survive_real_rpu_roundtrip(self):
        # Two sustained edits, then a four-frame flash returning to darkness.
        y = [150]*8 + [166]*8 + [150]*8 + [166]*4 + [150]*8
        # A small highlight changes as well. Dark uniform frames alone can
        # collapse to the same CM 2.9 average even with correct boundaries.
        pixels = 320 * 192
        patch = 320 * 8
        raw = b"".join(struct.pack("<H", 624 if v == 150 else 808) * patch
                       + struct.pack("<H", v) * (pixels - patch)
                       + struct.pack("<H", 512) * (pixels // 2) for v in y)
        tags = ["-color_range", "tv", "-colorspace", "bt2020nc", "-color_trc", "smpte2084",
                "-color_primaries", "bt2020"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, rpu, encoded, actual, cuts = (root / name for name in
                ("input.hevc", "planned.rpu", "out.hevc", "readback.rpu", "cuts.txt"))
            subprocess.run([engine._tool("ffmpeg"), "-v", "error", "-f", "rawvideo",
                            "-pixel_format", "yuv420p10le", "-video_size", "320x192",
                            *tags, "-i", "pipe:0", *tags, "-c:v", "libx265", "-x265-params",
                            "lossless=1:bframes=3:keyint=50:log-level=error", source], input=raw, check=True)
            run = engine._Runner(None)
            shots = hdr.measure_output(source, root, run, expected_frames=len(y))
            self.assertEqual([s["start"] for s in shots], [0, 8, 16])
            self.assertGreater(shots[1]["avg_pq"], shots[0]["avg_pq"])
            dovi.generate_rpu_from_measurements(shots, rpu, root, run)
            dovi.inject_rpu(source, rpu, encoded, run)
            dv = dovi.find_dovi_tool()
            run([dv, "extract-rpu", "-i", encoded, "-o", actual])
            self.assertEqual(rpu.read_bytes(), actual.read_bytes())
            levels = root / "level1.json"
            run([dv, "export", "-i", actual, "--levels-format", "json", "--levels",
                 f"level1={levels}", "-d", f"scenes={cuts}"])
            self.assertEqual(cuts.read_text().splitlines(), ["0", "8", "16"])
            frames = json.loads(levels.read_bytes())
            self.assertEqual(len(frames), len(y))
            for i in range(16):
                peak = 624 if i < 8 else 808
                self.assertAlmostEqual(frames[i]["max_pq"], round((peak - 64) * 4095 / 876), delta=3)

    def test_cuts_flash_dissolve_and_last_short_shot(self):
        gray = (541, 512, 512)
        red = (541, 470, 635)
        light = (660, 512, 512)
        ramp = [(541, round(512 - 42 * n / 12), round(512 + 123 * n / 12))
                for n in range(1, 13)]
        # Two equal-Y cuts, a single-frame flash, a 12-frame dissolve, then
        # a luma cut into a two-frame last shot. RPU indices are display order.
        sequence = [gray] * 4 + [red] * 4 + [gray] * 4 + [red] + [gray] * 3 + ramp + [red] * 4 + [light] * 2
        width, height = 192, 112
        pixels = width * height
        raw = b"".join(struct.pack("<H", code) * samples for frame in sequence
                       for code, samples in zip(frame, (pixels, pixels // 4, pixels // 4)))
        tags = ["-color_range", "tv", "-colorspace", "bt2020nc", "-color_trc", "smpte2084",
                "-color_primaries", "bt2020"]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "shots.hevc"
            subprocess.run([engine._tool("ffmpeg"), "-v", "error", "-f", "rawvideo",
                            "-pixel_format", "yuv420p10le", "-video_size", f"{width}x{height}",
                            *tags, "-i", "pipe:0", *tags, "-c:v", "libx265", "-x265-params",
                            "lossless=1:bframes=3:keyint=50:log-level=error", source],
                           input=raw, check=True)
            run = engine._Runner(None)
            events = []
            measured = hdr.measure_output(source, root, run, expected_frames=len(sequence),
                                          progress=lambda *event: events.append(event))
            self.assertEqual(events[0], (0, len(sequence), "scenes"))
            self.assertEqual(events[-1], (len(sequence), len(sequence), "scenes"))
            self.assertEqual([(s["start"], s["length"]) for s in measured],
                             [(0, 4), (4, 4), (8, 24), (32, 2)])
            for shot in (measured[0], measured[1], measured[3]):
                with self.subTest(uniform_shot=shot["start"]):
                    self.assertEqual(shot["min_pq"], shot["max_pq"])
                    self.assertEqual(shot["avg_pq"], shot["min_pq"])
            planned, encoded, actual = (root / name for name in ("planned.rpu", "out.hevc", "actual.rpu"))
            dovi.generate_rpu_from_measurements(measured, planned, root, run)
            dovi.inject_rpu(source, planned, encoded, run)
            dv = dovi.find_dovi_tool()
            run([dv, "extract-rpu", "-i", encoded, "-o", actual])
            self.assertEqual(planned.read_bytes(), actual.read_bytes())
            shots, levels = root / "scenes.txt", root / "levels.json"
            run([dv, "export", "-i", actual, "--levels-format", "json", "--levels",
                 f"level1={levels}", "-d", f"scenes={shots}"])
            self.assertEqual(shots.read_text().splitlines(), ["0", "4", "8", "32"])
            frames = json.loads(levels.read_bytes())
            self.assertEqual(len(frames), len(sequence))
            # Independent BT.2020 NCL matrix for the two first uniform shots.
            for index, (y, _, cr) in enumerate(sequence[:8]):
                red_pq = (y - 64) / 876 + (1 - 0.2627) * (cr - 512) / 448
                self.assertAlmostEqual(frames[index]["max_pq"], round(4095 * red_pq), delta=3)
                self.assertAlmostEqual(frames[index]["avg_pq"], round(4095 * red_pq), delta=3)
