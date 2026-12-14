import struct
import unittest

from soft_text import make_ass, soften_ass, _decode, HEADER


def lines(data):
    return [line.split(",", 9) for line in _decode(data).splitlines()
            if line.lower().startswith("dialogue:")]


class SoftTests(unittest.TestCase):
    def test_srt_bilingual(self):
        packet = "你好，朋友\n<i>Hi,</i> &amp; <font color='#ff0000'>hello</font>"
        buf, stats = make_ass([(319, 2832, packet.encode())], "srt")
        row, = lines(buf)
        self.assertEqual(row[1:3], ["0:00:00.32", "0:00:03.15"])
        self.assertEqual(stats["events"], 1)
        self.assertIn(r"你好，朋友\N{\i1}Hi,{\i0} & {\1c&H0000AC&}hello{\1c}", row[-1])
        self.assertIn("&H00A6AAAC", _decode(buf))
        self.assertIn("WrapStyle: 0", _decode(buf))

    def test_ssa_layers_and_order(self):
        pkts = [(1100, 600, b"5,2,Default,B,5,6,7,,abc,def"),
                (2150, 490, br"1,1,Default,A,1,2,3,,{\pos(15,85)\c&HFFFFFF&\t(0,100,\1c&H000000&)}X")]
        buf, stats = make_ass(pkts, "ssa", HEADER + "\n[Aegisub Extradata]\nData: 1,hi")
        self.assertEqual(stats["first_ms"], 1100)
        self.assertEqual(stats["max_end_ms"], 2640)
        a, b = lines(buf)
        self.assertIn(r"\pos(15,85)\c&HA6AAAC&\t(0,100,\1c&H000000&)", a[-1])
        self.assertEqual(a[-6:-1], ["A", "1", "2", "3", ""])
        self.assertEqual(b[-1], "abc,def")

    def test_mov_text(self):
        code = "中Z".encode()
        data = struct.pack(">H",len(code))+code+struct.pack(">I4sHHHH6B", 22, b"styl", 1, 1, 2, 0, 2, 22,
                                                           255, 255, 255, 255)
        buf, stats = make_ass([(0, 20, b"\0\0"), (20, 400, data)], "mov_text")
        self.assertEqual(stats["empty"], 1)
        self.assertIn(r"中{\i1\1c&HA6AAAC&\1a&H00&}Z{\r}", lines(buf)[0][-1])

    def test_file_and_idempotence(self):
        base = (HEADER.replace("&H00FFFFFF", "&H70FFFFFF")
                + "\nDialogue: 0,0:02:10.20,0:02:13.80,Default,A,0,0,0,,"
                + r"{\alpha&H60&\bord0\c&H504040&\p1}m 10 10 l 20 20")
        buf, stats = soften_ass(base.encode("utf16"))
        self.assertEqual(lines(buf), lines(base.encode()))
        self.assertIn("&H70A6AAAC", _decode(buf))
        self.assertEqual(buf, soften_ass(buf)[0])

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            make_ass([(100, 20, b"\0\x10A")], "mov_text")
        with self.assertRaises(ValueError):
            make_ass([(100, 20, b"?")], "pgssub")
        with self.assertRaises(ValueError):
            soften_ass(HEADER.encode())

    def test_inferred(self):
        buf, stats = make_ass([(0, None, b"A"), (350, None, b"B")], "srt")
        self.assertEqual(stats["inferred_durations"], 2)
        self.assertEqual(lines(buf)[0][2], "0:00:00.35")
