"""Locally painted glass surfaces for the desktop workspace."""

import sys
from pathlib import Path

from PySide6.QtCore import Qt, QRectF, QPointF, QEasingCurve, QVariantAnimation, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRadialGradient
from PySide6.QtWidgets import QWidget, QPushButton, QComboBox, QStyle, QLabel

ASSETS = Path(__file__).resolve().parent / "assets"


def system_effects():
    """Return the desktop transparency and animation preferences without changing them."""
    if sys.platform != "win32":
        return True, True
    import ctypes
    from ctypes import wintypes
    import winreg

    transparent = animated = True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            transparent = bool(winreg.QueryValueEx(key, "EnableTransparency")[0])
    except OSError:
        pass

    class HighContrast(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwFlags", wintypes.DWORD), ("lpszDefaultScheme", wintypes.LPWSTR)]

    # SPI_GETCLIENTAREAANIMATION and SPI_GETHIGHCONTRAST.
    spi = ctypes.windll.user32.SystemParametersInfoW
    enabled = wintypes.BOOL()
    if spi(0x1042, 0, ctypes.byref(enabled), 0):
        animated = bool(enabled.value)
    contrast = HighContrast()
    contrast.cbSize = ctypes.sizeof(contrast)
    if spi(0x42, contrast.cbSize, ctypes.byref(contrast), 0) and contrast.dwFlags & 1:
        transparent = animated = False
    return transparent, animated


def opaque(win):
    return getattr(win, "solid", False) or not getattr(win, "allow_transparency", True)


def gradient(rect, stops):
    g = QLinearGradient(rect.topLeft(), rect.bottomRight())
    for at, color in stops:
        g.setColorAt(at, QColor(color))
    return g


def rounded(rect, radius):
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    return path


def rim(p, path, rect, strength=1.0):
    # Uneven reflections at opposing tangents give the edge volume without a white outline.
    g = QLinearGradient(rect.topLeft(), rect.bottomRight())
    for at, rgb, alpha in (
        (0, (255, 255, 255), 224), (.30, (238, 245, 255), 142),
        (.53, (118, 138, 184), 24), (.79, (212, 222, 249), 66), (1, (248, 251, 255), 160),
    ):
        g.setColorAt(at, QColor(*rgb, int(alpha * strength)))
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QBrush(g), 1))
    p.drawPath(path)


def bloom(p, rect, cx, cy, radius, color):
    glow = QRadialGradient(rect.left() + cx * rect.width(), rect.top() + cy * rect.height(), radius)
    glow.setColorAt(0, color)
    glow.setColorAt(1, QColor(color.red(), color.green(), color.blue(), 0))
    p.fillRect(rect, glow)


def lens_edge(p, rect, radius, dark, strength=1.0):
    """Opposing glints, a dark contact edge, and a soft inner reflection."""
    p.save()
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(11, 21, 65, int((78 if dark else 37) * strength)), 1))
    p.drawPath(rounded(rect, radius))
    inset = rect.adjusted(.8, .8, -.8, -.8)
    if not inset.isEmpty():
        edge = rounded(inset, max(0, radius - .8))
        g = QLinearGradient(inset.topLeft(), inset.bottomRight())
        for at, alpha in ((0, 255), (.18, 156), (.48, 24), (.78, 82), (1, 216)):
            g.setColorAt(at, QColor(244, 251, 255, round(alpha * strength * (.56 if dark else 1))))
        p.setPen(QPen(QBrush(g), 1.1))
        p.drawPath(edge)
        p.setClipPath(edge, Qt.IntersectClip)
        light = QLinearGradient(inset.topLeft(), inset.bottomLeft())
        fade = min(.22, 7 / inset.height())
        for at, alpha in ((0, 72), (fade, 0), (1 - fade, 0), (1, 40)):
            light.setColorAt(at, QColor(238, 248, 255, round(alpha * strength * (.42 if dark else 1))))
        p.fillRect(inset, light)
    p.restore()


def lift(p, path, dark, strength=1.0):
    """A short falloff for controls, without a live blur effect on their text."""
    for offset, alpha in ((2.5, 10), (1.6, 15), (.8, 20)):
        p.fillPath(path.translated(0, offset), QColor(7, 17, 57, round(alpha * strength * (1.6 if dark else 1))))


def motion_allowed(widget):
    win = widget.window()
    return (not opaque(win) and getattr(win, "allow_motion", True)
            and widget.style().styleHint(QStyle.SH_Widget_Animate, None, widget))


def ink(p, name, x, y, color):
    p.save()
    p.translate(x, y)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor(color), 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))

    def line(*pts):
        path = QPainterPath(QPointF(*pts[0]))
        for pt in pts[1:]:
            path.lineTo(QPointF(*pt))
        p.drawPath(path)

    if name == "studio":
        p.drawRoundedRect(QRectF(1, 3, 17, 14), 3, 3)
        line((5, 8), (8, 8))
        line((5, 12), (10, 12))
        line((13, 5), (13, 15))
    elif name == "library":
        for x in (2, 10.5):
            for y in (2, 10.5):
                p.drawRoundedRect(QRectF(x, y, 6, 6), 1.25, 1.25)
    elif name == "copy":
        p.drawRoundedRect(QRectF(6, 6, 10.5, 11), 2, 2)
        line((3, 13), (2.5, 13), (2.5, 2.5), (13, 2.5), (13, 3))
    elif name == "preview":
        line((5.5, 3.5), (15.5, 9.5), (5.5, 15.5), (5.5, 3.5))
    elif name == "sun":
        p.drawEllipse(QPointF(9.5, 9.5), 3.6, 3.6)
        p.translate(9.5, 9.5)
        for _ in range(8):
            line((0, 6.6), (0, 8.6))
            p.rotate(45)
    elif name == "moon":
        q = QPainterPath(QPointF(8.2, 2.2))
        q.cubicTo(5.2, 8.0, 11.5, 14.2, 17.2, 11.1)
        q.cubicTo(15.8, 18.4, 5.8, 19.2, 2.9, 12.9)
        q.cubicTo(.6, 7.9, 3.8, 2.9, 8.2, 2.2)
        p.drawPath(q)
    elif name == "history":
        p.drawArc(QRectF(2, 2, 15, 15), -136 * 16, 292 * 16)
        line((1, 4), (2, 8), (6, 7))
        line((10, 6), (10, 10), (13, 12))
    elif name == "design":
        for a, b in [(5, 7), (10, 13), (15, 6)]:
            line((2, a), (17, a))
            p.setBrush(QColor(color))
            p.drawEllipse(QPointF(b, a), 2, 2)
    elif name == "gpu":
        p.drawRoundedRect(QRectF(4, 4, 11, 11), 2, 2)
        p.drawRoundedRect(QRectF(7.2, 7.2, 4.6, 4.6), 1, 1)
        for n in (6, 10, 14):
            line((n, 1.5), (n, 3.5))
            line((n, 15.5), (n, 17.5))
            line((1.5, n), (3.5, n))
            line((15.5, n), (17.5, n))
    elif name == "heart":
        q = QPainterPath(QPointF(10, 16))
        q.cubicTo(-5, 7, 5, -1, 10, 6)
        q.cubicTo(15, -1, 25, 7, 10, 16)
        p.drawPath(q)
    elif name == "add":
        line((3, 9), (16, 9))
        line((9.5, 2.5), (9.5, 15.5))
    elif name == "link":
        p.drawRoundedRect(QRectF(2, 6, 12, 11), 2, 2)
        line((9, 2), (17, 2), (17, 10))
        line((8, 11), (17, 2))
    elif name == "go":
        line((3, 9), (16, 9))
        line((10, 3), (16, 9), (10, 15))
    elif name == "folder":
        line((2, 6), (2, 4), (8, 4), (10, 6), (17, 6), (17, 15), (2, 15), (2, 6))
    elif name == "help":
        p.drawEllipse(QRectF(2, 2, 15, 15))
        p.drawText(QRectF(2, 0, 15, 18), Qt.AlignCenter, "?")
    p.restore()


class GlassButton(QPushButton):
    def __init__(self, text, icon="", role="plain"):
        super().__init__(text)
        self.icon_name, self.role, self.selected = icon, role, False
        self.setCursor(Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setFixedHeight(41)
        self.setFocusPolicy(Qt.StrongFocus)
        self._hover = 0.0
        self._light = QPointF()
        self._keyboard_focus = False
        self._transition = QVariantAnimation(self)
        self._transition.setEasingCurve(QEasingCurve.OutCubic)
        self._transition.valueChanged.connect(self._set_hover)

    def _set_hover(self, value):
        self._hover = value
        self.update()

    def stop_motion(self):
        self._transition.stop()
        self._set_hover(float(self.isEnabled() and self.underMouse()))

    def _animate_hover(self, target):
        self._transition.stop()
        if not motion_allowed(self):
            self._set_hover(target)
            return
        self._transition.setStartValue(self._hover)
        self._transition.setEndValue(target)
        self._transition.setDuration(125 if target else 160)
        self._transition.start()

    def enterEvent(self, event):
        super().enterEvent(event)
        self._light = event.position()
        if self.isEnabled():
            self._animate_hover(1.0)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._animate_hover(0.0)

    def mouseMoveEvent(self, event):
        if self.isEnabled() and motion_allowed(self):
            self._light = event.position()
            self.update()
        super().mouseMoveEvent(event)

    def focusInEvent(self, event):
        self._keyboard_focus = event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason)
        super().focusInEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            self._keyboard_focus = True
            self.update()
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        self._keyboard_focus = False
        super().mousePressEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        win = self.window()
        dark, solid = getattr(win, "dark", False), opaque(win)
        enabled, down = self.isEnabled(), self.isDown()
        hover = self._hover if enabled else 0
        nav, hero, primary = self.role == "nav", self.role == "hero", self.role == "primary"
        rect = QRectF(self.rect()).adjusted(2.5, 2.5 + int(down), -2.5, -3.5)
        radius = min(rect.height(), rect.width()) / 2
        path = rounded(rect, radius)
        text = "#d7e3f4" if dark else "#2c3e57"
        if primary or hero:
            text = "#ffffff"
        if self.selected:
            text = "#d8ebff" if dark else "#103f9e"
        if not enabled:
            text = "#c5cce0" if hero else ("#abb6ce" if dark else "#59667d")
        density = max(0, min(100, getattr(win, "density", 45)))
        if not nav or self.selected or hover:
            if solid:
                if primary and enabled:
                    fill = "#235cc7"
                elif hero:
                    fill = "#30394b"
                elif nav and self.selected:
                    fill = "#203e62" if dark else "#dfecff"
                else:
                    fill = "#233246" if dark else "#eaf1f9"
                p.fillPath(path, QColor(fill))
                p.setPen(QPen(QColor("#666b82" if dark else "#a4a9bc"), 1))
                p.drawPath(path)
            elif nav:
                # The rail paints a single continuous selection under the native buttons.
                if hover and not self.selected:
                    p.fillPath(path, QColor(205, 223, 255, round((32 if dark else 92) * hover)))
            else:
                self._paint_lens(p, rect, path, radius, dark, density, enabled, hero, primary)
            if hover and enabled:
                p.save()
                p.setClipPath(path)
                if not motion_allowed(self):
                    p.fillPath(path, QColor(120, 128, 168, round(28 * hover)))
                else:
                    light = QRadialGradient(self._light, max(44, rect.width() * .58))
                    light.setColorAt(0, QColor(255, 255, 255, round((18 if hero or primary or dark else 54) * hover)))
                    light.setColorAt(1, QColor(255, 255, 255, 0))
                    p.fillRect(rect, light)
                    light.setColorAt(0, QColor(255, 255, 255, round(205 * hover)))
                    p.setPen(QPen(QBrush(light), 2))
                    p.setBrush(Qt.NoBrush)
                    p.drawPath(path)
                p.restore()
        if down:
            p.fillPath(path, QColor(14, 17, 44, 37))
        if self.hasFocus() and self._keyboard_focus:
            outer = rect.adjusted(-1.5, -1.5, 1.5, 1.5)
            p.setPen(QPen(QColor("#aebfff" if dark or hero else "#4e5eb0"), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(outer, radius + 1.5, radius + 1.5)

        font = QFont(self.font())
        font.setPixelSize(14)
        font.setWeight(QFont.DemiBold if primary or self.selected or hero else QFont.Medium)
        p.setFont(font)
        p.setPen(QColor(text))
        icon_space = (30 if nav else 26) if self.icon_name else 0
        pad = 14 if nav else 9
        available = self.width() - 2 * pad - icon_space
        label = p.fontMetrics().elidedText(self.text(), Qt.ElideRight, max(1, available))
        width = p.fontMetrics().horizontalAdvance(label)
        start = pad if nav and label else (self.width() - width - icon_space) / 2
        if not label and self.icon_name:
            start = (self.width() - 19) / 2
        icon_at_end = primary and self.icon_name == "go"
        p.translate(0, int(down))
        if self.icon_name:
            ink(p, self.icon_name, start + width + 5 if icon_at_end else start,
                self.height() / 2 - 9.5,
                text if not nav or self.selected else ("#98afcc" if dark else "#546983"))
            if not icon_at_end:
                start += icon_space
        p.drawText(QRectF(start, 0, width + 2, self.height()), Qt.AlignLeft | Qt.AlignVCenter, label)

    def _paint_lens(self, p, rect, path, radius, dark, density, enabled, hero, primary):
        if enabled and not self.isDown():
            lift(p, path, dark, 1 if primary or hero else .55)
        brightness = 1.0
        if hero and isinstance(self.parentWidget(), Stage):
            p.save()
            p.setClipPath(path)
            brightness = self.parentWidget().sample_glass(p, self)
            p.restore()
        if hero:
            # Neutral smoke keeps the label legible over snow, subtitles and white video frames.
            p.fillPath(path, QColor(11, 17, 42, int(82 + brightness * 127) + density // 6))
            stops = [(0, "#44d4ecff"), (.53, "#24598ed2"), (1, "#458e8aff")]
        elif not enabled:
            stops = [(0, "#8827324a"), (1, "#99304760")] if dark else [(0, "#99f0f4ff"), (1, "#88d5e3f9")]
        elif primary:
            stops = [(0, "#1569dd"), (.45, "#2351d4"), (1, "#5432c9")]
        else:
            stops = ([(0, "#87485e81"), (.5, "#70465a80"), (1, "#75464476")] if dark else
                     [(0, "#cdffffff"), (.56, "#75fffaff"), (1, "#8adeebff")])
        p.fillPath(path, gradient(rect, stops))
        if not hero and not primary and enabled:
            p.fillPath(path, QColor(45, 48, 65, density // 2) if dark else QColor(250, 251, 255, density))
        lens_edge(p, rect, radius, dark or primary, 1 if enabled else .38)


class Material(QWidget):
    """A static, low-resolution light field shared by the window and its lenses."""

    def __init__(self):
        super().__init__()
        self._field = QPixmap()
        self._key = None

    def light_field(self):
        win = self.window()
        dark = getattr(win, "dark", False)
        stage = getattr(win, "stage", None)
        texture = getattr(stage, "frosted", None)
        key = (dark, texture.cacheKey() if texture is not None else None)
        if key == self._key:
            return self._field
        field = QPixmap(480, 320)
        p = QPainter(field)
        r = QRectF(field.rect())
        colors = ("#142448", "#11182e", "#19142d") if dark else ("#d5e6fc", "#edf2ff", "#e6defb")
        p.fillRect(r, gradient(r, list(zip((0, .52, 1), colors))))
        if texture is not None and not texture.isNull():
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setOpacity(.14 if dark else .09)
            diffuse = texture.scaled(9, 6, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            p.drawPixmap(r, diffuse, QRectF(diffuse.rect()))
            p.setOpacity(1)
        # Broad pools of colour stay behind the controls. No timed background repaints.
        bloom(p, r, .05, .12, 185, QColor(81, 156, 255, 92 if dark else 105))
        bloom(p, r, .32, -.08, 146, QColor(82, 224, 255, 52 if dark else 92))
        bloom(p, r, .92, .03, 210, QColor(138, 109, 255, 85 if dark else 104))
        bloom(p, r, -.04, .77, 160, QColor(140, 96, 255, 105 if dark else 116))
        bloom(p, r, .78, 1.09, 190, QColor(65, 163, 255, 110 if dark else 123))
        # Bend the light around the left edge and the base of the workspace.
        for x, y, radius in ((-90, 26, 215), (412, 555, 329)):
            curve = QRadialGradient(x, y, radius)
            for at, alpha in ((0, 0), (.58, 0), (.78, 15), (.94, 66), (.972, 98), (.98, 31), (1, 0)):
                curve.setColorAt(at, QColor(96, 174, 255, alpha // 2) if dark else QColor(255, 255, 255, alpha))
            p.fillRect(r, curve)
        crescent = QRadialGradient(35, 435, 238)
        for at, color in ((0, "#002830ee"), (.71, "#004e4bea"), (.90, "#395147ea"),
                          (.966, "#587086fb"), (.993, "#50b7ecff"), (1, "#00b7ecff")):
            crescent.setColorAt(at, QColor(color))
        p.fillRect(r, crescent)
        p.end()
        self._field, self._key = field, key
        return field

    def paintEvent(self, event):
        p = QPainter(self)
        win = self.window()
        if opaque(win):
            p.fillRect(self.rect(), QColor("#0e1622" if win.dark else "#f3f6fa"))
            return
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.drawPixmap(self.rect(), self.light_field())


def panel(p, widget, rect, radius, *, dock=False):
    win = widget.window()
    dark = getattr(win, "dark", False)
    path = rounded(rect, radius)
    if opaque(win):
        p.fillPath(path, QColor("#192637" if dark else "#f9faff"))
        p.setPen(QPen(QColor("#50586c" if dark else "#c5cddd"), 1))
        p.drawPath(path)
        return
    lift(p, path, dark, .75)
    p.save()
    p.setClipPath(path)
    root = getattr(win, "root", None)
    if isinstance(root, Material):
        # Sample only the local light field. Compress an extra strip into the
        # bevel to refract its colour without grabbing the desktop or video.
        field = root.light_field()
        pos = widget.mapTo(root, widget.rect().topLeft())
        sx = field.width() / max(1, root.width())
        sy = field.height() / max(1, root.height())
        region = QRectF(pos.x() * sx, pos.y() * sy, widget.width() * sx, widget.height() * sy)
        p.drawPixmap(rect, field, region)
        for inset, shift in ((8, 5), (4, 12), (2, 19)):
            p.save()
            inner = rounded(rect.adjusted(inset, inset, -inset, -inset), radius - inset)
            p.setClipPath(path.subtracted(inner), Qt.IntersectClip)
            p.drawPixmap(rect, field, region.adjusted(shift * sx, shift * sy, -shift * sx, -shift * sy))
            p.restore()
    density = min(100, max(0, getattr(win, "density", 45)))
    tint = QColor("#101a33" if dark else "#fbfcff")
    tint.setAlpha((72 if dark else 55) + density + (23 if dock else 0))
    p.fillPath(path, tint)
    bloom(p, rect, .03, .01, min(240, rect.width()), QColor(228, 242, 255, 24 if dark else 111))
    bloom(p, rect, .96, .95, min(168, rect.width()), QColor(176, 207, 255, 18 if dark else 50))
    p.restore()
    lens_edge(p, rect, radius, dark, .86)


class Rail(QWidget):
    def __init__(self):
        super().__init__()
        self._active = None
        self._slide = QVariantAnimation(self)
        self._slide.setDuration(205)
        self._slide.setEasingCurve(QEasingCurve.OutCubic)
        self._slide.valueChanged.connect(self._update_selection)

    def _update_selection(self, _value):
        self.update()

    def stop_motion(self):
        self._slide.stop()
        self.update()

    def select(self, button):
        if self._active is button:
            return
        previous = self._active
        y = self._slide.currentValue() if self._slide.state() == QVariantAnimation.Running else None
        self._slide.stop()
        self._active = button
        if previous is not None and self.isVisible() and motion_allowed(self):
            self._slide.setStartValue(float(previous.y() if y is None else y))
            self._slide.setEndValue(float(button.y()))
            self._slide.start()
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        win = self.window()
        r = QRectF(self.rect()).adjusted(3.5, 2.5, -3.5, -4.5)
        panel(p, self, r, 26)
        if self._active is None or opaque(win):
            return
        dark = win.dark
        pill = QRectF(self._active.geometry()).adjusted(2.5, 2.5, -2.5, -3.5)
        if self._slide.state() == QVariantAnimation.Running and motion_allowed(self):
            pill.moveTop(self._slide.currentValue() + 2.5)
        radius = pill.height() / 2
        path = rounded(pill, radius)
        lift(p, path, dark, .52)
        stops = ([(0, "#be295c9d"), (.56, "#8e3c5890"), (1, "#985450a6")] if dark else
                 [(0, "#c6eaf9ff"), (.56, "#b49bc9ff"), (1, "#abaeafff")])
        p.fillPath(path, gradient(pill, stops))
        lens_edge(p, pill, radius, dark)


class ExportDock(QWidget):
    """Glass backing for the export controls; all labels and actions stay native widgets."""

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -3.5)
        if not r.isEmpty():
            panel(p, self, r, min(24., r.height() / 2, r.width() / 2), dock=True)


class Metrics(QWidget):
    """Keep hairlines in the actual gaps even when translated values widen a column."""

    def paintEvent(self, event):
        p = QPainter(self)
        layout = self.layout()
        dark = self.window().dark
        ink = QColor(208, 224, 255, 56) if dark else QColor(64, 85, 154, 50)
        p.setPen(QPen(ink, 1))
        for column in range(1, layout.columnCount()):
            x = layout.cellRect(0, column).left() - layout.horizontalSpacing() // 2
            p.drawLine(x, 5, x, self.height() - 5)


class Stage(QWidget):
    dropFile = Signal(str)

    def __init__(self):
        super().__init__()
        self.background = QPixmap(str(ASSETS / "optical-glass.jpg"))
        self.poster = QPixmap()
        self._dragging = False
        self._update_frost()
        self.setAcceptDrops(True)

    def _update_frost(self):
        self.frosted = self.texture().scaled(64, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self._frost_image = self.frosted.toImage()

    def texture(self):
        return self.background if self.poster.isNull() else self.poster

    def set_poster(self, pix):
        self.poster = pix
        self._update_frost()
        self.update()
        root = getattr(self.window(), "root", None)
        if isinstance(root, Material) and not opaque(self.window()):
            root.update()
        for w in self.window().findChildren(Rail) + self.window().findChildren(ExportDock):
            w.update()
        for w in self.findChildren(GlassButton):
            w.update()

    def _crop(self):
        # Used by both preview and lens. Map the same center crop, even for a portrait poster.
        pix = self.texture()
        if pix.isNull() or not self.width() or not self.height():
            return QRectF()
        scale = max(self.width() / pix.width(), self.height() / pix.height())
        w, h = self.width() / scale, self.height() / scale
        return QRectF((pix.width() - w) / 2, (pix.height() - h) / 2, w, h)

    def sample_glass(self, p, button):
        crop = self._crop()
        if crop.isEmpty() or self.frosted.isNull():
            return 1.0
        tex = self.texture()
        sx, sy = self.frosted.width() / tex.width(), self.frosted.height() / tex.height()
        pos = button.mapTo(self, button.rect().topLeft())
        u, v = crop.width() / self.width(), crop.height() / self.height()
        sample = QRectF((crop.left() + pos.x() * u) * sx, (crop.top() + pos.y() * v) * sy,
                        button.width() * u * sx, button.height() * v * sy)
        target = QRectF(button.rect())
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.drawPixmap(target, self.frosted, sample)
        # The perimeter magnifies a slightly more distant sample than the center.
        # Qt's existing button clip makes this a narrow curved refraction band.
        p.save()
        band = rounded(target, target.height() / 2).subtracted(
            rounded(target.adjusted(5, 5, -5, -5), target.height() / 2 - 5))
        p.setClipPath(band, Qt.IntersectClip)
        dx, dy = sample.width() * .055, sample.height() * .12
        p.drawPixmap(target, self.frosted, sample.adjusted(dx, dy, -dx, -dy))
        p.restore()
        # Use the brightest local sample to choose an appropriate neutral backing.
        brightness = 0
        for x in (.15, .5, .85):
            for y in (.28, .72):
                color = self._frost_image.pixelColor(
                    min(self.frosted.width() - 1, max(0, int(sample.left() + x * sample.width()))),
                    min(self.frosted.height() - 1, max(0, int(sample.top() + y * sample.height()))),
                )
                brightness = max(brightness, .213 * color.redF() + .715 * color.greenF() + .072 * color.blueF())
        return brightness

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        path = rounded(r, 24)
        p.setClipPath(path)
        p.fillPath(path, QColor("#151b32"))
        if not self.texture().isNull():
            p.drawPixmap(QRectF(self.rect()), self.texture(), self._crop())
        # A white frame needs enough neutral backing to keep even the last subtitle glyph legible.
        shade = QLinearGradient(r.topLeft(), r.topRight())
        if self.poster.isNull():
            # On a narrow stage the introductory copy reaches the bright artwork.
            stops = [(0, 130), (.34, 111), (.57, 154 if r.width() < 730 else 54), (.75, 0)]
        else:
            text_edge = 0
            for kind in ("heroTitle", "heroDetail"):
                label = self.findChild(QLabel, kind)
                if label is not None:
                    visible = min(label.width(), label.fontMetrics().horizontalAdvance(label.text()))
                    text_edge = max(text_edge, label.x() + visible)
            end = min(.99, (text_edge + 8) / max(1, self.width()))
            falloff = min(.36, 1 - end)
            stops = [(0, 220), (end * .60, 189), (end, 168),
                     (end + falloff * .24, 146), (end + falloff * .70, 38), (end + falloff, 0)]
        for at, alpha in stops:
            shade.setColorAt(at, QColor(11, 16, 36, alpha))
        p.fillRect(r, shade)
        if self._dragging:
            p.fillPath(path, QColor(95, 120, 214, 40))
            p.setPen(QPen(QColor("#d9edff"), 3))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r.adjusted(2, 2, -2, -2), 22, 22)
        else:
            rim(p, path, r, .68)

    def dragEnterEvent(self, e):
        urls = e.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            self._dragging = True
            self.update()
            e.acceptProposedAction()

    def dragLeaveEvent(self, e):
        self._dragging = False
        self.update()
        super().dragLeaveEvent(e)

    def dropEvent(self, e):
        self._dragging = False
        self.update()
        urls = e.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            e.acceptProposedAction()
            self.dropFile.emit(urls[0].toLocalFile())


class Select(QComboBox):
    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(
            QPen(
                QColor("#999db8" if self.window().dark else "#686d83"),
                1.5,
                Qt.SolidLine,
                Qt.RoundCap,
                Qt.RoundJoin,
            )
        )
        x, y = self.width() - 18, self.height() / 2
        c = QPainterPath(QPointF(x - 3, y - 1))
        c.lineTo(x, y + 2)
        c.lineTo(x + 3, y - 1)
        p.drawPath(c)
