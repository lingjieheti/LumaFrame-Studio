"""Desktop controls for the persistent library queue."""

from collections import Counter
from pathlib import Path
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QCoreApplication, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

from export_progress import Work, byte_text, clock_text, rate_text, work_text
from glass import ASSETS
import light_policy
from library_catalog import scan_library
from library_runner import LibraryQueue, default_state_path, start_background


STATE_NAMES = {
    "pending": "等待处理", "running": "正在处理", "completed": "已导出",
    "kept": "沿用原版", "review": "需要检查", "failed": "处理失败",
}
REASONS = {
    "cross_season_file": "一个文件跨越多个季，请核对集号。",
    "descending_episode_range": "文件名中的集号范围倒序。",
    "ambiguous_episode_numbers": "文件名中的集号不明确。",
    "episode_number_missing": "缺少季号或集号。",
    "overlapping_episodes": "多个文件包含同一集，请核对版本。",
    "destination_collision": "多个源文件对应同一个输出路径。",
    "unsafe_destination": "输出路径无法安全写入。",
    "verified_output": "已核对现有成品。",
    "destination_exists": "输出位置已有文件，请核对。",
    "Select directories for the library and its output": "请选择有效的片库目录和输出目录。",
    "Select a separate output directory": "请选择单独的输出目录。",
}
ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "LumaFrameStudioLibraryQueue"


def login_command(state_path):
    executable = Path(sys.executable).resolve()
    if getattr(sys, "frozen", False):
        program = [str(executable)]
    else:
        windowed = executable.with_name("pythonw.exe")
        program = [str(windowed if windowed.is_file() else executable), "-B", str(Path(__file__).with_name("main.py").resolve())]
    return subprocess.list2cmdline(program + ["--library-worker", str(Path(state_path).resolve())])


def login_enabled(state_path):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            value, kind = winreg.QueryValueEx(key, RUN_NAME)
    except FileNotFoundError:
        return False
    return kind == winreg.REG_SZ and value == login_command(state_path)


def configure_login(state_path, enabled):
    import winreg
    command = login_command(state_path)
    if enabled:
        if len(command.encode("utf-16-le")) // 2 > 260:
            raise ValueError("登录启动命令过长，请将软件安装在较短的路径。")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
    elif login_enabled(state_path):
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_NAME)


class LibraryWindow(QDialog):
    scanned = Signal(object, str)
    disk_checked = Signal(str, object)
    cleaned = Signal(object, str)

    def __init__(self, parent, words, settings):
        super().__init__(parent)
        self.words = words
        self.settings = settings
        self.state_path = default_state_path()
        try:
            self.queue = LibraryQueue(self.state_path)
        except sqlite3.Error as exc:
            raise RuntimeError(str(exc)) from exc
        self.state = {}
        self.scanning = False
        self.cleaning = False
        self.scan_cancel = threading.Event()
        QCoreApplication.instance().aboutToQuit.connect(self.scan_cancel.set)
        self.row_ids = []
        self.space_path = ""
        self.space_free = None
        self.space_time = 0.0
        self.disk_pending = False
        self.captions = []
        self.notice_text = None
        self.setObjectName("libraryQueue")
        self.apply_theme()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        form = QFormLayout()
        layout.addLayout(form)
        self.source = self.path_field(form, "片库目录", "library/source")
        self.output = self.path_field(form, "输出目录", "library/output")
        types = QHBoxLayout()
        self.kind = QComboBox()
        for value in ("auto", "movies", "series"):
            self.kind.addItem("", value)
        self.kind.setCurrentIndex(max(0, self.kind.findData(settings.value("library/kind", "auto"))))
        types.addWidget(self.kind)
        self.scan_button = self.button("扫描并加入队列", self.scan)
        types.addWidget(self.scan_button)
        types.addStretch()
        kind_label = self.label("内容类型")
        kind_label.setBuddy(self.kind)
        form.addRow(kind_label, types)
        metadata = QHBoxLayout()
        self.online = QCheckBox()
        self.captions.append((self.online, "用 TMDB 补全元数据"))
        metadata.addWidget(self.online)
        metadata.addWidget(self.button("关于 TMDB", self.tmdb_credits))
        self.organize_folders = QCheckBox()
        self.captions.append((self.organize_folders, "按 NFO 整理成品文件夹"))
        metadata.addWidget(self.organize_folders)
        metadata.addStretch()
        layout.addLayout(metadata)
        self.online_note = self.label("先在本机设置 TMDB_READ_TOKEN。仅按已有 TMDB ID 补全资料；缺少 ID 或凭据时沿用本地资料。")
        layout.addWidget(self.online_note)
        self.online_note.hide()
        self.online.toggled.connect(self.online_note.setVisible)
        self.cleanup_mode = QComboBox()
        for value in ("keep", "manual", "auto"):
            self.cleanup_mode.addItem("", value)
        cleanup_label = self.label("本批次原片")
        cleanup_label.setBuddy(self.cleanup_mode)
        form.addRow(cleanup_label, self.cleanup_mode)
        self.light_mode = QComboBox()
        for mode in light_policy.MODES:
            self.light_mode.addItem("", mode)
        light_label = self.label("片库杜比视界逐帧测光")
        light_label.setBuddy(self.light_mode)
        form.addRow(light_label, self.light_mode)
        self.light_mode.activated.connect(self.save_light_mode)
        self.login = QCheckBox()
        self.captions.append((self.login, "Windows 登录后续跑"))
        switches = QHBoxLayout()
        self.live_action = QCheckBox()
        self.captions.append((self.live_action, "本批次启用压缩真人 SDR 优化"))
        switches.addWidget(self.live_action)
        switches.addWidget(self.login)
        switches.addStretch()
        layout.addLayout(switches)
        self.login.setEnabled(os.name == "nt")
        if os.name == "nt":
            try:
                self.login.setChecked(login_enabled(self.state_path))
            except OSError:
                self.login.setEnabled(False)
        self.login.clicked.connect(self.toggle_login)
        layout.addWidget(self.label("先处理电影，再按本地总集数从少到多处理剧集。"))
        layout.addWidget(self.label("输出为 4K 杜比视界 P7 MEL。符合条件的 4K 杜比视界或 HDR10+ 片源直接沿用。输出目录沿用片库结构，默认保留原片。"))

        buttons = QHBoxLayout()
        self.resume_button = self.button("开始 / 恢复", self.resume)
        self.resume_button.setObjectName("queueStart")
        self.pause_button = self.button("暂停队列", self.pause)
        self.retry_button = self.button("重试所选", self.retry)
        self.cleanup_button = self.button("清理选中原片…", self.cleanup)
        for button in (self.resume_button, self.pause_button, self.retry_button, self.cleanup_button):
            buttons.addWidget(button)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.summary = self.label()
        self.space = self.label()
        self.stage = self.label()
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.hide()
        for widget in (self.summary, self.space, self.stage, self.bar):
            layout.addWidget(widget)

        self.table = QTableWidget(0, 4)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self.show_selection)
        layout.addWidget(self.table, 1)
        self.details = self.label()
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.notice = self.label()
        for widget in (self.details, self.notice):
            layout.addWidget(widget)
            widget.hide()

        self.scanned.connect(self.scan_finished)
        self.disk_checked.connect(self.update_disk)
        self.cleaned.connect(self.cleanup_finished)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self.refresh)
        self.set_language(words)
        self.read_light_mode()
        available = self.screen().availableGeometry()
        self.resize(min(890, available.width() - 16), min(630, available.height() - 48))

    def apply_theme(self):
        parent = self.parentWidget()
        palette = parent.palette() if parent else self.palette()
        self.setPalette(palette)
        bg = palette.color(QPalette.Window).name()
        field = palette.color(QPalette.Button).name()
        text = palette.color(QPalette.WindowText).name()
        accent = palette.color(QPalette.Highlight).name()
        selected = palette.color(QPalette.HighlightedText).name()
        muted = palette.color(QPalette.PlaceholderText).name()
        if parent and hasattr(parent, "queue_colors"):
            bg, field, text, accent, selected, muted = parent.queue_colors
        self.setStyleSheet(f"""
            QDialog#libraryQueue {{background: {bg};}}
            QLabel {{color: {text};}}
            QPushButton {{padding: 5px 12px; border: 1px solid {muted};
                          border-radius: 7px; background: {field}; color: {text};}}
            QPushButton:focus {{border-color: {accent};}}
            QPushButton:disabled {{color: {muted}; border-color: {field};}}
            QPushButton#queueStart:enabled {{background: {accent}; border-color: {accent};
                                             color: {selected}; font-weight: 600;}}
            QTableWidget {{background: {bg}; alternate-background-color: {field}; color: {text};
                gridline-color: {field}; selection-color: {selected}; selection-background-color: {accent};}}
            QHeaderView::section {{background: {field}; color: {text}; padding: 3px; border: 0;}}
        """)

    def label(self, caption=None):
        label = QLabel()
        label.setWordWrap(True)
        label.setTextFormat(Qt.PlainText)
        if caption:
            self.captions.append((label, caption))
        return label

    def button(self, caption, callback):
        button = QPushButton()
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        self.captions.append((button, caption))
        return button

    def path_field(self, form, caption, key):
        edit = QLineEdit(str(self.settings.value(key, "")))
        label = self.label(caption)
        label.setBuddy(edit)
        line = QHBoxLayout()
        line.addWidget(edit, 1)

        def choose():
            chosen = QFileDialog.getExistingDirectory(self, self.words.text(caption), edit.text())
            if chosen:
                edit.setText(chosen)

        line.addWidget(self.button("浏览…", choose))
        form.addRow(label, line)
        return edit

    def tmdb_credits(self):
        box = QMessageBox(self)
        box.setWindowTitle(self.words.text("关于 TMDB"))
        logo = QPixmap(str(ASSETS / "tmdb-logo.svg"))
        if not logo.isNull():
            box.setIconPixmap(logo.scaledToWidth(120, Qt.SmoothTransformation))
        box.setTextFormat(Qt.PlainText)
        box.setText("This product uses the TMDB API but is not endorsed or certified by TMDB.")
        box.setInformativeText(self.online_note.text())
        box.exec()

    def set_language(self, words):
        self.words = words
        self.setWindowTitle(words.text("片库队列"))
        for widget, caption in self.captions:
            widget.setText(words.text(caption))
        for index, name in enumerate(("自动识别", "电影", "剧集")):
            self.kind.setItemText(index, words.text(name))
        self.pause_button.setToolTip(words.text("暂停后，正在处理的项目会先完成。"))
        for index, name in enumerate(("保留原片", "仅允许手动清理", "转制验收后自动清理本批次原片")):
            self.cleanup_mode.setItemText(index, words.text(name))
        self.cleanup_mode.setToolTip(words.text("所选方式仅适用于本次扫描新加入的项目。"))
        for index, name in enumerate(("自动选择", "仅 GPU")):
            self.light_mode.setItemText(index, words.text(name))
        self.light_mode.setToolTip(words.text("用于片库中生成杜比视界的逐帧亮度测量。设置会保留到下次启动。"))
        self.login.setToolTip(words.text("当前用户登录 Windows 后处理待办项目。手动暂停的队列保持暂停。"))
        self.live_action.setToolTip(words.text("适用于已确认是真人影片的批次。引擎逐片检查 SDR 片源是否适用。"))
        self.organize_folders.setToolTip(words.text("从独立作品目录的本地 NFO 读取片名和年份，用于命名输出目录。"))
        self.table.setHorizontalHeaderLabels([words.text(s) for s in ("影片", "处理状态", "本地集数", "阶段或说明")])
        if self.notice_text:
            self.set_notice(*self.notice_text)
        self.render()

    def set_notice(self, message="", fields=None):
        self.notice_text = (message, fields) if message else None
        self.notice.setText(self.words.text(REASONS.get(message, message), **(fields or {})))
        self.notice.setVisible(bool(message))

    def showEvent(self, event):
        super().showEvent(event)
        self.read_light_mode()
        self.refresh()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def scan(self):
        if self.scanning:
            return
        src, dst = self.source.text().strip(), self.output.text().strip()
        if not src or not dst:
            self.set_notice("请填写片库目录和输出目录。")
            return
        kind = self.kind.currentData()
        online = self.online.isChecked()
        live_action = self.live_action.isChecked()
        organize = self.organize_folders.isChecked()
        cleanup_mode = self.cleanup_mode.currentData()
        if cleanup_mode == "auto" and not self.confirm_batch(Path(src).expanduser().absolute(), Path(dst).expanduser().absolute()):
            self.cleanup_mode.setCurrentIndex(0)
            self.set_notice("已取消本次入队。")
            return
        self.cleanup_mode.setEnabled(False)
        metadata_language = {"en": "en-US", "ja": "ja-JP"}.get(self.words.code, "zh-CN")
        for key, value in (("source", src), ("output", dst), ("kind", kind)):
            self.settings.setValue("library/" + key, value)
        self.scanning = True
        self.scan_button.setEnabled(False)
        self.set_notice("正在扫描片库…")

        def gather():
            try:
                queue = LibraryQueue(self.state_path)
                options = {"organize_folders": True} if organize else {}
                items = scan_library(src, dst, kind=kind, completed=queue.is_completed, cancel=self.scan_cancel, **options)
                for item in items:
                    if online:
                        item.update(tmdb_online=True, metadata_language=metadata_language)
                    if live_action:
                        item["live_action_sdr"] = True
                    if cleanup_mode in ("manual", "auto"):
                        item["allow_source_cleanup"] = True
                    if cleanup_mode == "auto":
                        item["auto_cleanup_source"] = True
                result = (items, "")
            except Exception as exc:
                result = (None, str(exc) or type(exc).__name__)
            try:
                self.scanned.emit(*result)
            except RuntimeError:
                pass  # The application closed during the scan.

        QThreadPool.globalInstance().start(gather)

    def read_light_mode(self):
        try:
            self.light_mode.setCurrentIndex(self.light_mode.findData(light_policy.get_mode()))
        except (OSError, ValueError) as exc:
            self.light_mode.setCurrentIndex(-1)
            self.set_notice(str(exc))

    def save_light_mode(self, index):
        try:
            light_policy.set_mode(self.light_mode.itemData(index))
        except (OSError, ValueError) as exc:
            self.read_light_mode()
            self.set_notice(str(exc))
        else:
            self.set_notice()

    def toggle_login(self, enabled):
        try:
            configure_login(self.state_path, enabled)
            established = login_enabled(self.state_path)
            if established != enabled:
                raise OSError("未能更新 Windows 登录启动项。")
        except (OSError, ValueError) as exc:
            self.login.setChecked(not enabled)
            self.set_notice(str(exc))

    def scan_finished(self, items, error):
        self.scanning = False
        self.scan_button.setEnabled(True)
        self.cleanup_mode.setCurrentIndex(0)
        self.cleanup_mode.setEnabled(True)
        self.live_action.setChecked(False)
        if error:
            self.set_notice(error)
            return
        try:
            self.queue.enqueue(items)
        except ERRORS as exc:
            self.set_notice(str(exc))
            return
        if items:
            self.set_notice("扫描完成，找到 {count} 个项目。", {"count": len(items)})
        else:
            self.set_notice("没有找到受支持的影片。")
        self.refresh()

    def resume(self):
        try:
            self.queue.resume()
            start_background(self.state_path)
        except ERRORS as exc:
            self.set_notice(str(exc))
            return
        self.set_notice()
        self.refresh()

    def pause(self):
        try:
            self.queue.pause()
        except ERRORS as exc:
            self.set_notice(str(exc))
            return
        self.set_notice()
        self.refresh()

    def selected_job(self):
        i = self.table.currentRow()
        jobs = self.state.get("jobs", [])
        return jobs[i] if 0 <= i < len(jobs) else None

    def retry(self):
        job = self.selected_job()
        if not job or job["state"] not in ("failed", "review"):
            return
        try:
            self.queue.retry_failed([job["id"]])
            if not self.state.get("paused"):
                start_background(self.state_path)
        except ERRORS as exc:
            self.set_notice(str(exc))
            return
        self.set_notice()
        self.refresh()

    def confirm_removal(self, title, message, detail, action):
        tr = self.words.text
        box = QMessageBox(QMessageBox.Warning, tr(title), "", parent=self)
        box.setTextFormat(Qt.PlainText)
        box.setText(tr(message))
        box.setInformativeText(detail)
        cancel = box.addButton(QMessageBox.Cancel)
        remove = box.addButton(tr(action), QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is remove

    def confirm_batch(self, source, destination):
        tr = self.words.text
        detail = f"{tr('片库目录')}\n{source}\n\n{tr('输出目录')}\n{destination}"
        return self.confirm_removal("为本批次启用自动清理？", "本次新加入的每个项目转制并验收通过后，将自动永久删除对应的原视频。此操作无法撤销。",
                                    detail, "确认本批次自动永久删除")

    def confirm_cleanup(self, source, destination):
        tr = self.words.text
        detail = f"{tr('源文件')}\n{source}\n\n{tr('已验收成品')}\n{destination}"
        return self.confirm_removal("永久删除原片？", "将永久删除下面的原视频文件。此操作无法撤销。", detail, "永久删除原片")

    def cleanup(self):
        job = self.selected_job()
        if self.cleaning or not job or job["state"] != "completed" or not job.get("allow_source_cleanup"):
            return
        try:
            proof = self.queue.cleanup_preview(job["id"])
        except ERRORS as exc:
            self.set_notice(str(exc))
            return
        if not proof.get("eligible"):
            self.set_notice(self.detail_text(proof.get("reason") or "此项目无法清理原片。"))
            return
        source, destination = proof["source"], proof["destination"]
        if (proof["id"], source, destination) != (job["id"], job["source"], job["destination"]):
            self.set_notice("此项目无法清理原片。")
            return
        if not self.confirm_cleanup(source, destination):
            return
        self.cleaning = True
        self.cleanup_button.setEnabled(False)
        self.set_notice("正在复核原片与成品…")

        def remove_one():
            try:
                queue = LibraryQueue(self.state_path)
                result = queue.cleanup_source(proof["id"], source, destination, confirm_permanent=True)
                outcome = (result, "")
            except Exception as exc:
                outcome = (None, str(exc) or type(exc).__name__)
            try:
                self.cleaned.emit(*outcome)
            except RuntimeError:
                pass

        QThreadPool.globalInstance().start(remove_one)

    def cleanup_finished(self, result, error):
        self.cleaning = False
        if result and result.get("removed"):
            self.set_notice("已清理原片 {path}", {"path": result["source"]})
        else:
            self.set_notice(self.detail_text(error or (result or {}).get("reason") or "此项目无法清理原片。"))
        self.refresh()

    def refresh(self):
        try:
            self.state = self.queue.snapshot()
        except ERRORS as exc:
            self.set_notice(str(exc))
            return
        self.render()
        jobs = self.state.get("jobs", [])
        job = next((j for j in jobs if j["state"] == "running"), None)
        folder = str(Path(job["destination"]).parent) if job and job.get("destination") else self.output.text().strip()
        if folder and not self.disk_pending and (folder != self.space_path or time.monotonic() - self.space_time > 30):
            self.disk_pending = True

            def disk():
                free = None
                try:
                    p = Path(folder)
                    while not p.exists() and p.parent != p:
                        p = p.parent
                    free = shutil.disk_usage(p).free
                except OSError:
                    pass
                try:
                    self.disk_checked.emit(folder, free)
                except RuntimeError:
                    pass

            QThreadPool.globalInstance().start(disk)

    def update_disk(self, folder, free):
        self.disk_pending = False
        self.space_path, self.space_free, self.space_time = folder, free, time.monotonic()
        self.show_space()

    def show_space(self):
        tr = self.words.text
        space = self.state.get("space") or {}
        if space.get("free_bytes") is not None and space.get("required_bytes") is not None:
            text = tr("可用空间 {free}，此项需要 {needed}（{path}）", free=byte_text(space["free_bytes"]),
                      needed=byte_text(space["required_bytes"]), path=space.get("path", ""))
        elif self.space_free is not None:
            text = tr("可用空间 {free}（{path}）", free=byte_text(self.space_free), path=self.space_path)
        else:
            text = tr("每项开始前检查可用空间。")
        self.space.setText(text)

    def render(self):
        jobs = self.state.get("jobs", [])
        counts = Counter(job["state"] for job in jobs)
        running = self.state.get("running")
        paused = self.state.get("manual_pause", self.state.get("paused"))
        blocked = bool(self.state.get("space"))
        if paused:
            status = "当前项目结束后暂停" if running and counts["running"] else "队列已暂停"
        elif blocked:
            status = "等待磁盘空间"
        elif running:
            status = "队列运行中"
        elif not jobs:
            status = "队列为空"
        elif counts["pending"] or counts["running"]:
            status = "等待开始"
        else:
            status = "本轮处理结束"
        tr = self.words.text
        summary = tr(status)
        if jobs:
            summary += "  ·  " + tr("待处理 {pending} · 处理中 {running} · 已导出 {completed} · 已沿用 {kept} · 待检查 {attention}",
                                   pending=counts["pending"], running=counts["running"], completed=counts["completed"],
                                   kept=counts["kept"], attention=counts["review"] + counts["failed"])
        self.summary.setText(summary)
        self.pause_button.setEnabled(bool(running and not paused))
        self.resume_button.setEnabled(bool((counts["pending"] or counts["running"]) and (paused or not running)))
        self.show_space()

        ids = [job["id"] for job in jobs]
        old_row = self.table.currentRow()
        selected = self.row_ids[old_row] if 0 <= old_row < len(self.row_ids) else None
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(jobs))
            for row, job in enumerate(jobs):
                progress = job.get("progress") or {}
                state = STATE_NAMES.get(job["state"], job["state"])
                if job["state"] == "running" and not running:
                    state = "等待恢复"
                if job["state"] == "running" and running:
                    stage = self.detail_text(progress.get("stage") or "")
                    if progress.get("percent") is not None:
                        stage = f"{progress['percent']:.0f}%  {stage}".strip()
                else:
                    stage = self.detail_text(job.get("error") or job.get("reason") or "")
                title = Path(job["source"]).name
                if job.get("series") and job["series"].casefold() not in title.casefold():
                    title = f"{job['series']} · {title}"
                cells = (title, tr(state),
                         str(job.get("series_length") or "—") if job.get("kind") == "episode" else "—", stage)
                for col, value in enumerate(cells):
                    item = self.table.item(row, col)
                    if item is None:
                        item = QTableWidgetItem(value)
                        item.setToolTip(value)
                        self.table.setItem(row, col, item)
                    elif item.text() != value:
                        item.setText(value)
                        item.setToolTip(value)
            if ids != self.row_ids and selected is not None:
                if selected in ids:
                    self.table.selectRow(ids.index(selected))
                else:
                    self.table.setCurrentCell(-1, -1)
                    self.table.clearSelection()
            self.row_ids = ids
        finally:
            self.table.blockSignals(False)
        self.show_selection()

    def show_selection(self):
        job = self.selected_job()
        self.cleanup_button.setEnabled(bool(job and job["state"] == "completed" and job.get("source_cleanup") != "removed"
                                           and job.get("allow_source_cleanup") and not self.cleaning))
        active = None
        if self.state.get("running"):
            active = job if job and job["state"] == "running" else next(
                (j for j in self.state.get("jobs", ()) if j["state"] == "running"), None)
        self.show_active(active)
        self.retry_button.setEnabled(bool(job and job["state"] in ("failed", "review")))
        self.details.setVisible(bool(job))
        if job:
            output = job.get("effective_path") if job["state"] == "kept" else job.get("destination")
            lines = [f"{self.words.text('源文件')}  {job['source']}"]
            if output and output != job["source"]:
                lines.append(f"{self.words.text('输出文件')}  {output}")
            detail = job.get("error") or job.get("reason")
            if detail:
                lines.append(self.detail_text(detail))
            lines.extend(self.detail_text(warning) for warning in job.get("warnings", ()))
            self.details.setText("\n".join(lines))

    def detail_text(self, value):
        message = str(value)
        return self.words.message(REASONS.get(message, message))

    def show_active(self, job):
        self.stage.setVisible(bool(job))
        self.bar.setVisible(bool(job))
        if not job:
            return
        p = job.get("progress") or {}
        percent = p.get("percent")
        if percent is None:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(min(100, max(0, int(percent))))
        fields = [Path(job["source"]).name]
        if p.get("stage"):
            fields.append(self.detail_text(p["stage"]))
        if p.get("completed_units") is not None and p.get("total_units"):
            work = Work(p.get("stage_key"), p["completed_units"], p["total_units"], p.get("unit"))
            fields.append(work_text(work, self.words.text))
            if p.get("units_per_second") is not None:
                fields.append(rate_text(p["units_per_second"], work, self.words.text))
        if p.get("stage_remaining_seconds") is not None:
            fields.append(self.words.text("本阶段剩余 {time}", time=clock_text(p["stage_remaining_seconds"])))
        self.stage.setText("  ·  ".join(fields))
