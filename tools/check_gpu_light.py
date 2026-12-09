"""Check the installed public GPU measurement path against every AVX2 reference row."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine
import light_native


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Locally authored 3840x2160 Main10 PQ HEVC elementary stream")
    parser.add_argument("frames", type=int)
    parser.add_argument("--crop", action="store_true", help="Use 480-pixel side mattes")
    args = parser.parse_args()
    rect = (480,0,2880,2160) if args.crop else (0,0,3840,2160)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "picture.hevc"
        shutil.copyfile(args.source, path)
        with path.open("rb") as source:
            fingerprint = hashlib.file_digest(source, "sha256").hexdigest()
        result = {}
        rows = {}
        for mode in ("reference", "candidate"):
            runner = engine._Runner(None)
            if mode == "candidate":
                runner.gpu_picture = (path, fingerprint)
            start = time.monotonic()
            rows[mode] = light_native.scan(path,(3840,2160),rect,"topleft",args.frames,runner,None)
            result[mode+"_seconds"] = round(time.monotonic()-start,3)
            if rows[mode] is None:
                raise SystemExit("The native reference cannot measure this input.")
        if not getattr(runner,"light_backend",None):
            raise SystemExit("GPU unavailable, occupied or calibration failed. CPU fallback is active.")
        if rows["reference"] != rows["candidate"]:
            raise SystemExit("GPU/reference rows differ.")
        raw = "".join(f"{i} {p:.6f} {m:.6f}\r\n" for i,(p,m) in enumerate(rows["reference"]))
        result.update(frames=len(rows["reference"]),rect=rect,identical=True,
                      rows_sha256=hashlib.sha256(raw.encode("ascii")).hexdigest())
        print(json.dumps(result))


if __name__ == "__main__":
    main()
