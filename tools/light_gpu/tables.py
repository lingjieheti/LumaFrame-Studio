"""Generate the fixed UHD Spline36 chroma reconstruction coefficients."""
import math
import struct


def spline(x):
    x = abs(x)
    if x >= 3:
        return 0.0
    part = int(x)
    a, b, c, d = [(1, -3/209, -453/209, 13/11), (0, -156/209, 270/209, -6/11), (0, 26/209, -45/209, 1/11)][part]
    t = x - part
    return a + t * (b + t * (c + t * d))


def coefficients(size, shift):
    for i in range(size*2):
        center = (i+0.5)/2 + shift
        f = center-3
        start = math.floor(f + (0.5 if f < 0 else 0.49999999999999994))
        values = [spline(start+k+0.5-center) for k in range(6)]
        row = {}
        for k, value in enumerate(values):
            p = start+k
            if p < 0: p = -1-p
            if p >= size: p = size*2-1-p
            row[p] = row.get(p, 0) + value / sum(values)
        left = min(min(row), size-6)
        weights = []
        error = 0
        for tap in range(6):
            ideal = row.get(left+tap, 0)-error
            rounded = struct.unpack("<f",struct.pack("<f",ideal))[0]
            error = float(rounded)-ideal
            weights.append(rounded)
        yield left, weights



def header(path):
    with path.open("w",encoding="ascii",newline="\n") as out:
        print("/* Generated Spline36 filter taps. */",file=out)
        print("typedef struct { int left; float w[6]; } ReconTap;",file=out)
        for size,shift,name in ((3840,.25,"horizontal"),(2160,.25,"vertical_topleft"),(2160,0.,"vertical_left")):
            print(f"static const ReconTap recon_{name}[{size}] = {{",file=out)
            for start,values in coefficients(size//2,shift):
                row=", ".join(float(v).hex()+"f" for v in values)
                print("    {"+str(start)+", {"+row+"}},",file=out)
            print("};",file=out)
