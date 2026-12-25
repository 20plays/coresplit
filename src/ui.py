#!/usr/bin/env python3
"""CoreSplit GUI: one calm stage built around the chip itself.

The window answers a single question — *is the machine split right now?* —
with a large visualisation of the CPU that splits into its two halves when a
mode engages and heals back into one when it doesn't. Mode selection sits
directly beneath it; processes and settings live one quiet nav click away.
Everything visual is custom painted where the stock widget look would show.
"""

from __future__ import annotations

import html
import os
import re
import threading
import time
from collections import deque
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QEasingCurve,
    QModelIndex,
    QObject,
    QPointF,
    QRectF,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedLayout,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QSystemTrayIcon,
    QTableView,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import engine as eng
import theme as th

# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def caps(text: str, color: str = th.TEXT_3, size: float = 8.0) -> QLabel:
    label = QLabel(text.upper())
    label.setFont(th.caps_font(size))
    label.setStyleSheet(f"color: {color}; background: transparent;")
    return label


def divider() -> QFrame:
    line = QFrame()
    line.setObjectName("Divider")
    line.setFrameShape(QFrame.NoFrame)
    return line


def variant(button: QPushButton, name: str) -> QPushButton:
    button.setProperty("variant", name)
    return button


def fmt_range(spec: str) -> str:
    """0-5,12-17 -> 0–5 · 12–17, for display only."""
    return " · ".join(part.strip().replace("-", "–") for part in spec.split(",") if part.strip())


# --------------------------------------------------------------------------- #
# switch: an animated pill toggle
# --------------------------------------------------------------------------- #

class Switch(QWidget):
    """A small pill switch with QCheckBox's essential API surface."""

    toggled = Signal(bool)

    def __init__(self):
        super().__init__()
        self.setFixedSize(42, 24)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self._checked = False
        self._pos = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool):
        """Programmatic change: moves the thumb without emitting toggled."""
        checked = bool(checked)
        if checked == self._checked:
            self._pos = 1.0 if checked else 0.0
            self.update()
            return
        self._checked = checked
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if checked else 0.0)
        self._anim.start()

    def _on_anim(self, value):
        self._pos = float(value)
        self.update()

    def _flip(self):
        self._checked = not self._checked
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if self._checked else 0.0)
        self._anim.start()
        self.toggled.emit(self._checked)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.rect().contains(event.position().toPoint()):
            self._flip()
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Space, Qt.Key_Return):
            self._flip()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        track = QRectF(0, 0, 42, 24)
        if self._checked or self._pos > 0.0:
            fill = th.mix(th.q(th.SURFACE_3), th.AMBER_C, self._pos)
            border = th.mix(th.LINE_C, th.AMBER_C, self._pos)
        else:
            fill = th.q(th.SURFACE_3)
            border = th.LINE_C
        if self.hasFocus():
            border = th.TEXT_C
        painter.setPen(QPen(border, 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(track.adjusted(0.5, 0.5, -0.5, -0.5), 12, 12)

        x = 3.0 + self._pos * (42 - 24 - 3)
        thumb = th.mix(th.q("#8d97a8"), th.q("#221708"), self._pos)
        painter.setPen(Qt.NoPen)
        painter.setBrush(thumb)
        painter.drawEllipse(QPointF(x + 9, 12), 8.0, 8.0)
        painter.end()


# --------------------------------------------------------------------------- #
# mode selector
# --------------------------------------------------------------------------- #

class ModeSelector(QWidget):
    """Four-way selector with a sliding thumb. The one primary control."""

    changed = Signal(str)
    OPTIONS = (("off", "Off"), ("boost", "Boost"), ("smart", "Smart"), ("hard", "Hard"))

    def __init__(self):
        super().__init__()
        self.setFixedSize(380, 48)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self._index = 0
        self._pos = 0.0
        self._hover = -1
        self._busy = False
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(220)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)

    def mode(self) -> str:
        return self.OPTIONS[self._index][0]

    def set_busy(self, busy: bool):
        """Dim and lock the control while the engine catches up."""
        if busy != self._busy:
            self._busy = bool(busy)
            self.update()

    def set_mode(self, mode: str):
        for index, (key, _) in enumerate(self.OPTIONS):
            if key != mode:
                continue
            if index == self._index:
                return
            if not self.isVisible():
                self._index = index
                self._pos = float(index)
                self.update()
                return
            self._anim.stop()
            self._anim.setStartValue(float(self._pos))
            self._anim.setEndValue(float(index))
            self._anim.start()
            self._index = index
            return

    def _on_anim(self, value):
        self._pos = float(value)
        self.update()

    def _segment_rect(self, index) -> QRectF:
        rect = QRectF(self.rect()).adjusted(4, 4, -4, -4)
        width = rect.width() / len(self.OPTIONS)
        return QRectF(rect.left() + index * width, rect.top(), width, rect.height())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        track = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(th.q("#4a5466") if self.hasFocus() else th.LINE_C, 1))
        painter.setBrush(th.q(th.SURFACE))
        painter.drawRoundedRect(track, 22, 22)

        key = self.mode()
        accent = {"off": th.q("#262d3a"), "boost": th.q(th.AMBER_TEXT),
                  "smart": th.BLUE_C, "hard": th.AMBER_C}[key]
        if self._busy:
            accent = th.mix(accent, th.q(th.INK), 0.45)
        thumb = self._segment_rect(self._pos)
        dim_border = th.mix(th.q("#3d4655"), th.q(th.INK), 0.45)
        painter.setPen(QPen(dim_border, 1) if key == "off" else Qt.NoPen)
        painter.setBrush(accent)
        painter.drawRoundedRect(thumb, 18, 18)

        label_font = th.font(10.2, QFont.DemiBold)
        painter.setFont(label_font)
        for index, (option_key, label) in enumerate(self.OPTIONS):
            segment = self._segment_rect(index)
            if index == self._index:
                color = th.q("#221708") if option_key != "off" else th.TEXT_C
            elif index == self._hover and not self._busy:
                color = th.TEXT_C
            else:
                color = th.TEXT_3_C
            if self._busy:
                color = th.mix(color, th.q(th.INK), 0.45)
            painter.setPen(QPen(color))
            painter.drawText(segment, int(Qt.AlignCenter), label)
        painter.end()

    def _index_at(self, x: float) -> int:
        rect = QRectF(self.rect()).adjusted(4, 4, -4, -4)
        width = rect.width() / len(self.OPTIONS)
        return max(0, min(len(self.OPTIONS) - 1, int((x - rect.left()) // width)))

    def mousePressEvent(self, event):
        if self._busy:
            return
        if event.button() == Qt.LeftButton:
            index = self._index_at(event.position().x())
            if index != self._index:
                self._index = index
                self._pos = float(index)
                self.update()
                self.changed.emit(self.OPTIONS[index][0])
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        index = self._index_at(event.position().x())
        if index != self._hover:
            self._hover = index
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover = -1
        self.update()
        super().leaveEvent(event)

    def keyPressEvent(self, event):
        if self._busy:
            return
        if event.key() in (Qt.Key_Left, Qt.Key_Right):
            step = -1 if event.key() == Qt.Key_Left else 1
            index = max(0, min(len(self.OPTIONS) - 1, self._index + step))
            if index != self._index:
                self._index = index
                self._pos = float(index)
                self.update()
                self.changed.emit(self.OPTIONS[index][0])
            return
        super().keyPressEvent(event)


# --------------------------------------------------------------------------- #
# split slider
# --------------------------------------------------------------------------- #

class SplitSlider(QWidget):
    """A two-coloured balance control: amber = game cores, blue = the rest.

    The thumb marks the boundary between the two sets in physical cores; the
    engine keeps whole cores (SMT siblings together), so every stop is a sane
    split. `changed` fires on release so a drag doesn't re-pin per pixel.
    """

    changed = Signal(int)

    def __init__(self):
        super().__init__()
        self.setFixedSize(460, 44)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self._total = 2
        self._game = 1
        self._dragging = False
        self._hover = False

    def total(self) -> int:
        return self._total

    def game_cores(self) -> int:
        return self._game

    def is_dragging(self) -> bool:
        return self._dragging

    def set_total(self, total: int):
        total = max(2, int(total))
        if total != self._total:
            self._total = total
            self._game = min(self._game, total - 1)
            self.update()

    def set_game_cores(self, game: int):
        game = max(1, min(self._total - 1, int(game)))
        if game != self._game:
            self._game = game
            self.update()

    def _game_at(self, x: float) -> int:
        width = self.width() - 28.0
        return max(1, min(self._total - 1, round((x - 14.0) / width * self._total)))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self.set_game_cores(self._game_at(event.position().x()))
            self.update()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging:
            self.set_game_cores(self._game_at(event.position().x()))
        hovered = self.rect().contains(event.position().toPoint())
        if hovered != self._hover:
            self._hover = hovered
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging:
            self._dragging = False
            self.update()
            self.changed.emit(self._game)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Left, Qt.Key_Right):
            step = -1 if event.key() == Qt.Key_Left else 1
            value = max(1, min(self._total - 1, self._game + step))
            if value != self._game:
                self._game = value
                self.update()
                self.changed.emit(value)
            return
        super().keyPressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        width = self.width()
        mid = self.height() / 2.0
        pad = 14.0
        track_h = 10.0
        track = QRectF(pad, mid - track_h / 2, width - pad * 2, track_h)
        split_x = track.left() + track.width() * self._game / self._total

        path = QPainterPath()
        path.addRoundedRect(track, track_h / 2, track_h / 2)
        painter.save()
        painter.setClipPath(path)
        painter.setPen(Qt.NoPen)
        painter.fillRect(QRectF(track.left(), track.top(), split_x - track.left(), track_h), th.tint(th.AMBER_C, 200))
        painter.fillRect(QRectF(split_x, track.top(), track.right() - split_x + 1, track_h), th.tint(th.BLUE_C, 200))
        painter.restore()
        painter.setPen(QPen(th.LINE_C, 1))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(track, track_h / 2, track_h / 2)

        radius = 13.5 if (self._dragging or self._hover) else 12.0
        painter.setPen(QPen(th.tint(th.TEXT_C, 230), 2))
        painter.setBrush(th.q(th.INK))
        painter.drawEllipse(QPointF(split_x, mid), radius, radius)

        painter.setFont(th.font(8.2, QFont.DemiBold))
        painter.setPen(QPen(th.mix(th.TEXT_3_C, th.AMBER_C, 0.55)))
        painter.drawText(QRectF(0, 0, track.left() + 40, 16), int(Qt.AlignLeft | Qt.AlignVCenter), "Game")
        painter.setPen(QPen(th.mix(th.TEXT_3_C, th.BLUE_C, 0.55)))
        painter.drawText(QRectF(track.right() - 140, 0, 140, 16),
                         int(Qt.AlignRight | Qt.AlignVCenter), "Everything else")
        painter.end()


# --------------------------------------------------------------------------- #
# split stage: the chip, drawn as it splits and heals
# --------------------------------------------------------------------------- #

class SplitStage(QWidget):
    """One panel when everything is shared; two when a split is engaged.

    Panel widths are proportional to the physical cores on each side, so the
    8/4 preset reads at a glance. The transition between the two states is the
    whole point: the machine visibly comes apart and back together.
    """

    HEIGHT = 196

    def __init__(self):
        super().__init__()
        self.setFixedHeight(self.HEIGHT)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._game_cores: list[list[int]] = []
        self._other_cores: list[list[int]] = []
        self._from_game: list[list[int]] = []   # layout the morph animates away from
        self._from_other: list[list[int]] = []
        self._game_range = ""
        self._other_range = ""
        self._all_range = ""
        self._total = 0
        self._pos = 0.0
        self._target = 0.0
        self._warning_game = False
        self._warning_test = False
        self._samples = deque()  # (monotonic_ts, game_pct, test_pct)
        self._gaps = deque()     # recent poll gaps; their median sets the delay
        self._delay = 3.0        # curves are drawn this many seconds behind now
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(420)
        self._anim.setEasingCurve(QEasingCurve.InOutCubic)
        self._anim.valueChanged.connect(self._on_anim)
        self._morph = QVariantAnimation(self)
        self._morph.setDuration(520)
        self._morph.setEasingCurve(QEasingCurve.InOutCubic)
        self._morph.valueChanged.connect(self._on_morph)
        self._morph_t = 1.0
        self._scroll = QTimer(self)
        self._scroll.setInterval(33)
        self._scroll.timeout.connect(self._on_scroll)

    def add_sample(self, game_pct: float, test_pct: float):
        now = time.monotonic()
        if self._samples:
            gap = now - self._samples[-1][0]
            if 0.2 < gap < 20.0:
                self._gaps.append(gap)
                if len(self._gaps) > 8:
                    self._gaps.popleft()
                median = sorted(self._gaps)[len(self._gaps) // 2]
                # Draw well behind the newest sample so every new point is
                # interpolated into view instead of popping in at the edge.
                self._delay = max(2.5, min(10.0, median * 1.6))
        self._samples.append((now,
                              max(0.0, min(100.0, game_pct)),
                              max(0.0, min(100.0, test_pct))))
        cutoff = now - 75.0
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()
        if not self._scroll.isActive():
            self._scroll.start()

    def _on_scroll(self):
        # Left open behind a game, the charts have no business redrawing at
        # full rate. Once or twice a second still looks alive at a glance.
        interval = 33 if self.window().isActiveWindow() else 600
        if self._scroll.interval() != interval:
            self._scroll.setInterval(interval)
        self.update()

    def showEvent(self, event):
        if self._samples:
            self._scroll.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._scroll.stop()
        super().hideEvent(event)

    def set_data(self, topo, game_cpus, test_cpus, active: bool,
                 warning_game: bool = False, warning_test: bool = False):
        game = eng.parse_cpulist(game_cpus)
        test = eng.parse_cpulist(test_cpus)
        new_game = [core for core in topo.physical_cores() if set(core) & game]
        new_other = [core for core in topo.physical_cores() if core not in new_game]
        self._game_range = fmt_range(eng.format_cpulist(sorted(game)))
        self._other_range = fmt_range(eng.format_cpulist(sorted(test)))
        self._all_range = fmt_range(eng.format_cpulist(topo.all_cpus))
        self._warning_game = bool(warning_game)
        self._warning_test = bool(warning_test)
        old_game, old_other = self._game_cores, self._other_cores
        moved = bool(old_game) and (len(old_game) != len(new_game) or old_game != new_game)
        self._game_cores, self._other_cores = new_game, new_other
        self._total = len(new_game) + len(new_other)
        if moved:
            # Both partitions list the cores in physical order, so index i is
            # the same core on both sides and the dots can morph across.
            self._from_game, self._from_other = old_game, old_other
            self._morph.stop()
            self._morph.setStartValue(0.0)
            self._morph.setEndValue(1.0)
            if self.isVisible():
                self._morph.start()
            else:
                self._morph_t = 1.0
        target = 1.0 if active else 0.0
        if target != self._target:
            self._target = target
            if not self.isVisible():
                self._pos = target
                self.update()
                return
            self._anim.stop()
            self._anim.setStartValue(self._pos)
            self._anim.setEndValue(target)
            self._anim.start()

    def _on_anim(self, value):
        self._pos = float(value)
        self.update()

    def _on_morph(self, value):
        self._morph_t = float(value)
        if self._morph_t >= 1.0:
            self._from_game, self._from_other = [], []
        self.update()

    @staticmethod
    def _panel_pad(rect: QRectF) -> float:
        return 24.0 if rect.width() >= 260 else 16.0

    @staticmethod
    def _dot_metrics(inner_w: float, n: int):
        """Dot diameter and spacing that keep n dots inside inner_w."""
        gap = 9.0
        dot = max(4.0, min(13.0, (inner_w - gap * (n - 1)) / n))
        if dot * n + gap * (n - 1) > inner_w > 0:
            gap = max(2.0, (inner_w - dot * n) / max(1, n - 1))
        return dot, gap

    # -- painting ---------------------------------------------------------- #

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        if not self._total:
            painter.end()
            return

        p = self._pos
        t = self._morph_t
        morphing = t < 1.0 and bool(self._from_game)
        width = self.width()
        height = float(self.height())
        radius = 24.0

        game_fill = th.mix(th.q(th.SURFACE), th.tint(th.AMBER_C, 30), p)
        game_border = th.mix(th.LINE_C, th.tint(th.AMBER_C, 90), p)
        other_fill = th.mix(th.q(th.SURFACE), th.tint(th.BLUE_C, 24), p)
        other_border = th.mix(th.LINE_C, th.tint(th.BLUE_C, 74), p)
        shared_fill = th.q(th.SURFACE)
        shared_border = th.LINE_C

        n_to = max(1, len(self._game_cores))
        if morphing:
            n_from = max(1, len(self._from_game))
        else:
            n_from = n_to
        # The panel widths, numerals and dot positions all ride this float, so
        # a balance change reads as one continuous reshuffle.
        n_float = n_from + (n_to - n_from) * t
        game_num = max(1, round(n_float))
        other_num = max(1, self._total - game_num)

        if p < 0.995:
            # Shared state: a single quiet panel. The dots carry the balance
            # preset, so moving the slider stays visible while mode is off.
            alpha = 1.0 - p
            rect = QRectF(0, 0, width, height)
            base = th.q("#5b6474")
            game_c = th.mix(base, th.AMBER_C, 0.6)
            test_c = th.mix(base, th.BLUE_C, 0.6)
            colors = [
                th.mix(game_c if i < n_from else test_c,
                       game_c if i < n_to else test_c, t)
                for i in range(self._total)
            ]
            self._panel(
                painter, rect, radius, shared_fill, shared_border,
                label="All cores shared", label_alpha=alpha * 0.9,
                count_n=f"{self._total}", count_word="cores", count_alpha=alpha,
                sub=self._all_range, sub_alpha=alpha * 0.8,
                cores=self._game_cores + self._other_cores,
                dot_colors=colors, label_color=th.TEXT_3_C,
            )

        if p > 0.005:
            gap = 34.0 * p
            usable = width - gap
            game_w = usable * n_float / self._total
            game_rect = QRectF(0, 0, game_w, height)
            other_rect = QRectF(game_w + gap, 0, usable - game_w, height)
            fade = max(0.0, (p - 0.25) / 0.75)  # text arrives as the gap opens
            game_dot = th.mix(th.q("#5b6474"), th.AMBER_C, p)
            other_dot = th.mix(th.q("#5b6474"), th.BLUE_C, p)

            dot_layer = None
            if morphing:
                dot_layer = self._morph_dots(game_rect, other_rect, n_from, n_to,
                                             game_dot, other_dot, t, height)

            self._panel(
                painter, game_rect, radius, game_fill, game_border,
                label="Game", label_alpha=fade, label_color=th.mix(th.TEXT_3_C, th.q(th.AMBER_TEXT), p),
                count_n=f"{game_num}", count_word="core" if game_num == 1 else "cores",
                count_alpha=fade,
                sub=self._game_range, sub_alpha=fade * 0.85,
                cores=self._game_cores,
                dot_color=game_dot,
                draw_dots=not morphing,
                warning=self._warning_game,
                samples=self._samples, delay=self._delay, series=0, accent=th.AMBER_C,
            )
            self._panel(
                painter, other_rect, radius, other_fill, other_border,
                label="Everything else", label_alpha=fade, label_color=th.mix(th.TEXT_3_C, th.q(th.BLUE_TEXT), p),
                short_label="Other",
                count_n=f"{other_num}", count_word="core" if other_num == 1 else "cores",
                count_alpha=fade,
                sub=self._other_range, sub_alpha=fade * 0.85,
                cores=self._other_cores,
                dot_color=other_dot,
                draw_dots=not morphing,
                warning=self._warning_test,
                samples=self._samples, delay=self._delay, series=1, accent=th.BLUE_C,
            )
            if dot_layer:
                painter.setPen(Qt.NoPen)
                for center, color, dsz in dot_layer:
                    painter.setBrush(color)
                    painter.drawEllipse(center, dsz / 2, dsz / 2)
        painter.end()

    def _morph_dots(self, game_rect, other_rect, n_from, n_to, game_dot, other_dot, t, height):
        """Dot layer for a balance change: every dot slides from its old slot
        to its new one, recolouring as it crosses the divide."""
        pad_g = self._panel_pad(game_rect)
        pad_o = self._panel_pad(other_rect)
        inner_g = game_rect.width() - pad_g * 2
        inner_o = other_rect.width() - pad_o * 2
        dot_g, gap_g = self._dot_metrics(inner_g, n_to)
        dot_o, gap_o = self._dot_metrics(inner_o, self._total - n_to)
        layer = []

        def slot_x(rect, pad, dot, gap, slot):
            return rect.left() + pad + slot * (dot + gap) + dot / 2

        cy = height - height * 0.122
        for i in range(self._total):
            if i < n_from:
                fx, c0 = slot_x(game_rect, pad_g, dot_g, gap_g, i), game_dot
            else:
                fx, c0 = slot_x(other_rect, pad_o, dot_o, gap_o, i - n_from), other_dot
            if i < n_to:
                tx, c1 = slot_x(game_rect, pad_g, dot_g, gap_g, i), game_dot
            else:
                tx, c1 = slot_x(other_rect, pad_o, dot_o, gap_o, i - n_to), other_dot
            color = th.mix(c0, c1, t)
            layer.append((QPointF(fx + (tx - fx) * t, cy), color, dot_g if i < n_to else dot_o))
        return layer

    def _panel(self, painter, rect: QRectF, radius, fill, border, *, label, label_alpha,
               label_color=None, count_n, count_word, count_alpha, sub, sub_alpha, cores,
               dot_color=None, dot_colors=None, draw_dots=True, short_label="",
               warning=False, samples=None, delay=2.5, series=0, accent=None):
        painter.setPen(QPen(border, 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(rect, radius, radius)

        pad = self._panel_pad(rect)
        inner_w = rect.width() - pad * 2
        if inner_w < 24:
            return

        # Label row, elided so a narrow tile keeps its own label cleanly.
        label_color = label_color or th.TEXT_3_C
        lc = QColor(label_color)
        lc.setAlphaF(max(0.0, label_alpha * 0.95))
        label_font = th.font(9.4, QFont.DemiBold)
        label_metrics = QFontMetrics(label_font)
        drawn_label = ""
        if label_alpha > 0.02:
            drawn_label = label
            room = inner_w - (20 if warning else 0)
            if label_metrics.horizontalAdvance(drawn_label) > room:
                # A narrow tile prefers its compact name over an ellipsis.
                if short_label and label_metrics.horizontalAdvance(short_label) <= room:
                    drawn_label = short_label
                else:
                    drawn_label = label_metrics.elidedText(label, Qt.ElideRight,
                                                           max(26.0, room))
            painter.setFont(label_font)
            painter.setPen(QPen(lc))
            label_rect = QRectF(rect.left() + pad, rect.top() + rect.height() * 0.082,
                                inner_w, 16)
            painter.drawText(label_rect, int(Qt.AlignLeft | Qt.AlignVCenter), drawn_label)

        if warning and label_alpha > 0.05:
            # Cache-domain warning: a solid amber badge after the panel label.
            badge_x = rect.left() + pad + label_metrics.horizontalAdvance(drawn_label) + 10
            badge_y = label_rect.center().y()
            bc = QColor(th.AMBER)
            bc.setAlphaF(max(0.0, min(1.0, label_alpha)))
            painter.setPen(Qt.NoPen)
            painter.setBrush(bc)
            painter.drawEllipse(QPointF(badge_x, badge_y), 7.0, 7.0)
            pc = QColor(th.q("#221708"))
            pc.setAlphaF(max(0.0, min(1.0, label_alpha)))
            painter.setFont(th.font(8.4, QFont.Bold))
            painter.setPen(QPen(pc, 1.4))
            painter.drawText(QRectF(badge_x - 7, badge_y - 7, 14, 14),
                             int(Qt.AlignCenter), "!")

        # Count: a large numeral with a small unit word, baseline-aligned.
        # The word only joins the numeral when both fit the tile.
        num_font = th.font(21.0 if rect.width() >= 200 and rect.height() >= 180 else 17.0,
                           QFont.DemiBold)
        word_font = th.font(9.8, QFont.Medium)
        num_metrics = QFontMetrics(num_font)
        word_metrics = QFontMetrics(word_font)
        num_w = num_metrics.horizontalAdvance(count_n)
        baseline = rect.top() + rect.height() * 0.195 + num_metrics.ascent()
        nc = QColor(th.TEXT_C)
        nc.setAlphaF(max(0.0, count_alpha))
        wc = QColor(th.TEXT_2_C)
        wc.setAlphaF(max(0.0, count_alpha * 0.85))
        painter.setFont(num_font)
        painter.setPen(QPen(nc))
        painter.drawText(QPointF(rect.left() + pad, baseline), count_n)
        if num_w + 6 + word_metrics.horizontalAdvance(count_word) <= inner_w:
            painter.setFont(word_font)
            painter.setPen(QPen(wc))
            painter.drawText(QPointF(rect.left() + pad + num_w + 6, baseline), count_word)

        # Range row: the cpu list on the left, the live percentage on the
        # right; the list is elided so the two never collide.
        show_pct = bool(samples) and sub_alpha > 0.05
        pct_font = th.font(8.2, QFont.DemiBold, mono=True)
        pct_w = QFontMetrics(pct_font).horizontalAdvance("100%") + 10 if show_pct else 0.0
        avail = inner_w - pct_w
        sub_font = th.font(8.2, mono=True)
        sub_y = rect.top() + rect.height() * 0.388
        if avail >= 30:
            sc = QColor(th.TEXT_3_C)
            sc.setAlphaF(max(0.0, sub_alpha))
            sub_metrics = QFontMetrics(sub_font)
            text = sub
            if sub_metrics.horizontalAdvance(text) > avail:
                text = sub_metrics.elidedText(text, Qt.ElideRight, avail)
            painter.setFont(sub_font)
            painter.setPen(QPen(sc))
            painter.drawText(QRectF(rect.left() + pad, sub_y, avail, 14),
                             int(Qt.AlignLeft | Qt.AlignVCenter), text)
        if show_pct:
            cur = samples[-1][1 + series]
            vc = QColor(label_color)
            vc.setAlphaF(max(0.0, min(1.0, sub_alpha * 1.3)))
            painter.setFont(pct_font)
            painter.setPen(QPen(vc))
            painter.drawText(QRectF(rect.left() + pad, sub_y, inner_w, 14),
                             int(Qt.AlignRight | Qt.AlignVCenter), f"{cur:.0f}%")

        # Per-side usage curve in the tile's empty middle band. The curve is
        # rendered `delay` seconds behind now and the leading edge is
        # interpolated between samples, so fresh data slides in instead of
        # snapping in once per poll.
        if samples is not None and accent is not None and len(samples) >= 2:
            now = time.monotonic()
            chart_top = rect.top() + rect.height() * 0.51
            chart_bot = rect.bottom() - rect.height() * 0.245
            if chart_bot - chart_top > 14.0:
                clip = QPainterPath()
                clip.addRoundedRect(QRectF(rect.left() + 1.5, rect.top() + 1.5,
                                           rect.width() - 3, rect.height() - 3),
                                    max(1.0, radius - 1.5), max(1.0, radius - 1.5))
                painter.save()
                painter.setClipPath(clip)
                rate = inner_w / 60.0

                def x_of(ts):
                    return rect.right() - pad - (now - delay - ts) * rate

                def y_of(v):
                    return chart_bot - (max(0.0, min(100.0, v)) / 100.0) * (chart_bot - chart_top)

                tau = now - delay
                data = list(samples)
                cut = len(data)
                for i, entry in enumerate(data):
                    if entry[0] > tau:
                        cut = i
                        break
                boundary = rect.left() + pad
                visible = [(x_of(entry[0]), entry[1 + series]) for entry in data[:cut]]
                start = 0
                while start < len(visible) and visible[start][0] < boundary:
                    start += 1
                pts = []
                if start < len(visible):
                    if start > 0:
                        # Let the tail slide out through the edge: interpolate
                        # at the boundary instead of dropping whole samples,
                        # which yanked the left end once per poll.
                        x0, v0 = visible[start - 1]
                        x1, v1 = visible[start]
                        f = (boundary - x0) / max(1e-6, x1 - x0)
                        pts.append(QPointF(boundary, y_of(v0 + (v1 - v0) * f)))
                    for x, v in visible[start:]:
                        pts.append(QPointF(x, y_of(v)))
                if 0 < cut:
                    if cut < len(data):
                        t0, g0, e0 = data[cut - 1]
                        t1, g1, e1 = data[cut]
                        f = (tau - t0) / max(1e-6, t1 - t0)
                        f = 0.0 if f < 0.0 else (1.0 if f > 1.0 else f)
                        v0, v1 = (g0, e0)[series], (g1, e1)[series]
                        vx = v0 + (v1 - v0) * f
                        lead_x = x_of(t0) + (x_of(t1) - x_of(t0)) * f
                    else:
                        t0, g0, e0 = data[-1]
                        vx = (g0, e0)[series]
                        lead_x = x_of(t0)
                    pts.append(QPointF(lead_x, y_of(vx)))
                if len(pts) >= 2:
                    path = QPainterPath(pts[0])
                    for i in range(1, len(pts)):
                        px, py = pts[i - 1].x(), pts[i - 1].y()
                        cx, cy = pts[i].x(), pts[i].y()
                        path.quadTo(QPointF(px, py), QPointF((px + cx) / 2, (py + cy) / 2))
                        path.lineTo(pts[i])
                    fill_path = QPainterPath(path)
                    fill_path.lineTo(pts[-1].x(), chart_bot)
                    fill_path.lineTo(pts[0].x(), chart_bot)
                    fill_path.closeSubpath()
                    grad = QLinearGradient(0, chart_top, 0, chart_bot)
                    grad.setColorAt(0.0, th.tint(accent, 90))
                    grad.setColorAt(1.0, th.tint(accent, 0))
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QBrush(grad))
                    painter.drawPath(fill_path)
                    painter.setBrush(Qt.NoBrush)
                    painter.setPen(QPen(th.tint(accent, 235), 1.6))
                    painter.drawPath(path)
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(accent)
                    painter.drawEllipse(pts[-1], 2.4, 2.4)
                painter.restore()

        # One dot per physical core, sized to fit the panel.
        if draw_dots:
            colors = dot_colors or [dot_color] * len(cores)
            n = max(1, len(cores))
            dot, gap = self._dot_metrics(inner_w, n)
            cy = rect.bottom() - rect.height() * 0.122
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(rect.left() + 1.5, rect.top() + 1.5,
                                       rect.width() - 3, rect.height() - 3),
                                max(1.0, radius - 1.5), max(1.0, radius - 1.5))
            painter.save()
            painter.setClipPath(clip)
            painter.setPen(Qt.NoPen)
            x = rect.left() + pad
            for color in colors:
                painter.setBrush(color)
                painter.drawEllipse(QPointF(x + dot / 2, cy), dot / 2, dot / 2)
                x += dot + gap
            painter.restore()


# --------------------------------------------------------------------------- #

class ProcessModel(QAbstractTableModel):
    """Every process, updated in place so selection and scrolling survive."""

    HEADERS = ["Process", "CPU %", "Threads", "Role", "Cores"]
    WIDTHS = [340, 84, 92, 132, 150]
    NUMERIC = (1, 2)
    RoleKind = Qt.UserRole + 1
    SortKey = Qt.UserRole + 2
    SubLine = Qt.UserRole + 3

    def __init__(self):
        super().__init__()
        self._rows: list[dict] = []

    def set_rows(self, rows):
        rows = sorted(rows, key=lambda row: row["pid"])
        wanted = {row["pid"] for row in rows}
        for index in range(len(self._rows) - 1, -1, -1):
            if self._rows[index]["pid"] not in wanted:
                self.beginRemoveRows(QModelIndex(), index, index)
                del self._rows[index]
                self.endRemoveRows()
        for index, row in enumerate(rows):
            if index >= len(self._rows) or self._rows[index]["pid"] != row["pid"]:
                self.beginInsertRows(QModelIndex(), index, index)
                self._rows.insert(index, row)
                self.endInsertRows()
            else:
                self._rows[index] = row
        if rows:
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(len(rows) - 1, len(self.HEADERS) - 1))

    def row(self, index) -> dict:
        return self._rows[index]

    def rowCount(self, parent=QModelIndex()):  # noqa: B008
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):  # noqa: B008
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation != Qt.Horizontal:
            return None
        if role == Qt.DisplayRole:
            return self.HEADERS[section].upper()
        if role == Qt.TextAlignmentRole:
            side = Qt.AlignRight if section in self.NUMERIC else Qt.AlignLeft
            return int(side | Qt.AlignVCenter)
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self._rows[index.row()]
        column = index.column()
        if role == Qt.DisplayRole:
            return (row["name"], f"{row['cpu']:.1f}", str(row["threads"]),
                    th.ROLE_LABEL.get(row["role"], row["role"]),
                    fmt_range(row["affinity"]))[column]
        if role == self.SortKey:
            return (row["name"].lower(), row["cpu"], row["threads"],
                    row["role"], row["affinity"])[column]
        if role == self.RoleKind:
            return row["role"]
        if role == self.SubLine:
            return f"pid {row['pid']}" + (f" · {row['scope']}" if row["scope"] else "")
        if role == Qt.TextAlignmentRole and column in self.NUMERIC:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        if role == Qt.ToolTipRole:
            return (f"pid {row['pid']}   threads {row['threads']}\n"
                    f"cores {row['affinity']}\nunit {row['scope'] or '-'}")
        return None


class ProcessFilter(QSortFilterProxyModel):
    def __init__(self, model):
        super().__init__()
        self.setSourceModel(model)
        self.setSortRole(ProcessModel.SortKey)
        self.setDynamicSortFilter(True)
        self._needle = ""
        self._show_all = False

    def set_filter(self, text):
        self._needle = text.strip().lower()
        self.invalidate()

    def set_show_all(self, show_all):
        self._show_all = bool(show_all)
        self.invalidate()

    def filterAcceptsRow(self, source_row, _parent):
        row = self.sourceModel().row(source_row)
        if not (self._show_all or row["own"]):
            return False
        needle = self._needle
        return (not needle or needle in row["name"].lower() or needle in row["scope"].lower()
                or needle == str(row["pid"])
                or needle in th.ROLE_LABEL.get(row["role"], "").lower())


class ProcDelegate(QStyledItemDelegate):
    """Quiet rows: the name carries a pid sub-line, roles are a dot and a word."""

    def __init__(self):
        super().__init__()
        self.sans = th.font(9.8)
        self.sub = th.font(7.9)
        self.mono = th.font(8.8, mono=True)
        self.role_font = th.font(8.8, QFont.DemiBold)
        self.pad = 16

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(option.rect)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        if selected:
            painter.setPen(Qt.NoPen)
            painter.setBrush(th.tint(th.AMBER_C, 30))
            painter.drawRoundedRect(rect.adjusted(6, 3, -6, -3), 9, 9)
        elif hovered:
            painter.setPen(Qt.NoPen)
            painter.setBrush(th.tint(th.TEXT_C, 8))
            painter.drawRoundedRect(rect.adjusted(6, 3, -6, -3), 9, 9)

        column = index.column()
        role = index.data(ProcessModel.RoleKind)
        text = index.data(Qt.DisplayRole) or ""

        if column == 0:
            self._name(painter, rect, index, role)
        elif column == 3:
            self._role(painter, rect, text, role)
        else:
            align = Qt.AlignRight if column in ProcessModel.NUMERIC else Qt.AlignLeft
            color = th.TEXT_2_C if column == 4 else th.TEXT_C
            self._text(painter, rect, text, column in (1, 2, 4), align, color)
        painter.restore()

    def _text(self, painter, rect, text, mono, align, color):
        painter.setFont(self.mono if mono else self.sans)
        painter.setPen(QPen(color))
        inner = rect.adjusted(self.pad, 0, -self.pad, 0)
        metrics = QFontMetrics(painter.font())
        elided = metrics.elidedText(text, Qt.ElideRight, int(inner.width()))
        painter.drawText(inner, int(align | Qt.AlignVCenter), elided)

    def _role(self, painter, rect, text, role):
        accent = th.ROLE_ACCENT.get(role, th.GRAY_C)
        text_color = th.ROLE_TEXT.get(role, th.GRAY_TEXT) if role != "other" else th.TEXT_3
        painter.setPen(Qt.NoPen)
        painter.setBrush(accent)
        dot_x = rect.left() + self.pad + 3.5
        painter.drawEllipse(QPointF(dot_x, rect.center().y()), 3.5, 3.5)
        painter.setFont(self.role_font)
        painter.setPen(QPen(QColor(text_color)))
        inner = rect.adjusted(self.pad + 12, 0, -self.pad, 0)
        metrics = QFontMetrics(painter.font())
        elided = metrics.elidedText(text, Qt.ElideRight, int(inner.width()))
        painter.drawText(inner, int(Qt.AlignLeft | Qt.AlignVCenter), elided)

    def _name(self, painter, rect, index, role):
        name = index.data(Qt.DisplayRole) or ""
        pid_line = index.data(ProcessModel.SubLine) or ""
        painter.setFont(self.sans)
        painter.setPen(QPen(th.TEXT_C))
        top = QRectF(rect.left() + self.pad, rect.top() + 6, rect.width() - self.pad - 12, 17)
        metrics = QFontMetrics(self.sans)
        painter.drawText(top, int(Qt.AlignLeft | Qt.AlignVCenter),
                         metrics.elidedText(name, Qt.ElideRight, int(top.width())))
        if pid_line:
            painter.setFont(self.sub)
            painter.setPen(QPen(th.TEXT_3_C))
            bottom = QRectF(rect.left() + self.pad, rect.top() + 22, rect.width() - self.pad - 12, 13)
            metrics = QFontMetrics(self.sub)
            painter.drawText(bottom, int(Qt.AlignLeft | Qt.AlignVCenter),
                             metrics.elidedText(pid_line, Qt.ElideMiddle, int(bottom.width())))


# --------------------------------------------------------------------------- #
# settings row
# --------------------------------------------------------------------------- #

class SettingRow(QWidget):
    """Title and description on the left, control on the right."""

    def __init__(self, title: str, description: str, control: QWidget | None = None):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 10)
        layout.setSpacing(18)
        text = QVBoxLayout()
        text.setSpacing(2)
        title_label = QLabel(title)
        title_label.setObjectName("SettingTitle")
        text.addWidget(title_label)
        self._description = QLabel(description)
        self._description.setObjectName("SettingDesc")
        self._description.setWordWrap(True)
        text.addWidget(self._description)
        layout.addLayout(text, 1)
        if control is not None:
            layout.addWidget(control, 0, Qt.AlignTop)

    def set_description(self, text: str):
        self._description.setText(text)


# --------------------------------------------------------------------------- #
# main window
# --------------------------------------------------------------------------- #

MODE_DESCRIPTIONS = {
    "off": "Everything shares every core. Nothing is touched.",
    "boost": "The game keeps every core and everything else yields to it.",
    "smart": "Tests, builds and agents move to the other side. The rest stays put.",
    "hard": "Everything except the game moves to the other side.",
}


class MainWindow(QMainWindow):
    _load_finished = Signal(int)

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.engine = app.engine
        self.cfg = app.cfg
        self.setWindowTitle("CoreSplit")
        self.setWindowIcon(th.make_icon("off"))
        self.resize(1000, 760)
        self.setMinimumSize(620, 440)
        self._pending_mode: str | None = None
        self._mode = "off"
        self._snap: dict | None = None
        self._pending_timer = QTimer(self)
        self._pending_timer.setSingleShot(True)
        self._pending_timer.setInterval(3000)
        self._pending_timer.timeout.connect(self._pending_expired)

        self._build()
        self._refresh_guard_hint()
        app.snapshot.connect(self._on_snapshot)
        app.log.connect(self._append_log)
        app.settings_changed.connect(self._sync_settings)
        app.show_requested.connect(self.raise_window)
        app.hide_requested.connect(self.hide)
        self._load_finished.connect(self._test_load_done)

    # -- construction ------------------------------------------------------ #

    def _build(self):
        root = QWidget()
        root.setObjectName("Root")
        self.setCentralWidget(root)

        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addLayout(self._header())

        self.stack = QStackedWidget()
        self.stack.addWidget(self._status_page())
        self.stack.addWidget(self._processes_page())
        self.stack.addWidget(self._settings_page())
        # Pages scroll instead of clipping when the window is small, so
        # quarter-tiling stays usable.
        pages = QScrollArea()
        pages.setWidgetResizable(True)
        pages.setFrameShape(QFrame.NoFrame)
        pages.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        pages.viewport().setObjectName("ScrollViewport")
        pages.setWidget(self.stack)
        outer.addWidget(pages, 1)

    def resizeEvent(self, event):
        if hasattr(self, "stage"):
            # The stage rides the window width so tiled layouts shrink it with
            # everything else instead of forcing a tall minimum window.
            self.stage.setFixedHeight(
                max(148, min(SplitStage.HEIGHT, round(self.width() * 0.205))))
        super().resizeEvent(event)

    def _header(self):
        row = QHBoxLayout()
        row.setContentsMargins(28, 18, 20, 14)
        row.setSpacing(4)

        wordmark = QLabel(
            f'<span style="font-weight:600; color:{th.TEXT};">Core</span>'
            f'<span style="font-weight:850; color:{th.TEXT};">Split</span>')
        wordmark.setTextFormat(Qt.RichText)
        row.addWidget(wordmark)
        row.addStretch(1)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        for index, name in enumerate(("Status", "Processes", "Settings")):
            button = variant(QPushButton(name), "nav")
            button.setCheckable(True)
            button.setChecked(index == 0)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _=False, i=index: self._show_page(i))
            self._nav_group.addButton(button, index)
            row.addWidget(button)
        return row

    def _show_page(self, index):
        self.stack.setCurrentIndex(index)
        self._render()

    # -- page 1: status ---------------------------------------------------- #

    def _status_page(self):
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(40, 8, 40, 26)
        outer.setSpacing(0)

        column = QVBoxLayout()
        column.setSpacing(0)

        self.eyebrow = QLabel("Starting…")
        self.eyebrow.setFont(th.font(10.6, QFont.DemiBold))
        self.eyebrow.setAlignment(Qt.AlignCenter)
        self.eyebrow.setStyleSheet(f"color: {th.TEXT_3}; background: transparent;")
        column.addWidget(self.eyebrow)
        column.addSpacing(10)

        self.title = QLabel("CoreSplit")
        self.title.setFont(th.font(24, QFont.DemiBold))
        self.title.setAlignment(Qt.AlignCenter)
        self.title.setWordWrap(True)
        self.title.setStyleSheet("background: transparent;")
        column.addWidget(self.title)
        column.addSpacing(8)

        self.subtitle = QLabel("")
        self.subtitle.setFont(th.font(9.6))
        self.subtitle.setStyleSheet(f"color: {th.TEXT_2}; background: transparent;")
        self.subtitle.setAlignment(Qt.AlignCenter)
        self.subtitle.setWordWrap(True)
        column.addWidget(self.subtitle)

        self.not_game = variant(QPushButton("Not a game?"), "link")
        self.not_game.setCursor(Qt.PointingHandCursor)
        self.not_game.setToolTip("Stop treating this program as a game, now and in the future")
        self.not_game.clicked.connect(self._dismiss_game)
        policy = self.not_game.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.not_game.setSizePolicy(policy)
        self.not_game.setVisible(False)
        column.addWidget(self.not_game, 0, Qt.AlignCenter)

        column.addStretch(1)

        stage_holder = QHBoxLayout()
        stage_holder.addStretch(1)
        self.stage = SplitStage()
        stage_holder.addWidget(self.stage, 12)
        stage_holder.addStretch(1)
        column.addLayout(stage_holder)

        column.addSpacing(20)

        slider_holder = QHBoxLayout()
        slider_holder.addStretch(1)
        self.slider = SplitSlider()
        self.slider.changed.connect(self._slider_changed)
        slider_holder.addWidget(self.slider)
        slider_holder.addStretch(1)
        column.addLayout(slider_holder)
        column.addSpacing(6)

        self.slider_caption = QLabel("")
        self.slider_caption.setFont(th.font(8.8))
        self.slider_caption.setStyleSheet(f"color: {th.TEXT_3}; background: transparent;")
        self.slider_caption.setAlignment(Qt.AlignCenter)
        self.slider_caption.setWordWrap(True)
        column.addWidget(self.slider_caption)

        column.addStretch(1)

        selector_holder = QHBoxLayout()
        selector_holder.addStretch(1)
        self.segments = ModeSelector()
        self.segments.changed.connect(self._user_set_mode)
        selector_holder.addWidget(self.segments)
        selector_holder.addStretch(1)
        column.addLayout(selector_holder)
        column.addSpacing(12)

        self.mode_desc = QLabel(MODE_DESCRIPTIONS["off"])
        self.mode_desc.setFont(th.font(9.2))
        self.mode_desc.setStyleSheet(f"color: {th.TEXT_3}; background: transparent;")
        self.mode_desc.setAlignment(Qt.AlignCenter)
        self.mode_desc.setWordWrap(True)
        column.addWidget(self.mode_desc)

        column.addStretch(1)

        auto_row = QHBoxLayout()
        auto_row.addStretch(1)
        auto_row.setSpacing(10)
        self.auto_check = Switch()
        self.auto_check.setChecked(bool(self.cfg["auto_enable"]))
        auto_label = QLabel("Engage automatically when a game starts")
        auto_label.setFont(th.font(9.4))
        auto_label.setStyleSheet(f"color: {th.TEXT_2}; background: transparent;")
        auto_row.addWidget(self.auto_check)
        auto_row.addWidget(auto_label)

        using = QLabel("using")
        using.setFont(th.font(9.0))
        using.setStyleSheet(f"color: {th.TEXT_3}; background: transparent;")
        auto_row.addSpacing(6)
        auto_row.addWidget(using)
        self.auto_mode = QComboBox()
        self.auto_mode.addItem("Hard split", "hard")
        self.auto_mode.addItem("Smart split", "smart")
        self.auto_mode.addItem("Boost", "boost")
        index = self.auto_mode.findData(self.cfg["auto_mode"])
        self.auto_mode.setCurrentIndex(max(0, index))
        self.auto_mode.setCursor(Qt.PointingHandCursor)
        auto_row.addWidget(self.auto_mode)
        auto_row.addStretch(1)
        column.addLayout(auto_row)

        column.addSpacing(10)

        guard_row = QHBoxLayout()
        guard_row.addStretch(1)
        guard_row.setSpacing(10)
        self.guard_check = Switch()
        self.guard_check.setChecked(bool(self.cfg["focus_guard"]))
        self.guard_check.toggled.connect(self.app.set_focus_guard)
        guard_label = QLabel("Focus guard: agent windows can't interrupt the game")
        guard_label.setFont(th.font(9.4))
        guard_label.setStyleSheet(f"color: {th.TEXT_2}; background: transparent;")
        guard_row.addWidget(self.guard_check)
        guard_row.addWidget(guard_label)
        guard_row.addStretch(1)
        column.addLayout(guard_row)

        column.addSpacing(4)

        self.guard_hint = QLabel("")
        self.guard_hint.setFont(th.font(8.6))
        self.guard_hint.setStyleSheet(f"color: {th.AMBER_TEXT}; background: transparent;")
        self.guard_hint.setAlignment(Qt.AlignCenter)
        self.guard_hint.setVisible(False)
        column.addWidget(self.guard_hint)

        column.addSpacing(10)

        self.recent = QLabel("")
        self.recent.setFont(th.font(8.4))
        self.recent.setStyleSheet(f"color: {th.TEXT_3}; background: transparent;")
        self.recent.setAlignment(Qt.AlignCenter)
        self.recent.setWordWrap(True)
        column.addWidget(self.recent)

        outer.addLayout(column, 1)

        self.auto_check.toggled.connect(self._auto_toggled)
        self.auto_mode.currentIndexChanged.connect(self._auto_mode_changed)
        return page

    # -- page 2: processes ------------------------------------------------- #

    def _processes_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 4, 28, 22)
        layout.setSpacing(12)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(12)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Search processes")
        self.filter.setClearButtonEnabled(True)
        self.filter.setFixedWidth(250)
        self.filter.textChanged.connect(self._filter_changed)
        toolbar.addWidget(self.filter)

        self.show_all = QCheckBox("All users")
        self.show_all.toggled.connect(self._show_all_toggled)
        toolbar.addWidget(self.show_all)
        toolbar.addStretch(1)
        actions = QHBoxLayout()
        actions.setSpacing(8)

        self.proc_message = QLabel("")
        self.proc_message.setFont(th.font(8.8))
        self.proc_message.setStyleSheet(f"color: {th.TEXT_2}; background: transparent;")
        self._proc_message_timer = QTimer(self)
        self._proc_message_timer.setSingleShot(True)
        self._proc_message_timer.timeout.connect(lambda: self.proc_message.setText(""))

        self._pin_game_btn = variant(QPushButton("Pin to game side"), "ghost")
        self._pin_game_btn.clicked.connect(lambda: self._pin_selected("game"))
        actions.addWidget(self._pin_game_btn)

        self._pin_test_btn = variant(QPushButton("Pin to other side"), "ghost")
        self._pin_test_btn.clicked.connect(lambda: self._pin_selected("test"))
        actions.addWidget(self._pin_test_btn)

        release = variant(QPushButton("Release"), "ghost")
        release.clicked.connect(self._release_selected)
        actions.addWidget(release)

        as_game = variant(QPushButton("This is a game"), "ghost")
        as_game.setToolTip("Always recognise the selected program as a game")
        as_game.clicked.connect(self._mark_as_game)
        actions.addWidget(as_game)
        layout.addLayout(toolbar)

        self.model = ProcessModel()
        self.proxy = ProcessFilter(self.model)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self._delegate = ProcDelegate()
        self.table.setItemDelegate(self._delegate)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(1, Qt.DescendingOrder)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setWordWrap(False)
        self.table.setMouseTracking(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(46)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        header.setHighlightSections(False)
        header.setFixedHeight(34)
        for index, width in enumerate(ProcessModel.WIDTHS):
            self.table.setColumnWidth(index, width)

        # A soft empty state instead of a silent void.
        table_holder = QWidget()
        stack = QStackedLayout(table_holder)
        stack.setStackingMode(QStackedLayout.StackAll)
        stack.addWidget(self.table)
        self.empty_hint = QLabel("No processes match")
        self.empty_hint.setFont(th.font(9.4))
        self.empty_hint.setStyleSheet(f"color: {th.TEXT_3}; background: transparent;")
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.empty_hint.setVisible(False)
        stack.addWidget(self.empty_hint)
        stack.setCurrentWidget(self.table)
        layout.addWidget(table_holder, 1)
        actions.addStretch(1)
        actions.addWidget(self.proc_message)
        layout.addLayout(actions)
        return page

    # -- page 3: settings -------------------------------------------------- #

    def _settings_page(self):
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.viewport().setObjectName("ScrollViewport")

        content = QWidget()
        content.setObjectName("ScrollContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(40, 6, 40, 26)
        layout.setSpacing(6)

        # -- the split ------------------------------------------------------ #
        layout.addWidget(caps("The split", th.TEXT_3, 8.2))
        layout.addSpacing(4)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        grid.addWidget(caps("Game keeps", th.TEXT_2, 7.6), 0, 0)
        grid.addWidget(caps("Everything else gets", th.TEXT_2, 7.6), 0, 1)
        self.game_cpus = QLineEdit(self.cfg["game_cpus"])
        self.test_cpus = QLineEdit(self.cfg["test_cpus"])
        self.game_cpus.setPlaceholderText("e.g. 0-5,12-17")
        self.test_cpus.setPlaceholderText("e.g. 6-11,18-23")
        self.game_cpus.textChanged.connect(self._update_split_hint)
        self.test_cpus.textChanged.connect(self._update_split_hint)
        grid.addWidget(self.game_cpus, 1, 0)
        grid.addWidget(self.test_cpus, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        presets_row = QHBoxLayout()
        presets_row.setSpacing(8)
        for label, cores in self._presets():
            button = variant(QPushButton(label), "ghost")
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(lambda _=False, c=cores: self._apply_preset(c))
            presets_row.addWidget(button)
        presets_row.addStretch(1)
        apply_button = variant(QPushButton("Apply split"), "primary")
        apply_button.setCursor(Qt.PointingHandCursor)
        apply_button.clicked.connect(self._apply_split)
        presets_row.addWidget(apply_button)
        layout.addLayout(presets_row)

        self.split_hint = QLabel("")
        self.split_hint.setObjectName("Hint")
        self.split_hint.setWordWrap(True)
        layout.addSpacing(2)
        layout.addWidget(self.split_hint)

        layout.addSpacing(18)
        layout.addWidget(divider())
        layout.addSpacing(14)

        # -- behaviour ------------------------------------------------------ #
        layout.addWidget(caps("Behaviour", th.TEXT_3, 8.2))
        layout.addSpacing(4)

        self.priority_check = Switch()
        self.priority_check.setChecked(bool(self.cfg["game_priority"]))
        self.priority_check.toggled.connect(self._options_changed)
        reversible = eng.prio.can_set_nice(os.getpid(), 0)
        layout.addWidget(SettingRow(
            "Prioritise the game",
            "Everything on the other side also yields disk access"
            + (" and CPU time to the game." if reversible else
               " to the game. Your system does not let programs raise a CPU "
               "priority again, so CoreSplit leaves those alone; the README "
               "explains how to allow it."),
            self.priority_check))

        self.favour_check = Switch()
        self.favour_check.setChecked(bool(self.cfg["favour_foreground"]))
        self.favour_check.toggled.connect(self._options_changed)
        layout.addWidget(SettingRow(
            "Favour the foreground game",
            "With two games open, each gets its own cores on the game side and "
            "the background one yields priority to the one being played.",
            self.favour_check))

        self.autostart_check = Switch()
        self.autostart_check.setChecked(autostart_path().exists())
        self.autostart_check.toggled.connect(self._autostart_toggled)
        layout.addWidget(SettingRow(
            "Start CoreSplit at login",
            "Hidden in the tray, ready before the first game launches.",
            self.autostart_check))

        self.own_lists = SettingRow("Your games", " ", self._forget_button())
        layout.addWidget(self.own_lists)

        layout.addSpacing(14)
        layout.addWidget(divider())
        layout.addSpacing(14)

        # -- tools ---------------------------------------------------------- #
        layout.addWidget(caps("Tools", th.TEXT_3, 8.2))
        layout.addSpacing(4)

        steam_button = variant(QPushButton("Copy"), "ghost")
        steam_button.setCursor(Qt.PointingHandCursor)
        steam_button.clicked.connect(self._copy_steam_option)
        layout.addWidget(SettingRow(
            "Steam launch option",
            "Starts a game on its side of the CPU from the first moment. Paste it "
            "into the game's launch options.",
            steam_button))

        wrapper_button = variant(QPushButton("Install"), "ghost")
        wrapper_button.setCursor(Qt.PointingHandCursor)
        wrapper_button.clicked.connect(self._install_wrapper)
        layout.addWidget(SettingRow(
            "testcpus wrapper",
            "Run a one-off command on the other side from any shell: "
            "testcpus cargo test",
            wrapper_button))

        load_button = self.load_button = variant(QPushButton("Run"), "ghost")
        load_button.setCursor(Qt.PointingHandCursor)
        load_button.clicked.connect(self._run_test_load)
        layout.addWidget(SettingRow(
            "Test load",
            "Ten seconds of full load on the other side. Watch the game's frame "
            "time stay flat: that is the split working.",
            load_button))

        reset_button = variant(QPushButton("Release all"), "danger")
        reset_button.setCursor(Qt.PointingHandCursor)
        reset_button.clicked.connect(self._reset_all)
        layout.addWidget(SettingRow(
            "Release everything",
            "Turn the mode off and put every process back to normal.",
            reset_button))

        self.tools_hint = QLabel("")
        self.tools_hint.setObjectName("Hint")
        self.tools_hint.setWordWrap(True)
        layout.addSpacing(2)
        layout.addWidget(self.tools_hint)

        layout.addSpacing(18)
        layout.addWidget(divider())
        layout.addSpacing(14)

        # -- activity ------------------------------------------------------- #
        layout.addWidget(caps("Activity", th.TEXT_3, 8.2))
        layout.addSpacing(8)
        log_panel = QFrame()
        log_panel.setStyleSheet(
            f"background: {th.SURFACE}; border: 1px solid {th.LINE_SOFT}; border-radius: 14px;")
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(14, 10, 14, 10)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setAcceptRichText(True)
        self.log_view.setFont(th.font(8.6, mono=True))
        self.log_view.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.log_view.setFixedHeight(170)
        self.log_view.document().setMaximumBlockCount(400)
        log_layout.addWidget(self.log_view)
        layout.addWidget(log_panel)

        layout.addStretch(1)

        scroll.setWidget(content)
        outer.addWidget(scroll)
        self._show_own_lists()
        return page

    # -- engine -> ui ------------------------------------------------------ #

    def _on_snapshot(self, snap):
        mode = snap["mode"]
        # While a user-picked mode is in flight, snapshots must not move the
        # selector: the engine's echo of the old mode would drag it back
        # before the new mode lands. Matching echoes confirm and unlock.
        if self._pending_mode is None or mode == self._pending_mode:
            if self._pending_mode is not None:
                self._pending_expired()
                self._pending_timer.stop()
            self.segments.set_mode(mode)
        if mode != self._mode:
            self.setWindowIcon(th.make_icon(mode))
        self._mode = mode
        self._snap = snap

        # Per-side usage as a share of each side's capacity, charted in the
        # tiles. A process at 100 keeps one CPU busy.
        shares = []
        for role, cpus in (("game", snap["game_cpus"]), ("test", snap["test_cpus"])):
            busy = sum(row["cpu"] for row in snap["procs"] if row["role"] == role)
            shares.append(busy / max(1, len(eng.parse_cpulist(cpus))))
        self.stage.add_sample(*shares)
        self._render()

    def _render(self):
        """Draw the last snapshot. Skipped while hidden in the tray, which is
        where the window spends the time that matters."""
        snap = self._snap
        if snap is None or not self.isVisible():
            return
        page = self.stack.currentIndex()
        if page == 0:
            self._show_split(snap["game_cpus"], snap["test_cpus"])
            self._update_status_text(snap)
        elif page == 1:
            self.model.set_rows(snap["procs"])
            self.empty_hint.setVisible(self.proxy.rowCount() == 0)
        else:
            self._update_split_hint()

    def _show_split(self, game_cpus: str, test_cpus: str):
        topo = self.engine.topo
        game, test = eng.parse_cpulist(game_cpus), eng.parse_cpulist(test_cpus)
        self.stage.set_data(
            topo, game_cpus, test_cpus, active=self._mode in ("smart", "hard"),
            warning_game=topo.span(game) > 1, warning_test=False)
        self.slider.set_total(len(topo.physical_cores()))
        if not self.slider.is_dragging():
            self.slider.set_game_cores(topo.core_count(game))
        self._update_slider_caption(game, test)

    def showEvent(self, event):
        super().showEvent(event)
        self._render()

    def _pending_expired(self):
        # The engine never echoed the new mode (e.g. it is not running):
        # release the lock so the selector isn't stuck dimmed.
        self._pending_mode = None
        self.segments.set_busy(False)

    def _update_slider_caption(self, game, test):
        topo = self.engine.topo
        text = f"{topo.core_count(game)} / {topo.core_count(test)} cores"
        if self._mode in ("off", "boost"):
            text = f"In a split: {text}"
        warn = topo.span(game) > 1
        if topo.hybrid:
            text += (" · the game also runs on efficiency cores, which are slower"
                     if warn else " · the game stays on the performance cores")
        elif len(topo.ccds) < 2:
            text += " · this CPU has one shared cache, so any balance works"
        elif warn:
            text += (f" · the game's cores span {topo.span(game)} caches, which costs a few percent "
                     "unless it truly needs the extra cores")
        elif topo.span(test) == len(topo.ccds):
            text += " · the game shares its cache with other work"
        else:
            text += " · the game has its cache to itself"
        self.slider_caption.setText(text)
        self.slider_caption.setStyleSheet(
            f"color: {th.AMBER_TEXT if warn else th.TEXT_3}; background: transparent;")

    def _update_status_text(self, snap):
        mode, game, counts = snap["mode"], snap.get("game"), snap["counts"]
        word = {"off": "Off", "boost": "Boost", "smart": "Smart split", "hard": "Hard split"}[mode]
        accent = {"off": th.TEXT_3, "smart": th.BLUE_TEXT}.get(mode, th.AMBER_TEXT)
        others = " + ".join(snap["games"][1:])
        alongside = f" · alongside {others}" if others else ""
        cores = self.engine.topo.core_count(self.engine.topo.all_cpus)

        if mode == "off" and game:
            state, title = "a game is running", game["name"]
            text = "Nothing is moved out of its way. Pick a mode to protect it."
        elif mode == "off":
            state, title = "waiting for a game" if self.cfg["auto_enable"] else "idle", "Nothing is pinned"
            text = f"All {cores} cores serve whatever you run."
        elif mode == "boost" and game:
            state, title = "protecting", game["name"]
            text = f"{eng.processes(counts['yield'])} make way for it on all {cores} cores{alongside}"
        elif mode == "boost":
            state, title = "waiting for a game", "No game running"
            text = "Nothing changes until a game starts."
        elif game:
            state, title = "protecting", game["name"]
            text = f"{eng.processes(counts['test'])} moved out of its way · found via {game['reason']}{alongside}"
        else:
            state, title = "on", "No game running"
            text = f"The game side is free: {eng.processes(counts['test'])} already moved over."
        self.eyebrow.setText(f"{word} · {state}")
        self.eyebrow.setStyleSheet(f"color: {accent}; background: transparent;")
        self.title.setText(title)
        self.subtitle.setText(text)
        self.mode_desc.setText(MODE_DESCRIPTIONS[mode])
        self.not_game.setVisible(game is not None)

    def _append_log(self, line):
        match = re.match(r"^\[(\d\d:\d\d:\d\d)\]\s*(.*)$", line)
        if match:
            stamp, body_text = match.group(1), match.group(2)
            body = (f'<span style="color:{th.TEXT_3}">{stamp}</span>'
                    f'&nbsp;&nbsp;<span style="color:{th.TEXT_2}">{html.escape(body_text)}</span>')
            self.recent.setText(f"{stamp}  ·  {body_text}")
        else:
            body = f'<span style="color:{th.TEXT_2}">{html.escape(line)}</span>'
            self.recent.setText(line)
        self.log_view.append(body)

    # -- user actions ------------------------------------------------------ #

    def _user_set_mode(self, mode):
        self._pending_mode = mode
        self.segments.set_busy(True)
        self._pending_timer.start()
        self.engine.set_mode(mode)

    def _slider_changed(self, game_cores: int):
        self._use_split(*self.engine.topo.split_by_core_count(game_cores))

    def _use_split(self, game, test):
        """Save a split and move everything over to it, also mid-game."""
        self.cfg["game_cpus"] = eng.format_cpulist(game)
        self.cfg["test_cpus"] = eng.format_cpulist(test)
        self.cfg.save()
        self.game_cpus.setText(self.cfg["game_cpus"])
        self.test_cpus.setText(self.cfg["test_cpus"])
        # Show it right away; the engine's next snapshot confirms it.
        self._show_split(self.cfg["game_cpus"], self.cfg["test_cpus"])
        self.engine.request("apply_config")
        try:
            eng.write_testcpus(self.cfg, self.engine.topo, only_existing=True)
        except OSError:
            pass

    def _dismiss_game(self):
        game = (self._snap or {}).get("game")
        if game:
            self._remember_program("not_games", game["name"], "games")

    def _mark_as_game(self):
        rows = self._selected_rows()
        if not rows:
            self._flash("Select a program first")
            return
        for key in dict.fromkeys(row["key"] for row in rows):
            self._remember_program("games", key, "not_games")
        self._flash("Recognised as a game from now on; Settings can undo this")

    def _remember_program(self, listing, name, opposite):
        self.cfg[listing] = [*(item for item in self.cfg[listing] if item != name), name]
        self.cfg[opposite] = [item for item in self.cfg[opposite] if item != name]
        self.cfg.save()
        self._show_own_lists()
        self.engine.request("apply_config")

    def _forget_button(self):
        button = self.forget_button = variant(QPushButton("Clear"), "ghost")
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(self._forget_programs)
        return button

    def _forget_programs(self):
        self.cfg["games"], self.cfg["not_games"] = [], []
        self.cfg.save()
        self._show_own_lists()
        self.engine.request("apply_config")

    def _show_own_lists(self):
        games = [Path(name).name for name in self.cfg["games"]]
        parts = []
        if games:
            parts.append("Always a game: " + ", ".join(games) + ".")
        if self.cfg["not_games"]:
            parts.append("Never a game: " + ", ".join(self.cfg["not_games"]) + ".")
        self.own_lists.set_description(" ".join(parts) or (
            "Most games are recognised on their own. For one that is not, select it on "
            "the Processes page and choose \u201cThis is a game\u201d."))
        self.forget_button.setVisible(bool(parts))

    def _auto_toggled(self, checked):
        self.cfg["auto_enable"] = bool(checked)
        self.cfg.save()

    def _auto_mode_changed(self):
        self.cfg["auto_mode"] = self.auto_mode.currentData()
        self.cfg.save()

    def _options_changed(self):
        self.cfg["game_priority"] = self.priority_check.isChecked()
        self.cfg["favour_foreground"] = self.favour_check.isChecked()
        self.cfg.save()
        self.engine.request("apply_config")

    def _sync_settings(self):
        """Something else changed a setting: the tray, or the command line."""
        self.guard_check.setChecked(bool(self.cfg["focus_guard"]))
        self._refresh_guard_hint()

    def _refresh_guard_hint(self):
        """Only speaks up when the guard is on but cannot work here."""
        self.guard_hint.setText("The focus guard needs KDE Plasma 6 or Vela, and neither is running here.")
        self.guard_hint.setVisible(bool(self.cfg["focus_guard"]) and not self.app.guard.available())

    def _autostart_toggled(self, checked):
        path = autostart_path()
        try:
            if checked:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(autostart_entry(), encoding="utf-8")
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            self.tools_hint.setText(f"Could not change autostart: {exc}")
            self.autostart_check.setChecked(path.exists())

    def _filter_changed(self, text):
        self.proxy.set_filter(text)
        self.empty_hint.setVisible(self.proxy.rowCount() == 0)

    def _show_all_toggled(self, checked):
        self.proxy.set_show_all(checked)

    def _flash(self, text):
        self.proc_message.setText(text)
        self._proc_message_timer.start(5000)

    def _selected_rows(self) -> list[dict]:
        return [self.model.row(self.proxy.mapToSource(index).row())
                for index in self.table.selectionModel().selectedRows()]

    def _selected_pids(self):
        return [row["pid"] for row in self._selected_rows()]

    def _pin_selected(self, role):
        pids = self._selected_pids()
        if not pids:
            self._flash("Select one or more processes first")
            return
        self.engine.request("manual_pin", pids=pids, role=role)
        side = "game" if role == "game" else "other"
        self._flash(f"Moved {eng.processes(len(pids))} to the {side} side")

    def _release_selected(self):
        pids = self._selected_pids()
        if not pids:
            self._flash("Select one or more processes first")
            return
        self.engine.request("manual_release", pids=pids)
        self._flash(f"Released {eng.processes(len(pids))}; "
                    "CoreSplit leaves them alone now")

    def _presets(self):
        """Balances that make sense on this CPU, named after what they do."""
        topo = self.engine.topo
        total, best = len(topo.physical_cores()), topo.recommended_game_cores()
        step = max(1, round(total / 6))
        presets = [("Recommended", best), ("More for the game", best + step),
                   ("More for the rest", best - step)]
        return [(f"{label} {cores}/{total - cores}", cores)
                for label, cores in presets if 0 < cores < total]

    def _apply_preset(self, game_cores):
        game, test = self.engine.topo.split_by_core_count(game_cores)
        self.game_cpus.setText(eng.format_cpulist(game))
        self.test_cpus.setText(eng.format_cpulist(test))
        self._update_split_hint()

    def _validate_split(self):
        all_cpus = set(self.engine.topo.all_cpus)
        game = eng.parse_cpulist(self.game_cpus.text())
        test = eng.parse_cpulist(self.test_cpus.text())
        if not game or not test:
            return None, "Both sides need at least one CPU."
        if not game <= all_cpus or not test <= all_cpus:
            return None, f"CPU numbers must be within 0-{max(all_cpus)}."
        if game & test:
            return None, f"Both sides claim {eng.format_cpulist(game & test)}."
        return (game, test), ""

    def _update_split_hint(self):
        if not hasattr(self, "split_hint"):
            return
        split, error = self._validate_split()
        if error:
            self.split_hint.setText(error)
            self.split_hint.setStyleSheet(f"color: {th.DANGER}; background: transparent;")
            return
        game, test = split
        notes = [f"{self.engine.topo.core_count(game)} physical cores for the game, "
                 f"{self.engine.topo.core_count(test)} for everything else."]
        if unused := all_cpus_missing(self.engine.topo, game | test):
            notes.append(f"Nothing will run on {unused} while a split is on.")
        span = self.engine.topo.span(game)
        if span > 1 and not self.engine.topo.hybrid:
            notes.append(f"The game's cores span {span} caches, which costs a few percent "
                         "unless it truly needs the extra cores.")
        for label, cpus in (("game", game), ("other", test)):
            split_smt = self.engine.topo.smt_split(cpus)
            if split_smt:
                notes.append(f"The {label} side has only half of some cores "
                             f"({eng.format_cpulist(split_smt)}), so the two sides share them.")
        colour = th.AMBER_TEXT if len(notes) > 1 else th.TEXT_3
        self.split_hint.setText(" ".join(notes))
        self.split_hint.setStyleSheet(f"color: {colour}; background: transparent;")

    def _apply_split(self):
        split, error = self._validate_split()
        if error:
            QMessageBox.warning(self, "Invalid split", error)
            return
        self._use_split(*split)
        self.tools_hint.setText("Split applied.")

    def _copy_steam_option(self):
        self.cfg.ensure_split(self.engine.topo)
        text = eng.steam_launch_option(self.cfg)
        QApplication.clipboard().setText(text)
        self.tools_hint.setText(f"Copied: {text}")

    def _install_wrapper(self):
        try:
            eng.write_testcpus(self.cfg, self.engine.topo)
        except OSError as exc:
            self.tools_hint.setText(f"Could not install testcpus: {exc}")
            return
        self.tools_hint.setText(f"Installed {eng.testcpus_path()}. It follows the split when you change it.")

    def _run_test_load(self):
        self.load_button.setEnabled(False)
        self.tools_hint.setText("Ten seconds of load on the other side…")
        threading.Thread(target=self._test_load, name="coresplit-load", daemon=True).start()

    def _test_load(self):
        self._load_finished.emit(eng.run_test_load(self.cfg, self.engine.topo, 10))

    def _test_load_done(self, count):
        self.load_button.setEnabled(True)
        self.tools_hint.setText(f"Done: {count} cores were fully busy.")

    def _reset_all(self):
        self.engine.request("reset")
        self.tools_hint.setText("Everything is back to normal.")

    def raise_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        event.ignore()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.hide()
        else:
            # Without a tray there would be no way back to a hidden window.
            self.showMinimized()


# --------------------------------------------------------------------------- #
# tray
# --------------------------------------------------------------------------- #

class TrayController(QObject):
    MODES = (("off", "Off"), ("boost", "Boost"), ("smart", "Smart split"), ("hard", "Hard split"))

    def __init__(self, app, window):
        super().__init__()
        self.app = app
        self.window = window
        self._shown = None
        self.tray = QSystemTrayIcon(th.make_icon("off"), self)
        self.tray.setToolTip("CoreSplit")

        menu = self.menu = QMenu()
        self._actions = {}
        group = QActionGroup(menu)
        for mode, label in self.MODES:
            action = QAction(label, menu)
            action.setCheckable(True)
            action.setChecked(mode == "off")
            action.triggered.connect(lambda _=False, m=mode: app.engine.set_mode(m))
            group.addAction(action)
            menu.addAction(action)
            self._actions[mode] = action
        menu.addSeparator()
        self.guard_action = QAction("Focus guard", menu)
        self.guard_action.setCheckable(True)
        self.guard_action.triggered.connect(app.set_focus_guard)
        menu.addAction(self.guard_action)
        menu.addSeparator()
        for label, slot in (("Show window", window.raise_window),
                            ("Release everything", lambda: app.engine.request("reset"))):
            action = QAction(label, menu)
            action.triggered.connect(slot)
            menu.addAction(action)
        menu.addSeparator()
        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(app.quit)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._activated)
        app.settings_changed.connect(self._sync)
        app.snapshot.connect(self._update)
        self._sync()
        self.tray.show()

    def _sync(self):
        self.guard_action.setChecked(bool(self.app.cfg["focus_guard"]))

    def _activated(self, reason):
        if reason != QSystemTrayIcon.Trigger:
            return
        if self.window.isActiveWindow():
            self.window.hide()
        else:
            self.window.raise_window()

    def _update(self, snap):
        mode = snap["mode"]
        game = " + ".join(snap["games"])
        if (mode, game) == self._shown:
            return  # every icon change is a round trip to the desktop shell
        self._shown = (mode, game)
        self._actions[mode].setChecked(True)
        self.tray.setIcon(th.make_icon(mode))
        label = dict(self.MODES)[mode]
        self.tray.setToolTip(f"CoreSplit: {label}" + (f", {game}" if game else ""))


# --------------------------------------------------------------------------- #
# application
# --------------------------------------------------------------------------- #

def create_application(argv) -> QApplication:
    app = QApplication(argv)
    th.apply(app)
    app.setApplicationName("CoreSplit")
    app.setApplicationDisplayName("CoreSplit")
    app.setDesktopFileName("coresplit")
    app.setQuitOnLastWindowClosed(False)
    return app


def all_cpus_missing(topo, used) -> str:
    return eng.format_cpulist(set(topo.all_cpus) - set(used))


def autostart_path() -> Path:
    return eng.CONFIG_DIR.parent / "autostart/coresplit.desktop"


def autostart_entry() -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=CoreSplit\n"
        "Comment=Keep games and background work on separate CPU cores\n"
        f'Exec="{Path.home() / ".local/bin/coresplit"}" --tray\n'
        "Icon=coresplit\n"
        "Terminal=false\n"
    )
