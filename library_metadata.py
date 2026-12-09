"""Collect Kodi sidecars for a verified media file in a separate, mirrored output tree."""

import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

from library_catalog import _redirected, _role, _SEASON, _VIDEO, output_relative


_SUBTITLES = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt", ".smi", ".sami"}
_IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".tbn"}
_ART = {"poster", "fanart", "banner", "thumb", "landscape", "clearlogo", "clearart",
        "logo", "discart", "disc", "characterart", "keyart", "folder"}
_SUB_DIRS = {"subs", "subtitles", "字幕", "外挂字幕"}
_SOURCE_NOTE = "Generated from local library names and episode numbering by LumaFrame Studio."
_TMDB_ID = re.compile(r"(?:\{tmdb(?:id)?[-= :]+([1-9]\d{0,9})\}|\[tmdb(?:id)?[-= :]+([1-9]\d{0,9})\])", re.I)
_TMDB_TERMS = "https://www.themoviedb.org/api-terms-of-use"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Neither API credentials nor art requests may follow an arbitrary host.


def _tmdb_request(url):
    api = url.startswith("https://api.themoviedb.org/3/")
    if not api and not url.startswith("https://image.tmdb.org/t/p/"):
        raise ValueError("Unexpected TMDB host")
    headers = {"User-Agent": "LumaFrame-Studio", "Accept": "application/json" if api else "image/jpeg"}
    if api:
        token = os.environ.get("TMDB_READ_TOKEN", "").strip()
        if not token or not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
            raise ValueError("TMDB read token unavailable")
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, headers=headers)
    limit = (4 if api else 12) * 1024 * 1024
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=6) as reply:
        data = reply.read(limit + 1)
    if len(data) > limit:
        raise ValueError("TMDB response too large")
    if api:
        return json.loads(data)
    if not data.startswith(b"\xff\xd8\xff") or not data.endswith(b"\xff\xd9"):
        raise ValueError("TMDB image is not JPEG")
    return data


def _bound_tmdb_id(labels, nfos, kind):
    ids = {int(a or b) for label in labels for a, b in _TMDB_ID.findall(label)}
    for path in nfos:
        if path is None:
            continue
        try:
            node = _nfo(path, "movie" if kind == "movie" else "tvshow")[0]
            if node is not None:
                for entry in node.findall("uniqueid"):
                    number = (entry.text or "").strip()
                    if entry.get("type", "").casefold() == "tmdb" and re.fullmatch(r"[1-9]\d{0,9}", number):
                        ids.add(int(number))
            else:
                url = path.read_bytes().strip().decode("ascii")
                match = re.fullmatch(r"https?://(?:www\.)?themoviedb\.org/" + kind
                                     + r"/([1-9]\d{0,9})(?:-[\w%-]+)?/?", url)
                if match:
                    ids.add(int(match[1]))
        except (OSError, ValueError):
            continue
    return ids.pop() if len(ids) == 1 else None


def _tmdb_nfo(tag, obj, link, season, episode):
    node = ET.Element(tag)
    node.append(ET.Comment("Source: TMDB " + link))
    values = {"title": obj.get("title") or obj.get("name"), "plot": obj.get("overview"),
              "originaltitle": obj.get("original_title") or obj.get("original_name")}
    date = obj.get("release_date") or obj.get("air_date") or obj.get("first_air_date")
    if date:
        values["aired" if episode is not None else "premiered"] = date
    if season is not None:
        values["season" if episode is not None else "seasonnumber"] = str(season)
    if episode is not None:
        values["episode"] = str(episode)
    for key, value in values.items():
        if isinstance(value, str) and value.strip():
            ET.SubElement(node, key).text = value
    ET.SubElement(node, "uniqueid", type="tmdb", default="true").text = str(obj["id"])
    ET.indent(node)
    return ET.tostring(node, encoding="utf-8", xml_declaration=True)


def _matches_season(name, number):
    """Check the selected season before copying directory-wide art."""
    if name.casefold() == "specials":
        return number == 0
    if match := re.search(r"\d+", name):
        return int(match.group()) == number
    chinese = re.fullmatch(r"第([零一二三四五六七八九十]+)季", name)
    if not chinese:
        return False
    digits = "零一二三四五六七八九"
    value = chinese[1]
    if "十" in value:
        tens, ones = value.split("十", 1)
        if any(part and (len(part) != 1 or part not in digits) for part in (tens, ones)):
            return False
        return 10 * (digits.index(tens) if tens else 1) + (digits.index(ones) if ones else 0) == number
    return len(value) == 1 and digits.index(value) == number


def _within(path, root):
    return path.is_relative_to(root) and all(
        not _redirected(p) for p in (path, *path.parents) if p.is_relative_to(root)
    )


def _paths(item, source_root, output_root, kept):
    src, dest = (Path(item[k]).absolute() for k in ("source", "destination"))
    if (source_root is None) != (output_root is None):
        raise ValueError("Supply both library roots")
    if source_root is None:
        relative = Path(item["relative"])
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError("Invalid relative media path")
        source_root = src.parents[len(relative.parts) - 1]
        output_root = dest.parents[len(relative.parts) - 1]
        if src.relative_to(source_root) != relative:
            raise ValueError("Source disagrees with the catalog")
    root, out = Path(source_root).absolute(), Path(output_root).absolute()
    if kept:
        if (not _within(src, root) or src.resolve() != src or not src.is_file()
                or src.relative_to(root) != Path(item["relative"])):
            raise ValueError("Invalid original for local sidecars")
        return src, root, root
    # Each directory below a root must remain in the selected library. Also reject
    # redirects above the roots that would alias the source and output trees.
    if (root.resolve() == out.resolve() or not _within(src, root) or not _within(dest, out)
            or out.resolve().is_relative_to(root.resolve()) != out.is_relative_to(root)
            or (not out.is_relative_to(root) and dest.resolve().is_relative_to(root.resolve()))
            or any(".." in p.parts for p in (src, dest, root, out))):
        raise ValueError("Source and destination must belong to distinct library directories")
    rel = src.relative_to(root)
    if rel != Path(item["relative"]) or dest.relative_to(out) != output_relative(item):
        raise ValueError("Sidecars require the catalog's mirrored relative path")
    if not src.is_file() or not dest.is_file():
        raise FileNotFoundError("Verified source or published destination is missing")
    return src, root, out


def _files(folder):
    return sorted((p for p in folder.iterdir() if not _redirected(p) and p.is_file()),
                  key=lambda p: (p.name.casefold(), p.name))


def _xml(root, title, identity, season=None, episode=None):
    node = ET.Element(root)
    node.append(ET.Comment(_SOURCE_NOTE))
    ET.SubElement(node, "title").text = title
    local_id = hashlib.sha256((root + "|" + identity).encode()).hexdigest()
    ET.SubElement(node, "uniqueid", type="local", default="true").text = local_id
    if episode is not None:
        ET.SubElement(node, "season").text = str(season)
        ET.SubElement(node, "episode").text = str(episode)
    ET.indent(node)
    return ET.tostring(node, encoding="utf-8", xml_declaration=True)


def _nfo(path, expected, season=None, episodes=()):
    """Return numbered episode XML for legacy bundles, otherwise a list of accepted nodes."""
    if path.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("NFO too large to identify")
    data = path.read_bytes()
    try:
        nodes = [ET.fromstring(data)]
    except ET.ParseError:
        if expected in ("movie", "tvshow") and re.fullmatch(rb"\s*https?://[^\s<>]+\s*", data):
            return [None]  # Kodi parsing NFO, copied verbatim.
        # Legacy Kodi v21 multi-episode sidecars have multiple top-level nodes.
        body = re.sub(rb"^(?:\xef\xbb\xbf)?\s*<\?xml[^?]*\?>", b"", data)
        try:
            nodes = list(ET.fromstring(b"<nfo>" + body + b"</nfo>"))
        except ET.ParseError as exc:
            raise ValueError("Unrecognized Kodi NFO") from exc
    if not nodes or any(node.tag != expected for node in nodes):
        raise ValueError("NFO media type differs from its file")
    if expected == "episodedetails":
        ids = []
        for node in nodes:
            s, e = node.findtext("season"), node.findtext("episode")
            if len(episodes) == 1 and s is None and e is None and len(nodes) == 1:
                continue  # The exact video stem binds a single unnumbered record.
            if s is None or e is None or not s.strip().isdigit() or not e.strip().isdigit():
                raise ValueError("Incomplete episode numbering")
            ids.append((int(s), int(e)))
        if ids and sorted(ids) != sorted((season, ep) for ep in episodes):
            raise ValueError("NFO episode numbers differ from the video")
    elif len(nodes) != 1:
        raise ValueError("Ambiguous NFO")
    elif expected == "season":
        declared = nodes[0].findtext("seasonnumber") or nodes[0].findtext("season")
        if declared and (not declared.strip().isdigit() or int(declared) != season):
            raise ValueError("NFO season differs from its folder")
    return nodes


def _write_new(target, source=None, data=None):
    """Publish without replacing anything, including when two workers share show art."""
    if os.path.lexists(target):
        return False
    # Keep the private intermediate on the same volume as the destination.
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".lumaframe-sidecar-", delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        if source is None:
            temp.write_bytes(data)
        else:
            shutil.copyfile(source, temp)
        try:
            if os.name == "nt":
                os.rename(temp, target)  # Windows rename is exclusive.
            else:
                try:
                    os.link(temp, target)
                except OSError as exc:
                    if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}:
                        raise
                    # Some external volumes support neither links nor POSIX exclusive rename.
                    with target.open("xb") as stream:
                        try:
                            with temp.open("rb") as original:
                                shutil.copyfileobj(original, stream)
                            stream.flush()
                        except OSError:
                            if target.stat().st_ino == os.fstat(stream.fileno()).st_ino:
                                target.unlink()
                            raise
        except FileExistsError:
            return False
        return True
    finally:
        temp.unlink(missing_ok=True)


def _complete_tmdb(item, media_type, labels, bindings, slots, fallback, out, root, publish, report, mapped):
    """Fill still-missing slots only. Look up the bound work and exact season/episode."""
    if item.get("tmdb_online") is not True:
        return
    if not os.environ.get("TMDB_READ_TOKEN", "").strip():
        report["warnings"].append("TMDB_READ_TOKEN 未设置，已使用本地资料。")
        return
    bound = _bound_tmdb_id(labels, bindings, media_type)
    if not bound:
        report["warnings"].append("缺少唯一、已绑定的 TMDB 作品 ID，已使用本地资料。")
        return
    language = item.get("metadata_language", "zh-CN")
    if not isinstance(language, str) or not re.fullmatch("[a-z]{2}(?:-[A-Z]{2})?", language):
        language = "zh-CN"
    docs = {}
    provenance = {}
    unable = False

    def fetch(path):
        if path not in docs:
            docs[path] = _tmdb_request("https://api.themoviedb.org/3/" + path + "?language=" + language)
        return docs[path]

    for tag, nfo, images, season, episode in slots:
        if unable:
            break
        needs_nfo = nfo is not None and not os.path.lexists(out / mapped(nfo))
        missing_images = []
        for stem, field, aliases in images:
            # Honor the user's existing choice of filename and format for this role.
            stems = {stem.name.casefold(), *(a.casefold() for a in aliases)}
            dest_parent = out / mapped(stem.parent)
            if not any(p.stem.casefold() in stems and p.suffix.casefold() in _IMAGES
                       for p in dest_parent.iterdir()):
                missing_images.append((stem, field))
        if not needs_nfo and not missing_images:
            continue
        route = f"{media_type}/{bound}"
        if season is not None:
            route += f"/season/{season}"
        if episode is not None:
            route += f"/episode/{episode}"
        link = "https://www.themoviedb.org/" + route
        try:
            doc = fetch(route)
            if (not isinstance(doc, dict) or type(doc.get("id")) is not int or doc["id"] <= 0
                    or not isinstance(doc.get("title") or doc.get("name"), str)
                    or not (doc.get("title") or doc.get("name")).strip()
                    or (season is None and doc["id"] != bound)
                    or (season is not None and doc.get("season_number") != season)
                    or (episode is not None and doc.get("episode_number") != episode)
                    or (doc.get("show_id") is not None and doc["show_id"] != bound)):
                raise ValueError("Mismatched TMDB record")
            if needs_nfo:
                publish(nfo, _tmdb_nfo(tag, doc, link, season, episode))
                relative = mapped(nfo).as_posix()
                if relative in report["generated"]:
                    provenance[relative] = link
                    fallback.pop(nfo, None)
            for stem, field in missing_images:
                art = doc.get(field)
                if not isinstance(art, str) or not re.fullmatch(r"/[A-Za-z0-9_-]+\.jpg", art):
                    continue
                size = "w1280" if field == "backdrop_path" else "w500"
                url = "https://image.tmdb.org/t/p/" + size + art
                target = stem.with_name(stem.name + ".jpg")
                publish(target, _tmdb_request(url))
                relative = mapped(target).as_posix()
                if relative in report["generated"]:
                    provenance[relative] = url
        except urllib.error.HTTPError as exc:
            unable = exc.code in (401, 403, 429) or exc.code >= 500
            report["warnings"].append(f"TMDB {route}: HTTP {exc.code}")
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # Never persist a raw network exception, response body, or bearer credential.
            unable = isinstance(exc, OSError)
            report["warnings"].append(f"TMDB {route}: 无法取得匹配资料。")
    if provenance:
        report["tmdb"] = dict(sources=provenance, terms=_TMDB_TERMS)


def organize_metadata(item, *, verified=False, source_root=None, output_root=None, kept=False):
    """Collect Kodi data for a published, verified catalog row, preferring local sidecars.

    Pass both selected roots, or supply the catalog's source-relative path in item.
    TMDB needs explicit tmdb_online=True, a bound work ID and TMDB_READ_TOKEN in the environment.
    The caller owns media verification. All report paths are relative to the output root.
    """
    report = {key: [] for key in ("copied", "generated", "existing", "warnings")}
    if verified is not True:
        return report
    src, root, out = _paths(item, source_root, output_root, kept)
    kind, title = item["kind"], str(item.get("series") or item.get("title") or src.stem)
    season, episodes = item.get("season"), item.get("episodes") or []
    if kind not in ("episode", "movie") or (kind == "episode" and (
            type(season) is not int or season < 0 or not episodes
            or any(type(ep) is not int or ep < 0 for ep in episodes)
            or len(episodes) != len(set(episodes)))):
        raise ValueError("Media kind or episode identity is ambiguous")
    written = set()
    fallback = {}
    slots = []

    source_parts = src.relative_to(root).parent.parts
    dest_parts = source_parts if kept else output_relative(item).parent.parts
    def mapped(path):
        parts = list(path.relative_to(root).parts)
        for idx, (original, renamed) in enumerate(zip(source_parts, dest_parts)):
            if idx >= len(parts) or parts[idx] != original:
                break
            parts[idx] = renamed
        return Path(*parts)

    def publish(path, data=None):
        relative = mapped(path)
        target = out / relative
        if relative in written:
            return
        try:
            if not _within(target.parent, out) or not _within(path.parent, root):
                raise ValueError("Redirected sidecar directory")
            if data is None and (not _within(path, root) or not path.is_file()):
                raise ValueError("Sidecar is not a local regular file")
            target.parent.mkdir(exist_ok=True, parents=True)
            category = "copied" if data is None else "generated"
            if not _write_new(target, source=path if data is None else None, data=data):
                category = "existing"
            report[category].append(relative.as_posix())
            written.add(relative)
        except (OSError, ValueError) as exc:
            report["warnings"].append(f"{relative.as_posix()}: {exc}")

    def use_nfo(path, tag, numbers=()):
        try:
            nodes = _nfo(path, tag, season, numbers)
        except (OSError, ValueError) as exc:
            report["warnings"].append(f"{path.relative_to(root).as_posix()}: {exc}")
            return []
        publish(path)
        return nodes

    adjacent = _files(src.parent)
    names = {p.name.casefold(): p for p in adjacent}
    stems = {p.stem.casefold() for p in adjacent if p.suffix.casefold() in _VIDEO}
    stem = src.stem.casefold()
    multi = kind == "episode" and len(episodes) > 1
    art_extensions = {f"-s{season:02d}e{ep:02d}-thumb" for ep in episodes} if multi else set()
    def belongs_to_video(label):
        tail = label[len(stem):]
        separators = (" ", ".", "-", "_")
        return ((not tail or tail.startswith(separators)) and not any(
            len(other) > len(stem) and (label == other or label.startswith(
                tuple(other + sep for sep in separators))) for other in stems))

    for p in adjacent:
        label, extension = p.stem.casefold(), p.suffix.casefold()
        if extension not in _SUBTITLES | _IMAGES or not label.startswith(stem):
            continue
        tail = label[len(stem):]
        if extension in _SUBTITLES:
            if belongs_to_video(label):
                publish(p)
        elif (tail.startswith(("-", ".")) and tail[1:] in _ART) or tail in art_extensions:
            publish(p)
        elif not tail:
            publish(p)

    for subfolder in src.parent.iterdir():
        if subfolder.name.casefold() not in _SUB_DIRS or _redirected(subfolder) or not subfolder.is_dir():
            continue
        for p in _files(subfolder):
            label = p.stem.casefold()
            if p.suffix.casefold() in _SUBTITLES and label.startswith(stem) and belongs_to_video(label):
                publish(p)

    def folder_art(folder, shared_kind):
        season_stems = set()
        if shared_kind == "show":
            labels = {f"season{season:02d}", f"season{season}", "season-all"}
            if season == 0:
                labels.add("season-specials")
            season_stems = {prefix + "-" + art for prefix in labels for art in _ART}
        for p in _files(folder):
            name, ext = p.stem.casefold(), p.suffix.casefold()
            if ext in _IMAGES and (name in _ART or name in season_stems):
                publish(p)

    primary = names.get((src.stem + ".nfo").casefold())
    if kind == "movie":
        dedicated = len(stems) == 1 and not _role(src.parent.name)
        if dedicated:
            folder_art(src.parent, "movie")
        found = bool(primary and use_nfo(primary, "movie"))
        generic = names.get("movie.nfo") if dedicated else None
        if generic and generic != primary:
            found = bool(use_nfo(generic, "movie")) or found
        nfo = src.with_suffix(".nfo")
        if not found:
            rel = src.relative_to(root).with_suffix("").as_posix()
            fallback[nfo] = _xml("movie", title, rel)
        def movie_art(role):
            scoped = src.stem + "-" + role
            return (src.parent / (role if dedicated else scoped), "poster_path" if role == "poster" else "backdrop_path",
                    (scoped, role, "folder") if dedicated and role == "poster" else (scoped,))
        slots.append(("movie", None if found else nfo, [movie_art("poster"), movie_art("fanart")], None, None))
        labels = [src.stem, src.parent.name] if dedicated else [src.stem]
        _complete_tmdb(item, "movie", labels, [primary, generic], slots, fallback, out, root, publish, report, mapped)
        for path, data in fallback.items():
            publish(path, data)
        return report

    has_season_dir = bool(_SEASON.fullmatch(src.parent.name))
    show = src.parent.parent if has_season_dir else src.parent
    bindings, labels = [], []
    if has_season_dir and _matches_season(src.parent.name, season):
        folder_art(src.parent, "season")
        nfo = names.get("season.nfo")
        have_season = nfo and use_nfo(nfo, "season")
        season_art = [(src.parent / "poster", "poster_path", ("folder",))]
        slots.append(("season", None if have_season else src.parent / "season.nfo", season_art, season, None))
    if (_within(show, root) and not _role(show.name) and show.name.casefold() == title.casefold()):
        folder_art(show, "show")
        show_files = {p.name.casefold(): p for p in _files(show)}
        nfo = show_files.get("tvshow.nfo")
        have_show = nfo and use_nfo(nfo, "tvshow")
        if not have_show:
            fallback[show / "tvshow.nfo"] = _xml("tvshow", title, title)
        bindings, labels = [nfo], [show.name]
        slots.insert(0, ("tvshow", None if have_show else show / "tvshow.nfo",
                         [(show / "poster", "poster_path", ("folder",)), (show / "fanart", "backdrop_path", ())], None, None))

    legacy = {}
    if primary:
        nodes = use_nfo(primary, "episodedetails", episodes)
        if nodes and multi:
            legacy = {int(node.findtext("episode")): node for node in nodes}
    else:
        nodes = []
    for ep in episodes:
        suffix = f"-S{season:02d}E{ep:02d}" if multi else ""
        nfo = src.with_name(src.stem + suffix + ".nfo")
        present = bool(nodes and not multi)
        if multi and (existing := names.get(nfo.name.casefold())):
            present = bool(use_nfo(existing, "episodedetails", [ep]))
        thumb = (src.parent / (src.stem + suffix + "-thumb"), "still_path", () if multi else (src.stem,))
        slots.append(("episodedetails", None if present or ep in legacy else nfo, [thumb], season, ep))
        if present:
            continue
        if ep in legacy:
            # Split the original per-episode metadata for Kodi v22+ readers.
            data = ET.tostring(legacy[ep], encoding="utf-8", xml_declaration=True)
        else:
            label = f"{title} S{season:02d}E{ep:02d}"
            data = _xml("episodedetails", label, label, season, ep)
        fallback[nfo] = data
    _complete_tmdb(item, "tv", labels, bindings, slots, fallback, out, root, publish, report, mapped)
    for path, data in fallback.items():
        publish(path, data)
    return report
