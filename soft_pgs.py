"""Dim Matroska HDMV PGS or standalone SUP. Only visible PDS Y values change."""
from collections import Counter
from hashlib import sha256
from struct import Struct

_HEADER = Struct(">2sII")
_SEG = Struct(">BH")
_MAX_MS = (2**32 - 1)//90
_KNEE = 120
_CEILING = 164


def _need(ok, message):
    if not ok:
        raise ValueError("PGS: " + message)


def _level(y):
    if y <= _KNEE:
        return y
    return _KNEE + ((min(y, 235)-_KNEE)*(_CEILING-_KNEE)+57)//(235-_KNEE)


def _split(buf):
    pos = 0
    while pos < len(buf):
        _need(pos + 3 <= len(buf), "truncated segment header")
        typ, size = _SEG.unpack_from(buf, pos)
        end = pos + 3 + size
        _need(end <= len(buf), "truncated segment")
        yield typ, buf[pos:end]
        pos = end


def _check_pcs(body):
    _need(len(body) >= 11 and int.from_bytes(body[:2],"big") and
          int.from_bytes(body[2:4],"big"), "invalid presentation canvas")
    pos = 11
    for _ in range(body[10]):
        _need(pos+8 <= len(body), "truncated composition object")
        pos += 16 if body[pos+3] & 0x80 else 8
    _need(pos == len(body), "invalid composition object count")


def _sets(packets):
    group, objects = [], {}
    last = -1
    for ms, duration, payload in packets:
        _need(type(ms) is int and last <= ms <= _MAX_MS and ms >= 0, "invalid or decreasing PTS")
        _need(duration is None or (type(duration) is int and duration >= 0 and
              ms+duration <= _MAX_MS), "invalid duration")
        _need(isinstance(payload, (bytes, bytearray, memoryview)) and len(payload), "empty payload")
        last = ms
        for typ, segment in _split(memoryview(payload)):
            body = segment[3:]
            if typ == 0x16:
                _need(not group, "next presentation before END")
                _check_pcs(body)
                start, length = ms, duration or 0
            else:
                _need(group, "missing presentation")
                if typ == 0x17:
                    _need(len(body) and len(body)==1+body[0]*9, "invalid windows")
                elif typ == 0x14:
                    _need(len(body)>=2 and (len(body)-2)%5==0, "invalid palette")
                elif typ == 0x15:
                    _need(len(body)>=4, "truncated object")
                    key = bytes(body[:3])
                    if body[3] & 0x80:
                        _need(len(body)>=11 and key not in objects, "invalid object start")
                        declared = int.from_bytes(body[4:7], "big")
                        _need(declared>4 and int.from_bytes(body[7:9],"big") and
                              int.from_bytes(body[9:11],"big"), "invalid object dimensions")
                        objects[key] = declared - (len(body)-7)
                    else:
                        _need(key in objects, "missing object start")
                        objects[key] -= len(body)-4
                    _need(objects[key]>=0, "oversized object")
                    if body[3] & 0x40:
                        _need(objects.pop(key)==0, "incomplete object")
                elif typ == 0x80:
                    _need(not body and not objects, "invalid END or missing object fragments")
                else:
                    raise ValueError(f"PGS: unsupported segment {typ:02x}")
            group.append((ms, typ, segment))
            if typ == 0x80:
                yield start, length, group
                group = []
    _need(not group and not objects, "missing END")


def _segments(packets):
    # PGS usually carries explicit 0-object presentation / END commands. A few
    # Matroska tracks instead rely on BlockDuration. SUP has no BlockDuration.
    pending = None
    for start, length, group in _sets(packets):
        pcs = group[0][2][3:]
        if pending is not None and pending[0] < start:
            # An explicit earlier/later CLEAR wins over a redundant duration.
            if pcs[10] != 0:
                yield from _clear(*pending)
        for ms, typ, segment in group:
            yield ms, typ, segment, False
        pending = None
        if pcs[10] and length > 0:
            _need(start + length >= group[-1][0], "duration ends before END")
            pending = start+length, pcs
    if pending is not None:
        yield from _clear(*pending)


def _clear(at, pcs):
    number = (int.from_bytes(pcs[5:7], "big")+1) & 65535
    data = bytes(pcs[:5])+number.to_bytes(2,"big")+bytes((0,0,pcs[9],0))
    yield at, 0x16, _SEG.pack(0x16,11)+data, True
    yield at, 0x80, _SEG.pack(0x80,0), True


def _palettes(segment):
    for delta in range(6, len(segment), 5):  # [index, Y, Cr, Cb, alpha]
        if segment[delta+3]:
            yield delta, segment[delta]


def _rewrite(packets, given=None, *, source=None):
    # Track-wide decision avoids changing an already dimmed track on repeat.
    hist = Counter()
    for _, typ, segment, _ in _segments(packets):
        if typ == 0x14:
            hist.update(y for _,y in _palettes(segment))
    _need(hist, "no visible palette entries")
    peak = max(hist)
    table = [_level(y) if peak>166 else y for y in range(256)]
    output = bytearray() if given is None else memoryview(given)
    pos = 0
    digest = sha256()
    stats = dict(max_y_before=peak, max_y_after=table[peak], display_sets=0, clear_sets=0,
                 synthetic_clears=0, first_ms=None, last_ms=None, segments=0, palettes=0,
                 visible_entries=sum(hist.values()), object_segments=0,
                 changed_entries=sum(n for y,n in hist.items() if table[y]!=y))
    for ms, typ, segment, synthetic in _segments(packets):
        if stats["first_ms"] is None:
            stats["first_ms"] = ms
        stats["last_ms"] = ms
        stats["segments"] += 1
        if typ == 0x16:
            if segment[13]:
                stats["display_sets"] += 1
            else:
                stats["clear_sets"] += 1
                stats["synthetic_clears"] += int(synthetic)
        elif typ == 0x15:
            stats["object_segments"] += 1
            digest.update(segment)
        elif typ == 0x14:
            stats["palettes"] += 1
            segment = bytearray(segment)
            for delta,y in _palettes(segment):
                segment[delta] = table[y]
        # Preserve the complete native 90 kHz PTS/DTS pair for existing SUP.
        header = source[pos:pos+10] if source is not None else _HEADER.pack(b"PG", ms*90, 0)
        if given is None:
            output.extend(header)
            output.extend(segment)
        else:
            _need(output[pos:pos+10] == header and
                  output[pos+10:pos+10+len(segment)] == segment, "unverified SUP data")
        pos += 10+len(segment)
    _need(pos == len(output), "unexpected SUP length")
    _need(stats["display_sets"] and stats["object_segments"], "no displayed objects")
    stats["object_sha256"] = digest.hexdigest()
    return (bytes(output) if given is None else None), stats


def make_sup(packets):
    """Convert iterable of (pts_ms, duration_ms | None, raw_matroska_pgs) to (bytes, stats)."""
    return _rewrite(list(packets))


def verify_sup(packets, output_bytes):
    """Read back the SUP and require every PTS, object and non-Y byte to match."""
    return _rewrite(list(packets), output_bytes)[1]


def _sup_packets(source):
    pos = 0
    presentation = -1
    while pos < len(source):
        _need(pos + 13 <= len(source), "truncated SUP header")
        magic, pts, _ = _HEADER.unpack_from(source, pos)
        _need(magic == b"PG", "invalid SUP signature")
        typ, size = _SEG.unpack_from(source, pos + 10)
        end = pos + 13 + size
        _need(end <= len(source), "truncated SUP segment")
        # WDS, PDS and ODS may carry earlier timestamps within a display set.
        # Only the PCS determines the presentation order. This millisecond
        # value is used for validation and statistics, never for serialization.
        if typ == 0x16:
            _need(pts >= presentation, "decreasing presentation timestamp")
            presentation = pts
        _need(presentation >= 0, "missing presentation")
        yield presentation // 90, None, source[pos+10:end]
        pos = end


def dim_sup(data: bytes):
    """Return a verified standalone SUP and stats without changing segment timing."""
    _need(isinstance(data, bytes) and data, "empty or invalid SUP")
    source = memoryview(data)
    packets = list(_sup_packets(source))
    output, stats = _rewrite(packets, source=source)
    _need(len(output) == len(source), "SUP segment layout changed")
    _rewrite(packets, output, source=source)
    return output, stats
