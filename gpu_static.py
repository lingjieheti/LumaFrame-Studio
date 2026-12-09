"""Calibrated optional GPU first pass for verified MEL picture checkpoints."""
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import ctypes
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile


REGIONS = {(0, 0, 3840, 2160), (480, 0, 2880, 2160)}
_active_picture = ContextVar("gpu_static_active_picture", default=None)


class ChangedPicture(RuntimeError):
    """The verified checkpoint changed before use. Stop the export."""


@contextmanager
def read_lease(path):
    """Keep a read-only handle that denies concurrent writers and rename/delete on Windows."""
    import msvcrt
    from ctypes import wintypes as w
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    api.CreateFileW.restype = w.HANDLE
    handle = api.CreateFileW(str(path), 0x80000000, 1, None, 3, 0, None)
    if handle == w.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        api.CloseHandle.argtypes = [w.HANDLE]
        api.CloseHandle(handle)
        raise
    with os.fdopen(fd, "rb") as stream:
        yield stream


def digest(stream, cancel, on_bytes=None):
    result = hashlib.sha256()
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Measurement cancelled")
    while block := stream.read(4 * 1024 * 1024):
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Measurement cancelled")
        result.update(block)
        if on_bytes:
            on_bytes(stream.tell())
    return result.hexdigest()


def _identity(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


@dataclass(frozen=True)
class _PictureLease:
    """Transient proof owned by checkpoint_lease. Never serialize this handle."""
    path: Path
    sha256: str
    identity: tuple
    stream: object

    def check(self, path, expected):
        try:
            matches = (not self.stream.closed and self.path == Path(path) and self.sha256 == expected
                       and _identity(os.fstat(self.stream.fileno())) == self.identity
                       and _identity(self.path.stat()) == self.identity)
        except OSError as exc:
            if storage_error(exc):
                raise
            raise ChangedPicture("无法复核画面暂存文件的身份。") from exc
        if not matches:
            raise ChangedPicture("已验收的画面暂存文件或只读句柄发生改变。")


@contextmanager
def checkpoint_lease(path, identity, cancel, on_bytes):
    """Hash the pinned checkpoint once. Its proof expires when the context closes."""
    with read_lease(path) as stream:
        actual = _identity(os.fstat(stream.fileno()))
        if (not actual[1] or actual != tuple(identity) or actual != _identity(path.stat())
                or path.is_symlink() or path.stat().st_file_attributes & 0x400):
            raise ChangedPicture("无法绑定已写入的画面暂存文件。")
        proof = _PictureLease(path, digest(stream, cancel, on_bytes), actual, stream)
        proof.check(path, proof.sha256)
        token = _active_picture.set(proof)
        try:
            yield proof
        finally:
            _active_picture.reset(token)


@contextmanager
def verified_picture(path, expected, cancel, lease=None):
    """A cold or expired proof must hash the currently locked bytes before use."""
    if cancel is not None and cancel.is_set():
        raise InterruptedError("Measurement cancelled")
    if type(lease) is _PictureLease and _active_picture.get() is lease and not lease.stream.closed:
        lease.check(path, expected)
        yield
        lease.check(path, expected)
    else:
        with ExitStack() as locks:
            try:
                stream = locks.enter_context(read_lease(path))
            except OSError as exc:
                raise ChangedPicture("无法锁定已验收的画面暂存文件。") from exc
            if digest(stream, cancel) != expected:
                raise ChangedPicture("已验收的画面暂存文件发生改变。")
            yield


def storage_error(exc):
    return (getattr(exc, "errno", None) in (5, 19, 28, 30, 122)
            or getattr(exc, "winerror", None) in (19, 21, 23, 29, 30, 39, 112, 1117, 1167)
            or any(t in str(exc).casefold() for t in ("no space left", "disk full", "input/output error",
                                                      "i/o error", "磁盘空间不足", "设备未就绪")))


def eligible(encoded, rect, chroma, total, run):
    proof = getattr(run, "gpu_picture", None)
    return (os.name == "nt" and os.environ.get("LUMAFRAME_GPU_LIGHT") != "0" and total >= 8 and chroma == "topleft" and tuple(rect) in REGIONS
            and isinstance(proof, tuple) and len(proof) == 2 and Path(encoded) == proof[0]
            and re.fullmatch("[0-9a-f]{64}", proof[1] or "") is not None)


def calibrated(encoded, rect, chroma, total, run, progress, stock, libs, collect):
    """Return complete GPU results or None for a fresh scan with the stock helper."""
    if not eligible(encoded, rect, chroma, total, run):
        return None
    gpu = stock.with_name("light_gpu.exe")
    if not gpu.is_file():
        return None
    cancel = getattr(run, "cancel", None)
    try:
        with ExitStack() as locks:
            # The installer supplies the helper manifest with the application.
            with read_lease(gpu.parent / "build.json") as manifest:
                data = json.load(manifest)
            signed = data["inputs"]["dll_sha256"]
            if set(signed) != set(libs):
                return None
            for file, checksum in [(gpu, data["gpu_sha256"]), (stock, data["exe_sha256"])]:
                if digest(locks.enter_context(read_lease(file)), cancel) != checksum:
                    return None
            for name in libs:
                if digest(locks.enter_context(read_lease(gpu.parent / name)), cancel) != signed[name]:
                    return None
            if run([gpu, "--check-gpu"]).strip() != "cuda-static-light":
                return None
            locks.enter_context(verified_picture(encoded, run.gpu_picture[1], cancel,
                                                getattr(run, "gpu_picture_lease", None)))
            with tempfile.TemporaryDirectory(dir=Path(encoded).parent, prefix=".light-calibrate-") as temp:
                sample = Path(temp) / "sample.hevc"
                run(["ffmpeg", "-nostdin", "-v", "error", "-i", encoded, "-map", "0:v:0",
                     "-c", "copy", "-frames:v", "8", "-f", "hevc", sample], collect=False)
                first = collect(stock, sample, 8, None)
                calibration = collect(gpu, sample, 8, None)
                if first != calibration:
                    return None
            rows = collect(gpu, encoded, total, progress)
            if rows[:8] != first:
                return None
            return rows
    except (ChangedPicture, InterruptedError):
        raise
    except (OSError, RuntimeError, ValueError, OverflowError, KeyError, TypeError) as exc:
        if storage_error(exc):
            raise
        return None
