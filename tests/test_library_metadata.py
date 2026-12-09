from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from library_catalog import scan_library
from library_metadata import organize_metadata


class MetadataTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "library"
        self.out = Path(temporary.name) / "export"
        self.root.mkdir()

    def put(self, relative, value=b"data", root=None):
        path = (root or self.root) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.encode() if isinstance(value, str) else value)
        return path

    def item(self):
        row = scan_library(self.root, self.out)[0]
        path = Path(row["destination"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"verified test output")
        return row

    def test_organized_show_maps_all_levels_and_keeps_original(self):
        source = self.put("TV Shows/Release/Season 01/Show.S01E01.mkv")
        self.put("TV Shows/Release/tvshow.nfo", "<tvshow><title>North</title><year>2024</year></tvshow>")
        self.put("TV Shows/Release/poster.jpg")
        self.put("TV Shows/Release/Season 01/Subs/Show.S01E01.en.srt")
        row = scan_library(self.root, self.out, organize_folders=True)[0]
        target = self.out / "TV Shows/North (2024)/Season 01/Show.S01E01.mkv"
        self.assertEqual(Path(row["destination"]), target.resolve())
        target.parent.mkdir(parents=True)
        target.write_bytes(b"verified")
        result = organize_metadata(row, verified=True)
        self.assertFalse(result["warnings"])
        self.assertTrue((target.parent.parent / "tvshow.nfo").is_file())
        self.assertTrue((target.parent / "Subs/Show.S01E01.en.srt").is_file())
        self.assertFalse((self.out / "TV Shows/Release").exists())
        self.assertTrue(source.is_file())

    def test_qualifying_original_gets_only_missing_adjacent_metadata(self):
        source = self.put("Movies/Original/Track.mkv", b"original")
        art = self.put("Movies/Original/poster.jpg", b"mine")
        row = scan_library(self.root, self.out)[0]
        report = organize_metadata(row, verified=True, kept=True)
        self.assertTrue(source.with_suffix(".nfo").is_file())
        self.assertEqual(report["generated"], ["Movies/Original/Track.nfo"])
        self.assertEqual(art.read_bytes(), b"mine")
        self.assertEqual(source.read_bytes(), b"original")
        self.assertFalse(self.out.exists())

    def test_movie_existing_art_local_nfo_and_paired_subtitles(self):
        prefix = "Movies/West/"
        for name in ("West.mp4", "West.en.forced.srt", "West.zh.idx", "West.zh.sub", "Subs/West.fr.srt", "Subs/East.fr.srt",
                     "poster.jpg", "fanart.jpg", "West-clearlogo.png", "East.en.srt", "East-poster.jpg"):
            self.put(prefix + name)
        nfo = b"<movie><title>Western night</title><plot>Existing local text</plot></movie>"
        self.put(prefix + "movie.nfo", nfo)
        self.put(prefix + "poster.jpg", b"existing artwork", self.out)
        row = self.item()
        report = organize_metadata(row, verified=True)
        self.assertFalse(report["warnings"])
        self.assertEqual(set(report["copied"]), {prefix + n for n in (
            "West.en.forced.srt", "West.zh.idx", "West.zh.sub", "Subs/West.fr.srt", "fanart.jpg", "West-clearlogo.png", "movie.nfo")})
        self.assertEqual(report["existing"], [prefix + "poster.jpg"])
        self.assertFalse(report["generated"])
        self.assertEqual((self.out / prefix / "movie.nfo").read_bytes(), nfo)
        self.assertEqual((self.out / prefix / "poster.jpg").read_bytes(), b"existing artwork")
        self.assertEqual(set(organize_metadata(row, verified=True)["existing"]),
                         set(report["copied"] + report["existing"]))

    def test_shared_flat_library_has_no_generic_movie_association(self):
        for name in ("North.mp4", "North.West.mkv", "North.West.en.srt", "North.en.srt",
                     "poster.jpg", "movie.nfo"):
            self.put(name)
        row = self.item()
        self.assertEqual(row["title"], "North")
        result = organize_metadata(row, verified=True)
        self.assertEqual(result["copied"], ["North.en.srt"])
        self.assertEqual(result["generated"], ["North.nfo"])
        doc = ET.parse(self.out / "North.nfo")
        self.assertEqual(doc.findtext("title"), "North")
        self.assertEqual(doc.find("uniqueid").get("type"), "local")
        self.assertIn("local library", (self.out / "North.nfo").read_text(encoding="utf-8"))
        self.assertIsNone(doc.findtext("plot"))

    def test_show_season_art_stays_scoped_and_episode_nfo_is_preserved(self):
        show = "TV Shows/Story/"
        season = show + "Season 01/"
        stem = season + "Story S01E09"
        for name in (stem + ".mp4", stem + ".en.srt", stem + "-thumb.jpg", season + "poster.jpg",
                     season + "Story S01E10-thumb.jpg", show + "poster.jpg",
                     show + "season01-poster.jpg", show + "season02-poster.jpg"):
            self.put(name)
        self.put(show + "tvshow.nfo", "<tvshow><title>A custom title</title></tvshow>")
        self.put(season + "season.nfo", "<season><seasonnumber>1</seasonnumber></season>")
        detail = "<episodedetails><season>1</season><episode>9</episode><title>Nine</title></episodedetails>"
        self.put(stem + ".nfo", detail)
        result = organize_metadata(self.item(), verified=True, source_root=self.root, output_root=self.out)
        self.assertFalse(result["warnings"] + result["generated"])
        self.assertEqual(set(result["copied"]), {stem + ".nfo", stem + ".en.srt", stem + "-thumb.jpg",
                         show + "poster.jpg", show + "season01-poster.jpg", show + "tvshow.nfo",
                         season + "poster.jpg", season + "season.nfo"})
        self.assertEqual((self.out / (stem + ".nfo")).read_text(), detail)

    def test_legacy_multi_episode_split_and_existing_individual_preserved(self):
        stem = "Drama/Season 02/Drama S02E03E04"
        self.put(stem + ".mp4")
        self.put(stem + "-S02E04-thumb.png")
        self.put(stem + "-S02E05-thumb.png")
        self.put("Drama/Season 02/Drama S02E03-thumb.png")
        episode = "<episodedetails><title>{}</title><season>2</season><episode>{}</episode></episodedetails>"
        bundle = "<?xml version='1.0'?>" + episode.format("Three", 3) + episode.format("Four", 4)
        self.put(stem + ".nfo", bundle)
        self.put(stem + "-S02E03.nfo", episode.format("Three custom", 3))
        result = organize_metadata(self.item(), verified=True)
        self.assertFalse(result["warnings"])
        self.assertEqual((self.out / (stem + ".nfo")).read_text(), bundle)
        self.assertEqual(ET.parse(self.out / (stem + "-S02E03.nfo")).findtext("title"), "Three custom")
        self.assertEqual(ET.parse(self.out / (stem + "-S02E04.nfo")).findtext("title"), "Four")
        self.assertIn(stem + "-S02E04-thumb.png", result["copied"])
        self.assertFalse((self.out / (stem + "-S02E05-thumb.png")).exists())
        self.assertFalse((self.out / "Drama/Season 02/Drama S02E03-thumb.png").exists())

    def test_single_nfo_cannot_claim_multi_episode_or_unrelated_season(self):
        stem = "Drama/Season 03/Drama S02E03E04"
        self.put(stem + ".mkv")
        self.put(stem + ".nfo", "<episodedetails><title>Wrong</title><season>2</season><episode>3</episode></episodedetails>")
        self.put("Drama/Season 03/poster.jpg")
        result = organize_metadata(self.item(), verified=True)
        self.assertTrue(result["warnings"])
        self.assertFalse((self.out / (stem + ".nfo")).exists())
        self.assertFalse((self.out / "Drama/Season 03/poster.jpg").exists())
        for n in (3, 4):
            doc = ET.parse(self.out / (stem + f"-S02E{n:02d}.nfo"))
            self.assertEqual(doc.findtext("season"), "2")
            self.assertEqual(doc.findtext("episode"), str(n))
            self.assertEqual(doc.findtext("title"), f"Drama S02E{n:02d}")
            self.assertIsNone(doc.find("plot"))

    def test_gates_and_mirror_validation(self):
        self.put("Night.mp4")
        row = self.item()
        self.assertFalse(any(organize_metadata(row).values()))
        for bad in (dict(row, relative="../Night.mp4"),
                    dict(row, destination=row["source"]),
                    dict(row, relative="Not Night.mp4")):
            with self.assertRaises((ValueError, FileNotFoundError)):
                organize_metadata(bad, verified=True)
        self.assertFalse((self.root / "Night.nfo").exists())
        Path(row["destination"]).unlink()
        with self.assertRaises(FileNotFoundError):
            organize_metadata(row, verified=True)
        self.assertFalse((self.out / "Night.nfo").exists())

    def test_parallel_workers_publish_one_complete_file(self):
        self.put("West/West.mp4")
        expected = os.urandom(8192)
        self.put("West/poster.jpg", expected)
        row = self.item()
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: organize_metadata(row, verified=True), range(8)))
        self.assertFalse(any(r["warnings"] for r in results))
        self.assertEqual(sum("West/poster.jpg" in r["copied"] for r in results), 1)
        self.assertEqual(sum("West/West.nfo" in r["generated"] for r in results), 1)
        self.assertEqual((self.out / "West/poster.jpg").read_bytes(), expected)
        self.assertFalse(list(self.out.rglob(".lumaframe-sidecar-*")))

    @mock.patch("library_metadata._tmdb_request")
    def test_network_opt_in_credentials_and_bound_id_all_required(self, request):
        self.put("Film.mkv")
        row = self.item()
        with mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": ""}):
            result = organize_metadata(dict(row, tmdb_online=True), verified=True)
            self.assertTrue(result["warnings"])
        with mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "example"}):
            for kwargs in ({}, {"tmdb_online": "true"}, {"tmdb_online": True}):
                organize_metadata(dict(row, **kwargs), verified=True)
        request.assert_not_called()
        self.assertFalse((self.out / "poster.jpg").exists())

    @mock.patch("library_metadata._tmdb_request")
    @mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "test-only"})
    def test_bound_movie_uses_actual_fields_and_honors_existing_poster(self, request):
        self.put("Feature {tmdb-123}/Feature.mp4")
        self.put("Feature {tmdb-123}/Feature-poster.png", b"local art")
        row = self.item()
        movie = dict(id=123, title="Catalog title", overview="API summary.", release_date="2000-05-01",
                     poster_path="/poster1.jpg", backdrop_path="/backdrop2.jpg")
        fake_jpeg = b"\xff\xd8\xff\x01\xff\xd9"
        request.side_effect = lambda url: movie if "/3/movie/123?" in url else fake_jpeg
        result = organize_metadata(dict(row, tmdb_online=True, metadata_language="en-US"), verified=True)
        dest = self.out / "Feature {tmdb-123}"
        xml = ET.parse(dest / "Feature.nfo")
        self.assertEqual(xml.findtext("title"), "Catalog title")
        self.assertEqual(xml.findtext("plot"), "API summary.")
        self.assertEqual(xml.find("uniqueid").get("type"), "tmdb")
        self.assertEqual((dest / "fanart.jpg").read_bytes(), fake_jpeg)
        self.assertFalse((dest / "poster.jpg").exists())
        self.assertEqual([c.args[0] for c in request.call_args_list], [
            "https://api.themoviedb.org/3/movie/123?language=en-US", "https://image.tmdb.org/t/p/w1280/backdrop2.jpg"])
        self.assertEqual(result["tmdb"]["sources"]["Feature {tmdb-123}/Feature.nfo"],
                         "https://www.themoviedb.org/movie/123")
        self.assertNotIn("test-only", str(result))

    @mock.patch("library_metadata._tmdb_request")
    @mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "test-only"})
    def test_nfo_show_binding_individual_episode_number_and_foreign_url(self, request):
        stem = "TV/Beacon/Season 01/Beacon S01E01E02"
        self.put(stem + ".mkv")
        self.put("TV/Beacon/tvshow.nfo", '<tvshow><title>Local show</title><uniqueid type="tmdb">123</uniqueid></tvshow>')
        row = self.item()
        def response(url):
            if "/episode/" in url:
                return {"id": 101, "show_id": 123, "season_number": 1, "episode_number": 1,
                        "name": "First part", "overview": "Remote first episode only.",
                        "still_path": "https://other.example/art.jpg"}
            if "/season/" in url:
                return {"id": 11, "name": "The first season", "season_number": 1}
            return {"id": 123, "name": "Remote show"}
        request.side_effect = response
        result = organize_metadata(dict(row, tmdb_online=True), verified=True)
        self.assertEqual(ET.parse(self.out / (stem + "-S01E01.nfo")).findtext("plot"), "Remote first episode only.")
        self.assertIsNone(ET.parse(self.out / (stem + "-S01E02.nfo")).find("plot"))
        self.assertTrue(any("episode/2" in text for text in result["warnings"]))
        self.assertEqual(ET.parse(self.out / "TV/Beacon/tvshow.nfo").findtext("title"), "Local show")
        self.assertFalse(any("other.example" in args.args[0] for args in request.call_args_list))

    @mock.patch("library_metadata._tmdb_request")
    @mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "test-only"})
    def test_conflicting_movie_bindings_stay_local(self, request):
        self.put("Feature [tmdbid-123]/Feature {tmdb-456}.mp4")
        row = self.item()
        result = organize_metadata(dict(row, tmdb_online=True), verified=True)
        request.assert_not_called()
        self.assertTrue(result["warnings"])
        self.assertEqual(len(result["generated"]), 1)

    def test_token_is_sent_to_api_only_and_redirects_are_refused(self):
        from library_metadata import _NoRedirect, _tmdb_request
        from io import BytesIO
        with mock.patch.dict(os.environ, {"TMDB_READ_TOKEN": "stub-token"}), \
                mock.patch("urllib.request.build_opener") as build:
            open_request = build.return_value.open
            open_request.side_effect = [BytesIO(b'{"id":42}'), BytesIO(b"\xff\xd8\xff\x02\xff\xd9")]
            _tmdb_request("https://api.themoviedb.org/3/movie/42")
            _tmdb_request("https://image.tmdb.org/t/p/w500/stub.jpg")
            api, image = (call.args[0] for call in open_request.call_args_list)
            self.assertEqual(api.get_header("Authorization"), "Bearer stub-token")
            self.assertIsNone(image.get_header("Authorization"))
            self.assertNotIn("stub-token", api.full_url)
            self.assertIsNone(_NoRedirect().redirect_request(api, None, 301, "", {}, "https://other.example/"))
            with self.assertRaises(ValueError):
                _tmdb_request("https://other.example/test")
