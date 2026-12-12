"""Read a synthetic PQ ramp back through the production Vulkan render target."""
from array import array
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import engine
import neural


@unittest.skipUnless(os.environ.get("LUMAFRAME_TEST_VULKAN") == "1", "requires NVIDIA Vulkan")
class PqPrecisionTests(unittest.TestCase):
    def test_dark_mid_and_full_ramps_against_bt2100(self):
        template = (neural.ROOT / "shaders/SDR_highlights_1000.glsl").read_text(encoding="utf-8")
        functions, marker, _ = template.partition("vec4 hook()")
        self.assertTrue(marker)
        ramp = """vec4 hook() {
            vec2 p = floor(HOOKED_pos * 512.0);
            float x = (p.x + 512.0*p.y) / 262143.0;
            return vec4(nits_to_pq(vec3(x*1000.0, x, x*10000.0)), 1.0);
        }
        """
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pq_test.glsl"
            path.write_text(functions + ramp, encoding="utf-8")
            init, graph = neural.gpu_filter(512,512,512,512, neural=False, inverse=False,
                                            output_rgb=True, shader_override=path)
            raw = subprocess.check_output([engine._tool("ffmpeg"), "-nostdin", "-v", "error", *init,
                    "-f", "lavfi", "-i", "color=black:s=512x512:r=1:d=1", "-vf",
                    "setparams=colorspace=bt709:color_primaries=bt2020:color_trc=smpte2084," + graph,
                    "-frames:v", "1", "-f", "rawvideo", "-"], timeout=45)
        n = 512*512
        self.assertEqual(len(raw), 6*n)
        for plane, peak in enumerate((1, 10000, 1000)):  # gbrp16le
            rows = array("H", raw[2*n*plane:2*n*(plane+1)])
            self.assertEqual(rows[0], 0)
            if peak == 10000:
                self.assertEqual(rows[-1], 65535)
            self.assertTrue(all(a <= b for a,b in zip(rows, rows[1:])))
            errors = []
            for i in range(0,n,17):
                t = (peak * i / (n-1) / 10000) ** (2610/16384)
                pq = ((3424/4096 + 2413/128*t)/(1 + 2392/128*t)) ** (2523/32)
                errors.append(abs(rows[i] - pq*65535))
            self.assertLess(max(errors), 18)
            self.assertLess(sum(errors)/len(errors), 9)
