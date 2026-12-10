"""Shared controls for authoritative dual-depot line details."""

from PySide6.QtCore import QObject, QSignalBlocker, Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel

from line_cimod_schedule import line_direction_data
from line_query_page import CompactFactCard, FullTextLabel, shown
from stats_controls import FluentSegmentedControl


class DirectionSelection(QObject):
    changed = Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.key = 'down'

    def select(self, key):
        if key in ('down', 'up') and key != self.key:
            self.key = key
            self.changed.emit(key)


class DirectionSelector(FluentSegmentedControl):
    directionApplied = Signal(str)

    def __init__(self, selection, parent, name):
        super().__init__(parent, compact=True, dense=True)
        self.setAccessibleName(name)
        self.addItem('down', '下行')
        self.addItem('up', '上行')
        self.sync_direction(selection.key)
        self.currentKeyChanged.connect(selection.select)
        selection.changed.connect(self.sync_direction)

    def sync_direction(self, key):
        with QSignalBlocker(self):
            self.setCurrentKey(key)
        self.directionApplied.emit(key)


class _DepotLabel(FullTextLabel):
    def __init__(self, name, company, parent):
        self._name = shown(name)
        self._short_name = self._name.removeprefix(company).lstrip() if company else self._name
        super().__init__(self._name, parent)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        full_fits = self.fontMetrics().horizontalAdvance(self._name) <= self.contentsRect().width()
        self.setText(self._name if full_fits else self._short_name or self._name)
        self.setAccessibleName(self._name)
        self.setToolTip('' if full_fits else self._name)


def create_direction_fact_card(line, primary, alternate):
    card = CompactFactCard(primary, alternate)
    profile = line_direction_data(line)
    if profile is not None and primary[0] == '线路车库':
        layout = card.layout()
        layout.removeWidget(card.value)
        card.value.hide()
        layout.setSpacing(2)
        for title, depot in zip(('主站', '副站'), profile['depots']):
            row = QHBoxLayout()
            row.setSpacing(8)
            caption = QLabel(title, card)
            caption.setStyleSheet(card.label.styleSheet())
            name = _DepotLabel(depot, line.get('公司名称', ''), card)
            name.setFont(card.value.font())
            name.setStyleSheet(card.value.styleSheet())
            name.setFixedHeight(23)
            row.addWidget(caption)
            row.addWidget(name, 1)
            layout.addLayout(row)
        card.setAccessibleName('线路车库 ' + ' '.join(f'{kind} {name}' for kind, name in
                                                zip(('主站', '副站'), profile['depots'])))
    return card


def bind_direction_fact_cards(line, cards, selection, *, distance=shown, duration=shown):
    profile = line_direction_data(line)
    if profile is None:
        return
    for index, card in enumerate(cards):
        title = card.label.text()
        note_title = card.note_label.text()
        selector = DirectionSelector(selection, card, f'{title}方向')
        card.header_host.layout().setSpacing(3)
        card.header_host.layout().addWidget(selector)
        card.direction_selector = selector

        def render(side, card=card, selector=selector, title=title, note_title=note_title, index=index):
            if not card._direction_metrics_visible:
                return
            facts = profile['directions'][side]
            if index == 0:
                value = distance(facts['地图里程'], 'km')
                note = shown(facts['站点数'], '站')
            else:
                value = duration(facts['单程时间'], 'min')
                note = distance(facts['核定速度'], 'km/h')
            card.label.setText(title)
            card.value.setText(value)
            card.value.setAccessibleName(value)
            card.note_label.setText(note_title)
            card.note_label.setFixedWidth(card.note_label.fontMetrics().horizontalAdvance(note_title))
            card.note_value.setText(note)
            card.setAccessibleName(f'{selector.currentText()} {title} {value} {note_title} {note}')

        selector.directionApplied.connect(render)
        card.refresh_direction_metrics = lambda render=render: render(selection.key)
        configure_direction_fact_control(card, True)


def configure_direction_fact_control(card, visible):
    picker = getattr(card, 'direction_selector', None)
    if picker is None:
        return False
    card._direction_metrics_visible = visible
    picker.setVisible(visible)
    card.header_host.setFixedHeight(picker.height() if visible else 18)
    if visible:
        card.layout().setSpacing(2)
        card.value.setFixedHeight(23)
        card.note_label.setFixedHeight(16)
        card.note_value.setFixedHeight(16)
        card.refresh_direction_metrics()
    return visible


def reflow_line_fact_grid(grid, cards, available, *, wide_at):
    """Keep a full title and the standard two-segment control in each card."""
    columns = 3 if available >= wide_at else 2 if available >= 464 else 1
    for index, card in enumerate(cards):
        row, column = divmod(index, columns)
        item = grid.indexOf(card)
        if item < 0 or grid.getItemPosition(item)[:2] != (row, column):
            grid.removeWidget(card)
            grid.addWidget(card, row, column)
    for column in range(3):
        grid.setColumnStretch(column, int(column < columns))
    row_heights = [max(card.height() for card in cards[start:start + columns])
                   for start in range(0, len(cards), columns)]
    return sum(row_heights) + max(0, len(row_heights) - 1) * grid.verticalSpacing()
