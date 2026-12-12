import errno
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import engine
import library_runner as runner


def plan(*args):
    return dict(mode="reference", target="newdv", speed="quality", sdr_mapping="expand")


class LibraryRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.queue = runner.LibraryQueue(self.root / "database" / "q.sqlite3")
        self.calls = []

    def item(self, name, **extra):
        source = self.root / (name + ".mp4")
        source.write_bytes(("original " + name).encode())
        return dict(source=str(source), destination=str(self.root/"export"/(name + ".mkv")),
                    relative=source.name, kind="movie", title=name, **extra)

    def render(self, src, out, mode, progress, cancel, **options):
        self.calls.append((src, out, options["workspace"]))
        progress.stage("frames", 10, 20, "frames")
        progress(40, "编码画面")
        out.write_bytes(b"verified sample")
        return dict(verified=True, output_dv_profile=7, enhancement_layer="MEL", frame_count=20,
                    sha256=hashlib.sha256(b"verified sample").hexdigest())

    def execute(self, render=None, planner=plan):
        with patch.object(runner, "_check_space", return_value=None):
            return runner.run_queue(self.queue, render=render or self.render, planner=planner, wait_for_space=False)

    def rows(self):
        return self.queue.snapshot()["jobs"]

    def test_publish_and_reopen_preserves_original_and_skips_verified(self):
        a = self.item("A")
        self.queue.enqueue([a, a])
        self.execute()
        q = runner.LibraryQueue(self.queue.path)
        self.assertTrue(q.is_completed(a["source"], a["destination"]))
        self.assertEqual(q.enqueue([a]), 0)
        self.assertEqual(q.snapshot()["jobs"][0]["state"], "completed")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(Path(a["source"]).read_bytes(), b"original A")
        self.assertEqual(Path(a["destination"]).read_bytes(), b"verified sample")
        Path(a["destination"]).write_bytes(b"replacement")
        self.assertFalse(q.is_completed(a["source"], a["destination"]))
        self.assertEqual(q.enqueue([a]), 1)
        self.assertEqual(self.rows()[0]["state"], "review")

    def test_manual_pause_and_native_keep(self):
        row = self.item("A")
        self.queue.enqueue([row])
        self.queue.pause()
        self.execute()
        self.assertEqual(self.rows()[0]["state"], "pending")
        self.queue.resume()
        self.execute(planner=lambda *args: dict(keep=True, reason="原生 4K Dolby Vision"))
        item = self.rows()[0]
        self.assertEqual((item["state"], item["effective_path"]), ("kept", row["source"]))
        self.assertFalse(Path(row["destination"]).parent.exists())
        self.assertTrue(self.queue.is_completed(row["source"], row["destination"]))

    def test_sort_across_imports_and_progress_visible_to_other_client(self):
        episode = self.item("Z")
        episode.update(kind="episode", series="Z", series_length=12, episodes=[2])
        self.queue.enqueue([episode])
        self.queue.enqueue([self.item("A")])
        self.assertEqual([r["title"] for r in self.rows()], ["A", "Z"])
        def render(*args, **kw):
            result = self.render(*args, **kw)
            row = self.rows()[0]
            self.assertTrue(self.queue.snapshot()["running"])
            self.assertEqual((row["state"], row["progress"]["stage_key"], row["progress"]["total_units"]),
                             ("running", "frames", 20))
            self.queue.pause()
            return result
        self.execute(render)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.queue.snapshot()["manual_pause"])

    def test_bad_format_is_blocked_without_affecting_next_job(self):
        a, b = self.item("A"), self.item("B")
        self.queue.enqueue([a,b])
        def render(src, *args, **kw):
            answer = self.render(src, *args, **kw)
            if src.stem == "A":
                answer["output_dv_profile"] = 8
            return answer
        self.execute(render)
        self.assertEqual({r["title"]:r["state"] for r in self.rows()}, {"A":"review","B":"completed"})
        self.assertFalse(Path(a["destination"]).exists())

    def test_locked_progress_does_not_interrupt_render_or_overwrite_completion(self):
        item = self.item("A")
        self.queue.enqueue([item])
        job = self.rows()[0]["id"]

        def render(src, dest, mode, progress, cancel, **options):
            with self.queue._db() as writer:
                writer.execute("BEGIN IMMEDIATE")
                old = writer.execute("SELECT progress FROM jobs WHERE id=?", (job,)).fetchone()[0]
                progress.stage("frames", 10, 20, "frames")
                progress(40, "编码画面")
                self.assertEqual(writer.execute("SELECT progress FROM jobs WHERE id=?", (job,)).fetchone()[0], old)
            # A completion sample passes the feed throttle even if it comes immediately.
            progress.stage("frames", 20, 20, "frames")
            progress(50, "编码画面")
            self.assertEqual(self.rows()[0]["progress"]["completed_units"], 20)
            return self.render(src, dest, mode, progress, cancel, **options)

        self.execute(render)
        self.assertTrue(self.queue.is_completed(item["source"], item["destination"]))
        self.queue._try_progress(job, {"stage": "delayed"})
        self.assertEqual(self.rows()[0]["progress"]["state"], "completed")

    def test_progress_only_ignores_sqlite_contention_codes(self):
        for code in (sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED_SHAREDCACHE):
            error = sqlite3.OperationalError("extended lock result")
            error.sqlite_errorcode = code
            with self.subTest(code=code), patch.object(self.queue, "_db", side_effect=error) as connect:
                self.assertFalse(self.queue._try_progress(1, {}))
                self.assertLessEqual(connect.call_args.kwargs["timeout"], 0.05)
        with self.queue._db() as db:
            db.execute("CREATE TRIGGER bad_progress BEFORE UPDATE OF progress ON jobs "
                       "BEGIN SELECT missing_progress_function(); END")
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.queue._try_progress(1, {})
        self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_ERROR)

    def test_failed_item_can_retry_with_same_checkpoint_directory(self):
        self.queue.enqueue([self.item("A")])
        seen = []
        def fail(src, dest, mode, progress, cancel, **kw):
            seen.append(kw["workspace"])
            raise RuntimeError("temporary failure")
        self.execute(fail)
        row = self.rows()[0]
        self.assertEqual(row["state"],"failed")
        self.assertEqual(self.queue.retry_failed([row["id"]]),1)
        self.execute()
        self.assertEqual(self.calls[0][2],seen[0])
        self.assertEqual(self.rows()[0]["attempts"],2)

    def test_unexpected_destination_and_source_alias_are_protected(self):
        a = self.item("A")
        b = self.item("B")
        b["destination"] = b["source"]
        self.queue.enqueue([a,b])
        def conflict(src, destination, *args, **kwargs):
            result = self.render(src, destination, *args, **kwargs)
            Path(a["destination"]).write_bytes(b"user data")
            return result
        self.execute(conflict)
        self.assertEqual(Path(a["destination"]).read_bytes(), b"user data")
        self.assertEqual(Path(b["source"]).read_bytes(), b"original B")
        self.assertTrue(all(job["state"]=="review" for job in self.rows()))

    def test_recover_already_published_verified_file_without_encoding(self):
        a = self.item("A")
        self.queue.enqueue([a])
        real = self.queue._set
        def interrupt(job_id,**updates):
            if updates.get("state") == "completed":
                raise KeyboardInterrupt()
            return real(job_id,**updates)
        with patch.object(self.queue,"_set",side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute()
        self.assertTrue(Path(a["destination"]).is_file())
        self.assertEqual(self.rows()[0]["state"], "running")
        self.execute()
        self.assertEqual((self.rows()[0]["state"],len(self.calls)),("completed",1))

    def test_space_preflight_and_mid_export_enospc_are_paused(self):
        a = self.item("A")
        self.queue.enqueue([a])
        with patch.object(runner, "_check_space", side_effect=runner.LowSpace(self.root, 5, 20)):
            runner.run_queue(self.queue,render=self.render,planner=plan,wait_for_space=False)
        self.assertEqual(self.queue.snapshot()["space"]["required_bytes"],20)
        self.assertEqual(self.rows()[0]["state"],"pending")
        self.assertFalse(self.calls)
        def full(*args, **kwargs):
            raise OSError(errno.ENOSPC,"No space left on device")
        self.execute(full)
        self.assertTrue(self.queue.snapshot()["paused"])
        self.assertEqual(self.rows()[0]["state"],"pending")
        self.assertGreater(self.queue.snapshot()["space"]["required_bytes"],2 * runner.GiB)

    def test_worker_exclusion(self):
        self.queue.enqueue([self.item("A")])
        with runner._worker_lock(self.queue.path):
            self.execute()
            self.assertFalse(self.calls)
        self.execute()
        self.assertEqual(len(self.calls),1)

    def test_pipeline_waits_for_signal_then_overlaps_exactly_two(self):
        self.queue.enqueue([self.item(key) for key in "ABCD"])
        tail_started = threading.Event()
        second_started = threading.Event()
        mutex = threading.Lock()
        started = []
        simultaneous = encoding = max_active = max_picture = 0
        def render(src, destination, *args, **options):
            nonlocal simultaneous, encoding, max_active, max_picture
            name = src.stem
            with mutex:
                simultaneous += 1
                encoding += 1
                max_active = max(max_active, simultaneous)
                max_picture = max(max_picture, encoding)
                started.append(name)
            try:
                try:
                    if name == "A":
                        self.assertFalse(second_started.wait(.15))
                    if name == "B":
                        self.assertTrue(tail_started.is_set())
                        self.assertEqual(sum(row["state"] == "running" for row in self.rows()), 2)
                        second_started.set()
                finally:
                    with mutex:
                        encoding -= 1
                if name == "A":
                    tail_started.set()
                options["picture_ready"]()
                options["picture_ready"]()  # duplicate notification cannot release the next job's gate
                if name == "A":
                    self.assertTrue(second_started.wait(3), "B did not enter the picture stage after release")
                return self.render(src, destination, *args, **options)
            finally:
                with mutex:
                    simultaneous -= 1
        self.execute(render)
        # _run_one records worker exceptions in SQLite. Surface that original
        # exception before checking counters, even under a slow or locked DB.
        rows = self.rows()
        self.assertEqual([(r["title"],r["state"],r["error"]) for r in rows if r["state"] != "completed"], [])
        self.assertEqual((max_active,max_picture),(2,1))
        self.assertEqual(started,list("ABCD"))

    def test_pipeline_disk_pause_drains_inflight_and_can_resume(self):
        self.queue.enqueue([self.item(key) for key in "ABC"])
        b_entered = threading.Event()
        def partial(src, dest, *args, **opts):
            if src.stem == "A":
                opts["picture_ready"]()
                self.assertTrue(b_entered.wait(3))
            if src.stem == "B":
                b_entered.set()
                raise OSError(errno.ENOSPC, "No space left on device")
            return self.render(src, dest, *args, **opts)
        self.execute(partial)
        states = {r["title"]:r["state"] for r in self.rows()}
        self.assertEqual(states,dict(A="completed",B="pending",C="pending"))
        self.assertTrue(self.queue.snapshot()["paused"])
        # Simulate space recovery on the test output volume.
        available = shutil.disk_usage(self.root)
        with patch("library_runner.shutil.disk_usage",return_value=available._replace(free=available.free+3*runner.GiB)):
            self.execute()
        self.assertTrue(all(r["state"] == "completed" for r in self.rows()))

    def test_abrupt_worker_exit_restores_both_jobs_and_owned_checkpoints(self):
        self.queue.enqueue([self.item(name) for name in "AB"])
        program = """
import os, sys, threading
from library_runner import LibraryQueue, run_queue
def plan(*args):
    return dict(mode='reference', target='newdv', speed='quality', sdr_mapping='expand')
def crash(source, destination, *args, **options):
    work = options['workspace']
    work.mkdir()
    (work/'checkpoint').write_text(source.stem)
    if source.stem == 'B':
        os._exit(73)
    options['picture_ready']()
    threading.Event().wait(20)
run_queue(LibraryQueue(sys.argv[1]), planner=plan, render=crash)
"""
        parent = Path(runner.__file__).parent
        # The child tests OS lock release on a hard exit, independent of free
        # storage capacity in the environment running the unit suite.
        program = "import library_runner\nlibrary_runner._check_space=lambda *a: None\n" + program
        process = subprocess.run([sys.executable, "-B", "-c", program, str(self.queue.path)],
                                 cwd=parent, timeout=15, capture_output=True)
        self.assertEqual(process.returncode,73,process.stderr)
        self.assertFalse(self.queue.snapshot()["running"])
        self.assertEqual([r["state"] for r in self.rows()], ["running","running"])
        def recover(src, dest, *args, **options):
            checkpoint = options["workspace"]/"checkpoint"
            self.assertEqual(checkpoint.read_text(),src.stem)
            checkpoint.unlink()
            return self.render(src,dest,*args,**options)
        self.execute(recover)
        self.assertEqual([r["state"] for r in self.rows()],["completed","completed"])
        self.assertTrue(all(r["attempts"] == 2 for r in self.rows()))

    def test_detects_native_dynamic_from_stream_or_later_frame(self):
        source = Path(self.item("A")["source"])
        stream = dict(index=0,codec_type="video",codec_name="hevc",width=3840,height=1600)
        def probe_dynamic(args, line, **kw):
            line("frame|pkt_pos=1")
            line("side_data|side_data_type=HDR Dynamic Metadata SMPTE2094-40 (HDR10+)")
            raise AssertionError("keep should exit as soon as a dynamic frame is found")
        progress = runner.ProgressFeed(lambda *x:None)
        with patch.object(engine,"_tool",return_value="ffprobe"), patch.object(engine,"_probe",return_value={"streams":[stream]}), \
             patch.object(engine,"_Runner",return_value=probe_dynamic):
            self.assertIn("HDR10+",runner._plan(source,{},progress,threading.Event())["reason"])
            stream["side_data_list"]=[dict(dv_profile=7)]
            self.assertIn("Dolby Vision",runner._plan(source,{},progress,threading.Event())["reason"])

    def test_published_rescan_only_refreshes_metadata(self):
        row = self.item("A")
        self.queue.enqueue([row])
        self.execute()
        with patch("library_runner._metadata",return_value={"warnings":["new metadata"]}) as organize:
            self.queue.enqueue([dict(row,status="completed",reason="verified_output",tmdb_online=True)])
            self.execute()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.rows()[0]["warnings"],["new metadata"])
        self.assertTrue(organize.call_args.args[0]["tmdb_online"])

    def test_kept_rescan_refreshes_source_sidecars_without_reprobe(self):
        row = self.item("Original")
        self.queue.enqueue([row])
        with patch("library_runner._metadata",return_value={"warnings":[]}) as metadata:
            self.execute(planner=lambda *args: dict(keep=True,reason="原片已是 4K Dolby Vision"))
            self.assertTrue(metadata.call_args.kwargs["kept"])
            self.assertEqual(self.queue.enqueue([dict(row,status="pending",tmdb_online=True)]),1)
            self.execute(planner=lambda *args: self.fail("must reuse proved native source"))
            self.assertTrue(metadata.call_args.kwargs["kept"])
            self.assertTrue(metadata.call_args.args[0]["tmdb_online"])
            self.assertEqual(metadata.call_count,2)
        self.assertFalse(Path(row["destination"]).exists())
        self.assertEqual(self.rows()[0]["state"],"kept")

    @unittest.skipUnless(os.name == "nt","Windows handle-based deletion")
    def test_cleanup_requires_opt_in_confirmed_paths_and_verified_unchanged_files(self):
        a = self.item("A",allow_source_cleanup=True)
        b = self.item("B")
        self.queue.enqueue([a,b])
        self.execute()
        ids = {row["title"]:row["id"] for row in self.rows()}
        self.assertTrue(self.queue.cleanup_preview(ids["A"])["eligible"])
        with self.assertRaises(ValueError):
            self.queue.cleanup_source(ids["A"],a["source"],a["destination"])
        self.assertFalse(self.queue.cleanup_source(ids["A"],b["source"],a["destination"],confirm_permanent=True)["removed"])
        self.queue.enqueue([dict(b,status="completed",allow_source_cleanup=True)])
        self.execute()
        self.assertFalse(self.queue.cleanup_preview(ids["B"])["eligible"])
        self.assertTrue(Path(a["source"]).exists() and Path(b["source"]).exists())
        result = self.queue.cleanup_source(ids["A"],a["source"],a["destination"],confirm_permanent=True)
        self.assertTrue(result["removed"],result)
        self.assertFalse(Path(a["source"]).exists())
        self.assertEqual(Path(a["destination"]).read_bytes(),b"verified sample")
        self.assertTrue(self.queue.is_completed(a["source"],a["destination"]))
        again = self.queue.cleanup_source(ids["A"],a["source"],a["destination"],confirm_permanent=True)
        self.assertTrue(again["removed"])
        Path(a["source"]).write_bytes(b"new original")
        self.assertFalse(self.queue.cleanup_source(ids["A"],a["source"],a["destination"],confirm_permanent=True)["removed"])
        self.assertEqual(Path(a["source"]).read_bytes(),b"new original")

    @unittest.skipUnless(os.name == "nt","Windows handle-based deletion")
    def test_cleanup_rejects_shared_kept_and_changed_output(self):
        a = self.item("A",allow_source_cleanup=True)
        b = self.item("B",allow_source_cleanup=True)
        self.queue.enqueue([a,b])
        self.execute(planner=lambda src,*args: dict(keep=True,reason="native") if src.stem == "B" else plan())
        ids = {r["title"]:r["id"] for r in self.rows()}
        alias = self.root/"alias.mp4"
        os.link(a["source"],alias)
        self.assertFalse(self.queue.cleanup_preview(ids["A"])["eligible"])
        self.assertFalse(self.queue.cleanup_preview(ids["B"])["eligible"])
        alias.unlink()
        Path(a["destination"]).write_bytes(b"other video")
        self.assertFalse(self.queue.cleanup_source(ids["A"],a["source"],a["destination"],confirm_permanent=True)["removed"])
        self.assertTrue(Path(a["source"]).exists() and Path(b["source"]).exists())

    @unittest.skipUnless(os.name == "nt","Windows handle-based deletion")
    def test_cleanup_interruption_keeps_intent_without_deleting_on_reopen(self):
        a = self.item("A",allow_source_cleanup=True)
        self.queue.enqueue([a])
        self.execute()
        key = self.rows()[0]["id"]
        with patch("library_runner._delete_locked",side_effect=KeyboardInterrupt()), self.assertRaises(KeyboardInterrupt):
            self.queue.cleanup_source(key,a["source"],a["destination"],confirm_permanent=True)
        self.queue = runner.LibraryQueue(self.queue.path)
        self.execute()
        self.assertEqual(self.rows()[0]["source_cleanup"],"intent")
        self.assertTrue(Path(a["source"]).exists())
        replacement = self.root/"new.mp4"
        replacement.write_bytes(b"new generation")
        os.replace(replacement,a["source"])
        result=self.queue.cleanup_source(key,a["source"],a["destination"],confirm_permanent=True)
        self.assertFalse(result["removed"])
        self.assertEqual(Path(a["source"]).read_bytes(),b"new generation")

    @unittest.skipUnless(os.name == "nt","Windows handle-based deletion")
    def test_auto_cleanup_only_new_double_opt_in_and_never_movie_marked_as_episode(self):
        items = [
            self.item("A",allow_source_cleanup=True,auto_cleanup_source=True),
            self.item("B",allow_source_cleanup=True),
            self.item("C",auto_cleanup_source=True),
            self.item("Movie S01E01E02",allow_source_cleanup=True,auto_cleanup_source=True),
        ]
        self.queue.enqueue(items)
        self.execute()
        self.assertFalse(Path(items[0]["source"]).exists())
        self.assertTrue(all(Path(r["source"]).exists() for r in items[1:]))
        self.assertTrue(all(Path(r["destination"]).is_file() for r in items))
        rows = {r["title"]:r for r in self.rows()}
        self.assertEqual(rows["Movie S01E01E02"]["source_cleanup"],"held")
        self.assertEqual(rows["Movie S01E01E02"]["state"],"completed")
        self.queue.enqueue([dict(items[1],status="completed",auto_cleanup_source=True)])
        self.execute()
        self.assertTrue(Path(items[1]["source"]).exists())

    @unittest.skipUnless(os.name == "nt","Windows handle-based deletion")
    def test_auto_cleanup_restart_checks_hash_even_if_identity_matches(self):
        items = [self.item(n,allow_source_cleanup=True,auto_cleanup_source=True) for n in "ABC"]
        self.queue.enqueue(items)
        with patch("library_runner._auto_cleanup"):
            self.execute()
        for item,col in ((items[1],"source"),(items[2],"destination")):
            file = Path(item[col]); st = file.stat()
            file.write_bytes(b"x" * st.st_size)
            os.utime(file,ns=(st.st_atime_ns,st.st_mtime_ns))
        self.queue = runner.LibraryQueue(self.queue.path)
        self.execute()
        self.assertFalse(Path(items[0]["source"]).exists())
        self.assertTrue(all(Path(r["source"]).exists() for r in items[1:]))
        self.assertTrue(all(r["state"] == "completed" for r in self.rows()))
        self.assertEqual([r["source_cleanup"] for r in self.rows()],["removed","held","held"])
        self.assertTrue(all("SHA-256" in r["cleanup_message"] for r in self.rows()[1:]))
        self.execute()
        self.assertEqual(len(self.calls),3)

    def test_live_action_route_needs_explicit_mark_and_supported_source(self):
        source = Path(self.item("A")["source"])
        info = dict(supported=True, source_type="sdr",can_sdr_live=True)
        video = dict(index=0,codec_type="video",width=1920,height=1080)
        with patch.object(engine,"_probe",return_value={"streams":[video]}), \
             patch.object(engine,"_describe",return_value=info), \
             patch("encode_policy.recommended_mode",return_value="reference"):
            def mode(item):
                return runner._plan(source,item,None,threading.Event())["mode"]
            self.assertEqual(mode(dict(mode="sdr_live")),"reference")
            self.assertEqual(mode(dict(live_action_sdr=True)),"sdr_live")
            self.assertEqual(mode(dict(live_action_sdr=True,sdr_mapping="auto")),"reference")
            info["can_sdr_live"] = False
            self.assertEqual(mode(dict(live_action_sdr=True)),"reference")


if __name__ == "__main__":
    unittest.main()
