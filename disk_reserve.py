"""Per-user free-space floors. Local Windows settings follow a volume, not a drive letter."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import shutil
import threading
import time

from atomic_json import write_json

GiB = 1 << 30
MAX_GIB = 1 << 20
SLOT = 32 * GiB
TAIL = 256 << 20
_INVALID = "磁盘预留设置无效，请检查设置文件。"
_ERROR = "输出盘可用空间不足。请释放空间或调低预留值。"


def policy_path():
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return root / "LumaFrame Studio" / "disk-reserve.json"


def volume(path):
    """Return the mounted root for a path, including an output yet to be created."""
    if not os.fspath(path):
        raise ValueError("请选择磁盘。")
    p = Path(path).absolute()
    if os.name == "nt":
        import ctypes
        if p.anchor.startswith("\\\\"):
            return p.anchor
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        buf = ctypes.create_unicode_buffer(32768)
        if api.GetVolumePathNameW(str(p), buf, len(buf)):
            return buf.value
        raise ctypes.WinError(ctypes.get_last_error())
    for folder in (p, *p.parents):
        if folder.is_mount():
            return str(folder)
    return p.anchor


def _identity(path):
    root = volume(path)
    if os.name == "nt":
        import ctypes
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        name = ctypes.create_unicode_buffer(1024)
        if api.GetVolumeNameForVolumeMountPointW(root, name, len(name)):
            return name.value.casefold(), root
        # Shares and mapped drives need not have a local volume GUID.
        if not root.startswith("\\\\") and api.GetDriveTypeW(root) != 4:
            raise ctypes.WinError(ctypes.get_last_error())
    return os.path.normcase(root), root


def _valid(value):
    return type(value) is int and 0 <= value <= MAX_GIB


def _read():
    try:
        data = json.loads(policy_path().read_bytes())
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError) as exc:
        raise ValueError(_INVALID) from exc
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("volumes"), dict):
        raise ValueError(_INVALID)
    for key, record in data["volumes"].items():
        if (not key or not isinstance(record, dict) or not _valid(record.get("reserve_gib"))
                or not isinstance(record.get("path"), str)):
            raise ValueError(_INVALID)
    return data["volumes"]


@contextmanager
def _writer(path):
    """Serialize read-modify-write across desktop, CLI and multiple drives."""
    with path.with_suffix(".lock").open("a+b") as f:
        if os.name == "nt":
            import msvcrt
            deadline = time.monotonic() + 5
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() > deadline:
                        raise
                    time.sleep(.04)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def get_gib(path, default=0):
    if not _valid(default):
        raise ValueError(_INVALID)
    records = _read()
    if not records:
        return default
    key, _ = _identity(path)
    return records[key]["reserve_gib"] if key in records else default


def has_setting(path):
    return _identity(path)[0] in _read()


def set_gib(path, value):
    if not _valid(value):
        raise ValueError(f"预留空间必须是 0 到 {MAX_GIB} 之间的整数。")
    key, root = _identity(path)
    # Do not save a setting for an offline, unresolved or swapped-out drive.
    shutil.disk_usage(root)
    settings = policy_path()
    settings.parent.mkdir(parents=True, exist_ok=True)
    with _writer(settings):
        records = _read()
        if _identity(path)[0] != key:
            raise OSError("保存设置时磁盘已变更。")
        records[key] = dict(path=root, reserve_gib=value)
        write_json(settings, dict(version=1, volumes=records), durable=True)
        if _read().get(key) != records[key]:
            raise OSError("磁盘预留设置未成功保存。")


class LowSpace(Exception):
    def __init__(self, path, free, need, *, reserve=0, work=None, slots=0):
        self.details = dict(path=str(path), free_bytes=free, required_bytes=need,
                            reserve_bytes=reserve, work_bytes=need-reserve if work is None else work,
                            slots=slots)
        super().__init__(_ERROR if reserve else "输出磁盘空间不足")


def needed(reserve, work, slots):
    # With protection off, retain the original minimum temporary-space checks.
    return reserve + (max(work, SLOT * slots) if reserve else work)


def check(path, work, *, slots=0, configured_only=False):
    reserve = get_gib(path) * GiB
    if configured_only and not reserve:
        return
    required = needed(reserve, work, slots)
    free = shutil.disk_usage(path).free
    if free < required:
        raise LowSpace(path, free, required, reserve=reserve, work=work, slots=slots)


def refresh(blocked, *, running=False):
    """Re-evaluate a waiting job without carrying an obsolete configured floor."""
    record = dict(blocked)
    path = record["path"]
    if "work_bytes" in record:
        reserve = get_gib(path) * GiB
        slots = int(record.get("slots", 0))
        if not running:
            slots = min(slots, 1)
        record.update(reserve_bytes=reserve, slots=slots,
                      required_bytes=needed(reserve, record["work_bytes"], slots))
    record["free_bytes"] = shutil.disk_usage(path).free
    return record


class _Stop:
    """Private cancellation signal. A capacity stop must not look like a user cancel."""
    def __init__(self, parent):
        self.parent = parent
        self.error = None
        self.event = threading.Event()

    def is_set(self):
        return self.event.is_set() or (self.parent is not None and self.parent.is_set())

    def wait(self, seconds):
        end = time.monotonic() + seconds
        while not self.is_set() and time.monotonic() < end:
            self.event.wait(max(0, min(.2, end - time.monotonic())))
        return self.is_set()


@contextmanager
def watch(path, cancel, *, interval=1):
    """Check free space during blocking encoders as well as before publication."""
    check(path, GiB, configured_only=True)
    child = _Stop(cancel)
    finished = threading.Event()

    def poll():
        while not finished.wait(interval):
            try:
                check(path, GiB, configured_only=True)
            except (LowSpace, OSError, ValueError) as exc:
                child.error = exc
                child.event.set()
                return

    monitor = threading.Thread(target=poll, daemon=True)
    monitor.start()
    try:
        yield child
    except Exception as exc:
        if child.error is not None:
            raise child.error from exc
        raise
    finally:
        finished.set()
        monitor.join()
