"""Drive settings through real Qt controls, using isolated preferences and simulated volumes."""
import os
from pathlib import Path, PureWindowsPath
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, QThreadPool
from PySide6.QtWidgets import QApplication, QDialog, QWidget
import disk_reserve
import disk_reserve_ui as ui
import library_window
from localization import Translator
import main


class ReserveControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.temp), APPDATA=str(self.temp)))
        self.enterContext(patch.object(ui, "_drives", return_value=["C:/", "H:/"]))

        def volume(path):
            return PureWindowsPath(path).anchor

        self.enterContext(patch.object(disk_reserve, "volume", volume))
        self.enterContext(patch.object(disk_reserve, "_identity", lambda p: (volume(p).lower(), volume(p))))
        self.enterContext(patch.object(ui.shutil, "disk_usage", return_value=SimpleNamespace(free=900 << 30)))
        self.parent = QWidget()
        self.parent.words = Translator("zh-CN")
        self.parent.dark = False
        self.addCleanup(self.dispose)

    def dispose(self):
        self.parent.close()
        QThreadPool.globalInstance().waitForDone(5000)
        self.app.processEvents()
        self.parent.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_save_reload_and_clear_only_selected_drive(self):
        disk_reserve.set_gib("C:/", 25)
        dialog = ui.ReserveDialog(self.parent, "C:/Exports")
        self.assertEqual(dialog.amount.value(), 25)
        dialog.drive.setCurrentIndex(dialog.drive.findData("H:\\"))
        self.assertEqual(dialog.amount.value(), 0)
        self.assertEqual(dialog.amount.maximum(), disk_reserve.MAX_GIB)
        self.assertEqual(dialog.amount.minimum(), 0)
        dialog.amount.setValue(500)
        dialog.save.click()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(disk_reserve.get_gib("H:/Films"), 500)

        again = ui.ReserveDialog(self.parent, "H:/Films")
        self.assertEqual(again.amount.value(), 500)
        again.amount.setValue(0)
        again.save.click()
        self.assertEqual(disk_reserve.get_gib("H:/Films"), 0)
        self.assertEqual(disk_reserve.get_gib("C:/Exports"), 25)

    def test_configured_drive_and_live_capacity(self):
        disk_reserve.set_gib("H:/", 500)
        dialog = ui.ReserveDialog(self.parent)
        self.assertEqual(dialog.drive.currentData(), "H:\\")
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        self.assertIn("900.0 GiB", dialog.capacity.text())
        self.assertIn("400.0 GiB", dialog.remaining.text())
        dialog.got_space("C:\\", 6 << 30)
        self.assertIn("400.0 GiB", dialog.remaining.text())
        dialog.amount.setValue(901)
        self.assertIn("不足", dialog.remaining.text())
        dialog.got_space("H:\\", None)
        self.assertFalse(dialog.remaining.text())
        dialog.reject()
        self.assertEqual(disk_reserve.get_gib("H:/"), 500)

    def test_read_and_write_failures_stay_visible(self):
        with patch.object(disk_reserve, "get_gib", side_effect=ValueError):
            dialog = ui.ReserveDialog(self.parent, "H:/Films")
        self.assertFalse(dialog.save.isEnabled())
        self.assertFalse(dialog.error.isHidden())
        dialog.drive.setCurrentIndex(dialog.drive.findData("C:\\"))
        self.assertTrue(dialog.save.isEnabled())
        self.assertTrue(dialog.error.isHidden())
        dialog.amount.setValue(500)
        with patch.object(disk_reserve, "set_gib", side_effect=OSError):
            dialog.save.click()
        self.assertFalse(dialog.error.isHidden())
        self.assertNotEqual(dialog.result(), QDialog.Accepted)
        self.assertFalse(disk_reserve.policy_path().exists())

    def test_localized_dialog(self):
        for code, title, save in (("en", "Disk reserve", "Save"), ("ja", "空き容量の確保", "保存")):
            self.parent.words = Translator(code)
            dialog = ui.ReserveDialog(self.parent)
            self.assertEqual(dialog.windowTitle(), title)
            self.assertEqual(dialog.save.text(), save)

    def test_both_entries_pass_the_relevant_folder_without_starting_jobs(self):
        settings = QSettings(str(self.temp / "prefs.ini"), QSettings.IniFormat)
        settings.setValue("uiLanguage", "zh-CN")
        edit = self.enterContext(patch.object(ui, "edit_reserve", return_value=False))
        start = self.enterContext(patch.object(library_window, "start_background"))
        self.enterContext(patch.object(main, "nvidia_gpu_name", return_value=""))
        self.enterContext(patch("encode_policy.nvidia_gpu_name", return_value=""))
        self.enterContext(patch.object(library_window, "default_state_path", return_value=self.temp / "queue.db"))
        self.enterContext(patch.object(library_window, "login_enabled", return_value=False))
        with patch.object(main, "QSettings", return_value=settings):
            window = main.Studio()
        self.addCleanup(window.close)
        window.path.setText("C:/Exports/test.mkv")
        window.reserve_button.click()
        edit.assert_called_once_with(window, "C:/Exports/test.mkv")
        queue = library_window.LibraryWindow(self.parent, self.parent.words, settings)
        queue.setup_button.setChecked(True)
        queue.output.setText("C:/Library")
        queue.reserve_button.click()
        edit.assert_called_with(queue, "C:/Library")
        queue.state = dict(space=dict(path="H:/Films", free_bytes=510 << 30,
                                      reserve_bytes=500 << 30, required_bytes=532 << 30))
        queue.show_space()
        self.assertIn("预留 500 GiB", queue.space.text())
        queue.reserve_button.click()
        edit.assert_called_with(queue, "H:/Films")
        start.assert_not_called()
