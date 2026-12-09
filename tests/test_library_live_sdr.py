import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from mel import base
import library_cli
import library_mel


class LibraryLiveSdrTests(unittest.TestCase):
    video = {"index": 3, "codec_type": "video", "codec_name": "h264", "width": 1920,
             "height": 1080, "pix_fmt": "yuv420p", "field_order": "progressive",
             "color_range": "tv", "color_space": "bt709", "color_transfer": "bt709",
             "color_primaries": "bt709", "sample_aspect_ratio": "1:1", "avg_frame_rate": "24/1"}

    def selection(self, stream, scores):
        doc = {"streams": [stream], "format": {"duration": "120"}}
        with patch.object(base.engine, "_probe", return_value=doc), \
                patch.object(base.engine, "_tool", return_value="ffmpeg"), \
                patch.object(base.sdr_scale, "select", return_value=scores) as select:
            return base.select_live_scaler("in.mkv", None), select

    def test_compression_and_explicit_signal_gate(self):
        plan, probe = self.selection(self.video, [23, 25, 24])
        self.assertEqual(plan["picture_scaler"], "vulkan_spline36")
        self.assertEqual(probe.call_args.args[-1], 120)
        plan, _ = self.selection(self.video, [23, 22.5, 27])
        self.assertEqual(plan["picture_scaler"], "rtx")
        for changes in (dict(field_order="unknown"), dict(color_space=None),
                        dict(color_range="pc"), dict(codec_name="hevc")):
            plan, probe = self.selection(dict(self.video, **changes), [30, 30, 30])
            self.assertEqual(plan["picture_scaler"], "rtx")
            probe.assert_not_called()

    def test_payload_uses_verified_gop_recipe_and_top_left_chroma(self):
        with patch.object(base.ai, "nvenc_exe", return_value=Path(__file__)), \
                patch.object(base.sdr_scale, "encode", return_value=0) as encode:
            payload = ["in", "out", 1920,1080,3840,2160,[0,0,0,0],"sdr",base.SDR_MASTER,None,False,3,"vulkan_spline36"]
            self.assertEqual(base.encode(payload), 0)
            source,index,encoder = encode.call_args.args
            self.assertEqual((source,index), ("in",3))
            self.assertEqual(encode.call_args.kwargs, {"chroma":"topleft"})
            for key, value in (("--gop-len","24"), ("--preset","P6"), ("--vbr-quality","15"), ("--chromaloc","2")):
                self.assertEqual(encoder[encoder.index(key)+1],value)
            self.assertIn("--strict-gop",encoder)
            payload[2] = 1280
            with self.assertRaises(ValueError):
                base.encode(payload)

    def test_receipt_binds_mode_backend_and_version(self):
        with tempfile.TemporaryDirectory() as directory:
            work=Path(directory)
            src=work/"input.mkv"
            src.write_bytes(b"sample")
            folder=work/"checkpoints"
            def render(mode="sdr_live"):
                return library_mel.render(src,work/"out.mkv",mode,lambda *args: None,None,
                                          target="newdv",workspace=folder)
            plan = {"scaler_version":"test-1","picture_scaler":"vulkan_spline36","sample_median_qp":[25]}
            with patch.object(base,"select_live_scaler",return_value=plan), \
                    patch.object(base,"build",side_effect=InterruptedError):
                with self.assertRaises(InterruptedError):
                    render()
            receipt=json.loads((folder/"source.json").read_bytes())
            self.assertEqual(receipt["scaler"],plan)
            for change in (dict(scaler_version="test-2"),dict(picture_scaler="rtx")):
                with patch.object(base,"select_live_scaler",return_value=dict(plan,**change)), \
                        patch.object(base,"build",side_effect=AssertionError):
                    with self.assertRaises(ValueError):
                        render()
            with patch.object(base,"select_live_scaler",side_effect=AssertionError):
                with self.assertRaises(ValueError):
                    render("rtx")

    def test_command_marks_only_opted_in_rows(self):
        queue = Mock()
        with patch.object(library_cli,"scan_library",side_effect=lambda *a, **kw:[{"source":"sample"}]) as scan, \
                patch.object(library_cli,"LibraryQueue",return_value=queue), patch("builtins.print"):
            queue.enqueue.return_value=1
            args=["add","test","--output","out"]
            library_cli.main(args)
            self.assertNotIn("live_action_sdr",queue.enqueue.call_args.args[0][0])
            library_cli.main(args+["--live-action-sdr","--tmdb","--organize-folders"])
            self.assertTrue(scan.call_args.kwargs["organize_folders"])
            self.assertEqual(queue.enqueue.call_args.args[0][0],
                             {"source":"sample","live_action_sdr":True,"tmdb_online":True})
