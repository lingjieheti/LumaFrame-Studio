"""Check an inferred PCM tail duration against the actual Matroska blocks and track."""
from fractions import Fraction

from .matroska import elems, vint


def _value(stream, data, size, maximum=8):
    if not 0 < size <= maximum:
        raise ValueError("Invalid Matroska PCM track field")
    stream.seek(data)
    return stream.read(size)


def default_duration(path, pos, previous_pos, payload_bytes, codec, audio_ordinal, pts):
    """Prove that the packet is an unlaced SimpleBlock, with no explicit BlockDuration."""
    tracks = {}
    seen_numbers = set()
    number = None
    previous_number = None
    scale_ns = 1_000_000
    cluster_time = relative = None
    seen_info = seen_scale = seen_tracks = False
    with path.open("rb") as stream:
        length = path.stat().st_size
        segments = [e for e in elems(stream, 0, length) if e[0] == 0x18538067]
        if len(segments) != 1:
            raise ValueError("PCM tail requires a single Matroska segment")
        segment = segments[0]
        for kind, _, data, size in elems(stream, segment[2], segment[2]+segment[3]):
            if kind == 0x1654AE6B:  # Tracks
                if seen_tracks:
                    raise ValueError("Ambiguous Matroska Tracks element")
                seen_tracks = True
                for tag, _, entry, n in elems(stream, data, data+size):
                    if tag != 0xAE:
                        continue
                    fields = {}
                    for key, _, start, count in elems(stream, entry, entry+n):
                        if key in (0xD7, 0x83, 0x86, 0x23E383):
                            if key in fields:
                                raise ValueError("Ambiguous repeated Matroska track field")
                            fields[key] = _value(stream, start, count, 64 if key == 0x86 else 8)
                    key = int.from_bytes(fields.get(0xD7, b""), "big")
                    if not key or key in seen_numbers:
                        raise ValueError("Ambiguous Matroska track number")
                    seen_numbers.add(key)
                    if int.from_bytes(fields.get(0x83, b""), "big") == 2:
                        tracks[key] = fields
            elif kind == 0x1549A966:  # Segment Info
                if seen_info:
                    raise ValueError("Ambiguous Matroska Segment Info")
                seen_info = True
                for tag, _, begin, n in elems(stream, data, data+size):
                    if tag == 0x2AD7B1:  # TimestampScale
                        if seen_scale:
                            raise ValueError("Ambiguous Matroska TimestampScale")
                        seen_scale = True
                        scale_ns = int.from_bytes(_value(stream, begin, n), "big")
            elif kind == 0x1F43B675 and (data <= pos < data+size or
                    previous_pos is not None and data <= previous_pos < data+size):  # Cluster
                for tag, _, begin, n in elems(stream, data, data+size):
                    if tag == 0xE7 and data <= pos < data+size:  # Tail cluster Timestamp
                        if cluster_time is not None:
                            raise ValueError("Ambiguous Matroska cluster timestamp")
                        cluster_time = int.from_bytes(_value(stream, begin, n), "big")
                    if begin == previous_pos and tag == 0xA3:
                        stream.seek(begin)
                        previous_number, _ = vint(stream, True)
                    if begin != pos or tag != 0xA3:  # SimpleBlock, never BlockGroup
                        continue
                    stream.seek(begin)
                    number, width = vint(stream, True)
                    header = stream.read(3)
                    if len(header) != 3 or header[2] & 6 or n != width + 3 + payload_bytes:
                        raise ValueError("Unverified laced or incomplete PCM tail block")
                    relative = int.from_bytes(header[:2], "big", signed=True)
    expected = (b"A_PCM/FLOAT/IEEE" if codec.startswith("pcm_f") else
                b"A_PCM/INT/BIG" if codec.endswith("be") else b"A_PCM/INT/LIT")
    fields = tracks.get(number, {})
    audio_numbers = list(tracks)
    if (audio_ordinal is None or not 0 <= audio_ordinal < len(audio_numbers)
            or audio_numbers[audio_ordinal] != number or previous_number != number
            or fields.get(0x86) != expected or 0x23E383 not in fields
            or cluster_time is None or relative is None or scale_ns <= 0
            or Fraction((cluster_time + relative) * scale_ns, 1_000_000_000) != pts):
        raise ValueError("PCM tail lacks an implicit duration from the matching Matroska track")
    return int.from_bytes(fields[0x23E383], "big")
