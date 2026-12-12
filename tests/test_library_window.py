"""Exercise the desktop queue without launching a media export."""
import os
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, QThreadPool, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

import library_window
from localization import Translator


class LibraryDesktopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "queue.sqlite3"
        state_path = patch.object(library_window, "default_state_path", return_value=self.db)
        state_path.start()
        self.addCleanup(state_path.stop)
        self.settings = QSettings(str(self.root / "settings.ini"), QSettings.IniFormat)
        self.run_values = {"OtherApplication": "another-program"}
        self.registry_writes = []

        def query(key, name):
            if name not in self.run_values:
                raise FileNotFoundError(name)
            return self.run_values[name], 1

        def write(key, name, _, kind, value):
            self.registry_writes.append((name, value))
            self.run_values[name] = value

        registry = SimpleNamespace(
            HKEY_CURRENT_USER=1, KEY_READ=2, KEY_SET_VALUE=3, REG_SZ=1,
            OpenKey=lambda *args: nullcontext(None), CreateKeyEx=lambda *args: nullcontext(None),
            QueryValueEx=query, SetValueEx=write, DeleteValue=lambda k, name: self.run_values.pop(name),
        )
        mock_registry = patch.dict(sys.modules, {"winreg": registry})
        mock_registry.start()
        self.addCleanup(mock_registry.stop)
        self.window = library_window.LibraryWindow(None, Translator("en"), self.settings)
        self.addCleanup(self.dispose, self.window)

    def dispose(self, window):
        window.close()
        QThreadPool.globalInstance().waitForDone(5000)
        self.app.processEvents()
        window.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    def test_scan_open_again_and_start(self):
        src = self.root / "Movies"
        src.mkdir()
        (src / "Sample (2020).mkv").write_bytes(b"catalogue only")
        self.window.source.setText(str(src))
        self.window.output.setText(str(self.root / "Output"))
        self.window.kind.setCurrentIndex(self.window.kind.findData("movies"))
        def scan():
            self.window.scan_button.click()
            until = time.monotonic() + 10
            while self.window.scanning and time.monotonic() < until:
                self.app.processEvents()
                time.sleep(.02)
            self.assertFalse(self.window.scanning)

        scan()
        self.assertEqual(1, self.window.table.rowCount(), self.window.notice.text())
        self.assertFalse(self.window.queue.snapshot()["jobs"][0].get("tmdb_online"))
        self.assertFalse(self.window.queue.snapshot()["jobs"][0].get("allow_source_cleanup"))
        self.assertFalse(self.window.queue.snapshot()["jobs"][0].get("live_action_sdr"))
        self.window.online.setChecked(True)
        self.window.live_action.setChecked(True)
        scan()
        item = self.window.queue.snapshot()["jobs"][0]
        self.assertTrue(item["tmdb_online"])
        self.assertEqual("en-US", item["metadata_language"])
        self.assertTrue(item["live_action_sdr"])
        self.assertFalse(self.window.live_action.isChecked())
        self.assertIn("Sample", self.window.table.item(0, 0).text())
        self.assertTrue(self.window.resume_button.isEnabled())
        with patch.object(library_window, "start_background") as start:
            self.window.resume_button.click()
            start.assert_called_once_with(self.db)
        reopened = library_window.LibraryWindow(None, Translator("zh-CN"), self.settings)
        try:
            reopened.refresh()
            self.assertEqual(str(src), reopened.source.text())
            self.assertEqual(1, reopened.table.rowCount())
            self.assertIn("待处理 1", reopened.summary.text())
        finally:
            self.dispose(reopened)

    def test_live_progress_space_pause_and_retry(self):
        w = self.window
        live = dict(id="one", source="Show - S01E01.mkv", destination="out/one.mkv",
                    state="running", kind="episode", series_length=7,
                    progress=dict(stage="Encode", percent=30, completed_units=150, total_units=500,
                                  unit="frames", units_per_second=24, stage_remaining_seconds=15))
        failed = dict(id="two", source="Other.mkv", destination="out/two.mkv", state="review",
                      reason="destination_exists")
        second = dict(live, id="three", source="Show - S01E02.mkv",
                      progress=dict(stage="Mux", percent=75, completed_units=30, total_units=40, unit="frames"))
        snap = dict(jobs=[live, failed, second], paused=False, running=True, reason="",
                    space=dict(path="D:/", required_bytes=3 * 1024**3, free_bytes=2 * 1024**3))
        with patch.object(w.queue, "snapshot", return_value=snap), patch.object(w.queue, "pause") as pause:
            w.refresh()
            self.assertIn("2.0 GiB", w.space.text())
            self.assertEqual(30, w.bar.value())
            self.assertIn("150", w.stage.text())
            self.assertIn("24", w.stage.text())
            self.assertIn("00:00:15", w.stage.text())
            self.assertIn("30%", w.table.item(0, 3).text())
            self.assertIn("75%", w.table.item(2, 3).text())
            w.table.selectRow(2)
            self.assertEqual(75, w.bar.value())
            self.assertIn("Mux", w.stage.text())
            w.pause_button.click()
            pause.assert_called_once_with()
            w.table.selectRow(1)
            self.assertTrue(w.retry_button.isEnabled())
            self.assertIn("already exists", w.details.text())
            snap["paused"] = True
            w.refresh()
            with patch.object(w.queue, "retry_failed") as retry, patch.object(library_window, "start_background") as start:
                w.retry_button.click()
                retry.assert_called_once_with(["two"])
                start.assert_not_called()
            w.set_language(Translator("ja"))
            self.assertEqual("ライブラリキュー", w.windowTitle())
            self.assertIn("空き容量", w.space.text())

    def test_filter_preserves_job_identity_and_never_operates_on_hidden_rows(self):
        w = self.window
        self.assertTrue(w.setup_button.isChecked())
        jobs = [
            dict(id=10, source="Movie.mkv", destination="out/Movie.mkv", state="completed", allow_source_cleanup=True),
            dict(id=11, source="S01E01.mkv", series="Blue Planet", state="failed", error="Source offline"),
            dict(id=12, source="S01E02.mkv", series="Blue Planet", state="review", reason="destination_exists"),
            dict(id=13, source="Other.mkv", state="kept"),
            dict(id=14, source="New.mkv", state="pending"),
        ]
        w.state = dict(jobs=jobs, paused=True, running=False)
        w.render()
        self.assertFalse(w.setup_button.isChecked())
        self.assertEqual((w.overall.value(), w.overall.maximum()), (2, 5))
        w.table.selectRow(0)
        self.assertTrue(w.cleanup_button.isEnabled())
        w.attention_button.click()
        self.assertEqual([11, 12], w.row_ids)
        self.assertIsNone(w.selected_job())
        self.assertFalse(w.cleanup_button.isEnabled())
        with patch.object(w.queue, "cleanup_preview") as check:
            w.cleanup()
            check.assert_not_called()
        w.table.selectRow(1)
        self.assertIn("already exists", w.details.text())
        jobs.reverse()
        w.render()
        self.assertEqual(12, w.selected_job()["id"])
        self.assertEqual(0, w.table.currentRow())
        with patch.object(w.queue, "snapshot", return_value=w.state), patch.object(w.queue, "retry_failed") as retry:
            w.retry_button.click()
            retry.assert_called_once_with([12])
        w.search.setText("blue  s01E01")
        self.assertEqual([11], w.row_ids)
        self.assertIsNone(w.selected_job())
        self.assertFalse(w.retry_button.isEnabled())
        w.search.setText("not found")
        self.assertEqual(w.table.rowCount(), 0)
        self.assertEqual(w.overall.value(), 2)
        w.reset_button.click()
        self.assertEqual(len(w.row_ids), len(jobs))
        w.table.selectRow(w.row_ids.index(11))
        w.setup_button.click()
        self.assertFalse(w.retry_button.isEnabled())
        self.assertIsNone(w.selected_job())
        w.setup_button.click()
        self.assertIsNone(w.selected_job())

    def test_incremental_progress_rates_and_translation(self):
        w = self.window
        job = dict(id=1, source="movie.mkv", state="running",
                   progress=dict(stage="Encode", percent=33, stage_remaining_seconds=90))
        w.state = dict(jobs=[job], running=True)
        w.render()
        self.assertIn("00:01:30", w.stage.text())
        w.state["jobs"] = [dict(job, progress=dict(job["progress"], stage_remaining_seconds=87))]
        with patch.object(w.table, "item", wraps=w.table.item) as lookup:
            w.render()
            lookup.assert_not_called()
        self.assertIn("00:01:27", w.stage.text())
        w.set_language(Translator("zh-CN"))
        self.assertEqual("正在处理", w.table.item(0, 1).text())
        w.set_language(Translator("ja"))
        self.assertEqual("処理中", w.table.item(0, 1).text())
        w.state["jobs"][0].update(state="failed", error="找不到片源")
        w.render()
        self.assertEqual("失敗", w.table.item(0, 1).text())
        self.assertTrue(w.now.isHidden())

    def test_background_reads_coalesce_and_cannot_overwrite_newer_actions(self):
        w = self.window
        main_thread = threading.current_thread()
        wait = threading.Event()
        jobs = [dict(id=5, source="movie.mkv", state="pending")]

        def sample(*, timeout):
            self.assertEqual(.2, timeout)
            if threading.current_thread() is not main_thread:
                wait.wait(3)
                return dict(jobs=jobs, paused=False)
            return dict(jobs=jobs, paused=True)

        with patch.object(w.queue, "snapshot", side_effect=sample) as snapshot:
            try:
                w.poll()
                w.poll()
                self.assertTrue(w.poll_pending)
                w.refresh()
            finally:
                wait.set()
                QThreadPool.globalInstance().waitForDone(5000)
                self.app.processEvents()
            self.assertEqual(2, snapshot.call_count)
            self.assertFalse(w.poll_pending)
            self.assertTrue(w.state["paused"])
            w.poll()
            QThreadPool.globalInstance().waitForDone(5000)
            self.app.processEvents()
            self.assertFalse(w.state["paused"])

    def test_long_active_filename_and_fractional_progress(self):
        w = self.window
        name = "X" * 230 + ".S05E11.mkv"
        w.state = dict(jobs=[dict(id=7, source=name, state="running", progress=dict(percent=99.9))], running=True)
        w.render()
        w.table.selectRow(0)
        self.assertIn(name, w.details.text())
        self.assertIn(name, w.stage.toolTip())
        self.assertNotIn(name, w.stage.text())
        self.assertIn("S05E11", w.stage.text())
        self.assertEqual("99%", w.stage_percent.text())
        self.assertIn("99%", w.table.item(0, 3).text())
        self.assertEqual(0, w.overall.value())

    def test_locked_read_preserves_selection_and_recovers_without_stale_warning(self):
        w = self.window
        with closing(sqlite3.connect(self.db)) as writer:
            writer.execute("INSERT INTO jobs (source,destination,state,item,updated) VALUES(?,?,?,?,?)",
                           ("demo.mkv", "out.mkv", "failed", "{}", 0))
            writer.commit()
            w.refresh()
            w.table.selectRow(0)
            self.assertTrue(w.retry_button.isEnabled())
            w.set_notice("扫描完成，找到 {count} 个项目。", {"count": 1})
            writer.execute("BEGIN EXCLUSIVE")
            try:
                started = time.monotonic()
                w.refresh()
                self.assertLess(time.monotonic() - started, 2)
                self.assertIn("retrying", w.status.text())
                self.assertFalse(w.retry_button.isEnabled())
                self.assertIn("demo.mkv", w.details.text())
            finally:
                writer.rollback()
        w.poll()
        QThreadPool.globalInstance().waitForDone(5000)
        self.app.processEvents()
        self.assertNotIn("retrying", w.status.text())
        self.assertEqual("", w.status.toolTip())
        self.assertTrue(w.retry_button.isEnabled())
        self.assertIn("Scan complete", w.notice.text())

    def test_cleanup_requires_an_opted_in_completed_item_and_explicit_confirmation(self):
        w = self.window
        source = str(self.root / "source.mkv")
        destination = str(self.root / "verified.mkv")
        Path(source).write_bytes(b"original stays present during this UI test")
        item = dict(id=5, source=source, destination=destination, state="completed")
        w.state = dict(running=False, paused=False, jobs=[item])
        w.render()
        w.table.selectRow(0)
        self.assertEqual("keep", w.cleanup_mode.currentData())
        self.assertFalse(w.cleanup_button.isEnabled())
        item["allow_source_cleanup"] = True
        w.render()
        self.assertTrue(w.cleanup_button.isEnabled())
        proof = dict(eligible=True, source=source, destination=destination, id=5)
        buttons = []

        def dismiss():
            box = next(box for box in QApplication.topLevelWidgets() if isinstance(box, QMessageBox) and box.isVisible())
            buttons.append(box.defaultButton() == box.button(QMessageBox.Cancel))
            buttons.append(source in box.informativeText() and destination in box.informativeText())
            box.defaultButton().click()

        with patch.object(w.queue, "cleanup_preview", return_value=proof, create=True), patch.object(
                library_window.LibraryQueue, "cleanup_source", create=True,
                return_value=dict(removed=True, source=source, destination=destination)) as remove:
            QTimer.singleShot(0, dismiss)
            w.cleanup_button.click()
            self.assertEqual(buttons, [True, True])
            remove.assert_not_called()
            with patch.object(w, "confirm_cleanup", return_value=True):
                w.cleanup_button.click()
                QThreadPool.globalInstance().waitForDone(5000)
                self.app.processEvents()
            remove.assert_called_once_with(5, source, destination, confirm_permanent=True)
            self.assertTrue(Path(source).exists())

    @patch.object(library_window.sys, "frozen", True, create=True)
    def test_login_switch_only_on_request_keeps_manual_pause(self):
        w = self.window
        self.assertFalse(w.login.isChecked())
        self.assertEqual([], self.registry_writes)
        w.queue.pause()
        w.login.setEnabled(True)
        w.login.click()
        command = self.run_values[library_window.RUN_NAME]
        self.assertIn("--library-worker", command)
        self.assertIn(str(self.db.resolve()), command)
        self.assertEqual(len(self.registry_writes), 1)
        self.assertTrue(w.queue.snapshot()["manual_pause"])
        w.login.click()
        self.assertNotIn(library_window.RUN_NAME, self.run_values)
        self.assertEqual(self.run_values["OtherApplication"], "another-program")

    def test_auto_removal_is_batch_scoped_and_requires_confirmation(self):
        w = self.window
        src, dst = self.root / "Movies", self.root / "Output"
        src.mkdir()
        original = src / "New.mkv"
        original.write_bytes(b"queue control fixture")
        w.source.setText(str(src))
        w.output.setText(str(dst))
        w.kind.setCurrentIndex(w.kind.findData("movies"))
        w.cleanup_mode.setCurrentIndex(w.cleanup_mode.findData("auto"))
        with patch.object(w, "confirm_batch", return_value=False) as confirm:
            w.scan_button.click()
            confirm.assert_called_once_with(src, dst)
        self.assertEqual([], w.queue.snapshot()["jobs"])
        self.assertEqual("keep", w.cleanup_mode.currentData())
        w.cleanup_mode.setCurrentIndex(w.cleanup_mode.findData("auto"))
        with patch.object(w, "confirm_batch", return_value=True) as confirm:
            w.scan_button.click()
            confirm.assert_called_once_with(src, dst)
        QThreadPool.globalInstance().waitForDone(5000)
        self.app.processEvents()
        item = w.queue.snapshot()["jobs"][0]
        self.assertTrue(item["allow_source_cleanup"])
        self.assertTrue(item["auto_cleanup_source"])
        self.assertEqual("keep", w.cleanup_mode.currentData())
        self.assertTrue(original.is_file())

    def test_folder_naming_is_explicit(self):
        w = self.window
        self.assertFalse(w.organize_folders.isChecked())
        w.source.setText(str(self.root))
        w.output.setText(str(self.root / "Output"))
        with patch.object(library_window, "scan_library", return_value=[]) as catalogue:
            w.organize_folders.setChecked(True)
            w.scan_button.click()
            QThreadPool.globalInstance().waitForDone(5000)
            self.app.processEvents()
            self.assertIs(catalogue.call_args.kwargs["organize_folders"], True)


if __name__ == "__main__":
    unittest.main()
