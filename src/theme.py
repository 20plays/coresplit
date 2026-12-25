#!/usr/bin/env python3
"""CoreSplit visual system: palette, typography, stylesheet and icon painting.

Near-black, with one warm accent for the game and one cool accent for
everything else. Colour appears only where it carries meaning; everything
else is typography and space.
"""

from __future__ import annotations

from pathlib import Path
from string import Template

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPainterPath, QPen, QPixmap

ASSET_DIR = Path(__file__).resolve().parent / "assets"
CHECK_SVG = ASSET_DIR / "check.svg"
DOT_SVG = ASSET_DIR / "dot.svg"
CHEVRON_SVG = ASSET_DIR / "chevron.svg"

# -- palette ---------------------------------------------------------------- #

INK = "#0e0f12"
SURFACE = "#15171c"
SURFACE_2 = "#1b1d23"
SURFACE_3 = "#262930"
LINE = "#30343d"
LINE_SOFT = "#212429"

# Every text colour stays readable on INK and SURFACE_2 (4.5:1 or better).
TEXT = "#f1f2f4"
TEXT_2 = "#b4bac5"
TEXT_3 = "#a2a9b5"

AMBER = "#e3a557"
AMBER_DIM = "#8f6e41"
AMBER_TEXT = "#f0be7d"
AMBER_WELL = "#2b2218"

BLUE = "#7b9bd2"
BLUE_TEXT = "#a9c0ea"
BLUE_WELL = "#1a2233"

GRAY = "#8b92a0"

DANGER = "#e08c8c"

# Archivo, cut down to the three styles used here, with digits that all have
# the same width so live numbers hold still. See assets/fonts/OFL.txt.
SANS = "CoreSplit Sans"
DISPLAY = "CoreSplit Display"
FALLBACKS = ["Inter", "Adwaita Sans", "Noto Sans", "DejaVu Sans"]

# -- QColor helpers --------------------------------------------------------- #

def q(value: str, alpha: int | None = None) -> QColor:
    color = QColor(value)
    if alpha is not None:
        color.setAlpha(alpha)
    return color


AMBER_C = q(AMBER)
BLUE_C = q(BLUE)
GRAY_C = q(GRAY)
TEXT_C = q(TEXT)
TEXT_2_C = q(TEXT_2)
TEXT_3_C = q(TEXT_3)
INK_C = q(INK)
SURFACE_2_C = q(SURFACE_2)
LINE_C = q(LINE)


def tint(color: QColor, alpha: int) -> QColor:
    out = QColor(color)
    out.setAlpha(alpha)
    return out


def mix(a: QColor, b: QColor, t: float) -> QColor:
    """Linear blend between two colours; t=0 gives a, t=1 gives b."""
    t = max(0.0, min(1.0, t))
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
        round(a.alpha() + (b.alpha() - a.alpha()) * t),
    )


ROLE_ACCENT = {"game": AMBER_C, "test": BLUE_C, "yield": BLUE_C, "other": GRAY_C}
ROLE_TEXT = {"game": AMBER_TEXT, "test": BLUE_TEXT, "yield": BLUE_TEXT, "other": TEXT_3}
ROLE_LABEL = {"game": "Game side", "test": "Other side", "yield": "Yielding", "other": "Untouched"}


# -- typography ------------------------------------------------------------- #

def font(size: float, weight=QFont.Normal) -> QFont:
    return _face(SANS, size, weight)


def display(size: float) -> QFont:
    """The wide, heavy cut for headlines and the two big numbers."""
    return _face(DISPLAY, size, QFont.Bold)


def _face(family, size, weight) -> QFont:
    face = QFont()
    face.setFamilies([family, *FALLBACKS])
    face.setPointSizeF(size)
    face.setWeight(weight)
    return face


# -- stylesheet ------------------------------------------------------------- #

_QSS = Template("""
/* No font here: a rule on QWidget would override every setFont() in the app. */
QWidget { color: $TEXT; }
QMainWindow, QWidget#Root { background: $INK; }
QWidget#ScrollContent, QWidget#ScrollViewport { background: transparent; }
/* a QStackedWidget inside a scroll area otherwise fills with the palette */
QStackedWidget { background: transparent; }
QScrollArea { background: transparent; border: none; }

QLabel { background: transparent; }
QLabel#Hint { color: $TEXT_3; font-size: 10pt; }
QLabel#Section { font-size: 13pt; font-weight: 600; }
QLabel#Field { color: $TEXT_2; font-size: 10pt; }
QLabel#SettingTitle { font-size: 11pt; font-weight: 600; }
QLabel#SettingDesc { color: $TEXT_3; font-size: 10pt; }

QFrame#Divider { background: $LINE_SOFT; border: none; min-height: 1px; max-height: 1px; }

QPushButton { background: $SURFACE_2; color: $TEXT; border: 1px solid $LINE; border-radius: 10px; padding: 8px 16px; font-size: 10.5pt; font-weight: 600; }
QPushButton:hover { background: $SURFACE_3; border-color: #3d424d; }
QPushButton:pressed { background: $SURFACE; }
QPushButton:disabled { color: $TEXT_3; }
QPushButton[variant="primary"] { background: $TEXT; color: $INK; border: 1px solid $TEXT; }
QPushButton[variant="primary"]:hover { background: #ffffff; }
QPushButton[variant="ghost"] { background: transparent; color: $TEXT_2; border: 1px solid $LINE; }
QPushButton[variant="ghost"]:hover { background: $SURFACE_2; color: $TEXT; }
QPushButton[variant="danger"] { background: transparent; border: 1px solid #3d2b2d; color: $DANGER; }
QPushButton[variant="danger"]:hover { background: #241a1c; }
QPushButton[variant="link"] { background: transparent; border: none; color: $TEXT_2; padding: 8px 4px; font-size: 12pt; font-weight: 400; text-decoration: underline; }
QPushButton[variant="link"]:hover { color: $TEXT; }
QPushButton:focus { border: 1px solid $TEXT_3; }
QPushButton[variant="nav"] { background: transparent; border: none; border-radius: 9px; color: $TEXT_3; padding: 10px 14px; font-size: 11pt; font-weight: 600; }
QPushButton[variant="nav"]:hover { color: $TEXT; }
QPushButton[variant="nav"]:checked { color: $TEXT; }
QPushButton[variant="nav"]:focus { background: $SURFACE_2; }

QLineEdit { background: $SURFACE_2; border: 1px solid $LINE; border-radius: 10px; padding: 9px 12px; font-size: 10.5pt; selection-background-color: $AMBER; selection-color: #1a1206; }
QLineEdit:focus { border-color: $TEXT_3; }
QLineEdit::placeholder { color: $TEXT_3; }

QComboBox { background: $SURFACE_2; border: 1px solid $LINE; border-radius: 10px; padding: 7px 12px; color: $TEXT; font-size: 10.5pt; font-weight: 600; }
QComboBox:hover { background: $SURFACE_3; border-color: #3d424d; }
QComboBox:focus { border-color: $TEXT_3; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: url($CHEVRON); width: 12px; height: 12px; }
QComboBox QAbstractItemView { background: $SURFACE_2; border: 1px solid $LINE; border-radius: 10px; padding: 4px; outline: none; selection-background-color: $SURFACE_3; selection-color: $TEXT; }

QCheckBox { color: $TEXT_2; font-size: 10.5pt; spacing: 9px; background: transparent; }
QCheckBox::indicator { width: 17px; height: 17px; border-radius: 5px; border: 1px solid $LINE; background: $SURFACE_2; }
QCheckBox::indicator:hover { border-color: $AMBER_DIM; }
QCheckBox::indicator:checked { background: $AMBER; border-color: $AMBER; image: url($CHECK); }

QTableView { background: transparent; border: none; gridline-color: transparent; selection-background-color: transparent; alternate-background-color: transparent; outline: none; }
QHeaderView { background: transparent; }
QHeaderView::section { background: transparent; color: $TEXT_3; border: none; border-bottom: 1px solid $LINE_SOFT; padding: 8px 14px; font-size: 10pt; font-weight: 600; }
QHeaderView::up-arrow, QHeaderView::down-arrow { subcontrol-position: top center; width: 8px; height: 8px; }
QTableCornerButton::section { background: transparent; border: none; }

QTextEdit, QPlainTextEdit { background: transparent; border: none; color: $TEXT_2; selection-background-color: rgba(224,163,94,0.22); }

QScrollBar:vertical { background: transparent; width: 9px; margin: 2px 0; }
QScrollBar::handle:vertical { background: #3a3f4a; border-radius: 4px; min-height: 32px; }
QScrollBar::handle:vertical:hover { background: #4d535f; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; border: none; background: none; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
QScrollBar:horizontal { background: transparent; height: 9px; margin: 0 2px; }
QScrollBar::handle:horizontal { background: #3a3f4a; border-radius: 4px; min-width: 32px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; border: none; background: none; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: none; }

QMenu { background: $SURFACE_2; border: 1px solid $LINE; border-radius: 12px; padding: 6px; }
QMenu::item { padding: 8px 30px 8px 12px; border-radius: 8px; color: $TEXT; font-size: 10.5pt; }
QMenu::item:selected { background: $SURFACE_3; }
QMenu::separator { height: 1px; background: $LINE; margin: 6px 8px; }
QMenu::indicator { width: 15px; height: 15px; }
QMenu::indicator:checked { image: url($DOT); }

QToolTip { background: $SURFACE_3; color: $TEXT; border: 1px solid $LINE; border-radius: 8px; padding: 6px 9px; }
""")


def stylesheet() -> str:
    return _QSS.substitute(
        INK=INK, SURFACE=SURFACE, SURFACE_2=SURFACE_2, SURFACE_3=SURFACE_3,
        LINE=LINE, LINE_SOFT=LINE_SOFT, TEXT=TEXT, TEXT_2=TEXT_2, TEXT_3=TEXT_3,
        AMBER=AMBER, AMBER_DIM=AMBER_DIM, DANGER=DANGER,
        CHECK=str(CHECK_SVG), DOT=str(DOT_SVG), CHEVRON=str(CHEVRON_SVG),
    )


def apply(app):
    """Give the app a predictable base style, then layer our sheet on top."""
    for path in sorted((ASSET_DIR / "fonts").glob("*.ttf")):
        QFontDatabase.addApplicationFont(str(path))
    app.setStyle("Fusion")
    app.setFont(font(11))
    app.setStyleSheet(stylesheet())


# -- icon ------------------------------------------------------------------- #

def _icon_pixmap(mode: str, size: int) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)

    pad = size * 0.10
    rect = QRectF(pad, pad, size - 2 * pad, size - 2 * pad)
    radius = size * 0.28
    gap = max(1.0, size * 0.045)

    left = AMBER_C if mode != "off" else q("#5b6474")
    right = BLUE_C if mode != "off" else q("#4a5261")
    if mode == "boost":
        # No split in boost mode: one solid, warm tile.
        left = right = AMBER_C

    clip = QPainterPath()
    clip.addRoundedRect(rect, radius, radius)
    painter.setClipPath(clip)
    painter.setPen(Qt.NoPen)
    painter.setBrush(left)
    painter.drawRect(QRectF(rect.left(), rect.top(), rect.width() / 2 - gap / 2, rect.height()))
    painter.setBrush(right)
    painter.drawRect(QRectF(rect.center().x() + gap / 2, rect.top(),
                            rect.width() / 2 - gap / 2, rect.height()))
    painter.setClipping(False)

    if mode == "hard":
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 170), max(1.0, size * 0.028)))
        painter.drawRoundedRect(rect.adjusted(0.6, 0.6, -0.6, -0.6), radius, radius)

    painter.end()
    return pixmap


def make_icon(mode: str = "off") -> QIcon:
    icon = QIcon()
    for size in (16, 22, 24, 32, 48, 64, 128, 256):
        icon.addPixmap(_icon_pixmap(mode, size))
    return icon
