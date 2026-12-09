import tempfile
import unittest
import os
from pathlib import Path
from threading import Event
from unittest.mock import Mock

from library_catalog import scan_library


class LibraryCatalogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "Library"
        self.root.mkdir()
        self.output = self.root / "Upscaled"

    def file(self, name, *, directory=None):
        file = (directory or self.root) / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
        return file

    def scan(self, kind="auto", **kwargs):
        return scan_library(self.root, self.output, kind, **kwargs)

    def test_mixed_library_keeps_folders_and_orders_whole_series(self):
        for file in (
            "TV Shows/Long/Season 03/Long.S03E02.mkv",
            "Movies/A Feature (2020)/A Feature (2020).mov",
            "TV Shows/Short/Season 01/Short - S01E01.mkv",
            "TV Shows/Long/Season 01/Long.S01E02E03.mkv",
            "TV Shows/Long/Season 01/Long.S01E01.mkv",
        ):
            self.file(file)
        rows = self.scan()
        self.assertEqual([r["series_length"] for r in rows], [1, 1, 4, 4, 4])
        self.assertEqual([r["kind"] for r in rows], ["movie", "episode", "episode", "episode", "episode"])
        self.assertEqual([r["series"] for r in rows], [None, "Short", "Long", "Long", "Long"])
        self.assertEqual(rows[3]["episodes"], [2, 3])
        self.assertEqual(Path(rows[0]["destination"]), (self.output / "Movies/A Feature (2020)/A Feature (2020).mkv").resolve())
        self.assertTrue(all(r["status"] == "pending" and r["action"] == "convert" for r in rows))
        self.assertFalse(self.output.exists())

    def test_organized_titles_require_safe_unambiguous_directory(self):
        sources = ["Movies/First/a.mkv","Movies/Second/b.mkv","Movies/Unsafe/c.mkv"]
        for s in sources:
            self.file(s)
            title = "../escape" if "Unsafe" in s else "One"
            (self.root / s).with_suffix(".nfo").write_text(
                f"<movie><title>{title}</title><year>2024</year></movie>", encoding="utf-8")
        self.assertTrue(all("relative_output" not in r for r in self.scan(organize_folders=True)))

    def test_known_series_alias_flat_names_and_invalid_episode(self):
        self.file("电视剧/Blue.Series.S02E01.mkv")
        self.file("电视剧/Blue.Series.S03E01-03.mov")
        self.file("电视剧/Blue.Series.S03E05-E06.mkv")
        self.file("电视剧/Blue.Series.S03E07-720p.mkv")
        self.file("电视剧/Blue Series/Season 01/Unknown.mp4")
        rows = self.scan()
        self.assertEqual({r["series"] for r in rows}, {"Blue Series"})
        self.assertEqual({r["series_length"] for r in rows}, {7})
        self.assertEqual([r["episodes"] for r in rows if r["status"] == "pending"],
                         [[1], [1, 2, 3], [5, 6], [7]])
        self.assertEqual([r["reason"] for r in rows if r["status"] == "conflict"], ["episode_number_missing"])

    def test_count_overlaps_once_and_do_not_auto_process_overlapping_editions(self):
        self.file("TV Shows/One/Season 01/One.S01E01-E03.mkv")
        self.file("TV Shows/One/Season 01/One.S01E03.Extended.mp4")
        self.file("TV Shows/One/Season 01/One.S01E04.mkv")
        rows = self.scan()
        self.assertEqual([r["series_length"] for r in rows], [4, 4, 4])
        self.assertEqual([r["reason"] for r in rows], ["overlapping_episodes", "overlapping_episodes", ""])
        self.assertEqual(rows[-1]["status"], "pending")

    def test_exclude_auxiliary_partial_files_previous_exports_and_nested_output(self):
        self.file("Movies/Feature.mkv")
        for path in ("Movies/Extras/Scene.mkv", "Movies/Sample.mkv", "Movies/Feature.sample.1080p.mp4",
                     "Movies/.tmp/probe.mp4", "TV Shows/Show (Backup)/one.avi",
                     "Movies/Feature-4K-DV-P7.mkv", "Movies/Feature-4K-HDR10.mkv",
                     "Movies/Disc/BDMV/STREAM/00000.m2ts", "Movies/part.mkv.!qB", "Movies/en.srt"):
            self.file(path)
        self.file("New/Similar.mkv", directory=self.output)
        self.assertEqual([Path(r["source"]).name for r in self.scan()], ["Feature.mkv"])

    def test_existing_output_requires_receipt_and_series_total_includes_it(self):
        self.file("TV Shows/Demo/Demo.S01E01.mkv")
        second = self.file("TV Shows/Demo/Demo.S01E02.mp4")
        dst = self.file("TV Shows/Demo/Demo.S01E02.mkv", directory=self.output)
        rows = self.scan()
        self.assertEqual([r["status"] for r in rows], ["pending", "exists"])
        verified = Mock(return_value=True)
        rows = self.scan(completed=verified)
        verified.assert_called_once_with(second.resolve(), dst.resolve())
        self.assertEqual(rows[1]["status"], "completed")
        self.assertEqual([r["series_length"] for r in rows], [2, 2])

    def test_explicit_movie_category_and_collisions(self):
        self.file("Example.S01E01.mp4")
        self.file("Example.S01E01.mkv")
        rows = self.scan("movies")
        self.assertTrue(all(r["kind"] == "movie" and r["reason"] == "destination_collision" for r in rows))

    def test_standalone_series_and_season_root(self):
        self.file("S02E01.mkv", directory=self.root / "Program/Season 02")
        rows = scan_library(self.root / "Program/Season 02", self.output, "series")
        self.assertEqual((rows[0]["series"], rows[0]["episodes"], rows[0]["season"]), ("Program", [1], 2))

    def test_invalid_ranges_and_cross_season_files_are_reviewed(self):
        self.file("TV Shows/Show/Show.S01E03-E01.mkv")
        self.file("TV Shows/Show/Show.S01E10-S02E01.mkv")
        rows = self.scan()
        self.assertEqual({r["reason"] for r in rows}, {"cross_season_file", "descending_episode_range"})
        self.assertTrue(all(r["action"] == "review" for r in rows))

    def test_equal_roots_invalid_kind_and_cancellation(self):
        with self.assertRaises(ValueError):
            scan_library(self.root, self.root)
        with self.assertRaises(ValueError):
            self.scan("unknown")
        cancelled = Event()
        cancelled.set()
        with self.assertRaises(InterruptedError):
            self.scan(cancel=cancelled)

    def test_symlinks_are_skipped_and_output_redirect_is_blocked(self):
        src = self.file("Valid.mkv")
        outside = Path(self.root.parent) / "other"
        outside.mkdir()
        self.output.mkdir()
        try:
            (self.root / "Alias.mkv").symlink_to(src)
            (self.root / "Loop").symlink_to(self.root, target_is_directory=True)
            (self.output / "Valid.mkv").symlink_to(outside / "Missing.mkv")
        except OSError as error:
            self.skipTest(str(error))
        rows = self.scan()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["reason"], "unsafe_destination")

    def test_ancestor_file_or_directory_link_blocks_output_without_following_it(self):
        self.file("Movies/Feature.mkv")
        self.file("TV Shows/Demo/Season 01/Demo.S01E01.mkv")
        self.file("Movies", directory=self.output)
        outside = self.root.parent / "other"
        outside.mkdir()
        link = self.output / "TV Shows"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
            _winapi.CreateJunction(str(self.root), str(self.root / "Loop"))
        else:
            link.symlink_to(outside, target_is_directory=True)
            (self.root / "Loop").symlink_to(self.root, target_is_directory=True)
        rows = self.scan()
        self.assertEqual([r["reason"] for r in rows], ["unsafe_destination", "unsafe_destination"])
        self.assertFalse(list(outside.iterdir()))


if __name__ == "__main__":
    unittest.main()
