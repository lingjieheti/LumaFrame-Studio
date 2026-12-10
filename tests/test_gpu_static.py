"""Public CUDA admission, calibration, fallback, and locked checkpoint binding."""
from contextlib import contextmanager
from contextvars import Context
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import threading
from unittest.mock import patch
import uuid

import gpu_static
import gpu_wait
import light_native


class Runner:
    cancel = None

    def __init__(self, picture):
        self.gpu_picture = (picture, hashlib.sha256(picture.read_bytes()).hexdigest())
        self.commands = []
        self.bad_calibration = False
        self.full_error = None

    def __call__(self, cmd, callback=None, **opts):
        name = Path(cmd[0]).name
        self.commands.append(name)
        if cmd[1] == "--check-gpu":
            return "cuda-static-light\n"
        if name == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"sample")
            return
        calibration = Path(cmd[1]).name == "sample.hevc"
        if name == "light_gpu.exe" and not calibration and self.full_error:
            callback("0 2 1")
            raise self.full_error
        peak = 3 if name == "light_gpu.exe" and calibration and self.bad_calibration else 2
        for i in range(int(cmd[2])):
            callback(f"{i} {peak} 1")


@unittest.skipUnless(os.name=="nt","Windows shared-read leases")
class PublicGPU(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(gpu_wait, "MUTEX_NAME", "Local\\LumaFrame.Test." + uuid.uuid4().hex))
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        stock = self.root / "light_native.exe"
        hashes = {}
        for name in ("light_gpu.exe",stock.name,*light_native.LIBRARIES):
            (self.root/name).write_bytes(name.encode())
            hashes[name] = hashlib.sha256(name.encode()).hexdigest()
        data = {"gpu_sha256":hashes["light_gpu.exe"], "exe_sha256":hashes[stock.name],
                "inputs":{"dll_sha256":{k:hashes[k] for k in light_native.LIBRARIES}}}
        (self.root/"build.json").write_text(json.dumps(data),"utf8")
        self.source = self.root/"picture.hevc"
        self.source.write_bytes(b"verified-picture")
        self.run = Runner(self.source)
        p = patch.object(light_native,"HELPER",stock)
        p.start()
        self.addCleanup(p.stop)

    def scan(self):
        return light_native.scan(self.source,(3840,2160),(0,0,3840,2160),"topleft",16,self.run,None)

    def test_success_and_ineligible_source(self):
        self.assertEqual(len(self.scan()),16)
        self.assertEqual(self.run.light_backend,"nvdec_cuda")
        self.assertEqual(self.run.commands,["light_gpu.exe","ffmpeg","light_native.exe","light_gpu.exe","light_gpu.exe"])
        self.run.commands.clear()
        self.run.gpu_picture = (self.root/"different.hevc","1"*64)
        self.assertEqual(len(self.scan()),16)
        self.assertEqual(self.run.commands,["light_native.exe"])

    def test_partial_rows_restart_and_bad_calibration(self):
        self.run.full_error = RuntimeError("GPU guard yielded")
        self.assertEqual(self.scan(),[(2.,1.)]*16)
        self.assertEqual(self.run.commands[-1],"light_native.exe")
        self.run.bad_calibration = True
        self.run.commands.clear()
        self.assertEqual(len(self.scan()),16)
        self.assertEqual(self.run.commands,["light_gpu.exe","ffmpeg","light_native.exe","light_gpu.exe","light_native.exe"])

    def test_changed_picture_cancel_disk_error(self):
        self.source.write_bytes(b"changed-picture")
        with self.assertRaises(gpu_static.ChangedPicture):
            self.scan()
        self.source.write_bytes(b"verified-picture")
        for problem in (InterruptedError(),OSError(28,"disk full")):
            self.run.full_error = problem
            with self.assertRaises(type(problem)):
                self.scan()

    def test_lease_denies_writes_and_release_restores_access(self):
        with gpu_static.read_lease(self.source):
            with self.assertRaises(PermissionError):
                self.source.open("wb")
        self.source.write_bytes(b"ok")

    def test_live_checkpoint_skips_one_hash_only_in_its_scope(self):
        identity = gpu_static._identity(self.source.stat())
        counted = []
        with gpu_static.checkpoint_lease(self.source, identity, None, counted.append) as bound:
            self.run.gpu_picture_lease = bound
            self.assertEqual(counted[-1], self.source.stat().st_size)
            original = gpu_static.digest
            seen = []
            def observe(stream, cancel, *args):
                seen.append(gpu_static._identity(os.fstat(stream.fileno())))
                return original(stream, cancel, *args)
            with patch.object(gpu_static, "digest", side_effect=observe):
                self.assertEqual(len(self.scan()), 16)
                self.assertNotIn(identity, seen)
                # Another execution context and a fabricated copy cannot borrow the proof.
                self.assertEqual(len(Context().run(self.scan)), 16)
                self.assertEqual(seen.count(identity), 1)
                self.run.gpu_picture_lease = replace(bound)
                self.assertEqual(len(self.scan()), 16)
                self.assertEqual(seen.count(identity), 2)
            self.run.gpu_picture_lease = bound
            self.run.gpu_picture = (self.source, "f"*64)
            with self.assertRaises(gpu_static.ChangedPicture):
                self.scan()
            self.run.gpu_picture = (self.source, bound.sha256)
            alternate = self.root / "other-name.hevc"
            os.link(self.source, alternate)
            with self.assertRaises(PermissionError):
                alternate.open("r+b")
            replacement = self.root / "replacement.hevc"
            replacement.write_bytes(b"changed")
            with self.assertRaises(PermissionError):
                os.replace(replacement, self.source)
            self.run.cancel = threading.Event()
            self.run.cancel.set()
            with self.assertRaises(InterruptedError):
                self.scan()
        self.run.cancel = None
        old = self.source.stat()
        self.source.write_bytes(b"x" * old.st_size)
        os.utime(self.source, ns=(old.st_atime_ns, old.st_mtime_ns))
        # Even the authentic object cannot reuse a proof after release.
        with self.assertRaises(gpu_static.ChangedPicture):
            self.scan()


if __name__ == "__main__":
    unittest.main()
