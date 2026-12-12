"""Windows GUI workers must not open new console windows during a library job."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from mel import auxiliary, frame_pipe


class MediaTools(unittest.TestCase):
    def assert_hidden(self, calls):
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual(getattr(subprocess, "CREATE_NO_WINDOW", 0), call.kwargs["creationflags"])

    def test_packet_hash_stays_hidden_and_interruption_still_fails(self):
        with tempfile.TemporaryDirectory() as scratch, patch("subprocess.run") as run:
            run.side_effect = subprocess.CalledProcessError(0xC000013A, "ffmpeg")
            with self.assertRaises(subprocess.CalledProcessError):
                auxiliary.scan("ffmpeg", "input.mkv", [{"index": 2}], [], scratch)
            self.assert_hidden(run.call_args_list)
            self.assertTrue(run.call_args.kwargs["check"])
            self.assertIn("framehash", run.call_args.args[0])

    def test_cover_probe_and_fallback(self):
        info = {"streams": [{"index": 1, "codec_type": "video", "disposition": {"attached_pic": 1}}]}
        with patch("subprocess.check_output", side_effect=[b'{"packets":[]}', b"image"] * 2) as read:
            result = auxiliary.verify(Path("a.mkv"), Path("b.mkv"), info, info, ".", "ffmpeg")
        self.assertEqual(1, len(result["cover_sha256"]))
        self.assertEqual(4, read.call_count)
        self.assert_hidden(read.call_args_list)

    def test_picture_pipe_keeps_handles_and_reports_errors(self):
        reader, writer = MagicMock(), MagicMock()
        with patch.object(frame_pipe, "_frame_pipe", return_value=(reader, writer)), patch("subprocess.Popen") as popen:
            popen.return_value.__enter__.return_value.wait.side_effect = [1, 0]
            with self.assertRaisesRegex(RuntimeError, "decoder=1"):
                frame_pipe.run_pair(["decode"], ["encode"])
        self.assertEqual(2, popen.call_count)
        self.assert_hidden(popen.call_args_list)
        self.assertIs(reader, popen.call_args_list[0].kwargs["stdin"])
        self.assertIs(writer, popen.call_args_list[1].kwargs["stdout"])
        reader.close.assert_called_once()
        writer.close.assert_called_once()
