"""Maintenance of one owned MEL picture checkpoint. No directory or age-based sweep."""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat


def _hash(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf8")).hexdigest()


def recipe(base, scaler):
    """Describe the pixel path, not the app build, telemetry, or install directory."""
    # Bump the pipeline revision only for incompatible changes not represented
    # by the explicit encoder arguments and color conversion constants.
    return _hash(dict(pipeline="mel-pq-v1", canvas=base.CANVAS, rgb=base.P7_RGB,
                      master=base.SDR_MASTER, scaler=scaler,
                      encoder=list(map(str, base.fixed_encoder("picture.hevc", base.SDR_MASTER, None)))[1:]))


def _identity(st):
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def _plain(st):
    return (stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_ino != 0
            and not (getattr(st, "st_file_attributes", 0) & 0x400))


def _directory(folder):
    return (folder.is_absolute() and folder.resolve(strict=True) == folder and folder.is_dir()
            and not any(p.is_symlink() or getattr(p, "is_junction", lambda: False)()
                        for p in (folder, *folder.parents)))


@contextmanager
def _pin(path, delete):
    """Keep the checked file open. A Windows reader prevents even a shared-delete cleanup."""
    if os.name == "nt":
        import ctypes as ct
        from ctypes import wintypes as w
        import msvcrt
        api = ct.WinDLL("kernel32", use_last_error=True)
        create = api.CreateFileW
        create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ct.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
        create.restype = w.HANDLE
        # OPEN_EXISTING | FILE_FLAG_OPEN_REPARSE_POINT
        handle = create(str(path), 0x80000000 | (0x10000 if delete else 0),
                        0 if delete else 1, None, 3, 0x00200000, None)
        if handle == ct.c_void_p(-1).value:
            raise ct.WinError(ct.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            api.CloseHandle(w.HANDLE(handle))
            raise

        def discard(remove=True):
            fn = api.SetFileInformationByHandle
            fn.argtypes = [w.HANDLE, ct.c_int, ct.c_void_p, w.DWORD]
            flag = ct.c_ubyte(int(remove))
            if not fn(handle, 4, ct.byref(flag), ct.sizeof(flag)):
                raise ct.WinError(ct.get_last_error())
    else:
        import fcntl
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)

        def discard():
            if path.lstat() != os.fstat(fd):
                raise ValueError("Cache changed during cleanup")
            path.unlink()
    try:
        if os.name != "nt":
            fcntl.flock(fd, (fcntl.LOCK_EX if delete else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        info = os.fstat(fd)
        if not _plain(info):
            raise ValueError("Unsafe cache file")
        yield fd, _identity(info), discard
    finally:
        os.close(fd)


def remove_pair(folder, identity, receipt_bytes, *, receipt_name="picture.json", owner=None):
    """Remove only the same private pair observed by the caller. A busy pair stays put."""
    try:
        if receipt_name not in ("picture.json", "ready.json") or not _directory(folder):
            return False
        if not receipt_bytes or len(receipt_bytes) > 1024 * 1024:
            return False
        doc = json.loads(receipt_bytes)
        key = "identity" if receipt_name == "picture.json" else "picture_identity"
        if (not isinstance(doc, dict) or doc.get(key) != identity or not _valid(identity)
                or not re.fullmatch("[0-9a-f]{64}", str(doc.get("sha256", "")))):
            return False
        if receipt_name == "ready.json" and doc.get("key") != folder.name:
            return False
        with ExitStack() as locks:
            if owner is not None:
                path, data = owner
                if path.parent != folder or path.name not in ("source.json", "owner.json") or not data:
                    return False
                fd, _, _ = locks.enter_context(_pin(path, False))
                if os.read(fd, len(data) + 1) != data:
                    return False
            fd, _, drop_receipt = locks.enter_context(_pin(folder / receipt_name, True))
            if os.read(fd, len(receipt_bytes) + 1) != receipt_bytes:
                return False
            _, actual, drop_picture = locks.enter_context(_pin(folder / "picture.hevc", True))
            if actual != identity or not _directory(folder):
                return False
            drop_picture()
            try:
                drop_receipt()
            except OSError:
                if os.name == "nt":
                    drop_picture(False)
                raise
        return True
    except (OSError, TypeError, ValueError, OverflowError, RecursionError):
        return False


def _valid(identity):
    return (type(identity) is list and len(identity) == 4 and all(type(i) is int for i in identity)
            and identity[1] > 0 and identity[2] > 0)


def _source_ok(binding):
    for prefix in ("", "original_"):
        if prefix and "original_source" not in binding:
            continue
        src = Path(binding[prefix + "source"])
        expected = binding[prefix + "identity"]
        if (not _valid(expected) or not src.is_absolute() or src.resolve(strict=True) != src
                or _identity(src.stat()) != expected):
            return False
    return True


class Picture:
    """One checkpoint under the queue's existing per-job lock."""
    def __init__(self, owner, binding, settings):
        self.folder = owner.parent
        self.owner = owner
        self.binding = binding
        self.settings = settings
        if not isinstance(settings, str) or not re.fullmatch("[0-9a-f]{64}", settings):
            raise ValueError("无法识别画面编码设置。")
        self.ticket = None
        self.replacement = None
        if (not _directory(self.folder) or not _plain(owner.lstat())
                or owner.stat().st_size > 1024 * 1024):
            raise ValueError("无法核实画面缓存的归属。")
        self.owner_bytes = owner.read_bytes()
        if json.loads(self.owner_bytes) != binding or not _source_ok(binding):
            raise ValueError("画面缓存与原片不匹配。")

    def _check_owner(self):
        if not _source_ok(self.binding) or self.owner.read_bytes() != self.owner_bytes:
            raise ValueError("原片或缓存归属已改变。")

    def _read(self):
        receipt = self.folder / "picture.json"
        picture = self.folder / "picture.hevc"
        try:
            receipt_stat = receipt.lstat()
        except FileNotFoundError:
            try:
                picture.lstat()
            except FileNotFoundError:
                return None
            raise ValueError("画面缺少校验记录，已保留待检查。")
        if not _plain(receipt_stat) or receipt_stat.st_size > 1024 * 1024:
            raise ValueError("画面缓存记录无效。")
        data = receipt.read_bytes()
        record = json.loads(data)
        info = picture.lstat()
        if (not _plain(info) or not isinstance(record, dict) or not _valid(record.get("identity"))
                or record["identity"] != _identity(info) or not isinstance(record.get("proof"), dict)
                or not re.fullmatch("[0-9a-f]{64}", str(record.get("sha256", "")))):
            raise ValueError("画面缓存身份不符。")
        proof = record["proof"]
        frames = proof.get("frames")
        if type(frames) is not int or frames <= 0:
            raise ValueError("画面缓存的帧数无效。")
        # Pre-1.9.14 receipts still use the original identity + full digest checks.
        # Missing metadata is never evidence that an older encoding is incompatible.
        settings = None
        if "picture_recipe" in proof:
            stamp = proof["picture_recipe"]
            settings = stamp.get("settings") if isinstance(stamp, dict) else None
            if (not isinstance(settings, str) or not re.fullmatch("[0-9a-f]{64}", settings)
                    or stamp != self._stamp(settings, frames)):
                raise ValueError("画面缓存配置校验失败。")
        return record, data, settings

    def _stamp(self, settings, frames):
        return dict(schema=1, settings=settings, check=_hash([self.binding, settings, frames]))

    def _builder(self, build):
        def wrapped(folder, candidate):
            proof = build(folder, candidate)
            frames = proof["frames"]
            if type(frames) is not int or frames <= 0:
                raise ValueError("新画面帧数无效。")
            return dict(proof, picture_recipe=self._stamp(self.settings, frames))
        return wrapped

    def checkpoint(self, build, load, check):
        """Use the ordinary verification path, including its digest and GPU lease."""
        check()
        self._check_owner()
        prior = self._read()
        if prior and prior[2] is not None and prior[2] != self.settings:
            # Never replace a working pair in-place. A crash between encoding
            # and base verification can resume the separately bound replacement.
            new = self.folder / (".picture-" + self.settings)
            new.mkdir(exist_ok=True)
            if not _directory(new):
                raise ValueError("替换画面目录不安全。")
            owner = new / self.owner.name
            if not any(new.iterdir()):
                with owner.open("xb") as stream:
                    stream.write(self.owner_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
            other = Picture(owner, self.binding, self.settings)
            previous = other._read()
            if previous and previous[2] != self.settings:
                raise ValueError("替换画面配置不匹配。")
            path, proof = other._load(build, load, previous)
            if proof["frames"] != prior[0]["proof"]["frames"]:
                raise ValueError("替换画面的帧数不符。")
            check()
            self._check_owner()
            self.ticket = prior[0]["identity"], prior[1]
            self.replacement = other
            return path, proof
        return self._load(build, load, prior)

    def _load(self, build, load, prior):
        result = load(self.folder, self._builder(build))
        saved, raw, settings = self._read()
        if prior and raw != prior[1]:
            raise ValueError("画面缓存记录已变化。")
        if settings is not None and settings != self.settings:
            raise ValueError("画面缓存配置已变化。")
        if (result[0] != self.folder / "picture.hevc"
                or result[1].get("_gpu_picture_sha256", saved["sha256"]) != saved["sha256"]):
            raise ValueError("画面缓存验证记录已变化。")
        self.ticket = saved["identity"], raw
        return result

    def pending(self):
        """Bind cleanup after a restart to the exact receipts used to build the base."""
        return dict(receipt=hashlib.sha256(self.ticket[1]).hexdigest(),
                    replacement=self.replacement.pending() if self.replacement else None,
                    settings=self.settings)

    @classmethod
    def resume(cls, owner, binding, pending, *, nested=False):
        """A busy file, changed receipt or interrupted cleanup must not block the export."""
        try:
            if not isinstance(pending, dict):
                return None
            cache = cls(owner, binding, pending["settings"])
            record = cache._read()
            if not record or hashlib.sha256(record[1]).hexdigest() != pending["receipt"]:
                return None
            cache.ticket = record[0]["identity"], record[1]
            if pending["replacement"] is not None:
                if nested:
                    return None
                child = owner.parent / (".picture-" + cache.settings)
                if child.exists():
                    cache.replacement = cls.resume(child / owner.name, binding, pending["replacement"], nested=True)
                    if not cache.replacement or cache.replacement.settings != cache.settings:
                        return None
            return cache
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return None

    def release(self):
        """Once a verified base supersedes this exact picture, cleanup is best effort."""
        if self.ticket is None:
            return False
        try:
            self._check_owner()
            if self.replacement:
                # Leave the old pair intact if the new checkpoint changed.
                other = self.replacement
                if not other.release():
                    return False
                self.replacement = None
                node = other.owner
                if node.read_bytes() == other.owner_bytes and _plain(node.lstat()):
                    node.unlink()
                    try:
                        node.parent.rmdir()
                    except OSError:
                        pass  # Never remove unrelated files.
        except (OSError, ValueError):
            return False
        return remove_pair(self.folder, *self.ticket, owner=(self.owner, self.owner_bytes))
