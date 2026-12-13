"""Optional all-pixel UHD MaxRGB reducer. The export engine owns cancellation."""
from pathlib import Path


HELPER = Path(__file__).resolve().parent / "bin" / "light" / "light_native.exe"
LIBRARIES = ("avcodec-62.dll", "avformat-62.dll", "avfilter-11.dll", "avutil-60.dll",
             "swscale-9.dll", "swresample-6.dll")


def scan(encoded, canvas, rect, chroma, total, run, progress):
    """Return every frame's (peak, mean), or None to use the reference pipeline."""
    left, top, width, height = rect
    import gpu_static
    strict = gpu_static.required(run)
    if (tuple(canvas) != (3840, 2160) or width % 8 or chroma not in ("left", "topleft")
            or Path(encoded).suffix.lower() != ".hevc"
            or not strict and (not HELPER.is_file() or not all((HELPER.parent / name).is_file() for name in LIBRARIES))):
        if strict:
            raise gpu_static.GpuLightRequired("逐帧 GPU 测光不支持该画布、色度或文件类型。")
        return None

    def collect(helper, source, expected, report):
        rows = []

        def accept(line):
            if gpu_static.storage_error(line):
                raise OSError(5, line)
            if strict and line == gpu_static.BUSY:
                raise gpu_static.GpuBusy(line)
            frame, peak, mean = line.split()
            peak, mean = float(peak), float(mean)
            if not (int(frame) == len(rows) < expected and 0 <= peak <= 10000 and 0 <= mean <= peak + 1e-6):
                raise ValueError("Invalid native light record")
            rows.append((peak, min(peak, mean)))
            if report and len(rows) % 16 == 0 and len(rows) < expected:
                report(len(rows), expected, "light")

        if report:
            report(0, expected, "light")
        run([helper, source, expected, left, top, width, height, chroma], accept, collect=False)
        if len(rows) != expected:
            raise ValueError("Missing decoded frames")
        return rows

    if strict:
        rows = gpu_static.strict_scan(encoded, rect, chroma, total, run, progress, HELPER, LIBRARIES, collect)
        run.light_backend = "nvdec_cuda"
        if progress:
            progress(total, total, "gpu_light")
        return rows

    rows = None
    if HELPER.with_name("light_gpu.exe").is_file() and gpu_static.eligible(encoded, rect, chroma, total, run):
        from gpu_wait import measurement_turn
        waiting = (lambda: progress(0, total, "gpu_light_queue")) if progress else None
        with measurement_turn(total, getattr(run, "cancel", None), waiting) as allowed:
            if allowed:
                rows = gpu_static.calibrated(encoded, rect, chroma, total, run, progress, HELPER, LIBRARIES, collect)
    if rows is None:
        try:
            rows = collect(HELPER, encoded, total, progress)
        except InterruptedError:
            raise
        except (OSError, RuntimeError, ValueError, OverflowError) as exc:
            if gpu_static.storage_error(exc):
                raise
            return None
    elif hasattr(run, "gpu_picture"):
        run.light_backend = "nvdec_cuda"
    if progress:
        progress(total, total, "light")
    return rows


def candidates(rows, peak, mean):
    """Keep both extrema and conservative guard bands for the reference passes."""
    # The original LUT guard is 0.02 nit. Allow additional headroom for
    # floating point at high PQ levels. A 10000-nit clipped peak must be
    # confirmed again in each reference pass before accepting the result.
    dp, dm = max(0.25, peak * 0.001), max(0.25, mean * 0.001)
    selected = {i for i, (p, m) in enumerate(rows)
                if m >= mean - dm or (peak < 10000 and p >= peak - dp)}
    if peak == 10000:
        selected.add(next(i for i, (p, _) in enumerate(rows) if p == peak))
    # Avoid overly long filter expressions and pathological filter graphs.
    if len(selected) >= len(rows) or len(selected) > 512:
        return None
    return sorted(selected)


def agrees(reference, peak, mean):
    p, m = reference
    return abs(p - peak) <= 0.05 and abs(m - mean) <= 0.05 and (peak < 10000 or p == peak)
