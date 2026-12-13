"""Reserve one GPU measurement across calibration and the scan on Windows."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import time


MUTEX_NAME = r"Local\LumaFrameStudio.StaticLight.Queue.1"


@contextmanager
def measurement_turn(frames, cancel=None, waiting=None, *, try_only=False, required=False):
    # The reference scan took 35.89 s per 480 frames on the qualified system.
    # Only optional scans have a CPU fallback and therefore a time budget.
    if required and try_only:
        raise ValueError("A required measurement must wait for its turn")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = api.ReleaseMutex.argtypes = [wintypes.HANDLE]
    handle = api.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        if try_only or required:
            raise ctypes.WinError(ctypes.get_last_error())
        yield False
        return
    acquired = False
    try:
        deadline = None if required else time.monotonic() + min(900, frames / 40)
        next_report = 0
        state = api.WaitForSingleObject(handle, 0)
        while state == 258:  # WAIT_TIMEOUT
            now = time.monotonic()
            if waiting is not None and now >= next_report:
                waiting()
                next_report = time.monotonic() + 1
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Measurement cancelled")
            if try_only:
                break
            # Wake on handoff or owner exit. Bound only the time to recheck
            # cancellation, so a queued GPU-only scan never sleeps through a turn.
            timeout_ms = 250
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                timeout_ms = min(timeout_ms, max(1, int(remaining * 1000)))
            state = api.WaitForSingleObject(handle, timeout_ms)
        acquired = state in (0, 128)  # signalled or abandoned by a terminated worker
        if (try_only or required) and not acquired and state != 258:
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
