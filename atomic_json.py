"""Commit a complete JSON snapshot even when a Windows reader briefly holds it."""
import json
import os
from pathlib import Path
import tempfile
import time


_WINDOWS_SHARE_ERRORS = {5, 32, 33}
# A Windows reader can hold the previous snapshot open for seconds. Running
# progress uses retry=False and tries again on the next update.
_RETRY_DELAYS = (0.025, 0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.0, 1.0, 0.5)


def write_json(path, document, *, durable=False, retry=True):
    path = Path(path)
    stream = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=".lf-", suffix=".tmp", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(document, stream, ensure_ascii=False)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        delays = _RETRY_DELAYS if retry else ()
        for delay in (*delays, None):
            try:
                os.replace(temporary, path)
                return
            except OSError as exc:
                if delay is None or getattr(exc, "winerror", None) not in _WINDOWS_SHARE_ERRORS:
                    raise
                time.sleep(delay)
    finally:
        temporary.unlink(missing_ok=True)
