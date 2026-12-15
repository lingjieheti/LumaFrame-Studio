"""Persistent, single-worker media-library exports. Only verified P7 MEL leaves staging."""

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

from export_progress import ExportProgress, ProgressFeed, work_fields
import disk_reserve
from disk_reserve import LowSpace
from media_io import stream_sha256
from library_source import bind_source, file_identity as _id


GiB = 1024 ** 3
_LOCK_RETRY_DELAYS = (2, 10)


def default_state_path():
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return root / "LumaFrame Studio" / "Library" / "queue.sqlite3"


def _same(path, identity):
    try:
        return bool(identity) and _id(path) == identity
    except OSError:
        return False


def _json(value):
    return json.dumps(value, ensure_ascii=False)


@contextmanager
def _worker_lock(path, wait=0):
    with path.with_suffix(path.suffix + ".lock").open("a+b") as stream:
        stream.seek(0)
        deadline = time.monotonic() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(.03)
        yield True  # Closing the descriptor releases the OS lock, including on a crash.


class LibraryQueue:
    def __init__(self, state_path=None, *, timeout=10):
        self.path = Path(state_path or default_state_path()).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db(timeout=timeout) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs(
                    id INTEGER PRIMARY KEY, source TEXT NOT NULL, destination TEXT NOT NULL,
                    item TEXT NOT NULL, state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
                    attempts INTEGER NOT NULL DEFAULT 0, workspace TEXT, source_id TEXT,
                    output_id TEXT, result TEXT, progress TEXT, updated REAL NOT NULL,
                    UNIQUE(source,destination));
                CREATE TABLE IF NOT EXISTS control(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), paused INTEGER NOT NULL,
                    space TEXT, started REAL);
                INSERT OR IGNORE INTO control VALUES(1,0,NULL,NULL);
                CREATE TABLE IF NOT EXISTS source_cleanup(
                    job_id INTEGER PRIMARY KEY, source TEXT NOT NULL, destination TEXT NOT NULL,
                    source_id TEXT NOT NULL, output_id TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS cleanup_log(
                    job_id INTEGER PRIMARY KEY, state TEXT NOT NULL, message TEXT NOT NULL, updated REAL NOT NULL);
            """)

    @contextmanager
    def _db(self, *, timeout=10):
        with closing(sqlite3.connect(self.path, timeout=timeout)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def is_completed(self, source, destination):
        src, dest = (str(Path(p).resolve()) for p in (source, destination))
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs WHERE source=? AND destination=?", (src, dest)).fetchone()
            if row and row["state"] == "completed" and not Path(src).exists():
                cleaned = db.execute("SELECT 1 FROM source_cleanup WHERE job_id=? AND source_id=? "
                                     "AND output_id=? AND state IN ('removed','absent_after_intent')",
                                     (row["id"],row["source_id"],row["output_id"])).fetchone()
                if cleaned:
                    return _same(dest,json.loads(row["output_id"]))
        return self._valid(row)

    @staticmethod
    def _valid(row):
        return bool(row and row["state"] in ("kept", "completed")
                    and _same(row["source"], json.loads(row["source_id"] or "null"))
                    and (row["state"] == "kept" or _same(row["destination"], json.loads(row["output_id"] or "null"))))

    def enqueue(self, items):
        count = 0
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for original in items:
                item = dict(original)
                item.pop("_metadata_only",None)
                item.pop("cleanup_source_identity",None)
                src = str(Path(item["source"]).resolve())
                dest = str(Path(item.get("destination") or item["output"]).resolve())
                item.update(source=src, destination=dest)
                old = db.execute("SELECT * FROM jobs WHERE source=? AND destination=?", (src, dest)).fetchone()
                if old:
                    prior = json.loads(old["item"])
                    item["allow_source_cleanup"] = prior.get("allow_source_cleanup") is True
                    item["auto_cleanup_source"] = prior.get("auto_cleanup_source") is True
                    item["cleanup_source_identity"] = prior.get("cleanup_source_identity")
                    if prior.get("_metadata_only"):
                        item["_metadata_only"] = True
                elif item.get("allow_source_cleanup") is True and Path(src).is_file():
                    item["cleanup_source_identity"] = _id(src)
                if old and old["state"] not in ("completed", "kept"):
                    if old["state"] != "running":
                        db.execute("UPDATE jobs SET item=? WHERE id=?", (_json(item),old["id"]))
                    continue
                if self._valid(old):
                    refresh_output = old["state"] == "completed" and item.get("status") == "completed"
                    refresh_original = old["state"] == "kept" and item.get("status","pending") in ("pending","completed")
                    if refresh_output or refresh_original:
                        item["_metadata_only"] = True
                        db.execute("UPDATE jobs SET state='pending',item=?,progress=NULL,error='',updated=? WHERE id=?",
                                   (_json(item),time.time(),old["id"]))
                        count += 1
                    continue
                status = item.get("status", "pending")
                state, reason = "pending", ""
                if src == dest or Path(src) == Path(dest):
                    state, reason = "review", "输出路径与原片相同"
                elif status in ("conflict", "exists") or item.get("action") == "review" or Path(dest).exists():
                    state, reason = "review", item.get("reason") or "输出已存在或片库条目需要复核"
                elif status == "completed":
                    state, reason = "review", "缺少与当前文件匹配的验收记录"
                if old:
                    db.execute("UPDATE jobs SET item=?,state=?,error=?,workspace=NULL,source_id=NULL,"
                               "output_id=NULL,result=NULL,progress=NULL,updated=? WHERE id=?",
                               (_json(item), state, reason, time.time(), old["id"]))
                else:
                    db.execute("INSERT INTO jobs(source,destination,item,state,error,updated) VALUES(?,?,?,?,?,?)",
                               (src, dest, _json(item), state, reason, time.time()))
                count += 1
        return count

    def pause(self):
        with self._db() as db:
            db.execute("UPDATE control SET paused=1")

    def resume(self):
        with self._db() as db:
            # Imported queues recheck their local write budget on every claim.
            # Resume may follow an explicit reduction of an older reserve.
            db.execute("""UPDATE control SET paused=0,
                          space=CASE WHEN json_extract(space,'$.reserve1915')=1 THEN NULL ELSE space END""")

    def retry_failed(self, ids=None):
        sql = "UPDATE jobs SET state='pending', error='',progress=NULL,updated=? WHERE state IN ('failed','review')"
        params = [time.time()]
        if ids is not None:
            ids = list(ids)
            if not ids:
                return 0
            sql += " AND id IN (" + ",".join("?" for _ in ids) + ")"
            params.extend(ids)
        with self._db() as db:
            return db.execute(sql, params).rowcount

    def cleanup_preview(self, job_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return dict(id=job_id,eligible=False,reason="片库条目不存在",source="",destination="")
            reason = _cleanup_reason(db,row)
        return dict(id=job_id, eligible=not reason, reason=reason,source=row["source"],destination=row["destination"])

    def cleanup_source(self, job_id, source, destination, *, confirm_permanent=False):
        if confirm_permanent is not True:
            raise ValueError("需要明确确认永久删除选中条目的原片")
        return _cleanup_source(self,job_id,str(source),str(destination))

    def snapshot(self, *, timeout=10):
        """Interactive views can bound their read wait independently of worker writes."""
        with self._db(timeout=timeout) as db:
            db.execute("BEGIN")
            control = db.execute("SELECT * FROM control").fetchone()
            rows = db.execute("SELECT id,source,destination,item,state,error,attempts,progress,updated,"
                              "COALESCE((SELECT state FROM source_cleanup WHERE job_id=id AND state='removed'),"
                              "(SELECT state FROM cleanup_log WHERE job_id=id),"
                              "(SELECT state FROM source_cleanup WHERE job_id=id)) AS cleanup,"
                              "(SELECT message FROM cleanup_log WHERE job_id=id) AS cleanup_message,"
                              "json_extract(result,'$.metadata.warnings') AS warnings FROM jobs").fetchall()
        with _worker_lock(self.path) as available:
            running = not available
        now = time.time()
        jobs = []
        order = {"running": 0, "pending": 1}
        for row in sorted(rows, key=lambda r: (order.get(r["state"], 2), _rank(r))):
            item = json.loads(row["item"])
            item.update({key: row[key] for key in ("id","source","destination","state","error","attempts","updated")})
            progress = json.loads(row["progress"] or "{}")
            if not running or row["state"] != "running" or now - row["updated"] > 25:
                progress.update(units_per_second=None, remaining_seconds=None, stage_remaining_seconds=None)
            item["progress"] = progress
            item["warnings"] = json.loads(row["warnings"] or "[]")
            item["source_cleanup"] = row["cleanup"]
            item["cleanup_message"] = row["cleanup_message"]
            if row["state"] == "kept":
                item["effective_path"] = row["source"]
            jobs.append(item)
        space = json.loads(control["space"] or "{}")
        reason = "已请求暂停，当前任务完成后停止派发" if control["paused"] else "输出磁盘空间不足" if space else ""
        return dict(jobs=jobs, paused=bool(control["paused"] or space), reason=reason,
                    running=running, space=space, manual_pause=bool(control["paused"]),
                    worker_started=control["started"] if running else None)

    def _set(self, job_id, **values):
        values["updated"] = time.time()
        with self._db() as db:
            db.execute("UPDATE jobs SET " + ",".join(k+"=?" for k in values) + " WHERE id=?",
                       (*values.values(), job_id))

    def _try_progress(self, job_id, progress):
        """Skip only a contended telemetry write. Receipts use the normal transaction."""
        try:
            with self._db(timeout=0.05) as db:
                db.execute("UPDATE jobs SET progress=?,updated=? WHERE id=? AND state='running'",
                           (_json(progress), time.time(), job_id))
        except sqlite3.OperationalError as exc:
            # SQLite's extended result codes retain the primary code in the low byte.
            if getattr(exc, "sqlite_errorcode", 0) & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return False
            raise
        return True

class Review(ValueError):
    """A source or destination requires a user decision."""


def _check_space(path, need):
    disk_reserve.check(path, need)


def _admit(queue, row, folder, work):
    _check_space(folder, work)
    if not disk_reserve.get_gib(folder):
        return
    with queue._db() as db:
        others = db.execute("SELECT destination FROM jobs WHERE state='running' AND id!=?",
                            (row["id"],)).fetchall()
    # The queue can overlap authoring with one previous job's assembly.
    # Reserve a slot only for jobs writing to this same volume.
    root = disk_reserve.volume(folder)
    slots = 1 + sum(disk_reserve.volume(other[0]) == root for other in others)
    disk_reserve.check(folder, work, slots=slots)


def _dynamic_label(value):
    value = value.lower()
    if "dolby vision" in value or "dovi " in value:
        return "Dolby Vision"
    if any(key in value for key in ("hdr10+", "smpte2094-40", "smpte 2094-40")):
        return "HDR10+"
    return ""


def _plan(source, item, progress, cancel):
    import engine
    from encode_policy import recommended_mode

    run = engine._Runner(cancel)
    data = engine._probe(source, run)
    try:
        video = engine._video(data)
    except ValueError as exc:
        raise Review(str(exc)) from exc
    width, height = video["width"], video["height"]
    native = (3840 <= width <= 4096 and 0 < height <= 2160) or (height == 2160 and 0 < width <= 3840)
    if native:
        relevant = [video] + [s for s in data["streams"] if s["index"] == data.get("_p7_el")]
        for stream in relevant:
            for sd in stream.get("side_data_list", []):
                label = "Dolby Vision" if sd.get("dv_profile") else _dynamic_label(sd.get("side_data_type", ""))
                if label:
                    return dict(keep=True, reason="原片已是 4K " + label)
        # Check an initial frame group cheaply. For H.26x, scan the remaining
        # possibility with the MEL author's whole-stream NAL filter (no decode).
        codec = video.get("codec_name")
        if codec in ("h264","hevc","av1","vp9") or video.get("color_transfer") == "smpte2084":
            class Found(Exception):
                pass
            size = source.stat().st_size
            def frame(line):
                label = _dynamic_label(line)
                if label:
                    raise Found(label)
                # ffprobe compact output includes a packet position for every decoded picture.
                for field in line.split("|"):
                    if field.startswith("pkt_pos=") and field[8:].isdigit():
                        progress.stage("probe_dynamic", int(field[8:]), size, "bytes")
                        break
                progress(0, "核验 4K 原片动态元数据")
            try:
                sample = ["-read_intervals","%+#32"] if codec in ("h264","hevc") else []
                run([engine._tool("ffprobe"), "-v", "error", "-threads", "2", *sample, "-select_streams", str(video["index"]),
                     "-show_frames", "-show_entries", "frame=pkt_pos:frame_side_data=side_data_type",
                     "-of", "compact", source], frame, collect=False)
            except Found as detected:
                return dict(keep=True, reason="原片已是 4K " + str(detected))
            if sample:
                from mel.base import dynamic_metadata
                progress(0,"核验完整视频动态元数据")
                dv, plus = dynamic_metadata(source,video,cancel)
                if dv or plus:
                    return dict(keep=True, reason="原片已是 4K " + ("Dolby Vision" if dv else "HDR10+"))
    # The MEL base author carries HDR10+ through and checks every NAL; the
    # single-file static HDR exporter would reject such sub-4K sources.
    info = engine._describe(source, data)
    if not info.get("supported"):
        raise Review(info.get("reason") or "当前引擎无法可靠处理此片源")
    target = "preserve" if info["source_type"] == "dv" else "newdv"
    mapping = item.get("sdr_mapping") or "expand"
    mode = item.get("mode")
    if mode == "sdr_live":
        mode = None
    if (item.get("live_action_sdr") is True and info["source_type"] == "sdr"
            and info.get("can_sdr_live") and mapping == "expand"):
        mode = "sdr_live"
    return dict(target=target, mode=mode or recommended_mode(info, target),
                sdr_mapping=mapping, speed=item.get("speed") or "quality")


class _Progress:
    def __init__(self, queue, job_id):
        self.queue, self.job_id = queue, job_id
        self.start = time.monotonic()
        self.last_write = self.start - 10
        self.last_stage = None
        self.tracker = ExportProgress()
        self.feed = ProgressFeed(self.update)

    def update(self, percent, message, work, now):
        self.tracker.update(percent, work, now)
        stage = (message, work.key if work else None)
        if stage == self.last_stage and now - self.last_write < 1:
            return
        rate, stage_eta, eta = self.tracker.estimates(now)
        saved = self.queue._try_progress(self.job_id, dict(state="running", stage=message,
                        **work_fields(work), percent=self.tracker.percent, units_per_second=rate,
                        remaining_seconds=eta, stage_remaining_seconds=stage_eta,
                        elapsed_seconds=int(now-self.start)))
        if saved:
            self.last_stage, self.last_write = stage, now


def _workspace(queue, row, dest):
    existing = row["workspace"]
    if existing:
        folder = Path(existing)
        owner = folder / "owner.json"
        if (folder.parent != dest.parent or not folder.name.startswith(".lumaframe-queue-")
                or folder.resolve() != folder or not folder.is_dir()
                or not owner.is_file() or owner.is_symlink()
                or owner.read_bytes() != _json([str(queue.path),row["id"]]).encode()):
            raise Review("原有断点的归属无法核实")
        return folder
    folder = Path(tempfile.mkdtemp(prefix=".lumaframe-queue-", dir=dest.parent))
    (folder/"owner.json").write_bytes(_json([str(queue.path),row["id"]]).encode())
    queue._set(row["id"], workspace=str(folder))
    return folder


def _publish(staged, dest):
    if os.name == "nt":
        os.rename(staged, dest)  # Windows refuses to replace an existing target.
    else:
        os.link(staged, dest)
        staged.unlink()


def _metadata(item, *, kept=False):
    try:
        from library_metadata import organize_metadata
        return organize_metadata(item, verified=True, kept=kept)
    except Exception as exc:
        return {"warnings": [str(exc) or type(exc).__name__]}


def _hash_file(stream, size, progress=None):
    def notify(done):
        progress.stage("cleanup_source_hash",done,size,"bytes")
        progress(0,"核验本次允许清理的片源 SHA-256")
    return stream_sha256(stream, on_bytes=notify if progress is not None else None)


def _finish(queue, row, folder, staged, source_identity, output_identity, result):
    dest = Path(row["destination"])
    if dest.resolve() != dest:
        raise Review("发布时目标位置已重定向")
    if not _same(row["source"], source_identity):
        raise Review("片源已变更，无法接受已有导出")
    if not _same(dest, output_identity):
        if dest.exists():
            raise Review("目标位置已有其他文件")
        if not _same(staged, output_identity):
            raise Review("无法找到与验收记录一致的成片")
        # Staging and publication share a volume: no second video copy.
        # The existing proof permits a retry without invoking the renderer.
        disk_reserve.check(dest.parent, disk_reserve.TAIL, configured_only=True)
        _publish(staged, dest)
    if not _same(dest, output_identity):
        raise Review("成片发布后文件身份不符")
    report = dict(result, destination=str(dest), path=str(dest))
    report["metadata"] = _metadata(json.loads(row["item"]))
    # Also reached on receipt recovery. Never attach a sidecar to a private staging name.
    from soft_subtitles import after_export
    queue._try_progress(row["id"], dict(state="running", percent=99, stage="生成并校验柔光字幕"))
    after_export(report, row["source"])
    progress = dict(state="completed", percent=100, stage="成片已校验")
    queue._set(row["id"], state="completed", result=_json(report), error="", progress=_json(progress))
    # Only remove empty directories and our two known private files after successful delivery.
    try:
        if _same(staged, output_identity):
            staged.unlink()
        layer_dir = folder / "layers"
        if layer_dir.is_dir() and layer_dir.resolve() == layer_dir:
            layer_dir.rmdir()
        # Incomplete final files from earlier attempts are left for inspection.
        # Keep the ownership receipt alongside any remaining private data.
        if any(p.name != "owner.json" for p in folder.iterdir()):
            return
        (folder/"owner.json").unlink(missing_ok=True)
        folder.rmdir()
    except OSError:
        pass


def _render(source, dest, mode, progress, cancel, **kwargs):
    from library_mel import render
    return render(source, dest, mode, progress, cancel, **kwargs)


@contextmanager
def _disk_guard(path, cancel):
    """Stop a child between engine polls while its output volume still has headroom."""
    stopped = threading.Event()
    low = []
    def monitor():
        while not stopped.wait(1):
            try:
                _check_space(path, GiB)
            except LowSpace as exc:
                low.append(exc)
                cancel.set()
                return
            except (OSError, ValueError) as exc:
                low.append(exc)
                cancel.set()
                return
    monitor_thread = threading.Thread(target=monitor, daemon=True)
    monitor_thread.start()
    try:
        yield
    except Exception as exc:
        if low:
            # Cleanup can release many GiB of unfinished scratch data. Do not
            # mistake those same bytes for new headroom and loop on this stage.
            if isinstance(low[0], LowSpace):
                failure = low[0].details
                try:
                    recovered = shutil.disk_usage(path).free
                except OSError:
                    recovered = failure["free_bytes"]
                failure["required_bytes"] = max(failure["required_bytes"], recovered + GiB)
                failure["work_bytes"] = failure["required_bytes"] - failure["reserve_bytes"]
                failure["free_bytes"] = recovered
            raise low[0] from exc
        raise
    finally:
        stopped.set()
        monitor_thread.join()


class _RetryLock(Exception):
    def __init__(self, identity):
        self.identity = identity


@contextmanager
def _retryable_io(row, identity, cancel, staged=None):
    """Only re-enter source inspection or private rendering, never publication or cleanup."""
    try:
        yield
    except OSError as exc:
        # Do not mistake an ACL error, or a lock masking another error during
        # unwinding, for a transient Windows sharing/byte-range lock.
        if (getattr(exc, "winerror", None) not in (32, 33) or cancel.is_set()
                or exc.__cause__ is not None or exc.__context__ is not None
                or _nospace(exc) or row["attempts"] >= len(_LOCK_RETRY_DELAYS)):
            raise
        if not _same(row["source"], identity):
            raise Review("片源已变更或无法核实，已停止自动重试") from exc
        # lstat also detects dangling links. An inaccessible path is not
        # evidence of absence. Never redo a render that left an output.
        for path in (Path(row["destination"]), staged):
            if path is not None:
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                raise Review("已存在输出，已停止自动重试") from exc
        raise _RetryLock(identity) from exc


def _process(queue, row, planner, render, picture_ready):
    source, dest = Path(row["source"]), Path(row["destination"])
    if source == dest or dest.resolve() != dest or source.resolve() == dest.resolve():
        raise Review("输出路径与原片相同或已重定向")
    if not source.is_file():
        raise Review("找不到片源")
    item = json.loads(row["item"])
    if item.pop("_metadata_only",False):
        report = json.loads(row["result"])
        kept = report.get("keep") is True and row["output_id"] is None
        if (not _same(source,json.loads(row["source_id"] or "null"))
                or (not kept and not _same(dest,json.loads(row["output_id"] or "null")))):
            raise Review("已验收成片或片源的身份发生变化")
        picture_ready()
        queue._try_progress(row["id"], dict(state="running", stage="整理已验收成片的媒体资料"))
        report["metadata"] = _metadata(item,kept=kept)
        queue._set(row["id"],state="kept" if kept else "completed",item=_json(item),result=_json(report),
                   progress=_json(dict(state="completed",stage=report["reason"] if kept else "已复核成片并整理媒体资料",percent=100)))
        return
    if row["result"] and row["output_id"]:
        folder = _workspace(queue, row, dest)
        proof = json.loads(row["result"])
        attempt = int(proof.pop("_queue_attempt",0))
        staged = folder / (f"verified-{attempt}.mkv" if attempt else "verified.mkv")
        _finish(queue, row, folder, staged, json.loads(row["source_id"]), json.loads(row["output_id"]), proof)
        return
    if dest.exists() or dest.is_symlink() or dest.suffix.lower() != ".mkv":
        raise Review("目标位置已有文件或不是 MKV 输出路径")
    with queue._db() as db:
        conflict = db.execute("SELECT id FROM jobs WHERE (destination=? AND id!=?) OR source=? LIMIT 1",
                              (str(dest),row["id"],str(dest))).fetchone()
    if conflict:
        raise Review("输出位置与其他片库条目冲突")
    if item.get("status") == "conflict":
        raise Review(item.get("reason") or "扫描发现冲突，请调整输出位置")
    source, identity = bind_source(item, source, capture_file=True)
    if row["source_id"] and identity != json.loads(row["source_id"]):
        raise Review("片源已变更，无法复用此前的工作目录")
    telemetry = _Progress(queue, row["id"])
    cancel = threading.Event()
    telemetry.feed(0,"检查片源与轨道")
    with _retryable_io(row, identity, cancel):
        plan = planner(source, item, telemetry.feed, cancel)
    if plan.get("keep"):
        if not _same(source, identity):
            raise Review("核验期间片源已变更")
        picture_ready()
        plan["metadata"] = _metadata(item,kept=True)
        queue._set(row["id"], state="kept", error="", source_id=_json(identity),
                   result=_json(plan), progress=_json(dict(state="completed",stage=plan["reason"],percent=100)))
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    # A preflight floor, not an estimate of final bitrate or of the full working set.
    # Existing MEL checkpoints live on this same volume and can be reused after a pause.
    _admit(queue, row, dest.parent, max(2 * GiB, min(identity[2], 8 * GiB)))
    folder = _workspace(queue, row, dest)
    attempt = row["attempts"] + 1
    staged = folder / f"verified-{attempt}.mkv"
    if staged.exists():
        raise Review("断点中有未登记的输出，需复核后再发布")
    queue._set(row["id"], source_id=_json(identity))
    source_hash = None
    with _retryable_io(row, identity, cancel, staged):
        if item.get("allow_source_cleanup") is True and item.get("cleanup_source_identity") == identity:
            with source.open("rb") as original:
                source_hash = _hash_file(original,identity[2],telemetry.feed)
        with _disk_guard(dest.parent, cancel):
            result = render(source, staged, plan["mode"], telemetry.feed, cancel, target=plan["target"],
                            sdr_mapping=plan["sdr_mapping"], speed=plan["speed"], workspace=folder/"layers",
                            picture_ready=picture_ready)
    if (not result or result.get("verified") is not True or result.get("output_dv_profile") != 7
            or str(result.get("enhancement_layer","")).upper() != "MEL" or not staged.is_file()
            or staged.is_symlink() or staged.stat().st_size == 0):
        raise Review("未取得经核验的 Dolby Vision Profile 7 MEL 成片")
    if source_hash:
        result = dict(result,cleanup_source_sha256=source_hash)
    oid = _id(staged)
    queue._set(row["id"], result=_json(dict(result,_queue_attempt=attempt)), output_id=_json(oid))
    _finish(queue, row, folder, staged, identity, oid, result)


def _nospace(exc):
    return (getattr(exc,"errno",None) == errno.ENOSPC or getattr(exc,"winerror",None) in (39,112)
            or any(text in str(exc).lower() for text in ("no space left", "disk full", "磁盘空间不足", "not enough space on the disk")))


def _rank(row):
    item = json.loads(row["item"])
    film = item.get("kind","movie") == "movie"
    return (not film, int(item.get("series_length") or 0), str(item.get("series") or item.get("title") or "").casefold(),
            int(item.get("season") or 0), item.get("episodes") or [], row["id"])


def _run_one(queue, row, planner, render, release):
    try:
        _process(queue, row, planner, render, release)
    except _RetryLock as exc:
        # _claim returns the pre-increment row. Use the persisted attempts
        # as a hard cap even across pauses, crashes and worker restarts.
        attempt = row["attempts"]
        retry_at = time.time() + _LOCK_RETRY_DELAYS[attempt]
        stage = f"文件暂被占用，等待自动重试 {attempt+1}/{len(_LOCK_RETRY_DELAYS)}"
        queue._set(row["id"], state="pending", source_id=_json(exc.identity), error=str(exc.__cause__),
                   progress=_json(dict(state="pending", stage=stage, retry_at=retry_at)))
        return None
    except Exception as exc:
        if isinstance(exc, LowSpace) or _nospace(exc):
            if isinstance(exc, LowSpace):
                space = exc.details
            else:
                path = Path(row["destination"]).parent
                free = shutil.disk_usage(path).free
                reserve = disk_reserve.get_gib(path) * GiB
                space = LowSpace(path, free, max(free, reserve) + 2 * GiB, reserve=reserve).details
            with queue._db() as db:
                db.execute("BEGIN IMMEDIATE")
                previous = json.loads(db.execute("SELECT space FROM control").fetchone()[0] or "{}")
                if previous.get("path") == space["path"] and previous["required_bytes"] > space["required_bytes"]:
                    space = previous
                db.execute("UPDATE control SET space=?", (_json(space),))
                db.execute("UPDATE jobs SET state='pending',error=?,progress=NULL,updated=? WHERE id=?",
                           (str(exc), time.time(), row["id"]))
            return "space"
        state = "review" if isinstance(exc, (ValueError, FileExistsError)) else "failed"
        queue._set(row["id"], state=state, error=str(exc) or type(exc).__name__, progress=None)
        return None
    _auto_cleanup(queue,row["id"])
    return None


def _claim(queue):
    with queue._db() as db:
        db.execute("BEGIN IMMEDIATE")
        locked = db.execute("SELECT paused OR space IS NOT NULL FROM control").fetchone()[0]
        if locked:
            return None, None
        rows = db.execute("SELECT *, COALESCE(json_extract(progress,'$.retry_at'),0) AS retry_at "
                          "FROM jobs WHERE state='pending'").fetchall()
        if not rows:
            return None, None
        now = time.time()
        row = min((r for r in rows if r["retry_at"] <= now), key=_rank, default=None)
        if row is None:
            return None, min(r["retry_at"] for r in rows) - now
        db.execute("UPDATE jobs SET state='running',error='',progress=NULL,attempts=attempts+1,updated=? WHERE id=?",
                   (time.time(), row["id"]))
        return row, None


def _drain(queue, pool, planner, render, wait_for_space):
    active = {}
    wake = threading.Event()
    stop_after_space = False
    while True:
        wake.clear()
        for future in list(active):
            if future.done():
                if future.result() == "space" and not wait_for_space:
                    stop_after_space = True
                del active[future]
        if stop_after_space:
            return 0  # The executor waits for any already-running job.
        with queue._db() as db:
            control = db.execute("SELECT * FROM control").fetchone()
        if control["paused"]:
            if active:
                wake.wait(2)
                continue
            return 0
        blocked = json.loads(control["space"] or "{}")
        if blocked:
            try:
                observed = disk_reserve.refresh(blocked, running=bool(active))
            except (OSError, ValueError):
                observed = dict(blocked, free_bytes=0)
            if observed["free_bytes"] < observed["required_bytes"]:
                if not wait_for_space:
                    return 0
                if observed != blocked:
                    # The condition keeps an observation from replacing a newer failure.
                    with queue._db() as db:
                        db.execute("UPDATE control SET space=? WHERE space=?",
                                   (_json(observed), control["space"]))
                wake.wait(5)
                continue
            with queue._db() as db:
                db.execute("UPDATE control SET space=NULL WHERE space=?", (control["space"],))
        # A newly claimed item owns the picture stage, including inspection and
        # checkpoint validation, until its own author explicitly releases it.
        if len(active) < 2 and all(gate.is_set() for gate in active.values()):
            row, delay = _claim(queue)
            if row is not None:
                released = threading.Event()
                def release(gate=released):
                    gate.set()
                    wake.set()
                future = pool.submit(_run_one, queue, row, planner, render, release)
                active[future] = released
                future.add_done_callback(lambda _: wake.set())
                continue
            if delay is not None:
                # Release both the database and picture slot during backoff.
                wake.wait(min(delay, 2))
                continue
            if not active:
                return 0
        wake.wait(5)


def run_queue(queue, *, planner=_plan, render=_render, wait_for_space=True):
    """One independent worker, at most two jobs and exactly one encoding-stage owner."""
    with _worker_lock(queue.path, wait=.4) as acquired:
        if not acquired:
            return 0
        with queue._db() as db:
            db.execute("UPDATE control SET started=?", (time.time(),))
            db.execute("UPDATE jobs SET state='pending',progress=NULL WHERE state='running'")
            overdue = db.execute("SELECT id FROM jobs WHERE state='completed' AND "
                                 "json_extract(item,'$.allow_source_cleanup')=1 AND json_extract(item,'$.auto_cleanup_source')=1 "
                                 "AND NOT EXISTS(SELECT 1 FROM source_cleanup WHERE job_id=id AND state='removed') "
                                 "AND NOT EXISTS(SELECT 1 FROM cleanup_log WHERE job_id=id AND state='held')").fetchall()
        for job in overdue:
            with queue._db() as db:
                if db.execute("SELECT paused FROM control").fetchone()[0]:
                    break
            _auto_cleanup(queue,job["id"])
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="library-export") as pool:
            return _drain(queue, pool, planner, render, wait_for_space)


def _cleanup_reason(db, row):
    item = json.loads(row["item"])
    source, dest = Path(row["source"]), Path(row["destination"])
    if os.name != "nt" or item.get("allow_source_cleanup") is not True:
        return "此条目未启用手动原片清理"
    if row["state"] != "completed":
        return "只可清理已完成并验收的单个视频"
    receipt = json.loads(row["result"] or "{}")
    if (receipt.get("verified") is not True or receipt.get("output_dv_profile") != 7 or
            any(len(str(receipt.get(key) or "")) != 64 for key in ("sha256","cleanup_source_sha256")) or
            receipt.get("enhancement_layer") != "MEL" or receipt.get("destination") != str(dest)):
        return "找不到与目标文件匹配的双层杜比验收记录"
    relative = Path(item.get("relative") or "")
    output_relative = relative.with_suffix(".mkv") if relative.name else None
    if item.get("relative_output"):
        try:
            from library_catalog import output_relative as validated_output_relative
            output_relative = Path(validated_output_relative(item))
        except (ValueError,KeyError,TypeError,ImportError):
            return "无法验证标准化的输出目录"
    if (item.get("kind") not in ("movie","episode") or len(item.get("episodes") or []) > 1
            or source.suffix.lower() not in (".mkv",".mp4",".m4v",".mov",".avi",".webm")
            or any(part.upper() in ("BDMV","VIDEO_TS","STREAM") for part in source.parts)
            or relative.is_absolute() or relative.anchor or ".." in relative.parts or not relative.parts
            or len(relative.parts) >= min(len(source.parts),len(dest.parts))
            or source.parts[-len(relative.parts):] != relative.parts
            or output_relative is None or len(output_relative.parts) != len(relative.parts)
            or dest.parts[-len(relative.parts):] != output_relative.parts):
        return "原片属于共享原盘、合并集或未能确认的片库路径"
    if source.is_relative_to(dest.parents[len(relative.parts)-1]):
        return "原片与输出目录没有独立隔离"
    from library_catalog import _EPISODE, _episode_numbers
    match = _EPISODE.search(source.stem)
    if item.get("kind") == "episode":
        if not match or int(match[1]) != item.get("season"):
            return "片源季集标记与本条记录不符"
        numbers, reason = _episode_numbers(source.stem,match)
        if reason or len(numbers) != 1 or numbers != item.get("episodes"):
            return "共享、合并或无法确认集号的原片予以保留"
    elif match:
        return "电影条目带有剧集标记，保留原片"
    if source.resolve() != source or dest.resolve() != dest or source == dest:
        return "源或成片路径已重定向"
    import ctypes
    if ctypes.windll.kernel32.GetDriveTypeW(str(source.anchor)) not in (2,3):
        return "只支持手动清理本机固定盘或移动盘的片库原视频"
    if db.execute("SELECT 1 FROM jobs WHERE id!=? AND (source=? COLLATE NOCASE OR source_id=?) LIMIT 1",
                  (row["id"],str(source),row["source_id"])).fetchone():
        return "其他片库条目共享此原片"
    sid, oid = (json.loads(row[k] or "null") for k in ("source_id","output_id"))
    if (not sid or not oid or item.get("cleanup_source_identity") != sid or sid[:2] == oid[:2] or not sid[1] or not oid[1]
            or not _same(dest,oid) or not _same(source,sid)):
        return "原片或成片已缺失或身份发生变化"
    if source.stat().st_nlink != 1:
        return "原片具有多个硬链接"
    return ""


@contextmanager
def _locked_file(path, *, delete=False):
    """Open the named file without sharing write or delete access; never follow a final reparse point."""
    import ctypes as ct
    from ctypes import wintypes
    import msvcrt
    kernel = ct.WinDLL("kernel32",use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ct.c_void_p,
                       wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    access = 0x80000000 | (0x10000 if delete else 0)  # GENERIC_READ, DELETE
    # Require an exclusive source. The destination may still be open for playback.
    handle = create(str(path),access,0 if delete else 1,None,3,0x00200000,None)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    try:
        st = os.fstat(fd)
        if st.st_file_attributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise ValueError("句柄指向重定向文件")
        yield handle,[st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns],st.st_nlink,fd
    finally:
        os.close(fd)


def _delete_locked(handle):
    import ctypes as ct
    from ctypes import wintypes
    fn = ct.WinDLL("kernel32",use_last_error=True).SetFileInformationByHandle
    fn.argtypes = [wintypes.HANDLE,ct.c_int,ct.c_void_p,wintypes.DWORD]
    flag = ct.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile (BOOLEAN).
    if not fn(handle,4,ct.byref(flag),ct.sizeof(flag)):
        raise ct.WinError(ct.get_last_error())


def _cleanup_source(queue, job_id, source, destination):
    result = dict(removed=False,source=source,destination=destination)
    with queue._db() as db:
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or (row["source"],row["destination"]) != (source,destination):
            return dict(result,reason="确认的两份完整路径与片库记录不符")
        previous = db.execute("SELECT * FROM source_cleanup WHERE job_id=?", (job_id,)).fetchone()
        if (previous and previous["state"] in ("removed","intent","absent_after_intent") and not Path(source).exists()
                and previous["source_id"] == row["source_id"] and previous["output_id"] == row["output_id"]
                and _same(destination,json.loads(row["output_id"]))):
            # A crash after closing the deletion handle and before recording the outcome
            # cannot prove who removed the file. Do not issue another deletion.
            confirmed = previous["state"] == "removed"
            if previous["state"] == "intent":
                db.execute("UPDATE source_cleanup SET state='absent_after_intent',updated=? WHERE job_id=?",
                           (time.time(),job_id))
            return dict(result,removed=confirmed,reason="此前已清理" if confirmed else "上次确认后原片已不存在")
        reason = _cleanup_reason(db,row)
        if reason:
            return dict(result,reason=reason)
    try:
        with _locked_file(destination) as (_, oid, _links, final_fd):
            if oid != json.loads(row["output_id"]):
                return dict(result,reason="打开的成片与验收文件身份不符")
            receipt = json.loads(row["result"])
            with os.fdopen(os.dup(final_fd),"rb") as final_bytes:
                if _hash_file(final_bytes,oid[2]) != receipt["sha256"]:
                    return dict(result,reason="成片 SHA-256 与验收记录不符，保留原片")
            with _locked_file(source,delete=True) as (handle, sid, links, original_fd):
                if sid != json.loads(row["source_id"]) or links != 1:
                    return dict(result,reason="打开的原视频已更换或具有多个硬链接")
                with os.fdopen(os.dup(original_fd),"rb") as original_bytes:
                    if _hash_file(original_bytes,sid[2]) != receipt["cleanup_source_sha256"]:
                        return dict(result,reason="原视频 SHA-256 与本次处理记录不符，保留原片")
                with queue._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
                    if (current["state"] != "completed" or current["result"] != row["result"] or
                            current["source_id"] != row["source_id"] or current["output_id"] != row["output_id"] or
                            db.execute("SELECT 1 FROM jobs WHERE id!=? AND (source=? COLLATE NOCASE OR source_id=?)",
                                       (job_id,source,row["source_id"])).fetchone()):
                        return dict(result,reason="确认期间条目或共用关系发生变化")
                    db.execute("INSERT OR REPLACE INTO source_cleanup VALUES(?,?,?,?,?,?,?)",
                               (job_id,source,destination,row["source_id"],row["output_id"],"intent",time.time()))
                # The durable intent precedes the only destructive instruction. Both exact
                # file handles remain protected against rename/replacement until it succeeds.
                with queue._db() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("SELECT 1 FROM jobs WHERE id!=? AND (source=? COLLATE NOCASE OR source_id=?)",
                                  (job_id,source,row["source_id"])).fetchone():
                        return dict(result,reason="片源已被其他条目引用")
                    _delete_locked(handle)
            with queue._db() as db:
                db.execute("UPDATE source_cleanup SET state='removed',updated=? WHERE job_id=?",(time.time(),job_id))
            return dict(result,removed=True,reason="已清理选中原片")
    except (OSError,ValueError) as exc:
        return dict(result,reason=str(exc))


def _auto_cleanup(queue, job_id):
    """Only a durable per-item opt-in authorizes cleanup after a verified delivery."""
    try:
        with queue._db() as db:
            row = db.execute("SELECT source,destination,item FROM jobs WHERE id=? AND state='completed'",
                             (job_id,)).fetchone()
        if not row:
            return
        item = json.loads(row["item"])
        if item.get("allow_source_cleanup") is not True or item.get("auto_cleanup_source") is not True:
            return
        with queue._db() as db:
            db.execute("INSERT OR REPLACE INTO cleanup_log VALUES(?,?,?,?)",
                       (job_id,"checking","正在核验已授权清理的原片与成片",time.time()))
        outcome = _cleanup_source(queue,job_id,row["source"],row["destination"])
        state, message = ("removed" if outcome["removed"] else "held"), outcome["reason"]
    except Exception as exc:
        state, message = "held", str(exc)
    try:
        with queue._db() as db:
            db.execute("INSERT OR REPLACE INTO cleanup_log VALUES(?,?,?,?)",(job_id,state,message,time.time()))
    except sqlite3.Error:
        pass  # The verified delivery and durable pre-delete intent remain authoritative.


def start_background(state_path=None):
    queue = LibraryQueue(state_path)
    if getattr(sys, "frozen", False):
        command = [sys.executable]
    else:
        command = [sys.executable, "-B", str(Path(__file__).with_name("main.py"))]
    flags = getattr(subprocess,"CREATE_NO_WINDOW",0) | getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0)
    return subprocess.Popen(command + ["--library-worker", str(queue.path)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=flags, start_new_session=os.name != "nt").pid


def worker_main(argv):
    if len(argv) != 1:
        return 2
    if os.name == "nt":
        from rtx_backend import ChildJob
        # The OS closes the owning handle on worker exit and terminates orphaned
        # tool processes before another invocation can reuse their workspace.
        tools_job = ChildJob()
        tools_job.contain_current()
        # All encoder and measurement children inherit this mask. Leave a quarter of
        # the allowed logical CPUs available for interactive playback and the desktop.
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        mask, system = ctypes.c_size_t(), ctypes.c_size_t()
        process = kernel.GetCurrentProcess()
        kernel.SetPriorityClass(process, 0x4000)  # BELOW_NORMAL_PRIORITY_CLASS
        if kernel.GetProcessAffinityMask(process, ctypes.byref(mask), ctypes.byref(system)):
            cpus = [1 << bit for bit in range(mask.value.bit_length()) if (1 << bit) & mask.value]
            if len(cpus) >= 4:
                kernel.SetProcessAffinityMask(process, ctypes.c_size_t(sum(cpus[max(1,len(cpus)//4):])))
    else:
        try:
            os.nice(5)
        except OSError:
            pass
    return run_queue(LibraryQueue(argv[0]))
