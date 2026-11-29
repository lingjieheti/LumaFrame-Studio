//!HOOK MAIN
//!BIND HOOKED
//!WIDTH OUTPUT.w
//!HEIGHT OUTPUT.h
//!DESC Reduce native PQ MaxRGB to per-tile maximum, minimum and mean

float sample_max_rgb(vec2 cell)
{
    vec3 rgb = HOOKED_tex((cell + 0.5) * HOOKED_pt).rgb;
    return clamp(max(rgb.r, max(rgb.g, rgb.b)), 0.0, 1.0);
}

vec4 hook()
{
    // Do the nonlinear max over RGB before any spatial averaging. Each tile
    // has equal area, even for raster dimensions that do not divide by eight:
    // boundary pixels contribute to the mean in proportion to their overlap.
    vec2 extent = HOOKED_size / target_size;
    ivec2 tile = ivec2(floor(HOOKED_pos * target_size));
    vec2 lo = vec2(tile) * extent;
    vec2 hi = min(vec2(tile + 1) * extent, HOOKED_size);
    // Accumulate differences from a real pixel: a flat tile then has exactly
    // zero offset, even when partial pixel weights are not exactly representable.
    ivec2 first = ivec2(floor(lo));
    float reference = sample_max_rgb(vec2(first));
    float minimum = reference, maximum = reference, weighted_offset = 0.0;
    for (int y = first.y; y < int(ceil(hi.y)); y++) {
        // The reference pixel already contributed its extrema and zero offset.
        int start_x = first.x + int(y == first.y);
        for (int x = start_x; x < int(ceil(hi.x)); x++) {
            vec2 cell = vec2(x, y);
            vec2 overlap = min(hi, cell + 1.0) - max(lo, cell);
            float value = sample_max_rgb(cell);
            minimum = min(minimum, value);
            maximum = max(maximum, value);
            weighted_offset += (value - reference) * overlap.x * overlap.y;
        }
    }
    vec2 size = hi - lo;
    float mean = clamp(reference + weighted_offset / (size.x * size.y), minimum, maximum);
    return vec4(maximum, minimum, mean, 1.0);
}
