import struct
import unittest

import soft_pgs as p


def block(tag, data=b""):
    return struct.pack(">BH", tag, len(data))+data


def pcs(clear=False):
    canvas = bytes.fromhex("07800438100001")
    return block(22, canvas+(bytes(4) if clear else bytes.fromhex("800000010000000000220033")))


def image(y=235):
    start = block(21, bytes.fromhex("000000800000080002000101"))
    finish = block(21, bytes.fromhex("00000040010000"))
    pal = block(20, bytes([0,0,0,240,128,128,0, 1,y,129,127,200, 2,71,128,128,255]))
    return pcs()+pal+start+finish+block(128)


clear = pcs(True)+block(128)


def native_sup(y=235):
    # Fractional milliseconds, nonzero DTS and nonmonotone intra-set PTS.
    segments = list(p._split(image(y)+clear))
    times = [90004, 89950, 89835, 89836, 90004, 153016, 153015]
    return b"".join(struct.pack(">2sII", b"PG", pts, pts-1200)+segment
                    for pts, (_, segment) in zip(times, segments))


def read_sup(blob):
    offset = 0
    while offset < len(blob):
        magic, pts, dts, tag, size = struct.unpack_from(">2sIIBH", blob, offset)
        end = offset+13+size
        if magic!=b"PG" or pts%90 or dts or end>len(blob):
            raise ValueError("invalid SUP header")
        yield pts//90,tag,blob[offset+10:end]
        offset = end


class TestPGS(unittest.TestCase):
    def test_native_sup_preserves_timing_objects_alpha_and_chroma(self):
        original = native_sup()
        output, stats = p.dim_sup(original)
        self.assertEqual(output, native_sup(164))
        self.assertEqual(stats["changed_entries"], 1)
        self.assertEqual(stats["object_segments"], 2)
        self.assertEqual(stats["synthetic_clears"], 0)
        repeated, verified = p.dim_sup(output)
        self.assertEqual(repeated, output)
        self.assertEqual(verified["changed_entries"], 0)
        self.assertEqual(stats["object_sha256"], verified["object_sha256"])

    def test_native_sup_rejects_bad_headers_lengths_and_sequence(self):
        blob = native_sup()
        for broken in [b"", b"XX"+blob[2:], blob[:-1], blob[:-13], blob+b"X",
                       blob[:11]+b"\xff\xff"+blob[13:],
                       blob.replace(struct.pack(">I", 153016), struct.pack(">I", 90003)),
                       blob.replace(bytes.fromhex("0000080002"), bytes.fromhex("0001000002"))]:
            with self.assertRaises(ValueError):
                p.dim_sup(broken)

    def test_preserve_all_other_bytes(self):
        seq = [(245,None,image()),(712,0,clear)]
        out, stats = p.make_sup(iter(seq))
        self.assertEqual(p.verify_sup(seq,out),stats)
        tags = list(read_sup(out))
        self.assertEqual([u[0] for u in tags],[245]*5+[712]*2)
        self.assertEqual(b"".join(u[2] for u in tags), image(164)+clear)
        self.assertEqual(stats["changed_entries"],1)
        self.assertEqual(stats["synthetic_clears"],0)
        self.assertEqual(stats["object_segments"],2)

    def test_dark_and_repeat(self):
        for original in [101,139,166,167,188,235,255]:
            blob, stats = p.make_sup([(0,0,image(original)), (100,0,clear)])
            if original<=166:
                self.assertEqual(stats["changed_entries"],0)
            self.assertLessEqual(stats["max_y_after"],166)
            rebuilt = [(ms,None,raw) for ms,_,raw in read_sup(blob)]
            self.assertEqual(p.make_sup(rebuilt)[0],blob)

    def test_matroska_duration(self):
        seq = [(0,1500,image()),(1700,200,image()),(1900,0,clear)]
        blob, stats = p.make_sup(seq)
        self.assertEqual(stats["synthetic_clears"],1)
        self.assertEqual([ms for ms,t,r in read_sup(blob) if t==22],[0,1500,1700,1900])
        self.assertEqual(p.make_sup([(77,500,image())])[1]["last_ms"],577)
        self.assertEqual(p.make_sup([(77,500,image()),(603,None,clear)])[1]["last_ms"],603)

    def test_multi_object_and_fragments(self):
        bitmap = image()
        obj = bitmap[bitmap.index(bytes.fromhex("15000c")):-3]
        multi = bitmap[:13]+bytes([2])+bitmap[14:22]+bytes.fromhex("0001004000330033")+bitmap[22:-3]+obj.replace(
            bytes.fromhex("00000080"),bytes.fromhex("00010080")).replace(
            bytes.fromhex("00000040"),bytes.fromhex("00010040"))+block(128)
        multi = multi[:2]+bytes([27])+multi[3:]
        blob,stats = p.make_sup([(500,0,multi),(900,0,clear)])
        self.assertEqual(stats["object_segments"],4)
        self.assertEqual([v for _,tag,v in read_sup(blob) if tag==21],
                         [bytes(raw) for tag,raw in p._split(multi) if tag==21])

    def test_reject_damage(self):
        for data in [image()[:-1],image()[:-3],image()[:-10]+block(128),image()+b"A",
                     image().replace(bytes.fromhex("0000080002"), bytes.fromhex("0001000002")),
                     pcs()+block(20,b"bad")+block(128)]:
            with self.assertRaises(ValueError):
                p.make_sup([(1000,0,data)])
        for seq in [[],[(-1,0,image())],[(500,-1,image())],[(250,0,image()),(200,0,clear)]]:
            with self.assertRaises(ValueError):
                p.make_sup(seq)

    def test_corruption_after_export(self):
        seq = [(10,100,image())]
        blob = p.make_sup(seq)[0]
        for at in [0,5,12,33,54,89,len(blob)-1]:
            changed = bytearray(blob)
            changed[at] ^= 1
            with self.assertRaises(ValueError):
                p.verify_sup(seq,changed)
