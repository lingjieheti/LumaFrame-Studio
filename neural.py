"""GPU filtering with explicitly tagged input/output and replaceable libplacebo shaders."""

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SHADER = ROOT / "shaders" / "FSRCNNX_x2_16-0-4-1.glsl"
RGB16_TO_PQ10 = (
    "hwdownload,format=gbrp16le,zscale=matrixin=gbr:matrix=bt2020nc:rangein=full:"
    "range=limited:chromal=left:dither=ordered,format=yuv420p10le"
)


def _app_ffmpeg():
    if getattr(__import__("sys"), "frozen", False):
        return Path(__import__("sys").executable).resolve().parent / "bin" / "ffmpeg.exe"
    return Path(__file__).resolve().parent / "bin" / "ffmpeg.exe"


def vulkan_nvidia_index():
    """Probe Vulkan device order and return the index of the NVIDIA discrete GPU.

    The bundled FFmpeg ignores `vendor_id=` (it still selects device 0), so on
    hybrid laptops the 4K libplacebo pipeline lands on the iGPU and dies with
    VK_ERROR_OUT_OF_HOST_MEMORY. Pinning the explicit index fixes that.
    Result is cached in an env var so every call site agrees on one probe.
    """
    cached = os.environ.get("LUMAFRAME_VULKAN_INDEX")
    if cached:
        return cached
    ffmpeg = _app_ffmpeg()
    if not ffmpeg.is_file():
        return None
    try:
        log = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-loglevel", "verbose",
             "-init_hw_device", "vulkan=probe0",
             "-f", "lavfi", "-i", "testsrc2=s=64x64:r=24:d=1",
             "-frames:v", "1", "-f", "null", "-"],
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stderr
    except (OSError, subprocess.SubprocessError):
        return None
    for line in log.splitlines():
        match = re.search(r"\]\s+(\d+): (.+?)\((0x[0-9a-fA-F]+)\)\s*$", line)
        if match and "nvidia" in match.group(2).lower():
            index = match.group(1)
            os.environ["LUMAFRAME_VULKAN_INDEX"] = index
            return index
    return None


def vulkan_init_args():
    index = vulkan_nvidia_index()
    if index is None:
        return ["-init_hw_device", "vulkan=lf:,vendor_id=0x10de", "-filter_hw_device", "lf"]
    return ["-init_hw_device", f"vulkan=lf:{index}", "-filter_hw_device", "lf"]


def filter_path(path):
    # Escape both FFmpeg's option parser and its filtergraph grammar.
    value = Path(path).resolve().as_posix()
    for char in ("\\", "'", ":"):
        value = value.replace(char, "\\" + char)
    return "".join("\\" + c if c in "\\'[],;" else c for c in value)


def gpu_filter(width, height, target_width, target_height, *, neural, inverse, shader_override=None,
               output_rgb=False, packed_rgb10=False):
    if packed_rgb10 and (not output_rgb or shader_override is None or inverse or neural
                         or (width, height) != (target_width, target_height)):
        raise ValueError("直接输出 RGB10 需要原尺寸的专用显卡着色器。")
    fmt = "x2bgr10le" if packed_rgb10 else "gbrp16le"
    init = vulkan_init_args()
    params = [
        f"w={int(target_width)}",
        f"h={int(target_height)}",
        "format=" + fmt,
        "colorspace=gbr",
        "color_primaries=bt2020",
        "color_trc=smpte2084",
        "range=pc",
        "apply_dolbyvision=0",
        "deband=0",
        "upscaler=spline36",
        "antiringing=0.75",
        "peak_detect=0",
        "dithering=none",
        "dither_temporal=0",
    ]
    if shader_override is not None:
        params.append("custom_shader_path=" + filter_path(shader_override))
    elif neural and min(target_width / width, target_height / height) > 1.30:
        if not SHADER.is_file():
            raise RuntimeError("缺少 FSRCNNX 模型文件。请重新解压完整软件包。")
        params.append("custom_shader_path=" + filter_path(SHADER))
    if inverse:
        params.extend(["tonemapping=bt.2446a", "inverse_tonemapping=1"])
    finish = "hwdownload,format=" + fmt if output_rgb else RGB16_TO_PQ10
    vf = "hwupload,libplacebo=" + ":".join(params) + "," + finish
    return init, vf


def ff_filter(width, height, target_width, target_height):
    return gpu_filter(width, height, target_width, target_height, neural=True, inverse=False)
