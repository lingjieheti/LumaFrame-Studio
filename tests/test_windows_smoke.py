"""Exercise the real CI launcher with throwaway test suites, never the user's library."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools/windows_smoke.py"
FIXTURE = """
import os
from pathlib import Path
import tempfile
import unittest

temp = Path(tempfile.gettempdir())
profile = temp.parent
assert __debug__ and temp == temp.resolve(strict=True)
assert all(Path(os.environ[k]) == temp for k in ('TEMP', 'TMP', 'TMPDIR'))
assert all(Path(os.environ[k]).parent == profile for k in ('APPDATA', 'LOCALAPPDATA'))
assert 'TMDB_READ_TOKEN' not in os.environ
attempts = Path('attempts.txt')
with attempts.open('a', encoding='utf-8') as stream:
    print(profile, file=stream)

def locked():
    file = temp / 'busy.txt'
    with file.open('wb'):
        file.unlink()  # Real Windows sharing violation
"""


class WindowsSmoke(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "tests").mkdir()
        (self.root / "tools").mkdir()
        self.script = self.root / "tools" / SCRIPT.name
        shutil.copyfile(SCRIPT, self.script)

    def check(self, stage, body, *, success, count=1):
        (self.root / "tests/test_desktop.py").write_text(FIXTURE + body, encoding="utf-8")
        env = dict(os.environ, PYTHONOPTIMIZE="1", TMDB_READ_TOKEN="not-a-token")
        task = subprocess.run([sys.executable, str(self.script), stage], cwd=self.root, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=40)
        self.assertEqual(task.returncode == 0, success, task.stdout)
        profiles = (self.root / "attempts.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(profiles), count, task.stdout)
        self.assertEqual(len(set(profiles)), count)
        self.assertEqual(task.stdout.count(b"::warning::"), count - 1)
        return task.stdout

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_locked_desktop_starts_again_with_fresh_profile(self):
        self.check("desktop", """
if len(attempts.read_text(encoding='utf-8').splitlines()) == 1:
    locked()
""", success=True, count=2)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_persistent_suite_lock_still_fails_after_one_retry(self):
        self.check("suite", """
class Example(unittest.TestCase):
    def test_locked(self):
        locked()
""", success=False, count=2)

    def test_real_failure_cannot_be_retried_by_lock_text(self):
        log = self.check("suite", """
class Example(unittest.TestCase):
    def test_regression(self):
        self.fail('[WinError 32] user interface regression')
    def test_error(self):
        locked()
""", success=False)
        self.assertIn(b"AssertionError", log)

    def test_no_tests_is_not_a_pass(self):
        self.assertIn(b"No tests discovered", self.check("suite", "", success=False))

    def test_unrelated_exit_code_is_not_a_lock(self):
        self.check("desktop", "raise SystemExit(75)", success=False)

    def test_same_lock_outside_temporary_profile_is_not_retried(self):
        self.check("desktop", """
exc = PermissionError('unrelated file')
exc.winerror = 32
exc.filename = str(Path.cwd() / 'source.mkv')
raise exc
""", success=False)
