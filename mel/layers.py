"""Build the neutral MEL by reusing byte-identical, independently decodable IDR GOPs."""
from collections import Counter
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re

import mmap
import subprocess
import tempfile
from .telemetry import report
from ai import app_dir, nvenc_exe

BIN = app_dir() / "bin"
DT, FF, PROBE = (BIN / name for name in ("dovi_tool.exe", "ffmpeg.exe", "ffprobe.exe"))
NV = nvenc_exe()
SLICE_START = re.compile(b"\\x00\\x00\\x01")

def run(args):
    p = subprocess.run([str(a) for a in args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if p.returncode:
        raise RuntimeError(p.stderr.decode("utf-8", errors="replace")[-3000:] or repr(args))
    return p.stdout


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def extract_mel_rpu(source, original, mel):
    run([DT, "extract-rpu", source, "-o", original])
    with tempfile.TemporaryDirectory(dir=original.parent) as folder:
        conversion = Path(folder) / "mode.json"
        conversion.write_text('{"mode":1}', encoding="ascii")
        run([DT, "editor", "-i", original, "-j", conversion, "-o", mel])


class RBSP:
    def __init__(self, prefix):
        self.data = prefix.replace(b"\x00\x00\x03", b"\x00\x00")
        self.pos = 0

    def u(self, width):
        pos = self.pos
        self.pos += width
        start = pos // 8
        end = (self.pos + 7) // 8
        if end > len(self.data):
            raise ValueError("Truncated HEVC header")
        return (int.from_bytes(self.data[start:end], "big") >> (-self.pos % 8)) & ((1 << width) - 1)

    def ue(self):
        zeros = 0
        while not self.u(1):
            zeros += 1
            if zeros > 32:
                raise ValueError("Invalid HEVC Exp-Golomb field")
        return (1 << zeros) - 1 + self.u(zeros)


def picture_layout(path):
    """Read coded order, IRAP/ref status, temporal id, slice type and POC from slices."""
    sps = {}
    pps = {}
    layout = []
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
        for index, marker in enumerate(SLICE_START.finditer(mapped)):
            if index % 256 == 0:
                report("layout_" + path.name, "核对图层的画面顺序", marker.start(), len(mapped))
            i = marker.end()
            kind = (mapped[i] >> 1) & 63
            if kind not in (33, 34) and kind >= 32:
                continue
            bits = RBSP(mapped[i+2:i+258])
            if kind == 33:
                bits.u(4)
                layers = bits.u(3)
                bits.u(1 + 96)
                flags = [(bits.u(1), bits.u(1)) for _ in range(layers)]
                if layers:
                    bits.u((8 - layers) * 2)
                for profile, level in flags:
                    bits.u(profile * 88 + level * 8)
                key = bits.ue()
                if bits.ue() != 1:
                    raise ValueError("Expected 4:2:0 HEVC")
                bits.ue()
                bits.ue()
                if bits.u(1):
                    for _ in range(4):
                        bits.ue()
                if bits.ue() != 2 or bits.ue() != 2:
                    raise ValueError("Expected 10-bit HEVC")
                sps[key] = bits.ue() + 4
            elif kind == 34:
                key, sequence = bits.ue(), bits.ue()
                bits.u(1)
                flag, extra = bits.u(1), bits.u(3)
                pps[key] = (sps[sequence], flag, extra)
            elif bits.u(1):  # first slice of this picture
                if 16 <= kind <= 23:
                    bits.u(1)
                width, output_flag, extra = pps[bits.ue()]
                bits.u(extra)
                slice_type = bits.ue()
                bits.u(output_flag)
                poc = 0 if kind in (19, 20) else bits.u(width)
                layout.append((kind, mapped[i+1] & 7, slice_type, poc))
    if not layout or layout[0][0] not in (19, 20):
        raise ValueError("Missing initial IDR picture")
    return layout


def neutral_el(width, height, fps, count, dest):
    pic = b"\x00\x02" * (width * height * 3 // 2)
    log = dest.with_suffix(".nvenc.log")
    cmd = [NV, "--y4m", "-i", "-", "--codec", "hevc", "--profile", "main10", "--output-depth", "10",
           "--preset", "P6", "--vbr", "0", "--vbr-quality", "20", "--max-bitrate", "2000",
           "--vbv-bufsize", "2000", "--gop-len", "24", "--strict-gop", "--bframes", "3",
           "--bref-mode", "middle", "--no-i-adapt", "--no-b-adapt", "--colormatrix", "bt2020nc",
           "--transfer", "smpte2084", "--colorprim", "bt2020", "--colorrange", "limited", "--chromaloc", "2",
           "--sar", "1:1", "--repeat-headers", "--aud", "-o", dest]
    with log.open("wb") as output, subprocess.Popen([str(a) for a in cmd], stdin=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                                    stdout=output, stderr=output) as proc:
        try:
            proc.stdin.write(f"YUV4MPEG2 W{width} H{height} F{fps.numerator}:{fps.denominator} Ip A1:1 C420p10\n".encode())
            for _ in range(count):
                proc.stdin.write(b"FRAME\n")
                proc.stdin.write(pic)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        if proc.wait():
            raise RuntimeError(log.read_text(encoding="utf-8", errors="replace")[-4000:])
    return hashlib.sha256(pic).hexdigest()




GOP = 24
START = re.compile(rb"\x00\x00(?:\x00)?\x01")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def closed_gops(data):
    nals = [(m.start(), (data[m.end()] >> 1) & 63) for m in START.finditer(data)]
    cuts = [0]
    for i, (pos, kind) in enumerate(nals):
        require(kind in {0, 1, 19, 32, 33, 34, 35}, f"Unexpected neutral stream NAL type {kind}")
        if kind == 19:
            require(i >= 4 and [t for _,t in nals[i-4:i]] == [35,32,33,34],
                    "Every group must start with AUD/VPS/SPS/PPS/IDR")
            start = nals[i-4][0]
            if start != 0:
                cuts.append(start)
    require(nals[0] == (0,35) and [t for _,t in nals[:5]] == [35,32,33,34,19], "First group is not closed")
    return [data[a:b] for a,b in zip(cuts, [*cuts[1:],len(data)])]


def verify_pixels(path, expected, count):
    result = run([FF, "-v", "error", "-xerror", "-nostdin", "-i", path, "-map", "0:v:0",
                      "-fps_mode", "passthrough", "-pix_fmt", "yuv420p10le", "-f", "framehash", "-hash", "SHA256", "-"])
    hashes = [row.rsplit(b",",1)[-1].strip().decode() for row in result.splitlines() if row and not row.startswith(b"#")]
    require(len(hashes) == count and all(h == expected for h in hashes), "Decoded MEL differs from uniform 512 samples")


def generate_neutral(width, height, fps, count, dest):
    whole, tail = divmod(count, GOP)
    if whole < 4:
        flat = neutral_el(width, height, fps, count, dest)
        verify_pixels(dest, flat, count)
        return flat, {"method":"full pixel SHA-256", "decoded_frames":count}
    # Four whole GOPs distinguish startup, two matching interior groups, and drain.
    sample_count = 4 * GOP + tail
    template = dest.with_name("neutral-template.hevc")
    flat = neutral_el(width,height,fps,sample_count,template)
    verify_pixels(template,flat,sample_count)
    groups = closed_gops(template.read_bytes())
    require(len(groups) == 4 + bool(tail) and groups[1] == groups[2],
            "No byte-identical interior closed GOPs in the template")
    layout = picture_layout(template)
    idrs = [i for i,row in enumerate(layout) if row[0] == 19]
    require(idrs == list(range(0,sample_count,GOP)) and len(layout) == sample_count, "Template GOP length mismatch")
    fresh = hashlib.sha256()
    with dest.open("xb") as f:
        def append_group(block):
            f.write(block)
            fresh.update(block)
        append_group(groups[0])
        for _ in range(whole - 2):
            append_group(groups[1])
        for block in groups[3:]:
            append_group(block)
    require(digest(dest) == fresh.hexdigest(), "Repeated groups failed readback")
    return flat, {"method":"full SHA-256 decoding of template and byte-exact repetition of independent closed IDR GOPs",
                  "decoded_frames":sample_count, "verified_output_frames":count, "repetitions":whole-2,
                  "interior_gop_sha256":hashlib.sha256(groups[1]).hexdigest(),
                  "end_remainder":tail,"template_sha256":digest(template)}


def build(base_mkv,work,output):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    source = Path(base_mkv).resolve(strict=True)
    dst = Path(output).resolve()
    bl,el,rpu,orig,with_rpu,dual,reverse = [work/x for x in
        ("base.hevc","el.hevc","mel.rpu","original.rpu","el-rpu.hevc","verified-dual.hevc","roundtrip.rpu")]
    require(not any(p.exists() for p in (bl,el,rpu,orig,with_rpu,dual,reverse,work/"neutral-template.hevc",dst)),
            "New output and scratch files required")
    v = json.loads(run([PROBE,"-v","error","-select_streams","V:0","-show_streams","-of","json",source]))["streams"][0]
    keys = ("width","height","pix_fmt","chroma_location","color_range","color_primaries","color_transfer","color_space")
    require(tuple(v.get(k) for k in keys) == (3840,2160,"yuv420p10le","topleft","tv","bt2020","smpte2084","bt2020nc"),
            "Unexpected base color or geometry")
    cfg = next((s for s in v.get("side_data_list",[]) if "dv_profile" in s),{})
    require((cfg.get("dv_profile"),cfg.get("dv_bl_signal_compatibility_id")) == (8,1),"Expected measured Profile 8.1 base")
    run([DT,"remove",source,"-o",bl])
    fps = Fraction(json.loads(run([PROBE,"-v","error","-select_streams","v:0","-show_entries",
                                      "stream=r_frame_rate","-of","json",bl]))["streams"][0]["r_frame_rate"])
    extract_mel_rpu(source, orig, rpu)
    layout = picture_layout(bl)
    count = len(layout)
    summary = run([DT,"info",rpu,"-s"]).decode()
    require(re.search(r"Profile:\s*7\s*\(MEL\)",summary) and re.search(rf"Frames:\s*{count}\b",summary),
            "MEL profile or frame count mismatch")
    flat, method = generate_neutral(1920,1080,fps,count,el)
    require(picture_layout(el) == layout, "Complete EL/BL slice type, POC or decoded order differs")
    run([DT,"inject-rpu",el,"-r",rpu,"-o",with_rpu])
    run([DT,"mux","--bl",bl,"--el",with_rpu,"-o",dual])
    run([DT,"-m","2","extract-rpu",dual,"-o",reverse])
    require(digest(orig) == digest(reverse), "Round-trip metadata differs from the base")
    os.rename(dual,dst)
    record = dict(frames=count,fps=str(fps),pixel_format="yuv420p10le",flat_frame_sha256=flat,
                  rpu_sha256=digest(rpu),original_rpu_sha256=digest(orig),bl_sha256=digest(bl),
                  el_sha256=digest(el),frame_types=dict(Counter(r[0] for r in layout)),same_picture_structure=True,
                  verified_flat_frames=count,neutral_verification=method,metadata_roundtrip=True,
                  first_coded_pictures=layout[:32],last_coded_pictures=layout[-12:])
    (work/"mel-proof.json").write_text(json.dumps(record,indent=2),encoding="utf-8")
    return record
