"""Command-line access to the same persistent queue used in Studio."""
import argparse
import json
from pathlib import Path
import sys

import disk_reserve
import light_policy
from library_catalog import scan_library
from library_runner import LibraryQueue, default_state_path, start_background


def main(argv):
    parser = argparse.ArgumentParser(prog="LumaFrameStudio --library")
    parser.add_argument("--state", type=Path, default=default_state_path(), help="Queue database")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="Scan and enqueue a library; use resume to start")
    add.add_argument("source", type=Path)
    add.add_argument("--output", type=Path, required=True)
    add.add_argument("--kind", choices=("auto", "movies", "series"), default="auto")
    add.add_argument("--live-action-sdr", action="store_true",
                     help="This batch is live action; sample compatible compressed SDR for Spline36")
    add.add_argument("--tmdb", action="store_true",
                     help="Fill missing Kodi data for a bound TMDB ID using TMDB_READ_TOKEN")
    add.add_argument("--organize-folders", action="store_true",
                     help="Name output folders from identified local NFO titles and years")
    commands.add_parser("status", help="Print a JSON queue snapshot")
    cleanup = commands.add_parser("cleanup", help="Preview cache cleanup (no changes by default)")
    cleanup.add_argument("--apply", metavar="ID", nargs="+", help="Remove only these IDs from a previous preview")
    commands.add_parser("pause", help="Finish active work before pausing")
    commands.add_parser("resume", help="Start or resume the background worker")
    commands.add_parser("retry", help="Requeue failed items for another attempt")
    policy_help = "Show or set per-frame light measurement for library Dolby Vision authoring"
    policy = commands.add_parser("light-policy", help=policy_help, description=policy_help)
    policy.add_argument("mode", nargs="?", choices=light_policy.MODES,
                        help="Save the current user's policy across restarts")
    reserve = commands.add_parser("disk-reserve", help="Show or set extra free space on the destination volume")
    reserve.add_argument("path", type=Path, help="Drive root or folder on the output volume")
    reserve.add_argument("gib", type=int, nargs="?", help="GiB to leave free (0 disables the extra reserve)")
    opts = parser.parse_args(argv)
    if opts.command == "cleanup":
        import cache_cleanup
        import sqlite3
        try:
            if opts.apply:
                result = cache_cleanup.clean(opts.apply, opts.state)
            else:
                items = cache_cleanup.scan(opts.state)
                result = dict(items=items, files=sum(x["files"] for x in items),
                              bytes=sum(x["bytes"] for x in items))
            print(json.dumps(result))
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.exit(1, f"{exc}\n")
        return 0
    if opts.command == "disk-reserve":
        try:
            if opts.gib is not None:
                disk_reserve.set_gib(opts.path, opts.gib)
            print(json.dumps(dict(path=disk_reserve.volume(opts.path), reserve_gib=disk_reserve.get_gib(opts.path))))
        except (ValueError, OSError) as exc:
            parser.exit(1, f"{exc}\n")
        return 0
    if opts.command == "light-policy":
        try:
            if opts.mode is not None:
                light_policy.set_mode(opts.mode)
            print(json.dumps({"mode": light_policy.get_mode()}))
        except (ValueError, OSError) as exc:
            parser.exit(1, f"{exc}\n")
        return 0
    queue = LibraryQueue(opts.state)
    if opts.command == "add":
        kwargs = {"organize_folders": True} if opts.organize_folders else {}
        items = scan_library(opts.source, opts.output, opts.kind, completed=queue.is_completed, **kwargs)
        for item in items:
            if opts.live_action_sdr:
                item["live_action_sdr"] = True
            if opts.tmdb:
                item["tmdb_online"] = True
        count = queue.enqueue(items)
        print(json.dumps({"enqueued": count}))
    elif opts.command == "status":
        # JSON escapes let pipe readers using either UTF-8 or the local Windows
        # code page recover the original path, including supplementary characters.
        unicode_console = sys.stdout.isatty() and (sys.stdout.encoding or "").lower() in ("utf-8", "utf8", "cp65001")
        print(json.dumps(queue.snapshot(), ensure_ascii=not unicode_console))
    elif opts.command == "pause":
        queue.pause()
    elif opts.command == "resume":
        queue.resume()
        start_background(queue.path)
    else:
        queue.retry_failed()
    return 0
