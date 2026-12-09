"""Preserve HDR10+ by matching the metadata of every display frame."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from ai import app_dir
from engine import _tool
HDR_TOOL = app_dir() / "bin/hdr10plus_tool.exe"

def _run(*arguments):
    command = list(map(str, arguments))
    completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    output = completed.stdout.decode("utf-8", errors="replace")
    if completed.returncode:
        raise RuntimeError(f"{Path(command[0]).name} failed ({completed.returncode}): {output[-2000:]}")
    return output


def _sha(path):
    with Path(path).open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _publish_copy(source, output):
    if source.resolve() == output.resolve():
        return
    if output.exists():
        raise FileExistsError(output)
    try:
        os.link(source, output)
    except OSError:
        shutil.copyfile(source, output)


def _source_frames(source):
    if Path(source).stat().st_size < 200_000_000:
        # Stream-copy test excerpts can carry the original full episode's tags.
        count = _run(_tool("ffprobe"), "-v", "error", "-select_streams", "v:0", "-count_packets",
                     "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", source).strip()
        return int(count.split(",", 1)[0])
    metadata = json.loads(_run(_tool("ffprobe"), "-v", "error", "-select_streams", "v:0",
                               "-show_entries", "stream_tags=NUMBER_OF_FRAMES",
                               "-of", "json", source))
    count = metadata["streams"][0].get("tags", {}).get("NUMBER_OF_FRAMES")
    return int(count) if count else None


def _check_hdr10plus_frames(path):
    # hdr10plus_tool v1.7.2 pretty-prints one property per line. Avoid loading the
    # whole episode JSON (tens of thousands of nested frame dictionaries) in RAM.
    next_index = 0
    with path.open("rb") as source:
        for line in source:
            if b'"SequenceFrameIndex"' in line:
                index = int(line.split(b":", 1)[1].strip().rstrip(b","))
                if index != next_index:
                    raise ValueError(f"Unexpected display frame {index} after {next_index - 1}")
                next_index += 1
            elif b'"NumberOfWindows"' in line and int(line.split(b":", 1)[1].strip().rstrip(b",")) != 1:
                raise ValueError("HDR10+ local windows require explicit geometry adjustment")
    if not next_index:
        raise ValueError("Missing per-frame HDR10+ metadata")
    return next_index


def ensure_hdr10plus(source_mkv, encoded_hevc, output_hevc, scratch, expected_frames=None):
    """Verify exact display-order source/encoded HDR10+ JSON and repair if needed.

    With output_hevc=None an exact encoder output is retained in place, and a
    repair is written to scratch if needed. Always consume the returned path.
    """
    source, encoded, work = Path(source_mkv), Path(encoded_hevc), Path(scratch)
    output = Path(output_hevc) if output_hevc else None
    if output and output.exists() and output.resolve() != encoded.resolve():
        raise FileExistsError(output)
    work.mkdir(parents=True, exist_ok=True)
    source_json, encoded_json = work / "source.hdr10plus.json", work / "encoded.hdr10plus.json"
    _run(HDR_TOOL, "extract", source, "-o", source_json)
    frames = _check_hdr10plus_frames(source_json)
    expected = expected_frames or _source_frames(source)
    if expected and frames != expected:
        raise ValueError(f"HDR10+ covers {frames} frames, but the video track has {expected}")
    original_digest = _sha(source_json)
    try:
        _run(HDR_TOOL, "extract", encoded, "-o", encoded_json)
        matching = encoded_json.is_file() and _sha(encoded_json) == original_digest
    except RuntimeError:
        matching = False
    selected = encoded
    if not matching:
        selected = work / "hdr10plus_repaired.hevc"
        _run(HDR_TOOL, "inject", encoded, "-j", source_json, "-o", selected)
        repaired_json = work / "repaired.hdr10plus.json"
        _run(HDR_TOOL, "extract", selected, "-o", repaired_json)
        if _sha(repaired_json) != original_digest:
            raise RuntimeError("Repaired HDR10+ does not match the source on every display frame")
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        _publish_copy(selected, output)
        selected = output
    return dict(frame_count=frames, sha256=original_digest,
                source_metadata_exact=True, repaired=not matching, path=str(selected))


def verify_final_hdr10plus(final_mkv, base_proof, scratch):
    """Read only the delivered video and match the source HDR10+ proof, per display frame."""
    if not isinstance(base_proof, dict):
        base_proof = json.loads(Path(base_proof).read_bytes())
    reference = base_proof.get("hdr10plus", {})
    expected_frames = base_proof.get("frame_count")
    expected_hash = reference.get("sha256", "")
    if (base_proof.get("verified") is not True
            or reference.get("source_metadata_exact") is not True
            or not isinstance(expected_frames, int) or expected_frames < 1
            or reference.get("frame_count") != expected_frames
            or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)):
        raise ValueError("Missing verified source HDR10+ frame count or SHA-256 in base proof")
    work = Path(scratch)
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hdr10plus-final-", dir=work) as tmp:
        readback = Path(tmp) / "final.json"
        _run(HDR_TOOL, "extract", final_mkv, "-o", readback)
        frames = _check_hdr10plus_frames(readback)
        digest = _sha(readback)
    if frames != expected_frames or digest != expected_hash:
        raise RuntimeError(f"Final HDR10+ failed source match: {frames}/{expected_frames} frames,"
                           f" SHA-256 {digest}/{expected_hash}")
    return dict(frame_count=frames, sha256=digest, source_metadata_exact=True)
