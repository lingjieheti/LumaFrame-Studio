"""Resume verified stages of a 4K dual-layer Profile 7 MEL export."""
import hashlib
import json
import os
from pathlib import Path
from contextlib import contextmanager
import shutil
import sys
import tempfile

import engine
from mel import base, layers, mux
from mel.dynamic_hdr import verify_final_hdr10plus


def stage_main(argv):
    """Run long-lived codec tools in the worker tree monitored by the queue."""
    stage, source, media, candidate, output = argv
    from mel import telemetry
    telemetry.enabled = True
    if stage == "layers":
        result = layers.build(Path(source), Path(media), Path(candidate))
    elif stage == "mux":
        result = mux.mux_episode(Path(source), Path(media), Path(candidate))
    else:
        raise ValueError("Unknown MEL stage")
    with Path(output).open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False)
    return 0


def _run_stage(stage, source, media, candidate, folder, cancel, progress, percent):
    output = folder / (stage + "-result.json")
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False):
        cmd += ["-B", str(Path(__file__).with_name("main.py"))]
    def relay(line):
        if line.startswith("mel_progress "):
            key, label, done, total = json.loads(line[len("mel_progress "):])
            if hasattr(progress, "stage"):
                progress.stage(key, done, total, "bytes")
            progress(percent, label)
    engine._Runner(cancel)([*cmd, "--mel-stage", stage, source, media, candidate, output], relay, collect=False)
    return json.loads(output.read_bytes())


def _identity(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def _digest(path, cancel, progress, bounds):
    size = path.stat().st_size
    stage = engine._Stage(progress, "checkpoint_" + path.suffix[1:], "校验阶段文件", "bytes", *bounds)
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(4 * 1024 * 1024):
            engine._check_cancel(cancel)
            digest.update(block)
            stage(stream.tell(), size)
    return digest.hexdigest()


def _write_json(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as out:
        tmp = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class _BaseProgress:
    def __init__(self, callback):
        self.callback = callback

    def __call__(self, percent, message):
        self.callback(min(69, percent * .69), message)

    def stage(self, key, done, total, unit):
        if hasattr(self.callback, "stage"):
            self.callback.stage(key, done, total, unit)


@contextmanager
def _scratch(work, name):
    # The checked source.json binds this private directory to one queue item.
    # A power cut may leave the last attempt's unverified intermediate files.
    folder = work / (name + ".work")
    if folder.exists():
        if folder.parent != work or folder.resolve() != folder or not folder.is_dir():
            raise ValueError("阶段暂存目录重定向或不是目录。")
        shutil.rmtree(folder)
    folder.mkdir()
    try:
        yield folder
    finally:
        if folder.resolve() == folder and folder.parent == work:
            shutil.rmtree(folder)


def _checkpoint(work, name, suffix, build, cancel, progress, bounds):
    """Only accept a completed file with its exact readback digest and verification data."""
    artifact, receipt = work / (name + suffix), work / (name + ".json")
    if receipt.is_file():
        record = json.loads(receipt.read_bytes())
        if (_identity(artifact) != record["identity"] or
                _digest(artifact, cancel, progress, bounds) != record["sha256"]):
            raise ValueError("已保存的阶段文件校验失败：" + name)
        return artifact, record["proof"]
    if artifact.exists():
        # Only this job owns this pair of fixed paths. An interrupted publication
        # without a matching receipt is rebuilt from the last verified stage.
        artifact.unlink()
    with _scratch(work, name) as folder:
        candidate = folder / artifact.name
        proof = build(folder, candidate)
        digest = _digest(candidate, cancel, progress, bounds)
        os.rename(candidate, artifact)
        _write_json(receipt, {"identity": _identity(artifact), "sha256": digest, "proof": proof})
    return artifact, proof


def _render(source, dest, work, mode, progress, cancel, target, sdr_mapping, speed, picture_ready):
    binding = {"schema": 1, "source": str(source), "identity": _identity(source),
               "target": target, "mode": mode, "mapping": sdr_mapping, "speed": speed}
    live_scaler = None
    if mode == "sdr_live":
        if target != "newdv" or sdr_mapping != "expand":
            raise ValueError("压缩真人 SDR 需要新制杜比视界和固定高光扩展。")
        progress(0, "抽查真人 SDR 片源的压缩程度")
        live_scaler = base.select_live_scaler(source, cancel)
        binding["scaler"] = live_scaler
    owner = work / "source.json"
    if owner.is_file():
        if json.loads(owner.read_bytes()) != binding:
            raise ValueError("恢复目录与本次片源或制作设置不匹配。")
    elif any(work.iterdir()):
        raise FileExistsError("恢复目录已包含其他文件。")
    else:
        _write_json(owner, binding)
    def release_encoder():
        nonlocal picture_ready
        if picture_ready is not None:
            picture_ready()
            picture_ready = None
    def picture_stage(build):
        cached = _checkpoint(work, "picture", ".hevc", build, cancel, progress, (25, 26))
        release_encoder()
        return cached
    def make_base(folder, out):
        kwargs = {"live_scaler": live_scaler} if live_scaler else {}
        return base.build(source, out, _BaseProgress(progress), cancel, picture_stage, **kwargs)
    master, bl = _checkpoint(work, "base", ".mkv", make_base, cancel, progress, (69, 71))
    if not bl.get("verified") or (bl["width"], bl["height"]) != (3840, 2160):
        raise ValueError("4K 基础层未通过验收。")
    if live_scaler and any(bl.get(k) != v for k,v in live_scaler.items()):
        raise ValueError("已保存的基础层与本次缩放器不匹配。")
    release_encoder()
    for name in ("picture.hevc", "picture.json"):
        (work / name).unlink(missing_ok=True)

    progress(72, "生成并逐帧核验 MEL 增强层")
    def make_layers(folder, out):
        return _run_stage("layers", master, folder / "layers", out, folder, cancel, progress, 74)
    dual, el = _checkpoint(work, "dual", ".hevc", make_layers, cancel, progress, (83, 86))
    if not (el.get("same_picture_structure") and el.get("metadata_roundtrip")
            and el["frames"] == el["verified_flat_frames"] == bl["frame_count"]
            and el["original_rpu_sha256"] == bl["rpu_sha256"]):
        raise ValueError("增强层的画面结构、显示帧数或杜比元数据与基础层不符。")

    engine._check_cancel(cancel)
    progress(87, "封装并回读双层视频、音字幕和章节")
    with _scratch(work, "mux") as folder:
        candidate = folder / "final.mkv"
        result = _run_stage("mux", master, dual, candidate, folder, cancel, progress, 90)
        if not (result["verified"] and result["profile"] == 7 and result["enhancement"] == "MEL"
                and result["frames"] == bl["frame_count"] and result["layer_signatures"]["rpu"] == el["rpu_sha256"]):
            raise ValueError("成片双层杜比回读未通过。")
        if bl.get("hdr10plus"):
            result["hdr10plus"] = verify_final_hdr10plus(candidate, bl, folder)
        engine._check_cancel(cancel)
        if _identity(source) != binding["identity"]:
            raise ValueError("原片在制作期间发生变化。")
        if os.name == "nt":
            os.rename(candidate, dest)
        else:
            os.link(candidate, dest)
    result.update(path=str(dest), destination=str(dest), width=3840, height=2160,
                  frame_count=bl["frame_count"], output_dv_profile=7, enhancement_layer="MEL",
                  audio_count=bl["audio_count"], subtitle_count=bl["subtitle_count"])
    if live_scaler:
        result.update(live_scaler, mode="sdr_live")
    for name in ("base.mkv", "base.json", "dual.hevc", "dual.json", "source.json"):
        try:
            (work / name).unlink(missing_ok=True)
        except OSError:
            pass  # Publication has already succeeded.
    progress(100, "4K 双层杜比成片已验收")
    return result


def render(source, destination, mode, progress, cancel, *, target, sdr_mapping="expand",
           speed="quality", workspace=None, picture_ready=None):
    source = Path(source).resolve(strict=True)
    dest = Path(destination).resolve()
    if source == dest or dest.exists() or dest.suffix.lower() != ".mkv" or not dest.parent.is_dir():
        raise FileExistsError("请选择独立的全新 MKV 输出路径。")
    if workspace is None:
        with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".lumaframe-mel-") as folder:
            return _render(source, dest, Path(folder), mode, progress, cancel, target, sdr_mapping, speed, picture_ready)
    work = Path(workspace).absolute()
    if work.is_symlink() or (hasattr(work, "is_junction") and work.is_junction()):
        raise ValueError("无法使用重定向的恢复目录。")
    work.mkdir(parents=True, exist_ok=True)
    return _render(source, dest, work, mode, progress, cancel, target, sdr_mapping, speed, picture_ready)
