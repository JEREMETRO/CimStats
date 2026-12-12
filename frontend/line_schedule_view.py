"""Compact, read-only timetable. All dimensions use Qt logical pixels.

Integrate ``SchedulePanel.set_line(line)`` and ``clear()``. The selected
``current_group``, prepared ``summary`` and painted ``matrix.entries`` are
available for consumers. Calculation and operating-day ordering belong to
``line_schedule.prepare_schedule``; this module only presents its result.
The panel reflows columns and scrolls its matrix when the available space
cannot fit all rows, rather than dropping or shrinking times.
"""
from __future__ import annotations

from collections.abc import Mapping
from math import ceil
from pathlib import Path

from PySide6.QtCore import QSignalBlocker
from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, Signal, Slot, QTimer
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QPainter
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel,
                              QScrollArea, QSizePolicy, QToolTip,
                              QVBoxLayout, QWidget)
from qfluentwidgets import (ComboBox, FluentIcon, IconWidget, TogglePushButton,
                            TransparentToolButton, ToolTip)

from line_schedule import (PERIOD_LABELS, SCHEDULE_GROUP_DAYS, period_layout, period_rules_for_group, precise_departure_clock,
                           prepare_schedule, rounded_schedule_presentation, timetable_entry_inactive)
import stats_tokens as tokens
from stats_typography import ui_font
from stats_icons import colored_icon
from stats_typography import emphasis_css, apply_emphasis_font
from stats_controls import FluentSegmentedControl, StatisticsScrollArea
from stats_elevation import attach_card_elevation


VEHICLE_COLORS = {
    '任意': '#242B32', '小型': '#206343', '中型': '#876519',
    '大型': '#A33C38',
}
PERIOD_COLORS = {
    'morning_peak': '#FFF3DF', 'evening_peak': '#E7F0FC',
    'night': '#F0F2F5', 'next_day': '#E4E7EB',
}
_VEHICLE_ALIASES = {
    '任': '任意', '小': '小型', '中': '中型', '大': '大型',
    0: '任意', 1: '小型', 2: '中型', 3: '大型',
    '0': '任意', '1': '小型', '2': '中型', '3': '大型',
}
_NUMBER_FONT_ID = None


def _vehicle_type(entry):
    for key in ('vehicle_type', 'preferred_vehicle', 'vehicle_code', '首选车型'):
        value = entry.get(key)
        if value is not None and value != '':
            return value if value in VEHICLE_COLORS else _VEHICLE_ALIASES.get(value, '—')
    return '—'


class ScheduleMatrix(QWidget):
    """One paint surface, with no per-departure widgets or click action.

    ``row_height`` is the actual cell stride; ``minimum_row_height`` keeps
    glyphs readable when the matrix needs to scroll inside its viewport.
    ``row_offset`` remains zero, keeping the first row next to the summary.
    """

    geometryChanged = Signal()
    ROW_HEIGHT = 20
    BASE_HEIGHT = 280
    MAX_COLUMNS = 10
    MAX_ROW_HEIGHT = 30

    def __init__(self, parent=None):
        super().__init__(parent)
        global _NUMBER_FONT_ID
        if _NUMBER_FONT_ID is None:
            path = Path('C:/Windows/Fonts/msyh.ttc')
            _NUMBER_FONT_ID = QFontDatabase.addApplicationFont(str(path)) if path.is_file() else -1
        self.entries = []
        self._expanded = False
        self.minimum_row_height = 20
        self.row_height = 20
        self.row_offset = 0
        self.base_height = 280
        self._hover = None
        self._tooltip = None
        self.columns = 10
        self._scroll = None
        self.setObjectName('scheduleMatrix')
        font = ui_font(tokens.FONT_SIZE_BODY)
        font.setFeature(QFont.Tag('tnum'), 1)
        font.setWeight(QFont.Weight.Normal)
        self.setFont(font)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding)
        self.setMinimumHeight(0)
        self.setAccessibleDescription('只读时刻表')

    @property
    def total_count(self):
        return len(self.entries)

    @property
    def display_count(self):
        return len(self.visible_indices())

    def set_entries(self, entries):
        self.entries = list(entries)
        self._hover = None
        self._hide_tooltip()
        self.setAccessibleName('发班时刻表；' + '；'.join(
            self.tooltip_for(index).replace('\n', '，') for index in range(len(self.entries))))
        self._update_geometry()
        self.update()

    def set_expanded(self, expanded):
        self._expanded = bool(expanded)
        self.base_height = 480 if expanded else 280
        self._update_geometry()
        self.update()

    @staticmethod
    def vehicle_color(entry):
        return QColor(VEHICLE_COLORS.get(_vehicle_type(entry), tokens.TEXT_PRIMARY))

    @staticmethod
    def background_color(entry):
        if entry.get('next_day'):
            key='next_day'
        elif entry.get('period') in ('morning_peak', 'peak') or entry.get('morning_peak'):
            key='morning_peak'
        elif entry.get('period') == 'evening_peak' or entry.get('evening_peak'):
            key='evening_peak'
        elif entry.get('period') == 'night':
            key='night'
        else:
            return QColor(tokens.CARD_BG)
        return QColor(PERIOD_COLORS[key])

    def _update_geometry(self):
        # Full HH:mm stays readable when a narrow parent requires fewer columns.
        cell_width = self.fontMetrics().horizontalAdvance('23:59') + 24
        # A hidden QScrollArea does not yet resize its viewport/content, although
        # its own layout geometry is already correct. Avoid using that 100px stub.
        viewport = self._scroll.viewport() if self._scroll is not None else None
        width = (viewport.width() if viewport is not None else self.width())
        if self._scroll is not None and not self.isVisible():
            width = self._scroll.width() - 2 * self._scroll.frameWidth()
        self.columns = min(self.MAX_COLUMNS, max(1, width // cell_width))
        self.minimum_row_height = max(24 if self._expanded else self.ROW_HEIGHT,
                                      self.fontMetrics().height() + 4)
        rows = ceil(len(self.entries) / self.columns)
        # Only the scroll area's child grows with the data. Its parent has a
        # bounded minimum independent of count, so real overflow stays local.
        self.setMinimumHeight(rows * self.minimum_row_height)
        available = viewport.height() if viewport is not None else self.height()
        self.row_height = min(self.MAX_ROW_HEIGHT,
                              max(self.minimum_row_height, available // max(1, rows)))
        self.row_offset = 0
        self.geometryChanged.emit()
        self.update()

    def resizeEvent(self, event):
        self._hide_tooltip()
        super().resizeEvent(event)
        self._update_geometry()

    def cell_rect(self, index):
        if not 0 <= index < len(self.entries):
            return QRect()
        row, column = divmod(index, self.columns)
        left = column * self.width() // self.columns
        right = (column + 1) * self.width() // self.columns
        return QRect(left, self.row_offset + row * self.row_height, right - left, self.row_height)

    def entry_at(self, position):
        if not self.rect().contains(position) or self.width() <= 0:
            return None
        y = position.y() - self.row_offset
        if y < 0:
            return None
        column = min(self.columns - 1, position.x() * self.columns // self.width())
        index = y // self.row_height * self.columns + column
        if 0 <= index < len(self.entries) and self._visible_rect().contains(self.cell_rect(index)):
            return index
        return None

    def period_runs(self):
        """Merge adjacent period colors within each row into one paint band."""
        ordinary = QColor(tokens.CARD_BG)
        for row_start in range(0, len(self.entries), self.columns):
            row_end = min(row_start + self.columns, len(self.entries))
            start = row_start
            color = self.background_color(self.entries[start])
            for index in range(row_start + 1, row_end + 1):
                following = self.background_color(self.entries[index]) if index < row_end else None
                if following != color:
                    if color != ordinary:
                        rect = self.cell_rect(start).united(self.cell_rect(index - 1))
                        yield rect.adjusted(0, 2, 0, -2), color
                    start, color = index, following

    def _visible_rect(self):
        if self._scroll is None:
            return self.rect()
        viewport = self._scroll.viewport()
        return QRect(self.mapFrom(viewport, QPoint(0, 0)), viewport.size())

    def visible_indices(self):
        visible = self._visible_rect()
        return [index for index in range(len(self.entries))
                if visible.contains(self.cell_rect(index))]

    def tooltip_for(self, index):
        if not 0 <= index < len(self.entries):
            return ''
        entry = self.entries[index]
        clock = precise_departure_clock(entry)
        return f'发班序号：第{index + 1}班\n完整时刻：{clock}\n车型：{_vehicle_type(entry)}'

    def _hide_tooltip(self):
        from shiboken6 import isValid
        if self._tooltip is not None and isValid(self._tooltip):
            self._tooltip.opacityAni.stop()
            self._tooltip.hide()
        QToolTip.hideText()

    def _show_tooltip(self, index, global_position):
        if self._tooltip is None:
            self._tooltip = ToolTip(parent=self.window())
            self._tooltip.label.setTextFormat(Qt.TextFormat.PlainText)
            self._tooltip.setDuration(7000)
            self.destroyed.connect(self._tooltip.deleteLater)
        from stats_motion import animations_enabled
        self._tooltip.opacityAni.setDuration(150 if animations_enabled() else 0)
        self._tooltip.setText(self.tooltip_for(index))
        screen = QGuiApplication.screenAt(global_position) or self.screen()
        available = screen.availableGeometry()
        x = min(max(available.left(), global_position.x() + 8),
                available.right() - self._tooltip.width() + 1)
        y = global_position.y() + 16
        if y + self._tooltip.height() > available.bottom() + 1:
            y = global_position.y() - self._tooltip.height() - 8
        y = max(available.top(), y)
        self._tooltip.move(x, y)
        self._hover = index
        self._tooltip.show()
        self.update()

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            index = self.entry_at(event.pos())
            if index is not None:
                self._show_tooltip(index, event.globalPos())
            else:
                self._hide_tooltip()
            return True
        return super().event(event)

    def hideEvent(self, event):
        self._hide_tooltip()
        super().hideEvent(event)

    def mouseMoveEvent(self, event):
        index = self.entry_at(event.position().toPoint())
        if index != self._hover:
            self._hide_tooltip()
            self._hover = index
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hide_tooltip()
        self._hover = None
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(tokens.CARD_BG))
        painter.setFont(self.font())
        if not self.entries:
            painter.setPen(QColor(tokens.TEXT_SECONDARY))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '当前日组暂无班次')
            return
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        indices = self.visible_indices()
        if not indices:
            painter.end()
            return
        # Match the footer count and hit area by leaving partial rows blank.
        top = self.cell_rect(indices[0]).top()
        bottom = self.cell_rect(indices[-1]).bottom()
        painter.setClipRect(QRect(0, top, self.width(), bottom - top + 1))
        painter.setPen(Qt.PenStyle.NoPen)
        for rect, color in self.period_runs():
            if event.rect().intersects(rect):
                painter.setBrush(color)
                painter.drawRoundedRect(rect, tokens.RADIUS_CONTROL, tokens.RADIUS_CONTROL)
        for index in indices:
            entry = self.entries[index]
            rect = self.cell_rect(index)
            if not event.rect().intersects(rect):
                continue
            if index == self._hover:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(tokens.SEGMENT_QUIET_HOVER))
                painter.drawRoundedRect(rect.adjusted(0, 2, 0, -2),
                                        tokens.RADIUS_CONTROL, tokens.RADIUS_CONTROL)
            painter.setFont(self.font())
            painter.setPen(self.vehicle_color(entry))
            painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, entry['time'])
        painter.end()


class SchedulePanel(QFrame):
    """Timetable card; ``set_line`` accepts the normalized line dictionary.

    ``period_rules`` is optional and is forwarded only to the pure model.
    Actual viewport dimensions determine the readable row stride and overflow.
    The parent owns hiding and restoring detail cards in response to
    ``expansionRequested(bool)``.
    """

    currentGroupChanged = Signal(str)
    expansionRequested = Signal(bool)
    SUMMARY_TRACKS = {
        'service': (0, 2), 'count': (2, 1),
        'morning_peak': (3, 2), 'evening_peak': (5, 2),
        'offpeak': (7, 2), 'night': (9, 1),
    }

    def __init__(self, parent=None, period_rules=None):
        super().__init__(parent)
        self.period_rules = period_rules
        self.expanded = False
        self.day_groups = ()
        self.current_group = None
        self._direction_day = None
        self.summary = {}
        self._line = {}
        self._schedules = {}
        self.group_buttons = {}
        self.group_control = None
        self.setObjectName('schedulePanel')
        self.setStyleSheet(
            f'QFrame#schedulePanel {{background: {tokens.CARD_BG}; '
            f'border: 1px solid {tokens.BORDER}; border-radius: {tokens.RADIUS_CARD}px;}}')
        attach_card_elevation(self, radius=tokens.RADIUS_CARD)
        self.setMinimumHeight(426)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(tokens.CARD_PADDING, tokens.SPACE_SM,
                                       tokens.CARD_PADDING, tokens.SPACE_SM)
        self._layout.setSpacing(tokens.CONTROL_GAP)
        heading = QHBoxLayout()
        self._heading_layout = heading
        heading.setSpacing(8)
        self.title_icon = IconWidget(self)
        self.title_icon.setIcon(colored_icon(FluentIcon.CALENDAR, tokens.ACCENT))
        self.title_icon.setFixedSize(18, 18)
        heading.addWidget(self.title_icon, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title_label = QLabel('发班时刻表', self)
        self.title_label.setObjectName('panelTitle')
        self.title_label.setStyleSheet(
            f'{emphasis_css(tokens.FONT_SIZE_CHART_TITLE)}color: {tokens.TEXT_PRIMARY};')
        apply_emphasis_font(self.title_label, tokens.FONT_SIZE_CHART_TITLE)
        self.title_label.setFixedHeight(24)
        heading.addWidget(self.title_label)
        from line_cimod_view import DirectionSelection, DirectionSelector
        self.direction_selection = DirectionSelection(self)
        self._cimod_direction = DirectionSelector(self.direction_selection, self, '发班时刻表方向')
        self._cimod_direction.hide()
        self.direction_selection.changed.connect(self._change_cimod_direction)
        heading.addWidget(self._cimod_direction)
        self.overflow_label = QLabel('滚动查看全部班次', self)
        self.overflow_label.setObjectName('hint')
        self.overflow_label.setStyleSheet(
            f'font-family: "{tokens.FONT_FAMILY}"; color: {tokens.TEXT_SECONDARY}; '
            f'font-size: {tokens.FONT_SIZE_CAPTION}px;')
        heading.addWidget(self.overflow_label)
        self.expansion_button = TransparentToolButton(self)
        self.expansion_button.setFixedSize(24, 24)
        self.expansion_button.clicked.connect(self._request_expansion)
        self._update_expansion_button()
        heading.addWidget(self.expansion_button)
        self._layout.addLayout(heading)

        self.group_host = QWidget(self)
        self.group_host.setFixedHeight(28)
        self._group_layout = QHBoxLayout(self.group_host)
        self._group_layout.setContentsMargins(0, 0, 0, 0)
        self._group_layout.setSpacing(2)
        self.group_combo = ComboBox(self.group_host)
        self.group_combo.setAccessibleName('时刻表星期选择')
        self.group_combo.setFixedHeight(28)
        self.group_combo.setStyleSheet(
            f'ComboBox {{font-family: "{tokens.FONT_FAMILY}"; color: {tokens.TEXT_SECONDARY}; '
            f'font-size: {tokens.FONT_SIZE_CAPTION}px;}}')
        self.group_combo.currentIndexChanged.connect(self._combo_changed)
        self._group_layout.addWidget(self.group_combo)
        self._group_layout.addStretch()
        self.group_host.setMinimumWidth(0)
        self.group_host.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        heading.insertWidget(2,self.group_host,1)

        summary_host = QWidget(self)
        self.summary_host = summary_host
        summary_host.setFixedHeight(40)
        summary_layout = QGridLayout(summary_host)
        self._summary_layout = summary_layout
        summary_layout.setContentsMargins(0, 0, 0, 0)
        summary_layout.setHorizontalSpacing(0)
        summary_layout.setVerticalSpacing(tokens.CONTROL_GAP)
        self.summary_values = {}
        self.summary_labels = {}
        self._summary_tiles = {}
        for index, (key, title) in enumerate([
                ('service', '运营时间'), ('count', '日发班'),
                ('morning_peak', '早高峰平均间隔'), ('evening_peak', '晚高峰平均间隔'),
                ('offpeak', '平峰平均间隔'), ('night', '夜间平均间隔')]):
            host = QWidget(summary_host)
            host.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            box = QVBoxLayout(host)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(tokens.SPACE_XS)
            box.setAlignment(Qt.AlignmentFlag.AlignTop)
            label = QLabel(title, host)
            label.setObjectName('cardLabel')
            label.setStyleSheet(
                f'font-family: "{tokens.FONT_FAMILY}"; color: {tokens.TEXT_SECONDARY}; '
                f'font-size: {tokens.FONT_SIZE_CAPTION}px;')
            label.setFixedHeight(16)
            value = QLabel('—', host)
            if key == 'service':
                value.setWordWrap(True)
                value.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            value.setFixedHeight(20)
            value.setStyleSheet(f'{emphasis_css(tokens.FONT_SIZE_BODY)}color: {tokens.TEXT_PRIMARY};')
            apply_emphasis_font(value, tokens.FONT_SIZE_BODY)
            box.addWidget(label)
            box.addWidget(value)
            self.summary_values[key] = value
            self.summary_labels[key] = label
            self._summary_tiles[key] = host
            column, span = self.SUMMARY_TRACKS[key]
            summary_layout.addWidget(host, 0, column, 1, span)
        for column in range(10):
            summary_layout.setColumnStretch(column, 1)
        self.count_label = self.summary_values['count']
        self._layout.addWidget(summary_host)

        self.matrix_scroll = StatisticsScrollArea(self)
        self.matrix_scroll.setObjectName('scheduleScroll')
        self.matrix_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.matrix_scroll.setWidgetResizable(True)
        self.matrix_scroll.setMinimumHeight(120)
        self.matrix_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.matrix_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.matrix_scroll.setStyleSheet('QScrollArea#scheduleScroll {background: white; border: 0;}')
        self.matrix = ScheduleMatrix()
        self.matrix._scroll = self.matrix_scroll
        self.matrix_scroll.setWidget(self.matrix)
        self.matrix.geometryChanged.connect(self._fit_matrix)
        self._overflow_timer = QTimer(self)
        self._overflow_timer.setSingleShot(True)
        self._overflow_timer.timeout.connect(self._update_overflow)
        self.matrix_scroll.verticalScrollBar().valueChanged.connect(self._update_display)
        self.matrix_scroll.verticalScrollBar().rangeChanged.connect(self._queue_overflow)
        self.matrix_scroll.verticalScrollBar().valueChanged.connect(lambda _value: self.matrix._hide_tooltip())
        self.matrix_scroll.viewport().installEventFilter(self)
        self._layout.addWidget(self.matrix_scroll, 1)

        self.footer_host=QWidget(self)
        self.footer_host.setMinimumWidth(0)
        self.footer_host.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Fixed)
        self.footer_host.setFixedHeight(18)
        footer = QGridLayout(self.footer_host)
        self._footer_layout=footer
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        self.legend_label = QLabel(self)
        self.legend_label.setTextFormat(Qt.TextFormat.RichText)
        self.legend_label.setText(' · '.join(
            f'<span style="color:{color}">{name}</span>'
            for name, color in VEHICLE_COLORS.items()))
        self.legend_label.setAccessibleName('车型颜色图例：任意、小型、中型、大型')
        self.legend_label.setStyleSheet(f'font-family: "{tokens.FONT_FAMILY}"; '
                                       f'font-size: {tokens.FONT_SIZE_CAPTION}px;')
        self.legend_label.setFixedHeight(18)
        footer.addWidget(self.legend_label,0,0)
        self.period_legend=QWidget(self)
        self.period_legend.setAccessibleName('时段底色图例：早高峰、晚高峰、夜间、次日')
        period_row=QHBoxLayout(self.period_legend)
        period_row.setContentsMargins(0,0,0,0); period_row.setSpacing(8)
        self.period_swatches={}
        self.period_legend_labels={}
        for key,name in [('morning_peak','早高峰'),('evening_peak','晚高峰'),('night','夜间'),('next_day','次日')]:
            item=QWidget(self.period_legend); row=QHBoxLayout(item)
            row.setContentsMargins(0,0,0,0); row.setSpacing(4)
            swatch=QLabel(item); swatch.setFixedSize(12,12)
            swatch.setStyleSheet(f'background:{PERIOD_COLORS[key]};border:1px solid {tokens.BORDER};border-radius:2px;')
            label=QLabel(name,item)
            label.setStyleSheet(f'font-family:"{tokens.FONT_FAMILY}";font-size:{tokens.FONT_SIZE_CAPTION}px;color:{tokens.TEXT_SECONDARY};')
            row.addWidget(swatch); row.addWidget(label); period_row.addWidget(item)
            self.period_swatches[key]=swatch
            self.period_legend_labels[key]=label
        self.period_legend.setFixedHeight(18)
        footer.addWidget(self.period_legend,0,1)
        footer.setColumnStretch(2,1)
        self.display_label = QLabel('显示 0 / 0', self)
        self.display_label.setObjectName('muted')
        self.display_label.setStyleSheet(f'font-family: "{tokens.FONT_FAMILY}"; '
                                        f'color: {tokens.TEXT_SECONDARY}; font-size: {tokens.FONT_SIZE_CAPTION}px;')
        footer.addWidget(self.display_label,0,3)
        self._layout.addWidget(self.footer_host)
        self.empty_label = QLabel('暂无已启用时刻表', self)
        self.empty_label.setObjectName('muted')
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._layout.addWidget(self.empty_label, 1)
        self.group_host.installEventFilter(self)
        self.clear()

    def minimumSizeHint(self):
        return QSize(320, self.minimumHeight())

    def sizeHint(self):
        return QSize(904, self.minimumHeight() + self.matrix.base_height - 120)

    def _fit_matrix(self):
        margins = self._layout.contentsMargins()
        chrome = (margins.top() + margins.bottom() + 2 * self.frameWidth()
                  + self._heading_layout.sizeHint().height()
                  + (self.group_host.height() if self.expanded else 0)
                  + self.summary_host.height() + self.footer_host.height()
                  + self._layout.spacing() * (4 if self.expanded else 3))
        self.setMinimumHeight(chrome + 120)
        self._update_display()

    def _update_expansion_button(self):
        text = '显示线路数据' if self.expanded else '展开时刻表'
        icon = FluentIcon.CHEVRON_DOWN_MED if self.expanded else FluentIcon.FULL_SCREEN
        self.expansion_button.setIcon(colored_icon(icon, tokens.TEXT_SECONDARY))
        self.expansion_button.setToolTip(text)
        self.expansion_button.setAccessibleName(text)

    @Slot()
    def _request_expansion(self):
        self.expansionRequested.emit(not self.expanded)

    def set_expanded(self, expanded):
        expanded = bool(expanded)
        if self.expanded == expanded:
            return
        self.expanded = expanded
        if expanded:
            self._heading_layout.removeWidget(self.group_host)
            self._layout.insertWidget(1, self.group_host)
        else:
            self._layout.removeWidget(self.group_host)
            self._heading_layout.insertWidget(2, self.group_host, 1)
        self.group_host.setFixedHeight(36 if expanded else 28)
        self.title_label.setFixedHeight(36 if expanded else 24)
        title_size = 18 if expanded else tokens.FONT_SIZE_CHART_TITLE
        self.title_label.setStyleSheet(f'{emphasis_css(title_size)}color: {tokens.TEXT_PRIMARY};')
        apply_emphasis_font(self.title_label, title_size)
        padding = 20 if expanded else tokens.CARD_PADDING
        self._layout.setContentsMargins(padding, tokens.SPACE_SM, padding, tokens.SPACE_SM)
        self._layout.setSpacing(12 if expanded else tokens.CONTROL_GAP)
        self._fit_footer()
        self.matrix.set_expanded(expanded)
        value_size = tokens.FONT_SIZE_KPI if expanded else tokens.FONT_SIZE_BODY
        for value in self.summary_values.values():
            value.setFixedHeight(28 if expanded else 20)
            value.setStyleSheet(f'{emphasis_css(value_size)}color: {tokens.TEXT_PRIMARY};')
            apply_emphasis_font(value, value_size)
            value.ensurePolished()
        self._fit_summary()
        self._update_expansion_button()
        self._update_overflow()
        self.matrix_scroll.verticalScrollBar().setValue(0)
        self._layout.activate()
        self._update_display()

    def _update_overflow(self, *args):
        # The hint occupies the heading row, so it cannot change the vertical
        # budget it describes or oscillate between overflow/non-overflow.
        overflow = bool(self.matrix.entries) and self.matrix_scroll.verticalScrollBar().maximum() > 0
        self.overflow_label.setVisible(overflow)

    @Slot()
    def _queue_overflow(self):
        # QScrollArea may issue nested range/layout notifications while an
        # expanded card reflows. Read the final range after that layout settles.
        self._overflow_timer.start(0)

    def _update_display(self, *args):
        self.display_label.setText(f'显示 {self.matrix.display_count} / {self.matrix.total_count}')
        self._queue_overflow()

    def eventFilter(self, watched, event):
        if watched is getattr(self,'group_host',None) and event.type() == QEvent.Type.Resize:
            self._fit_group_control()
        scroll = getattr(self, 'matrix_scroll', None)
        if (scroll is not None and watched is scroll.viewport()
                and event.type() == QEvent.Type.Resize and hasattr(self, 'display_label')):
            self.matrix._update_geometry()
            self._update_overflow()
            self._update_display()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self,'display_label'):
            self._fit_footer()
            self._fit_matrix()
        self._fit_group_control()
        self._fit_summary()

    def _fit_footer(self):
        required = sum(widget.sizeHint().width() for widget in
                       (self.legend_label, self.period_legend, self.display_label)) + 32
        margins = self._layout.contentsMargins()
        available = self.width() - 2 * self.frameWidth() - margins.left() - margins.right()
        narrow = available < required
        self._footer_layout.removeWidget(self.period_legend)
        self._footer_layout.addWidget(self.period_legend, 1 if narrow else 0, 0 if narrow else 1,
                                      1, 4 if narrow else 1)
        self.footer_host.setFixedHeight(44 if narrow else 24 if self.expanded else 18)

    def _fit_summary(self):
        margins = self._layout.contentsMargins()
        available = self.width() - 2 * self.frameWidth() - margins.left() - margins.right()
        single = self.summary.get('period_layout') == 'single_peak'
        titles = {'morning_peak': '高峰' if single else '早高峰',
                  'evening_peak': '晚高峰', 'offpeak': '平峰', 'night': '夜间'}
        keys = tuple(key for key in self._summary_tiles if not (single and key == 'evening_peak'))
        for key,title in titles.items():
            self.summary_labels[key].setText(title + '平均间隔')
        metrics = self.summary_labels['evening_peak'].fontMetrics()
        required = max(metrics.horizontalAdvance(title + '平均间隔') for title in ('早高峰', '晚高峰', '平峰', '夜间'))
        legacy_tracks = not self.expanded and available // 10 >= required
        compact = not legacy_tracks and available // 7 < required
        visible = ('service','count') if compact else keys
        columns = 10 if legacy_tracks else 3 if compact else 7
        if legacy_tracks:
            tracks = self.SUMMARY_TRACKS
        else:
            tracks = {key: ((0, 2) if index == 0 else (index + 1, 1))
                      for index, key in enumerate(self._summary_tiles)}
        if single and not compact:
            weekend = ((3, 3), (6, 2), (8, 2)) if legacy_tracks else ((3, 1), (4, 1), (5, 2))
            tracks = dict(tracks, **dict(zip(('morning_peak', 'offpeak', 'night'), weekend)))
        layout = self._summary_layout
        for key,host in self._summary_tiles.items():
            layout.removeWidget(host)
            host.setVisible(key in visible)
        for column in range(10):
            layout.setColumnStretch(column, int(column < columns))
        layout.setHorizontalSpacing(0)
        for key in visible:
            column, span = tracks[key]
            layout.addWidget(self._summary_tiles[key],0,column,1,span)
        padding = 8 if self.expanded else 0
        layout.setContentsMargins(0,padding,0,padding)
        service = self.summary_values['service']
        baseline = 28 if self.expanded else 20
        height = max(baseline,service.fontMetrics().boundingRect(
            QRect(0,0,max(1,2*available//columns),10000),Qt.TextFlag.TextWordWrap,service.text()).height())
        service.setFixedHeight(height)
        self.summary_host.setFixedHeight((48 if self.expanded else 40)+2*padding+height-baseline)
        self._fit_matrix()

    def _fit_group_control(self):
        width = self.group_control.sizeHint().width() if self.group_control is not None else 0
        use_combo = width > self.group_host.width()
        self.group_combo.setVisible(use_combo and bool(self.day_groups))
        if self.group_control is not None:
            self.group_control.setVisible(not use_combo)

    def _combo_changed(self, index):
        if 0 <= index < len(self.day_groups):
            self.set_current_group(self.day_groups[index])

    def _rebuild_groups(self):
        if self.group_control is not None:
            self._group_layout.removeWidget(self.group_control)
            self.group_control.hide()
            self.group_control.deleteLater()
            self.group_control = None
        self.group_buttons = {}
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        self.group_combo.addItems(list(self.day_groups))
        self.group_combo.blockSignals(False)
        if self.day_groups:
            self.group_control = FluentSegmentedControl(self.group_host, compact=True, dense=True)
            for group in self.day_groups:
                self.group_control.addItem(group, group)
            self.group_control.currentKeyChanged.connect(self.set_current_group)
            self.group_buttons = dict(zip(self.day_groups, self.group_control.findChildren(TogglePushButton)))
            self._group_layout.insertWidget(0, self.group_control)
        self._fit_group_control()

    def _change_cimod_direction(self, _):
        self.set_line(self._line)

    def set_line(self, line):
        from line_cimod_schedule import line_direction_data
        new_line = self._line is not line
        if new_line:
            with QSignalBlocker(self.direction_selection):
                self.direction_selection.select('down')
            self._cimod_direction.sync_direction(self.direction_selection.key)
        self._line = line or {}
        profile = line_direction_data(self._line)
        if new_line:
            self._direction_day = profile.get('operating_weekday') if profile else None
        self._cimod_direction.setVisible(profile is not None)
        schedule = (profile['directions'][self.direction_selection.key]
                    if profile is not None else self._line)
        groups = schedule.get('班次') or {}
        if not isinstance(groups, Mapping):
            groups = {}
        declared_groups = schedule.get('显示日组', schedule.get('日组'))
        candidates = declared_groups if declared_groups is not None else tuple(groups)
        visible_groups = {}
        for group in candidates:
            if group not in groups or group == '未启用':
                continue
            rows = groups[group] or []
            visible = [row for row in rows if not timetable_entry_inactive(row)]
            if rows and not visible:
                continue
            visible_groups[group] = visible
        self.day_groups = tuple(visible_groups)
        prepared = schedule.get('时刻表') or {}
        self._schedules = {}
        for group in self.day_groups:
            rules = period_rules_for_group(group,self.period_rules)
            cached = prepared.get(group)
            compatible = (cached and cached.get('period_layout','split_peak') == period_layout(rules))
            if compatible and self.period_rules is None and len(visible_groups[group]) == len(groups[group] or []):
                self._schedules[group] = rounded_schedule_presentation(cached)
            else:
                self._schedules[group] = prepare_schedule(visible_groups[group],rules)
        previous = self.current_group
        self.current_group = None
        self._rebuild_groups()
        self._set_schedule_available(bool(self.day_groups))
        if self.day_groups:
            matching_day = next((group for group in self.day_groups
                                 if self._direction_day in SCHEDULE_GROUP_DAYS.get(group, ())), None)
            self.set_current_group(matching_day or (previous if previous in self.day_groups else self.day_groups[0]))
        else:
            self._show_summary(prepare_schedule([], self.period_rules))
            self._clear_summary_tooltips()

    def _set_schedule_available(self, available):
        for widget in (self.group_host, self.summary_host, self.matrix_scroll,
                       self.footer_host, self.expansion_button):
            widget.setVisible(available)
        self.empty_label.setVisible(not available)

    def _clear_summary_tooltips(self):
        for labels in (self.summary_values, self.summary_labels):
            for label in labels.values():
                label.setToolTip('')

    def set_current_group(self, group):
        if group not in self._schedules:
            raise KeyError(group)
        if self.current_group == group:
            return
        self.current_group = group
        days = SCHEDULE_GROUP_DAYS.get(group, ())
        if days and self._direction_day not in days:
            self._direction_day = days[0]
        self.group_control.blockSignals(True)
        self.group_control.setCurrentKey(group)
        self.group_control.blockSignals(False)
        self.group_combo.blockSignals(True)
        self.group_combo.setCurrentIndex(self.day_groups.index(group))
        self.group_combo.blockSignals(False)
        self._show_summary(self._schedules[group])
        self.currentGroupChanged.emit(group)

    def _show_summary(self, summary):
        self.summary = summary
        single = summary.get('period_layout') == 'single_peak'
        self.period_legend_labels['morning_peak'].setText('高峰' if single else '早高峰')
        self.period_legend_labels['evening_peak'].parentWidget().setVisible(not single)
        self.period_legend.setAccessibleName('时段底色图例：高峰、夜间、次日' if single else '时段底色图例：早高峰、晚高峰、夜间、次日')
        for slot, label in self.summary_values.items():
            key = 'peak' if single and slot == 'morning_peak' else slot
            value = ('    '.join(segment['text'].replace('–', '-') for segment in summary.get('segments', ())) or '—') if key == 'service' else summary.get(key)
            label.setText(f'{value} 班' if key == 'count' else str(value) if value not in (None, '') else '—')
            if key == 'service':
                tooltip = ('24小时运营线路' if summary.get('all_day') else
                           '分时段运营线路' if len(summary.get('segments', ())) > 1 else '')
            elif key in PERIOD_LABELS:
                ranges = summary.get('period_ranges', {}).get(key, ())
                time_text = '、'.join(ranges).replace('–', '-') or '时段未确认'
                tooltip = f'{PERIOD_LABELS[key]}（{time_text}）平均间隔'
            else:
                tooltip = summary.get(f'{key}_tooltip', '')
            label.setToolTip(tooltip)
            self.summary_labels[slot].setToolTip(tooltip)
        # Resolve the viewport before entries derive row count, including hidden pages.
        self._layout.activate()
        self.matrix.set_entries(summary['entries'])
        self._fit_summary()
        self._fit_footer()
        for key,label in self.summary_values.items():
            label.setAccessibleName(f'{self.summary_labels[key].text()}：{label.text()}')
        self._update_overflow()
        self.matrix_scroll.verticalScrollBar().setValue(0)
        self._update_display()

    def clear(self):
        self._cimod_direction.hide()
        self._line = {}
        self._schedules = {}
        self.day_groups = ()
        self.current_group = None
        self._direction_day = None
        self._rebuild_groups()
        self._set_schedule_available(False)
        self._show_summary(prepare_schedule([], self.period_rules))
        self._clear_summary_tooltips()
