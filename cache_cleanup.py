"""Receipt-based maintenance. Scanning never traverses the library or a system temp tree."""
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

import cache_sessions as sessions
import picture_cache as pc


_UNSAFE = (OSError, ValueError, KeyError, TypeError, RecursionError, RuntimeError, AttributeError, OverflowError)
_STAGES = {"picture": "picture.hevc", "base": "base.mkv", "dual": "dual.hevc"}
_DIGEST = re.compile("[0-9a-f]{64}")
_TOKEN = re.compile("[0-9a-f]{32}")


def _check(ok):
    if not ok:
        raise ValueError("Cache binding changed")


def _absolute(path):
    return path.is_absolute() and ".." not in path.parts and not (
        os.name == "nt" and (path.anchor.startswith("\\\\?\\") or
                             any(":" in part or part.endswith((" ", ".")) for part in path.parts[1:])))


def _plain_dir(path):
    return _absolute(path) and pc._directory(path) and not any(
        getattr(d.lstat(), "st_file_attributes", 0) & 0x400 for d in (path, *path.parents))


def _stamp(path):
    _check(_absolute(path) and _plain_dir(path.parent))
    info = path.lstat()
    _check(pc._plain(info))
    return pc._identity(info)


def _bytes(path):
    _check(0 < _stamp(path)[2] <= 1024 * 1024)
    with path.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    _check(len(data) <= 1024 * 1024)
    return data


def _hash(data):
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _File:
    path: Path
    identity: list
    data: bytes = None

    @classmethod
    def metadata(cls, path):
        return cls(path, _stamp(path), _bytes(path))

    def json(self):
        return json.loads(self.data)

    def signature(self):
        return str(self.path), self.identity, _hash(self.data) if self.data is not None else None

    def pin(self, stack, delete):
        _check(_stamp(self.path) == self.identity)
        fd, identity, discard = stack.enter_context(pc._pin(self.path, delete))
        _check(self.identity == identity and _plain_dir(self.path.parent))
        if self.data is not None:
            _check(os.read(fd, len(self.data)+1) == self.data)
        return discard


@dataclass
class _Entry:
    kind: str
    job: int
    targets: tuple
    guards: tuple
    folders: tuple = ()

    def public(self, db):
        value = [str(db), self.kind, self.job, [f.signature() for f in self.targets + self.guards]]
        volumes = {}
        for f in self.targets:
            drive = f.path.drive.upper()
            if drive:
                volumes[drive] = volumes.get(drive, 0) + f.identity[2]
        return dict(id=pc._hash(value), kind=self.kind, job_id=self.job,
                    paths=[str(f.path) for f in self.targets], volumes=volumes,
                    path=str(self.targets[0].path), files=len(self.targets),
                    bytes=sum(f.identity[2] for f in self.targets))

    def remove(self):
        # Pin every proof, the final output and *all* members before disposing
        # any member. One busy or replaced file skips the entire selection.
        with ExitStack() as stack:
            for proof in self.guards:
                proof.pin(stack, False)
            drops = [target.pin(stack, True) for target in self.targets]
            done = []
            try:
                for discard in drops:
                    discard()
                    done.append(discard)
            except OSError:
                if os.name == "nt":
                    for cancel in reversed(done):
                        cancel(False)
                raise
        for folder in self.folders:
            with suppress(*_UNSAFE):
                if _plain_dir(folder):
                    folder.rmdir()  # An unknown file always prevents directory removal.


def _pair(folder, kind, frames):
    media = folder / _STAGES[kind]
    receipt = _File.metadata(folder / (kind + ".json"))
    record = receipt.json()
    identity = _stamp(media)
    _check(pc._valid(record["identity"]) and identity == record["identity"])
    _check(_DIGEST.fullmatch(record["sha256"]))
    proof = record["proof"]
    _check(proof.get("frames", proof.get("frame_count")) == frames)
    if kind == "base":
        _check(proof.get("verified") is True)
    elif kind == "dual":
        _check(proof.get("metadata_roundtrip") and proof.get("same_picture_structure"))
    return _File(media, identity), receipt


def finish_layers(owner, binding, frames, *, picture_released):
    """Retain the receipt of a busy checkpoint for a later manual retry."""
    with suppress(*_UNSAFE):
        source = _File.metadata(owner)
        _check(source.json() == binding)
        for kind in ("base", "dual"):
            with suppress(*_UNSAFE):
                pair = _pair(owner.parent, kind, frames)
                _Entry(kind, None, pair, (source,)).remove()
        if picture_released and set(owner.parent.iterdir()) == {owner}:
            _Entry("temporary", None, (source,), ()).remove()


def _delivered(row):
    result = json.loads(row["result"])
    dest = Path(row["destination"])
    frames = result.get("frames", result.get("frame_count"))
    _check(row["state"] == "completed" and result["verified"] is True
           and type(frames) is int and frames > 0 and dest.suffix.lower() == ".mkv"
           and result.get("output_dv_profile", result.get("profile")) == 7
           and result.get("enhancement_layer", result.get("enhancement")) == "MEL")
    output = json.loads(row["output_id"])
    _check(pc._valid(output) and _stamp(dest) == output)
    return _File(dest, output), frames, result


def _native(path, row):
    base = Path(row["workspace"])
    dest = Path(row["destination"])
    _check(base.parent == dest.parent and re.fullmatch(r"\.lumaframe-queue-[a-z0-9_]{8}", base.name)
           and _plain_dir(base))
    owner = _File.metadata(base / "owner.json")
    _check(owner.json() == [str(path), row["id"]])
    field = base / "layers"
    _check(_plain_dir(field))
    source = _File.metadata(field / "source.json")
    binding = source.json()
    _check(binding["schema"] == 1 and binding["source"] == row["source"]
           and pc._valid(binding["identity"]) and binding["identity"] == json.loads(row["source_id"]))
    final, frames, result = _delivered(row)
    _check(Path(result["destination"]) == dest and Path(row["source"]) != dest)
    guards = (final, owner, source)
    for kind in _STAGES:
        with suppress(*_UNSAFE):
            pair = _pair(field, kind, frames)
            yield _Entry(kind, row["id"], pair, guards)
    # A superseded encoding can live in a separately bound recipe directory.
    for child in field.glob(".picture-*"):
        with suppress(*_UNSAFE):
            recipe = child.name[len(".picture-"):]
            _check(_DIGEST.fullmatch(recipe) and _plain_dir(child))
            child_owner = _File.metadata(child / "source.json")
            _check(child_owner.data == source.data)
            pair = _pair(child, "picture", frames)
            _check(pair[1].json()["proof"]["picture_recipe"]["settings"] == recipe)
            yield _Entry("picture", row["id"], pair + (child_owner,), guards, (child,))


def _registered(path):
    """A migration may register private cache parents next to its own DB."""
    with suppress(*_UNSAFE):
        config = _File.metadata(path.parent / "cache-roots.json")
        settings = config.json()
        roots = settings["roots"]
        _check(settings["version"] == 1 and type(roots) is list and 0 < len(roots) <= 16)
        for raw in roots:
            with suppress(*_UNSAFE):
                root = Path(raw)
                _check(root != root.parent and _plain_dir(root))
                yield root, config


def _legacy(row, root, registration, key):
    _check(re.fullmatch(r"[A-Za-z0-9_-]{1,160}", key))
    item = json.loads(row["item"])
    _check(item["legacy_key"] == key)
    for folder in (root / key, root / key / "handoff190-picture"):
        with suppress(*_UNSAFE):
            if not (folder / "owner.json").is_file() or not _plain_dir(folder):
                continue
            owner = _File.metadata(folder / "owner.json")
            doc = owner.json()
            _check(doc["key"] == key and doc["original_source"] == row["source"] == item["source"]
                   and pc._valid(doc["original_identity"]) and doc["original_identity"] == json.loads(row["source_id"])
                   and doc["original_identity"] == item["legacy_row"]["identity"])
            _check(_absolute(Path(doc["source"])) and not os.path.lexists(doc["source"]))
            final, frames, report = _delivered(row)
            _check(report["final_identity"] == final.identity != doc["original_identity"]
                   and report["final"] == str(final.path) and _DIGEST.fullmatch(report["sha256"]))
            names = {p.name for p in folder.iterdir()}
            if names == {"owner.json"}:
                targets = (owner,)
            else:
                _check(names == {"owner.json", "picture.hevc", "picture.json"})
                targets = _pair(folder, "picture", frames) + (owner,)
            yield _Entry("legacy", row["id"], targets, (final, registration), (folder,))


def _sessions(state):
    home = sessions.directory(state)
    if not home.is_dir() or not _plain_dir(home):
        return
    for path in home.glob("*.json"):
        with suppress(*_UNSAFE):
            _check(_TOKEN.fullmatch(path.stem))
            # An exporter keeps this ticket locked through normal teardown.
            with pc._pin(path, True):
                pass
            ticket = _File.metadata(path)
            doc = ticket.json()
            folder = Path(doc["folder"])
            kind = doc["kind"]
            _check(doc["version"] == 1 and doc["token"] == path.stem and _plain_dir(folder))
            _check(re.fullmatch(re.escape(sessions.PREFIX[kind]) + "[a-z0-9_]{8}", folder.name))
            info = folder.stat()
            _check(info.st_ino and (info.st_dev, info.st_ino) == (doc["volume"], doc["node"]))
            marker = _File.metadata(folder / ".lf-session")
            _check(marker.data == path.stem.encode())
            names = {f.name for f in folder.iterdir()} - {marker.path.name}
            targets = tuple(_File(folder / name, _stamp(folder / name))
                            for name in sessions.FILES[kind] if name in names)
            if len(targets) == len(names):
                yield _Entry(kind, None, targets + (marker, ticket), (), (folder,))
            elif targets:
                # Leave unrecognised files and their ownership evidence alone.
                yield _Entry(kind, None, targets, (marker, ticket))


def _state(state_path):
    from library_runner import default_state_path
    path = Path(state_path or default_state_path()).absolute()
    _check(_absolute(path))
    return path


@contextmanager
def _database(path, write=False):
    if not os.path.lexists(path):
        yield None
        return
    _stamp(path)
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=.3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db  # No queue writes. Closing rolls back the short dispatch exclusion.


def _entries(path, db, *, only_job=None, jobs=True, scratch=True):
    seen = set()
    reserved = {path}
    busy = set()
    legacy = {}
    rows = []
    if db is not None:
        for row in db.execute("SELECT id,source,destination,state,workspace,item FROM jobs"):
            reserved.update((Path(row["source"]), Path(row["destination"])))
            if row["state"] != "completed" and row["workspace"]:
                busy.add(Path(row["workspace"]))
            with suppress(*_UNSAFE):
                key = json.loads(row["item"]).get("legacy_key")
                if isinstance(key, str):
                    legacy[key] = row["id"] if key not in legacy else None
        if jobs:
            sql = "SELECT * FROM jobs WHERE state='completed' AND output_id IS NOT NULL AND result IS NOT NULL"
            rows = db.execute(sql + (" AND id=?" if only_job is not None else ""),
                              () if only_job is None else (only_job,))
    def generate():
        if scratch:
            yield from _sessions(path)
        roots = {}
        if jobs and legacy:
            for root, registration in _registered(path):
                # Only the immediate, registered cache child names can match a job.
                # A large or offline media collection is never recursively scanned.
                with suppress(*_UNSAFE):
                    for name in os.listdir(root):
                        if name in legacy:
                            roots.setdefault(name, []).append((root, registration))
        for row in rows:
            with suppress(*_UNSAFE):
                if row["workspace"]:
                    yield from _native(path, row)
                elif roots:
                    key = json.loads(row["item"]).get("legacy_key")
                    if isinstance(key, str) and legacy.get(key) == row["id"]:
                        for root, registration in roots.get(key, ()):
                            yield from _legacy(row, root, registration, key)
    for candidate in generate():
        targets = {f.path for f in candidate.targets}
        if (not reserved.isdisjoint(targets) or not seen.isdisjoint(targets)
                or any(f.is_relative_to(w) for w in busy for f in targets)):
            continue
        seen.update(targets)
        yield candidate


def scan(state_path=None):
    """List sizes and opaque selection IDs; do not create a queue, claim or resume."""
    path = _state(state_path)
    with _database(path) as db:
        return [entry.public(path) for entry in _entries(path, db)]


def clean(items, state_path=None):
    """Only IDs are accepted from the preview. Never trust a caller-supplied path."""
    path = _state(state_path)
    wanted = {item["id"] if isinstance(item, dict) else item for item in items}
    if not all(isinstance(key, str) and _DIGEST.fullmatch(key) for key in wanted):
        raise ValueError("Invalid cache selection")
    report = dict(removed=0, files=0, bytes=0, skipped=len(wanted))
    if not wanted:
        return report
    # Build the candidate list without a write lock. Re-bind each selected
    # job in a short transaction, without scanning disks under that lock.
    try:
        current = scan(path)
    except sqlite3.OperationalError:
        return report
    for item in current:
        if item["id"] not in wanted:
            continue
        jid = item["job_id"]
        with suppress(*_UNSAFE, sqlite3.OperationalError):
            with _database(path, write=True) as db:
                for entry in _entries(path, db, only_job=jid, jobs=jid is not None, scratch=jid is None):
                    if entry.public(path)["id"] == item["id"]:
                        entry.remove()
                        report["removed"] += 1
                        report["files"] += item["files"]
                        report["bytes"] += item["bytes"]
                        report["skipped"] -= 1
                        break
    return report
