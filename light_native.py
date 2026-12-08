"""Optional all-pixel UHD MaxRGB reducer. The export engine owns cancellation."""
from pathlib import Path


HELPER = Path(__file__).resolve().parent / "bin" / "light" / "light_native.exe"
LIBRARIES = ("avcodec-62.dll", "avformat-62.dll", "avfilter-11.dll", "avutil-60.dll",
             "swscale-9.dll", "swresample-6.dll")


def scan(encoded, canvas, rect, chroma, total, run, progress):
    """Return every frame's (peak, mean), or None to use the reference pipeline."""
    left, top, width, height = rect
    if (tuple(canvas) != (3840, 2160) or width % 8 or chroma not in ("left", "topleft")
            or Path(encoded).suffix.lower() != ".hevc" or not HELPER.is_file()
            or not all((HELPER.parent / name).is_file() for name in LIBRARIES)):
        return None
    rows = []

    def accept(line):
        frame, peak, mean = line.split()
        peak, mean = float(peak), float(mean)
        if not (int(frame) == len(rows) < total and 0 <= peak <= 10000 and 0 <= mean <= peak + 1e-6):
            raise ValueError("Invalid native light record")
        rows.append((peak, min(peak, mean)))
        if progress and len(rows) % 16 == 0 and len(rows) < total:
            progress(len(rows), total, "light")

    try:
        # The helper checks OS and CPU AVX2 support before running vector code.
        if progress:
            progress(0, total, "light")
        run([HELPER, encoded, total, left, top, width, height, chroma], accept, collect=False)
    except InterruptedError:
        raise
    except (OSError, RuntimeError, ValueError, OverflowError):
        return None
    if len(rows) != total:
        return None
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
