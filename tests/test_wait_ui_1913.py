"""Queue and export wait states, using only temporary preferences and databases."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, QThreadPool
from PySide6.QtWidgets import QApplication
import library_window
from localization import Translator


class WaitDisplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        settings = QSettings(str(root / "preferences.ini"), QSettings.IniFormat)
        with patch.object(library_window, "default_state_path", return_value=root / "queue.db"):
            self.w = library_window.LibraryWindow(None, Translator("zh-CN"), settings)
        self.addCleanup(self.dispose)
        self.job = dict(id=2, source="next.mkv", state="running", progress=dict(
            stage_key="gpu_light_queue", stage="等待前一项显卡测光", wait_seconds=75,
            percent=37, completed_units=0, total_units=200, unit="frames", stage_remaining_seconds=90))
        self.owner = dict(id=1, source="first.mkv", state="running", updated=time.time(), progress=dict(
            stage_key="gpu_light", stage="GPU 逐帧测光", completed_units=75, total_units=100,
            unit="frames", percent=53, units_per_second=5, stage_remaining_seconds=5))
        self.w.state = dict(jobs=[self.job, self.owner], running=True)
        self.w.render()

    def dispose(self):
        self.w.close()
        QThreadPool.globalInstance().waitForDone(5000)
        self.app.processEvents()
        self.w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_owner_eta_does_not_leak_into_the_queued_job(self):
        w = self.w
        self.assertTrue(w.bar.isHidden())
        self.assertEqual("排队中", w.table.item(0, 1).text())
        self.assertNotIn("%", w.table.item(0, 3).text())
        self.assertIn("已等待 00:01:15", w.stage_percent.text())
        self.assertIn("first.mkv", w.stage.text())
        self.assertIn("75.0%", w.stage.text())
        self.assertIn("前项约剩 00:00:05", w.stage.text())
        self.assertNotIn("00:01:30", w.stage.text())
        self.job["progress"]["wait_seconds"] += 1
        self.owner["progress"]["units_per_second"] = None
        w.render()
        self.assertIn("00:01:16", w.table.item(0, 3).text())
        self.assertNotIn("前项约剩", w.stage.text())
        self.owner["updated"] -= 60
        w.render()
        self.assertNotIn("first.mkv", w.stage.toolTip())
        self.job["progress"] = self.owner["progress"].copy()
        w.render()
        self.assertFalse(w.bar.isHidden())
        self.assertEqual("53%", w.stage_percent.text())
        self.assertIn("75 / 100", w.stage.text())

    def test_legacy_busy_and_disconnected(self):
        w = self.w
        p = self.job["progress"]
        del p["wait_seconds"]
        p.update(stage_key="gpu_light_wait", stage="等待 GPU 逐帧测光：其他测光任务占用显卡")
        w.set_language(Translator("en"))
        self.assertEqual("Queued", w.table.item(0, 1).text())
        self.assertFalse(w.stage_percent.text())
        p.update(stage="等待显卡测光资源", wait_seconds=3)
        w.render()
        self.assertEqual("Waiting", w.table.item(0, 1).text())
        self.assertNotIn("first.mkv", w.stage.toolTip())
        self.assertIn("Waited 00:00:03", w.stage_percent.text())
        w.set_language(Translator("ja"))
        self.assertIn("待機時間", w.stage_percent.text())
        w.state.update(running=False)
        w.render()
        self.assertTrue(w.now.isHidden())
