"""Exercise the header without activating a desktop or media queue."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

import main


class WindowChromeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        settings = QSettings(str(Path(folder) / "ui.ini"), QSettings.IniFormat)
        settings.setValue("uiLanguage", "en")
        self.enterContext(patch.object(main, "nvidia_gpu_name", return_value="NVIDIA GeForce RTX 5080"))
        self.enterContext(patch.object(main.QueueGlance, "monitor"))
        with patch.object(main, "QSettings", return_value=settings):
            self.win = w = main.Studio()
        self.addCleanup(w.close)
        w.setAttribute(Qt.WA_DontShowOnScreen)
        for bar in w.caption_bars:
            self.assertEqual(bar.isHidden(), self.app.platformName() != "windows")
            bar.show()  # Also exercise the custom widgets under the offscreen CI backend.
        w.resize(720, 480)
        w.show()
        self.app.processEvents()

    def test_all_pages_have_localized_controls_outside_the_drag_region(self):
        w = self.win
        self.assertEqual(len(w.caption_bars), w.stack.count())
        for code, names in (("en", ("Minimize", "Maximize", "Close")),
                            ("ja", ("最小化", "最大化", "閉じる")),
                            ("zh-CN", ("最小化", "最大化", "关闭"))):
            w.languages.setCurrentIndex(w.languages.findData(code))
            for index, bar in enumerate(w.caption_bars):
                w.stack.setCurrentIndex(index)
                self.app.processEvents()
                self.assertTrue(bar.isVisible())
                self.assertFalse(bar.grab().isNull())
                buttons = (bar.minimize_button, bar.maximize_button, bar.close_button)
                for button, name in zip(buttons, names):
                    self.assertEqual(button.toolTip(), name)
                    self.assertEqual(button.accessibleName(), name)
                    self.assertTrue(button.focusPolicy() & Qt.TabFocus)
                    pt = button.mapTo(w, button.rect().center())
                    self.assertIs(w.childAt(pt), button)
                    self.assertEqual(w.frame_control.hit_test(pt), 1)
                self.assertEqual(w.frame_control.hit_test(bar.mapTo(w, QPoint(-4, 20))), 2)
        self.assertEqual(w.frame_control.hit_test(QPoint(0, 0)), 13)
        self.assertEqual(w.frame_control.hit_test(w.rect().bottomRight()), 17)

    def test_keyboard_zoom_minimize_and_busy_close(self):
        w = self.win
        bar = w.caption_bars[0]
        QTest.keyClick(bar.maximize_button, Qt.Key_Return)
        self.assertTrue(w.isMaximized())
        for other in w.caption_bars:
            self.assertEqual(other.maximize_button.accessibleName(), "Restore")
        self.assertFalse(bar.grab().isNull())
        QTest.keyClick(bar.maximize_button, Qt.Key_Space)
        self.assertFalse(w.isMaximized())
        self.assertEqual(bar.maximize_button.toolTip(), "Maximize")
        bar.minimize_button.click()
        self.assertTrue(w.isMinimized())
        w.showNormal()
        w.busy = True
        try:
            with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as confirm:
                bar.close_button.click()
                confirm.assert_called_once()
            self.assertTrue(w.isVisible())
            self.assertFalse(w.cancel_event.is_set())
        finally:
            w.busy = False
        bar.close_button.click()
        self.assertFalse(w.isVisible())
