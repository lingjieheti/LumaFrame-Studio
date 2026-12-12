"""Restore the legacy Matroska Language field without changing LanguageIETF."""

import re


def restore(original, candidate, run, inventory, tool):
    if original["container"].get("type") != "Matroska":
        return

    def auxiliary(identification):
        return [track for track in identification["tracks"] if track["type"] in {"audio", "subtitles"}]

    source_tracks = auxiliary(original)
    if not any(track["properties"].get("language") not in (None, "", "und") for track in source_tracks):
        return
    output_tracks = auxiliary(inventory(candidate, run))
    if len(source_tracks) != len(output_tracks):
        raise ValueError("封装后音轨或字幕轨数量变化，无法还原原始语言标签。")

    edits = []
    expected = {}
    output_uids = [track["properties"].get("uid") for track in output_tracks]
    for before, after in zip(source_tracks, output_tracks):
        source = before["properties"]
        output = after["properties"]
        language = source.get("language")
        if language in (None, "", "und") or language == output.get("language"):
            continue
        uid = source.get("uid")
        if (not re.fullmatch(r"[a-z]{3}", language) or type(uid) is not int or uid <= 0
                or uid != output.get("uid") or output_uids.count(uid) != 1
                or (before["type"], before["codec"]) != (after["type"], after["codec"])):
            raise ValueError("无法确认需要还原语言标签的 Matroska 副轨。")
        # MKVToolNix rebuilds Language from LanguageIETF while muxing. Edit only
        # the legacy tag of the corresponding TrackUID after the mux is complete.
        edits += ["--edit", f"track:={uid}", "--set", f"language={language}"]
        expected[uid] = (language, output.get("language_ietf"))

    if edits:
        run([tool("mkvpropedit"), candidate, "--abort-on-warnings", "--disable-language-ietf",
             "--normalize-language-ietf", "off", *edits])
        verified = {
            track["properties"].get("uid"): (track["properties"].get("language"),
                                             track["properties"].get("language_ietf"))
            for track in auxiliary(inventory(candidate, run))
        }
        if any(verified.get(uid) != pair for uid, pair in expected.items()):
            raise ValueError("Matroska 副轨语言标签回读校验失败。")
