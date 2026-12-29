"""Drive-specific reserve settings shared by the workspace and library."""
import shutil

from PySide6.QtCore import QDir, Qt, QThreadPool, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractSpinBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QPushButton, QSpinBox, QVBoxLayout,
)

import disk_reserve
from glass import Select, colors


def _drives():
    return [drive.absoluteFilePath() for drive in QDir.drives()]


class ReserveDialog(QDialog):
    measured = Signal(str, object)

    def __init__(self, parent, folder=""):
        super().__init__(parent)
        tr = self.tr_text = parent.words.text
        self.setWindowTitle(tr("预留空间"))
        self.dark = parent.dark
        c = colors(self.dark)
        bg, field, text, subtle, edge = c.surface, c.field, c.text, c.secondary, c.edge
        accent, ink, warning = c.accent, c.canvas if self.dark else "#ffffff", c.warning
        self.setStyleSheet(f"""
            QDialog {{background:{bg};}}
            QLabel {{color:{text};background:transparent;}}
            QLabel#note {{color:{subtle};font-size:13px;}}
            QLabel#capacity {{font-size:23px;font-weight:650;}}
            QLabel#remaining {{color:{c.positive};font-weight:600;}}
            QLabel#error {{color:{warning};}}
            QPushButton, QComboBox, QSpinBox {{color:{text};background:{field};border:1px solid {edge};
                padding:7px 12px;min-height:20px;border-radius:8px;}}
            QComboBox, QComboBox:focus {{padding-right:28px;}}
            QComboBox::drop-down {{border:0;width:25px;}}
            QComboBox::down-arrow {{width:0;height:0;}}
            QComboBox QAbstractItemView {{background:{bg};color:{text};selection-background-color:{accent};
                selection-color:{ink};border:1px solid {edge};}}
            QSpinBox QLineEdit {{background:transparent;color:{text};padding:0;border:0;}}
            QPushButton:enabled:hover, QPushButton:focus, QComboBox:focus, QSpinBox:focus {{border-color:{accent};}}
            QPushButton#save:enabled {{background:{accent};color:{ink};border-color:{accent};font-weight:600;}}
            QPushButton:disabled {{color:{subtle};}}
        """)
        box = QVBoxLayout(self)
        box.setContentsMargins(22, 20, 22, 20)
        box.setSpacing(10)
        self.capacity = QLabel()
        self.capacity.setObjectName("capacity")
        box.addWidget(self.capacity)
        self.remaining = QLabel()
        self.remaining.setObjectName("remaining")
        self.remaining.setWordWrap(True)
        box.addWidget(self.remaining)
        fields = QGridLayout()
        fields.setHorizontalSpacing(14)
        fields.setVerticalSpacing(5)
        self.drive = Select()
        self.amount = QSpinBox()
        self.amount.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.amount.setRange(0, disk_reserve.MAX_GIB)
        self.amount.setSuffix(" GiB")
        for col, (widget, title) in enumerate(((self.drive, "输出磁盘"), (self.amount, "至少保留"))):
            label = QLabel(tr(title))
            label.setBuddy(widget)
            widget.setAccessibleName(label.text())
            fields.addWidget(label, 0, col)
            fields.addWidget(widget, 1, col)
            fields.setColumnStretch(col, 1)
        box.addSpacing(5)
        box.addLayout(fields)
        for source in ("按磁盘分别保存。设为 0 可取消额外预留。", "空间不足时，片库暂停并保留进度，单片导出和试转停止。"):
            label = QLabel(tr(source))
            label.setObjectName("note")
            label.setWordWrap(True)
            box.addWidget(label)
        self.error = QLabel()
        self.error.setObjectName("error")
        self.error.setWordWrap(True)
        self.error.hide()
        box.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton(tr("放弃更改"))
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        self.save = QPushButton(tr("保存设置"))
        self.save.setDefault(True)
        self.save.setObjectName("save")
        self.save.clicked.connect(self.save_value)
        actions.addWidget(self.save)
        box.addLayout(actions)

        self.probes = set()
        self.measured.connect(self.got_space)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.probe)
        self.clock.start(5000)
        preferred = ""
        for path in ([folder] if folder else []) + _drives():
            try:
                root = disk_reserve.volume(path)
            except (OSError, ValueError):
                continue
            if self.drive.findData(root) < 0:
                self.drive.addItem(root, root)
            # With no destination yet, show a configured drive first.
            if not preferred:
                try:
                    if path == folder or disk_reserve.get_gib(root):
                        preferred = root
                except (OSError, ValueError):
                    pass
        self.drive.setCurrentIndex(max(0, self.drive.findData(preferred)))
        self.load_drive()
        self.drive.currentIndexChanged.connect(self.load_drive)
        self.amount.valueChanged.connect(self.show_budget)
        self.setMinimumWidth(448)
        self.amount.setFocus()
        self.amount.selectAll()

    def load_drive(self):
        root = self.drive.currentData()
        self.free = None
        self.remaining.clear()
        self.error.hide()
        self.amount.setEnabled(False)
        self.save.setEnabled(False)
        self.capacity.setText(self.tr_text("正在读取可用空间…" if root else "无法读取磁盘容量"))
        if not root:
            return
        self.probe()
        try:
            value = disk_reserve.get_gib(root)
        except (OSError, ValueError):
            self.amount.clear()
            self.error.setText(self.tr_text("无法读取预留设置。"))
            self.error.show()
            return
        self.amount.setEnabled(True)
        self.amount.setValue(value)
        self.save.setEnabled(True)

    def probe(self):
        root = self.drive.currentData()
        if not root or root in self.probes:
            return
        self.probes.add(root)

        def measure():
            try:
                free = shutil.disk_usage(root).free
            except OSError:
                free = None
            try:
                self.measured.emit(root, free)
            except RuntimeError:
                pass  # The user closed the dialog during the read.

        QThreadPool.globalInstance().start(measure)

    def got_space(self, root, free):
        self.probes.discard(root)
        if root != self.drive.currentData():
            return
        self.free = free
        self.capacity.setText(self.tr_text("无法读取磁盘容量") if free is None else
                              self.tr_text("可用 {free} GiB", free=f"{free / 2**30:,.1f}"))
        self.show_budget()

    def show_budget(self):
        if self.free is None or not self.amount.isEnabled():
            self.remaining.clear()
            return
        usable = self.free / 2**30 - self.amount.value()
        self.remaining.setStyleSheet("" if usable >= 0 else f"color:{colors(self.dark).warning};")
        self.remaining.setText(self.tr_text("扣除预留后可用 {size} GiB", size=f"{usable:,.1f}") if usable >= 0
                               else self.tr_text("当前可用空间不足以满足预留值。"))

    def save_value(self):
        if not self.save.isEnabled():
            return
        root, value = self.drive.currentData(), self.amount.value()
        try:
            disk_reserve.set_gib(root, value)
            if disk_reserve.get_gib(root) != value:
                raise ValueError
        except (OSError, ValueError):
            self.error.setText(self.tr_text("未能保存预留设置，请重试。"))
            self.error.show()
            return
        self.accept()


def edit_reserve(parent, folder):
    dialog = ReserveDialog(parent, folder)
    try:
        return dialog.exec() == QDialog.Accepted
    finally:
        dialog.deleteLater()
