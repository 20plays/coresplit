#!/usr/bin/env python3
"""CoreSplit GUI: the CPU itself, live, with everything else around it.

The Status page shows what is being protected, how busy every core is and
which side it belongs to (see stage.py), and the mode. Processes and settings
are one click away.
"""

from __future__ import annotations

import html
import os
import re
import threading
from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QEasingCurve,
    QModelIndex,
    QObject,
    QPointF,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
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
import stage
import theme as th

# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def section(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("Section")
    return label


def page_title(text: str) -> QLabel:
    label = QLabel(text)
    label.setFont(th.display(25))
    return label


def divider() -> QFrame:
    line = QFrame()
    line.setObjectName("Divider")
    line.setFrameShape(QFrame.NoFrame)
    return line


def variant(button: QPushButton, name: str) -> QPushButton:
    button.setProperty("variant", name)
    return button


def scrolling(page: QWidget) -> QScrollArea:
    """Pages scroll instead of clipping, so quarter-tiling stays usable."""
    page.setObjectName("ScrollContent")
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setFocusPolicy(Qt.NoFocus)
    area.viewport().setObjectName("ScrollViewport")
    area.setWidget(page)
    return area


def fmt_range(spec: str) -> str:
    """0-5,12-17 -> 0–5 · 12–17, for display only."""
    return " · ".join(part.strip().replace("-", "–") for part in spec.split(",") if part.strip())


# --------------------------------------------------------------------------- #
# text that fits
# --------------------------------------------------------------------------- #

class FitLabel(QWidget):
    """One line of text that shrinks to fit, then ends in an ellipsis."""

    def __init__(self, face: QFont, smallest: float | None = None, color: str = th.TEXT):
        super().__init__()
        self._face, self._smallest = face, smallest or face.pointSizeF()
        self._color = QColor(color)
        self._text = ""
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)

    def text(self) -> str:
        return self._text

    def setText(self, text: str):
        if text != self._text:
            self._text = text
            self.setAccessibleName(text)
            self.updateGeometry()
            self.update()

    def setFace(self, face: QFont):
        self._face = face
        self._smallest = min(self._smallest, face.pointSizeF())
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        metrics = QFontMetrics(self._face)
        return QSize(metrics.horizontalAdvance(self._text) + 2, metrics.height())

    def minimumSizeHint(self) -> QSize:
        return QSize(40, self.sizeHint().height())

    def paintEvent(self, _event):
        face = QFont(self._face)
        wanted = QFontMetrics(face).horizontalAdvance(self._text)
        if wanted > self.width():
            face.setPointSizeF(max(self._smallest, face.pointSizeF() * self.width() / wanted * 0.99))
        text = QFontMetrics(face).elidedText(self._text, Qt.ElideRight, self.width())
        self.setToolTip(self._text if text != self._text else "")
        painter = QPainter(self)
        painter.setFont(face)
        painter.setPen(QPen(self._color))
        painter.drawText(self.rect(), int(Qt.AlignLeft | Qt.AlignVCenter), text)
        painter.end()


# --------------------------------------------------------------------------- #
# switch: an animated pill toggle
# --------------------------------------------------------------------------- #

class Switch(QWidget):
    """A small pill switch with QCheckBox's essential API surface."""

    toggled = Signal(bool)

    def __init__(self):
        super().__init__()
        self.setFixedSize(44, 26)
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
        track = QRectF(0, 0, 44, 26)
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
        painter.drawRoundedRect(track.adjusted(0.5, 0.5, -0.5, -0.5), 13, 13)
        painter.setPen(Qt.NoPen)
        painter.setBrush(th.mix(th.TEXT_2_C, th.INK_C, self._pos))
        painter.drawEllipse(QPointF(13 + self._pos * 18, 13), 9.0, 9.0)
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
        self.setFixedSize(312, 52)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setAccessibleName("Mode")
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
        painter.setPen(QPen(th.TEXT_3_C if self.hasFocus() else th.SURFACE_2_C, 1))
        painter.setBrush(th.SURFACE_2_C)
        painter.drawRoundedRect(track, 12, 12)

        dimmed = 0.45 if self._busy else 0.0
        painter.setPen(Qt.NoPen)
        painter.setBrush(th.mix(th.TEXT_C, th.INK_C, dimmed))
        painter.drawRoundedRect(self._segment_rect(self._pos), 9, 9)

        painter.setFont(th.font(11.2, QFont.DemiBold))
        for index, (_key, label) in enumerate(self.OPTIONS):
            if index == self._index:
                color = th.INK_C
            else:
                color = th.TEXT_C if index == self._hover and not self._busy else th.TEXT_2_C
                color = th.mix(color, th.INK_C, dimmed)
            painter.setPen(QPen(color))
            painter.drawText(self._segment_rect(index), int(Qt.AlignCenter), label)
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
# what is running where
# --------------------------------------------------------------------------- #

class BusyList(QWidget):
    """The busiest programs, by name, in two columns under the bars."""

    ROWS = 3
    GAP = 44

    def __init__(self):
        super().__init__()
        self._face = th.font(11.2)
        self._line = QFontMetrics(self._face).height() + 7
        self.setFixedHeight(self._line * self.ROWS)
        self._columns: list[list[tuple[str, float]]] = [[], []]

    @staticmethod
    def busiest(rows, limit) -> list[tuple[str, float]]:
        """Programs using at least half a percent, same names added up."""
        total = defaultdict(float)
        for row in rows:
            total[row["name"]] += row["cpu"]
        busy = sorted(((name, cpu) for name, cpu in total.items() if cpu >= 0.5),
                      key=lambda item: (-item[1], item[0]))
        return busy[:limit]

    def set_columns(self, left, right):
        if [left, right] != self._columns:
            self._columns = [left, right]
            self.setAccessibleName("Busiest: " + ", ".join(name for name, _cpu in left + right))
            self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setFont(self._face)
        metrics = QFontMetrics(self._face)
        width = (self.width() - self.GAP) / 2
        for column, rows in enumerate(self._columns):
            for index, (name, cpu) in enumerate(rows):
                rect = QRectF(column * (width + self.GAP), index * self._line, width, self._line)
                painter.setPen(QPen(th.TEXT_2_C))
                painter.drawText(rect, int(Qt.AlignRight | Qt.AlignVCenter), f"{cpu:.0f}%")
                painter.setPen(QPen(th.TEXT_C))
                painter.drawText(rect, int(Qt.AlignLeft | Qt.AlignVCenter),
                                 metrics.elidedText(name, Qt.ElideRight, int(width) - 70))
        painter.end()


# --------------------------------------------------------------------------- #

class ProcessModel(QAbstractTableModel):
    """Every process, updated in place so selection and scrolling survive."""

    HEADERS = ["Program", "CPU %", "Threads", "Side", "Cores"]
    WIDTHS = [0, 96, 104, 150, 170]  # the name takes what is left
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
            return self.HEADERS[section]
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


class ProcessTable(QTableView):
    """A table that lights up whole rows under the pointer, not single cells."""

    def __init__(self):
        super().__init__()
        self.hovered = -1
        self.setMouseTracking(True)

    def _hover(self, row):
        if row != self.hovered:
            self.hovered = row
            self.viewport().update()

    def mouseMoveEvent(self, event):
        self._hover(self.indexAt(event.position().toPoint()).row())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover(-1)
        super().leaveEvent(event)


class ProcDelegate(QStyledItemDelegate):
    """Quiet rows: the name carries a pid sub-line, sides are a dot and a word."""

    PAD = 14

    def __init__(self):
        super().__init__()
        self.name = th.font(11)
        self.sub = th.font(9.2)
        self.side = th.font(10.5, QFont.DemiBold)

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(option.rect)
        table = option.widget
        selected = bool(option.state & QStyle.State_Selected)
        if selected or index.row() == table.hovered:
            # Each cell paints its own slice of one bar that spans the row.
            painter.setClipRect(option.rect)
            painter.setPen(Qt.NoPen)
            painter.setBrush(th.q(th.SURFACE_3) if selected else th.SURFACE_2_C)
            start = table.columnViewportPosition(0)
            end = start + table.horizontalHeader().length()
            painter.drawRoundedRect(QRectF(start, rect.top() + 1, end - start, rect.height() - 2), 8, 8)

        column = index.column()
        inner = rect.adjusted(self.PAD, 0, -self.PAD, 0)
        text = index.data(Qt.DisplayRole) or ""
        if column == 0:
            half = rect.height() / 2
            self._text(painter, inner.adjusted(0, 6, 0, -half + 3), text, self.name, th.TEXT_C)
            self._text(painter, inner.adjusted(0, half + 1, 0, -6), index.data(ProcessModel.SubLine) or "",
                       self.sub, th.TEXT_3_C)
        elif column == 3:
            role = index.data(ProcessModel.RoleKind)
            painter.setPen(Qt.NoPen)
            painter.setBrush(th.ROLE_ACCENT.get(role, th.GRAY_C))
            painter.drawEllipse(QPointF(inner.left() + 4, rect.center().y()), 4, 4)
            self._text(painter, inner.adjusted(16, 0, 0, 0), text, self.side,
                       QColor(th.ROLE_TEXT.get(role, th.TEXT_3)))
        else:
            align = Qt.AlignRight if column in ProcessModel.NUMERIC else Qt.AlignLeft
            self._text(painter, inner, text, self.name, th.TEXT_2_C if column == 4 else th.TEXT_C, align)
        painter.restore()

    @staticmethod
    def _text(painter, rect, text, face, color, align=Qt.AlignLeft):
        painter.setFont(face)
        painter.setPen(QPen(color))
        text = QFontMetrics(face).elidedText(text, Qt.ElideRight, int(rect.width()))
        painter.drawText(rect, int(align | Qt.AlignVCenter), text)


# --------------------------------------------------------------------------- #
# settings row
# --------------------------------------------------------------------------- #

class SettingRow(QWidget):
    """Title and description on the left, control on the right."""

    def __init__(self, title: str, description: str, *controls: QWidget):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 9, 0, 9)
        layout.setSpacing(28)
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
        for control in controls:
            control.setAccessibleName(title)
            layout.addWidget(control, 0, Qt.AlignVCenter)

    def set_description(self, text: str):
        self._description.setText(text)


# --------------------------------------------------------------------------- #
# main window
# --------------------------------------------------------------------------- #

MODE_DESCRIPTIONS = {
    "off": "Everything shares every core.",
    "boost": "Nothing moves. Everything else yields to the game.",
    "smart": "Only tests, builds and agents move away.",
    "hard": "Everything except the game moves away.",
}

FOUND = {
    "Steam": "Found through Steam.",
    "your games list": "On your list of games.",
    "GameMode": "Found through GameMode.",
    "install path": "Found by where it is installed.",
    "emulator": "Recognised as an emulator.",
    "Minecraft": "Recognised as Minecraft.",
    "launcher": "Found through its launcher.",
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
        self.resize(1120, 800)
        self.setMinimumSize(620, 440)
        self._pending_mode: str | None = None
        self._mode = "off"
        self._snap: dict | None = None
        self._narrow: bool | None = None
        self._pending_timer = QTimer(self)
        self._pending_timer.setSingleShot(True)
        self._pending_timer.setInterval(3000)
        self._pending_timer.timeout.connect(self._pending_expired)

        self._build()
        self._arrange()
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
        for page in (scrolling(self._status_page()), self._processes_page(), scrolling(self._settings_page())):
            self.stack.addWidget(page)
        outer.addWidget(self.stack, 1)
        root.setFocus()  # not the first button, which would look pressed

    NARROW = 900

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self):
        """Quarter-tiled, the headline shrinks, the footer takes two rows and the
        process table drops the columns it can spare."""
        narrow = self.width() < self.NARROW
        if narrow == self._narrow:
            return
        self._narrow = narrow
        self.title.setFace(th.display(33 if narrow else 51))
        for column in (2, 4):  # threads, and the cores its side already implies
            self.table.setColumnHidden(column, narrow)
        self.footer.addWidget(self.mode_desc, 1 if narrow else 0, 0 if narrow else 1, 1, 3 if narrow else 1)

    def _header(self):
        row = QHBoxLayout()
        row.setContentsMargins(40, 22, 26, 0)
        row.setSpacing(4)

        wordmark = QLabel("CoreSplit")
        wordmark.setFont(th.display(12))
        row.addWidget(wordmark)
        row.addStretch(1)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        for index, name in enumerate(("Status", "Processes", "Settings")):
            button = variant(QPushButton(name), "nav")
            button.setCheckable(True)
            button.setFocusPolicy(Qt.TabFocus)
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
        column = QVBoxLayout(page)
        column.setContentsMargins(40, 18, 40, 28)
        column.setSpacing(0)

        self.title = FitLabel(th.display(51), 20)
        self.title.setText("CoreSplit")
        column.addWidget(self.title)

        about = QHBoxLayout()
        about.setSpacing(10)
        self.subtitle = FitLabel(th.font(12), color=th.TEXT_2)
        self.subtitle.setText("Starting…")
        about.addWidget(self.subtitle)
        self.not_game = variant(QPushButton("Not a game?"), "link")
        self.not_game.setCursor(Qt.PointingHandCursor)
        self.not_game.setToolTip("Stop treating this program as a game, now and in the future")
        self.not_game.clicked.connect(self._dismiss_game)
        policy = self.not_game.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.not_game.setSizePolicy(policy)
        self.not_game.setVisible(False)
        about.addWidget(self.not_game)
        about.addStretch(1)
        column.addLayout(about)
        column.addSpacing(14)

        self.stage = stage.CoreStage(self.engine.topo, eng.CoreLoads().sample)
        self.stage.changed.connect(self._use_split)
        column.addWidget(self.stage, 1)
        column.addSpacing(10)

        self.busy = BusyList()
        column.addWidget(self.busy)
        column.addSpacing(26)

        footer = self.footer = QGridLayout()
        footer.setHorizontalSpacing(18)
        footer.setVerticalSpacing(10)
        footer.setColumnStretch(1, 1)
        self.segments = ModeSelector()
        self.segments.changed.connect(self._user_set_mode)
        footer.addWidget(self.segments, 0, 0)
        self.mode_desc = QLabel(MODE_DESCRIPTIONS["off"])
        self.mode_desc.setFont(th.font(11.2))
        self.mode_desc.setStyleSheet(f"color: {th.TEXT_2};")
        self.mode_desc.setWordWrap(True)

        guard = QHBoxLayout()
        guard.setSpacing(12)
        guard_label = QLabel("Focus guard")
        guard_label.setFont(th.font(11.2, QFont.DemiBold))
        self.guard_check = Switch()
        self.guard_check.setChecked(bool(self.cfg["focus_guard"]))
        self.guard_check.toggled.connect(self.app.set_focus_guard)
        for widget in (guard_label, self.guard_check):
            widget.setToolTip("Agent windows can't take your mouse and keyboard while you play")
            guard.addWidget(widget)
        self.guard_check.setAccessibleName("Focus guard")
        footer.addLayout(guard, 0, 2)
        column.addLayout(footer)

        self.guard_hint = QLabel("")
        self.guard_hint.setFont(th.font(10.5))
        self.guard_hint.setStyleSheet(f"color: {th.AMBER_TEXT};")
        self.guard_hint.setAlignment(Qt.AlignRight)
        self.guard_hint.setWordWrap(True)
        self.guard_hint.setContentsMargins(0, 8, 0, 0)
        self.guard_hint.setVisible(False)
        column.addWidget(self.guard_hint)
        return page

    # -- page 2: processes ------------------------------------------------- #

    def _processes_page(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(40, 20, 40, 28)
        layout.setSpacing(14)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(16)
        toolbar.addWidget(page_title("Processes"))
        toolbar.addStretch(1)
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Search processes")
        self.filter.setClearButtonEnabled(True)
        self.filter.setMinimumWidth(150)
        self.filter.setMaximumWidth(250)
        self.filter.textChanged.connect(self._filter_changed)

        self.show_all = QCheckBox("All users")
        self.show_all.toggled.connect(self._show_all_toggled)
        toolbar.addWidget(self.show_all)
        toolbar.addWidget(self.filter, 1)
        actions = QHBoxLayout()
        actions.setSpacing(8)

        self.proc_message = QLabel("")
        self.proc_message.setFont(th.font(10.5))
        self.proc_message.setWordWrap(True)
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
        self.table = ProcessTable()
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
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(50)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setHighlightSections(False)
        header.setFixedHeight(38)
        for index, width in enumerate(ProcessModel.WIDTHS):
            self.table.setColumnWidth(index, width)
        header.setSectionResizeMode(0, QHeaderView.Stretch)

        # A soft empty state instead of a silent void.
        table_holder = QWidget()
        stack = QStackedLayout(table_holder)
        stack.setStackingMode(QStackedLayout.StackAll)
        stack.addWidget(self.table)
        self.empty_hint = QLabel("No processes match")
        self.empty_hint.setFont(th.font(11.2))
        self.empty_hint.setStyleSheet(f"color: {th.TEXT_3}; background: transparent;")
        self.empty_hint.setAlignment(Qt.AlignCenter)
        self.empty_hint.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.empty_hint.setVisible(False)
        stack.addWidget(self.empty_hint)
        stack.setCurrentWidget(self.table)
        layout.addWidget(table_holder, 1)
        actions.addWidget(self.proc_message, 1)
        layout.addLayout(actions)
        return page

    # -- page 3: settings -------------------------------------------------- #

    READING_WIDTH = 880  # wider than this, a switch drifts away from its label

    def _settings_page(self):
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(40, 20, 40, 28)
        layout.setSpacing(6)
        content.setMaximumWidth(self.READING_WIDTH)
        layout.addWidget(page_title("Settings"))
        layout.addSpacing(14)

        # -- the split ------------------------------------------------------ #
        layout.addWidget(section("The split"))
        layout.addSpacing(4)

        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(6)
        for column, text in enumerate(("The game's CPUs", "Everything else's CPUs")):
            label = QLabel(text)
            label.setObjectName("Field")
            grid.addWidget(label, 0, column)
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
        layout.addSpacing(4)
        layout.addLayout(presets_row)

        apply_row = QHBoxLayout()
        apply_row.setSpacing(18)
        self.split_hint = QLabel("")
        self.split_hint.setObjectName("Hint")
        self.split_hint.setWordWrap(True)
        apply_row.addWidget(self.split_hint, 1)
        apply_button = variant(QPushButton("Apply split"), "primary")
        apply_button.setCursor(Qt.PointingHandCursor)
        apply_button.clicked.connect(self._apply_split)
        apply_row.addWidget(apply_button)
        layout.addSpacing(4)
        layout.addLayout(apply_row)

        layout.addSpacing(18)
        layout.addWidget(divider())
        layout.addSpacing(14)

        # -- behaviour ------------------------------------------------------ #
        layout.addWidget(section("Behaviour"))
        layout.addSpacing(4)

        self.auto_mode = QComboBox()
        for label, mode in (("Hard split", "hard"), ("Smart split", "smart"), ("Boost", "boost")):
            self.auto_mode.addItem(label, mode)
        self.auto_mode.setCurrentIndex(max(0, self.auto_mode.findData(self.cfg["auto_mode"])))
        self.auto_mode.setCursor(Qt.PointingHandCursor)
        self.auto_mode.currentIndexChanged.connect(self._auto_mode_changed)
        self.auto_check = Switch()
        self.auto_check.setChecked(bool(self.cfg["auto_enable"]))
        self.auto_check.toggled.connect(self._auto_toggled)
        layout.addWidget(SettingRow(
            "Engage when a game starts",
            "Switches to this mode by itself, and off again when the game closes.",
            self.auto_mode, self.auto_check))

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
        layout.addWidget(section("Tools"))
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
        layout.addWidget(section("Activity"))
        layout.addSpacing(8)
        log_panel = QFrame()
        log_panel.setStyleSheet(
            f"background: {th.SURFACE}; border: 1px solid {th.LINE_SOFT}; border-radius: 14px;")
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(14, 10, 14, 10)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setAcceptRichText(True)
        self.log_view.setFont(th.font(10))
        self.log_view.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.log_view.setFixedHeight(170)
        self.log_view.document().setMaximumBlockCount(400)
        log_layout.addWidget(self.log_view)
        layout.addWidget(log_panel)

        layout.addStretch(1)

        self._show_own_lists()
        return content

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
        running = bool(self._snap and self._snap.get("game"))
        if self._mode in ("smart", "hard"):
            state = stage.SPLIT
        elif self._mode == "off" and not running:
            state = stage.IDLE
        else:
            state = stage.SHARED
        self.stage.set_split(eng.parse_cpulist(game_cpus), eng.parse_cpulist(test_cpus), state)

    def showEvent(self, event):
        super().showEvent(event)
        self._render()

    def _pending_expired(self):
        # The engine never echoed the new mode (e.g. it is not running):
        # release the lock so the selector isn't stuck dimmed.
        self._pending_mode = None
        self.segments.set_busy(False)

    def _update_status_text(self, snap):
        mode, game, counts = snap["mode"], snap.get("game"), snap["counts"]
        moved = eng.processes(counts["test"])
        if game:
            title = game["name"]
            text = FOUND.get(game["reason"], "") + " " + {
                "off": "Pick a mode below to protect it.",
                "boost": f"{eng.processes(counts['yield'])} made way for it.",
            }.get(mode, f"{moved} moved out of its way.")
            if others := " and ".join(snap["games"][1:]):
                text += f" {others} is running too." if len(snap["games"]) == 2 else f" {others} are running too."
        else:
            title = "No game running"
            if mode == "boost":
                text = "Nothing changes until a game starts."
            elif mode != "off":
                text = f"The game's side is free. {moved} moved over already."
            elif self.cfg["auto_enable"]:
                text = "Start one and CoreSplit makes room for it."
            else:
                text = "Pick a mode below when you play, or let Settings do it for you."
        self.title.setText(title)
        self.subtitle.setText(text.strip())
        self.mode_desc.setText(MODE_DESCRIPTIONS[mode])
        self.not_game.setVisible(game is not None)

        # On a split each side lists its own; otherwise it is one list in two columns.
        rows, limit = snap["procs"], BusyList.ROWS
        if mode in ("smart", "hard"):
            self.busy.set_columns(
                BusyList.busiest((row for row in rows if row["role"] == "game"), limit),
                BusyList.busiest((row for row in rows if row["role"] != "game"), limit))
        else:
            busiest = BusyList.busiest(rows, limit * 2)
            self.busy.set_columns(busiest[:limit], busiest[limit:])

    def _append_log(self, line):
        match = re.match(r"^\[(\d\d:\d\d:\d\d)\]\s*(.*)$", line)
        if match:
            stamp, body_text = match.group(1), match.group(2)
            body = (f'<span style="color:{th.TEXT_3}">{stamp}</span>'
                    f'&nbsp;&nbsp;<span style="color:{th.TEXT_2}">{html.escape(body_text)}</span>')
        else:
            body = f'<span style="color:{th.TEXT_2}">{html.escape(line)}</span>'
        self.log_view.append(body)

    # -- user actions ------------------------------------------------------ #

    def _user_set_mode(self, mode):
        self._pending_mode = mode
        self.segments.set_busy(True)
        self._pending_timer.start()
        self.engine.set_mode(mode)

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
        colour = th.AMBER_TEXT if len(notes) > 1 else th.TEXT_2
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
