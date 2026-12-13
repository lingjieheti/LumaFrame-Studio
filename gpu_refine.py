"""Certify whole-nit metadata from the pinned CUDA ST 2084 reduction."""
import math


UNIFORM_MARGIN = 0.006


def _margin(value):
    # For the same reconstructed float32 RGB planes in tools/light_gpu/reduce.cu:
    # rounding pq*65535 shifts PQ by < 3e-8. Below PQ .5 the EOTF slope
    # is < 925, above it the log slope is < 21. Splitting at .5 gives
    # < .000028 + 6.4e-7 * luminance nits of index error. Interpolation
    # adds < .000035 (curvature < 1.2e6). Table rounding and FP32 ops
    # add < 3.1e-7 relative, FP64 reduction and formatting < .000004.
    # Leave headroom to express the bound in terms of the reported value.
    # The affine bound survives averaging and both endpoints are increasing,
    # so it also covers a change of the maximizing pixel or frame. Apply
    # the independent uniform cap *after* averaging.
    return min(UNIFORM_MARGIN, 0.00010 + 0.0000012 * value)


def _interval(value, minimum, margin):
    low = math.ceil(math.nextafter(value - margin, -math.inf))
    high = math.ceil(math.nextafter(value + margin, math.inf))
    return max(minimum, low), min(10000, max(minimum, high))


def certify(peak, mean, *, refine=True, audit=None):
    """Try the uniform bound first. Never choose between two possible ceilings."""
    if not 0 <= mean <= peak <= 10000:
        raise ValueError("GPU 测光返回了无效的亮度极值。")
    levels, margins = [], []
    for value, minimum in ((peak, 0), (mean, 1)):
        margin = UNIFORM_MARGIN
        low, high = _interval(value, minimum, margin)
        if peak and low != high and refine:
            margin = _margin(value)
            low, high = _interval(value, minimum, margin)
        if peak and low != high:
            raise ValueError(
                f"GPU 测光误差范围跨越整数亮度边界。峰值 {peak:.6f} nit，最高帧平均值 {mean:.6f} nit。")
        # Preserve the all-black result and minimum positive MaxFALL.
        levels.append(high if peak else 0)
        margins.append(margin)
    if audit is not None:
        audit.update(rounding_margin_nits=max(margins), peak_margin_nits=margins[0],
                     mean_margin_nits=margins[1], rounding_refined=min(margins) < UNIFORM_MARGIN)
    return tuple(levels)
