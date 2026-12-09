import hashlib
from fractions import Fraction
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from mel import auxiliary, pcm
from mel.pcm_tail import default_duration


def element(tag, data):
    if isinstance(data, int):
        data = data.to_bytes(max(1, (data.bit_length()+7)//8), "big")
    n = next(n for n in range(1, 9) if len(data) < (1 << (7*n))-1)
    size = (len(data) | (1 << (7*n))).to_bytes(n, "big")
    return tag.to_bytes((tag.bit_length()+7)//8, "big") + size + data


def clock_track(sizes, clock=Fraction(1, 48000), offset=0, alter=None):
    track = pcm.Track("pcm_s24le", 48000, 2, "stereo", 24, 24, clock)
    for size in sizes:
        pts = round(Fraction(track.samples, 48000) / clock) + offset
        if alter:
            pts = alter(track.samples, pts)
        duration = int(Fraction(size, 48000) / clock)
        track.add(dict(pts=pts, dts=pts, duration=duration, size=size * 6))
    track.digest = hashlib.sha256(b"identical test sample payload").hexdigest()
    return track


class PcmClockTests(unittest.TestCase):
    def test_coarse_source_and_changed_packet_boundaries(self):
        a = clock_track([1600] * 6, Fraction(1, 1000))
        b = clock_track([1920] * 5, Fraction(1, 10000))
        proof = pcm.compare(a, b)
        self.assertEqual((proof["events"], proof["output_packets"]), (6, 5))
        self.assertEqual(proof["max_time_delta_us"], 333)

    def test_one_sample_clock_jump_with_unchanged_start_and_end(self):
        a = clock_track([1600] * 6)
        b = clock_track([2400] * 4, alter=lambda pos, ts: ts + (pos == 4800))
        with self.assertRaisesRegex(ValueError, "sample 4800"):
            pcm.compare(a, b)

    def test_start_offset_and_nonzero_start(self):
        a = clock_track([1600] * 6, offset=240)
        b = clock_track([2400] * 4, offset=240)
        pcm.compare(a, b)
        b.timestamps[0] += 1
        with self.assertRaisesRegex(ValueError, "starting"):
            pcm.compare(a, b)

    def test_preserved_discontinuity(self):
        jump = lambda pos, ts: ts + (480 if pos >= 4800 else 0)
        pcm.compare(clock_track([800] * 12, alter=jump), clock_track([1200] * 8, alter=jump))

    def test_clock_and_format_evidence(self):
        track = clock_track([400])
        for field, value in (("layout", "other"), ("valid_bits", 16), ("channels", 1), ("rate", 44100)):
            with self.subTest(field=field):
                change = clock_track([400])
                setattr(change, field, value)
                with self.assertRaisesRegex(ValueError, field):
                    pcm.compare(track, change)
        for fields in (dict(pts="N/A", dts="N/A"), dict(size=2399), dict(duration=401), dict(flags="C"),
                       dict(side_data_type="Skip Samples")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                track.add(dict(dict(pts=0, dts=0, size=2400, duration=400), **fields))
        self.assertFalse(pcm.eligible(dict(codec_type="audio", codec_name="pcm_bluray")))

    def test_preserve_trim_and_independent_decode_clock(self):
        def trimmed(packets, skip, discard):
            t = clock_track([])
            for i, n in enumerate(packets):
                t.add(dict(size=n*6, pts=t.samples, dts=t.samples-12, duration=n,
                           side_data_type="Skip Samples", skip_samples=skip if not i else 0,
                           discard_padding=discard if i == len(packets)-1 else 0,
                           skip_reason=0, discard_reason=0))
            return t
        a = trimmed([100, 100], 7, 5)
        b = trimmed([50, 150], 7, 5)
        self.assertEqual(pcm.compare(a,b)["sample_trim_events"], 2)
        with self.assertRaisesRegex(ValueError, "trimming"):
            pcm.compare(a, trimmed([50, 150], 7, 4))
        b.decode_times[-1] += 1
        with self.assertRaisesRegex(ValueError, "timeline"):
            pcm.compare(a, b)
        a = clock_track([])
        for pts, dts in ((0, "N/A"), ("N/A", 100)):
            a.add(dict(size=600, pts=pts, dts=dts, duration=100))
        pcm.compare(a, clock_track([100, 100]))


def installed(name):
    system = shutil.which(name)
    bundled = Path(__file__).resolve().parents[1] / "bin" / (name + ".exe")
    return Path(system) if system else bundled if bundled.is_file() else None


@unittest.skipUnless(installed("ffmpeg") and installed("ffprobe"), "FFmpeg/FFprobe unavailable")
class PcmFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.ff = installed("ffmpeg")
        cls.probe = installed("ffprobe")
        cls.payload = b"".join(value.to_bytes(3, "little") for n in range(9600)
                               for value in ((n * 997) % (1 << 24), (n * 3001 + 17) % (1 << 24)))
        cls.a = cls.make("source", cls.payload, 1600)
        cls.b = cls.make("repacketized", cls.payload, 1920)

    @classmethod
    def make(cls, name, payload, group, jump=False):
        raw = cls.folder / (name + ".raw")
        raw.write_bytes(payload)
        path = cls.folder / (name + ".nut")
        filt = f"asetnsamples=n={group}:p=0"
        if jump:
            filt += ",asetpts=PTS+if(between(N\\,1920\\,5760)\\,1\\,0)"
        subprocess.run([cls.ff, "-v", "error", "-nostdin", "-f", "s24le", "-ar", "48000",
                        "-ac", "2", "-i", raw, "-af", filt, "-c:a", "pcm_s24le", path], check=True)
        return path

    @classmethod
    def info(cls, path):
        return json.loads(subprocess.check_output([cls.probe, "-v", "error", "-show_streams",
                                                   "-of", "json", path]))

    def verify(self, dest, *, prepared=None):
        return auxiliary.verify(self.a, dest, self.info(self.a), self.info(dest), self.folder,
                                self.ff, source_pcm=prepared)["streams"][0]

    def test_native_24bit_data_across_different_packets(self):
        prepared = auxiliary.prepare_pcm(self.a, self.info(self.a), self.ff)
        proof = self.verify(self.b, prepared=prepared)
        self.assertEqual(proof["sha256"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual((proof["events"], proof["output_packets"]), (6, 5))
        self.assertEqual((proof["samples_per_channel"], proof["bits_per_sample"]), (9600, 24))

    def test_changed_lsb_channel_swap_and_truncated_tail(self):
        changed = bytearray(self.payload)
        changed[4800 * 6 + 3] ^= 1
        swapped = b"".join(self.payload[i+3:i+6] + self.payload[i:i+3]
                           for i in range(0, len(self.payload), 6))
        for name, data in (("lsb", changed), ("swap", swapped), ("short", self.payload[:-6])):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "sample content"):
                self.verify(self.make(name, data, 1920))

    def test_single_sample_midstream_clock_jump(self):
        with self.assertRaisesRegex(ValueError, "timeline changed"):
            self.verify(self.make("jump", self.payload, 1920, jump=True))

    def test_real_matroska_discard_padding(self):
        # A four-block PCM Matroska, with DiscardPadding on the last BlockGroup.
        # Construct the fixture directly so this regression requires no extra media library.
        def mkv(name, trim_samples):
            head = element(0x1A45DFA3, element(0x4282, b"matroska") + element(0x4287, 4) + element(0x4285, 2))
            info = element(0x1549A966, element(0x2AD7B1, 1000000) + element(0x4D80, b"test")
                           + element(0x5741, b"test"))
            audio = element(0xE1, element(0xB5, struct.pack(">d", 48000.)) + element(0x9F, 2) + element(0x6264, 24))
            track = element(0xAE, element(0xD7, 1) + element(0x73C5, 1) + element(0x83, 2)
                            + element(0x86, b"A_PCM/INT/LIT") + audio)
            blocks = element(0xE7, 0)
            for i in range(4):
                data = self.payload[i*2880:(i+1)*2880]
                block = element(0xA1, b"\x81" + struct.pack(">hB", i*10, 0) + data)
                if i == 3:
                    ns = round(trim_samples * 1_000_000_000 / 48000)
                    block += element(0x75A2, ns.to_bytes(8, "big", signed=True))
                blocks += element(0xA0, block)
            path = self.folder / (name + ".mkv")
            path.write_bytes(head + element(0x18538067, info + element(0x1654AE6B, track) + element(0x1F43B675, blocks)))
            return path

        a, b, c = mkv("trim-a", 5), mkv("trim-b", 5), mkv("trim-c", 4)
        def check(dest):
            return auxiliary.verify(a, dest, self.info(a), self.info(dest), self.folder, self.ff)["streams"][0]
        self.assertEqual(check(b)["sample_trim_events"], 1)
        with self.assertRaisesRegex(ValueError, "trimming"):
            check(c)

    def test_stale_preparation(self):
        old = auxiliary.prepare_pcm(self.a, self.info(self.a), self.ff)
        with self.assertRaisesRegex(ValueError, "Source changed"):
            self.verify(self.b, prepared=((0, 0, 0, 0), old[1]))

    def test_partial_default_duration_requires_the_terminal_native_simpleblock(self):
        def movie(name, sizes, default_ns=33333333, explicit=False, duplicate=False, duplicate_scale=False):
            head = element(0x1A45DFA3, element(0x4282, b"matroska") + element(0x4287, 4) + element(0x4285, 2))
            scales = (element(0x2AD7B1, 2000000) if duplicate_scale else b"") + element(0x2AD7B1, 1000000)
            info = element(0x1549A966, scales + element(0x4D80, b"test") + element(0x5741, b"test"))
            fmt = element(0xE1, element(0xB5, struct.pack(">d", 48000.)) + element(0x9F, 2) + element(0x6264, 24))
            track = element(0xD7, 1) + element(0x73C5, 1) + element(0x83, 2) + element(0x86, b"A_PCM/INT/LIT") + fmt
            track += element(0x23E383, default_ns) * (2 if duplicate else 1)
            tracks = element(0x1654AE6B, element(0xAE, track))
            blocks = element(0xE7, 0)
            samples = 0
            for n, count in enumerate(sizes):
                pts = round(Fraction(samples,48))
                block = b"\x81" + struct.pack(">hB", pts, 0x80) + self.payload[samples*6:(samples+count)*6]
                if explicit and n == len(sizes)-1:
                    blocks += element(0xA0, element(0xA1, block) + element(0x9B, default_ns//1000000))
                else:
                    blocks += element(0xA3, block)
                samples += count
            path = self.folder / (name + ".mkv")
            path.write_bytes(head + element(0x18538067, info + tracks + element(0x1F43B675, blocks)))
            return path
        def read(path):
            return next(iter(auxiliary.prepare_pcm(path,self.info(path),self.ff)[1].values()))
        good = movie("short-default", [1600,1600,1520])
        track = read(good)
        self.assertEqual(track.inferred_tail, dict(samples=1520, default_ns=33333333, packet_duration_ticks=33))
        self.assertEqual(track.digest, hashlib.sha256(self.payload[:4720*6]).hexdigest())
        alternate = read(movie("short-alternate", [800,800,800,800,800,720],16666667))
        self.assertEqual(alternate.inferred_tail["packet_duration_ticks"], 16)
        self.assertEqual(pcm.compare(track,alternate)["samples_per_channel"], 4720)
        for path in (movie("explicit-block", [1600,1600,1520], explicit=True),
                     movie("interior-short", [1600,1520,1600]),
                     movie("bad-default", [1600,1600,1520], 34000000),
                     movie("duplicate-default", [1600,1600,1520], duplicate=True)):
            with self.subTest(path=path), self.assertRaises(ValueError):
                read(path)
        packets = json.loads(subprocess.check_output([self.probe, "-v","error","-show_packets","-of","json",good]))["packets"]
        args = (good, int(packets[-1]["pos"]), int(packets[-2]["pos"]), 9120, "pcm_s24le")
        stamp = track.timestamps[-1]*track.clock
        with self.assertRaises(ValueError):
            default_duration(*args,1,stamp)
        with self.assertRaises(ValueError):
            default_duration(*args,0,stamp+track.clock)
        broken=self.folder/"truncated-block.mkv"
        broken.write_bytes(good.read_bytes()[:-6])
        with self.assertRaises(ValueError):
            default_duration(broken,*args[1:],0,stamp)
        invalid_scale = movie("duplicate-scale", [1600,1600,1520], duplicate_scale=True)
        header_growth = invalid_scale.stat().st_size - good.stat().st_size
        with self.assertRaisesRegex(ValueError, "TimestampScale"):
            default_duration(invalid_scale,int(packets[-1]["pos"])+header_growth,int(packets[-2]["pos"])+header_growth,
                             9120,"pcm_s24le",0,stamp)


if __name__ == "__main__":
    unittest.main()
