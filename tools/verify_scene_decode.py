"""Compare the standard and NVDEC scene paths on one local, already encoded HEVC clip."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dovi
import engine
import hdr
import scene_decode


def compare(source, frames, area):
    if frames < 480 or not source.is_file() or source.suffix.lower() != ".hevc":
        raise ValueError("Supply a local UHD PQ HEVC stream of at least 480 frames.")
    reference = None
    for name in ("standard", "nvdec", "nvdec", "standard"):
        result = {}
        detect = hdr._shot_starts
        runner = engine._Runner(None)
        commands = []

        def capture(path, levels, **kwargs):
            result["tile_statistics"] = hashlib.sha256(levels.tobytes()).hexdigest()
            result["detection"] = hashlib.sha256(path.read_bytes()).hexdigest()
            return detect(path, levels, **kwargs)

        def run(args, *argv, **kwargs):
            if "-filter_complex" in args:
                commands.append("-hwaccel" in args)
            return runner(args, *argv, **kwargs)

        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            enabled = name == "nvdec"
            select = scene_decode.eligible if enabled else (lambda *a: False)
            with patch.object(scene_decode, "eligible", select), patch.object(hdr, "_shot_starts", capture):
                start = time.perf_counter()
                shots = hdr.measure_output(source, work, run, active_area=area, expected_frames=frames)
                elapsed = time.perf_counter() - start
            if commands != [enabled]:
                raise RuntimeError("NVDEC admission declined or decoder unavailable. No speed comparison.")
            result["shots"] = hashlib.sha256(json.dumps(shots, sort_keys=True).encode()).hexdigest()
            target = work / "test.rpu"
            dovi.generate_rpu_from_measurements(shots, target, work, runner, max_cll=1000,
                                                max_fall=400, active_area=area, canvas=(3840, 2160))
            result["rpu"] = hashlib.sha256(target.read_bytes()).hexdigest()
            if reference is None:
                reference = result
            if result != reference:
                raise ValueError("Mismatched fields: " + ", ".join(k for k in result if result[k] != reference[k]))
            print(json.dumps(dict(mode=name, seconds=elapsed, frames=frames, **result)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("frames", type=int)
    parser.add_argument("--pillarbox", action="store_true", help="Ignore exactly 480 columns at each side")
    args = parser.parse_args()
    compare(args.source.resolve(), args.frames, scene_decode.PILLARBOX if args.pillarbox else scene_decode.FULL)
