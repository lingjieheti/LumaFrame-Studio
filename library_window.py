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
from PySide6.QtGui import QColor, QKeySequence, QPalette, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QFileDialog, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from export_progress import WAIT_LABELS, Work, byte_text, clock_text, rate_text, work_text
from glass import ASSETS, Select, colors
import light_policy
import disk_reserve
from library_catalog import scan_library
from library_runner import LibraryQueue, default_state_path, start_background


def _wait_key(progress):
    key = progress.get("stage_key")
    # Older workers used the resource key for both kinds of wait.
    if key == "gpu_light_wait" and "其他测光任务" in (progress.get("stage") or ""):
        return "gpu_light_queue"
    return key if key in WAIT_LABELS else None


def _wait_time(progress, tr):
    seconds = progress.get("wait_seconds")
    return tr("已等待 {time}", time=clock_text(seconds)) if seconds is not None else ""


STATE_NAMES = {
    "pending": "等待处理", "running": "正在处理", "completed": "已导出",
    "kept": "沿用原版", "review": "需要检查", "failed": "处理失败",
}
FILTERS = {
    "all": ("全部状态", ()),
    "running": ("正在处理", ("running",)),
    "pending": ("等待处理", ("pending",)),
    "attention": ("待检查", ("review", "failed")),
    "done": ("已完成", ("completed", "kept")),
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
READ_TIMEOUT = .2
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


class QueueDetails(QPlainTextEdit):
    """A selectable, wrapping readout even for long paths without spaces."""

    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setFixedHeight(self.fontMetrics().lineSpacing() * 3 + 12)

    def text(self):
        return self.toPlainText()


class LibraryWindow(QDialog):
    scanned = Signal(object, str)
    disk_checked = Signal(str, object, object)
    cleaned = Signal(object, str)
    sampled = Signal(int, object, str)

    def __init__(self, parent, words, settings):
        super().__init__(parent)
        self.words = words
        self.settings = settings
        self.state_path = default_state_path()
        try:
            self.queue = LibraryQueue(self.state_path, timeout=READ_TIMEOUT)
        except sqlite3.Error as exc:
            raise RuntimeError(str(exc)) from exc
        self.state = {}
        self.scanning = False
        self.cleaning = False
        self.scan_cancel = threading.Event()
        QCoreApplication.instance().aboutToQuit.connect(self.scan_cancel.set)
        self.row_ids = []
        self.visible_jobs = []
        self.row_keys = []
        self.had_jobs = None
        self.poll_pending = False
        self.revision = 0
        self.read_error = ""
        self.space_path = ""
        self.space_free = None
        self.reserve_gib = None
        self.space_time = 0.0
        self.disk_pending = False
        self.captions = []
        self.notice_text = None
        self.setObjectName("libraryQueue")
        self.apply_theme()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 15, 20, 14)
        layout.setSpacing(12)
        header = QHBoxLayout()
        title = self.label("片库队列")
        title.setObjectName("queueTitle")
        title.setWordWrap(False)
        header.addWidget(title)
        header.addSpacing(8)
        self.status = self.label()
        self.status.setObjectName("queueSubtle")
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        header.addWidget(self.status, 1)
        self.setup_button = QPushButton()
        self.setup_button.setAutoDefault(False)
        self.setup_button.setCheckable(True)
        self.setup_button.toggled.connect(self.switch_panel)
        self.resume_button = self.button("开始 / 恢复", self.resume)
        self.resume_button.setObjectName("queueStart")
        self.pause_button = self.button("暂停队列", self.pause)
        for button in (self.setup_button, self.resume_button, self.pause_button):
            header.addWidget(button)
        layout.addLayout(header)

        self.overview = QFrame()
        self.overview.setObjectName("queuePanel")
        progress = QVBoxLayout(self.overview)
        progress.setContentsMargins(18, 10, 18, 15)
        progress.setSpacing(7)
        line = QHBoxLayout()
        self.percentage = self.label()
        self.percentage.setObjectName("queuePercent")
        self.percentage.setWordWrap(False)
        self.finished_count = self.label()
        self.finished_count.setWordWrap(False)
        self.summary = self.label()
        self.summary.setObjectName("queueSubtle")
        self.summary.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        line.addWidget(self.percentage)
        line.addWidget(self.finished_count)
        line.addWidget(self.summary, 1)
        progress.addLayout(line)
        self.overall = QProgressBar()
        self.overall.setObjectName("queueOverall")
        self.stage = self.label()
        self.bar = QProgressBar()
        for bar in (self.overall, self.bar):
            bar.setFixedHeight(6)
            bar.setTextVisible(False)
        progress.addWidget(self.overall)
        self.now = QWidget()
        current = QVBoxLayout(self.now)
        current.setContentsMargins(0, 5, 0, 0)
        current.setSpacing(5)
        stage_row = QHBoxLayout()
        self.stage_percent = self.label()
        self.stage_percent.setObjectName("queueStagePercent")
        self.stage_percent.setWordWrap(False)
        stage_row.addWidget(self.stage, 1)
        stage_row.addWidget(self.stage_percent)
        current.addLayout(stage_row)
        current.addWidget(self.bar)
        progress.addWidget(self.now)
        layout.addWidget(self.overview)

        self.setup = QScrollArea()
        self.setup.setWidgetResizable(True)
        self.setup.setFrameShape(QFrame.NoFrame)
        panel = QFrame()
        panel.setObjectName("queuePanel")
        self.setup.setWidget(panel)
        layout.addWidget(self.setup, 1)
        options = QVBoxLayout(panel)
        options.setContentsMargins(20, 16, 20, 16)
        options.setSpacing(12)
        def section(title):
            heading = self.label(title)
            heading.setObjectName("queueHeading")
            options.addWidget(heading)

        section("导入与设置")
        form = QFormLayout()
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(10)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        options.addLayout(form)
        self.source = self.path_field(form, "片库目录", "library/source")
        self.output = self.path_field(form, "输出目录", "library/output")
        self.kind = Select()
        for value in ("auto", "movies", "series"):
            self.kind.addItem("", value)
        self.kind.setCurrentIndex(max(0, self.kind.findData(settings.value("library/kind", "auto"))))
        self.scan_button = self.button("扫描并加入队列", self.scan)
        self.scan_button.setObjectName("queueStart")
        kind_label = self.label("内容类型")
        kind_label.setBuddy(self.kind)
        form.addRow(kind_label, self.kind)
        metadata = QHBoxLayout()
        self.online = QCheckBox()
        self.captions.append((self.online, "用 TMDB 补全元数据"))
        metadata.addWidget(self.online)
        metadata.addWidget(self.button("关于 TMDB", self.tmdb_credits))
        metadata.addStretch()
        self.organize_folders = QCheckBox()
        self.captions.append((self.organize_folders, "按 NFO 整理成品文件夹"))
        self.online_note = self.label("先在本机设置 TMDB_READ_TOKEN。仅按已有 TMDB ID 补全资料；缺少 ID 或凭据时沿用本地资料。")
        self.online_note.setObjectName("queueSubtle")
        self.online_note.hide()
        self.online.toggled.connect(self.online_note.setVisible)
        self.cleanup_mode = Select()
        for value in ("keep", "manual", "auto"):
            self.cleanup_mode.addItem("", value)
        cleanup_label = self.label("本批次原片")
        cleanup_label.setBuddy(self.cleanup_mode)
        form.addRow(cleanup_label, self.cleanup_mode)
        self.light_mode = Select()
        for mode in light_policy.MODES:
            self.light_mode.addItem("", mode)
        light_label = self.label("片库杜比视界逐帧测光")
        light_label.setBuddy(self.light_mode)
        form.addRow(light_label, self.light_mode)
        self.light_mode.activated.connect(self.save_light_mode)
        self.login = QCheckBox()
        self.captions.append((self.login, "Windows 登录后续跑"))
        self.live_action = QCheckBox()
        self.captions.append((self.live_action, "本批次启用压缩真人 SDR 优化"))
        section("批次选项")
        options.addLayout(metadata)
        options.addWidget(self.online_note)
        for checkbox in (self.organize_folders, self.live_action, self.login):
            options.addWidget(checkbox)
        self.login.setEnabled(os.name == "nt")
        if os.name == "nt":
            try:
                self.login.setChecked(login_enabled(self.state_path))
            except OSError:
                self.login.setEnabled(False)
        self.login.clicked.connect(self.toggle_login)
        for caption in ("先处理电影，再按本地总集数从少到多处理剧集。",
                        "输出为 4K 杜比视界 P7 MEL。符合条件的 4K 杜比视界或 HDR10+ 片源直接沿用。输出目录沿用片库结构，默认保留原片。"):
            note = self.label(caption)
            note.setObjectName("queueSubtle")
            options.addWidget(note)
        options.addStretch()

        self.browser = QWidget()
        layout.addWidget(self.browser, 1)
        listing = QVBoxLayout(self.browser)
        listing.setContentsMargins(0, 0, 0, 0)
        listing.setSpacing(10)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.render_rows)
        self.find = QShortcut(QKeySequence.Find, self)
        self.find.activated.connect(self.search.setFocus)
        self.find.activated.connect(self.search.selectAll)
        self.state_filter = Select()
        for key in FILTERS:
            self.state_filter.addItem("", key)
        self.state_filter.currentIndexChanged.connect(self.render_rows)
        self.matches = self.label()
        self.matches.setWordWrap(False)
        self.matches.setObjectName("queueSubtle")
        self.reset_button = self.button("重置筛选", self.reset_filters)
        self.attention_button = self.button("查看异常", self.show_attention)
        self.attention_button.setObjectName("queueAttention")
        filters.addWidget(self.search, 1)
        for control in (self.state_filter, self.matches, self.reset_button, self.attention_button):
            filters.addWidget(control)
        listing.addLayout(filters)
        self.retry_button = self.button("重试所选", self.retry)
        self.cleanup_button = self.button("清理选中原片…", self.cleanup)
        self.cleanup_button.setObjectName("queueRemove")

        self.table = QTableWidget(0, 4)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(39)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.horizontalHeader().setResizeContentsPrecision(64)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self.show_selection)
        listing.addWidget(self.table, 1)
        self.empty = self.label("没有匹配的项目")
        self.empty.setObjectName("queueSubtle")
        self.empty.setAlignment(Qt.AlignCenter)
        listing.addWidget(self.empty, 1)
        self.details = QueueDetails()
        self.inspector = QFrame()
        self.inspector.setObjectName("queuePanel")
        detail_line = QHBoxLayout(self.inspector)
        detail_line.setContentsMargins(12, 8, 12, 8)
        detail_line.addWidget(self.details, 1)
        detail_line.addWidget(self.retry_button)
        detail_line.addWidget(self.cleanup_button)
        listing.addWidget(self.inspector)
        self.notice = self.label()
        self.notice.setObjectName("queueNotice")
        layout.addWidget(self.notice)
        self.notice.hide()
        self.space = self.label()
        self.space.setObjectName("queueSubtle")
        space_row = QHBoxLayout()
        space_row.addWidget(self.space, 1)
        self.reserve_button = self.button("预留空间", self.edit_reserve)
        space_row.addWidget(self.reserve_button)
        self.cache_button = self.button("清理缓存", self.open_cache_cleanup)
        space_row.addWidget(self.cache_button)
        # Keep the scan action with its form even when the options scroll.
        space_row.addSpacing(4)
        space_row.addWidget(self.scan_button)
        layout.addLayout(space_row)

        self.scanned.connect(self.scan_finished)
        self.disk_checked.connect(self.update_disk)
        self.cleaned.connect(self.cleanup_finished)
        self.sampled.connect(self.receive_poll)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self.poll)
        self.set_language(words)
        self.read_light_mode()
        available = self.screen().availableGeometry()
        self.resize(min(1010, available.width() - 16), min(710, available.height() - 48))

    def apply_theme(self):
        parent = self.parentWidget()
        palette = parent.palette() if parent else self.palette()
        self.setPalette(palette)
        self.dark = getattr(parent, "dark", palette.color(QPalette.Window).lightness() < 128)
        c = colors(self.dark)
        bg, field, edge, canvas = c.surface, c.field, c.edge, c.canvas
        text, muted, blue, highlight = c.text, c.secondary, c.accent, c.selected
        success, warning, failure = c.positive, c.warning, c.error
        selected = c.canvas if self.dark else "#ffffff"
        self.state_colors = {
            "running": blue, "pending": muted, "completed": success,
            "kept": muted, "review": warning, "failed": failure,
        }
        self.setStyleSheet(f"""
            QDialog#libraryQueue {{background: {canvas};}}
            QCheckBox {{spacing: 8px; min-height: 22px;}}
            QCheckBox::indicator {{width: 15px; height: 15px;}}
            QFrame#queuePanel {{background: {bg}; border: 1px solid {edge}; border-radius: 12px;}}
            QScrollArea, QScrollArea > QWidget > QWidget {{background: transparent;}}
            QLabel, QCheckBox, QPlainTextEdit {{color: {text}; background: transparent;}}
            QCheckBox::indicator:unchecked {{background: {field}; border: 1px solid {muted}; border-radius: 3px;}}
            QLabel#queueTitle {{font-size: 23px; font-weight: 700;}}
            QLabel#queueHeading {{font-size: 17px; font-weight: 650;}}
            QLabel#queuePercent {{font-family: 'Segoe UI'; font-size: 24px; font-weight: 650; color: {success};}}
            QLabel#queueSubtle {{font-size: 13px; color: {muted};}}
            QLabel#queueNotice, QLabel#queueStagePercent {{color: {blue}; font-weight: 600;}}
            QPushButton, QLineEdit, QComboBox {{padding: 6px 11px; border: 1px solid {edge};
                          min-height: 19px; border-radius: 7px; background: {bg}; color: {text};}}
            QLineEdit, QComboBox {{background: {field}; selection-color: {text}; selection-background-color: {highlight};}}
            QComboBox, QComboBox:focus {{padding-right: 29px;}}
            QComboBox::drop-down {{border: 0; width: 25px;}}
            QComboBox::down-arrow {{width: 0; height: 0;}}
            QComboBox QAbstractItemView {{background: {bg}; color: {text}; border: 1px solid {edge};
                                           selection-color: {text}; selection-background-color: {highlight};}}
            QPushButton:enabled:hover, QLineEdit:hover, QComboBox:hover {{border-color: {muted};}}
            QPushButton:focus, QLineEdit:focus, QComboBox:focus {{border-color: {blue};}}
            QPushButton:checked, QPushButton:pressed {{background: {highlight};}}
            QPushButton#queueAttention {{color: {warning};}}
            QPushButton#queueRemove:enabled {{color: {failure};}}
            QPushButton:disabled {{color: {muted}; border-color: {edge}; background: transparent;}}
            QPushButton#queueStart:enabled {{background: {blue}; border-color: {blue};
                                             color: {selected}; font-weight: 600;}}
            QPushButton#queueStart:enabled:hover, QPushButton#queueStart:focus {{border-color: {text};}}
            QProgressBar {{background: {edge}; border: none; border-radius: 3px;}}
            QProgressBar::chunk {{background: {blue}; border-radius: 3px;}}
            QProgressBar#queueOverall::chunk {{background: {success};}}
            QTableWidget {{background: {bg}; alternate-background-color: {canvas}; color: {text}; border: 1px solid {edge}; border-radius: 10px;
                           selection-color: {text}; selection-background-color: {highlight};}}
            QTableWidget::item {{padding: 0 9px;}}
            QTableWidget::item:hover:!selected {{background: {field};}}
            QHeaderView {{background: {bg};}}
            QHeaderView::section {{background: {field}; color: {muted}; font-weight: 600;
                                   padding: 9px 10px; border: 0; border-bottom: 1px solid {edge};}}
            QScrollBar:vertical {{background: transparent; width: 10px;}}
            QScrollBar::handle:vertical {{background: {muted}; border-radius: 4px; min-height: 24px;}}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{height: 0;}}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{background: transparent;}}
        """)
        if hasattr(self, "table"):
            self.row_keys.clear()
            self.render_rows()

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
        line.setSpacing(8)
        line.addWidget(edit, 1)

        def choose():
            chosen = QFileDialog.getExistingDirectory(self, self.words.text(caption), edit.text())
            if chosen:
                edit.setText(chosen)

        line.addWidget(self.button("浏览…", choose))
        form.addRow(label, line)
        return edit

    def edit_reserve(self):
        from disk_reserve_ui import edit_reserve

        blocked = (self.state.get("space") or {}).get("path")
        folder = self.output.text().strip() if self.setup_button.isChecked() else self.space_path
        if edit_reserve(self, blocked or folder or self.output.text().strip()):
            self.space_time = 0
            self.refresh()

    def open_cache_cleanup(self):
        from cache_cleanup_ui import show_cleanup

        if show_cleanup(self, self.queue.path):
            self.space_time = 0
            self.refresh()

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

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not hasattr(self, "details"):
            return
        compact = event.size().height() < 580
        self.layout().setSpacing(7 if compact else 12)
        margins = (14, 9, 14, 9) if compact else (20, 15, 20, 14)
        self.layout().setContentsMargins(*margins)
        self.details.setFixedHeight(self.details.fontMetrics().lineSpacing() * (2 if compact else 3) + 12)
        self.table.verticalHeader().setDefaultSectionSize(33 if compact else 39)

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
        self.search.setPlaceholderText(words.text("搜索片名、集号或文件路径") + "    Ctrl+F")
        self.search.setAccessibleName(words.text("搜索片名、集号或文件路径"))
        self.state_filter.setAccessibleName(words.text("处理状态"))
        self.overall.setAccessibleName(words.text("片库总进度"))
        self.bar.setAccessibleName(words.text("当前项目进度"))
        self.details.setAccessibleName(words.text("阶段或说明"))
        for index, (label, _) in enumerate(FILTERS.values()):
            self.state_filter.setItemText(index, words.text(label))
        self.row_keys.clear()
        self.switch_panel()
        if self.notice_text:
            self.set_notice(*self.notice_text)
        self.render()

    def switch_panel(self):
        editing = self.setup_button.isChecked()
        self.find.setEnabled(not editing)
        self.setup_button.setText(self.words.text("返回队列" if editing else "导入与设置"))
        self.setup.setVisible(editing)
        self.scan_button.setVisible(editing)
        self.browser.setVisible(not editing)
        if editing:
            self.table.clearSelection()
            self.table.setCurrentCell(-1, -1)
        self.show_selection()

    def reset_filters(self):
        self.search.clear()
        self.state_filter.setCurrentIndex(0)

    def show_attention(self):
        self.search.clear()
        self.state_filter.setCurrentIndex(self.state_filter.findData("attention"))
        self.table.setFocus()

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
        self.revision += 1
        super().hideEvent(event)

    def scan(self):
        if self.scanning:
            return
        src, dst = self.source.text().strip(), self.output.text().strip()
        if not src or not dst:
            self.set_notice("请填写片库目录和输出目录。")
            field = self.source if not src else self.output
            self.setup.ensureWidgetVisible(field)
            field.setFocus()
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
            self.reset_filters()
            self.setup_button.setChecked(False)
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
        if not self.setup_button.isChecked() and 0 <= i < len(self.visible_jobs):
            if self.table.selectionModel().isRowSelected(i):
                return self.visible_jobs[i]
        return None

    def retry(self):
        job = self.selected_job()
        if self.read_error or not job or job["state"] not in ("failed", "review"):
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
        if self.read_error or self.cleaning or not job or job["state"] != "completed" or not job.get("allow_source_cleanup"):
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

    def poll(self):
        """Periodic SQLite reads must not block typing or stack up during contention."""
        if self.poll_pending or self.isMinimized():
            return
        self.poll_pending = True
        revision = self.revision
        queue = self.queue

        def read():
            try:
                result = queue.snapshot(timeout=READ_TIMEOUT), ""
            except Exception as exc:
                result = None, str(exc) or type(exc).__name__
            try:
                self.sampled.emit(revision, *result)
            except RuntimeError:
                pass  # The window was destroyed while the read was in progress.

        QThreadPool.globalInstance().start(read)

    def receive_poll(self, revision, state, error):
        self.poll_pending = False
        if revision != self.revision:
            return  # A synchronous refresh after a local action superseded this read.
        self.apply_snapshot(state, error)

    def refresh(self):
        self.revision += 1
        try:
            state = self.queue.snapshot(timeout=READ_TIMEOUT)
        except ERRORS as exc:
            self.apply_snapshot(None, str(exc) or type(exc).__name__)
            return
        self.apply_snapshot(state)

    def apply_snapshot(self, state, error=""):
        self.read_error = error
        if not error:
            self.state = state
        self.render()
        if error:
            return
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
                    reserve = disk_reserve.get_gib(folder)
                except (OSError, ValueError):
                    reserve = None
                try:
                    self.disk_checked.emit(folder, free, reserve)
                except RuntimeError:
                    pass

            QThreadPool.globalInstance().start(disk)

    def update_disk(self, folder, free, reserve):
        self.disk_pending = False
        self.space_path, self.space_free, self.space_time = folder, free, time.monotonic()
        self.reserve_gib = reserve
        self.show_space()

    def show_space(self):
        tr = self.words.text
        space = self.state.get("space") or {}
        path = str(space.get("path") or self.space_path)
        short_path = self.space.fontMetrics().elidedText(path, Qt.ElideMiddle, 380)
        self.space.setToolTip(path)
        if space.get("free_bytes") is not None and space.get("required_bytes") is not None:
            text = tr("可用空间 {free}，此项需要 {needed}（{path}）", free=byte_text(space["free_bytes"]),
                      needed=byte_text(space["required_bytes"]), path=short_path)
        elif self.space_free is not None:
            text = tr("可用空间 {free}（{path}）", free=byte_text(self.space_free), path=short_path)
        else:
            text = tr("每项开始前检查可用空间。")
        gib = self.reserve_gib
        if space:
            gib = (space.get("reserve_bytes") or space.get("floor_bytes") or 0) // 2**30
        if gib:
            text += "  ·  " + tr("预留 {size} GiB", size=gib)
        self.space.setText(text)

    def render(self):
        jobs = self.state.get("jobs", [])
        counts = Counter(job["state"] for job in jobs)
        running = self.state.get("running")
        paused = self.state.get("manual_pause", self.state.get("paused"))
        blocked = bool(self.state.get("space"))
        if self.read_error:
            status = "队列读取失败，正在重试"
        elif paused:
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
        self.status.setText(tr(status))
        self.status.setToolTip(self.read_error)
        if self.had_jobs != bool(jobs) or (not jobs and not self.setup_button.isChecked()):
            self.had_jobs = bool(jobs)
            self.setup_button.setChecked(not jobs)
            self.setup_button.setVisible(bool(jobs))
            self.overview.setVisible(bool(jobs))
        done = counts["completed"] + counts["kept"]
        total = len(jobs)
        self.overall.setRange(0, max(1, total))
        self.overall.setValue(done)
        percentage = 100 * done / max(1, total)
        self.percentage.setText(f"{min(99.9, percentage) if done < total else percentage:.1f}%")
        self.finished_count.setText(f"{done} / {total}")
        self.summary.setText(tr("待处理 {pending} · 处理中 {running} · 已导出 {completed} · 已沿用 {kept} · 待检查 {attention}",
                                pending=counts["pending"], running=counts["running"], completed=counts["completed"],
                                kept=counts["kept"], attention=counts["review"] + counts["failed"]))
        self.resume_button.setVisible(bool(jobs) and (paused or not running))
        self.pause_button.setVisible(bool(running and not paused))
        self.pause_button.setEnabled(bool(not self.read_error and running and not paused))
        self.resume_button.setEnabled(bool(not self.read_error and (counts["pending"] or counts["running"])
                                           and (paused or not running)))
        self.show_space()
        self.render_rows()

    def render_rows(self):
        source = self.state.get("jobs", [])
        states = FILTERS[self.state_filter.currentData()][1]
        terms = self.search.text().casefold().split()
        jobs = source
        if states:
            jobs = [job for job in jobs if job["state"] in states]
        if terms:
            def matches(job):
                text = f"{job.get('series', '')} {job.get('title', '')} {job['source']} {job.get('destination', '')}"
                text = text.casefold()
                return all(term in text for term in terms)
            jobs = [job for job in jobs if matches(job)]
        self.matches.setText(f"{len(jobs)} / {len(source)}")
        self.matches.setVisible(bool(states or terms))
        self.reset_button.setVisible(bool(states or terms))
        self.attention_button.setVisible(not (states or terms) and
                                         any(job["state"] in ("failed", "review") for job in source))
        self.table.setVisible(bool(jobs))
        self.empty.setVisible(not jobs)
        running = self.state.get("running")
        tr = self.words.text
        ids = [job["id"] for job in jobs]
        selected = self.selected_job()
        keys = []
        self.table.blockSignals(True)
        try:
            if len(jobs) != len(self.row_ids):
                self.table.setRowCount(len(jobs))
            for row, job in enumerate(jobs):
                progress = job.get("progress") or {}
                # Compare only the displayed fields. Rates and ETA still refresh in
                # show_selection even when no table cell has changed.
                key = (job["id"], job["state"], job["source"], job.get("series"), job.get("kind"),
                       job.get("series_length"), job.get("error"), job.get("reason"), running,
                       progress.get("stage"), progress.get("percent"), progress.get("stage_key"),
                       progress.get("wait_seconds"))
                keys.append(key)
                if row < len(self.row_keys) and self.row_keys[row] == key:
                    continue
                state = STATE_NAMES.get(job["state"], job["state"])
                if job["state"] == "running" and not running:
                    state = "等待恢复"
                if job["state"] == "running" and running:
                    wait = _wait_key(progress)
                    if wait:
                        state = "排队中" if wait == "gpu_light_queue" else "等待资源"
                        stage = "  ·  ".join(filter(None, [tr(WAIT_LABELS[wait]), _wait_time(progress, tr)]))
                    else:
                        stage = self.detail_text(progress.get("stage") or "")
                        if progress.get("percent") is not None:
                            stage = f"{min(100, max(0, int(progress['percent'])))}%  {stage}".strip()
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
                    if col == 1:
                        item.setForeground(QColor(self.state_colors.get(job["state"], self.state_colors["pending"])))
            if ids != self.row_ids:
                if selected and selected["id"] in ids:
                    self.table.selectRow(ids.index(selected["id"]))
                else:
                    self.table.setCurrentCell(-1, -1)
                    self.table.clearSelection()
            self.row_ids = ids
            self.visible_jobs = jobs
            self.row_keys = keys
        finally:
            self.table.blockSignals(False)
        self.show_selection()

    def show_selection(self):
        job = self.selected_job()
        self.cleanup_button.setEnabled(bool(not self.read_error and job and job["state"] == "completed"
                                           and job.get("source_cleanup") != "removed"
                                           and job.get("allow_source_cleanup") and not self.cleaning))
        active = None
        if not self.read_error and self.state.get("running"):
            active = job if job and job["state"] == "running" else next(
                (j for j in self.state.get("jobs", ()) if j["state"] == "running"), None)
        self.show_active(active)
        self.retry_button.setEnabled(bool(not self.read_error and job and job["state"] in ("failed", "review")))
        self.retry_button.setVisible(self.retry_button.isEnabled())
        self.cleanup_button.setVisible(self.cleanup_button.isEnabled())
        self.inspector.setVisible(bool(job))
        if job:
            output = job.get("effective_path") if job["state"] == "kept" else job.get("destination")
            lines = [f"{self.words.text('源文件')}  {job['source']}"]
            if output and output != job["source"]:
                lines.append(f"{self.words.text('输出文件')}  {output}")
            detail = job.get("error") or job.get("reason")
            if detail:
                lines.insert(0, self.detail_text(detail))
            lines.extend(self.detail_text(warning) for warning in job.get("warnings", ()))
            text = "\n".join(lines)
            if self.details.text() != text:
                self.details.setPlainText(text)
        else:
            self.details.clear()

    def detail_text(self, value):
        message = str(value)
        return self.words.message(REASONS.get(message, message))

    def _metering_peer(self):
        """Show another meter's progress only when this queue has one fresh candidate."""
        now = time.time()
        peers = [j for j in self.state.get("jobs", ()) if j["state"] == "running"
                 and (j.get("progress") or {}).get("stage_key") == "gpu_light"
                 and 0 <= now - (j.get("updated") or 0) <= 25]
        if len(peers) != 1:
            return []
        peer = peers[0]
        p = peer["progress"]
        done, total = p.get("completed_units"), p.get("total_units")
        if not total or done is None or not 0 < done < total:
            return []
        fields = [Path(peer["source"]).name, f"{min(99.9, 100 * done / total):.1f}%"]
        eta = p.get("stage_remaining_seconds")
        if eta is not None and eta >= 1 and (p.get("units_per_second") or 0) > 0:
            fields.append(self.words.text("前项约剩 {time}", time=clock_text(eta)))
        return fields

    def show_active(self, job):
        self.now.setVisible(bool(job))
        if not job:
            return
        p = job.get("progress") or {}
        wait = _wait_key(p)
        self.bar.setVisible(not wait)
        if wait:
            tr = self.words.text
            fields = [Path(job["source"]).name, tr(WAIT_LABELS[wait])]
            if wait == "gpu_light_queue":
                fields.extend(self._metering_peer())
            self.stage_percent.setText(_wait_time(p, tr))
            self.stage.setToolTip("  ·  ".join(fields))
            for i in (0, 2):
                if i < len(fields):
                    fields[i] = self.stage.fontMetrics().elidedText(fields[i], Qt.ElideMiddle, 210)
            self.stage.setText("  ·  ".join(fields))
            return
        percent = p.get("percent")
        if percent is None:
            self.bar.setRange(0, 0)
            self.stage_percent.clear()
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(min(100, max(0, int(percent))))
            self.stage_percent.setText(f"{self.bar.value()}%")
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
        self.stage.setToolTip("  ·  ".join(fields))
        fields[0] = self.stage.fontMetrics().elidedText(fields[0], Qt.ElideMiddle, 270)
        self.stage.setText("  ·  ".join(fields))
