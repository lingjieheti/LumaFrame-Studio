import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import gpu_static
import gpu_wait
import light_native
import light_reference
import lightlevels


FULL = (0, 0, 3840, 2160)
CROP = (480, 0, 2880, 2160)


class PolicyTests(unittest.TestCase):
    def test_snapshot_and_explicit_choice(self):
        run = SimpleNamespace(gpu_light_policy=True)
        with (patch.dict(os.environ, {"LUMAFRAME_GPU_LIGHT": "auto"}),
              patch("light_policy.gpu_only", side_effect=[True, False]) as policy):
            with gpu_static.policy_for_scan(run) as selected:
                self.assertTrue(selected)
                self.assertTrue(gpu_static.required(run))
                self.assertTrue(gpu_static.required(run))
            self.assertFalse(gpu_static.required(run))
            self.assertEqual(policy.call_count, 2)
        with patch.dict(os.environ, {"LUMAFRAME_GPU_LIGHT": "required"}):
            self.assertTrue(gpu_static.required(SimpleNamespace()))
            self.assertFalse(gpu_static.required(SimpleNamespace(gpu_light_required=False)))

    def test_reference_is_bound_and_both_regions_have_separate_answers(self):
        self.assertEqual(hashlib.sha256(light_reference.stream()).hexdigest(), light_reference.SHA256)
        self.assertEqual(set(light_reference.EXPECTED), gpu_static.REGIONS)
        self.assertEqual(len(light_reference.EXPECTED[FULL]), 8)
        self.assertNotEqual(light_reference.EXPECTED[FULL], light_reference.EXPECTED[CROP])

    def test_gpu_rounding_intervals_accept_only_unique_metadata(self):
        samples = (
            (10000, 925.007894, (10000, 926)),
            (7878.992188, 538.449695, (7879, 539)),
            (8975.977539, 537.970434, (8976, 538)),
            (10000, 10000, (10000, 10000)),
            (0, 0, (0, 0)),
            (10.5, 0, (11, 1)),
        )
        for peak, mean, expected in samples:
            with self.subTest(peak=peak, mean=mean):
                self.assertEqual(gpu_static.certified_rounding(peak, mean), expected)
        for peak, mean in ((10000, 925.005), (9.005, 2.1), (10000, 925.006), (8, 9)):
            with self.subTest(peak=peak, mean=mean), self.assertRaises(gpu_static.GpuLightRequired):
                gpu_static.certified_rounding(peak, mean)


@unittest.skipUnless(os.name == "nt", "Windows share-deny leases")
class StrictScanTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.picture = self.root / "picture.hevc"
        self.picture.write_bytes(b"unit source")
        self.run = self.Run(self.picture)
        self.stock = self.root / "light_native.exe"
        self.enterContext(patch.object(light_native, "HELPER", self.stock))
        self.enterContext(patch.object(gpu_static, "_known_answers", set()))
        # Deliberately omit the CPU binary. The strict path never needs its code or output.
        hashes = {}
        for name in ("light_gpu.exe", *light_native.LIBRARIES):
            (self.root / name).write_bytes(name.encode())
            hashes[name] = hashlib.sha256(name.encode()).hexdigest()
        manifest = {"gpu_sha256": hashes.pop("light_gpu.exe"), "inputs": {"dll_sha256": hashes}}
        (self.root / "build.json").write_text(json.dumps(manifest), "utf-8")
        self.turns = 0
        self.owned = False
        @contextmanager
        def turn(*args, **kwargs):
            self.turns += 1
            self.owned = True
            try:
                yield True
            finally:
                self.owned = False
        self.enterContext(patch.object(gpu_wait, "measurement_turn", turn))
        def waiting(cancel, report):
            self.assertFalse(self.owned)
            if report:
                report()
            if cancel.is_set():
                raise InterruptedError()
        self.pause = self.enterContext(patch.object(gpu_wait, "wait_for_capacity", side_effect=waiting))
        self.progress = []

    class Run:
        gpu_light_required = True

        def __init__(self, picture):
            self.cancel = threading.Event()
            self.gpu_picture = (picture, hashlib.sha256(picture.read_bytes()).hexdigest())
            self.events = []
            self.fault = None

        def __call__(self, cmd, callback=None, **kwargs):
            exe, name = Path(cmd[0]).stem, Path(cmd[1]).name
            if exe == "ffprobe":
                return json.dumps({"streams": [dict(width=3840, height=2160, codec_name="hevc",
                    pix_fmt="yuv420p10le", color_range="tv", color_primaries="bt2020",
                    color_transfer="smpte2084", color_space="bt2020nc", chroma_location="topleft")]})
            if exe != "light_gpu":
                raise AssertionError("Unexpected executable: " + exe)
            self.events.append(name)
            if name == "--check-gpu-device":
                if self.fault == "hardware":
                    raise RuntimeError("driver not qualified")
                return "cuda-static-light-qualified-v1"
            if name == "--check-gpu":
                if self.fault == "busy":
                    self.fault = None
                    raise RuntimeError("exit code 75\n"+gpu_static.BUSY)
                return "cuda-static-light"
            rect = tuple(cmd[3:7])
            if name == "reference.hevc":
                rows = light_reference.EXPECTED[rect]
                if self.fault == "calibration":
                    rows = [(0, 0)]*8
            else:
                rows = [(7.6, 2.1)] * int(cmd[2])
                if self.fault == "pressure":
                    self.fault = None
                    callback("0 7.6 2.1")
                    callback(gpu_static.BUSY)
                if self.fault == "short":
                    rows = rows[:-1]
                if self.fault == "boundary":
                    rows[0] = (9.00005, 2.1)  # ambiguous even after adaptive certification
                if self.fault == "certified_boundary":
                    rows[0] = (10000, 925.007894)
                if self.fault == "cancel":
                    raise InterruptedError()
                if self.fault == "disk":
                    raise OSError(5, "I/O error")
            for index, (peak, mean) in enumerate(rows):
                callback(f"{index} {peak} {mean}")

    def scan(self, rect=FULL):
        return light_native.scan(self.picture,(3840,2160),rect,"topleft",16,self.run,
                                 lambda *values: self.progress.append(values))

    def test_known_answers_once_per_region_and_payload_validation_every_time(self):
        for rect in (FULL, FULL, CROP):
            self.assertEqual(len(self.scan(rect)),16)
        self.assertEqual(self.run.events.count("reference.hevc"),2)
        self.assertEqual(self.run.events.count("picture.hevc"),3)
        self.assertEqual(self.run.light_backend,"nvdec_cuda")
        self.assertIn((16,16,"gpu_light"),self.progress)
        (self.root / light_native.LIBRARIES[0]).write_bytes(b"replaced")
        with self.assertRaises(gpu_static.GpuLightRequired):
            self.scan()

    def test_busy_and_inflight_yield_restart_without_holding_the_turn(self):
        for reason in ("busy", "pressure"):
            self.run.fault = reason
            self.assertEqual(len(self.scan()),16)
        self.assertEqual(self.pause.call_count,2)
        self.assertEqual(self.run.events.count("picture.hevc"),3)
        self.assertIn((0,16,"gpu_light_wait"),self.progress)

    def test_permanent_failure_cannot_wait_or_use_cpu(self):
        for fault, exception in (("hardware",gpu_static.GpuLightRequired),("calibration",gpu_static.GpuLightRequired),
                                 ("short",gpu_static.GpuLightRequired),("cancel",InterruptedError),("disk",OSError)):
            gpu_static._known_answers.clear()
            self.run.fault = fault
            with self.subTest(fault=fault),self.assertRaises(exception):
                self.scan()
            if fault=="hardware":
                self.assertEqual(self.turns,0)
        self.pause.assert_not_called()

    def test_bad_picture_or_region_never_dispatches_full_gpu_or_cpu(self):
        with self.assertRaises(gpu_static.GpuLightRequired):
            self.scan((0, 0, 1920, 1080))
        self.assertFalse(self.run.events)
        self.picture.write_bytes(b"changed")
        with self.assertRaises(gpu_static.ChangedPicture):
            self.scan()
        self.assertNotIn("picture.hevc",self.run.events)

    def test_rounding_boundaries_stop_before_either_cpu_refinement(self):
        self.run.fault="boundary"
        with (patch("engine._tool",return_value="ffprobe"),patch.object(light_native,"candidates",
              side_effect=AssertionError("CPU refinement attempted")),self.assertRaises(gpu_static.GpuLightRequired)):
            lightlevels.measure_content_light(self.picture,(3840,2160),(0,0,0,0),16,self.root,self.run)

    def test_gpu_only_boundary_passes_without_second_scan_or_cpu_refinement(self):
        self.run.fault = "certified_boundary"
        audit = {}
        with (patch("engine._tool", return_value="ffprobe"), patch.object(light_native, "candidates",
              side_effect=AssertionError("CPU refinement attempted"))):
            self.assertEqual(lightlevels.measure_content_light(
                self.picture, (3840, 2160), (0, 0, 0, 0), 16, self.root, self.run, audit=audit), (10000, 926))
        self.assertEqual(self.run.events.count("picture.hevc"), 1)
        self.assertEqual(audit["backend"], "nvdec_cuda")
        self.assertEqual(audit["rounding_margin_nits"], gpu_static.ROUNDING_MARGIN_NITS)


if __name__=="__main__":
    unittest.main()
