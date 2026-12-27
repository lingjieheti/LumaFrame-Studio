"""In-window controls backed by the regular Windows resizable frame."""

import ctypes
from ctypes import wintypes
from PySide6.QtCore import Qt, QPoint, QPointF, QRectF
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QHBoxLayout, QPushButton, QWidget

import glass


class CaptionButton(QPushButton):
    def __init__(self, action):
        super().__init__()
        self.action = action
        self.setObjectName("window" + action)
        self.setFixedSize(39, 31)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_Hover)
        self.keyboard_focus = False

    def focusInEvent(self, event):
        self.keyboard_focus = event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason)
        super().focusInEvent(event)

    def mousePressEvent(self, event):
        self.keyboard_focus = False
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        self.keyboard_focus = True
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        win = self.window()
        active = self.underMouse() or self.isDown()
        red = self.action == "Close" and active
        area = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        if active:
            if red:
                tone = QColor("#b42a43" if self.isDown() else "#df3543")
            else:
                tone = QColor(110, 156, 255, 119 if self.isDown() else 64)
            painter.fillPath(glass.rounded(area, 14), tone)
        if self.hasFocus() and self.keyboard_focus:
            painter.setPen(QPen(QColor("#b5daff" if win.dark else "#2647bb"), 1.8))
            painter.drawRoundedRect(area, 14, 14)
        ink = "#ffffff" if red else ("#e8f2ff" if win.dark else "#1b3053")
        painter.setPen(QPen(QColor(ink), 1.45, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.translate(area.center() + QPointF(0, int(self.isDown())))
        if self.action == "Close":
            painter.drawLine(QPointF(-5, -5), QPointF(5, 5))
            painter.drawLine(QPointF(-5, 5), QPointF(5, -5))
        elif self.action == "Minimize":
            painter.drawLine(QPointF(-5, 0), QPointF(5, 0))
        elif win.isMaximized():
            painter.drawRoundedRect(QRectF(-5.5, -2.5, 8, 8), 1, 1)
            painter.drawPolyline([QPointF(-2.5, -3), QPointF(-2.5, -5.5), QPointF(5.5, -5.5),
                                  QPointF(5.5, 2.5), QPointF(3, 2.5)])
        else:
            painter.drawRoundedRect(QRectF(-5, -5, 10, 10), 1.5, 1.5)


class CaptionBar(QWidget):
    def __init__(self, studio):
        super().__init__()
        self.setFixedSize(125, 39)
        row = QHBoxLayout(self)
        row.setContentsMargins(4, 4, 4, 4)
        row.setSpacing(0)
        self.minimize_button = CaptionButton("Minimize")
        self.maximize_button = CaptionButton("Maximize")
        self.close_button = CaptionButton("Close")
        self.minimize_button.clicked.connect(studio.showMinimized)
        self.maximize_button.clicked.connect(self.toggle_zoom)
        self.close_button.clicked.connect(studio.close)
        for button in (self.minimize_button, self.maximize_button, self.close_button):
            row.addWidget(button)

    def toggle_zoom(self):
        win = self.window()
        if win.isMaximized():
            win.showNormal()
        else:
            win.showMaximized()

    def refresh(self):
        win = self.window()
        for button, text in ((self.minimize_button, "最小化"), (self.close_button, "关闭"),
                             (self.maximize_button, "还原窗口" if win.isMaximized() else "最大化")):
            name = win.words.text(text)
            button.setAccessibleName(name)
            button.setToolTip(name)
            button.update()

    def paintEvent(self, event):
        win = self.window()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(.5, 1.5, -.5, -1.5)
        path = glass.rounded(r, 18)
        if glass.opaque(win):
            p.fillPath(path, QColor("#233246" if win.dark else "#eaf1f9"))
            p.setPen(QPen(QColor("#637293" if win.dark else "#9cabca"), 1))
            p.drawPath(path)
        else:
            glass.lift(p, path, win.dark, .55)
            stops = [(0, "#a3344c74"), (1, "#804a4176")] if win.dark else [(0, "#d4ffffff"), (1, "#9edbe4ff")]
            p.fillPath(path, glass.gradient(r, stops))
            glass.lens_edge(p, r, 18, win.dark)


class MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("screen", wintypes.RECT),
                ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


class WindowFrame:
    """Remove only the non-client painting. Keep the OS title, system menu and sizing styles."""

    def __init__(self, studio):
        self.win = studio
        self.enabled = QApplication.platformName() == "windows"
        self.attached = None
        if self.enabled:
            self.user = ctypes.WinDLL("user32")
            self.user.MonitorFromWindow.restype = wintypes.HMONITOR
            self.user.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
            self.user.GetMonitorInfoW.argtypes = (wintypes.HMONITOR, ctypes.POINTER(MonitorInfo))
            self.user.IsZoomed.argtypes = (wintypes.HWND,)
            self.user.ScreenToClient.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.POINT))
            self.user.SetWindowPos.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                               ctypes.c_int, ctypes.c_int, wintypes.UINT)

    def attach(self):
        if not self.enabled:
            return
        hwnd = int(self.win.winId())
        if hwnd != self.attached:
            self.attached = hwnd
            # SWP_FRAMECHANGED refreshes the initial frame after Qt attaches its event dispatch.
            scale = self.win.devicePixelRatioF()
            width, height = round(self.win.width() * scale), round(self.win.height() * scale)
            flags = 0x36  # FRAMECHANGED | NOMOVE | NOZORDER | NOACTIVATE
            if self.win.isMaximized() or self.win.isMinimized():
                flags |= 0x01  # NOSIZE
            if not self.user.SetWindowPos(hwnd, None, 0, 0, width, height, flags):
                self.enabled = False
                for bar in self.win.caption_bars:
                    bar.hide()

    def handle(self, message):
        msg = wintypes.MSG.from_address(int(message))
        if msg.hWnd != self.attached:
            return None
        if msg.message == 0x0024:  # WM_GETMINMAXINFO: don't add the original frame to the Qt minimum.
            limits = (wintypes.POINT * 5).from_address(msg.lParam)
            scale = self.win.devicePixelRatioF()
            limits[3].x = round(self.win.minimumWidth() * scale)
            limits[3].y = round(self.win.minimumHeight() * scale)
            return 0
        if msg.message == 0x0083:  # WM_NCCALCSIZE, first field is RECT in both forms.
            if self.user.IsZoomed(msg.hWnd):
                mi = MonitorInfo(ctypes.sizeof(MonitorInfo))
                monitor = self.user.MonitorFromWindow(msg.hWnd, 2)
                if self.user.GetMonitorInfoW(monitor, ctypes.byref(mi)):
                    r = wintypes.RECT.from_address(msg.lParam)
                    r.left, r.top = mi.work.left, mi.work.top
                    r.right, r.bottom = mi.work.right, mi.work.bottom
            return 0
        if msg.message == 0x0084:  # WM_NCHITTEST, signed virtual desktop coordinates
            point = wintypes.POINT(ctypes.c_short(msg.lParam).value, ctypes.c_short(msg.lParam >> 16).value)
            if self.user.ScreenToClient(msg.hWnd, ctypes.byref(point)):
                scale = self.win.devicePixelRatioF()
                return self.hit_test(QPoint(int(point.x / scale), int(point.y / scale)))
        return None

    def hit_test(self, pt):
        win = self.win
        if not win.isMaximized():
            x = 0 if pt.x() < 7 else (2 if pt.x() >= win.width() - 7 else 1)
            y = 0 if pt.y() < 7 else (2 if pt.y() >= win.height() - 7 else 1)
            if x != 1 or y != 1:
                # HTTOPLEFT ... HTBOTTOMRIGHT
                return ((13, 12, 14), (10, 1, 11), (16, 15, 17))[y][x]
        bar = win.caption_bars[win.stack.currentIndex()]
        if pt.y() < bar.mapTo(win, QPoint(0, bar.height())).y():
            child = win.childAt(pt)
            if child is bar or isinstance(child, QPushButton):
                return 1  # HTCLIENT
            return 2  # HTCAPTION: system move, double-click, right-click menu and drag snap
        return 1
