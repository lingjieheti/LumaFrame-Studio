"""Calibrated optional GPU first pass for verified MEL picture checkpoints."""
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import ctypes
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import tempfile
from media_io import stream_sha256, volume_turn


REGIONS = {(0, 0, 3840, 2160), (480, 0, 2880, 2160)}
_active_picture = ContextVar("gpu_static_active_picture", default=None)
_active_policy = ContextVar("gpu_static_policy", default=None)
_known_answers = set()
BUSY = "LUMAFRAME_GPU_BUSY"

# Bound the error against analytic ST 2084 for the same reconstructed pixels.
# The float32 table index may move by at most 2**-9 / 65535 in PQ; a slope
# below 100000 nits per PQ bounds that part by 0.002981 nit. The transfer
# curvature is below 1.2e6 nits per PQ squared, so linear interpolation adds
# under 0.000035 nit. Float32 LUT values, interpolation and conversion to
# nits contribute under 0.0017 nit. Binary64 summation and six-decimal output
# add under 0.000004 nit. A uniform per-pixel bound also bounds the mean and
# the maximum across a full scan, even when the brightest frame changes.
ROUNDING_MARGIN_NITS = 0.006


class GpuLightRequired(ValueError):
    """The required static scan failed qualification or needs a reference refinement."""


class GpuBusy(RuntimeError):
    """The verified helper explicitly yielded for foreground GPU work."""


def certified_rounding(peak, mean):
    """Return whole-nit HDR10 metadata only if both intervals round uniquely."""
    if not 0 <= mean <= peak <= 10000:
        raise GpuLightRequired("GPU 测光返回了无效的亮度极值。")
    if peak == 0:
        # Keep the established all-black result at the scanner's output precision.
        return 0, 0

    def bounds(value, minimum):
        low = math.ceil(math.nextafter(value - ROUNDING_MARGIN_NITS, -math.inf))
        high = math.ceil(math.nextafter(value + ROUNDING_MARGIN_NITS, math.inf))
        return max(minimum, low), min(10000, max(minimum, high))

    cll_low, cll_high = bounds(peak, 0)
    fall_low, fall_high = bounds(mean, 1)
    if cll_low != cll_high or fall_low != fall_high:
        raise GpuLightRequired(
            f"GPU 测光误差范围跨越整数亮度边界。峰值 {peak:.6f} nit，最高帧平均值 {mean:.6f} nit。")
    return cll_high, fall_high


def required(run):
    active = _active_policy.get()
    if active is not None and active[0] is run:
        return active[1]
    policy = getattr(run, "gpu_light_required", None)
    if type(policy) is bool:
        return policy
    if os.environ.get("LUMAFRAME_GPU_LIGHT", "").casefold() == "required":
        return True
    if getattr(run, "gpu_light_policy", False) is True:
        from light_policy import gpu_only
        return gpu_only()
    return False


@contextmanager
def policy_for_scan(run):
    strict = required(run)
    token = _active_policy.set((run, strict))
    try:
        yield strict
    finally:
        _active_policy.reset(token)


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
    def check():
        if cancel is not None and cancel.is_set():
            raise InterruptedError("Measurement cancelled")
    return stream_sha256(stream, check=check, on_bytes=on_bytes)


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
        def check():
            if cancel is not None and cancel.is_set():
                raise InterruptedError("Measurement cancelled")
        with volume_turn(path, check):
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


def eligible(encoded, rect, chroma, total, run, *, required_mode=False):
    proof = getattr(run, "gpu_picture", None)
    return (os.name == "nt" and (required_mode or os.environ.get("LUMAFRAME_GPU_LIGHT") != "0")
            and total >= (1 if required_mode else 8) and chroma == "topleft" and tuple(rect) in REGIONS
            and isinstance(proof, tuple) and len(proof) == 2 and Path(encoded) == proof[0]
            and isinstance(proof[1],str) and re.fullmatch("[0-9a-f]{64}", proof[1]) is not None)


@contextmanager
def _bundle(stock, libs, cancel, *, include_cpu):
    gpu = stock.with_name("light_gpu.exe")
    with ExitStack() as locks:
        with read_lease(gpu.parent / "build.json") as manifest:
            data = json.load(manifest)
        signed = data["inputs"]["dll_sha256"]
        if set(signed) != set(libs):
            raise ValueError("测光器依赖清单不符")
        files = [(gpu, data["gpu_sha256"])]
        if include_cpu:
            files.append((stock, data["exe_sha256"]))
        files.extend((gpu.parent / name, signed[name]) for name in sorted(libs))
        for file, checksum in files:
            if digest(locks.enter_context(read_lease(file)), cancel) != checksum:
                raise ValueError("测光器文件校验失败：" + file.name)
        yield gpu, tuple(checksum for _, checksum in files)


def _probe(run, gpu, option, expected):
    try:
        answer = run([gpu, option]).strip()
    except RuntimeError as exc:
        if option == "--check-gpu" and BUSY in str(exc).splitlines():
            raise GpuBusy(BUSY) from exc
        raise
    if answer != expected:
        raise GpuLightRequired("显卡、驱动或测光器版本未通过核验：" + option)


def strict_scan(encoded, rect, chroma, total, run, progress, stock, libs, collect):
    import gpu_wait
    import light_reference
    if not eligible(encoded, rect, chroma, total, run, required_mode=True):
        raise GpuLightRequired("仅显卡测光需要已验收的 UHD HEVC、topleft 色度和受支持的有效画幅。")
    cancel = getattr(run, "cancel", None)
    waiting = (lambda: progress(0, total, "gpu_light_wait")) if progress else None
    reporting = (lambda n, count, phase: progress(n, count, "gpu_light")) if progress else None
    try:
        with (_bundle(stock, libs, cancel, include_cpu=False) as (gpu, toolchain), ExitStack() as picture):
            _probe(run, gpu, "--check-gpu-device", "cuda-static-light-qualified-v1")
            picture.enter_context(verified_picture(encoded, run.gpu_picture[1], cancel,
                                                  getattr(run, "gpu_picture_lease", None)))
            key = (toolchain, tuple(rect), light_reference.SHA256)
            while True:
                try:
                    with gpu_wait.measurement_turn(total, cancel, try_only=True) as acquired:
                        if acquired:
                            _probe(run, gpu, "--check-gpu", "cuda-static-light")
                            if key not in _known_answers:
                                with tempfile.TemporaryDirectory(prefix=".light-gpu-", dir=Path(encoded).parent) as tmp:
                                    sample = Path(tmp) / "reference.hevc"
                                    sample.write_bytes(light_reference.stream())
                                    reference = collect(gpu, sample, 8, None)
                                if reference != light_reference.EXPECTED[tuple(rect)]:
                                    raise GpuLightRequired("GPU 测光自检与该画幅的已核验参考值不符。")
                                _known_answers.add(key)
                            rows = collect(gpu, encoded, total, reporting)
                            if len(rows) != total:
                                raise GpuLightRequired("GPU 测光帧数不符。")
                            return rows
                except GpuBusy:
                    pass  # Discard partial rows. The next collection begins at frame zero.
                gpu_wait.wait_for_capacity(cancel, waiting)
    except (ChangedPicture, GpuLightRequired, InterruptedError):
        raise
    except (OSError, RuntimeError, ValueError, OverflowError, KeyError, TypeError) as exc:
        if storage_error(exc):
            raise
        raise GpuLightRequired("无法完成仅显卡逐帧测光：" + str(exc)) from exc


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
            locks.enter_context(_bundle(stock, libs, cancel, include_cpu=True))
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
