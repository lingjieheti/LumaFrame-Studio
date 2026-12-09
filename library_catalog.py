"""Discover local movie and TV files without opening media or writing to either library."""

from collections import defaultdict
import os
from pathlib import Path, PureWindowsPath
import re
import unicodedata
import xml.etree.ElementTree as ET


_VIDEO = {".mkv", ".mp4", ".mov", ".m4v", ".ts", ".m2ts", ".avi", ".webm"}
_MOVIES = {"movies", "movie", "films", "电影", "影片", "电影 (movies)", "电影库"}
_SERIES = {"tv", "shows", "series", "tv shows", "tvshows", "剧集", "电视剧", "剧集 (tv shows)", "电视剧 (tv shows)"}
_IGNORE_DIRS = {
    "backup", "backups", "备份", "原片备份", "原盘备份", "备用版本", "samples", "sample", "样片", "样本",
    "extras", "extra", "featurettes", "behind the scenes", "deleted scenes", "special features",
    "trailers", "trailer", "花絮", "预告片", "预告", "tmp", "temp", "scratch", "cache",
    "缓存", "临时", "bdmv", "video_ts", "extrafanart", "extrathumbs", "lost+found",
}
_IGNORE_FILE = re.compile(
    r"(?:^|[ ._-])(?:sample|trailer|backup|temp|tmp|partial|part|样片|预告片|备份|临时)"
    r"(?:[ ._-](?:\d{3,4}p|[0-9]+))?$", re.I,
)
_EXPORT = re.compile(r"-4k-(?:dv(?:-p7)?|hdr10)$", re.I)
_EPISODE = re.compile(r"(?<![a-z0-9])s(\d{1,2})[ ._-]*e(\d{1,3})(?!\d)", re.I)
_MORE = re.compile(
    r"(?:\s*(?P<dash>-)\s*(?:s(?P<season>\d{1,2})[ ._-]*e|e)?|[ ._]*e)"
    r"(?P<number>\d{1,3})(?=$|[\W_]|[es]\d)", re.I,
)
_SEASON = re.compile(r"(?:season[ ._-]*\d{1,2}|s\d{1,2}|specials|第[零一二三四五六七八九十百\d]+季)", re.I)


def _name(value):
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _role(value):
    name = _name(value)
    if name in _MOVIES:
        return "movies"
    if name in _SERIES:
        return "series"
    return None


def _ignored(directory):
    name = _name(directory)
    return name.startswith((".", "$")) or name in _IGNORE_DIRS or bool(
        re.search(r"(?:[ ._-]|\()(?:backup|backups|备份|备用版本)\)?$", name)
    )


def _redirected(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def canonical_library_path(value, *, strict=False):
    """Expand Windows 8.3 aliases after rejecting redirects in the original path."""
    path = Path(value)
    if ".." in path.parts:
        raise ValueError("片库路径包含上级目录。")
    path = path.absolute()
    if any(_redirected(part) for part in (path, *path.parents)):
        raise ValueError("片库路径经过符号链接或目录联接。")
    return path.resolve(strict=strict)


def _episode_numbers(stem, match):
    season, first = map(int, match.groups())
    numbers = {first}
    previous = first
    end = match.end()
    while extra := _MORE.match(stem, end):
        number = int(extra["number"])
        if extra["season"] is not None and int(extra["season"]) != season:
            return [], "cross_season_file"
        if extra["dash"]:
            if number < previous:
                return [], "descending_episode_range"
            numbers.update(range(previous, number + 1))
        else:
            numbers.add(number)
        previous = number
        end = extra.end()
    if _EPISODE.search(stem, end):
        return [], "ambiguous_episode_numbers"
    return sorted(numbers), ""


def _show_title(root, relative, match):
    parent = (root / relative).parent
    if _SEASON.fullmatch(parent.name):
        return parent.parent.name
    if parent != root and not _role(parent.name):
        return parent.name
    if match:
        prefix = relative.stem[:match.start()].strip(" ._-[]()")
        if prefix:
            return re.sub(r"[._]+", " ", prefix).strip()
    return root.name


def _entry(root, output, relative, requested_kind):
    context = requested_kind
    if context == "auto":
        context = _role(root.name)
        for folder in relative.parts[:-1]:
            role = _role(folder)
            if role:
                context = role
                break
    stem = relative.stem
    match = _EPISODE.search(stem)
    season_folder = _SEASON.fullmatch((root / relative).parent.name)
    is_episode = context == "series" or (context != "movies" and (match or season_folder))
    title = _show_title(root, relative, match) if is_episode else stem
    season, numbers, reason = None, [], ""
    if is_episode:
        if match:
            season = int(match[1])
            numbers, reason = _episode_numbers(stem, match)
        else:
            reason = "episode_number_missing"
    return dict(source=str(root / relative), destination=str(output / relative.with_suffix(".mkv")),
                relative=str(relative), kind="episode" if is_episode else "movie", title=title,
                series=title if is_episode else None, season=season, episodes=numbers,
                series_length=0 if is_episode else 1, status="conflict" if reason else "pending",
                action="review" if reason else "convert", reason=reason)


def _raise_walk_error(error):
    raise error


def output_relative(item):
    source = Path(item["relative"])
    target = Path(item.get("relative_output") or source.with_suffix(".mkv"))
    if (not source.parts or source.anchor or target.anchor or ".." in source.parts or ".." in target.parts or
            len(target.parts) != len(source.parts) or target.name != source.with_suffix(".mkv").name or
            any(PureWindowsPath(part).is_reserved() or re.search(r'[<>:"/\\|?*\x00-\x1f]', part)
                or part.endswith((".", " ")) for part in target.parts) or
            sum(a != b for a, b in zip(source.parts[:-1], target.parts[:-1])) > 1):
        raise ValueError("Invalid organized library destination")
    return target


def _folder_title(nfo, tag):
    try:
        if _redirected(nfo) or not nfo.is_file() or nfo.stat().st_size > 2 * 1024 * 1024:
            return None
        node = ET.fromstring(nfo.read_bytes())
        title = (node.findtext("title") or "").strip()
        year = (node.findtext("year") or node.findtext("premiered") or "")[:4]
        if (node.tag != tag or not re.fullmatch(r"[12]\d{3}", year)
                or not title or len(title) > 150 or title in (".","..") or title.endswith((".", " "))
                or re.search(r'[<>:"/\\|?*\x00-\x1f]', title)):
            return None
        name = title if title.endswith(f" ({year})") else f"{title} ({year})"
        return None if PureWindowsPath(name).is_reserved() else name
    except (OSError, ValueError, ET.ParseError):
        return None


def _organize(rows, root, output):
    movie_counts = defaultdict(int)
    for row in rows:
        movie_counts[Path(row["source"]).parent] += 1
    proposals, owners, titles = {}, defaultdict(set), {}
    for row in rows:
        media = Path(row["source"])
        folder = media.parent
        if row["kind"] == "episode":
            if _SEASON.fullmatch(folder.name):
                folder = folder.parent
            nfos, tag = (folder / "tvshow.nfo",), "tvshow"
        elif movie_counts[folder] == 1:
            nfos, tag = (media.with_suffix(".nfo"), folder / "movie.nfo"), "movie"
        else:
            continue
        if not folder.is_relative_to(root) or folder == root or _role(folder.name):
            continue
        if folder not in titles:
            names = {title for nfo in nfos if (title := _folder_title(nfo, tag))}
            titles[folder] = next(iter(names)) if len(names) == 1 else None
        title = titles[folder]
        planned = folder.with_name(title) if title else folder
        owners[planned].add(folder)
        if title:
            proposals[media] = (folder, planned)
    for row in rows:
        media = Path(row["source"])
        if media not in proposals:
            continue
        folder, planned = proposals[media]
        if len(owners[planned]) != 1 or (planned != folder and planned.exists()):
            continue
        relative = (planned.relative_to(root) / media.relative_to(folder)).with_suffix(".mkv")
        if str(relative) != str(Path(row["relative"]).with_suffix(".mkv")):
            row.update(relative_output=str(relative), destination=str(output / relative))


def scan_library(source_root, output_root, kind="auto", *, completed=None, cancel=None, organize_folders=False):
    """Return JSON-ready rows. completed(source, destination) may verify an existing file.

    kind is auto, movies or series. Relative folders are preserved below output_root.
    With cancel (threading.Event), an interrupted scan raises InterruptedError.
    """
    if kind not in {"auto", "movies", "series"}:
        raise ValueError("Library kind must be auto, movies or series")
    root = canonical_library_path(Path(source_root).expanduser(), strict=True)
    output = canonical_library_path(Path(output_root).expanduser())
    if not root.is_dir() or (output.exists() and not output.is_dir()):
        raise NotADirectoryError("Select directories for the library and its output")
    if root == output:
        raise ValueError("Select a separate output directory")

    rows = []
    for name, dirs, files in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Library scan cancelled")
        here = Path(name)
        dirs[:] = sorted(d for d in dirs if not _ignored(d) and here / d != output and not _redirected(here / d))
        for filename in sorted(files):
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Library scan cancelled")
            path = here / filename
            if (filename.startswith((".", "$")) or path.suffix.lower() not in _VIDEO or
                    _IGNORE_FILE.search(path.stem) or _EXPORT.search(path.stem) or
                    _redirected(path) or not path.is_file()):
                continue
            rows.append(_entry(root, output, path.relative_to(root), kind))

    if organize_folders:
        _organize(rows, root, output)
    totals = defaultdict(set)
    owners = defaultdict(list)
    destinations = defaultdict(list)
    for row in rows:
        destination = Path(row["destination"])
        destinations[destination].append(row)
        if row["kind"] == "episode":
            show = _name(row["series"])
            for n in row["episodes"]:
                pair = row["season"], n
                totals[show].add(pair)
                owners[show, pair].append(row)

    for groups, reason in ((owners, "overlapping_episodes"), (destinations, "destination_collision")):
        for members in groups.values():
            if len(members) > 1:
                for row in members:
                    row.update(status="conflict", action="review", reason=reason)

    blocked_parents = {}
    for row in rows:
        if row["kind"] == "episode":
            row["series_length"] = len(totals[_name(row["series"])])
        if row["status"] != "pending":
            continue
        source, destination = Path(row["source"]), Path(row["destination"])
        if destination.parent not in blocked_parents:
            blocked_parents[destination.parent] = any(
                (p.exists() and not p.is_dir()) or _redirected(p)
                for p in destination.parents if p.is_relative_to(output)
            )
        if (_redirected(destination) or blocked_parents[destination.parent] or
                (not output.is_relative_to(root) and destination.is_relative_to(root))):
            row.update(status="conflict", action="review", reason="unsafe_destination")
        elif destination.exists():
            if destination.is_file() and completed is not None and completed(source, destination):
                row.update(status="completed", action="review", reason="verified_output")
            else:
                row.update(status="exists", action="review", reason="destination_exists")

    def order(row):
        return (row["kind"] != "movie", row["series_length"] or float("inf"), _name(row["title"]),
                row["season"] or 0, row["episodes"] or [0], _name(row["relative"]), row["relative"])
    return sorted(rows, key=order)
