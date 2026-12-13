"""Only certified integer results may leave a strict GPU scan."""
from contextlib import nullcontext
import json
import math
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

import gpu_refine
import gpu_static
import light_native
import lightlevels


class RecoveryTests(unittest.TestCase):
    def test_near_boundaries_in_both_directions(self):
        for peak, mean, expected, refined in (
            (10000, 873.981813, (10000, 874), False),
            (10000, 341.000748, (10000, 342), True),
            (10000, 340.999252, (10000, 341), True),
            (10000, 252.012766, (10000, 253), False),
            (9947.800781, 167.021406, (9948, 168), False),
            (9788.702148, 392.019845, (9789, 393), False),
            (9.005, 2.1, (10, 3), True),
            (3.999, 3.999, (4, 4), True),
            (9999.995, 5.5, (10000, 6), False),  # capped at 10000
            (0, 0, (0, 0), False),
        ):
            with self.subTest(peak=peak, mean=mean):
                audit = {}
                self.assertEqual(gpu_refine.certify(peak, mean, audit=audit), expected)
                self.assertIs(audit["rounding_refined"], refined)
                self.assertLessEqual(audit["rounding_margin_nits"], 0.006)

    def test_ambiguous_or_invalid_cannot_be_certified(self):
        for peak, mean in ((10000, 341), (10000, 341.0004), (10000, 340.9996),
                           (10000, 925.001), (9998.995, 5.5), (1, 0.5),
                           (5, 8), (math.inf, 1), (1, math.nan), (12, -1)):
            audit = {}
            with self.subTest(peak=peak, mean=mean), self.assertRaises(gpu_static.GpuLightRequired):
                gpu_static.certified_rounding(peak, mean, refine=True, audit=audit)
            self.assertEqual(audit, {})

    def test_full_scan_reuses_results_and_never_calls_cpu(self):
        def run(argv):
            return json.dumps({"streams": [dict(width=3840, height=2160, codec_name="hevc",
                pix_fmt="yuv420p10le", color_range="tv", color_transfer="smpte2084",
                color_space="bt2020nc", color_primaries="bt2020", chroma_location="topleft")]})
        run.gpu_light_required = True
        for mean, error in ((341.000748, False), (341.00001, True)):
            audit = {}
            with (patch("engine._tool", return_value="ffprobe"),
                  patch.object(light_native, "scan", return_value=[(10000, 2.7), (750.25, mean)]) as scan,
                  patch.object(light_native, "candidates", side_effect=AssertionError("CPU refinement")),
                  self.assertRaises(gpu_static.GpuLightRequired) if error else nullcontext()):
                result = lightlevels.measure_content_light(
                    Path("picture.hevc"), (3840, 2160), (0, 0, 0, 0), 2, Path("."), run, audit=audit)
                self.assertEqual(result, (10000, 342))
                self.assertTrue(audit["rounding_refined"])
                self.assertEqual(audit["backend"], "nvdec_cuda")
                self.assertLess(audit["mean_margin_nits"], mean - 341)
            scan.assert_called_once()

    def test_envelope_against_analytic_st2084_across_entire_table(self):
        def f32(x):
            return struct.unpack("f", struct.pack("f", x))[0]

        def eotf(x):
            p = x ** (32 / 2523)
            return (max(0, p - 3424 / 4096) / (2413 / 128 - 2392 / 128 * p)) ** (16384 / 2610)

        lut = [f32(float(format(eotf(i / 65535), ".12g"))) for i in range(65536)]
        for i in range(65535):
            pq = f32((i + 0.50193) / 65535)
            t = f32(pq * 65535) - i
            linear = f32(lut[i] + f32(t * f32(lut[i+1] - lut[i])))
            nits = round(f32(10000 * linear), 6)
            self.assertLess(abs(nits - 10000 * eotf(pq)), gpu_refine._margin(nits))
