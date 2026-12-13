"""Verify packed Vulkan RGB10A2 before RTX, independently of the encoder."""
import os
from pathlib import Path
import struct
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import hdr
import neural
import rtx_backend as rtx


class PackedRgbTests(unittest.TestCase):
    def test_packed_format_is_opt_in_and_only_before_upscaling(self):
        _, standard = rtx._sdr_graph(1920, 1080, False, "expand", None, False)
        _, packed = rtx._sdr_graph(1920, 1080, False, "expand", None, True)
        self.assertEqual(standard.count("format=gbrp16le"), 2)
        self.assertEqual(packed.count("format=x2bgr10le"), 2)
        self.assertIn("dithering=none", packed)
        self.assertNotIn("zscale", packed)
        with self.assertRaises(ValueError):
            hdr.sdr_filter(1920, 1080, 3840, 2160, "reference", output_rgb=True, packed_rgb10=True)
        for mapping in ("reference", "cinema", "scene", "auto"):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                rtx._sdr_graph(1920, 1080, False, mapping, None, True)

    def test_unsupported_or_incorrect_packed_readback_is_rejected(self):
        for result in (SimpleNamespace(returncode=1, stdout=b""),
                       SimpleNamespace(returncode=0, stdout=b"short"),
                       SimpleNamespace(returncode=0, stdout=bytes.fromhex("000000c0") * (96 * 16))):
            with patch.object(subprocess, "run", return_value=result):
                self.assertFalse(rtx._packed_sdr_ok(["ffmpeg"], 0))
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 20)):
            self.assertFalse(rtx._packed_sdr_ok(["ffmpeg"], 0))

    def test_half_storage_retains_all_1024_quantized_codes(self):
        for code in range(1024):
            stored, = struct.unpack("e", struct.pack("e", code / 1023))
            self.assertEqual(round(stored * 1023), code)

    @unittest.skipUnless(os.environ.get("LUMAFRAME_TEST_VULKAN") == "1", "requires NVIDIA Vulkan")
    def test_real_packed_primaries_and_pq_ramp_against_double_precision(self):
        ffmpeg = [rtx.bundled_tool("ffmpeg"), "-nostdin", "-v", "error", "-filter_threads", "1"]
        self.assertTrue(rtx._packed_sdr_ok(ffmpeg, 0))
        size = 256
        width = height = size
        init, graph = rtx._sdr_graph(width, height, False, "expand", None, True)
        source = hdr._combined_shader(False, False, True)[1]
        functions = source.read_text(encoding="utf8").partition("vec4 hook()")[0]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ramp.glsl"
            path.write_text(functions + """vec4 hook() {
                vec2 p = floor(HOOKED_pos * 256.0);
                float x = (p.x + p.y * 256.0) / 65535.0;
                return vec4(nits_to_pq(vec3(x*1000.0, x, x*10000.0)), 1.0);
            }""", encoding="utf8")
            graph = graph.replace(neural.filter_path(source), neural.filter_path(path))
            raw = subprocess.check_output([*ffmpeg, *init, "-f", "lavfi", "-i", "color=s=256x256:r=1:d=1",
                                           "-vf", graph, "-frames:v", "1", "-f", "rawvideo", "pipe:1"],
                                          timeout=45)
        self.assertEqual(len(raw), width * height * 4)
        # Compare with the original ordered dither at a fixed full-frame origin.
        planes = bytearray()
        for peak in (1, 10000, 1000):  # gbrp16le
            for n in range(size * size):
                t = (n / 65535 * peak / 10000) ** (2610 / 16384)
                pq = ((3424 / 4096 + 2413 / 128 * t) / (1 + 2392 / 128 * t)) ** (2523 / 32)
                planes.extend(struct.pack("<H", round(pq * 65535)))
        oracle = subprocess.check_output([*ffmpeg, "-f", "rawvideo", "-pixel_format", "gbrp16le",
                "-video_size", "256x256", "-i", "pipe:0", "-vf",
                "zscale=rangein=full:range=full:dither=ordered,format=gbrp10le,format=x2bgr10le",
                "-frames:v", "1", "-f", "rawvideo", "pipe:1"], input=planes, timeout=45)
        self.assertEqual(len(oracle), len(raw))
        self.assertEqual(raw[:4], oracle[:4])
        self.assertEqual(raw[-4:], oracle[-4:])
        errors = [abs(((p >> bit) & 1023) - ((q >> bit) & 1023))
                  for (p,), (q,) in zip(struct.iter_unpack("<I", raw), struct.iter_unpack("<I", oracle))
                  for bit in (0, 10, 20)]
        self.assertLessEqual(max(errors), 1)
        self.assertLess(sum(errors) / len(errors), 0.01)
