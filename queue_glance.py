"""Read-only, low-frequency library summary for the workspace sidebar."""

from contextlib import closing
from pathlib import Path
import sqlite3

from PySide6.QtCore import Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout

from library_runner import default_state_path


def read_counts(path):
    """Do not initialize a library, open a worker lock or deserialize media records."""
    path = Path(path)
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
        return dict(db.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state"))


class QueueGlance(QPushButton):
    sampled = Signal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("queueGlance")
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(128)
        self.setFocusPolicy(Qt.StrongFocus)
        self.counts = {}
        self.pending = False
        self.path = default_state_path()
        self.words = parent.window().words
        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.refresh)
        self.sampled.connect(self.receive)
        self.hide()
        box = QVBoxLayout(self)
        box.setContentsMargins(14, 11, 14, 12)
        box.setSpacing(5)
        head = QHBoxLayout()
        self.title = QLabel()
        head.addWidget(self.title)
        head.addStretch()
        head.addWidget(QLabel("↗"))
        box.addLayout(head)
        self.ratio = QLabel()
        self.ratio.setObjectName("glanceRatio")
        box.addWidget(self.ratio)
        self.bar = QProgressBar()
        self.bar.setFixedHeight(5)
        self.bar.setTextVisible(False)
        box.addWidget(self.bar)
        self.detail = QLabel()
        box.addWidget(self.detail)
        for child in self.findChildren(QLabel) + [self.bar]:
            child.setAttribute(Qt.WA_TransparentForMouseEvents)

    def monitor(self, enabled):
        if enabled and not self.timer.isActive():
            self.timer.start()
            self.refresh()
        elif not enabled:
            self.timer.stop()
            self.hide()

    def refresh(self):
        if self.pending:
            return
        self.pending = True
        path = self.path

        def read():
            try:
                counts = read_counts(path)
            except (OSError, sqlite3.Error):
                counts = None
            try:
                self.sampled.emit(counts)
            except RuntimeError:  # Closed while the filesystem was answering.
                pass
        QThreadPool.globalInstance().start(read)

    def receive(self, counts):
        self.pending = False
        if counts is not None and counts == self.counts and self.isVisible():
            return
        self.counts = counts
        self.display(self.words)

    def display(self, words):
        self.words = words
        counts = self.counts or {}
        total = sum(counts.values())
        self.setVisible(bool(total and self.timer.isActive()))
        if not total:
            return
        done = counts.get("completed", 0) + counts.get("kept", 0)
        attention = counts.get("review", 0) + counts.get("failed", 0)
        tr = words.text
        self.title.setText(tr("片库进度"))
        self.ratio.setText(f"{done} / {total}")
        self.bar.setRange(0, total)
        self.bar.setValue(done)
        note = tr("待检查 {n}", n=attention) if attention else tr("剩余 {n}", n=total - done)
        self.detail.setText(note)
        self.detail.setObjectName("attention" if attention else "muted")
        self.detail.style().polish(self.detail)
        tip = tr("已导出 {exported} · 已沿用 {kept}", exported=counts.get("completed", 0),
                 kept=counts.get("kept", 0))
        self.setToolTip(tip + "  ·  Ctrl+L")
        self.setAccessibleName(f"{self.title.text()}  {done} / {total}  {note}")
        self.setAccessibleDescription(self.toolTip())
