"""Conservative NVDEC admission for the two validated UHD scene geometries."""
import json
import os
from pathlib import Path
import subprocess


FULL = (0, 0, 0, 0)
PILLARBOX = (480, 480, 0, 0)
_SIGNAL = dict(codec_name="hevc", width=3840, height=2160, pix_fmt="yuv420p10le",
               color_range="tv", color_space="bt2020nc", color_transfer="smpte2084",
               color_primaries="bt2020", chroma_location="topleft")


def _headroom():
    # The GPU and driver match the native measurement path's tested combination.
    # Allow 2 GiB for the additional decoder and leave 2 GiB for the foreground.
    if os.name != "nt" or not os.environ.get("SystemRoot"):
        return False
    smi = Path(os.environ["SystemRoot"]) / "System32" / "nvidia-smi.exe"
    try:
        text = subprocess.check_output(
            [smi, "--query-gpu=name,driver_version,memory.free,utilization.gpu,"
             "utilization.memory,utilization.decoder,utilization.encoder", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW, text=True)
        row, = text.strip().splitlines()
        name, driver, *metrics = (v.strip() for v in row.split(","))
        free, gpu, memory, decoder, encoder = map(int, metrics)
        return (name == "NVIDIA GeForce RTX 5080" and driver == "621.47" and free >= 4096
                and 0 <= gpu < 65 and 0 <= memory < 70 and 0 <= decoder < 65 and 0 <= encoder < 75)
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


def eligible(ffmpeg, path, frames, area, run):
    if (not frames or frames < 480 or area not in (FULL, PILLARBOX)
            or Path(path).suffix.lower() != ".hevc" or not _headroom()):
        return False
    probe = Path(ffmpeg).with_name("ffprobe.exe")
    if not probe.is_file():
        return False
    try:
        data = json.loads(run([probe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=" + ",".join(_SIGNAL) + ",field_order", "-of", "json", path]))
        stream, = data["streams"]
        return (all(stream.get(k) == v for k, v in _SIGNAL.items())
                and stream.get("field_order") in (None, "unknown", "progressive"))
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        return False


def filters(area):
    # FFmpeg's P010 download can lose chroma location. Restore only the
    # location verified above. Keep the semiplanar surface for full frames.
    surface = "hwdownload,format=p010le,"
    if area == PILLARBOX:
        # Only discard material outside the Spline36 footprint. Preserve
        # 32 luma columns per edge, chroma phase and 64-pixel alignment.
        return (3, surface + "format=yuv420p10le,setparams=chroma_location=topleft,"
                "crop=w=2944:h=2160:x=448:y=0:exact=1,", (32, 32, 0, 0))
    if area == FULL:
        return 4, surface + "setparams=chroma_location=topleft,", FULL
    raise ValueError("Unsupported scene geometry")
