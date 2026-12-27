"""Verify real Qt paint, layout and reduced-effects behavior without a media library."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QAbstractAnimation, QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

import glass
import main
from export_progress import Work


class WorkspaceGlassTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        settings = QSettings(str(Path(folder) / "ui.ini"), QSettings.IniFormat)
        settings.setValue("uiLanguage", "en")
        self.enterContext(patch.object(main, "nvidia_gpu_name", return_value=""))
        self.enterContext(patch.object(glass, "system_effects", return_value=(True, True)))
        self.enterContext(patch.object(main.QueueGlance, "monitor"))
        with patch.object(main, "QSettings", return_value=settings):
            self.win = main.Studio()
        self.addCleanup(self.win.close)
        self.win.setAttribute(Qt.WA_DontShowOnScreen)
        self.win.resize(720, 480)
        self.win.show()
        self.app.processEvents()

    def test_preview_title_recovers_after_restoring_a_compact_window(self):
        w = self.win
        for width, height, size in ((1140, 800, 33), (720, 480, 25), (1140, 800, 33)):
            w.resize(width, height)
            self.app.processEvents()
            self.assertEqual(w.film.font().pixelSize(), size)

    def test_bevel_bends_the_edges_but_not_the_flat_center(self):
        field = QPixmap(160, 80)
        field.fill(Qt.black)
        painter = QPainter(field)
        for x in (9, 120):
            painter.fillRect(x, 0, 31, 80, Qt.white)
        painter.end()
        target = field.copy()
        rect = QRectF(field.rect())
        painter = QPainter(target)
        glass.refract(painter, rect, 20, field, rect, 14)
        painter.end()
        bent, before = target.toImage(), field.toImage()
        for x in (1, 158):
            self.assertEqual(before.pixelColor(x, 40), QColor(Qt.black))
            self.assertGreater(bent.pixelColor(x, 40).red(), 150)
        self.assertEqual(bent.copy(16, 16, 128, 48), before.copy(16, 16, 128, 48))

    def test_dock_reuses_refraction_until_backdrop_or_geometry_changes(self):
        w = self.win
        dock = w.export_dock

        def backing():
            dock.grab()
            return dock._glass_cache[1].cacheKey()

        first = backing()
        self.assertEqual(first, backing())
        w.slider.setValue(90)
        denser = backing()
        self.assertNotEqual(first, denser)
        poster = QPixmap(48, 32)
        poster.fill(Qt.yellow)
        w.stage.set_poster(poster)
        changed = backing()
        self.assertNotEqual(denser, changed)
        w.resize(840, 560)
        self.app.processEvents()
        self.assertNotEqual(changed, backing())
        w.solid_box.setChecked(True)
        dock.grab()
        self.assertIsNone(dock._glass_cache)

    def test_light_field_only_rebuilds_for_an_image_or_theme_change(self):
        w = self.win
        poster = QPixmap(80, 32)
        poster.fill(QColor("#184fd2"))
        w.stage.set_poster(poster)
        first = w.root.light_field()
        w.resize(920, 580)
        self.app.processEvents()
        self.assertEqual(first.cacheKey(), w.root.light_field().cacheKey())
        poster.fill(QColor("#b35d14"))
        w.stage.set_poster(poster)
        changed = w.root.light_field()
        self.assertNotEqual(first.toImage(), changed.toImage())
        w.dark_box.toggle()
        self.assertNotEqual(changed.toImage(), w.root.light_field().toImage())

    def test_opaque_dock_ignores_the_poster_and_density(self):
        w = self.win
        w.solid_box.setChecked(True)
        self.app.processEvents()
        before = w.export_dock.grab().toImage()
        poster = QPixmap(32, 32)
        poster.fill(Qt.red)
        w.stage.set_poster(poster)
        w.slider.setValue(100)
        self.app.processEvents()
        self.assertEqual(before, w.export_dock.grab().toImage())
        w.solid_box.setChecked(False)
        self.assertNotEqual(before, w.export_dock.grab().toImage())

    def test_reduced_motion_settles_selection_and_hover(self):
        w = self.win
        with patch.object(glass, "motion_allowed", return_value=True):
            w.nav[1].click()
            w.nav[2].click()
            w.pick._animate_hover(1.)
            self.assertEqual(w.rail._slide.state(), QAbstractAnimation.Running)
        w.allow_motion = False
        w.apply_style()
        w.nav[0].click()
        self.assertIs(w.rail._active, w.nav[0])
        self.assertEqual(w.rail._slide.state(), QAbstractAnimation.Stopped)
        self.assertEqual(w.pick._transition.state(), QAbstractAnimation.Stopped)
        self.assertTrue(w.nav[0].isChecked())
        self.assertEqual(w.stack.currentIndex(), 0)

    def test_long_stage_keeps_elapsed_time_and_counts_in_the_visible_caption(self):
        w = self.win
        w.started_at = time.monotonic() - 95
        w.busy = True
        try:
            w.bar.show()
            w.update_progress(82.3, "Measuring " * 20, Work("light", 100, 500, "frames"))
            self.app.processEvents()
            self.assertTrue(w.preview_fills_view)
            self.assertEqual(w.stage.height(), w.workspace_viewport.height())
            width = w.status.fontMetrics().horizontalAdvance("Measuring ..." + w.status.pinned_tail)
            shown = w.status.display_text(width)
            self.assertLess(len(shown), len(w.status.text()))
            self.assertIn("100 / 500", shown)
            self.assertTrue(shown.endswith(w.status.pinned_tail))
            self.assertEqual(w.status.toolTip(), w.status.text())
        finally:
            w.cancel_event.set()
            w.finished(None, "")
        self.app.processEvents()
        self.assertFalse(w.preview_fills_view)
        self.assertFalse(w.status.pinned_tail)
        self.assertLessEqual(w.stage.height(), 166)
