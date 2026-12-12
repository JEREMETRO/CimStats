"""Shared controls for authoritative dual-depot line details."""

from PySide6.QtCore import QObject, QSignalBlocker, Qt, Signal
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
    def __init__(self, selection, parent, name, *, in_card=False):
        super().__init__(parent, compact=True, dense=True)
        self.setAccessibleName(name)
        self.addItem('down', '下行')
        self.addItem('up', '上行')
        if in_card:
            for button in self._buttons.values():
                button.setFixedWidth(max(48, button.fontMetrics().horizontalAdvance(button.text()) + 22))
            self.setFixedWidth(sum(button.width() for button in self._buttons.values()) + 2)
        self.sync_direction(selection.key)
        self.currentKeyChanged.connect(selection.select)
        selection.changed.connect(self.sync_direction)

    def sync_direction(self, key):
        with QSignalBlocker(self):
            self.setCurrentKey(key)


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
        for title, depot in zip(('主站', '副站'), profile['depots']):
            row = QHBoxLayout()
            row.setSpacing(8)
            caption = QLabel(title, card)
            caption.setStyleSheet(card.label.styleSheet())
            name = _DepotLabel(depot, line.get('公司名称', ''), card)
            name.setFont(card.value.font())
            name.setStyleSheet(card.value.styleSheet())
            name.setFixedHeight(24)
            row.addWidget(caption)
            row.addWidget(name, 1)
            layout.addLayout(row)
        card.setAccessibleName('线路车库 ' + ' '.join(f'{kind} {name}' for kind, name in
                                                zip(('主站', '副站'), profile['depots'])))
    return card


def bind_direction_fact_cards(line, cards, selection):
    profile = line_direction_data(line)
    if profile is None:
        return
    for card in cards:
        title = card.label.text()
        note_title = card.note_label.text()
        if title in ('地图里程', '全程时间'):
            card.direction_selector = DirectionSelector(selection, card, f'{title}方向', in_card=True)
            card.header_host.layout().addWidget(card.direction_selector, 0, Qt.AlignmentFlag.AlignRight)

        def render(side, card=card, title=title, note_title=note_title):
            facts = profile['directions'][side]
            if title == '地图里程':
                value = shown(facts['地图里程'], 'km')
                note = shown(facts['站点数'], '站')
            elif title == '全程时间':
                value = shown(facts['单程时间'], 'min')
                note = shown(facts['核定速度'], 'km/h')
            else:
                value = shown(facts.get('当日发班数'), '班')
                note = shown(facts.get('平均间隔'))
            card.value.setText(value)
            card.note_value.setText(note)
            card.setAccessibleName(f'{"下行" if side == "down" else "上行"} {title} {value} {note_title} {note}')

        connection = selection.changed.connect(render)
        card.destroyed.connect(lambda _=None, connection=connection: QObject.disconnect(connection))
        render(selection.key)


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
