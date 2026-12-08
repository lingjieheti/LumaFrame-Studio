"""Selection is conservative and limited to the 2x SDR live-action route."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

import engine
import sdr_scale as scale


VIDEO = dict(index=2, codec_type="video", codec_name="h264", width=1920, height=1080,
             pix_fmt="yuv420p", color_range="tv", color_transfer="bt709",
             color_space="bt709", color_primaries="bt709", field_order="progressive",
             avg_frame_rate="24/1", sample_aspect_ratio="1:1")


def feed_map(feed, qp, height=68):
    feed("[h264 @ 001] New frame, type: P")
    for row in range(height):
        feed(f"[h264 @ 001] {row * 16:4d} " + f"{qp:2d}" * 120)


class LiveScale(unittest.TestCase):
    def test_only_supported_geometry_and_format(self):
        self.assertTrue(scale.compatible(VIDEO))
        for k, v in (("width", 1280), ("height", 800), ("codec_name", "hevc"),
                     ("pix_fmt", "yuv420p10le"), ("color_range", "pc"), ("field_order", "tt"),
                     ("sample_aspect_ratio", "4:3"), ("color_transfer", "smpte2084"),
                     ("color_primaries", "bt2020"), ("color_space", "bt2020nc")):
            self.assertFalse(scale.compatible({**VIDEO, k: v}), k)
        self.assertTrue(engine._describe("movie.mkv", {"streams": [VIDEO]})["can_sdr_live"])

    def test_complete_maps_and_bad_rows(self):
        sample = scale.QpSample()
        for q in [9, 24, 51, 52]:
            feed_map(sample.feed, q)
        feed_map(sample.feed, 29, 67)
        sample.feed("[h264 @ 001] New frame, type: P")
        sample.feed("[h264 @ 001]   16 " + "32" * 120)
        sample.finish()
        self.assertEqual(sample.frames, [9, 24, 51])

    def test_short_clip_median(self):
        def run(args, feed, collect):
            self.assertFalse(collect)
            self.assertNotIn("-ss", args)
            self.assertIn("0:2", args)
            for q in [22, 24] * 6:
                feed_map(feed, q)
        scores = scale.select("in.mkv", VIDEO, "ffmpeg", run, 2)
        self.assertEqual(scores, [23])
        self.assertTrue(scale.use_vulkan(scores))
        self.assertFalse(scale.use_vulkan([22.5]))

    def test_mixed_source_defaults_to_rtx(self):
        times = []
        def run(args, feed, collect):
            times.append(args[args.index("-ss") + 1])
            for _ in range(48):
                feed_map(feed, (25, 21, 26)[len(times) - 1])
        scores = scale.select("input.mkv", VIDEO, "ffmpeg", run, 100)
        self.assertEqual(times, ["15.000", "50.000", "85.000"])
        self.assertEqual(scores, [25, 21, 26])
        self.assertFalse(scale.use_vulkan(scores))
        self.assertTrue(scale.use_vulkan([23, 24, 23]))

    def test_fallback_and_cancel(self):
        for run in (Mock(side_effect=RuntimeError()), Mock(side_effect=OSError()), Mock()):
            self.assertFalse(scale.use_vulkan(scale.select("a", VIDEO, "ffmpeg", run)))
        with self.assertRaises(InterruptedError):
            scale.select("a", VIDEO, "ffmpeg", Mock(side_effect=InterruptedError()))
        run = Mock()
        self.assertEqual(scale.select("a", {}, "ffmpeg", run), [])
        run.assert_not_called()

    def test_worker_arguments(self):
        args = scale.command(Path("a b.mkv"), "out.hevc", 2, 120000, "master")
        self.assertEqual(args[-2], "--sdr-scale-worker")
        self.assertEqual(json.loads(args[-1]), dict(source="a b.mkv", output="out.hevc", index=2,
                                                    cap=120000, mastering="master"))
        with patch("rtx_backend.ChildJob"), patch("ai.nvenc_command") as command, patch.object(scale, "encode") as run:
            scale.worker(args[-1])
            command.assert_called_once_with("-", "out.hevc", 3840, 2160, None, mode="_scaled",
                                            quality=15, max_bitrate=120000, mastering="master")
            run.assert_called_once_with("a b.mkv", 2, command.return_value)

    def test_driver_failure_drains_encoder(self):
        enc = Mock(returncode=None)
        enc.poll.return_value = None
        with patch("rtx_backend.bundled_tool", return_value="ffmpeg"), patch.object(
            subprocess, "Popen", side_effect=[enc, OSError("decoder unavailable")]
        ):
            with self.assertRaises(OSError):
                scale.encode("in.mkv", 2, ["nvenc"])
        enc.kill.assert_called_once()
        enc.wait.assert_called_once()

    def test_bad_chroma(self):
        with self.assertRaises(ValueError):
            scale.encode("in.mkv", 2, [], chroma="bogus")


if __name__ == "__main__":
    unittest.main()
