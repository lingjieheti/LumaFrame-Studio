"""Read subtitle packets from a completed Matroska export without decoding A/V."""
from pathlib import Path
from tempfile import TemporaryDirectory
import zlib

import engine


_SEGMENT, _SEEK, _INFO, _TRACKS = 0x18538067, 0x114D9B74, 0x1549A966, 0x1654AE6B
_CUES, _CLUSTER = 0x1C53BB6B, 0x1F43B675
_CODECS = {
    "ass": (b"S_TEXT/ASS", b"S_TEXT/SSA"),
    "ssa": (b"S_TEXT/SSA", b"S_TEXT/ASS"),
    "subrip": (b"S_TEXT/UTF8",),
    "hdmv_pgs_subtitle": (b"S_HDMV/PGS",),
}
_MAX_PACKET = 8 << 20


class _Invalid(ValueError):
    """The index cannot prove a complete and correctly timed extraction."""


def _require(condition):
    if not condition:
        raise _Invalid("MKV 字幕索引、轨道或时间信息不完整。")


def _uint(data):
    _require(0 < len(data) <= 8)
    return int.from_bytes(data, "big")


def _vint(data, pos, *, key=False):
    _require(pos < len(data))
    width = 9 - data[pos].bit_length()
    _require(width <= (4 if key else 8) and pos + width <= len(data))
    value = _uint(data[pos:pos + width])
    return (value if key else value ^ (1 << (7 * width))), pos + width


def _header(data, pos):
    key, start = _vint(data, pos, key=True)
    length, start = _vint(data, start)
    return key, start, start + length


def _elements(data):
    pos = 0
    while pos < len(data):
        key, start, pos = _header(data, pos)
        _require(pos <= len(data))
        yield key, data[start:pos]


def _at(file, pos, limit):
    _require(0 <= pos < limit)
    file.seek(pos)
    key, start, end = _header(file.read(12), 0)
    _require(pos + end <= limit)
    return key, pos + start, pos + end


def _read(file, start, end, maximum):
    _require(0 <= end - start <= maximum)
    file.seek(start)
    data = file.read(end - start)
    _require(len(data) == end - start)
    return data


def _tables(file, sparse):
    size = file.seek(0, 2)
    key, _, pos = _at(file, 0, size)
    _require(key == 0x1A45DFA3)
    key, base, limit = _at(file, pos, size)
    _require(key == _SEGMENT)
    pos = base
    entries = {}
    while pos < limit:
        key, start, end = _at(file, pos, limit)
        if key == _CLUSTER:
            break
        if key == _SEEK:
            for tag, data in _elements(_read(file, start, end, 1 << 20)):
                if tag == 0x4DBB:
                    fields = dict(_elements(data))
                    entries[_uint(fields[0x53AB])] = base + _uint(fields[0x53AC])
        entries[key] = pos
        pos = end

    def table(tag, maximum):
        actual, start, end = _at(file, entries[tag], limit)
        _require(actual == tag)
        return _read(file, start, end, maximum)

    info = dict(_elements(table(_INFO, 4 << 20)))
    scale = _uint(info[0x2AD7B1]) if 0x2AD7B1 in info else 1000000
    _require(scale > 0)
    tracks = [dict(_elements(d)) for tag, d in _elements(table(_TRACKS, 16 << 20)) if tag == 0xAE]
    cues = table(_CUES, 128 << 20) if sparse else None
    return base, pos, limit, scale, tracks, cues


def _references(data, number, base):
    seen = set()
    for key, point in _elements(data):
        if key != 0xBB:
            continue
        fields = list(_elements(point))
        timestamp = _uint(dict(fields)[0xB3])
        for tag, value in fields:
            if tag != 0xB7:
                continue
            ref = dict(_elements(value))
            if _uint(ref[0xF7]) != number:
                continue
            pos, offset = base + _uint(ref[0xF1]), _uint(ref[0xF0])
            _require((pos, offset) not in seen)
            seen.add((pos, offset))
            yield pos, offset, timestamp, _uint(ref[0xB2]) if 0xB2 in ref else None


def _cluster(file, pos, limit):
    key, start, end = _at(file, pos, limit)
    _require(key == _CLUSTER)
    cursor = start
    while cursor < end:
        tag, a, cursor = _at(file, cursor, end)
        if tag == 0xE7:
            return start, end, _uint(_read(file, a, cursor, 8))
        _require(tag in (0xEC, 0xBF))
    raise _Invalid("MKV 字幕簇缺少时间戳。")


def _blocks(file, base, pos, limit, cues, number, cancel):
    if cues is not None:
        # CueRelativePosition is relative to the cluster payload, not its ID.
        previous = None
        for cluster, offset, pts, duration in _references(cues, number, base):
            engine._check_cancel(cancel)
            if cluster != previous:
                start, end, time = _cluster(file, cluster, limit)
                previous = cluster
            yield _at(file, start + offset, end), time, pts, duration
    else:
        # Sequential reads only apply to the small, subtitle-only fallback.
        while pos < limit:
            engine._check_cancel(cancel)
            key, _, end = _at(file, pos, limit)
            if key == _CLUSTER:
                cursor, _, time = _cluster(file, pos, limit)
                while cursor < end:
                    element = _at(file, cursor, end)
                    if element[0] in (0xA0, 0xA3):
                        yield element, time, None, None
                    cursor = element[2]
            pos = end


def _stat(stream, name):
    tags = stream.get("tags", {})
    value = tags.get(name, tags.get(name + "-eng"))
    return int(value) if str(value).isdigit() else None


def _extract(file, stream, cancel, *, sparse):
    base, pos, limit, scale, tracks, cues = _tables(file, sparse)
    # ffprobe indexes streams by their order in Tracks. Block and Cue IDs use
    # TrackNumber instead, which need not be consecutive or start at one.
    if sparse:
        track = tracks[stream["index"]]
        tags = stream.get("tags", {})
        if "title" in tags:
            _require(track.get(0x536E, b"").decode("utf-8") == tags["title"])
        if "language" in tags:
            _require(track.get(0x22B59C, b"eng").decode("ascii") == tags["language"])
        if "extradata_size" in stream:
            _require(len(track.get(0x63A2, b"")) == stream["extradata_size"])
    else:
        _require(len(tracks) == 1)
        track = tracks[0]
    number = _uint(track[0xD7])
    _require(number > 0 and sum(_uint(t[0xD7]) == number for t in tracks) == 1)
    _require(_uint(track[0x83]) == 17 and track[0x86] in _CODECS[stream["codec_name"]])
    _require(not _uint(track.get(0x56AA, b"\0")) and 0x23314F not in track and 0x537F not in track)
    compression = track.get(0x6D80)
    _require(compression in (None, bytes.fromhex("624083503480")))  # MKVToolNix zlib
    header = track.get(0x63A2, b"").decode("utf-8-sig")
    frames, size = _stat(stream, "NUMBER_OF_FRAMES"), _stat(stream, "NUMBER_OF_BYTES")
    if sparse:
        _require(frames or size)  # Cues alone may describe only a subset.
    packets = []
    total = 0

    def ms(ticks):
        return (ticks * scale + 500000) // 1000000

    for (key, start, end), time, cue_pts, duration in _blocks(file, base, pos, limit, cues, number, cancel):
        engine._check_cancel(cancel)
        _require(key in (0xA0, 0xA3))
        data = _read(file, start, end, _MAX_PACKET)
        if key == 0xA0:
            fields = dict(_elements(data))
            _require(0x75A1 not in fields and 0xA4 not in fields)
            data = fields[0xA1]
            if 0x9B in fields:
                length = _uint(fields[0x9B])
                _require(duration in (None, length))
                duration = length
        ident, i = _vint(data, 0)
        _require(ident == number and len(data) >= i + 3 and not data[i + 2] & 6)
        pts = time + int.from_bytes(data[i:i + 2], "big", signed=True)
        _require(cue_pts in (None, pts))
        payload = data[i + 3:]
        if compression:
            decoder = zlib.decompressobj()
            payload = decoder.decompress(payload, _MAX_PACKET)
            _require(decoder.eof and not decoder.unused_data)
        total += len(payload)
        _require(total <= 512 << 20 and len(packets) < 500000)
        packets.append((ms(pts), ms(duration) if duration is not None else None, payload))
    _require(packets and frames in (None, len(packets)) and size in (None, total))
    return packets, header


def packets(path: Path, stream: dict, *, cancel=None):
    """Return [(absolute PTS in ms, duration in ms or None, raw bytes)], ASS header."""
    engine._check_cancel(cancel)
    _require(stream.get("codec_name") in _CODECS and stream.get("codec_type", "subtitle") == "subtitle")
    _require(type(stream.get("index")) is int and stream["index"] >= 0)
    try:
        with Path(path).open("rb") as file:
            return _extract(file, stream, cancel, sparse=True)
    except (ValueError, KeyError, IndexError, zlib.error):
        pass

    engine._check_cancel(cancel)
    with TemporaryDirectory(prefix="lumaframe-sub-") as tmp:
        dest = Path(tmp) / "track.mks"
        engine._Runner(cancel)([
            engine._tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-copyts",
            "-i", path, "-map", f"0:{stream['index']}", "-c:s", "copy",
            "-map_metadata", "-1", "-map_chapters", "-1", "-avoid_negative_ts", "disabled",
            "-f", "matroska", dest,
        ], collect=False)
        try:
            with dest.open("rb") as file:
                return _extract(file, stream, cancel, sparse=False)
        except (KeyError, IndexError, zlib.error) as exc:
            raise _Invalid("无法校验导出的单轨字幕。") from exc
