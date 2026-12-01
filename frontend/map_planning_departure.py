"""Date and time controls for one manual planning departure."""
from datetime import date

from PySide6.QtCore import QDate, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget
from qfluentwidgets import Flyout, FlyoutAnimationType, FlyoutViewBase, PrimaryPushButton, PushButton
from shiboken6 import isValid

from line_schedule import DAY_TICKS, TICKS_PER_SECOND
from map_panels import _style_control
import stats_tokens as tokens
from stats_typography import ui_font
from time_dial import TimeDial
from virtual_calendar_picker import VirtualCalendarPicker


_MINUTE_TICKS = 60 * TICKS_PER_SECOND
_WEEKDAYS = '一二三四五六日'


class _PlanningClockView(FlyoutViewBase):
    def backgroundColor(self):
        return QColor(tokens.SURFACE_SUBTLE)

    def borderColor(self):
        return QColor(tokens.BORDER)


class PlanningDeparture(QWidget):
    changed = Signal(object)

    def __init__(self):
        super().__init__()
        self.ticks = None
        self._flyout = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.calendar = _style_control(VirtualCalendarPicker())
        self.calendar.setAccessibleName('日期')
        self.calendar.setFixedHeight(32)
        self.calendar.dateChanged.connect(self._date_changed)
        self.clock = _style_control(PushButton('—'))
        self.clock.setAccessibleName('出发时间')
        self.clock.setFixedSize(82, 32)
        self.clock.clicked.connect(self._open_clock)
        layout.addWidget(self.calendar, 1)
        layout.addWidget(self.clock)
        self.set_ticks(None)

    def set_ticks(self, ticks):
        self._dismiss()
        self._apply(ticks, notify=False)

    def _apply(self, ticks, *, notify=True):
        changed = ticks != self.ticks
        self.ticks = ticks
        self.calendar.setEnabled(ticks is not None)
        self.clock.setEnabled(ticks is not None)
        if ticks is None:
            self.calendar.reset()
            self.calendar.setText('—')
            self.calendar.setAccessibleDescription('')
            self.clock.setText('—')
            return
        days, subday = divmod(ticks, DAY_TICKS)
        day = date.fromordinal(days + 1)
        weekday = _WEEKDAYS[day.weekday()]
        with QSignalBlocker(self.calendar):
            self.calendar.setDate(QDate(day.year, day.month, day.day))
        self.calendar.setText(f'{day:%m-%d} 周{weekday}')
        full_date = f'{day:%Y-%m-%d} 周{weekday}'
        self.calendar.setAccessibleDescription(full_date)
        minute = subday // _MINUTE_TICKS
        self.clock.setText(f'{minute // 60:02d}:{minute % 60:02d}')
        if notify and changed:
            self.changed.emit(ticks)

    def _date_changed(self, value):
        if self.ticks is not None and value.isValid():
            self._apply((value.toPython().toordinal() - 1) * DAY_TICKS + self.ticks % DAY_TICKS)

    def _open_clock(self):
        if self.ticks is None or self._flyout is not None:
            return
        initial = self.ticks
        day, offset = divmod(initial, DAY_TICKS)
        minute = offset // _MINUTE_TICKS
        view = _PlanningClockView()
        layout = QVBoxLayout(view)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(tokens.CONTROL_GAP)
        dial = TimeDial(minute)
        layout.addWidget(dial, 0, Qt.AlignmentFlag.AlignHCenter)
        actions = QHBoxLayout()
        actions.setSpacing(tokens.CONTROL_GAP)
        actions.addStretch(1)
        cancel = _style_control(PushButton('取消'))
        confirm = PrimaryPushButton('确定')
        confirm.setFont(ui_font(tokens.FONT_SIZE_BODY))
        actions.addWidget(cancel)
        actions.addWidget(confirm)
        layout.addLayout(actions)
        flyout = Flyout.make(view, self.clock, self.window(), aniType=FlyoutAnimationType.DROP_DOWN)
        self._flyout = flyout
        draft_day = day

        def shift_day(delta):
            nonlocal draft_day
            draft_day = max(0, min(date.max.toordinal() - 1, draft_day + delta))

        def apply():
            dial._commit_text()
            result = initial if draft_day == day and dial.value() == minute else (
                draft_day * DAY_TICKS + dial.value() * _MINUTE_TICKS)
            flyout.close()
            self._apply(result)

        dial.dayShifted.connect(shift_day)
        cancel.clicked.connect(flyout.close)
        confirm.clicked.connect(apply)
        flyout.closed.connect(lambda: setattr(self, '_flyout', None))

    def _dismiss(self):
        calendar = getattr(self.calendar, '_calendar', None)
        for popup in (self._flyout, calendar):
            if popup is not None and isValid(popup) and popup.isVisible():
                popup.close()

    def hideEvent(self, event):
        self._dismiss()
        super().hideEvent(event)
