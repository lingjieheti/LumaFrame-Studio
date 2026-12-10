"""The per-user library policy survives independent GUI, CLI and worker processes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import light_policy


ROOT = Path(__file__).resolve().parents[1]


class LightPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": self.temp, "QT_QPA_PLATFORM": "offscreen"}))
        self.state = Path(self.temp) / "unused.sqlite3"

    def process(self, *args, check=True):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", *args], cwd=ROOT,
                              capture_output=True, encoding="utf8", timeout=30, check=check)

    def cli(self, *args, check=True):
        return self.process("main.py", "--library", "--state", str(self.state), "light-policy", *args, check=check)

    def test_independent_cli_read_write_does_not_open_queue(self):
        self.assertEqual(json.loads(self.cli().stdout), {"mode": "auto"})
        self.assertFalse(light_policy.settings_path().exists())
        for mode in ("gpu-only", "auto"):
            with self.subTest(mode=mode):
                self.assertEqual(json.loads(self.cli(mode).stdout), {"mode": mode})
                self.assertEqual(json.loads(self.cli().stdout), {"mode": mode})
                self.assertEqual(light_policy.gpu_only(), mode == "gpu-only")
        self.assertFalse(self.state.exists())

    def test_invalid_settings_fail_visibly_and_can_be_repaired(self):
        light_policy.set_mode("gpu-only")
        for invalid in (b"{", b"null", b'{"mode": true}', b'{"mode": "unknown"}'):
            light_policy.settings_path().write_bytes(invalid)
            with self.assertRaises(ValueError):
                light_policy.gpu_only()
        self.assertNotEqual(self.cli(check=False).returncode, 0)
        self.cli("gpu-only")
        self.assertTrue(light_policy.gpu_only())
        with patch("atomic_json.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                light_policy.set_mode("auto")
        self.assertTrue(light_policy.gpu_only())
        self.assertEqual(list(light_policy.settings_path().parent.iterdir()), [light_policy.settings_path()])

    def test_desktop_reads_cli_preference_and_persists_a_change(self):
        self.cli("gpu-only")
        script = """
import json, os, sys
from pathlib import Path
from unittest.mock import patch
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from library_window import LibraryWindow
from localization import Translator

app = QApplication([])
prefs = QSettings(str(Path(os.environ["LOCALAPPDATA"]) / "ui.ini"), QSettings.IniFormat)
with patch("library_window.login_enabled", return_value=False):
    window = LibraryWindow(None, Translator("en"), prefs)
old = window.light_mode.currentData()
if len(sys.argv) > 1:
    index = window.light_mode.findData(sys.argv[1])
    window.light_mode.setCurrentIndex(index)
    window.light_mode.activated.emit(index)
print(json.dumps([old, window.light_mode.currentData(), window.light_mode.currentText()]))
window.close()
"""
        self.assertEqual(json.loads(self.process("-c", script, "auto").stdout),
                         ["gpu-only", "auto", "Automatic"])
        self.assertEqual(json.loads(self.process("-c", script).stdout), ["auto", "auto", "Automatic"])
        self.assertEqual(json.loads(self.cli().stdout), {"mode": "auto"})
