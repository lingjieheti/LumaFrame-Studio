"""Bounded sequential file I/O for large media. Hashes are always full SHA-256."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path


_BLOCK = 4 << 20


def _rotating_volume(path):
    """Only opt in for drive-letter volumes reporting a seek penalty."""
    if os.name != "nt":
        return None
    import ctypes as ct
    from ctypes import wintypes as w
    import struct
    drive = Path(path).absolute().drive
    if len(drive) != 2 or drive[1] != ":" or not drive[0].isalpha():
        return None
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    api.CreateFileW.restype = w.HANDLE
    api.CloseHandle.argtypes = [w.HANDLE]
    api.DeviceIoControl.argtypes = [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, w.LPVOID, w.DWORD,
                                    ct.POINTER(w.DWORD), w.LPVOID]
    handle = api.CreateFileW("\\\\.\\" + drive, 0, 7, None, 3, 0, None)
    if handle == w.HANDLE(-1).value:
        return None
    try:
        # IOCTL_STORAGE_QUERY_PROPERTY, StorageDeviceSeekPenaltyProperty.
        query = struct.pack("<III", 7, 0, 0)
        result = ct.create_string_buffer(64)
        size = w.DWORD()
        ok = api.DeviceIoControl(handle, 0x002D1400, query, len(query), result, len(result),
                                 ct.byref(size), None)
        if ok and size.value >= 9 and result.raw[8] == 1:
            return drive[0].upper()
    finally:
        api.CloseHandle(handle)
    return None


@contextmanager
def volume_turn(path, check=None):
    """Coordinate bulk transfers within this Windows login, never an SQLite lock."""
    volume = _rotating_volume(path)
    if volume is None:
        yield
        return
    import ctypes as ct
    from ctypes import wintypes as w
    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = [w.LPVOID, w.BOOL, w.LPCWSTR]
    api.CreateMutexW.restype = w.HANDLE
    api.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    api.WaitForSingleObject.restype = w.DWORD
    api.ReleaseMutex.argtypes = api.CloseHandle.argtypes = [w.HANDLE]
    handle = api.CreateMutexW(None, False, "Local\\LumaFrame-BulkIO-" + volume)
    owned = False
    try:
        while handle:
            if check:
                check()
            result = api.WaitForSingleObject(handle, 250)
            if result != 258:  # WAIT_TIMEOUT
                # No data is shared. An abandoned mutex is also acquired.
                owned = result in (0, 128)
                break
        # Failure to coordinate must not disable verification.
        yield
    finally:
        if owned:
            api.ReleaseMutex(handle)
        if handle:
            api.CloseHandle(handle)


def _emit(data, out):
    if out is not None and out.write(data) != len(data):
        raise OSError("Incomplete media write")


def stream_sha256(stream, *, output=None, check=None, on_bytes=None):
    """Consume the open stream in order, preserving the caller's lease and position.

    Read one block ahead while a single helper updates the same SHA-256 state.
    The reader owns both file handles. Progress only covers fully hashed blocks.
    """
    if check:
        check()
    digest = hashlib.sha256()
    try:
        size = os.fstat(stream.fileno()).st_size
    except (AttributeError, OSError):
        size = 0
    if size < 2 * _BLOCK or not hasattr(stream, "readinto"):
        done = 0
        while True:
            data = stream.read(_BLOCK)
            if data is None:
                raise BlockingIOError("Media read would block")
            if not data:
                break
            if check:
                check()
            digest.update(data)
            _emit(data, output)
            done += len(data)
            if on_bytes:
                on_bytes(done)
        if check:
            check()
        return digest.hexdigest()

    current, spare = memoryview(bytearray(_BLOCK)), memoryview(bytearray(_BLOCK))
    pending = None
    done = 0
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-sha256") as pool:
        while True:
            count = stream.readinto(current)
            if pending is not None:
                pending.result()
                if on_bytes:
                    on_bytes(done)
            if check:
                check()
            if count is None:
                raise BlockingIOError("Media read would block")
            if not count:
                break
            data = current[:count].toreadonly()
            pending = pool.submit(digest.update, data)
            _emit(data, output)
            done += count
            current, spare = spare, current
    return digest.hexdigest()


def file_sha256(path, *, check=None, on_bytes=None):
    if path.stat().st_size < 2 * _BLOCK:
        with path.open("rb") as stream:
            return stream_sha256(stream, check=check, on_bytes=on_bytes)
    with volume_turn(path, check), path.open("rb") as stream:
        return stream_sha256(stream, check=check, on_bytes=on_bytes)
