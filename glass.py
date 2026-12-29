"""Locally painted glass surfaces for the desktop workspace."""

import sys
from math import asin, ceil, tan
from pathlib import Path
from typing import NamedTuple

from PySide6.QtCore import Qt, QRectF, QPointF, QEasingCurve, QVariantAnimation, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap, QRadialGradient
from PySide6.QtWidgets import QWidget, QPushButton, QComboBox, QStyle, QLabel

ASSETS = Path(__file__).resolve().parent / "assets"


class Colors(NamedTuple):
    canvas: str
    surface: str
    field: str
    edge: str
    text: str
    secondary: str
    accent: str
    selected: str
    positive: str
    warning: str
    error: str


LIGHT = Colors("#f6f7fa", "#ffffff", "#f2f4f8", "#dce0e7", "#171a22", "#535d70",
               "#075fc5", "#dcecff", "#06765e", "#935000", "#bb302e")
DARK = Colors("#17181d", "#22242b", "#30333c", "#41454e", "#f5f6fa", "#bcc2cf",
              "#89bfff", "#23446c", "#5cdbb6", "#ffc171", "#ff9490")


def colors(dark):
    return DARK if dark else LIGHT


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
    """Two grazing light sources and an inset reflection, independent of the blur."""
    if rect.width() < 8 or rect.height() < 8:
        return
    p.save()
    p.setBrush(Qt.NoBrush)
    large = min(rect.width(), rect.height()) > 48
    source = rect.topLeft()
    end = rect.bottomRight()
    # Vary the highlights along the long axis so the face never has a uniform white border.
    spec = QLinearGradient(source, end)
    intensity = strength * (.82 if dark else 1)
    for at, a in ((0, 168), (.04, 255), (.13, 85), (.21, 108), (.29, 34), (.40, 130),
                  (.55, 12), (.72, 44), (.84, 163), (.90, 112), (.98, 255), (1, 162)):
        spec.setColorAt(at, QColor(248, 254, 255, round(a * intensity)))
    p.setPen(QPen(QColor(8, 21, 72, round((126 if dark else 75) * strength)), 1))
    p.drawPath(rounded(rect, radius))
    inset = rect.adjusted(.85, .85, -.85, -.85)
    edge = rounded(inset, radius - .85)
    p.setClipPath(edge, Qt.IntersectClip)
    # Reflection from the lower face of the lens catches the opposite corners.
    sheen = QLinearGradient(inset.topLeft(), inset.bottomLeft())
    feather = min(.32, (14 if large else 9) / inset.height())
    for at, a in ((0, 114), (feather * .25, 45), (feather, 0),
                  (1 - feather, 0), (1 - feather * .33, 22), (1, 87)):
        sheen.setColorAt(at, QColor(225, 249, 255, round(a * intensity * (.64 if dark else 1))))
    p.fillRect(inset, sheen)
    for x, y in ((0, 1), (1, 0)):
        bloom(p, inset, x, y, radius * 2.1, QColor(156, 222, 255, round(60 * intensity)))
    if large:
        p.setPen(QPen(QColor(17, 48, 107, round(42 * strength)), 1.6))
        p.drawPath(rounded(rect.adjusted(3, 3, -3, -3), radius - 3))
    p.setOpacity(.40 if large else .46)
    inset_depth = 4 if large else 2.3
    p.setPen(QPen(QBrush(spec), 1.2 if large else .8))
    p.drawPath(rounded(rect.adjusted(inset_depth, inset_depth, -inset_depth, -inset_depth),
                       radius - inset_depth))
    p.restore()
    p.save()
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QBrush(spec), 1.45 if large else 1.2))
    p.drawPath(edge)
    p.restore()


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
    elif name == "drive":
        p.drawRoundedRect(QRectF(2, 11, 16, 6), 2, 2)
        line((2, 12), (4.8, 3), (15.2, 3), (18, 12))
        line((13, 14), (14, 14))
    elif name == "cache":
        line((10, 1.8), (18, 6), (10, 10.2), (2, 6), (10, 1.8))
        line((2, 10), (10, 14.2), (18, 10))
        line((2, 14), (10, 18.2), (18, 14))
    elif name == "check":
        line((2, 10), (7, 15), (17, 4.5))
    elif name == "movie":
        p.drawRoundedRect(QRectF(1.5, 3.5, 17, 13), 2.5, 2.5)
        line((8.3, 7.2), (12.6, 10), (8.3, 12.8), (8.3, 7.2))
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
        self.setFixedHeight(41)
        self.setFocusPolicy(Qt.StrongFocus)
        self._hover = 0.0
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
        if self.isEnabled():
            self._animate_hover(1.0)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._animate_hover(0.0)

    def focusInEvent(self, event):
        self._keyboard_focus = event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason)
        super().focusInEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._keyboard_focus = True
            if not event.isAutoRepeat():
                self.click()
            event.accept()
            return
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
        palette = colors(dark)
        radius = min(10 if nav or self.text() else 18, rect.height() / 2)
        if primary or hero:
            radius = rect.height() / 2
        path = rounded(rect, radius)
        text = palette.accent if self.selected else palette.text
        if hero and enabled:
            # The first action needs a clear silhouette against any poster.
            text = "#10172a"
            p.fillPath(path, QColor("#ffffff" if solid else "#f4ffffff"))
        elif primary and enabled:
            text = "#ffffff"
            p.fillPath(path, QColor("#0865d6"))
        elif nav:
            if self.selected and solid:
                p.fillPath(path, QColor(palette.selected))
        elif self.role != "quiet":
            p.fillPath(path, QColor(palette.field if enabled else palette.edge))
            if enabled:
                p.setPen(QPen(QColor(palette.edge), 1))
                p.drawPath(path)
        if not enabled:
            text = palette.secondary
            if hero:
                text = "#cdd2dd"
                p.fillPath(path, QColor("#262d42"))
        if hover and enabled:
            tint = QColor("#ffffff" if primary or (dark and not hero) else "#122551")
            tint.setAlpha(round((28 if primary or hero else 19) * hover))
            p.fillPath(path, tint)
        if down:
            p.fillPath(path, QColor(14, 17, 44, 37))
        if self.hasFocus() and self._keyboard_focus:
            outer = rect.adjusted(-1.5, -1.5, 1.5, 1.5)
            p.setPen(QPen(QColor("#aebfff" if dark or hero else "#4e5eb0"), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(outer, radius + 1.5, radius + 1.5)

        font = QFont(self.font())
        font.setPixelSize(15 if hero or nav else 14)
        font.setWeight(QFont.DemiBold if primary or self.selected or hero else QFont.Medium)
        p.setFont(font)
        p.setPen(QColor(text))
        icon_space = (30 if nav else 26) if self.icon_name else 0
        pad = 13 if nav else 9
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
                text if not nav or self.selected else palette.secondary)
            if not icon_at_end:
                start += icon_space
        p.drawText(QRectF(start, 0, width + 2, self.height()), Qt.AlignLeft | Qt.AlignVCenter, label)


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
        # Tint the navigation and export surfaces with the current film. The
        # form itself stays neutral, including over an all-white or red frame.
        field = QPixmap(480, 320)
        p = QPainter(field)
        r = QRectF(field.rect())
        tones = ("#243955", "#24263d", "#34344e") if dark else ("#dfedff", "#ebeaf9", "#e0ebfa")
        p.fillRect(r, gradient(r, list(zip((0, .54, 1), tones))))
        if texture is not None and not texture.isNull():
            p.setRenderHint(QPainter.SmoothPixmapTransform)
            p.setOpacity(.20 if dark else .13)
            diffuse = texture.scaled(9, 6, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
            p.drawPixmap(r, diffuse, QRectF(diffuse.rect()))
        p.end()
        self._field, self._key = field, key
        return field

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(colors(self.window().dark).canvas))


def refract(p, rect, radius, field, sample, depth):
    """Approximate a curved bevel in concentric bands. The flat interior stays unchanged."""
    if sample.isEmpty() or rect.isEmpty():
        return
    depth = min(depth, radius, min(rect.width(), rect.height()) * .25)
    sx, sy = sample.width() / rect.width(), sample.height() / rect.height()
    for i in range(int(depth)):
        # Normal of a circular arc, Snell's law for air to glass (n = 1.5).
        slope = 1 - (i + .5) / depth
        shift = depth * 2.5 * tan(asin(slope) - asin(slope / 1.5))
        dx = min(shift, rect.width() * .34) * sx
        dy = min(shift, rect.height() * .34) * sy
        band = rounded(rect.adjusted(i, i, -i, -i), radius - i)
        j = i + 1
        band.addPath(rounded(rect.adjusted(j, j, -j, -j), radius - j))
        p.save()
        p.setClipPath(band, Qt.IntersectClip)
        p.setOpacity(slope ** .55)
        p.drawPixmap(rect, field, sample.adjusted(dx, dy, -dx, -dy))
        p.restore()


def panel(p, widget, rect, radius, *, dock=False):
    win = widget.window()
    dark = getattr(win, "dark", False)
    path = rounded(rect, radius)
    if opaque(win):
        widget._glass_cache = None
        p.fillPath(path, QColor(colors(dark).surface))
        p.setPen(QPen(QColor(colors(dark).edge), 1))
        p.drawPath(path)
        return
    root = getattr(win, "root", None)
    if not isinstance(root, Material):
        return
    field = root.light_field()
    pos = widget.mapTo(root, widget.rect().topLeft())
    density = min(100, max(0, getattr(win, "density", 45)))
    ratio = widget.devicePixelRatioF()
    key = (field.cacheKey(), pos, root.size(), widget.size(), ratio, density)
    cache = getattr(widget, "_glass_cache", None)
    if cache is None or cache[0] != key:
        # Store only the current backing. Progress updates and hover paints reuse it.
        image = QPixmap(ceil(widget.width() * ratio), ceil(widget.height() * ratio))
        image.setDevicePixelRatio(ratio)
        image.fill(Qt.transparent)
        layer = QPainter(image)
        layer.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        layer.save()
        layer.setClipPath(path)
        area = rect.translated(pos)
        sx = field.width() / max(1, root.width())
        sy = field.height() / max(1, root.height())
        sample = QRectF(area.x() * sx, area.y() * sy, area.width() * sx, area.height() * sy)
        layer.drawPixmap(rect, field, sample)
        refract(layer, rect, radius, field, sample, 8)
        tint = QColor(colors(dark).surface)
        tint.setAlpha((123 if dock else 84) + density)
        layer.fillPath(path, tint)
        layer.restore()
        lens_edge(layer, rect, radius, dark, .38)
        layer.end()
        cache = widget._glass_cache = (key, image)
    p.drawPixmap(0, 0, cache[1])


class Card(QWidget):
    """Opaque grouped content, separate from the floating controls."""

    def __init__(self):
        super().__init__()
        self.setContentsMargins(1, 1, 1, 1)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        if not r.isEmpty():
            palette = colors(self.window().dark)
            p.setBrush(QColor(palette.surface))
            p.setPen(QPen(QColor(palette.edge), 1))
            p.drawRoundedRect(r, 16, 16)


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
        panel(p, self, r, 19)
        if self._active is None or opaque(win):
            return
        dark = win.dark
        pill = QRectF(self._active.geometry()).adjusted(2.5, 2.5, -2.5, -3.5)
        if self._slide.state() == QVariantAnimation.Running and motion_allowed(self):
            pill.moveTop(self._slide.currentValue() + 2.5)
        selection = QColor("#2b486b" if dark else "#ffffff")
        p.fillPath(rounded(pill, 10), selection)


class ExportDock(QWidget):
    """Glass backing for the export controls; all labels and actions stay native widgets."""

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -3.5)
        if not r.isEmpty():
            panel(p, self, r, min(17., r.height() / 2, r.width() / 2), dock=True)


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
    posterChanged = Signal()

    def __init__(self):
        super().__init__()
        self.background = QPixmap(str(ASSETS / "optical-glass.jpg"))
        self.poster = QPixmap()
        self._dragging = False
        self._update_frost()
        self.setAcceptDrops(True)

    def _update_frost(self):
        self.frosted = self.texture().scaled(64, 40, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.ambient = self.frosted.scaled(12, 8, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

    def texture(self):
        return self.background if self.poster.isNull() else self.poster

    def set_poster(self, pix):
        self.poster = pix
        self._update_frost()
        self.posterChanged.emit()
        self.update()
        root = getattr(self.window(), "root", None)
        if isinstance(root, Material) and not opaque(self.window()):
            root.update()
        for w in self.window().findChildren(Rail) + self.window().findChildren(ExportDock):
            w.update()
        for w in self.findChildren(GlassButton):
            w.update()

    def framed(self):
        return not self.poster.isNull() and self.width() >= 690 and self.height() >= 200

    def _draw_frame(self, p, bounds):
        # Preserve the entire source frame. Use its low-frequency colors in the
        # surround, with enough falloff for white text even on snow scenes.
        p.drawPixmap(bounds, self.ambient, QRectF(self.ambient.rect()))
        shade = QLinearGradient(bounds.topLeft(), bounds.topRight())
        shade.setColorAt(0, QColor(9, 12, 24, 239))
        shade.setColorAt(.46, QColor(9, 12, 24, 190))
        shade.setColorAt(1, QColor(9, 12, 24, 93))
        p.fillRect(bounds, shade)
        w = bounds.width()
        available = QRectF(w * .49, 18, w * .51 - 18, bounds.height() - 36)
        size = self.poster.size().scaled(available.size().toSize(), Qt.KeepAspectRatio)
        frame = QRectF(0, 0, size.width(), size.height())
        frame.moveCenter(available.center())
        mask = rounded(frame, 9)
        p.save()
        p.fillPath(mask.translated(0, 3), QColor(4, 6, 14, 45))
        p.setClipPath(mask, Qt.IntersectClip)
        p.drawPixmap(frame, self.poster, QRectF(self.poster.rect()))
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 38), 1))
        p.drawPath(mask)

    def _crop(self):
        # Use the same center crop for landscape and portrait posters.
        pix = self.texture()
        if pix.isNull() or not self.width() or not self.height():
            return QRectF()
        scale = max(self.width() / pix.width(), self.height() / pix.height())
        w, h = self.width() / scale, self.height() / scale
        return QRectF((pix.width() - w) / 2, (pix.height() - h) / 2, w, h)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(.5, .5, -.5, -.5)
        path = rounded(r, 17)
        p.setClipPath(path)
        p.fillPath(path, QColor("#151b32"))
        if self.framed():
            self._draw_frame(p, r)
        elif not self.texture().isNull():
            p.drawPixmap(QRectF(self.rect()), self.texture(), self._crop())
            self._shade(p, r)
        if self._dragging:
            p.fillPath(path, QColor(95, 120, 214, 40))
            p.setPen(QPen(QColor("#d9edff"), 3))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(r.adjusted(2, 2, -2, -2), 15, 15)
        else:
            rim(p, path, r, .50)

    def _shade(self, p, r):
        # A white frame needs enough neutral backing to keep even the last subtitle glyph legible.
        shade = QLinearGradient(r.topLeft(), r.topRight())
        if self.poster.isNull() and not getattr(self.window(), "info", None):
            # On a narrow stage the introductory copy reaches the bright artwork.
            stops = [(0, 130), (.34, 113), (.56, 170 if r.width() < 730 else 80), (.76, 0)]
        else:
            text_edge = 0
            for kind in ("heroTitle", "heroDetail", "timecode"):
                label = self.findChild(QLabel, kind)
                if label is not None and not label.isHidden():
                    extent = max(map(label.fontMetrics().horizontalAdvance, label.text().split("\n")))
                    visible = min(label.width(), extent)
                    text_edge = max(text_edge, label.x() + visible)
            end = min(.99, (text_edge + 8) / max(1, self.width()))
            falloff = min(.36, 1 - end)
            stops = [(0, 220), (end * .60, 189), (end, 168),
                     (end + falloff * .24, 146), (end + falloff * .70, 38), (end + falloff, 0)]
        for at, alpha in stops:
            shade.setColorAt(at, QColor(11, 16, 36, alpha))
        p.fillRect(r, shade)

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
