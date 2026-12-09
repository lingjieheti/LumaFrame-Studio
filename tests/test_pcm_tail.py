"""Matroska PCM tail evidence, using only the standard library and the public reader."""
from pathlib import Path
import struct
import tempfile
import unittest

from mel.pcm import Track


def element(tag, value):
    if isinstance(value, int):
        value = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    count = len(value)
    width = next(n for n in range(1, 9) if count < (1 << (7 * n)) - 1)
    size = ((1 << (7 * width)) | count).to_bytes(width, "big")
    return tag.to_bytes((tag.bit_length() + 7) // 8, "big") + size + value


def audio_track(number, duration, extra=b""):
    audio = element(0xE1, element(0xB5, struct.pack(">d", 48000.0))
                    + element(0x9F, 2) + element(0x6264, 24))
    return element(0xAE, element(0xD7, number) + element(0x73C5, number)
                   + element(0x83, 2) + element(0x86, b"A_PCM/INT/LIT")
                   + element(0x23E383, duration) + extra + audio)


class PcmTailEvidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "evidence.mkv"

    def finish(self, *, default_ns=33_333_333, previous=1600, ticks=33, prior_number=2,
               tail_number=2, ordinal=0, explicit=None, flags=0, extra_track=b"",
               extra_field=b"", extra_scale=b"", packet_offset=0, time_offset=0,
               stored_size=2400, truncate=False, interior=False):
        # FFprobe's Matroska packet pos is the first byte of the Block payload.
        # Distinct sample bytes allow independent lookup without using the reader under test.
        cluster_time = 100
        delta = round(previous * 1000 / 48000)
        first = bytes([0x80 | prior_number]) + struct.pack(">hB", 0, 0) + b"x" * (previous * 6)
        last = bytes([0x80 | tail_number]) + struct.pack(">hB", delta, flags) + b"y" * stored_size
        last_block = (element(0xA3, last) if explicit is None else
                      element(0xA0, element(0xA1, last) + element(0x9B, explicit)))
        tracks = audio_track(2, default_ns, extra_field) + extra_track
        cluster = element(0xE7, cluster_time) + element(0xA3, first) + last_block
        header = element(0x1A45DFA3, element(0x4282, b"matroska") + element(0x4287, 4)
                         + element(0x4285, 2))
        info = element(0x1549A966, extra_scale + element(0x2AD7B1, 1_000_000))
        data = header + element(0x18538067, info + element(0x1654AE6B, tracks) + element(0x1F43B675, cluster))
        self.path.write_bytes(data[:-1] if truncate else data)
        description = dict(codec_name="pcm_s24le", channels=2, channel_layout="stereo",
                           sample_rate="48000", bits_per_sample=24, time_base="1/1000")
        track = Track.from_stream(description, ordinal)
        track.add(dict(pts=cluster_time, dts=cluster_time, size=previous * 6,
                       duration=previous * 1000 // 48000, pos=data.index(first)))
        tail_pts = cluster_time + delta + time_offset
        track.add(dict(pts=tail_pts, dts=tail_pts, size=2400, duration=ticks,
                       pos=data.index(last) + packet_offset))
        if interior:
            track.add(dict(pts=tail_pts+8, dts=tail_pts+8, size=2400, duration=8, pos=0))
        track.finish(self.path)
        return track.inferred_tail

    def test_short_simpleblock_and_integer_clock_rounding(self):
        for ns, previous, ticks in ((33_333_333,1600,33), (16_666_667,800,16)):
            with self.subTest(ns=ns):
                self.assertEqual(self.finish(default_ns=ns, previous=previous, ticks=ticks),
                                 dict(samples=400, default_ns=ns, packet_duration_ticks=ticks))
        with self.assertRaises(ValueError):
            self.finish(default_ns=16_666_667, previous=800, ticks=17)

    def test_explicit_interior_and_incomplete_blocks(self):
        for opts in (dict(explicit=33), dict(explicit=12), dict(interior=True), dict(flags=2),
                     dict(stored_size=2394), dict(truncate=True), dict(packet_offset=1), dict(time_offset=1)):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.finish(**opts)

    def test_both_physical_blocks_must_belong_to_the_expected_audio_track(self):
        same_format = audio_track(3, 33_333_333)
        for opts in (dict(tail_number=4), dict(tail_number=3), dict(prior_number=3),
                     dict(prior_number=3, tail_number=3), dict(ordinal=1)):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.finish(extra_track=same_format, **opts)
        self.assertEqual(self.finish(extra_track=same_format, prior_number=3, tail_number=3,
                                     ordinal=1)["samples"], 400)

    def test_ambiguous_container_metadata_fails_closed(self):
        for opts in (dict(extra_track=audio_track(2, 40_000_000)),
                     dict(extra_field=element(0x23E383, 40_000_000)),
                     dict(extra_scale=element(0x2AD7B1, 2_000_000))):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                self.finish(**opts)


if __name__ == "__main__":
    unittest.main()
