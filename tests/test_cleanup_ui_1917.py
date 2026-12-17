"""Exercise both cache entry points with real Qt controls and an isolated backend."""
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt, QThreadPool, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

import cache_cleanup_ui as ui
import library_window
from localization import Translator
import main


class CacheControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.temp), APPDATA=str(self.temp)))
        self.state = self.temp / "test.sqlite3"
        self.items = [
            dict(id="a", kind="picture", path="C:/Cache/01/picture.hevc", bytes=2 << 30, files=2, job_id=1),
            dict(id="b", kind="temporary", path="E:/A&B/partial.tmp", bytes=512 << 20, files=1, job_id=None),
        ]
        self.scan = Mock(return_value=self.items)
        self.clean = Mock(return_value=dict(removed=1, files=2, bytes=2 << 30, skipped=1))
        self.enterContext(patch.dict(sys.modules, cache_cleanup=SimpleNamespace(scan=self.scan, clean=self.clean)))
        self.parent = QWidget()
        self.parent.words = Translator("zh-CN")
        self.parent.dark = True
        self.addCleanup(self.dispose)

    def wait(self):
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()

    def dispose(self):
        self.wait()
        self.parent.close()
        self.parent.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def dialog(self):
        dialog = ui.CleanupDialog(self.parent, self.state)
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.show()
        self.wait()
        return dialog

    def test_preview_requires_selection_and_explicit_confirmation(self):
        dialog = self.dialog()
        self.scan.assert_called_once_with(self.state)
        self.assertIn("2.5 GiB", dialog.headline.text())
        self.assertIn("C:  2.0 GiB", dialog.drives.text())
        self.assertIn("E:  512.0 MiB", dialog.drives.text())
        self.assertEqual(dialog.table.item(1, 1).text(), self.items[1]["path"])
        self.assertIn("A&amp;B", dialog.table.item(1, 1).toolTip())
        self.assertFalse(dialog.remove_button.isEnabled())
        dialog.remove()
        dialog.toggle_button.click()
        self.assertEqual(dialog.selected(), self.items)
        dialog.toggle_button.click()
        self.assertEqual(dialog.selected(), [])
        dialog.table.item(1, 0).setCheckState(Qt.Checked)
        self.assertIn("512.0 MiB", dialog.selection.text())
        self.assertTrue(dialog.remove_button.isEnabled())
        prompts = []

        def cancel():
            prompt = self.app.activeModalWidget()
            prompts.append((prompt.defaultButton().text(), prompt.escapeButton().text(), prompt.informativeText()))
            prompt.defaultButton().click()

        QTimer.singleShot(0, cancel)
        dialog.remove_button.click()
        self.assertEqual(prompts[0][:2], ("取消", "取消"))
        self.assertNotIn("C:", prompts[0][2])
        self.assertIn("E:", prompts[0][2])
        self.assertEqual(dialog.selected(), [self.items[1]])
        self.clean.assert_not_called()
        self.assertFalse(dialog.changed)

    def test_apply_only_checked_items_and_report_partial_result_then_rescan(self):
        self.items.append(dict(id="c", kind="preview", path="D:/Unused", bytes=50, files=1, job_id=None))
        dialog = self.dialog()
        for row in (0, 1):
            dialog.table.item(row, 0).setCheckState(Qt.Checked)

        def accept():
            prompt = self.app.activeModalWidget()
            next(b for b in prompt.buttons() if prompt.buttonRole(b) == QMessageBox.DestructiveRole).click()

        QTimer.singleShot(0, accept)
        dialog.remove_button.click()
        self.assertTrue(dialog.busy)
        dialog.reject()
        self.assertTrue(dialog.isVisible())
        dialog.remove()
        dialog.refresh()
        self.wait()
        self.clean.assert_called_once_with(self.items[:2], self.state)
        self.assertTrue(dialog.changed)
        self.assertIn("2.0 GiB", dialog.headline.text())
        self.assertIn("跳过 1 项", dialog.message.text())
        self.assertFalse(dialog.remove_button.isEnabled())
        self.assertTrue(dialog.close_button.isEnabled())
        self.scan.return_value = []
        dialog.refresh_button.click()
        self.wait()
        self.assertEqual(dialog.table.rowCount(), 0)
        self.assertIn("没有可清理", dialog.headline.text())
        self.assertTrue(dialog.changed)

    def test_group_lists_all_files_and_accounts_for_multiple_drives(self):
        self.items[0].update(paths=["C:/Cache/01/picture.hevc", "D:/Cache/01/receipt.json"],
                             volumes={"C:": 2 << 30, "D:": 512}, bytes=(2 << 30) + 512)
        dialog = self.dialog()
        self.assertIn("D:  512 B", dialog.drives.text())
        self.assertIn("receipt.json", dialog.table.item(0, 1).toolTip())
        dialog.table.item(0, 0).setCheckState(Qt.Checked)
        details = []

        def cancel():
            prompt = self.app.activeModalWidget()
            details.append(prompt.detailedText())
            prompt.reject()

        QTimer.singleShot(0, cancel)
        dialog.remove_button.click()
        self.assertEqual(details[0].splitlines(), self.items[0]["paths"])
        self.clean.assert_not_called()

    def test_scan_and_clean_errors_clear_stale_choices_and_allow_retry(self):
        self.scan.side_effect = OSError()
        dialog = self.dialog()
        self.assertIn("扫描未完成", dialog.headline.text())
        self.scan.side_effect = None
        dialog.refresh_button.click()
        self.wait()
        dialog.toggle_all()
        self.clean.side_effect = PermissionError()
        with patch.object(dialog, "confirm", return_value=True):
            dialog.remove_button.click()
        self.wait()
        self.assertIn("清理未完成", dialog.headline.text())
        self.assertTrue(dialog.refresh_button.isEnabled())
        self.assertFalse(dialog.remove_button.isEnabled())
        self.assertEqual(dialog.selected(), [])

    def test_can_close_while_scanning_and_never_schedule_two_reads(self):
        release = threading.Event()
        self.scan.side_effect = lambda state: release.wait(5) and []
        dialog = ui.CleanupDialog(self.parent, self.state)
        try:
            self.assertTrue(dialog.busy)
            dialog.refresh()
            dialog.reject()
            dialog.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        finally:
            release.set()
        self.wait()
        self.scan.assert_called_once()
        self.clean.assert_not_called()

    def test_localized_preview_in_both_themes(self):
        for code, title in (("en", "Clean cache"), ("ja", "キャッシュ整理")):
            self.parent.words = Translator(code)
            self.parent.dark = code == "ja"
            dialog = self.dialog()
            self.assertEqual(dialog.windowTitle(), title)
            self.assertNotEqual(dialog.table.item(0, 0).text(), "画面缓存")
            self.assertNotEqual(dialog.refresh_button.text(), "重新扫描")
            dialog.reject()

    def test_both_buttons_use_correct_scope_and_leave_queue_alone(self):
        self._assert_button_scopes()

    def test_queue_cleanup_canonicalizes_short_temp_alias(self):
        folder = self.temp.resolve(strict=True) / "Queue database with spaces"
        folder.mkdir()
        alias = folder
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            short = ctypes.WinDLL("kernel32").GetShortPathNameW
            short.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
            short.restype = wintypes.DWORD
            buf = ctypes.create_unicode_buffer(32768)
            if 0 < short(str(folder), buf, len(buf)) < len(buf):
                alias = Path(buf.value)
        if alias == folder:
            # Volumes without 8.3 names still need a distinct spelling of the same path.
            (folder / "existing").mkdir()
            alias = folder / "existing" / ".."
        self.assertNotEqual(alias, folder)
        self.assertTrue(alias.samefile(folder))
        self.state = alias / "test.sqlite3"
        self._assert_button_scopes()
        self.assertTrue(self.state.samefile(folder / "test.sqlite3"))

    def _assert_button_scopes(self):
        settings = QSettings(str(self.temp / "prefs.ini"), QSettings.IniFormat)
        settings.setValue("uiLanguage", "zh-CN")
        show = self.enterContext(patch.object(ui, "show_cleanup", return_value=False))
        start = self.enterContext(patch.object(library_window, "start_background"))
        self.enterContext(patch.object(main, "nvidia_gpu_name", return_value=""))
        self.enterContext(patch("encode_policy.nvidia_gpu_name", return_value=""))
        self.enterContext(patch.object(library_window, "default_state_path", return_value=self.state))
        self.enterContext(patch.object(library_window, "login_enabled", return_value=False))
        with patch.object(main, "QSettings", return_value=settings):
            studio = main.Studio()
        self.addCleanup(studio.close)
        studio.cache_button.click()
        show.assert_called_once_with(studio)
        queue = library_window.LibraryWindow(self.parent, self.parent.words, settings)
        queue.cache_button.click()
        # Windows can expose TEMP as an 8.3 alias. The queue canonicalizes it.
        show.assert_called_with(queue, self.state.resolve(strict=True))
        self.assertTrue(self.state.samefile(queue.queue.path))
        self.assertIsNot(queue.cleanup_button, queue.cache_button)
        start.assert_not_called()
