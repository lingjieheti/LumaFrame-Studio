"""Small EBML fixtures exercise both paths without the packaged binaries."""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zlib

import soft_streams as ss


def _uint(n):
    return n.to_bytes(max(1, (n.bit_length() + 7) // 8), "big")


def _element(tag, data):
    data = _uint(data) if isinstance(data, int) else data
    assert len(data) < 16383
    return _uint(tag) + (len(data) | 0x4000).to_bytes(2, "big") + data


def _fixture(*, raw=b"Line", codec=b"S_TEXT/UTF8", header=b"", compressed=False,
             cue_time=2469, block_track=42, linear=False):
    e = _element
    encoding = e(0x6D80, bytes.fromhex("624083503480")) if compressed else b""
    # Stream 1 follows video track 7, but has TrackNumber 42.
    video = e(0xAE, e(0xD7, 7) + e(0x83, 1) + e(0x86, b"V_MPEG4/ISO/AVC"))
    sub = e(0xAE, e(0xD7, 42) + e(0x83, 17) + e(0x86, codec) + e(0x63A2, header) + encoding)
    tables = e(0x1549A966, e(0x2AD7B1, 500000)) + e(0x1654AE6B, sub if linear else video + sub)
    timestamp = e(0xE7, 2500)
    payload = zlib.compress(raw) if compressed else raw
    block = e(0xA1, bytes([0x80 | block_track]) + b"\xff\xe1\x00" + payload)
    cluster = e(0x1F43B675, timestamp + e(0xA0, block + e(0x9B, 355)))
    seek = cues = b""
    if not linear:
        def locate(offset):
            return e(0x114D9B74, e(0x4DBB, e(0x53AB, 0x1C53BB6B) + e(0x53AC, offset.to_bytes(4, "big"))))

        pos = len(locate(0)) + len(tables)
        seek = locate(pos + len(cluster))
        ref = e(0xB7, e(0xF7, 42) + e(0xF1, pos) + e(0xF0, len(timestamp)))
        cues = e(0x1C53BB6B, e(0xBB, e(0xB3, cue_time) + ref))
    return e(0x1A45DFA3, b"") + e(0x18538067, seek + tables + cluster + cues)


class SubtitleStreams(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "测试 影片.mkv"
        self.stream = dict(index=1, codec_name="subrip", tags={"NUMBER_OF_FRAMES": "1", "NUMBER_OF_BYTES": "4"})

    def test_tracks_zlib_signed_offset_and_nonstandard_time_scale(self):
        with patch.object(ss.engine, "_tool", side_effect=AssertionError):
            for name, codec, data, header in (
                ("subrip", b"S_TEXT/UTF8", b"Line", b""),
                ("ass", b"S_TEXT/ASS", b"1,0,Default,,0,0,0,,Line", b"[Script Info]\n"),
                ("ssa", b"S_TEXT/SSA", b"1,0,Default,,0,0,0,,Line", b"[Script Info]\n"),
                ("hdmv_pgs_subtitle", b"S_HDMV/PGS", b"\x80\0\0", b""),
            ):
                with self.subTest(name=name):
                    self.path.write_bytes(_fixture(codec=codec, header=header, raw=data, compressed=True))
                    self.stream["codec_name"] = name
                    self.stream["tags"]["NUMBER_OF_BYTES"] = str(len(data))
                    self.assertEqual(ss.packets(self.path, self.stream), ([(1235, 178, data)], header.decode()))

    def test_bad_cues_or_wrong_track_use_only_the_requested_stream(self):
        for fixture in (_fixture(cue_time=2468), _fixture(block_track=7), _fixture(linear=True)):
            self.path.write_bytes(fixture)
            with patch.object(ss.engine, "_tool", return_value="ffmpeg") as tool, \
                    patch.object(ss.engine, "_Runner") as runner:
                def copy(args, **kwargs):
                    self.assertEqual(args[args.index("-map") + 1], "0:1")
                    self.assertEqual(args[args.index("-c:s") + 1], "copy")
                    self.assertIn("-copyts", args)
                    self.assertNotIn("-start_at_zero", args)
                    self.assertEqual(args[args.index("-avoid_negative_ts") + 1], "disabled")
                    args[-1].write_bytes(_fixture(linear=True))

                runner.return_value.side_effect = copy
                self.assertEqual(ss.packets(self.path, self.stream), ([(1235, 178, b"Line")], ""))
                tool.assert_called_once_with("ffmpeg")
                self.assertFalse(runner.return_value.call_args.args[0][-1].exists())
                self.assertEqual(self.path.read_bytes(), fixture)

    def test_partial_track_is_never_accepted(self):
        self.path.write_bytes(_fixture())
        self.stream["tags"]["NUMBER_OF_FRAMES"] = "2"
        with patch.object(ss.engine, "_tool", return_value="ffmpeg"), patch.object(ss.engine, "_Runner") as runner:
            runner.return_value.side_effect = lambda args, **kw: args[-1].write_bytes(_fixture(linear=True))
            with self.assertRaises(ValueError):
                ss.packets(self.path, self.stream)
            runner.return_value.assert_called_once()

    def test_cancel_does_not_start_copy(self):
        self.path.write_bytes(_fixture())
        cancelled = threading.Event()
        cancelled.set()
        with patch.object(ss.engine, "_Runner") as runner:
            with self.assertRaises(InterruptedError):
                ss.packets(self.path, self.stream, cancel=cancelled)
            runner.assert_not_called()
