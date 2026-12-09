"""Reserve one GPU measurement across calibration and the scan on Windows."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import time


MUTEX_NAME = r"Local\LumaFrameStudio.StaticLight.Queue.1"


@contextmanager
def measurement_turn(frames, cancel=None, waiting=None):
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
        yield False
        return
    acquired = False
    try:
        deadline = time.monotonic() + budget
        state = api.WaitForSingleObject(handle, 0)
        if state == 258 and waiting is not None:
            waiting()
        while state == 258 and time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Measurement cancelled")
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            state = api.WaitForSingleObject(handle, min(250, remaining_ms))
        acquired = state in (0, 128)  # signalled or abandoned by a terminated worker
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Measurement cancelled")
        yield acquired
    finally:
        if acquired:
            api.ReleaseMutex(handle)
        api.CloseHandle(handle)
