import os
import threading
import unittest
from unittest.mock import patch
import uuid

import gpu_wait


@unittest.skipUnless(os.name == "nt", "Windows measurement queue")
class GpuTurnTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(gpu_wait, "MUTEX_NAME", "Local\\LumaFrame.Test." + uuid.uuid4().hex))

    def test_owner_release_hands_off_without_overlapping(self):
        entered, release = threading.Event(), threading.Event()
        def owner():
            with gpu_wait.measurement_turn(480) as allowed:
                if allowed:
                    entered.set()
                    release.wait(5)
        worker = threading.Thread(target=owner)
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            with gpu_wait.measurement_turn(480, waiting=release.set) as allowed:
                self.assertTrue(allowed)
                self.assertTrue(release.is_set())
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())

    def test_timeout_and_cancel_do_not_release_the_owner(self):
        results = []
        def contender():
            cancel = threading.Event()
            with gpu_wait.measurement_turn(2) as allowed:
                results.append(allowed)
            try:
                with gpu_wait.measurement_turn(480, cancel, cancel.set):
                    results.append("unexpected")
            except InterruptedError:
                results.append("cancelled")
        with gpu_wait.measurement_turn(480) as allowed:
            self.assertTrue(allowed)
            worker = threading.Thread(target=contender)
            worker.start()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results,[False,"cancelled"])
