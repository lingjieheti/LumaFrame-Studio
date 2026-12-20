"""Vulkan must follow the NVIDIA pipeline even when Windows lists an iGPU first."""
import tempfile
import unittest
from unittest.mock import Mock, patch

import hdr
import neural
import profile5


class VulkanSelectionTests(unittest.TestCase):
    def check_routes(self, gpu_name, device):
        expected = ["-init_hw_device", "vulkan=lf:" + device, "-filter_hw_device", "lf"]
        with patch("encode_policy.nvidia_gpu_name", return_value=gpu_name):
            for init, _ in (
                hdr.sdr_filter(1280, 720, 1280, 720, "reference", output_rgb=True),
                neural.ff_filter(1920, 1080, 3840, 2160),
                profile5.decode_profile5_filter(1920, 1080, 1920, 1080, output_rgb=True),
            ):
                self.assertEqual(init, expected)

            with tempfile.TemporaryDirectory() as work:
                for nvdec in (False, True):
                    run = Mock(side_effect=InterruptedError)
                    with self.assertRaises(InterruptedError):
                        hdr._measure_scenes("ffmpeg", "test.hevc", work, run,
                                            (0, 0, 0, 0), 1, None, nvdec)
                    args = run.call_args.args[0]
                    start = args.index("-init_hw_device")
                    self.assertEqual(args[start:start + len(expected)], expected)
                    self.assertEqual(args.count("-init_hw_device"), 1)

    def test_nvidia_by_name_independent_of_vulkan_index(self):
        self.check_routes("NVIDIA GeForce RTX 5080", "NVIDIA")

    def test_default_vulkan_device_without_cuda(self):
        self.check_routes("", "0")
