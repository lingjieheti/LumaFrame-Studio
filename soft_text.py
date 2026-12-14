"""Create a standalone warm-grey ASS alternative without changing source tracks.

Input packets carry millisecond times and the original container payload, not
FFmpeg's rendered dialogue. Only well-defined V4+ ASS styles are accepted.
"""
import html
import re
import struct


MARK = "; LumaFrame-soft-v1"
FMT = "Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,56,&H00FFFFFF,&H0000FFFF,&H00101010,&H80000000,0,0,0,0,100,100,0,0,1,2.8,1,2,66,66,52,1

[Events]
Format: """ + FMT
COLOR = re.compile(r"(\\[1-4]?c\s*&?[Hh])([A-Fa-f0-9]{1,8})(?![a-fA-F0-9])")
OVERRIDE = re.compile(r"\{[^{}\n]*\}")
TAG = re.compile(r"<\s*(/?)\s*(b|u|i|s|strike|br|font)\b([^<>]*)>", re.I)
HTML_COLORS = dict(white="ffffff", black="000000", yellow="ffff00", cyan="00ffff",
                   lime="00ff00", green="008000", red="ff0000", blue="0000ff",
                   gray="808080", grey="808080", magenta="ff00ff", orange="ffa500",
                   silver="c0c0c0", aqua="00ffff", pink="ffc0cb", purple="800080")


def _decode(raw):
    return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")


def _soft(bgr, stats):
    """Roll off highlights once. Keep hue, alpha, and already dark values."""
    b, g, r = bytes.fromhex(bgr.zfill(6))
    peak = max(b, g, r)
    if peak <= 140:
        return bgr
    # Piecewise-linear shoulder through 140, 172. Only tint pale colours.
    t = (peak - 140) / 115
    tint = t * min(b, g, r) / peak
    scale = (140 + 32 * t) / peak
    new = bytes((round(b * (scale - tint * 6 / 255)),
                 round(g * (scale - tint * 2 / 255)), round(r * scale)))
    if new != bytes((b, g, r)):
        stats["changed_colors"] += 1
    return new.hex().upper()


def _style_color(value, stats):
    literal = value.strip()
    if re.fullmatch(r"&[hH][\da-fA-F]{1,8}&?", literal):
        packed = int(literal[2:].rstrip("&"), 16)
    else:
        packed = int(literal)
        if not -(2**31) <= packed <= 0xffffffff:
            raise ValueError("Invalid ASS colour")
    color = f"{packed & 0xffffffff:08X}"
    if color[:2] == "FF":
        return value
    return "&H" + color[:2] + _soft(color[2:], stats).zfill(6)


def _inline(text, stats):
    def change(m):
        digits = m[2]
        return m[1] + digits[:-6] + _soft(digits[-6:], stats)
    return OVERRIDE.sub(lambda block: COLOR.sub(change, block[0]), text)


def _ms(value):
    m = re.fullmatch(r"(\d+):([0-5]?\d):([0-5]?\d)[.](\d{1,3})", value.strip())
    if not m:
        raise ValueError("Invalid ASS timestamp")
    return int(m[1])*3600000 + int(m[2])*60000 + int(m[3])*1000 + int(m[4].ljust(3, "0"))


def _time(cs):
    return f"{cs//360000}:{cs//6000%60:02}:{cs//100%60:02}.{cs%100:02}"


def _format(fields):
    return [x.strip().casefold() for x in fields.split(",")]


def _events_ok(fields):
    return _format(fields.replace("Actor", "Name").replace("actor", "name")) == _format(FMT)


def soften_ass(data):
    """Retain ASS timing, languages, drawing instructions, and layout."""
    src = _decode(data)
    if "\x00" in src or "\ufffd" in src:
        raise ValueError("Invalid text in ASS")
    lines = src.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    already = MARK in lines
    stats = dict(events=0, styles=0, changed_colors=0, first_ms=None, max_end_ms=0,
                 packets=0, empty=0, already_soft=already)
    section, style_fields, event_format = "", [], False
    out = []
    for line in lines:
        field = line.strip()
        if re.fullmatch(r"\[[^\]\n]+\]", field):
            section = field.casefold()
            if section == "[script info]" and not already:
                out.extend([line, MARK])
                continue
        key, _, val = line.partition(":")
        key = key.strip().casefold()
        if section == "[v4+ styles]":
            if key == "format":
                style_fields = _format(val)
            elif key == "style":
                parts = val.lstrip().split(",")
                if len(parts) != len(style_fields) or "primarycolour" not in style_fields:
                    raise ValueError("Malformed ASS style definition")
                if not already:
                    for name in ("primarycolour", "secondarycolour", "outlinecolour", "backcolour"):
                        idx = style_fields.index(name)
                        parts[idx] = _style_color(parts[idx], stats)
                    # Preserve zero-border and positioned effects. For normal
                    # dialogue ensure a legible dark stroke at this font size.
                    if (parts[style_fields.index("name")].strip().casefold() in ("default", "中文", "英文")
                            and parts[style_fields.index("borderstyle")].strip() == "1"):
                        idx = style_fields.index("outline")
                        stroke = float(parts[style_fields.index("fontsize")]) * .042
                        if float(parts[idx]) < stroke:
                            parts[idx] = f"{stroke:.2f}"
                    line = "Style: " + ",".join(parts)
                stats["styles"] += 1
        if section == "[events]":
            if key == "format":
                event_format = _events_ok(val)
            elif key == "dialogue":
                parts = val.split(",", 9)
                if not event_format or len(parts) != 10:
                    raise ValueError("Malformed ASS dialogue")
                start, end = _ms(parts[1]), _ms(parts[2])
                if end < start:
                    raise ValueError("Negative ASS duration")
                if not already:
                    parts[-1] = _inline(parts[-1], stats)
                    line = line.partition(":")[0] + ":" + ",".join(parts)
                stats["events"] += 1
                if stats["first_ms"] is None or stats["first_ms"] > start:
                    stats["first_ms"] = start
                stats["max_end_ms"] = max(stats["max_end_ms"], end)
        out.append(line)
    if not (stats["events"] and stats["styles"] and MARK in out):
        raise ValueError("No usable V4+ ASS subtitles")
    return ("\r\n".join(out).rstrip("\r\n") + "\r\n").encode("utf-8-sig"), stats


def _html_color(value):
    raw = value.lower().lstrip("#")
    raw = HTML_COLORS.get(raw, raw)
    if re.fullmatch("[0-9a-f]{3}", raw):
        raw = "".join(x*2 for x in raw)
    if re.fullmatch("[0-9a-f]{6}", raw):
        return "{\\1c&H" + bytes.fromhex(raw)[::-1].hex() + "&}"
    return ""


def _srt(text):
    colors = []
    def tag(m):
        name = m[2].lower()
        if name == "br":
            return r"\N"
        if name == "font":
            if m[1]:
                if colors:
                    colors.pop()
                return colors[-1] if colors else r"{\1c}"
            color = re.search(r"""\bcolor\s*=\s*["']?([#a-zA-Z0-9]+)""", m[3], re.I)
            result = _html_color(color[1]) if color else ""
            colors.append(result or (colors[-1] if colors else r"{\1c}"))
            return result
        return "{\\" + name[0] + ("0" if m[1] else "1") + "}"
    return html.unescape(TAG.sub(tag, text))


def _mov_text(data):
    size, = struct.unpack_from(">H", data)
    if size+2 > len(data):
        raise ValueError("Truncated tx3g subtitle")
    text = _decode(data[2:2+size])
    pos = 2+size
    runs = []
    while pos < len(data):
        length, kind = struct.unpack_from(">I4s", data, pos)
        if length < 8 or pos+length > len(data):
            raise ValueError("Invalid tx3g box")
        if kind == b"styl":
            count, = struct.unpack_from(">H", data, pos+8)
            if length != 10+count*12:
                raise ValueError("Invalid tx3g styles")
            for i in range(count):
                start, end, font, flags, pts, r, g, b, a = struct.unpack_from(">HHH6B", data, pos+10+i*12)
                tags = "".join("\\"+letter+"1" for n,letter in enumerate("biu") if flags & (1<<n))
                tags += f"\\1c&H{b:02X}{g:02X}{r:02X}&\\1a&H{255-a:02X}&"
                runs.append((start, end, tags))
        elif kind not in (b"wrap", b"free"):
            raise ValueError(f"Unsupported tx3g box {kind!r}")
        pos += length
    stop = len(text)
    for start, end, tags in sorted(runs, reverse=True):
        if not 0 <= start <= end <= stop:
            raise ValueError("Ambiguous tx3g style range")
        text = text[:start] + "{" + tags + "}" + text[start:end] + r"{\r}" + text[end:]
        stop = start
    return text


def make_ass(packets, codec, header=""):
    """Join original Matroska/tx3g packets and apply the brightness curve once."""
    codec = codec.lower()
    if codec not in ("srt", "ass", "ssa", "mov_text"):
        raise ValueError("Unsupported text codec")
    native = codec in ("ass", "ssa")
    lines = (header.lstrip("\ufeff").rstrip("\0") if native else HEADER).splitlines()
    event_at = next(i for i, x in enumerate(lines) if x.strip().casefold() == "[events]")
    tail = next((i for i in range(event_at+1, len(lines)) if lines[i].startswith("[")), len(lines))
    if not any(x.strip().lower().startswith("format:") and _events_ok(x.partition(":")[2])
               for x in lines[event_at+1:tail]):
        raise ValueError("Missing ASS Events format")
    if any(x.strip().lower().startswith("dialogue:") for x in lines[event_at+1:tail]):
        raise ValueError("Unexpected dialogue in codec header")
    events = []
    n = skipped = inferred = 0
    packets = list(packets)
    for idx, (pts, duration, data) in enumerate(packets):
        n += 1
        if not data:
            skipped += 1
            continue
        text = _mov_text(data) if codec == "mov_text" else _decode(data).rstrip("\x00")
        if not text.strip():
            skipped += 1
            continue
        if not isinstance(pts, int):
            raise ValueError("Subtitle timestamp missing")
        if duration is None or duration == 0:
            later = next((row[0] for row in packets[idx+1:] if row[0] is not None and row[0] > pts), None)
            duration = min(5000, later-pts) if later is not None else 3000
            inferred += 1
        if duration < 0 or pts + duration <= 0:
            raise ValueError("Subtitle ends before playback or has negative duration")
        start = max(0, (pts+5)//10)
        end = max(start+1, (pts+duration+5)//10)
        if native:
            number, layer, rest = text.split(",", 2)
            order = int(number)
            int(layer)
        else:
            order, layer = idx, "0"
            rest = "Default,,0,0,0,," + (_srt(text) if codec == "srt" else text)
        rest = re.sub(r"\r\n|\r|\n", lambda _: r"\N", rest)
        events.append((order, f"Dialogue: {layer},{_time(start)},{_time(end)},{rest}"))
    events.sort(key=lambda item: item[0])
    lines[tail:tail] = [x[1] for x in events]
    out, stats = soften_ass("\n".join(lines).encode("utf8"))
    if stats["events"] != len(events):
        raise ValueError("Subtitle count mismatch")
    stats.update(packets=n, empty=skipped, inferred_durations=inferred, codec=codec)
    return out, stats
