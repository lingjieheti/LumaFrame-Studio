"""Publish a new, verified MKV from a 4K MKV master and an authored P7 MEL stream.

The provided files are inputs only. Output is created exclusively after readback.
This validates media structure and preservation; it is not a Dolby certification.
"""
from collections import Counter
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import xml.etree.ElementTree as ET


import dovi
import engine
import profile7
from .matroska import lift
from ai import app_dir

MKVTOOLS = app_dir() / "bin/mkvtoolnix"


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def timeline(movie, video_index, indexes):
    """Read exact video times and digest *every* auxiliary packet, including clear events."""
    tracks = {idx: [hashlib.sha256(), 0] for idx in indexes}
    pictures = []
    args = [engine._tool("ffprobe"), "-v", "error", "-show_packets", "-show_data_hash", "sha256",
            "-show_entries", "packet=stream_index,pts_time,duration_time,data_hash:packet_side_data=",
            "-of", "xml", str(movie)]
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=errors, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        try:
            packets = None
            for event, element in ET.iterparse(child.stdout, events=("start", "end")):
                if event == "start" and element.tag == "packets":
                    packets = element
                if event != "end" or element.tag != "packet":
                    continue
                attrs = element.attrib
                idx = int(attrs["stream_index"])
                if idx == video_index:
                    pts = int(Decimal(attrs["pts_time"]) * 1000000)
                    length = attrs.get("duration_time")
                    pictures.append((pts, None if length is None else int(Decimal(length) * 1000000)))
                elif idx in tracks:
                    h, _ = tracks[idx]
                    h.update(("|".join(attrs.get(field, "") for field in
                              ("pts_time", "duration_time", "data_hash")) + "\n").encode("ascii"))
                    require("pts_time" in attrs and attrs.get("data_hash", "").startswith("SHA256:"),
                            f"Missing packet evidence for stream {idx}")
                    tracks[idx][1] += 1
                packets.clear()
        except BaseException:
            child.kill()
            raise
        if child.wait() != 0:
            errors.seek(0)
            raise RuntimeError(errors.read().decode("utf-8", errors="replace"))
    require(pictures and len(pictures) == len({pts for pts, _ in pictures}), "Invalid video PTS")
    return pictures, [(n, h.hexdigest()) for h, n in tracks.values()]


def xml_from(movie, mode):
    xml = subprocess.check_output([MKVTOOLS / "mkvextract.exe", movie, mode],
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return ET.fromstring(xml) if xml.strip() else ET.Element(mode.title())


def tag_subset(tags, technical):
    """Separate mkvmerge-generated track statistics from human-authored metadata."""
    root = ET.Element("Tags")
    for item in tags.findall("Tag"):
        tag = deepcopy(item)
        marker = next((s.findtext("String", "") for s in tag.findall("Simple")
                       if s.findtext("Name") == "_STATISTICS_TAGS"), None)
        names = set(marker.split()) if marker is not None else set()
        for s in tag.findall("Simple"):
            name = s.findtext("Name", "")
            generated = marker is not None and (name in names or name.startswith("_STATISTICS_"))
            if technical != generated:
                tag.remove(s)
        if tag.findall("Simple"):
            root.append(tag)
    return root


def canon(node):
    if not len(node):
        return node.tag, node.text or ""
    # mkvpropedit can materialize the implicit undetermined tag language.
    return node.tag, tuple(sorted(canon(child) for child in node if
        not (child.tag == "TagLanguageIETF" and child.text == "und" and
             node.findtext("TagLanguage", "und") == "und")))


def attachment_hashes(movie, inventory, work, run):
    results = Counter()
    for item in inventory.get("attachments", []):
        dest = work / f"attachment-{item['id']}.bin"
        run([MKVTOOLS / "mkvextract.exe", movie, "attachments", f"{item['id']}:{dest}"])
        results[(item.get("file_name"), item.get("content_type"), item.get("description"),
                 item.get("properties", {}).get("uid"), sha(dest))] += 1
        dest.unlink()
    return results


def input_signatures(raw, work, run):
    base, el, rpu = [work / n for n in ("expected-bl.hevc", "expected-el.hevc", "expected.rpu")]
    dovi._run(run, "demux", "-i", raw, "-b", base, "-e", el)
    dovi._run(run, "extract-rpu", "-i", el, "-o", rpu)
    result = {"bl": profile7.signature(base, None)[1], "el": profile7.signature(el, None)[1], "rpu": sha(rpu)}
    for item in (base, el, rpu):
        item.unlink()
    return result


def mux_episode(base_mkv, dual_hevc, destination, *, expected_hashes=None):
    source, raw = (Path(x).resolve(strict=True) for x in (base_mkv, dual_hevc))
    destination = Path(destination).resolve()
    require(source.suffix.lower() == ".mkv" and destination.suffix.lower() == ".mkv", "MKV required")
    require(not destination.exists() and len({source, raw, destination}) == 3, "Output path is occupied")
    run = engine._Runner(None)
    data = engine._probe(source, run)
    video = engine._video(data)
    original = engine._mkv_inventory(source, run)
    require(original["container"]["type"] == "Matroska" and
            [t["type"] for t in original["tracks"]].count("video") == 1, "Expected one Matroska video track")
    w, h = video["width"], video["height"]
    require((w, h) == (3840, 2160), "Expected an authored 3840 × 2160 base master")
    fps = video["avg_frame_rate"]

    def aux_ids(d):
        return [stream["index"] for stream in d["streams"] if stream["codec_type"] in ("audio", "subtitle", "data")]

    with tempfile.TemporaryDirectory(prefix=".p7-remux-", dir=destination.parent) as td:
        work = Path(td)
        out = work / "result.mkv"
        before, aux = timeline(source, video["index"], aux_ids(data))
        pts = sorted(before)
        signatures = dict(expected_hashes) if expected_hashes else input_signatures(raw, work, run)
        require(set(signatures) == {"bl", "el", "rpu"}, "Expected bl/el/rpu SHA-256 signatures")
        shell = work / "packetized.mkv"
        run([engine._tool("mkvmerge"), "-o", shell, "--default-duration", f"0:{fps}fps", raw])
        require(lift(source, shell, out) == len(pts), "Missing P7 pictures")
        shell.unlink()
        run([MKVTOOLS / "mkvpropedit.exe", out, "--add-track-statistics-tags"])
        require(canon(tag_subset(xml_from(source, "tags"), False)) ==
                canon(tag_subset(xml_from(out, "tags"), False)), "User-defined tags changed")
        inventory = engine._mkv_inventory(out, run)
        got = engine._probe(out, run)
        out_video = engine._video(got)
        record = profile7.config(out_video)
        profile7.validate_base(out_video, record)
        require((out_video["width"], out_video["height"]) == (w, h), "Resolution changed")
        after, aux_out = timeline(out, out_video["index"], aux_ids(got))
        require(before == after, "Coded-order frame PTS or duration changed")
        require(aux == aux_out, "An audio, subtitle or data packet changed bytes, PTS, duration or order")
        require(inventory["container"]["properties"]["duration"] == original["container"]["properties"]["duration"],
                "Segment duration changed")
        seeks = []
        for n in sorted(set((0,len(pts)//2, max(0,len(pts)-3)))):
            timestamp = f"{pts[n][0]/1000000 - float(data['format'].get('start_time') or 0):.6f}"
            def seek_hash(path):
                return run([engine._tool("ffmpeg"), "-v", "error", "-nostdin", "-ss", timestamp, "-i", path,
                            "-map", "0:v:0", "-frames:v", "1", "-pix_fmt", "yuv420p10le", "-f", "hash",
                            "-hash", "sha256", "-"]).strip()
            digest = seek_hash(source)
            require(digest.startswith("SHA256=") and digest != "SHA256="+hashlib.sha256(b"").hexdigest()
                    and digest == seek_hash(out), "Seeking failed to reproduce the base-layer picture")
            seeks.append({"seconds":timestamp,"sha256":digest[7:]})
        require(engine._static_hdr(source, video, run) == engine._static_hdr(out, out_video, run),
                "HDR10 mastering or content light metadata changed")
        def aux_formats(probe):
            return [tuple(s.get(key) for key in ("codec_type", "codec_name", "channels", "channel_layout",
                                                 "sample_rate", "bits_per_raw_sample"))
                    for s in probe["streams"] if s["index"] in aux_ids(probe)]
        require(aux_formats(data) == aux_formats(got), "An auxiliary codec or audio format changed")
        require(canon(xml_from(source, "chapters")) == canon(xml_from(out, "chapters")), "Chapter editions changed")
        originals = attachment_hashes(source, original, work, run)
        require(originals == attachment_hashes(out, inventory, work, run), "An attachment changed")
        for a, b in zip(original["tracks"], inventory["tracks"], strict=True):
            for field in ("uid", "language", "language_ietf", "track_name", "default_track", "enabled_track",
                          "forced_track", "flag_original", "flag_commentary", "flag_hearing_impaired",
                          "flag_visual_impaired", "flag_text_descriptions"):
                require(a["properties"].get(field) == b["properties"].get(field), f"Track {field} changed")
        readback = work / "readback"
        readback.mkdir()
        base, el, rpu, layer, count = profile7.prepare(out, out_video["index"], None, readback, w, h, len(pts),
                                                       engine._extract, engine._tool("ffprobe"), run)
        hashes = {"bl": profile7.signature(base, None)[1], "el": profile7.signature(el, None)[1], "rpu": sha(rpu)}
        require(hashes == signatures, "Mux readback changed the base, enhancement or per-frame RPU")
        require(layer == "MEL", f"Expected a P7 MEL render, received {layer}")
        fingerprint = sha(out)
        if os.name == "nt":
            os.rename(out, destination)
        else:
            os.link(out, destination)
    return dict(verified=True, path=str(destination), frames=count, profile=7, enhancement=layer,
                timestamps_identical=True, base_slices_identical=True, ancillary_packets=aux, attachments=sum(originals.values()),
                chapters=len(data.get("chapters", [])), seek_samples=seeks, layer_signatures=hashes, sha256=fingerprint)
