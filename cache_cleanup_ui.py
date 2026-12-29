"""Review LumaFrame's disposable files without changing queue state."""
from html import escape
from pathlib import PureWindowsPath

from PySide6.QtCore import QSignalBlocker, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPushButton, QStackedWidget, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from export_progress import byte_text
from glass import colors


KINDS = {
    "picture": "画面缓存",
    "base": "基础层缓存",
    "dual": "双层封装缓存",
    "preview": "中断的试转",
    "temporary": "中断的导出",
    "legacy": "导入队列缓存",
}


def _totals(items):
    return dict(files=sum(i["files"] for i in items), size=byte_text(sum(i["bytes"] for i in items)))


def _volumes(items):
    totals = {}
    for item in items:
        volumes = item.get("volumes") or {PureWindowsPath(item["path"]).drive: item["bytes"]}
        for drive, size in volumes.items():
            if drive:
                totals[drive] = totals.get(drive, 0) + size
    return "   ·   ".join(f"{d}  {byte_text(size)}" for d, size in sorted(totals.items()))


def _paths(entry):
    return [str(p) for p in entry.get("paths") or [entry["path"]]]


class CleanupDialog(QDialog):
    completed = Signal(object)

    def __init__(self, parent, state_path=None):
        super().__init__(parent)
        self.state_path = state_path
        self.busy = self.deleting = self.changed = False
        self.items = []
        tr = self.tr_text = parent.words.text
        self.setWindowTitle(tr("清理缓存"))
        c = colors(parent.dark)
        bg, field, text, subtle, edge = c.surface, c.field, c.text, c.secondary, c.edge
        accent, selected = c.accent, c.selected
        self.setStyleSheet(f"""
            QDialog, QMessageBox {{background:{bg};}}
            QLabel {{color:{text};background:transparent;}}
            QLabel#note {{color:{subtle};font-size:13px;}}
            QLabel#capacity {{font-size:20px;font-weight:600;}}
            QLabel#drives {{font-size:13px;font-weight:600;color:{accent};}}
            QTableWidget, QLabel#message {{color:{text};background:{field};border:1px solid {edge};
                border-radius:10px;}}
            QLabel#message {{padding:18px;}}
            QTableWidget {{alternate-background-color:{bg};}}
            QTableWidget::item {{padding:0 7px;}}
            QTableWidget::indicator:unchecked {{border:1px solid {subtle};border-radius:4px;background:transparent;}}
            QTableWidget::item:selected {{color:{text};background:{selected};}}
            QHeaderView::section {{color:{subtle};background:{field};font-size:13px;
                padding:8px;border:0;border-bottom:1px solid {edge};}}
            QPushButton {{color:{text};background:{field};border:1px solid {edge};
                padding:7px 12px;min-height:20px;border-radius:8px;}}
            QPushButton:enabled:hover, QPushButton:focus {{border-color:{accent};}}
            QPushButton#remove:enabled {{background:{bg};color:{c.error};border-color:{c.error};font-weight:600;}}
            QPushButton#remove:enabled:hover, QPushButton#remove:focus {{background:{c.error};color:{bg};}}
            QPushButton:disabled {{color:{subtle};}}
        """)

        def button(caption, callback):
            control = QPushButton(tr(caption))
            control.setAutoDefault(False)
            control.clicked.connect(callback)
            return control

        box = QVBoxLayout(self)
        box.setContentsMargins(22, 18, 22, 18)
        box.setSpacing(12)
        header = QHBoxLayout()
        self.headline = QLabel()
        self.headline.setObjectName("capacity")
        self.headline.setWordWrap(True)
        header.addWidget(self.headline, 1)
        self.refresh_button = button("重新扫描", self.refresh)
        header.addWidget(self.refresh_button)
        box.addLayout(header)
        note = QLabel(tr("保留原片、成片、字幕和可续跑的缓存。"))
        note.setObjectName("note")
        note.setWordWrap(True)
        box.addWidget(note)
        self.drives = QLabel()
        self.drives.setObjectName("drives")
        self.drives.setTextFormat(Qt.PlainText)
        self.drives.setWordWrap(True)
        box.addWidget(self.drives)

        self.body = QStackedWidget()
        self.message = QLabel()
        self.message.setObjectName("message")
        self.message.setWordWrap(True)
        self.message.setAlignment(Qt.AlignCenter)
        self.body.addWidget(self.message)
        self.table = QTableWidget(0, 3)
        self.table.setAccessibleName(tr("可清理的缓存"))
        self.table.setHorizontalHeaderLabels([tr("缓存类型"), tr("文件路径"), tr("大小")])
        self.table.horizontalHeaderItem(2).setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(39)
        columns = self.table.horizontalHeader()
        columns.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        columns.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        columns.setSectionResizeMode(1, QHeaderView.Stretch)
        columns.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.itemChanged.connect(self.update_selection)
        self.body.addWidget(self.table)
        box.addWidget(self.body, 1)

        actions = QHBoxLayout()
        self.toggle_button = button("全选", self.toggle_all)
        actions.addWidget(self.toggle_button)
        self.selection = QLabel()
        self.selection.setWordWrap(True)
        actions.addWidget(self.selection, 1)
        self.close_button = button("关闭", self.reject)
        actions.addWidget(self.close_button)
        self.remove_button = button("清理所选", self.remove)
        self.remove_button.setObjectName("remove")
        actions.addWidget(self.remove_button)
        box.addLayout(actions)
        self.completed.connect(self.finish, Qt.QueuedConnection)
        available = self.screen().availableGeometry()
        self.resize(min(760, available.width() - 16), min(464, available.height() - 48))
        self.refresh()

    def reject(self):
        if not self.deleting:
            super().reject()

    def _message(self, title, detail):
        self.headline.setText(title)
        self.message.setText(detail)
        self.drives.hide()
        self.body.setCurrentWidget(self.message)
        self.toggle_button.hide()
        self.selection.clear()
        self.remove_button.setEnabled(False)

    def refresh(self):
        if not self.busy:
            self._start(None)

    def _start(self, batch):
        tr = self.tr_text
        self.busy = True
        self.deleting = batch is not None
        self.refresh_button.setEnabled(False)
        self.close_button.setEnabled(not self.deleting)
        self._message(tr("正在复核所选缓存…" if self.deleting else "正在扫描缓存…"),
                      tr("正在清理，请稍候。" if self.deleting else "扫描不会删除任何文件。"))
        state = self.state_path

        def work():
            try:
                import cache_cleanup
                result = cache_cleanup.scan(state) if batch is None else cache_cleanup.clean(batch, state)
            except Exception:
                result = None
            try:
                self.completed.emit(result)
            except RuntimeError:
                pass  # The user closed the dialog during a read-only scan.

        QThreadPool.globalInstance().start(work)

    @Slot(object)
    def finish(self, result):
        tr = self.tr_text
        deleting = self.deleting
        self.busy = self.deleting = False
        self.refresh_button.setEnabled(True)
        self.close_button.setEnabled(True)
        self.items = []
        self.table.setRowCount(0)
        if result is None:
            self._message(tr("清理未完成" if deleting else "扫描未完成"), tr("请检查磁盘和文件权限，然后重新扫描。"))
        elif deleting:
            self.changed |= bool(result["files"])
            self._message(tr("已释放 {size}", size=byte_text(result["bytes"])),
                          tr("已删除 {files} 个文件，跳过 {skipped} 项。", **result))
        elif not result:
            self._message(tr("没有可清理的缓存"), tr("未发现可安全删除的临时文件。"))
        else:
            self.items = result
            self.headline.setText(tr("{files} 个文件，预计可释放 {size}", **_totals(result)))
            self.drives.setText(_volumes(result))
            self.drives.setVisible(bool(self.drives.text()))
            with QSignalBlocker(self.table):
                self.table.setRowCount(len(result))
                for row, entry in enumerate(result):
                    kind = QTableWidgetItem(tr(KINDS.get(entry["kind"], "临时文件")))
                    kind.setCheckState(Qt.Unchecked)
                    path = QTableWidgetItem(str(entry["path"]))
                    paths = _paths(entry)
                    path.setToolTip("<qt>" + "<br>".join(map(escape, paths)) + "</qt>")
                    path.setData(Qt.AccessibleDescriptionRole, "\n".join(paths))
                    size = QTableWidgetItem(byte_text(entry["bytes"]))
                    size.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    for col, item in enumerate((kind, path, size)):
                        self.table.setItem(row, col, item)
            self.body.setCurrentWidget(self.table)
            self.toggle_button.show()
            self.update_selection()

    def selected(self):
        return [entry for row, entry in enumerate(self.items) if self.table.item(row, 0).checkState() == Qt.Checked]

    def update_selection(self):
        checked = self.selected()
        self.toggle_button.setText(self.tr_text("取消全选" if len(checked) == len(self.items) else "全选"))
        self.selection.setText(self.tr_text("已选 {files} 个文件 · {size}", **_totals(checked)))
        self.remove_button.setEnabled(bool(checked) and not self.busy)

    def toggle_all(self):
        state = Qt.Unchecked if len(self.selected()) == len(self.items) else Qt.Checked
        with QSignalBlocker(self.table):
            for row in range(len(self.items)):
                self.table.item(row, 0).setCheckState(state)
        self.update_selection()

    def confirm(self, batch):
        tr = self.tr_text
        box = QMessageBox(QMessageBox.Warning, tr("清理缓存"),
                          tr("永久删除所选的 {files} 个缓存文件（{size}）？", **_totals(batch)), parent=self)
        box.setTextFormat(Qt.PlainText)
        box.setInformativeText((_volumes(batch) + "\n\n" + tr("此操作无法撤销。已变化或正在使用的缓存会跳过。")).strip())
        box.setDetailedText("\n".join(p for entry in batch for p in _paths(entry)))
        cancel = box.addButton(tr("取消"), QMessageBox.RejectRole)
        remove = box.addButton(tr("永久删除"), QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is remove

    def remove(self):
        if self.busy:
            return
        batch = self.selected()
        if batch:
            self.busy = True
            try:
                confirmed = self.confirm(batch)
            finally:
                self.busy = False
            if confirmed:
                self._start(batch)


def show_cleanup(parent, state_path=None):
    dialog = CleanupDialog(parent, state_path)
    try:
        dialog.exec()
        return dialog.changed
    finally:
        dialog.deleteLater()
