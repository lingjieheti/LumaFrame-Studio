"""GPU filtering with explicitly tagged input/output and replaceable libplacebo shaders."""

from pathlib import Path

import encode_policy

ROOT = Path(__file__).resolve().parent
SHADER = ROOT / "shaders" / "FSRCNNX_x2_16-0-4-1.glsl"
RGB16_TO_PQ10 = (
    "hwdownload,format=gbrp16le,zscale=matrixin=gbr:matrix=bt2020nc:rangein=full:"
    "range=limited:chromal=left:dither=ordered,format=yuv420p10le"
)


def vulkan_init_args():
    # FFmpeg's Vulkan device string accepts an index or a name substring.
    # vendor_id is ignored here, and CUDA and Vulkan may order adapters differently.
    device = "NVIDIA" if encode_policy.nvidia_gpu_name() else "0"
    return ["-init_hw_device", "vulkan=lf:" + device, "-filter_hw_device", "lf"]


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
    return vulkan_init_args(), vf


def ff_filter(width, height, target_width, target_height):
    return gpu_filter(width, height, target_width, target_height, neural=True, inverse=False)
