"""Profile 7 hashing must preserve Annex B boundaries across arbitrary reads."""
import io
from pathlib import Path
import random
import re
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import profile7


SAMPLE = (b"\x00\x00\x00\x01\x40\x01\x07\x00\x00\x01\x4e\x01\x39"
          b"\x00\x00\x00\x01\x02\x01\x80\x81\x00\x00\x03\x01\x00\x00\x00"
          b"\x00\x00\x01\x7c\x01\x04\x00\x00\x01\x02\x01\x80\x09\0\0")


class Chunks(io.BytesIO):
    def __init__(self, data, limits):
        super().__init__(data)
        self.limits = iter(limits)

    def read(self, n):
        return super().read(min(n, next(self.limits, n)))


class SignatureIOTests(unittest.TestCase):
    def test_every_seam_and_retained_callback_bytes(self):
        # Signatures of the same coded sequence before the streaming optimization.
        expected = ("ed4a59dbff79ec71ba3b41c2fb6b32196b32bde14c3340106797cfe504966343",
                    "c253d46f8f20aff28667efb55219c727d924b87aaa798b484655143bb27d13fb")
        units = [u.rstrip(b"\0") for u in re.split(b"\0\0\0?\1", SAMPLE) if u]
        for seam in range(1, len(SAMPLE)):
            for ignore in (False, True):
                for inspect in (False, True):
                    recorded = []
                    def record(kind, data):
                        self.assertIs(type(data), bytes)
                        recorded.append((kind, data))
                    with patch.object(Path, "open", return_value=Chunks(SAMPLE, [seam])):
                        result = profile7.signature("layer.hevc", None, ignore_rpu=ignore,
                                                    inspect_unit=record if inspect else None)
                    self.assertEqual(result, (2, expected[ignore]))
                    if inspect:
                        self.assertEqual(recorded, [(u[0] >> 1, u) for u in units])

    def test_randomized_short_reads_match_original_annex_b_split(self):
        rng = random.Random(199)
        for _ in range(125):
            data = rng.randbytes(rng.randrange(6)) + b"".join(
                b"\0" * rng.randint(2, 7) + b"\1" + rng.randbytes(rng.randrange(30))
                for _ in range(25))
            expected = [u.rstrip(b"\0") for u in re.split(b"\0\0\0?\1", data)]
            reader = Chunks(data, (rng.randint(1, 9) for _ in range(len(data))))
            actual = [bytes(u).rstrip(b"\0") for u in profile7._signature_units(reader, None, None, None)]
            self.assertEqual(actual, expected)

    def test_bound_and_cancellation_on_partial_unit(self):
        self.assertEqual(profile7._MAX_SIGNATURE_PENDING, 128 * 1024 * 1024)
        with patch.object(profile7, "_MAX_SIGNATURE_PENDING", 8):
            with self.assertRaisesRegex(ValueError, "NAL"):
                list(profile7._signature_units(Chunks(b"x"*9, [8]), None, None, None))
            units = profile7._signature_units(Chunks(b"x"*8, [4]), None, None, None)
            self.assertEqual([bytes(u) for u in units], [b"x"*8])
        cancel = threading.Event()
        with self.assertRaises(InterruptedError):
            list(profile7._signature_units(Chunks(SAMPLE, [2]), cancel, len(SAMPLE),
                                           lambda *_: cancel.set()))
