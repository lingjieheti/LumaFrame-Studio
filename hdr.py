"""Display-referred SDR expansion and shot-by-shot estimates for newly authored metadata."""

import re
import shutil
import tempfile
import time
from array import array
from functools import lru_cache
from pathlib import Path

from neural import ROOT, SHADER, filter_path, gpu_filter


@lru_cache(maxsize=4)
def _combined_shader(neural, reference, packed_rgb10=False):
    # Compose FSRCNNX and the chosen display transform in one render pass.
    # The temporary directory must outlive the FFmpeg process reading it.
    folder = tempfile.TemporaryDirectory(prefix="hdrconvert_shaders_")
    combined = Path(folder.name) / "upscale_hdr.glsl"
    hdr = ROOT / "shaders" / "SDR_highlights_1000.glsl"
    source = hdr.read_text(encoding="utf-8")
    if reference or packed_rgb10:
        # The first paragraph is the libplacebo hook header. Insert the define
        # in the GLSL body; both looks then use the same matrix, EOTF and PQ.
        header, body = source.split("\n\n", 1)
        flag = "LF_PACKED_RGB10" if packed_rgb10 else "LF_REFERENCE_WHITE"
        source = header + "\n\n#define " + flag + "\n" + body
    if neural:
        source = SHADER.read_text(encoding="utf-8") + "\n" + source
    combined.write_text(source, encoding="utf-8")
    return folder, combined


def write_scene_shader(folder, shots, *, neural=False):
    """Pack the shoulder settings for each display frame in a read-only GPU texture."""
    grades = bytearray()
    shots = tuple(shots)
    extended = any(shot.get("headroom", 0) for shot in shots)
    channels = 4 if extended else 2
    for shot in shots:
        length, strength = shot["length"], shot["strength"]
        high_key = shot["high_key"]
        reserve = shot.get("headroom", 0)
        start = len(grades) // channels
        if (shot["start"] != start or type(length) is not int or length < 1 or not 0 <= strength <= 1
                or not 0 <= high_key <= 1 or not 0 <= reserve <= 1):
            raise ValueError("逐镜调色的帧序号或高光强度无效。")
        if start + length > 4096 * 4096:
            raise ValueError("逐镜调色的帧数超出支持范围。")
        pixel = bytes([round(strength * 255), round(high_key * 255)])
        if extended:
            pixel += bytes([round(reserve * 255), 0])
        grades.extend(pixel * length)
    frames = len(grades) // channels
    if not frames:
        raise ValueError("逐镜调色的帧数超出支持范围。")
    width = min(frames, 4096)
    height = max(2, (frames + width - 1) // width)
    grades.extend(grades[-channels:] * (width * height - frames))
    fmt = "rgba8" if extended else "rg8"
    texture = (f"//!TEXTURE LF_SHOT\n//!SIZE {width} {height}\n//!FORMAT {fmt}\n"
               "//!FILTER NEAREST\n" + grades.hex() + "\n")
    upscale = SHADER.read_text(encoding="utf-8") + "\n" if neural else ""
    # libplacebo counts executed shader passes starting at one. In the combined
    # FSRCNNX graph each LUMA pass runs once, followed by this single MAIN pass.
    stride = 1 + upscale.count("//!HOOK LUMA\n")
    control = (
        "#define LF_SHOT_GRADE\nvec3 shot_grade() {\n"
        f"    int i = frame / {stride} - 1;\n"
        f"    return texelFetch(LF_SHOT, ivec2(i % {width}, i / {width}), 0).rgb;\n"
        "}\n"
    )
    hdr = (ROOT / "shaders" / "SDR_highlights_1000.glsl").read_text(encoding="utf-8")
    if extended:
        control = "#define LF_EXTENDED_WHITE\n" + control
    header, body = hdr.split("\n\n", 1)
    path = Path(folder) / "shot_grade.glsl"
    path.write_text(upscale + texture + header + "\n//!BIND LF_SHOT\n\n" + control + body, encoding="utf-8")
    return path


def sdr_filter(width, height, target_width, target_height, mode, *, mapping="expand", output_rgb=False,
               scene_shader=None, packed_rgb10=False):
    if mapping not in {"expand", "reference", "scene", "cinema", "auto"}:
        raise ValueError("未知的 SDR 到 HDR 亮度映射。")
    shader = ROOT / "shaders" / "SDR_highlights_1000.glsl"
    neural = mode == "neural" and min(target_width / width, target_height / height) > 1.30
    if packed_rgb10:
        if mapping != "expand" or mode != "reference" or not output_rgb or (width, height) != (target_width, target_height):
            raise ValueError("直接输出 RGB10 仅适用于 RTX 超分前的原尺寸 SDR 高光扩展。")
        shader = _combined_shader(False, False, True)[1]
    elif mapping in {"scene", "cinema", "auto"}:
        if scene_shader is None or not Path(scene_shader).is_file():
            raise ValueError("缺少已校验的逐镜调色方案。")
        shader = scene_shader
    elif neural or mapping == "reference":
        shader = _combined_shader(neural, mapping == "reference")[1]
    init, graph = gpu_filter(
        width, height, target_width, target_height, neural=False, inverse=False,
        shader_override=shader, output_rgb=output_rgb, packed_rgb10=packed_rgb10,
    )
    # The MAIN shader gets nonlinear SDR RGB through the true source matrix.
    # It produces actual PQ/BT.2020 RGB values, so the following color-management
    # stages need that transfer and primaries and must not convert it a second time.
    return init, "setparams=colorspace=bt709:color_primaries=bt2020:color_trc=smpte2084," + graph


def _scene(start, length, minimum, maximum, total):
    # The measurement planes carry normalized PQ in unsigned full-range 16-bit.
    def pq(code):
        return max(0, min(4095, round(code * 4095 / 65535)))

    return {
        "start": start,
        "length": length,
        "min_pq": pq(minimum),
        "max_pq": pq(maximum),
        "avg_pq": pq(total / length),
    }


def _dark_step(i, differences, means):
    """Accept a low-contrast edit only between two stable, dark plateaus."""
    # The three-frame median removes single flashes. Check six frames on
    # each side as well, to reject a return to the earlier exposure or a
    # continuing fade. Reuse the existing measurements without a new decode.
    if i < 6 or i + 6 > len(means):
        return False
    if max(means[i - 1], means[i]) > 0.22 * 65535:
        return False
    change = differences[i]
    if max(max(differences[i - 5:i]), max(differences[i + 1:i + 6])) * 6 > change:
        return False
    before = means[i - 6:i]
    after = means[i:i + 6]
    a, b = sum(before) / 6, sum(after) / 6
    step = abs(a - b)
    if step < max(0.015 * 65535, 0.10 * max(a, b)):
        return False
    return max(max(before) - min(before), max(after) - min(after)) <= step * 0.20


def _shot_starts(marks, levels, *, cancel=None):
    """Keep scdet hard cuts and recover isolated weaker changes in shot brightness."""
    means = memoryview(levels)[2::3]
    differences = array("f")
    cuts = set()
    index = -1
    with marks.open(encoding="utf-8", errors="replace") as src:
        for line in src:
            if line.startswith("frame:"):
                index = int(line[6:].split()[0])
                if index % 1024 == 0 and cancel is not None and cancel.is_set():
                    raise InterruptedError("任务已取消。")
                if index != len(differences):
                    raise ValueError("分镜检测的帧序号不连续。")
            elif line.startswith("lavfi.scd.mafd="):
                differences.append(float(line.split("=", 1)[1]))
            elif line.startswith("lavfi.scd.time="):
                cuts.add(index)
    if len(differences) != len(means):
        raise ValueError("分镜检测和亮度测量的帧数不同。")
    for i in range(3, len(means) - 3):
        if i % 1024 == 0 and cancel is not None and cancel.is_set():
            raise InterruptedError("任务已取消。")
        change = differences[i]
        if change < 1.5 or i in cuts:
            continue
        if change < 4:
            if _dark_step(i, differences, means):
                cuts.add(i)
            continue
        # Compare with motion before AND after the edit. A second reverse
        # transition up to three frames later should not promote a brief flash.
        motion_before = sum(differences[i - 3:i]) / 3
        motion_after = sum(differences[i + 1:i + 4]) / 3
        if change < 4 * max(motion_before, motion_after):
            continue
        # Compare shot means on both sides. Motion that merely relocates a
        # pattern may change RGB differences sharply while leaving L1 stable.
        mean_before = (means[i - 2] + means[i - 1]) * 0.5
        mean_after = (means[i] + means[i + 1]) * 0.5
        if abs(mean_after - mean_before) >= 0.02 * 65535 or _dark_step(i, differences, means):
            cuts.add(i)
    return sorted(cuts)


def measure_output(base_file, work_dir, run, *, active_area=None, expected_frames=None, progress=None):
    import scene_decode

    if expected_frames is not None and (type(expected_frames) is not int or expected_frames < 1):
        raise ValueError("逐镜分析需要有效的预期帧数。")
    exe = ROOT / "bin" / "ffmpeg.exe"
    ffmpeg = str(exe) if exe.exists() else shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("找不到 FFmpeg，无法测量输出亮度。")
    area = tuple(active_area or scene_decode.FULL)
    accelerated = scene_decode.eligible(ffmpeg, base_file, expected_frames, area, run)
    for use_nvdec in ((True, False) if accelerated else (False,)):
        try:
            return _measure_scenes(ffmpeg, base_file, work_dir, run, area, expected_frames,
                                   progress, use_nvdec)
        except _DecoderUnavailable:
            # Only a device initialization failure may take the standard
            # decode path. All brightness measurement still runs on Vulkan.
            if getattr(run, "cancel", None) is not None and run.cancel.is_set():
                raise InterruptedError("任务已取消。")


class _DecoderUnavailable(RuntimeError):
    pass


def _measure_scenes(ffmpeg, base_file, work_dir, run, active_area, expected_frames, progress, use_nvdec):
    # Reduce full-size PQ MaxRGB tiles on the GPU and expose the three result
    # planes to signalstats. mergeplanes creates fresh frames without scene tags.
    # gbrp stores G (minimum), B (mean), R (maximum), in that order.
    measurement_shader = ROOT / "shaders" / "Measure_MaxRGB.glsl"
    init = ["-init_hw_device", "vulkan=lf:,vendor_id=0x10de", "-filter_hw_device", "lf"]
    vf = (
        "[measure]hwupload,"
        "libplacebo=w=ceil(iw/8):h=ceil(ih/8):format=gbrp16le:"
        "apply_dolbyvision=0:peak_detect=0:deband=0:dithering=none:"
        "color_primaries=bt2020:colorspace=gbr:color_trc=smpte2084:range=pc:custom_shader_path="
        + filter_path(measurement_shader)
        + ",hwdownload,format=gbrp16le,mergeplanes=map0p=0:map1p=1:map2p=2:format=yuv444p16le,"
        "signalstats,metadata=mode=print:file=-:direct=1[out]"
    )
    # Analysis and cut detection share a decode. The two filter branches may
    # run ahead of each other, so join by presentation-frame index after EOF.
    # Three doubles per frame use about 8 MiB for four hours at 24 fps.
    levels = array("d")
    fields = {}
    next_update = 0.0
    if progress is not None:
        progress(0, expected_frames, "scenes")

    def accept():
        nonlocal next_update
        if "frame" not in fields:
            return
        if int(fields["frame"]) != len(levels) // 3:
            raise ValueError("亮度分析的帧序号不连续。")
        levels.extend(float(fields[k]) for k in (
            "lavfi.signalstats.YMIN", "lavfi.signalstats.VMAX", "lavfi.signalstats.UAVG"
        ))
        count = len(levels) // 3
        if progress is not None and (expected_frames is None or count < expected_frames):
            now = time.monotonic()
            if now >= next_update:
                progress(count, expected_frames, "scenes")
                next_update = now + 0.5

    def parse_line(line):
        nonlocal fields
        if line.startswith("frame:"):
            accept()
            fields = {"frame": re.match(r"frame:(\d+)", line).group(1)}
        elif line.startswith(("lavfi.signalstats.YMIN=", "lavfi.signalstats.VMAX=",
                              "lavfi.signalstats.UAVG=")):
            key, _, value = line.partition("=")
            fields[key] = value

    with tempfile.TemporaryDirectory(dir=work_dir, prefix="scene_cuts_") as folder:
        marks = Path(folder) / "cuts.txt"
        graph_options = []
        # scdet uses only luma on planar YUV. A compact RGB picture makes
        # abrupt isoluminant colour edits measurable without another 4K copy.
        # Pad each end so the centred three-frame median keeps the original
        # frame numbers. Only the cut detector suppresses isolated flashes.
        source = "[0:v:0]"
        if use_nvdec:
            from scene_decode import filters
            threads, surface, active_area = filters(active_area)
            graph_options = ["-filter_complex_threads", str(threads), "-xerror",
                             "-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
            source += surface
        if active_area and any(active_area):
            left, right, top, bottom = active_area
            # Only the tested 2944x2160 input uses three 720-line slices.
            # Arbitrary slice boundaries can change the chroma reconstruction.
            if not use_nvdec:
                graph_options = ["-filter_complex_threads", "1"]
            # Reconstruct full-resolution PQ chroma before cropping at the
            # exact luma-pixel offset, including odd 4:2:0 boundaries.
            source += ("zscale=filter=spline36:matrixin=2020_ncl:rangein=limited:matrix=gbr:range=full,"
                       f"format=gbrp16le,crop=w=iw-{left}-{right}:h=ih-{top}-{bottom}:x={left}:y={top}:exact=1,")
        detector = source + (
            "split[measure][detect];[detect]"
            "scale=w=min(iw\\,320):h=min(ih\\,180):force_original_aspect_ratio=decrease:"
            "flags=area:in_color_matrix=bt2020:out_range=full,"
            "format=gbrp,tpad=start=1:stop=1:start_mode=clone:stop_mode=clone,"
            "tmedian=radius=1,format=rgb24,scdet=threshold=8,"
            "metadata=mode=print:file="
            + filter_path(marks) + ",nullsink;"
        )
        try:
            run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", *init, *graph_options,
                 "-i", str(base_file), "-filter_complex", detector + vf, "-map", "[out]",
                 "-an", "-sn", "-f", "null", "-"], parse_line, collect=False)
        except RuntimeError as exc:
            if use_nvdec and not fields and not levels and any(k in str(exc).lower() for k in (
                    "device setup failed for decoder", "no device available for decoder",
                    "failed setup for format cuda", "cannot load nvcuda", "cuvidcreatedecoder")):
                raise _DecoderUnavailable() from exc
            raise
        accept()
        if expected_frames is not None and len(levels) // 3 != expected_frames:
            raise ValueError("逐镜亮度分析的实际帧数与输出视频不一致。")
        cancel = getattr(run, "cancel", None)
        cuts = _shot_starts(marks, levels, cancel=cancel)
    frames = len(levels) // 3
    if not frames:
        raise ValueError("没有可分析的输出画面。")
    starts = [0, *cuts, frames]
    scenes = []
    for start, end in zip(starts, starts[1:]):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("任务已取消。")
        if end <= start:
            raise ValueError("分镜帧序号与亮度分析不一致。")
        scene = memoryview(levels)[start * 3:end * 3]
        scenes.append(_scene(start, end - start, min(scene[0::3]), max(scene[1::3]), sum(scene[2::3])))
    if progress is not None:
        progress(frames, frames, "scenes")
    return scenes
