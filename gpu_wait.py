"""Reserve one GPU measurement across calibration and the scan on Windows."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import time


MUTEX_NAME = r"Local\LumaFrameStudio.StaticLight.Queue.1"


@contextmanager
def measurement_turn(frames, cancel=None, waiting=None, *, try_only=False):
    # The reference scan took 35.89 s per 480 frames on the qualified system.
    # Wait for another measurement for at most one third of that CPU budget.
    budget = min(900, frames / 40)
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = api.ReleaseMutex.argtypes = [wintypes.HANDLE]
    handle = api.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        if try_only:
            raise ctypes.WinError(ctypes.get_last_error())
        yield False
        return
    acquired = False
    try:
        deadline = time.monotonic() + budget
        state = api.WaitForSingleObject(handle, 0)
        if state == 258 and waiting is not None:
            waiting()
        while not try_only and state == 258 and time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Measurement cancelled")
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            state = api.WaitForSingleObject(handle, min(250, remaining_ms))
        acquired = state in (0, 128)  # signalled or abandoned by a terminated worker
        if try_only and not acquired and state != 258:
            raise ctypes.WinError(ctypes.get_last_error())
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Measurement cancelled")
        yield acquired
    finally:
        if acquired:
            api.ReleaseMutex(handle)
        api.CloseHandle(handle)


def wait_for_capacity(cancel, waiting):
    if waiting is not None:
        waiting()
    if cancel is None:
        time.sleep(3)
    elif cancel.wait(3):
        raise InterruptedError("GPU measurement cancelled")
