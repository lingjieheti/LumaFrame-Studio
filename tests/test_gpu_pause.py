"""Exercise the native admission policy with deterministic resource readings."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class PausePolicyTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "requires a C11 compiler")
    def test_every_three_sample_sequence(self):
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / "test_pause.exe"
            source = Path(__file__).resolve().with_name("load_pause.c")
            subprocess.run([shutil.which("gcc"), "-std=c11", "-O2", source, "-o", program],
                           check=True, timeout=60)
            subprocess.run([program], check=True, timeout=10)
