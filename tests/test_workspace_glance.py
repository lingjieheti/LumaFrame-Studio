"""Check read-only summaries and desktop interaction with isolated settings."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QSettings, Qt, QThreadPool
from PySide6.QtWidgets import QApplication

import main
import queue_glance


class WorkspaceGlanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "Queue space #1" / "queue.sqlite3"
        settings = QSettings(str(root / "prefs.ini"), QSettings.IniFormat)
        settings.setValue("uiLanguage", "zh-CN")
        self.enterContext(patch.object(queue_glance, "default_state_path", return_value=self.path))
        self.enterContext(patch.object(main, "nvidia_gpu_name", return_value="Test GPU"))
        with patch.object(main, "QSettings", return_value=settings):
            self.w = main.Studio()
        self.w.setAttribute(Qt.WA_DontShowOnScreen)
        self.addCleanup(self.close)

    def close(self):
        self.w.close()
        QThreadPool.globalInstance().waitForDone(5000)
        self.app.processEvents()

    def test_sidebar_never_creates_a_database_or_counts_incomplete_jobs(self):
        self.assertEqual({}, queue_glance.read_counts(self.path))
        self.assertFalse(self.path.parent.exists())
        self.path.parent.mkdir()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE jobs(state TEXT)")
            db.executemany("INSERT INTO jobs VALUES(?)", [(s,) for s in
                           ("failed", "review", "completed", "kept", "running", "pending")])
        before = self.path.read_bytes()
        w = self.w
        w.resize(1120, 700)
        w.show()
        QThreadPool.globalInstance().waitForDone(5000)
        self.app.processEvents()
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual([self.path], list(self.path.parent.iterdir()))
        self.assertTrue(w.glance.isVisible())
        self.assertEqual("2 / 6", w.glance.ratio.text())
        self.assertEqual(2, w.glance.bar.value())
        self.assertIn("待检查 2", w.glance.detail.text())
        w.languages.setCurrentIndex(w.languages.findData("en"))
        self.assertIn("Needs review", w.glance.detail.text())
        w.resize(720, 480)
        self.app.processEvents()
        self.assertFalse(w.glance.timer.isActive())
        self.assertTrue(w.glance.isHidden())
        self.assertTrue(w.library_button.isVisible())
        self.assertIn("Ctrl+L", w.library_button.toolTip())

    def test_switch_theme_and_filter_history_without_changing_history(self):
        w = self.w
        w.theme_button.click()
        self.assertTrue(w.dark and w.dark_box.isChecked())
        self.assertIn("浅色", w.theme_button.accessibleName())
        w.history = [dict(path=f"D:/Movies/{name}.mkv", target="newdv", time=date, n=48)
                     for name, date in (("River", "2026-10"), ("Cloud", "2026-11"))]
        original = list(w.history)
        w.refresh_history()
        w.show_page(1)
        w.history_search.setText("river   2026-10")
        self.assertEqual([False, True], [frame.isHidden() for frame, _ in w.history_rows])
        w.history_search.setText("2026-12")
        self.assertFalse(w.history_empty.isHidden())
        w.history_search.clear()
        self.assertTrue(w.history_empty.isHidden())
        self.assertEqual(w.history, original)


if __name__ == "__main__":
    unittest.main()
