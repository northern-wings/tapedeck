"""Tapedeck's look: a beige hi-fi deck with amber displays, plus its custom controls."""
from __future__ import annotations

import math
import os
import time
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import (QColor, QFont, QFontDatabase, QFontMetricsF, QLinearGradient, QPainter,
                           QPainterPath, QPalette, QPen, QPolygonF)
from PySide6.QtWidgets import (QAbstractButton, QApplication, QComboBox, QLabel, QSizePolicy, QSpinBox,
                               QStyle, QStyleOptionSpinBox, QWidget)

CASE, CASE_HI, CASE_LO = "#cfc5ae", "#e2dac6", "#978c75"
KEY, KEY_OFF, INK, INK_SOFT = "#ded5c0", "#d2c9b4", "#29251f", "#565042"
SCREEN, SCREEN_LINE, SCREEN_PICK = "#17120b", "#33281a", "#33260f"
AMBER, AMBER_DIM, UNLIT = "#ffb63d", "#bd8a3c", "#3a2c17"
GREEN, RED = "#a6d96a", "#ff7f5c"
ORANGE, TEAL, MUSTARD = "#c9411a", "#2c6b6e", "#dd9a22"

STYLE = f"""
QMainWindow, QMessageBox {{ background: {CASE}; }}
QLabel {{ color: {INK}; }}
QPlainTextEdit, QListView {{ background: {SCREEN}; color: {AMBER}; border: 2px solid {CASE_LO};
    border-radius: 6px; selection-background-color: {AMBER}; selection-color: {SCREEN}; outline: 0; }}
QPlainTextEdit {{ padding: 6px 8px; }}
QPlainTextEdit:focus, QListView:focus {{ border-color: {INK}; }}
QComboBox, QSpinBox {{ background: {SCREEN}; color: {AMBER}; border: 2px solid {CASE_LO};
    border-radius: 5px; padding: 0 8px; min-height: 32px; selection-background-color: {AMBER};
    selection-color: {SCREEN}; }}
QComboBox {{ padding-right: 24px; }}
QComboBox:focus, QSpinBox:focus {{ border-color: {INK}; }}
QComboBox::drop-down {{ border: 0; width: 20px; }}
QComboBox QAbstractItemView {{ background: {SCREEN}; color: {AMBER}; border: 2px solid {CASE_LO};
    selection-background-color: {AMBER}; selection-color: {SCREEN}; outline: 0; }}
QSpinBox::up-button, QSpinBox::down-button {{ border: 0; background: transparent; width: 20px; }}
QSpinBox::up-arrow, QSpinBox::down-arrow {{ image: none; width: 0; height: 0; }}
QScrollBar:vertical {{ background: {SCREEN}; width: 12px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {AMBER_DIM}; border-radius: 4px; min-height: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QToolTip {{ background: {SCREEN}; color: {AMBER}; border: 1px solid {AMBER_DIM}; padding: 4px; }}
"""


def mono(px: int, bold: bool = False) -> QFont:
    f = QFont(["IBM Plex Mono SemiBold" if bold else "IBM Plex Mono", "Consolas"])
    f.setPixelSize(px)
    f.setWeight(QFont.DemiBold if bold else QFont.Normal)
    return f


def wide(px: int) -> QFont:
    f = QFont(["Michroma", "Bahnschrift"])
    f.setPixelSize(px)
    return f


def apply(app: QApplication):
    for file in (Path(__file__).parent / "assets").glob("*.ttf"):
        QFontDatabase.addApplicationFont(str(file))
    app.setStyle("Fusion")
    pal = QPalette()
    for role, color in ((QPalette.Window, CASE), (QPalette.WindowText, INK), (QPalette.Base, SCREEN),
                        (QPalette.Text, AMBER), (QPalette.Button, KEY), (QPalette.ButtonText, INK),
                        (QPalette.Highlight, AMBER), (QPalette.HighlightedText, SCREEN),
                        (QPalette.PlaceholderText, AMBER_DIM)):
        pal.setColor(role, QColor(color))
    app.setPalette(pal)
    app.setFont(mono(14))
    app.setStyleSheet(STYLE)


def animations_on() -> bool:
    """Follow the Windows 'Animation effects' accessibility setting."""
    if os.name != "nt":
        return True
    import ctypes
    on = ctypes.c_int(1)
    ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(on), 0)
    return bool(on.value)


def legend(text: str) -> QLabel:
    label = QLabel(text)
    label.setFont(wide(11))
    return label


def segments(p: QPainter, r: QRectF, level: float, color: str, step: float = 8):
    """LED-style bar: lit segments up to `level` (0..1)."""
    count = max(1, int(r.width() // step))
    lit = math.ceil(level * count - 1e-9)
    for i in range(count):
        p.fillRect(QRectF(r.left() + i * step, r.top(), step - 2, r.height()),
                   QColor(color if i < lit else UNLIT))


def triangle(p: QPainter, x: float, y: float, up: bool, color: str = AMBER):
    d = -3 if up else 3
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawPolygon(QPolygonF([QPointF(x - 5, y - d), QPointF(x + 5, y - d), QPointF(x, y + d)]))


class Key(QAbstractButton):
    """A chunky deck key. Latching keys stay down and light a lamp."""

    def __init__(self, text: str, latch: bool = False, primary: bool = False,
                 small: bool = False):
        super().__init__()
        self.primary, self.small = primary, small
        self.accent = primary                # painted orange; may change while running
        self.setCheckable(latch)
        self.setFont(wide(13 if primary else 11))
        self.setText(text)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

    def set_text(self, text: str):
        if text != self.text():
            self.setText(text)
            self.updateGeometry()

    def sizeHint(self):
        w = QFontMetricsF(self.font()).horizontalAdvance(self.text())
        return QSize(int(w) + (60 if self.primary else 28) + (16 if self.isCheckable() else 0),
                     44 if self.primary else 30 if self.small else 38)

    def enterEvent(self, e):
        self.update()

    def leaveEvent(self, e):
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        on = self.isEnabled()
        down = self.isDown() or self.isChecked()
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        face, lip, ink = (KEY, CASE_LO, INK) if on else (KEY_OFF, "#b5ab95", "#77705f")
        if self.accent and on:
            face, lip, ink = ORANGE, "#7d260c", "#fff6e6"
        face = QColor(face)
        if on and self.underMouse() and not down:
            face = face.lighter(106)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(lip))
        p.drawRoundedRect(r, 5, 5)
        cap = r.adjusted(0, 3, 0, -1) if down else r.adjusted(0, 0, 0, -4)
        p.setBrush(face.darker(107) if down else face)
        p.drawRoundedRect(cap, 5, 5)
        if self.hasFocus():
            p.setPen(QPen(QColor(INK if not self.accent else "#fff6e6"), 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(cap.adjusted(2.5, 2.5, -2.5, -2.5), 3, 3)
        text = QRectF(cap)
        if self.isCheckable():
            lamp = QRectF(cap.left() + 11, cap.center().y() - 6, 6, 12)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(ORANGE if self.isChecked() else CASE_LO))
            p.drawRoundedRect(lamp, 2, 2)
            text.setLeft(lamp.right())
        p.setPen(QColor(ink))
        p.setFont(self.font())
        p.drawText(text, Qt.AlignCenter, self.text())


class KeyCombo(QComboBox):
    def __init__(self, items: list[tuple[str, object]], tip: str = ""):
        super().__init__()
        for label, value in items:
            self.addItem(label, value)
        self.setToolTip(tip)
        self.setSizeAdjustPolicy(QComboBox.AdjustToContents)

    def sizeHint(self):
        return super().sizeHint() + QSize(18, 0)      # room for the arrow, so text isn't cut off

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        triangle(p, self.width() - 16, self.height() / 2, False)


class Stepper(QSpinBox):
    def __init__(self, low: int, high: int):
        super().__init__()
        self.setRange(low, high)
        self.setFixedWidth(62)

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        opt = QStyleOptionSpinBox()
        self.initStyleOption(opt)
        for control, up, live in ((QStyle.SC_SpinBoxUp, True, self.value() < self.maximum()),
                                  (QStyle.SC_SpinBoxDown, False, self.value() > self.minimum())):
            c = QRectF(self.style().subControlRect(QStyle.CC_SpinBox, opt, control, self)).center()
            triangle(p, c.x() - 2, c.y() + (1 if up else -1), up, AMBER if live else UNLIT)


class Meter(QWidget):
    """Segment meter on a log scale, with the exact figure beside its name."""

    def __init__(self, name: str, unit: str, top: float):
        super().__init__()
        self.name, self.unit, self.top, self.value = name, unit, top, 0.0
        self.setFixedHeight(56)

    def set_value(self, value: float):
        if value != self.value:
            self.value = value
            self.setAccessibleName(f"{self.name} {value:.1f}{self.unit}")
            self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(QPen(QColor(CASE_LO), 2))
        p.setBrush(QColor(SCREEN))
        p.drawRoundedRect(r, 6, 6)
        box = r.adjusted(11, 7, -11, -9)
        p.setPen(QColor(AMBER_DIM))
        p.setFont(mono(13))
        p.drawText(box, Qt.AlignLeft | Qt.AlignTop, self.name)
        p.setPen(QColor(AMBER if self.value else AMBER_DIM))
        p.setFont(mono(13, bold=True))
        shown = f"{self.value:.1f}" if self.value < 100 else f"{self.value:.0f}"
        p.drawText(box, Qt.AlignRight | Qt.AlignTop, f"{shown}{self.unit}")
        level = min(1.0, math.log1p(self.value) / math.log1p(self.top))
        segments(p, QRectF(box.left(), box.bottom() - 10, box.width(), 10), level, AMBER)


class Deck(QWidget):
    """The cassette. Tape winds from the left reel to the right with the current job's progress."""

    def __init__(self):
        super().__init__()
        self.setFixedSize(408, 256)
        self.title, self.note, self.side = "", "Ready", "MP3"
        self.progress, self.shown, self.angle, self.running = 0.0, 0.0, 0.0, False
        self.animate = animations_on()
        self.last = time.monotonic()
        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(self._step)

    def show_job(self, title: str, note: str, side: str, progress: float, running: bool):
        new = (title, note, side, progress, running)
        if new == (self.title, self.note, self.side, self.progress, self.running):
            return
        self.title, self.note, self.side, self.progress, self.running = new
        self.setAccessibleName(f"{note}. {title}")
        if not self.animate:
            self.shown = progress
        elif not self.timer.isActive():
            self.last = time.monotonic()
            self.timer.start()
        self.update()

    def _step(self):
        now = time.monotonic()
        dt, self.last = min(0.1, now - self.last), now
        self.shown += (self.progress - self.shown) * min(1.0, dt * 6)
        if self.running:
            self.angle = (self.angle + dt * 150) % 360
        elif abs(self.progress - self.shown) < 0.002:
            self.shown = self.progress
            self.timer.stop()            # nothing moving: no redraws, no CPU use
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        # Recessed bay
        bay = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(QPen(QColor(CASE_LO), 2))
        p.setBrush(QColor(SCREEN))
        p.drawRoundedRect(bay, 8, 8)

        # Shell
        shell = bay.adjusted(15, 13, -15, -13)
        grad = QLinearGradient(shell.topLeft(), shell.bottomLeft())
        grad.setColorAt(0, QColor("#4a453c"))
        grad.setColorAt(1, QColor("#37332c"))
        p.setPen(Qt.NoPen)
        p.setBrush(grad)
        p.drawRoundedRect(shell, 10, 10)
        for x in (shell.left() + 10, shell.right() - 10):
            for y in (shell.top() + 10, shell.bottom() - 10):
                p.setBrush(QColor("#1d1a15"))
                p.drawEllipse(QPointF(x, y), 3.5, 3.5)

        # Paper label
        label = QRectF(shell.left() + 22, shell.top() + 14, shell.width() - 44, 158)
        path = QPainterPath()
        path.addRoundedRect(label, 6, 6)
        p.save()
        p.setClipPath(path)
        p.fillRect(label, QColor("#efe6cf"))
        for i, color in enumerate((ORANGE, MUSTARD, TEAL)):
            p.fillRect(QRectF(label.left(), label.top() + 116 + i * 14, label.width(), 14), QColor(color))
        p.restore()
        p.setPen(QColor(INK))
        p.setFont(wide(15))
        p.drawText(QRectF(label.left() + 12, label.top() + 8, 60, 24), Qt.AlignVCenter, self.side)
        p.setFont(mono(13, bold=True))
        line = QRectF(label.left() + 74, label.top() + 8, label.width() - 86, 24)
        text = self.title or "No tape loaded"
        p.drawText(line, Qt.AlignVCenter, p.fontMetrics().elidedText(text, Qt.ElideRight, int(line.width())))
        p.setPen(QPen(QColor("#b9ad92"), 1))
        p.drawLine(QPointF(label.left() + 12, label.top() + 35), QPointF(label.right() - 12, label.top() + 35))

        # Window with reels
        win = QRectF(label.left() + 30, label.top() + 46, label.width() - 60, 84)
        p.setPen(QPen(QColor("#29251f"), 3))
        p.setBrush(QColor("#1b1712"))
        p.drawRoundedRect(win, 14, 14)
        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(win.adjusted(2, 2, -2, -2), 12, 12)
        p.setClipPath(clip)
        small, big = 25.0, 66.0
        for side_x, share in ((win.left() + 52, 1 - self.shown), (win.right() - 52, self.shown)):
            c = QPointF(side_x, win.center().y())
            # Constant tape length means area, not radius, tracks progress.
            pack = math.sqrt(small ** 2 + share * (big ** 2 - small ** 2))
            p.setPen(QPen(QColor("#6b4a30"), 1))
            p.setBrush(QColor("#4a3120"))
            p.drawEllipse(c, pack, pack)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor("#5b3e29"), 1))
            for k in range(int(small) + 7, int(pack), 7):
                p.drawEllipse(c, k, k)
            p.save()
            p.translate(c)
            p.rotate(-self.angle)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#efe6cf"))
            p.drawEllipse(QPointF(0, 0), 23, 23)
            p.setBrush(QColor("#1b1712"))
            p.drawEllipse(QPointF(0, 0), 14, 14)
            p.setBrush(QColor("#efe6cf"))
            for _ in range(6):
                p.drawRect(QRectF(-2.5, -15, 5, 7))
                p.rotate(60)
            p.restore()
        p.restore()

        # Head opening along the bottom edge carries the status text
        foot = QPolygonF([QPointF(shell.left() + 62, shell.bottom()), QPointF(shell.left() + 74, shell.bottom() - 38),
                          QPointF(shell.right() - 74, shell.bottom() - 38), QPointF(shell.right() - 62, shell.bottom())])
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#2b2721"))
        p.drawPolygon(foot)
        p.setPen(QColor(AMBER))
        p.setFont(mono(13, bold=True))
        p.drawText(foot.boundingRect(), Qt.AlignCenter, self.note)
