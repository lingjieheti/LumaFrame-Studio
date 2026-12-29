"""Exercise the responsive controls without accessing live preferences or media."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, QRect, QSettings, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import glass
import library_window
import main


class StudioLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        prefs = QSettings(str(self.temp / "prefs.ini"), QSettings.IniFormat)
        prefs.setValue("uiLanguage", "en")
        self.enterContext(patch.object(main, "nvidia_gpu_name", return_value=""))
        self.enterContext(patch.object(main.QueueGlance, "monitor"))
        self.enterContext(patch.object(glass, "system_effects", return_value=(True, False)))
        with patch.object(main, "QSettings", return_value=prefs):
            self.w = main.Studio()
        self.addCleanup(self.w.close)
        self.w.setAttribute(Qt.WA_DontShowOnScreen)
        self.w.resize(1152, 720)
        self.w.show()
        self.app.processEvents()

    def test_storage_actions_keep_the_active_page_and_keyboard_order(self):
        w = self.w
        QTest.keyClick(w.nav[1], Qt.Key_Return)
        self.assertEqual(1, w.stack.currentIndex())
        self.assertTrue(w.nav[1].isChecked())
        with patch("disk_reserve_ui.edit_reserve", return_value=False) as reserve, \
                patch("cache_cleanup_ui.show_cleanup", return_value=False) as cache:
            QTest.keyClick(w.reserve_button, Qt.Key_Return)
            QTest.keyClick(w.cache_button, Qt.Key_Space)
            reserve.assert_called_once_with(w, "")
            cache.assert_called_once_with(w)
        self.assertIs(w.rail._active, w.nav[1])
        self.assertEqual(1, w.stack.currentIndex())
        w.resize(720, 480)
        self.app.processEvents()
        buttons = [b for b, _ in w.rail_labels]
        self.assertEqual(buttons, sorted(buttons, key=lambda b: b.y()))
        for i, button in enumerate(buttons):
            self.assertTrue(button.isVisibleTo(w))
            self.assertTrue(button.accessibleName())
            self.assertTrue(button.focusPolicy() & Qt.TabFocus)
            self.assertTrue(w.rail.rect().contains(button.geometry()))
            if i:
                self.assertLess(buttons[i - 1].geometry().bottom(), button.geometry().top())
                buttons[i - 1].setFocus()
                QTest.keyClick(buttons[i - 1], Qt.Key_Tab)
                self.assertIs(w.focusWidget(), button)
        QTest.keyClick(w.nav[0], Qt.Key_Space)
        self.assertTrue(w.nav[0].isChecked())
        self.assertFalse(w.nav[1].isChecked())

    def test_preview_reflows_on_poster_arrival_and_restores_after_resize(self):
        w = self.w
        pixmap = QPixmap(640, 360)
        pixmap.fill(Qt.white)
        w.stage.set_poster(pixmap)
        for width, height, framed in ((1152, 720, True), (720, 480, False), (1152, 720, True)):
            w.resize(width, height)
            self.app.processEvents()
            self.assertEqual(framed, w.stage.framed())
            self.assertFalse(w.stage.grab().isNull())
            if framed:
                self.assertLess(w.film_detail.geometry().right(), w.stage.width() * .49)
        w.stage.set_poster(QPixmap())
        self.assertFalse(w.stage.framed())

    def test_queue_import_action_stays_visible_and_focus_returns_to_missing_folder(self):
        with patch.object(library_window, "default_state_path", return_value=self.temp / "queue.sqlite3"), \
                patch.object(library_window, "login_enabled", return_value=False):
            q = library_window.LibraryWindow(self.w, self.w.words, self.w.settings)
        self.addCleanup(q.close)
        q.setAttribute(Qt.WA_DontShowOnScreen)
        q.resize(720, 480)
        q.show()
        q.timer.stop()
        for code in ("zh-CN", "en", "ja"):
            q.set_language(main.Translator(code))
            self.app.processEvents()
            self.assertTrue(q.scan_button.isVisibleTo(q))
            self.assertTrue(q.rect().contains(QRect(q.scan_button.mapTo(q, QPoint()), q.scan_button.size())))
            self.assertGreater(q.scan_button.y(), q.setup.geometry().bottom())
            scroll = q.setup.verticalScrollBar()
            scroll.setValue(scroll.maximum())
            q.scan_button.click()
            self.app.processEvents()
            self.assertIs(q.focusWidget(), q.source)
            self.assertLess(scroll.value(), scroll.maximum())
            self.assertFalse(q.scanning)
