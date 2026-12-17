"""Run the same isolated desktop checks locally and on Windows Actions."""
import argparse
import compileall
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import time
import traceback
import unittest


ROOT = Path(__file__).resolve().parents[1]
LOCKED = 75
STAGES = ("desktop", "suite")


def private_env(folder):
    root = folder.resolve(strict=True)
    env = os.environ.copy()
    for key in ("PYTHONOPTIMIZE", "TMDB_READ_TOKEN", "LUMAFRAME_GPU_LIGHT"):
        env.pop(key, None)
    for name in ("LOCALAPPDATA", "APPDATA", "TEMP"):
        path = root / name
        path.mkdir()
        env[name] = str(path)
    env.update(TMP=env["TEMP"], TMPDIR=env["TEMP"], PYTHONPYCACHEPREFIX=str(root / "bytecode"))
    return env


def private_lock(exc, root):
    """Only a Windows sharing/locking violation on our disposable files."""
    if not isinstance(exc, OSError) or getattr(exc, "winerror", None) not in (32, 33):
        return False
    try:
        paths = [Path(name).resolve() for name in (exc.filename, exc.filename2) if name]
        return bool(paths) and all(root in p.parents for p in paths)
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def suite(root):
    class Result(unittest.TextTestResult):
        locks = 0

        def addError(self, test, err):
            if private_lock(err[1], root):
                self.locks += 1
            super().addError(test, err)

    tests = unittest.defaultTestLoader.discover("tests", pattern="test_*.py")
    result = unittest.TextTestRunner(resultclass=Result).run(tests)
    if not result.testsRun:
        print("No tests discovered", file=sys.stderr)
        return 1
    if result.wasSuccessful():
        return 0
    if (result.locks and result.locks == len(result.errors)
            and not result.failures and not result.unexpectedSuccesses):
        return LOCKED
    return 1


def child(stage):
    root = Path(os.environ["TEMP"]).parent
    sys.path[0] = str(ROOT)
    try:
        if stage == "suite":
            return suite(root)
        exclude = re.compile(r"[/\\](?:\.git|\.venv|\.tools-cache|build-output|__pycache__)[/\\]")
        if not compileall.compile_dir(".", quiet=1, rx=exclude):
            return 1
        sys.argv = ["tests/test_desktop.py"]
        runpy.run_path(sys.argv[0], run_name="__main__")
        return 0
    except OSError as exc:
        if not private_lock(exc, root):
            raise
        traceback.print_exc()
        return LOCKED


def run(stage):
    for attempt in (1, 2):
        print(f"{stage} attempt {attempt}/2", flush=True)
        with tempfile.TemporaryDirectory(prefix="lf-smoke-", ignore_cleanup_errors=True) as folder:
            env = private_env(Path(folder))
            code = subprocess.call([sys.executable, __file__, stage, "--child"], cwd=ROOT, env=env)
            # A test program may itself exit with 75. Only a classified lock can retry.
            if code != LOCKED or attempt == 2 or not (Path(folder) / "locked").is_file():
                return code
        print(f"::warning::Windows locked a temporary {stage} file. Retrying once in a fresh profile.",
              flush=True)
        time.sleep(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", nargs="?", choices=STAGES)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child and args.stage:
        profile = Path(os.environ["TEMP"]).parent
        if not profile.name.startswith("lf-smoke-") or Path(os.environ["LOCALAPPDATA"]) != profile / "LOCALAPPDATA":
            parser.error("Expected an isolated smoke test profile")
        outcome = child(args.stage)
        if outcome == LOCKED:
            (profile / "locked").touch(exist_ok=False)
        sys.exit(outcome)
    for stage in ((args.stage,) if args.stage else STAGES):
        code = run(stage)
        if code:
            sys.exit(code)
