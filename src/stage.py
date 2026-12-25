#!/usr/bin/env python3
"""The centrepiece of the window: every core as a live bar, and a divider
between the game's cores and everyone else's that can be dragged."""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

import engine as eng
import theme as th

SPLIT, SHARED, IDLE = "split", "shared", "idle"


def count(number: int) -> str:
    return f"{number} core" if number == 1 else f"{number} cores"


def span_text(numbers) -> str:
    """[0, 1, 2, 5] -> 0–2, 5"""
    return eng.format_cpulist(numbers).replace("-", "–").replace(",", ", ")


def display_order(topo, game, test, current=()):
    """The cores in the order the bars stand in: the game's first.

    Caches stay together and the usual order wins whenever the game's cores
    already lead it. A hand-typed split can put the game anywhere, and then
    its cache moves to the front so one divider still tells the truth.
    """
    natural = [tuple(core) for core in topo.physical_cores()]
    mine = {core for core in natural if game.intersection(core)}
    for order in (natural, list(current)):
        if len(order) == len(natural) and set(order[:len(mine)]) == mine:
            return order
    groups = [[core for core in natural if core[0] in cache] for cache in map(set, topo.ccds)]
    groups.sort(key=lambda group: -sum(core in mine for core in group) / max(1, len(group)))
    return [core for group in groups for core in
            sorted(group, key=lambda core: (core not in mine, not test.intersection(core)))]


def advice(topo, game, test, running=True):
    """(sentence, is it a warning) about how this split treats the cache."""
    has = "has" if running else "gets"
    span = topo.span(game)
    if topo.hybrid:
        if span > 1 or not game.intersection(topo.ccds[0]):
            return "The game also uses efficiency cores, which are slower", True
        return "The game stays on the performance cores", False
    if len(topo.ccds) < 2:
        return "One shared cache, so any balance works", False
    shared = any(game.intersection(cache) and test.intersection(cache) for cache in topo.ccds)
    if span > 1 and (shared or topo.core_count(game) > topo.recommended_game_cores()):
        reach = "both caches" if len(topo.ccds) == 2 else f"{span} caches"
        return f"The game reaches across {reach}, which is usually slower", True
    if shared:
        return "The game shares its cache with other work", False
    return f"The game {has} {'its cache' if span == 1 else f'{span} caches'} to itself", False


class CoreStage(QWidget):
    """One bar per physical core, as tall as the core is busy.

    `changed` fires when the divider is let go, with the CPUs of each side, so
    a drag does not re-pin the machine once per pixel.
    """

    changed = Signal(object, object)

    FRAME = 33          # ms between frames while something moves
    SAMPLE = 1000       # ms between readings while the window is in use
    SAMPLE_BEHIND = 2500  # and while it sits behind the game
    GRIP = 28.0

    def __init__(self, topo, read_loads):
        super().__init__()
        self.setMinimumHeight(300)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("Cores for the game")
        self._topo = topo
        self._read_loads = read_loads
        natural = sorted(tuple(core) for core in topo.physical_cores())
        self._number = {core: index for index, core in enumerate(natural)}
        self._cache = {core: index for index, cache in enumerate(topo.ccds)
                       for core in natural if core[0] in cache}
        self._order: list[tuple] = [tuple(core) for core in topo.physical_cores()]
        self._game: set[int] = set()
        self._test: set[int] = set()
        self._state = IDLE
        self._target = dict.fromkeys(natural, 0.0)   # percent busy
        self._level = dict.fromkeys(natural, 0.0)    # what is drawn right now
        self._warmth = dict.fromkeys(natural, 0.0)   # 1 = the game's colour, 0 = the rest's
        self._split = 0.0                            # 0 = neutral, 1 = in colour
        self._dragging = False
        self._before_drag: tuple[set, set] | None = None
        self._hover = False
        self._frame_time = 0.0
        self._frames = QTimer(self)
        self._frames.setInterval(self.FRAME)
        self._frames.timeout.connect(self._step)
        self._samples = QTimer(self)
        self._samples.setInterval(self.SAMPLE)
        self._samples.timeout.connect(self.sample)

    # -- data --------------------------------------------------------------- #

    def set_split(self, game: set, test: set, state: str):
        if self._dragging:
            return  # the hand on the divider knows better than the last poll
        if (game, test, state) == (self._game, self._test, self._state):
            return
        self._state = state
        self._place(set(game), set(test))

    def _place(self, game, test):
        self._game, self._test = game, test
        self._order = display_order(self._topo, game, test, self._order)
        self.setAccessibleDescription(
            f"{count(self.game_cores())} for the game, "
            f"{count(len(self._order) - self.game_cores())} for everything else")
        self._animate()

    def game_cores(self) -> int:
        return sum(1 for core in self._order if self._side(core) == "game")

    def is_dragging(self) -> bool:
        return self._dragging

    def _side(self, core) -> str:
        if self._game.intersection(core):
            return "game"
        return "test" if self._test.intersection(core) else "unused"

    def sample(self):
        """Take a reading. Costs one small file, and only while on screen."""
        interval = self.SAMPLE if self._watched() else self.SAMPLE_BEHIND
        if self._samples.interval() != interval:
            self._samples.setInterval(interval)
        if self.window().isMinimized():
            return
        loads = self._read_loads()
        if not loads:
            return
        for core in self._target:
            self._target[core] = sum(loads.get(cpu, 0.0) for cpu in core) / len(core)
        self._animate()

    def _mean(self, side=None) -> str:
        cores = [core for core in self._order if side is None or self._side(core) == side]
        return f"{round(sum(self._target[core] for core in cores) / max(1, len(cores)))}%"

    # -- motion ------------------------------------------------------------- #

    def _watched(self) -> bool:
        return self.isVisible() and self.window().isActiveWindow()

    def _goals(self):
        yield self._level, self._target, 0.28
        yield self._warmth, {core: float(self._side(core) == "game") for core in self._order}, 0.07

    def _animate(self):
        """Ease towards the new values, or jump there when nobody is looking:
        behind a game the window has no business redrawing at full rate."""
        if self._watched():
            if not self._frames.isActive():
                self._frame_time = time.monotonic()
                self._frames.start()
        else:
            self._advance(math.inf)
        self.update()

    def _step(self):
        now = time.monotonic()
        settled = self._advance(now - self._frame_time)
        self._frame_time = now
        if settled or not self._watched():
            self._frames.stop()
            self._advance(math.inf)
        self.update()

    def _advance(self, seconds) -> bool:
        distance = 0.0
        for values, goals, pace in self._goals():
            keep = math.exp(-seconds / pace)
            scale = 100.0 if values is self._level else 1.0
            for core, goal in goals.items():
                values[core] = goal + (values[core] - goal) * keep
                distance = max(distance, abs(values[core] - goal) / scale)
        goal = float(self._state == SPLIT)
        self._split = goal + (self._split - goal) * math.exp(-seconds / 0.14)
        return max(distance, abs(self._split - goal)) < 0.004

    def showEvent(self, event):
        self.sample()
        # The first reading only sets the starting point for the next one.
        QTimer.singleShot(250, self._first_look)
        self._samples.start()
        super().showEvent(event)

    def _first_look(self):
        if self.isVisible():
            self.sample()

    def hideEvent(self, event):
        self._samples.stop()
        self._frames.stop()
        super().hideEvent(event)

    # -- geometry ----------------------------------------------------------- #

    def _fonts(self):
        narrow = self.width() < 700
        return th.display(19 if narrow else 25), th.font(11 if narrow else 12, QFont.DemiBold), th.font(10.5)

    def _bars(self):
        """[(core, rect)] left to right, and the area they stand in."""
        big, _label, small = self._fonts()
        top = QFontMetricsF(big).height() + 14
        line = QFontMetricsF(small).height()
        bottom = self.height() - 16 - (line * 2 + 8 if self._advice_below() else line)
        total = len(self._order)
        breaks = sum(self._cache[a] != self._cache[b]
                     for a, b in zip(self._order, self._order[1:], strict=False))
        width = float(self.width())
        gap = max(1.5, min(8.0, width * 0.14 / total))
        wide = max(gap * 2, min(44.0, width * 0.12 / max(1, breaks)))
        bar = (width - gap * (total - 1 - breaks) - wide * breaks) / total
        rects, x = [], 0.0
        for index, core in enumerate(self._order):
            if index:
                x += wide if self._cache[core] != self._cache[self._order[index - 1]] else gap
            rects.append((core, QRectF(x, top, bar, bottom - top)))
            x += bar
        return rects

    def _edge(self, rects, cores) -> float:
        """Where the divider stands with `cores` bars on its left."""
        return (rects[cores - 1][1].right() + rects[cores][1].left()) / 2

    def _has_divider(self) -> bool:
        return self._state != SHARED and 0 < self.game_cores() < len(self._order)

    def _near_divider(self, position) -> bool:
        if not self._has_divider():
            return False
        rects = self._bars()
        area = rects[0][1]
        return (abs(position.x() - self._edge(rects, self.game_cores())) <= self.GRIP / 2 + 4
                and area.top() - 14 <= position.y() <= area.bottom() + 14)

    # -- moving the divider --------------------------------------------------- #

    def _move_to(self, cores: int):
        cores = max(1, min(len(self._order) - 1, cores))
        game = {cpu for core in self._order[:cores] for cpu in core}
        if game != self._game:
            self._place(game, set(self._topo.all_cpus) - game)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._near_divider(event.position()):
            self._dragging = True
            self._before_drag = self._game, self._test
            QToolTip.hideText()
            self.update()

    def mouseMoveEvent(self, event):
        if self._dragging:
            rects, x = self._bars(), event.position().x()
            self._move_to(min(range(1, len(rects)), key=lambda n: abs(self._edge(rects, n) - x)))
            return
        self._set_hover(self._near_divider(event.position()))

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._dragging:
            self._dragging = False
            if self._game != self._before_drag[0]:
                self.changed.emit(self._game, self._test)
            self._set_hover(self._near_divider(event.position()))
            self.update()

    def leaveEvent(self, event):
        self._set_hover(False)
        super().leaveEvent(event)

    def _set_hover(self, hover):
        if hover != self._hover:
            self._hover = hover
            self.setCursor(Qt.SplitHCursor if hover else Qt.ArrowCursor)
            self.update()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape and self._dragging:
            self._dragging = False
            self._place(*self._before_drag)
            return
        step = {Qt.Key_Left: -1, Qt.Key_Right: 1}.get(event.key())
        if step is None or self._dragging or not self._has_divider():
            super().keyPressEvent(event)
            return
        before = self._game
        self._move_to(self.game_cores() + step)
        if self._game != before:
            self.changed.emit(self._game, self._test)

    def event(self, event):
        if event.type() == event.Type.ToolTip and not self._dragging:
            position = QPointF(event.pos())
            for core, rect in self._bars():
                if rect.contains(position) and not self._near_divider(position):
                    side = {"game": "the game's side", "test": "everything else",
                            "unused": "not used by this split"}[self._side(core)]
                    cpus = "CPU " if len(core) == 1 else "CPUs "
                    text = f"Core {self._number[core]}, {round(self._target[core])}% busy\n{cpus}{span_text(core)}"
                    QToolTip.showText(event.globalPos(), text + (f"\n{side}" if self._state == SPLIT else ""), self)
                    return True
            QToolTip.hideText()
            return True
        return super().event(event)

    # -- painting ------------------------------------------------------------- #

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rects = self._bars()
        self._paint_header(painter, rects[0][1].top())
        painter.setPen(Qt.NoPen)
        for core, rect in rects:
            self._paint_bar(painter, core, rect)
        self._paint_captions(painter, rects)
        if self._has_divider():
            self._paint_divider(painter, rects)
        painter.end()

    def _paint_bar(self, painter, core, rect):
        warmth, unused = self._warmth[core], self._side(core) == "unused"
        fill, well = th.q(th.GRAY), th.SURFACE_2_C
        if not unused:
            fill = th.mix(fill, th.mix(th.BLUE_C, th.AMBER_C, warmth), self._split)
            well = th.mix(well, th.mix(th.q(th.BLUE_WELL), th.q(th.AMBER_WELL), warmth), self._split)
        radius = min(6.0, rect.width() / 3)
        painter.setBrush(well)
        painter.drawRoundedRect(rect, radius, radius)
        height = max(4.0, rect.height() * self._level[core] / 100.0)
        painter.setBrush(fill)
        level = min(radius, height / 2)
        painter.drawRoundedRect(QRectF(rect.left(), rect.bottom() - height, rect.width(), height), level, level)

    def _paint_header(self, painter, bars_top):
        big, label, _small = self._fonts()
        cores, game = len(self._order), self.game_cores()
        rest = sum(1 for core in self._order if self._side(core) == "test")
        gray = th.TEXT_2_C
        if self._state == SHARED:
            left, right = (self._mean(), [f"All {count(cores)}, shared"], gray), None
        elif self._state == IDLE:
            left = "", [f"{count(game)} for the game"], gray
            right = "", [f"{count(rest)} for everything else", f"{count(rest)} for the rest"], gray
        else:
            left = self._mean("game"), [f"Game, {count(game)}"], th.q(th.AMBER_TEXT)
            right = (self._mean("test"), [f"{count(rest)}, everything else", f"{count(rest)}, the rest"],
                     th.q(th.BLUE_TEXT))

        baseline = bars_top - 14 - QFontMetricsF(big).descent()
        big_metrics, label_metrics = QFontMetricsF(big), QFontMetricsF(label)

        def width(side, text):
            return label_metrics.horizontalAdvance(text) + (
                big_metrics.horizontalAdvance(side[0]) + 12 if side[0] else 0)

        def draw(side, text, x):
            number, _texts, color = side
            painter.setPen(QPen(color))
            parts = [(big, number), (label, text)] if side is left else [(label, text), (big, number)]
            for face, part in parts:
                if part:
                    painter.setFont(face)
                    painter.drawText(QPointF(x, baseline), part)
                    x += QFontMetricsF(face).horizontalAdvance(part) + 12

        left_width = width(left, left[1][0])
        draw(left, left[1][0], 0.0)
        if right:
            text = next((text for text in right[1] if left_width + width(right, text) + 24 <= self.width()),
                        right[1][-1])
            draw(right, text, self.width() - width(right, text))

    def _captions(self):
        """[(first bar, last bar, wordings from long to short)] for each cache."""
        names = {}
        by_position = sorted(range(len(self._topo.ccds)), key=lambda index: self._topo.ccds[index][0])
        for place, index in enumerate(by_position):
            names[index] = f"Cache {place + 1}"
        groups = []
        for index, core in enumerate(self._order):
            if index and self._cache[core] == self._cache[self._order[index - 1]]:
                groups[-1][1] = index
            else:
                groups.append([index, index])
        out = []
        for first, last in groups:
            cache = self._cache[self._order[first]]
            numbers = span_text(self._number[core] for core in self._order[first:last + 1])
            word = "core" if first == last else "cores"
            if self._topo.hybrid:
                kind = "Efficiency" if cache else "Performance"
                texts = [f"{kind} {word} {numbers}", f"{kind} {word}", f"{kind[0]}-{word}"]
            elif len(self._topo.ccds) == 1:
                texts = [f"Cores {numbers}"]
            else:
                texts = [f"{names[cache]}, {word} {numbers}", names[cache], names[cache].split()[-1]]
            out.append((first, last, texts))
        return out

    def _advice(self):
        if self._state == SHARED or not self._game:
            return "", False
        return advice(self._topo, self._game, self._test, self._state == SPLIT)

    def _advice_below(self) -> bool:
        """The sentence sits between two captions, or under more than two."""
        metrics = QFontMetricsF(self._fonts()[2])
        captions = self._captions()
        # Reserve the line by the longest sentence, so dragging never reflows.
        longest = metrics.horizontalAdvance("The game reaches across both caches, which is usually slower") * 1.06
        side = max(metrics.horizontalAdvance(texts[0]) for _first, _last, texts in captions)
        return len(captions) > 2 or longest + 2 * side + 40 > self.width()

    def _paint_captions(self, painter, rects):
        small = self._fonts()[2]
        metrics = QFontMetricsF(small)
        captions = self._captions()
        top = rects[0][1].bottom() + 14
        painter.setFont(small)
        painter.setPen(QPen(th.TEXT_3_C))
        for index, (first, last, texts) in enumerate(captions):
            left, right = rects[first][1].left(), rects[last][1].right()
            text = next((text for text in texts if metrics.horizontalAdvance(text) <= right - left), "")
            side = Qt.AlignRight if index == len(captions) - 1 and index else Qt.AlignLeft
            painter.drawText(QRectF(left, top, right - left, metrics.height()), int(side | Qt.AlignVCenter), text)
        sentence, warning = self._advice()
        if sentence:
            strong = th.font(10.5, QFont.DemiBold)
            painter.setFont(strong)
            painter.setPen(QPen(th.q(th.AMBER_TEXT) if warning else th.TEXT_C))
            if self._advice_below():
                top += metrics.height() + 8
            sentence = QFontMetricsF(strong).elidedText(sentence, Qt.ElideRight, self.width())
            painter.drawText(QRectF(0, top, self.width(), metrics.height()), int(Qt.AlignCenter), sentence)

    def _paint_divider(self, painter, rects):
        x, bar = self._edge(rects, self.game_cores()), rects[0][1]
        held = self._dragging or self._hover
        line = QRectF(x - 2, bar.top() - 12, 4, bar.height() + 24)
        width, height = (self.GRIP + 4, 46.0) if held else (self.GRIP, 40.0)
        grip = QRectF(x - width / 2, bar.center().y() - height / 2, width, height)
        painter.setPen(Qt.NoPen)
        for color, rim in ((th.INK_C, 3), (th.TEXT_C, 0)):  # a dark rim sets it off from the bars
            painter.setBrush(color)
            painter.drawRoundedRect(line.adjusted(-rim, -rim, rim, rim), 2 + rim, 2 + rim)
            painter.drawRoundedRect(grip.adjusted(-rim, -rim, rim, rim), 8 + rim, 8 + rim)
        if self.hasFocus() and self.window().isActiveWindow():
            painter.setPen(QPen(th.AMBER_C, 2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(grip.adjusted(-4, -4, 4, 4), 12, 12)
        painter.setPen(QPen(th.INK_C, 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        for way in (-1, 1):
            tip = QPointF(x + way * 7, grip.center().y())
            painter.drawPolyline([tip + QPointF(-way * 3.5, -4), tip, tip + QPointF(-way * 3.5, 4)])
