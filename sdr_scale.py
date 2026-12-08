"""Conservative H.264 live-action scaling. Selection is once per video, never per frame."""

from contextlib import ExitStack
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import sys


def compatible(video):
    return (
        video.get("codec_name") == "h264"
        and (video.get("width"), video.get("height")) == (1920, 1080)
        and video.get("pix_fmt") == "yuv420p"
        and video.get("color_range") in (None, "unknown", "tv")
        and video.get("field_order") in (None, "unknown", "progressive")
        and video.get("sample_aspect_ratio") in (None, "N/A", "1:1")
        and all(video.get(k) in (None, "unknown", "bt709")
                for k in ("color_space", "color_transfer", "color_primaries"))
    )


class QpSample:
    """Read only complete 120 x 68 macroblock maps from the bundled AVC decoder."""

    def __init__(self):
        self.frames = []
        self.rows = None

    def finish(self):
        if self.rows is not None and len(self.rows) == 120 * 68 and len(self.frames) < 48:
            self.frames.append(median(self.rows))
        self.rows = None

    def feed(self, line):
        if not line.startswith("[h264 @ "):
            return
        line = line.partition("] ")[2]
        if line.startswith("New frame, type:"):
            self.finish()
            self.rows = []
        elif self.rows is not None and re.fullmatch(r" *[0-9]{1,4} [ 0-9]{240}", line):
            if int(line[:-240]) != len(self.rows) // 120 * 16:
                self.rows = None
                return
            try:
                values = [int(line[i:i + 2]) for i in range(len(line) - 240, len(line), 2)]
            except ValueError:
                self.rows = None
                return
            if max(values) > 51:
                self.rows = None
                return
            self.rows.extend(values)


def select(source, video, ffmpeg, run, duration=0):
    if not compatible(video):
        return []
    # Inspect multiple positions for long-form material. Preserve the RTX
    # route on mixed encodes, incomplete maps, probe errors or unknown output.
    offsets = [duration * f for f in (0.15, 0.5, 0.85)] if duration >= 60 else [0]
    scores = []
    for offset in offsets:
        sample = QpSample()
        seek = ["-ss", f"{offset:.3f}"] if offset else []
        try:
            run([ffmpeg, "-nostdin", "-v", "debug", "-threads", "1", "-debug", "qp",
                 *seek, "-i", source, "-map", f"0:{video['index']}", "-an", "-sn",
                 "-frames:v", "48", "-f", "null", "-"], sample.feed, collect=False)
        except InterruptedError:
            raise
        except (RuntimeError, OSError):
            return []
        sample.finish()
        if len(sample.frames) < (48 if offset else 12):
            return []
        scores.append(median(sample.frames))
    return scores


def use_vulkan(scores):
    return bool(scores) and min(scores) >= 23


def command(source, output, index, cap, mastering):
    payload = dict(source=str(source), output=str(output), index=index, cap=cap, mastering=mastering)
    prefix = [sys.executable]
    if not getattr(sys, "frozen", False):
        prefix.append(str(Path(__file__).resolve()))
    return [*prefix, "--sdr-scale-worker", json.dumps(payload)]


def encode(source, index, encoder, *, chroma="left"):
    from hdr import sdr_filter
    from rtx_backend import bundled_tool, _frame_pipe, check_cancel

    if chroma not in ("left", "topleft"):
        raise ValueError("Invalid 4:2:0 chroma location")
    init, graph = sdr_filter(1920, 1080, 3840, 2160, "reference", mapping="expand", output_rgb=True)
    graph = ("setparams=range=limited:colorspace=bt709:color_primaries=bt709:color_trc=bt709,"
             + graph + ",zscale=filter=spline36:matrixin=gbr:rangein=full:matrix=2020_ncl:"
             f"range=limited:chromal={chroma}:dither=ordered,format=yuv420p10le")
    decoder = [bundled_tool("ffmpeg"), "-nostdin", "-v", "error", "-progress", "pipe:2",
               *init, "-noautorotate", "-i", str(source), "-map", f"0:{index}", "-an", "-sn", "-dn",
               "-vf", graph, "-fps_mode", "passthrough", "-strict", "-1", "-f", "yuv4mpegpipe", "pipe:1"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with ExitStack() as stack:
        reader, writer = _frame_pipe(stack)
        children = []
        try:
            enc = subprocess.Popen(encoder, stdin=reader, creationflags=flags)
            children.append(enc)
            reader.close()
            dec = subprocess.Popen(decoder, stdout=writer, creationflags=flags)
            children.append(dec)
            writer.close()
            while any(child.poll() is None for child in children):
                check_cancel()
                if any(child.returncode for child in children):
                    raise RuntimeError("SDR scaling or encoding failed")
                try:
                    next(child for child in children if child.returncode is None).wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    pass
            if enc.returncode or dec.returncode:
                raise RuntimeError("SDR scaling or encoding failed")
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait()
    return 0


def worker(payload):
    from ai import nvenc_command
    from rtx_backend import ChildJob

    job = ChildJob()
    job.contain_current()
    p = json.loads(payload)
    encoder = nvenc_command("-", p["output"], 3840, 2160, None, mode="_scaled", quality=15,
                            max_bitrate=p["cap"], mastering=p["mastering"])
    return encode(p["source"], p["index"], encoder)


if __name__ == "__main__" and sys.argv[1:2] == ["--sdr-scale-worker"]:
    raise SystemExit(worker(sys.argv[2]))
