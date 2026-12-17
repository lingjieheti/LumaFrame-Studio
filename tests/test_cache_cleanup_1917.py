import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import cache_cleanup as cc
import cache_sessions
import library_cli
from library_runner import LibraryQueue
from library_source import file_identity
import picture_cache as pc


def write(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf8")


class CacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "queue.sqlite3"
        self.q = LibraryQueue(self.path)
        self.src = self.root / "input.mkv"
        self.src.write_bytes(b"source")
        self.dest = self.root / "film.mkv"
        self.dest.write_bytes(b"verified")
        self.work = self.root / ".lumaframe-queue-a1234567"
        self.layer = self.work / "layers"
        self.layer.mkdir(parents=True)
        self.owner = self.work / "owner.json"
        write(self.owner, [str(self.path), 1])
        self.binding = dict(schema=1, source=str(self.src), identity=file_identity(self.src))
        write(self.layer / "source.json", self.binding)
        self.proof = dict(verified=True, frames=12, destination=str(self.dest),
                          enhancement_layer="MEL", output_dv_profile=7)
        with self.q._db() as db:
            db.execute("""INSERT INTO jobs(id,source,destination,item,state,source_id,output_id,
                        result,workspace,updated) VALUES (1,?,?,'{}','completed',?,?,?,?,1)""",
                       (str(self.src), str(self.dest), json.dumps(file_identity(self.src)),
                        json.dumps(file_identity(self.dest)), json.dumps(self.proof), str(self.work)))
            db.execute("UPDATE control SET paused=1,space='{}'")
        self.video = self.pair("picture")

    def pair(self, kind, folder=None):
        folder = folder or self.layer
        p = folder / cc._STAGES[kind]
        p.write_bytes(b"cache data")
        record = dict(identity=file_identity(p), sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                      proof=dict(frames=12, verified=True, same_picture_structure=True, metadata_roundtrip=True))
        write(folder / (kind + ".json"), record)
        return p

    def scan(self):
        return cc.scan(self.path)

    def test_preview_is_read_only_apply_only_selected_and_repeat_is_safe(self):
        other = self.pair("base")
        self.pair("dual")
        extra = self.layer / "personal.ass"
        extra.write_bytes(b"subtitles")
        partial = self.work / "verified-2.mkv"
        partial.write_bytes(b"unreviewed")
        db = self.path.read_bytes()
        rows = self.scan()
        self.assertEqual({r["kind"] for r in rows}, {"picture", "base", "dual"})
        self.assertTrue(self.video.exists())
        row = next(r for r in rows if r["kind"] == "picture")
        row["path"] = str(self.src)
        size = sum(x.stat().st_size for x in (self.video, self.layer / "picture.json"))
        self.assertEqual(cc.clean([row, row], self.path), dict(files=2, bytes=size, removed=1, skipped=0))
        self.assertFalse(self.video.exists())
        self.assertFalse((self.layer / "picture.json").exists())
        self.assertEqual(cc.clean([row], self.path)["skipped"], 1)
        self.assertEqual(self.path.read_bytes(), db)
        self.assertTrue(all(p.exists() for p in [self.src, self.dest, extra, partial, other]))

    def test_state_change_after_scan(self):
        rows = self.scan()
        for state in ("running", "kept", "pending", "review", "failed"):
            self.q._set(1, state=state)
            self.assertEqual(self.scan(), [])
            self.assertEqual(cc.clean(rows, self.path)["skipped"], 1)
        self.assertTrue(self.video.exists())

    def test_changed_receipt_and_replacement_skipped(self):
        rows = self.scan()
        p = self.layer / "picture.json"
        data = json.loads(p.read_bytes())
        data["proof"]["extra"] = 2
        write(p, data)
        self.assertEqual(cc.clean(rows, self.path)["skipped"], 1)
        self.assertTrue(self.video.exists())
        rows = self.scan()
        self.video.replace(self.layer / "old.hevc")
        self.video.write_bytes(b"cache data")
        self.assertEqual(self.scan(), [])
        self.assertEqual(cc.clean(rows, self.path)["skipped"], 1)

    def test_changed_or_missing_final(self):
        rows = self.scan()
        self.dest.rename(self.root / "other.mkv")
        self.assertEqual(self.scan(), [])
        self.dest.write_bytes(b"replaced")
        self.assertEqual(cc.clean(rows, self.path)["skipped"], 1)
        self.assertTrue(self.video.exists())

    def test_foreign_owner_and_malformed_data(self):
        write(self.owner, [str(self.path), 2])
        self.assertEqual(self.scan(), [])
        write(self.owner, [str(self.path), 1])
        (self.layer / "source.json").write_bytes(b"{")
        self.assertEqual(self.scan(), [])
        write(self.layer / "source.json", self.binding)
        self.q._set(1, result=json.dumps(dict(self.proof, verified=False)))
        self.assertEqual(self.scan(), [])

    def test_cache_is_also_a_source(self):
        rows = self.scan()
        with self.q._db() as db:
            db.execute("INSERT INTO jobs(source,destination,item,state,updated) VALUES(?,?,'{}','pending',2)",
                       (str(self.video), str(self.root / "out.mkv")))
        self.assertEqual(self.scan(), [])
        self.assertEqual(cc.clean(rows, self.path)["removed"], 0)

    def test_hard_links_skipped(self):
        os.link(self.video, self.layer / "alias.hevc")
        self.assertEqual(self.scan(), [])

    def test_locked_member_does_not_remove_receipt_or_block_other_job_artifacts(self):
        other = self.pair("dual")
        rows = self.scan()
        with pc._pin(self.video, False):
            result = cc.clean(rows, self.path)
        self.assertEqual((result["removed"], result["skipped"]), (1, 1))
        self.assertFalse(other.exists())
        self.assertTrue((self.layer / "picture.json").exists())
        self.assertEqual(cc.clean(rows, self.path)["removed"], 1)

    def test_busy_database(self):
        rows = self.scan()
        with self.q._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(cc.clean(rows, self.path)["skipped"], 1)
        self.assertTrue(self.video.exists())

    def test_busy_base_retains_proof_until_manual_cleanup(self):
        other = self.pair("base")
        with pc._pin(other, False):
            cc.finish_layers(self.layer / "source.json", self.binding, 12, picture_released=False)
        self.assertTrue((self.layer / "base.json").exists())
        self.assertEqual(cc.clean(self.scan(), self.path)["files"], 4)

    def test_no_database_created_and_no_paths_as_ids(self):
        state = self.root / "missing.sqlite3"
        self.assertEqual(cc.scan(state), [])
        self.assertFalse(state.exists())
        with self.assertRaises(ValueError):
            cc.clean([str(self.dest)], self.path)

    def test_live_scratch_and_normal_teardown(self):
        for kind in ("preview", "temporary"):
            with cache_sessions.temporary(self.root, kind, state_path=self.path) as name:
                (Path(name) / cache_sessions.FILES[kind][0]).write_bytes(b"scratch")
                self.assertEqual([r["kind"] for r in self.scan()], ["picture"])
            self.assertFalse(Path(name).exists())
            self.assertEqual(list(cache_sessions.directory(self.path).iterdir()), [])

    def crash(self, kind):
        name = cache_sessions.PREFIX[kind] + "0abcdef_"
        folder = self.root / name
        folder.mkdir()
        ticket = cache_sessions.directory(self.path) / ("a"*32 + ".json")
        ticket.parent.mkdir()
        info = folder.stat()
        write(ticket, dict(kind=kind, folder=str(folder), volume=info.st_dev,
                           node=info.st_ino, token=ticket.stem, version=1))
        (folder / ".lf-session").write_bytes(ticket.stem.encode())
        tmp = folder / cache_sessions.FILES[kind][0]
        tmp.write_bytes(b"scratch")
        return tmp, ticket

    def test_closed_session_cleanup(self):
        tmp, ticket = self.crash("preview")
        item, = [r for r in self.scan() if r["kind"] == "preview"]
        self.assertEqual(cc.clean([item], self.path)["files"], 3)
        self.assertFalse(tmp.parent.exists())
        self.assertFalse(ticket.exists())
        self.assertTrue(self.video.exists())

    def test_unrecognised_files_and_unregistered_folders_untouched(self):
        tmp, ticket = self.crash("temporary")
        unknown = tmp.parent / "verified.mkv"
        unknown.write_bytes(b"unknown")
        other = self.root / ".hdr-render-abcdefgh"
        other.mkdir()
        (other / tmp.name).write_bytes(b"scratch")
        item, = [r for r in self.scan() if r["kind"] == "temporary"]
        self.assertEqual(cc.clean([item], self.path)["files"], 1)
        self.assertTrue(unknown.exists() and (other / tmp.name).exists())
        self.assertTrue(ticket.exists())

    def test_ticket_mutation(self):
        tmp, ticket = self.crash("temporary")
        item, = [r for r in self.scan() if r["kind"] == "temporary"]
        write(ticket, dict(token=ticket.stem))
        self.assertEqual(cc.clean([item], self.path)["skipped"], 1)
        self.assertTrue(tmp.exists())

    def test_cli_preview_and_apply(self):
        with patch("builtins.print") as emit:
            args = ["--state", str(self.path), "cleanup"]
            self.assertEqual(library_cli.main(args), 0)
            item, = json.loads(emit.call_args[0][0])["items"]
            self.assertTrue(self.video.exists())
            self.assertEqual(library_cli.main([*args, "--apply", item["id"]]), 0)
            self.assertEqual(json.loads(emit.call_args[0][0])["removed"], 1)
            self.assertFalse(self.video.exists())

    def imported(self):
        folder = self.root / "cache" / "episode-1"
        folder.mkdir(parents=True)
        owner = dict(original_source=str(self.dest), original_identity=file_identity(self.src),
                     key=folder.name, source=str(self.root / "stage.mkv"))
        item = dict(source=str(self.dest), legacy_key=folder.name, legacy_row=dict(identity=file_identity(self.src)))
        result = dict(self.proof, final=str(self.dest), final_identity=file_identity(self.dest),
                      sha256=hashlib.sha256(self.dest.read_bytes()).hexdigest(), action="convert")
        self.q._set(1, source=str(self.dest), item=json.dumps(item), workspace=None, result=json.dumps(result))
        write(folder / "owner.json", owner)
        return folder

    def test_imported_same_path_replacement_needs_registered_root(self):
        folder = self.imported()
        cache = self.pair("picture", folder)
        self.assertEqual(self.scan(), [])
        write(self.root / "cache-roots.json", dict(version=1, roots=[str(folder.parent)]))
        row, = self.scan()
        self.assertEqual((row["kind"], row["files"], len(row["paths"])), ("legacy", 3, 3))
        self.assertEqual(cc.clean([row], self.path)["removed"], 1)
        self.assertFalse(cache.exists())
        self.assertTrue(self.dest.exists() and self.src.exists() and self.video.exists())

    def test_reusable_or_unknown_import_cache_is_excluded(self):
        folder = self.imported()
        write(self.root / "cache-roots.json", dict(version=1, roots=[str(folder.parent)]))
        first, = self.scan()
        self.assertEqual(first["files"], 1)
        stage = self.root / "stage.mkv"
        stage.touch()
        self.assertEqual(self.scan(), [])
        stage.unlink()
        (folder / "local.srt").touch()
        self.assertEqual(cc.clean([first], self.path)["skipped"], 1)
        self.assertTrue((folder / "owner.json").exists())

    def test_unregistered_files_and_traversal_never_become_targets(self):
        folder = self.imported()
        write(self.root / "cache-roots.json", dict(version=1, roots=[str(folder / "..")]))
        self.assertEqual(self.scan(), [])
        self.assertTrue((folder / "owner.json").exists())

    def test_replaced_checkpoint_keeps_previously_unknown_file(self):
        child = self.layer / (".picture-" + "4"*64)
        child.mkdir()
        write(child / "source.json", self.binding)
        media = self.pair("picture", child)
        copy = child / "notes.txt"
        copy.touch()
        self.assertEqual(len(self.scan()), 1)
        receipt = child / "picture.json"
        doc = json.loads(receipt.read_bytes())
        doc["proof"]["picture_recipe"] = {"settings": "4"*64}
        write(receipt, doc)
        replacement, = [r for r in self.scan() if Path(r["path"]) == media]
        self.assertEqual(cc.clean([replacement], self.path)["files"], 3)
        self.assertTrue(self.video.exists() and copy.exists())
