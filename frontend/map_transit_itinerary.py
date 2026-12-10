"""Scrollable public transport itinerary in the planning dock."""
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QListView, QListWidgetItem, QStyleOptionViewItem
from qfluentwidgets import ListItemDelegate, ListWidget

from display_rules import format_number, format_trip_duration
from map_planning_badges import ENDPOINT_COLORS, paint_planning_badge, paint_planning_role, planning_badge_width
from map_planning_labels import JourneyStop
from stats_typography import ui_font
import stats_tokens as tokens


_ROW = Qt.ItemDataRole.UserRole


@dataclass(frozen=True)
class ItineraryStep:
    step: object
    departure: str
    arrival: str
    line: str = ''
    direction: str = ''
    transfer: bool = False
    color: str = tokens.TEXT_SECONDARY
    stops: tuple[JourneyStop, ...] = ()


@dataclass(frozen=True)
class _Row:
    kind: str
    text: str = ''
    entry: ItineraryStep | None = None
    lines: tuple[tuple[str, str] | None, ...] = ()
    timing: str = ''


def _label(painter, rect, text, size, color, weight=400, align=Qt.AlignmentFlag.AlignLeft):
    painter.setFont(ui_font(size, weight))
    painter.setPen(QColor(color))
    text = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(0, int(rect.width())))
    painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | align, text)


def _walking_icon(painter, rect):
    x, y = rect.center().x(), rect.center().y()
    accent = QColor(tokens.TEXT_SECONDARY)
    painter.setBrush(accent)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(QPointF(x + 1.5, y - 5.1), 1.5, 1.5)
    painter.setPen(QPen(accent, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    for dx, dy, end_x, end_y in ((1, -2, 0, 2), (0, 2, -3, 6), (0, 2, 3, 5),
                                 (1, -2, -3, 0), (1, -2, 4, 1)):
        painter.drawLine(QPointF(x + dx, y + dy), QPointF(x + end_x, y + end_y))


def planning_chain_layout(lines, width):
    """Use the same measured badge chain in summaries and detailed steps."""
    x, y = 0, 0
    for line in lines:
        size = 16 if line is None else min(width, planning_badge_width(line[0]))
        if x and x + size > width:
            x, y = 0, y + 28
        yield QRectF(x, y, size, 23), line
        x += size + 6


def paint_planning_chain(painter, lines, rect):
    for badge, line in planning_chain_layout(lines, rect.width()):
        position = badge.translated(rect.topLeft())
        if line is None:
            _walking_icon(painter, position)
        else:
            paint_planning_badge(painter, position, *line, line=True)


def _rail(painter, x, first, last, color, dashed=False):
    painter.setPen(QPen(QColor(color), 2, Qt.PenStyle.DotLine if dashed else Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap))
    painter.drawLine(QPointF(x, first), QPointF(x, last))
    if not dashed:
        painter.setBrush(QColor(tokens.CARD_BG))
        for y in (first, last):
            painter.drawEllipse(QPointF(x, y), 3.2, 3.2)


def _distance(value):
    if value is None:
        return '—'
    return f'{format_number(value * 1000, places=0)} 米' if value < 1 else f'{format_number(value)} km'


def _station_count(step):
    count = getattr(step, 'station_count', None)
    return '— 站' if count is None else f'{format_number(count, places=0)} 站'


def _ride_timing(step):
    travel = format_trip_duration(getattr(step, 'travel_time_ticks', None))
    waiting = format_trip_duration(getattr(step, 'waiting_time_ticks', None))
    return '，'.join(f'{label} {duration}' for label, duration in (('等车', waiting), ('乘车', travel))
                      if duration != '—')


class _ItineraryDelegate(ListItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.text = ''

    def _drawIndicator(self, painter, option, index):
        entry = index.data(_ROW).entry
        if entry is not None:
            y, height = option.rect.y(), option.rect.height()
            pad = round(height * .257)
            painter.setBrush(QColor(entry.color))
            painter.drawRoundedRect(0, y + pad, 3, height - 2 * pad, 1.5, 1.5)

    def _badges(self, lines, width):
        yield from planning_chain_layout(lines, width)

    def sizeHint(self, option, index):
        row = index.data(_ROW)
        if row.kind == 'chain':
            width = max(40, self.parent().viewport().width() - 28)
            last = max((rect.bottom() for rect, _ in self._badges(row.lines, width)), default=0)
            return QSize(0, int(last) + 16)
        if row.kind == 'ride' and row.timing:
            return QSize(0, 117)
        return QSize(0, {'ride': 97, 'walk': 53, 'connection': 35, 'endpoint': 36,
                         'terminal_completion': 35}[row.kind])

    def paint(self, painter, option, index):
        row = index.data(_ROW)
        if row.entry is not None:
            super().paint(painter, QStyleOptionViewItem(option), index)
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(option.rect).adjusted(14, 0, -14, 0)
        if row.kind == 'chain':
            paint_planning_chain(painter, row.lines, rect.translated(0, 6))
        elif row.kind == 'endpoint':
            role, _, name = row.text.partition('  ')
            badge = QRectF(rect.x(), rect.center().y() - 12, 44, 24)
            paint_planning_badge(painter, badge, role, ENDPOINT_COLORS[role], line=True, endpoint=True)
            _label(painter, rect.adjusted(52, 0, 0, 0), name, tokens.FONT_SIZE_BODY, tokens.TEXT_PRIMARY, 600)
        elif row.kind == 'connection':
            paint_planning_role(painter, QRectF(rect.x() + 17, rect.center().y() - 7, 14, 14),
                                '换乘', tokens.TEXT_SECONDARY)
        elif row.kind == 'walk':
            self._paint_walk(painter, rect, row)
        elif row.kind == 'terminal_completion':
            _label(painter, rect.adjusted(17, 0, 0, 0), row.text,
                   tokens.FONT_SIZE_CAPTION, tokens.TEXT_SECONDARY)
        else:
            self._paint_ride(painter, rect, row)
        painter.restore()

    def _paint_walk(self, painter, rect, row):
        entry = row.entry
        if entry.step.paths:
            _rail(painter, rect.x() + 3, rect.y() + 5, rect.bottom() - 5, tokens.TEXT_SECONDARY, True)
        text = rect.adjusted(17, 0, 0, 0)
        title = QRectF(text.x(), text.y() + 4, text.width(), 23)
        if entry.transfer:
            paint_planning_role(painter, QRectF(title.x(), title.center().y() - 7, 14, 14),
                                '换乘', tokens.TEXT_SECONDARY)
            title.adjust(19, 0, 0, 0)
        _label(painter, title, row.text, tokens.FONT_SIZE_BODY, tokens.TEXT_PRIMARY)
        names = entry.departure if _same_stop(entry) else f'{entry.departure} → {entry.arrival}'
        _label(painter, QRectF(text.x(), text.y() + 26, text.width(), 20), names,
               tokens.FONT_SIZE_CAPTION, tokens.TEXT_SECONDARY)

    def _paint_ride(self, painter, rect, row):
        entry = row.entry
        x, y = rect.x() + 17, rect.y()
        width = rect.right() - x
        _rail(painter, rect.x() + 3, y + 17, y + 79, entry.color)
        for station, role, top in ((entry.departure, '上车', y + 6), (entry.arrival, '下车', y + 68)):
            paint_planning_role(painter, QRectF(x + 6, top + 5, 12, 12), role, entry.color)
            _label(painter, QRectF(x + 22, top, width - 28, 22), station,
                   tokens.FONT_SIZE_CAPTION, tokens.TEXT_PRIMARY, 600)
        metrics = QFontMetrics(ui_font(tokens.FONT_SIZE_CAPTION, 600))
        count = _station_count(entry.step)
        count_width = metrics.horizontalAdvance(count) + 10
        available = width - count_width
        badge_width = min(available * .55 if entry.direction else available, planning_badge_width(entry.line))
        paint_planning_badge(painter, QRectF(x, y + 34, badge_width, 23), entry.line, entry.color, line=True)
        if entry.direction:
            direction_x = x + badge_width + 8
            _label(painter, QRectF(direction_x, y + 34, max(0, rect.right() - count_width - direction_x), 23),
                   f'{entry.direction}方向', tokens.FONT_SIZE_CAPTION, tokens.TEXT_SECONDARY)
        _label(painter, QRectF(rect.right() - count_width, y + 34, count_width, 23), count,
               tokens.FONT_SIZE_CAPTION, tokens.TEXT_PRIMARY, 600, Qt.AlignmentFlag.AlignRight)
        if row.timing:
            _label(painter, QRectF(x, y + 92, width, 20), row.timing,
                   tokens.FONT_SIZE_CAPTION, tokens.TEXT_SECONDARY)


def _same_stop(entry):
    step = entry.step
    return (entry.transfer and step.from_id == step.to_id and step.from_id is not None
            and step.distance_km == 0)


def _walk_title(entry):
    if _same_stop(entry):
        return '同站'
    if entry.step.distance_km is None and getattr(entry.step, 'travel_time_ticks', None) is None:
        return '步行'
    distance = _distance(entry.step.distance_km)
    duration = format_trip_duration(getattr(entry.step, 'travel_time_ticks', None))
    return f'步行 {distance}，{duration}' if duration != '—' else f'步行 {distance}'


class TransitItinerary(ListWidget):
    stepSelected = Signal(object)

    def __init__(self):
        super().__init__()
        self.setAccessibleName('公交')
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setItemDelegate(_ItineraryDelegate(self))
        self.itemClicked.connect(self._activate_step)
        self.itemActivated.connect(self._activate_step)

    def _activate_step(self, item):
        entry = item.data(_ROW).entry
        if entry is not None and item.flags() & Qt.ItemFlag.ItemIsEnabled:
            self.stepSelected.emit(entry.step)

    def _add(self, row, title):
        item = QListWidgetItem(title)
        item.setData(_ROW, row)
        if row.entry is None or not row.entry.step.paths and not _same_stop(row.entry):
            item.setFlags(item.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled))
        self.addItem(item)

    def set_itinerary(self, origin, destination, entries, *, show_chain=True):
        self.clear()
        lines = tuple((entry.line, entry.color) if entry.step.kind == 'ride' else None
                      for entry in entries if entry.step.kind == 'ride' or entry.step.paths)
        if lines and show_chain:
            self._add(_Row('chain', lines=lines), ' → '.join(line[0] if line is not None else '步行' for line in lines))
        self._add(_Row('endpoint', f'起点  {origin}'), f'起点  {origin}')
        previous = None
        for entry in entries:
            if entry.step.kind == 'ride':
                if previous is not None and previous.step.kind == 'ride':
                    self._add(_Row('connection', '换乘'), '换乘')
                direction = f' {entry.direction}方向' if entry.direction else ''
                count = _station_count(entry.step)
                title = f'上车 {entry.departure}，{entry.line}{direction} {count}，下车 {entry.arrival}'
                timing = _ride_timing(entry.step)
                self._add(_Row('ride', entry=entry, timing=timing), f'{title}，{timing}' if timing else title)
            elif entry.step.kind == 'terminal_completion':
                label = '下车后由游戏判定到达'
                self._add(_Row('terminal_completion', label), label)
            else:
                walk = _walk_title(entry)
                title = '同站换乘' if _same_stop(entry) else f'{"换乘 " if entry.transfer else ""}{walk}'
                self._add(_Row('walk', walk, entry), f'{title}，{entry.departure} → {entry.arrival}')
            previous = entry
        self._add(_Row('endpoint', f'终点  {destination}'), f'终点  {destination}')
        self.scrollToTop()
