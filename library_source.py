"""Bind a queue record to its registered file before processing or disc extraction."""
from pathlib import Path
import stat


def _identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def file_identity(path):
    """Return the four integers used in queue receipts and checkpoints."""
    return _identity(Path(path).stat())


def bind_source(record, registered_path, *, capture_file=False):
    """Return (absolute Path, current identity) or raise ValueError on a mismatch.

    An unextracted disc_plan must supply its original disc_source/disc_identity.
    capture_file is for native file jobs that have not recorded an identity yet.
    No media contents are read and no queue record is changed.
    """
    disc = record.get("kind") == "disc_plan"
    if disc and capture_file:
        raise ValueError("原盘计划须经提取流程处理")
    path_key, id_key = ("disc_source", "disc_identity") if disc else ("source", "identity")
    raw = record.get(path_key)
    if not isinstance(raw, (str, Path)) or not isinstance(registered_path, (str, Path)):
        raise ValueError("缺少登记片源路径")
    path = Path(raw)
    if not path.is_absolute() or path != Path(registered_path) or ".." in path.parts:
        raise ValueError("片源与登记路径不一致")
    if disc and ("source" in record or "identity" in record):
        raise ValueError("未提取的原盘计划含有直接文件绑定")
    expected = record.get(id_key)
    if id_key in record or not capture_file:
        if (not isinstance(expected, (tuple, list)) or len(expected) != 4
                or any(type(n) is not int for n in expected) or expected[2] < 0):
            raise ValueError("登记片源的文件身份无效")
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("登记片源路径已被重定向")
        info = path.stat()
    except (OSError, RuntimeError) as exc:
        raise ValueError("无法读取登记片源") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("登记片源不是普通文件")
    current = _identity(info)
    if expected is not None and current != list(expected):
        raise ValueError("片源的文件身份已变更")
    return path, current
