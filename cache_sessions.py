"""Remember only private, non-resumable scratch directories created by this user."""
from contextlib import ExitStack, contextmanager, suppress
import json
from pathlib import Path
import tempfile
import uuid

import picture_cache as pc


# Never include the verified export, published sample, log files or subtitles.
FILES = {
    "preview": ("nearby.mkv", "nearby.mp4", "excerpt.mkv", "excerpt.mp4",
                "clip.hevc", "verified-input.mkv", "timecodes.txt"),
    "temporary": ("timecodes.txt", "scaled.rpu", "encoded.hevc", "original-hdr10.hevc",
                  "base.mkv", "original.hevc", "measured-light.hevc", "with-rpu.hevc",
                  "readback.hevc", "chapters.xml"),
}
PREFIX = {"preview": ".lf-sample-", "temporary": ".hdr-render-"}


def directory(state):
    return state.parent / "CacheSessions"


@contextmanager
def temporary(parent, kind, *, state_path=None):
    """A crash leaves a small ticket. A live exporter keeps it deny-delete locked."""
    from library_runner import default_state_path
    state = Path(state_path or default_state_path()).absolute()
    home = directory(state)
    ticket = home / (uuid.uuid4().hex + ".json")
    ticket_id = None
    temp = tempfile.TemporaryDirectory(dir=parent, prefix=PREFIX[kind])
    folder = Path(temp.name).absolute()
    try:
        with ExitStack() as holders:
            try:
                home.mkdir(parents=True, exist_ok=True)
                if pc._directory(folder) and pc._directory(home):
                    info = folder.stat()
                    record = dict(version=1, kind=kind, folder=str(folder),
                                  volume=info.st_dev, node=info.st_ino, token=ticket.stem)
                    with ticket.open("xb") as stream:
                        stream.write(json.dumps(record).encode())
                    _, ticket_id, _ = holders.enter_context(pc._pin(ticket, False))
                    (folder / ".lf-session").write_bytes(ticket.stem.encode())
            except (ValueError, OSError, RuntimeError):
                # Scratch indexing must never prevent an export on a locked profile.
                pass
            try:
                yield temp.name
            finally:
                temp.cleanup()
    finally:
        with suppress(OSError, ValueError, RuntimeError):
            if ticket_id and pc._directory(home) and pc._identity(ticket.lstat()) == ticket_id:
                ticket.unlink()
