"""Replace a Matroska HEVC packet payload while retaining every original Block timestamp.

The source is the known, complete single-video MKV created by this queue. Unknown
cluster sizes, laced video, unknown cue references and unusual layouts fail closed.
Payload memory is bounded by a single cluster, including the staged HEVC stream.
"""
from io import BytesIO
from .telemetry import report


SEG, CL, TRACKS, CUES, SEEKHEAD = 0x18538067, 0x1F43B675, 0x1654AE6B, 0x1C53BB6B, 0x114D9B74
SIMPLE, GROUP, BLOCK = 0xA3, 0xA0, 0xA1


def need(ok, message):
    if not ok:
        raise ValueError(message)


def vint(stream, mask):
    lead = stream.read(1)
    need(lead and lead[0], "Invalid EBML VINT")
    width = 9 - lead[0].bit_length()
    value = stream.read(width - 1)
    need(len(value) == width - 1, "Truncated EBML VINT")
    first = lead[0] & (255 >> width) if mask else lead[0]
    return int.from_bytes(bytes([first]) + value, "big"), width


def elems(stream, start, end):
    pos = start
    while pos < end:
        stream.seek(pos)
        typ, _ = vint(stream, False)
        size, width = vint(stream, True)
        data = stream.tell()
        if size == (1 << (7 * width)) - 1:
            need(typ == SEG, "Unsupported open-ended EBML element")
            size = end - data
        need(data + size <= end, "EBML element exceeds its parent")
        yield typ, pos, data, size
        pos = data + size


def width_bytes(number):
    return number.to_bytes(max(1, (number.bit_length() + 7) // 8), "big")


def width_size(size, width=None):
    if width is None:
        width = next(k for k in range(1, 9) if size < (1 << (7*k)) - 1)
    return ((1 << (7*width)) | size).to_bytes(width, "big")


def entry(typ, data):
    return width_bytes(typ) + width_size(len(data)) + data


def items(buf):
    for typ, pos, data, size in elems(BytesIO(buf), 0, len(buf)):
        yield typ, pos, buf[data:data+size]


def whole(stream, data, size):
    stream.seek(data)
    buf = stream.read(size)
    need(len(buf) == size, "Truncated Matroska payload")
    return buf


def num(value):
    return int.from_bytes(value, "big")


def split_block(block):
    hdr = BytesIO(block)
    track, _ = vint(hdr, True)
    offset = hdr.tell() + 3
    need(len(block) >= offset, "Malformed Matroska block")
    return track, offset


def video_track(tracks):
    for typ, _, data in items(tracks):
        if typ == 0xAE:
            ts = {k:v for k, _, v in items(data)}
            if num(ts[0x83]) == 1:
                need(ts[0x86] == b"V_MPEGH/ISO/HEVC", "Expected an HEVC video track")
                return num(ts[0xD7]), data
    raise ValueError("Missing video track")


def nal_length_width(video):
    private = next(value for tag, _, value in items(video) if tag == 0x63A2)
    need(len(private) >= 23 and private[0] == 1, "Invalid HEVC configuration record")
    return (private[21] & 3) + 1


def base_slices(packet, width):
    offset = 0
    slices = []
    while offset < len(packet):
        length = num(packet[offset:offset + width])
        offset += width
        need(length >= 2 and offset + length <= len(packet), "Invalid HEVC NAL length")
        kind = (packet[offset] >> 1) & 63
        layer = ((packet[offset] & 1) << 5) | (packet[offset + 1] >> 3)
        if kind <= 31 and layer == 0:
            slices.append(packet[offset:offset + length])
        offset += length
    need(slices, "A video access unit has no base-layer slices")
    return slices


def layout(stream, length):
    roots = list(elems(stream, 0, length))
    segments = [r for r in roots if r[0] == SEG]
    need(len(segments) == 1, "Expected exactly one segment")
    _, begin, data, size = segments[0]
    return begin, data, list(elems(stream, data, data+size))


def trackhead(stream, level):
    _, _, data, size = next(e for e in level if e[0] == TRACKS)
    return whole(stream, data, size)


def packets(stream, level, video):
    for typ, _, data, size in level:
        if typ != CL:
            continue
        for k, _, val in items(whole(stream, data, size)):
            if k == GROUP:
                val = next(v for tag, _, v in items(val) if tag == BLOCK)
            elif k != SIMPLE:
                continue
            n, offset = split_block(val)
            if n == video:
                need(not val[offset-1] & 6, "Laced video is unsupported")
                yield val[offset:]


def swap_tracks(original, new):
    track_id, old = video_track(original)
    _, new_info = video_track(new)
    # A controlled base contains only the codec private data and optional DV
    # additions. Other track-specific additions would require separate mapping.
    fields = {0x63A2, 0x55EE, 0x41E4}
    need(all(t != 0xBF for t, _, _ in items(original)), "Unsupported Tracks CRC")
    def mappings(entry_data):
        for k, _, val in items(entry_data):
            need(k != 0xBF, "Unsupported video TrackEntry CRC")
            if k == 0x41E4:
                t = dict((tag,b) for tag,_,b in items(val)).get(0x41E7,b"")
                need(t in (b"dvcC", b"dvvC", b"dvwC", b"hvcE"), "Unsupported video addition mapping")
    mappings(old)
    mappings(new_info)
    copy = b"".join(entry(k,v) for k,_,v in items(old) if k not in fields)
    copy += b"".join(entry(k,v) for k,_,v in items(new_info) if k in fields)
    return track_id, b"".join(entry(k,copy if k == 0xAE and val == old else val)
                               for k,_,val in items(original))


def seek_index(entries):
    return entry(SEEKHEAD,b"".join(entry(0x4DBB,entry(0x53AB,width_bytes(tag))+
                           entry(0x53AC,width_bytes(pos))) for tag,pos in entries))


def cue_entries(buf):
    for k,_,value in items(buf):
        need(k != 0xBF, "Unsupported Cues CRC")
        if k != 0xBB:
            continue
        for key,_,track in items(value):
            need(key != 0xBF, "Unsupported CuePoint CRC")
            if key == 0xB7:
                props = {t:num(b) for t,_,b in items(track)}
                need(0xBF not in props, "Unsupported CueTrackPositions CRC")
                need(0xDB not in props and not props.get(0xEA), "Unsupported cue reference/codec state")
                yield props[0xF1], props.get(0xF0)


def lifted_cues(buf, new_clusters, new_blocks):
    def positions(value):
        fields = list(items(value))
        old = num(next(b for k,_,b in fields if k == 0xF1))
        result = []
        for k,_,v in fields:
            if k == 0xF1:
                v = width_bytes(new_clusters[old])
            elif k == 0xF0:
                v = width_bytes(new_blocks[(old,num(v))])
            result.append(entry(k,v))
        return b"".join(result)
    def transform(pt):
        return b"".join(entry(k,positions(b) if k == 0xB7 else b) for k,_,b in items(pt))
    return b"".join(entry(k,transform(b) if k == 0xBB else b) for k,_,b in items(buf))


def lift(source, shell, output):
    with source.open("rb") as src, shell.open("rb") as stream, output.open("xb") as out:
        source_bytes = source.stat().st_size
        head, origin, level = layout(src, source_bytes)
        _, _, raw_level = layout(stream, shell.stat().st_size)
        raw_tracks = trackhead(stream, raw_level)
        original_tracks = trackhead(src, level)
        video, new_tracks = swap_tracks(original_tracks, raw_tracks)
        raw_id, raw_entry = video_track(raw_tracks)
        original_width = nal_length_width(video_track(original_tracks)[1])
        new_width = nal_length_width(raw_entry)
        raw = packets(stream, raw_level, raw_id)
        cues = next((whole(src,d,n) for k,_,d,n in level if k == CUES), None)
        targets = set(cue_entries(cues)) if cues else set()
        out.write(whole(src,0,head))
        out.write(width_bytes(SEG))
        size_offset = out.tell()
        out.write(width_size(0,8))
        start = out.tell()
        reserve = 4096
        out.write(b"\0"*reserve)
        seek, clusters, blocks = [], {}, {}
        frames = 0

        def replace(b):
            nonlocal frames
            track, offset = split_block(b)
            if track != video:
                return b
            need(not b[offset-1] & 6, "Source video is laced")
            frame = next(raw,None)
            need(frame is not None, "Too few P7 access units")
            need(base_slices(b[offset:], original_width) == base_slices(frame, new_width),
                 f"Base-layer picture changed at coded frame {frames}")
            frames += 1
            return b[:offset]+frame

        prev_size = None
        for k,pos,d,n in level:
            if k in (SEEKHEAD,CUES,0xEC):
                continue
            need(k != 0xBF, "Unsupported segment CRC")
            report("mux_blocks", "按原时间轴封装双层视频", src.tell(), source_bytes)
            relative = out.tell()-start
            if k != CL:
                seek.append((k,relative))
                out.write(entry(k,new_tracks if k == TRACKS else whole(src,d,n)))
                continue
            old = pos-origin
            clusters[old] = relative
            changed = bytearray()
            for tag, offset, val in items(whole(src,d,n)):
                if (old,offset) in targets:
                    blocks[old,offset] = len(changed)
                need(tag != 0xBF, "Unsupported cluster CRC")
                if tag == SIMPLE:
                    val=replace(val)
                elif tag == GROUP:
                    sub = list(items(val))
                    need(not any(t == 0xBF for t,_,_ in sub), "Unsupported block CRC")
                    val=b"".join(entry(t,replace(b) if t == BLOCK else b) for t,_,b in sub)
                elif tag == 0xA7:
                    val=width_bytes(relative)
                elif tag == 0xAB:
                    need(prev_size is not None, "Unexpected previous size")
                    val=width_bytes(prev_size)
                changed.extend(entry(tag,val))
            ready = entry(CL,changed)
            out.write(ready)
            prev_size=len(ready)
        need(next(raw,None) is None and frames, "P7 stream has too many access units")
        if cues:
            seek.append((CUES,out.tell()-start))
            out.write(entry(CUES,lifted_cues(cues,clusters,blocks)))
        size=out.tell()-start
        out.seek(size_offset)
        out.write(width_size(size,8))
        idx=seek_index(seek)
        unused=reserve-len(idx)-4
        need(unused > 0, "Seek index exceeds reservation")
        out.write(idx+width_bytes(0xEC)+width_size(unused,3)+b"\0"*unused)
    return frames
