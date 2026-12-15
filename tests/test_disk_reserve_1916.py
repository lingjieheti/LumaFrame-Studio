"""No production config, disk-filling writes or real encoders."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import disk_reserve as disk
import engine
import library_cli
import library_runner as runner
import preview

G = disk.GiB


class Reservation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root)))
        self.queue = runner.LibraryQueue(self.root/"data"/"queue.sqlite3")
        self.usage = disk.shutil.disk_usage(self.root)
        self.calls = []

    def free(self, amount):
        return patch.object(disk.shutil, "disk_usage", return_value=self.usage._replace(free=amount))

    def test_volume_identity_explicit_zero_and_limits(self):
        self.assertFalse(disk.has_setting(self.root))
        self.assertEqual(disk.get_gib(self.root, default=500), 500)
        disk.set_gib(self.root, 500)
        self.assertEqual(disk.get_gib(self.root/"missing"/"out.mkv"), 500)
        disk.set_gib(self.root, 0)
        self.assertTrue(disk.has_setting(self.root))
        self.assertEqual(disk.get_gib(self.root, default=500), 0)
        for bad in (-1, 1.5, True, "3", disk.MAX_GIB+1):
            with self.assertRaises(ValueError):
                disk.set_gib(self.root, bad)
        disk.set_gib(self.root, disk.MAX_GIB)
        self.assertEqual(disk.get_gib(self.root), disk.MAX_GIB)

    def test_two_volumes_letter_change_and_concurrent_saves(self):
        def key(path):
            return str(path), "mounted"
        with patch.object(disk, "_identity", side_effect=key), self.free(600*G):
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda i: disk.set_gib(str(i), i+1), range(8)))
            self.assertEqual([disk.get_gib(str(i)) for i in range(8)], list(range(1,9)))
        with patch.object(disk, "_identity", return_value=("5", "new mount")):
            self.assertEqual(disk.get_gib("new mount"), 6)

    def test_invalid_document_never_disables_protection(self):
        disk.set_gib(self.root, 500)
        p = disk.policy_path()
        p.write_bytes(b'{"version":1,"volumes":{"key":{"path":"x","reserve_gib":-1}}}')
        bad = p.read_bytes()
        with self.assertRaises(ValueError):
            disk.get_gib(self.root)
        with self.assertRaises(ValueError):
            disk.set_gib(self.root, 1)
        self.assertEqual(p.read_bytes(), bad)

    def test_cli_without_queue_or_other_setting_changes(self):
        other = disk.policy_path().with_name("light-policy.json")
        other.parent.mkdir(exist_ok=True,parents=True)
        other.write_bytes(b'{"mode":"gpu-only"}')
        for extra in (["500"], []):
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(library_cli.main(["disk-reserve",str(self.root),*extra]),0)
            self.assertEqual(json.loads(out.getvalue())["reserve_gib"],500)
        self.assertEqual(other.read_bytes(), b'{"mode":"gpu-only"}')
        self.assertFalse(runner.default_state_path().exists())

    def test_threshold_and_no_cross_drive_reservation(self):
        disk.set_gib(self.root, 500)
        with self.free(532*G):
            disk.check(self.root, 2*G, slots=1)
            with self.assertRaises(disk.LowSpace) as issue:
                disk.check(self.root, 2*G, slots=2)
            self.assertEqual(issue.exception.details["required_bytes"],564*G)
            self.assertEqual(disk.refresh(issue.exception.details)["required_bytes"],532*G)
        with self.free(532*G-1), self.assertRaises(disk.LowSpace):
            disk.check(self.root, 2*G, slots=1)
        disk.set_gib(self.root, 0)
        with self.free(2*G):
            disk.check(self.root, 2*G, slots=2)
        with self.free(2*G-1), self.assertRaises(disk.LowSpace):
            disk.check(self.root, 2*G)

    def test_running_export_observes_external_change_without_user_cancel(self):
        user = threading.Event()
        with self.free(501*G):
            with self.assertRaises(disk.LowSpace):
                with disk.watch(self.root, user, interval=.01) as cancel:
                    disk.set_gib(self.root, 501)
                    self.assertTrue(cancel.wait(2))
                    engine._check_cancel(cancel)
        self.assertFalse(user.is_set())

    def test_preview_refuses_before_any_temp_output(self):
        disk.set_gib(self.root,500)
        with self.free(500*G), patch.object(engine, "_probe") as probe:
            with self.assertRaises(disk.LowSpace):
                preview.render_sample("in.mp4",self.root/"sample.mkv","reference",lambda *_:None,
                                      threading.Event(),target="newdv",duration=40)
            probe.assert_not_called()
        self.assertFalse(list(self.root.glob(".lf-sample-*")))

    def add(self,name):
        src = self.root/(name+".mp4")
        src.write_bytes(name.encode())
        dest = self.root/"out"/(name+".mkv")
        self.queue.enqueue([dict(source=str(src),destination=str(dest),title=name,relative=src.name,kind="movie")])
        return dest

    def render(self, source, staged, *args, **kwargs):
        self.calls.append(source.stem)
        staged.write_bytes(b"verified")
        return dict(verified=True,output_dv_profile=7,enhancement_layer="MEL")

    def execute(self, render=None):
        plan = lambda *_: dict(mode="reference",target="newdv",speed="quality",sdr_mapping="expand")
        with patch("soft_subtitles.optimize",return_value={"status":"skipped"}):
            runner.run_queue(self.queue, planner=plan,render=render or self.render,wait_for_space=False)

    def test_lowering_threshold_after_reopen_and_manual_pause(self):
        dest = self.add("one")
        disk.set_gib(self.root, 500)
        with self.free(528*G):
            self.execute()
            state = self.queue.snapshot()
            self.assertEqual(state["space"]["reserve_bytes"],500*G)
            self.assertEqual(state["jobs"][0]["state"],"pending")
            self.assertEqual(self.calls,[])
            self.queue.pause()
            disk.set_gib(self.root, 490)
            self.queue = runner.LibraryQueue(self.queue.path)
            self.execute()
            self.assertFalse(dest.exists())
            self.assertTrue(self.queue.snapshot()["manual_pause"])
            self.queue.resume()
            self.execute()
        self.assertTrue(dest.is_file())
        self.assertEqual(self.calls,["one"])

    def test_verified_receipt_resume_does_not_repeat_video(self):
        dest = self.add("one")
        def increase(*args, **opts):
            proof = self.render(*args,**opts)
            disk.set_gib(self.root,600)
            return proof
        with self.free(600*G):
            self.execute(increase)
            self.assertEqual(self.queue.snapshot()["jobs"][0]["state"],"pending")
            self.assertFalse(dest.exists())
            self.assertEqual(len(list(self.root.rglob("verified-*.mkv"))),1)
            disk.set_gib(self.root,599)
            self.execute()
        self.assertEqual(self.calls,["one"])
        self.assertEqual(dest.read_bytes(),b"verified")

    def test_two_claims_same_volume_only_one_fits(self):
        self.add("one")
        self.add("two")
        first,_=runner._claim(self.queue)
        second,_=runner._claim(self.queue)
        disk.set_gib(self.root,500)
        with self.free(540*G):
            with self.assertRaises(disk.LowSpace) as exc:
                runner._admit(self.queue,second,self.root,2*G)
            self.assertEqual(exc.exception.details["required_bytes"],564*G)
            with patch.object(disk,"volume",side_effect=lambda p:"another" if p==first["destination"] else "test"), \
                    patch.object(disk,"get_gib",return_value=500):
                runner._admit(self.queue,second,self.root,2*G)

    def test_interrupted_encoder_does_not_loop_on_cleaned_scratch(self):
        disk.set_gib(self.root,500)
        cancel = threading.Event()
        with self.assertRaises(disk.LowSpace) as issue:
            with self.free(550*G), patch.object(runner,"_check_space",
                    side_effect=disk.LowSpace(self.root,500*G,501*G,reserve=500*G)):
                with runner._disk_guard(self.root,cancel):
                    self.assertTrue(cancel.wait(4))
                    engine._check_cancel(cancel)
        with self.free(550*G):
            self.assertEqual(disk.refresh(issue.exception.details)["required_bytes"],551*G)
        disk.set_gib(self.root,490)
        with self.free(550*G):
            self.assertEqual(disk.refresh(issue.exception.details)["required_bytes"],541*G)

    def test_explicit_resume_rechecks_imported_pause_only(self):
        self.queue.pause()
        for name in ("reserve1915","other"):
            state = json.dumps({name:True,"path":str(self.root),"required_bytes":22})
            with self.queue._db() as db:
                db.execute("UPDATE control SET space=?",(state,))
            self.queue.resume()
            self.assertEqual(bool(self.queue.snapshot()["space"]),name=="other")
