"""Publish one verified, default-tagged soft subtitle beside a finished MKV.

The video and original subtitles are read-only. This step never runs on picture
caches or sample clips, and is safe to repeat after interrupted publication.
"""
import json
import os
import re
import tempfile
from pathlib import Path

import engine
import disk_reserve
import soft_pgs
import soft_streams
import soft_text
from library_catalog import canonical_library_path

_CODECS = {"subrip": "srt", "ass": "ass", "ssa": "ssa", "hdmv_pgs_subtitle": "sup"}
_MARK = "Soft-柔光"
_OWN = re.compile(r"\.Soft-柔光\.([a-z]{2,3})(\.default)?\.(ass|sup)", re.I)
_PARTIAL = re.compile(r"forced|\bsigns?\b|commentary|强制|強制|解说|註釋|注释|仅特效|仅对白外|仅招牌", re.I)
_ZH = re.compile(r"中文|中英|双语|雙語|简|簡|繁|国语|國語|\b(?:chi|zh|zho|chs|cht|zhs|zht|cmn|hans|hant|chinese)\b", re.I)
_LABEL = re.compile(r"(?:[. _-](?:zh|chi|zho|chs|cht|zhs|zht|cmn|hans|hant|cn|tw|hk|en|eng|ja|jpn|ko|kor|"
                    r"es|spa|de|ger|deu|fr|fra|fre|it|ita|ru|rus|pt|por|und|chinese|english|default|sdh|"
                    r"简体|繁体|中文|简中|繁中|中英|双语|简英|繁英))+")
_ALIASES = {"eng": "en", "deu": "de", "ger": "de", "fra": "fr", "fre": "fr",
            "jpn": "ja", "kor": "ko", "spa": "es", "ita": "it", "rus": "ru", "por": "pt"}
_TIME = r"(\d{1,3}):([0-5]\d):([0-5]\d)[,.](\d{1,3})"
_TIMING = re.compile(_TIME + r"\s*-->\s*" + _TIME + r"(?:\s+.*)?")


def _language(code, title):
    code = code.lower().split("-")[0]
    if _ZH.search(code + " " + title.replace("_", " ")):
        return "zh"
    if code in ("eng", "en") or re.search(r"\benglish\b|英文", title, re.I):
        return "en"
    return _ALIASES.get(code, code if re.fullmatch("[a-z]{2,3}", code) else "und")


def _rank(lang, title, flags, external):
    score = 25 * bool(flags.get("default")) + 30 * external
    if re.search(r"简|簡|simplified|chs|hans|zhs", title, re.I):
        score += 55
    if re.search(r"繁|正體|traditional|cht|hant", title, re.I):
        score -= 30
    if re.search("cantone|yue|粵|粤|香港|hong kong", title, re.I):
        score -= 75
    if flags.get("hearing_impaired"):
        score -= 4
    return {"zh": 3, "en": 2, "und": 0}.get(lang, 1), score


def _identity(file):
    if not file.is_file() or canonical_library_path(file, strict=True) != file:
        raise ValueError("字幕或视频路径已改变")
    st = file.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _read(file):
    limit = (256 if file.suffix.lower() == ".sup" else 24) << 20
    identity = _identity(file)
    if not 0 < identity[2] <= limit:
        raise ValueError("外挂字幕为空或超出大小限制")
    data = file.read_bytes()
    if identity != _identity(file):
        raise ValueError("读取过程中字幕已更改")
    return data


def _srt(data):
    def millis(h, m, s, f):
        return ((int(h)*60 + int(m))*60 + int(s))*1000 + int(f.ljust(3, "0"))

    raw = soft_text._decode(data).replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    for entry in re.split(r"\n[ \t]*\n+", raw.strip()):
        lines = entry.strip().split("\n")
        if lines[0].strip().isdigit():
            lines.pop(0)
        timing = _TIMING.fullmatch(lines[0].strip()) if len(lines) >= 2 else None
        if not timing or "\x00" in entry or "\ufffd" in entry:
            raise ValueError("外挂 SRT 的时间轴或文本无效")
        start = millis(*timing.groups()[:4])
        end = millis(*timing.groups()[4:])
        if end <= start or any("-->" in line for line in lines[1:]):
            raise ValueError("外挂 SRT 的起止时间无效")
        yield start, end-start, "\n".join(lines[1:]).encode()


def _external(video):
    """Only same-stem files with language/role suffixes, never another episode."""
    paths = [video.parent]
    for path in video.parent.iterdir():
        if path.name.lower() in {"subs", "subtitles", "字幕", "外挂字幕"} and path.is_dir():
            if canonical_library_path(path, strict=True) == path:
                paths.append(path)
    for folder in paths:
        for file in sorted(folder.iterdir()):
            ext = file.suffix.lower()[1:]
            if ext not in {"ass", "ssa", "srt", "sup"}:
                continue
            if file.stem[:len(video.stem)].casefold() != video.stem.casefold():
                continue
            tail = file.stem[len(video.stem):].lower()
            if tail and not _LABEL.fullmatch(tail):
                continue
            words = [t for t in re.split("[. _-]", tail) if t and t not in ("default", "sdh", "hi")]
            lang = _language(words[0] if words else "", " ".join(words))
            if lang == "und" and ext != "sup":
                sample = soft_text._decode(_read(file))[:65536]
                if re.search(r"[\u3040-\u30ff]", sample):
                    lang = "ja"
                elif re.search(r"[\u4e00-\u9fff]", sample):
                    lang = "zh"
            flags = {"default": "default" in tail, "hearing_impaired": "sdh" in tail}
            yield _rank(lang, tail, flags, True), lang, ext, file


def _probe(path, cancel, codec=None):
    options = (["-f", codec, "-count_packets", "-show_entries", "stream=codec_name,nb_read_packets"]
               if codec else ["-probesize", "4M", "-analyzeduration", "2000000", "-show_streams"])
    return json.loads(engine._Runner(cancel)([
        engine._tool("ffprobe"), "-v", "error", *options, "-of", "json", path
    ]))["streams"]


def _candidates(dest, source, cancel):
    for video in dict.fromkeys([dest, source]):
        if video:
            yield from _external(video)
    streams = _probe(dest, cancel)
    if not any(s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic") for s in streams):
        raise ValueError("没有找到成片视频轨")
    for track in streams:
        codec = _CODECS.get(track.get("codec_name"))
        if not codec or track["codec_type"] != "subtitle":
            continue
        flags, tags = track.get("disposition", {}), track.get("tags", {})
        title = tags.get("title", "")
        if flags.get("forced") or flags.get("comment") or _PARTIAL.search(title.replace("_", " ")):
            continue
        code = tags.get("language", "")
        lang = _language(code, title)
        yield _rank(lang, title + " " + code, flags, False), lang, codec, track


def _convert(dest, codec, track, cancel):
    if isinstance(track, Path):
        data = _read(track)
        if codec == "sup":
            return soft_pgs.dim_sup(data)
        if codec == "srt":
            return soft_text.make_ass(_srt(data), codec)
        return soft_text.soften_ass(data)
    packets, header = soft_streams.packets(dest, track, cancel=cancel)
    if codec != "sup":
        return soft_text.make_ass(packets, codec, header)
    data, stats = soft_pgs.make_sup(packets)
    if soft_pgs.verify_sup(packets, data) != stats:
        raise ValueError("图形字幕回读不一致")
    return data, stats


def _validate(file, codec, data, cancel):
    if codec == "ass":
        checked, stats = soft_text.soften_ass(data)
        expected = "ass", stats["events"]
    else:
        checked, stats = soft_pgs.dim_sup(data)
        expected = "hdmv_pgs_subtitle", stats["segments"]
    if checked != data:
        raise ValueError("柔光字幕回读不一致")
    stream, = _probe(file, cancel, codec)
    if (stream["codec_name"], int(stream["nb_read_packets"])) != expected:
        raise ValueError("柔光字幕的格式或条目数与预期不符")


def _existing(dest, cancel):
    hits = []
    for file in dest.parent.iterdir():
        if file.name[:len(dest.stem)].casefold() != dest.stem.casefold():
            continue
        match = _OWN.fullmatch(file.name[len(dest.stem):])
        if match:
            hits.append((file, match))
    if len(hits) > 1:
        raise ValueError("存在多个柔光版本，已保留原文件，请检查默认字幕")
    if hits:
        file, match = hits[0]
        lang, default, codec = match.groups()
        _validate(file, codec.lower(), _read(file), cancel)
        return dict(status="existing", preferred=bool(default), path=str(file),
                    language=lang.lower(), codec=codec.lower())


def _publish(target, data, codec, dest, before, cancel):
    disk_reserve.check(dest.parent, len(data) + (1 << 20), configured_only=True)
    handle = tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".lf-sub-", suffix=".tmp", delete=False)
    tmp = Path(handle.name)
    try:
        with handle as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if tmp.read_bytes() != data:
            raise ValueError("柔光字幕写入不完整")
        _validate(tmp, codec, data, cancel)
        engine._check_cancel(cancel)
        if before != _identity(dest):
            raise ValueError("生成字幕期间成片已更改")
        if os.name == "nt":
            os.rename(tmp, target)  # Never replace an existing path on Windows.
        else:
            os.link(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _optimize(path, source, cancel):
    dest = canonical_library_path(path, strict=True)
    before = _identity(dest)
    if dest.suffix.lower() != ".mkv":
        raise ValueError("请选择已导出的 MKV 成片")
    with dest.open("rb") as stream:
        if stream.read(4) != b"\x1aE\xdf\xa3":
            raise ValueError("无效的 MKV 文件")
    engine._check_cancel(cancel)
    existing = _existing(dest, cancel)
    if existing:
        return existing
    original = canonical_library_path(source, strict=True) if source else None
    choice = max(_candidates(dest, original, cancel), default=None, key=lambda item: item[0])
    if choice is None:
        return dict(status="skipped", reason="没有可处理的完整字幕", preferred=False)
    _, lang, input_codec, track = choice
    data, stats = _convert(dest, input_codec, track, cancel)
    codec = "sup" if input_codec == "sup" else "ass"
    if not (stats.get("changed_entries") or stats.get("changed_colors") or stats.get("already_soft")):
        return dict(status="skipped", reason="原字幕亮度已较低", preferred=False, language=lang)
    target = dest.with_name(f"{dest.stem}.{_MARK}.{lang}.default.{codec}")
    _publish(target, data, codec, dest, before, cancel)
    return dict(status="created", path=str(target), preferred=True, language=lang,
                codec=codec, stats=stats)


def optimize(path, source=None, *, cancel=None):
    """Post-delivery failures must never invalidate a verified video."""
    try:
        return _optimize(path, source, cancel)
    except Exception as exc:
        return dict(status="warning", preferred=False, reason=str(exc)[:500] or type(exc).__name__)


def after_export(report, source, *, cancel=None):
    result = optimize(report["path"], source, cancel=cancel)
    report["soft_subtitles"] = result
    if result["status"] == "warning" and "metadata" in report:
        report["metadata"].setdefault("warnings", []).append("柔光字幕 · " + result["reason"])


def main(args):
    if len(args) != 1:
        raise SystemExit("LumaFrame --soft-subtitles <video.mkv>")
    result = optimize(args[0])
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["status"] == "warning" else 0
