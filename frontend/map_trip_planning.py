"""Trip-planning contents for the existing map planning dock."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil

from PySide6.QtCore import QRectF, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QFontMetricsF, QPainter
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QListView, QListWidgetItem, QSizePolicy, QStackedWidget,
                               QStyleOptionViewItem, QVBoxLayout, QWidget)
from qfluentwidgets import (BodyLabel, ComboBox, FluentIcon, IndeterminateProgressBar, ListItemDelegate, ListWidget,
                           TransparentPushButton, TransparentToolButton)

from display_rules import format_number, format_trip_duration
from map_model import SOCIAL_GROUPS
from map_panels import _style_control
from map_planning_departure import PlanningDeparture
from map_planning_badges import ENDPOINT_COLORS, paint_planning_role
from map_transit_itinerary import TransitItinerary, planning_chain_layout, paint_planning_chain
from semantic_colors import SOCIAL
from stats_typography import numeric_font, ui_font
import stats_tokens as tokens


TRAVEL_MODES = {'walk': '步行', 'public': '公交', 'car': '私家车'}
GROUP_LABELS = {category.key: category.name for category in SOCIAL}
_PAYLOAD = Qt.ItemDataRole.UserRole
_DETAILS = _PAYLOAD + 1
_SUMMARY = _PAYLOAD + 2
_WRAP = int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop) | int(Qt.TextFlag.TextWordWrap)


@dataclass(frozen=True)
class _RouteSummary:
    duration: str
    arrival: str
    date: str
    value: str
    detail: str
    mode: str = ''
    weight_hint: str = ''
    transfers: str = ''
    lines: tuple = ()

    def accessible_text(self):
        chain = ' '.join(line[0] if line else '步行' for line in self.lines)
        return ' '.join(part for part in (self.mode, chain, self.duration, self.date, self.arrival,
                                          self.transfers, self.value, self.detail)
                        if part)


def _summary_for(route, departure_ticks=None, *, mode='', lines=()):
    value, detail = _route_text(route)
    ticks = getattr(route, 'travel_time_ticks', None) if route.status == 'ok' else None
    duration = format_trip_duration(ticks)
    arrival = _game_clock(getattr(route, 'arrival_ticks', None)) if route.status == 'ok' else None
    departure = _game_clock(getattr(route, 'departure_ticks', None) or departure_ticks)
    if getattr(route, 'distance_scope', '') in ('unavailable', 'ride'):
        duration, arrival = '', None
    day = ''
    if arrival is not None and (departure is None or arrival.date() != departure.date()):
        day = arrival.strftime('%m-%d' if departure is not None and arrival.year == departure.year else '%Y-%m-%d')
    weight_hint = ''
    probability = getattr(route, 'pool_probability', None)
    if route.status == 'ok' and route.mode == 'public' and probability is not None:
        share = '<0.01%' if 0 < probability < 0.0001 else f'{format_number(probability * 100, grouped=False)}%'
        detail += f'，候选占比 {share}'
        count = getattr(route, 'candidate_count', None)
        pool = f'全部 {count} 条合格候选' if count is not None else '全部合格候选'
        weight_hint = f'该方案的选择权重占{pool}总权重的 {share}。'
    transfers = ''
    if route.status == 'ok' and route.mode == 'public' and route.transfers is not None:
        transfers = '直达' if route.transfers == 0 else f'换乘{route.transfers}次'
    arrival_text = f'{arrival:%H:%M} 到达' if arrival is not None else ('—' if duration else '')
    return _RouteSummary(duration, arrival_text, day,
                         value, detail, mode, weight_hint, transfers, tuple(lines))


def _metric_rows(text, metrics, width):
    row = ''
    for field in text.split('，'):
        joined = f'{row}，{field}' if row else field
        if row and metrics.horizontalAdvance(joined) > width:
            yield row
            row = field
        else:
            row = joined
    if row:
        yield row


class _SummaryLayout:
    def __init__(self, summary, width, device):
        self.duration_font = numeric_font(tokens.FONT_SIZE_KPI, large=True)
        self.caption_font = ui_font(tokens.FONT_SIZE_CAPTION)
        self.mode_font = ui_font(tokens.FONT_SIZE_BODY, 600)
        caption = QFontMetricsF(self.caption_font, device)
        main = QFontMetricsF(self.duration_font, device)
        natural = max(78, main.horizontalAdvance(summary.duration) + 2,
                      caption.horizontalAdvance(summary.arrival) + 2, caption.horizontalAdvance(summary.date) + 2,
                      caption.horizontalAdvance(summary.transfers) + 2)
        has_left = any((summary.duration, summary.arrival, summary.date, summary.transfers))
        self.left_width = min(natural, width * .46) if has_left else 0
        if (duration_width := main.horizontalAdvance(summary.duration)) > self.left_width:
            self.duration_font.setPixelSize(max(12, int(self.duration_font.pixelSize() * self.left_width / duration_width)))
            main = QFontMetricsF(self.duration_font, device)
        self.right_offset = self.left_width + 14 if has_left else 0
        self.right_width = max(1, width - self.right_offset)
        self.main_height = ceil(main.height()) if summary.duration else 0
        self.caption_height = ceil(caption.height())
        mode = QFontMetricsF(self.mode_font, device)
        self.mode_height = ceil(mode.height()) + 2 if summary.mode else 0
        if summary.lines:
            self.mode_height = ceil(max((rect.bottom() for rect, _ in
                                         planning_chain_layout(summary.lines, self.right_width)), default=0)) + 4
        self.mode_text = mode.elidedText(summary.mode, Qt.TextElideMode.ElideRight, self.right_width)
        self.details = '\n'.join(line for text in (summary.value, summary.detail)
                                 for line in _metric_rows(text, caption, self.right_width))
        self.detail_height = ceil(caption.boundingRect(QRectF(0, 0, self.right_width, 1000),
                                                       _WRAP, self.details).height())
        captions = bool(summary.arrival) + bool(summary.date) + bool(summary.transfers)
        self.height = max(self.main_height + 3 + self.caption_height * captions,
                          self.mode_height + self.detail_height)

    def paint(self, painter, rect, summary):
        x, y = rect.x(), rect.y()
        right = x + self.right_offset
        painter.setPen(QColor(tokens.TEXT_PRIMARY))
        painter.setFont(self.duration_font)
        painter.drawText(QRectF(x, y, self.left_width, self.main_height), _WRAP, summary.duration)
        if summary.lines:
            paint_planning_chain(painter, summary.lines, QRectF(right, y, self.right_width, self.mode_height))
        elif summary.mode:
            painter.setFont(self.mode_font)
            painter.drawText(QRectF(right, y, self.right_width, self.mode_height), _WRAP, self.mode_text)
        painter.setFont(self.caption_font)
        painter.setPen(QColor(tokens.TEXT_SECONDARY))
        arrival_y = y + self.main_height + 3
        if summary.date:
            painter.drawText(QRectF(x, arrival_y, self.left_width, self.caption_height), _WRAP, summary.date)
            arrival_y += self.caption_height
        painter.drawText(QRectF(x, arrival_y, self.left_width, self.caption_height), _WRAP, summary.arrival)
        if summary.transfers:
            transfer_y = arrival_y + (self.caption_height if summary.arrival else 0)
            painter.drawText(QRectF(x, transfer_y, self.left_width, self.caption_height),
                             _WRAP, summary.transfers)
        painter.drawText(QRectF(right, y + self.mode_height, self.right_width, self.detail_height), _WRAP, self.details)


class _SelectedSummary(QWidget):
    def __init__(self):
        super().__init__()
        self.summary = None
        policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def set_summary(self, summary):
        self.summary = summary
        self.setAccessibleName(self.text())
        hint = summary.weight_hint if summary else ''
        self.setAccessibleDescription(hint)
        self.updateGeometry()
        self.update()

    def text(self):
        return self.summary.accessible_text() if self.summary else ''

    def heightForWidth(self, width):
        return _SummaryLayout(self.summary, max(140, width - 24), self).height + 4 if self.summary else 0

    def sizeHint(self):
        return QSize(0, self.heightForWidth(max(180, self.width())))

    def paintEvent(self, event):
        if self.summary is not None:
            painter = QPainter(self)
            rect = QRectF(self.rect()).adjusted(12, 2, -12, -2)
            _SummaryLayout(self.summary, rect.width(), self).paint(painter, rect, self.summary)


class _TwoLineDelegate(ListItemDelegate):
    def paint(self, painter, option, index):
        details = index.data(_DETAILS)
        if details is None:
            return
        # Keep the same hover, pressed and selection treatment as Fluent lists.
        super().paint(painter, QStyleOptionViewItem(option), index)
        summary = index.data(_SUMMARY)
        if summary is not None:
            rect = QRectF(option.rect).adjusted(12, 6, -12, -6)
            painter.save()
            painter.setClipRect(rect)
            _SummaryLayout(summary, rect.width(), painter.device()).paint(painter, rect, summary)
            painter.restore()
            return
        value, detail = details
        rect = option.rect.adjusted(12, 0, -12, 0)
        painter.save()
        painter.setClipRect(rect)
        painter.setFont(ui_font(tokens.FONT_SIZE_BODY))
        painter.setPen(QColor(tokens.TEXT_PRIMARY))
        metrics = painter.fontMetrics()
        first = rect.adjusted(0, 5, 0, -23).translated(0, 1)
        right = metrics.horizontalAdvance(value) + 12 if value else 0
        painter.drawText(first.adjusted(0, 0, -right, 0), Qt.AlignmentFlag.AlignVCenter,
                         metrics.elidedText(index.data(Qt.ItemDataRole.DisplayRole), Qt.TextElideMode.ElideRight,
                                            max(0, first.width() - right)))
        painter.drawText(first, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight, value)
        painter.setFont(ui_font(tokens.FONT_SIZE_CAPTION))
        painter.setPen(QColor(tokens.TEXT_SECONDARY))
        bottom = rect.adjusted(0, 25, 0, -7)
        painter.drawText(bottom, Qt.AlignmentFlag.AlignVCenter,
                         painter.fontMetrics().elidedText(detail, Qt.TextElideMode.ElideRight, bottom.width()))
        painter.restore()

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.text = ''

    def sizeHint(self, option, index):
        summary = index.data(_SUMMARY)
        if summary is not None:
            view = self.parent().viewport()
            return QSize(0, _SummaryLayout(summary, max(140, view.width() - 24), view).height + 12)
        return index.data(Qt.ItemDataRole.SizeHintRole) or QSize(0, 56)


def _result_list(accessible_name, *, route_summaries=False):
    view = ListWidget()
    view.setAccessibleName(accessible_name)
    view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    view.setUniformItemSizes(not route_summaries)
    if route_summaries:
        view.setResizeMode(QListView.ResizeMode.Adjust)
    view.setItemDelegate(_TwoLineDelegate(view))
    return view


def _add_row(view, title, value, detail, payload, *, summary=None):
    item = QListWidgetItem(title)
    item.setData(_PAYLOAD, payload)
    item.setData(_DETAILS, (value, detail))
    if summary is not None:
        item.setData(_SUMMARY, summary)
        item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, summary.weight_hint)
    text = summary.accessible_text() if summary is not None else ' '.join(part for part in (title, value, detail) if part)
    item.setData(Qt.ItemDataRole.AccessibleTextRole, text)
    view.addItem(item)
    return item


def _route_text(route):
    if route.status != 'ok':
        if getattr(route,'reason',None)=='installed_modifier_incompatible':
            return '—', '请同步升级已安装的 Cimod'
        return '—', '不可达' if route.status == 'unreachable' else '路径暂不可用'
    value = _kilometres(route.distance_km)
    impedance = '—' if route.impedance is None else format_number(route.impedance)
    detail = f'阻抗 {impedance}'
    if getattr(route, 'distance_scope', '') == 'unavailable':
        value = ''
        if route.impedance is None:
            detail = ''
    if route.mode == 'public':
        value = f'乘车 {_kilometres(route.ride_distance_km)}'
        if route.distance_scope != 'ride' and route.walk_distance_km is not None:
            value += f'，步行 {_kilometres(route.walk_distance_km)}'
    return value, detail


def _game_clock(ticks):
    if type(ticks) is not int or not 0 < ticks <= 3_155_378_975_999_999_999:
        return None
    return datetime(1, 1, 1) + timedelta(microseconds=ticks // 10)


def _resident_time(ticks):
    value = _game_clock(ticks)
    return value.strftime('%m-%d %H:%M') if value is not None else ''


def _kilometres(distance):
    return '—' if distance is None else f'{format_number(distance)} km'


def _public_priority_order(route):
    probability = getattr(route, 'pool_probability', None)
    weight = getattr(route, 'choice_weight', None)
    ticks = getattr(route, 'travel_time_ticks', None)
    return (route.status != 'ok', -(probability if probability is not None else weight or 0),
            ticks if type(ticks) is int and ticks >= 0 else float('inf'))


class _EndpointLabel(QLabel):
    def __init__(self):
        super().__init__('—')
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        _style_control(self, tokens.FONT_SIZE_BODY, tokens.TEXT_PRIMARY)

    def paintEvent(self, event):
        # Preserve the full accessible name when the visible endpoint is clipped.
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(QColor(tokens.TEXT_PRIMARY))
        text = QFontMetrics(self.font()).elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width())
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter, text)


class _SwapEndpointsButton(TransparentToolButton):
    def __init__(self):
        super().__init__()
        self.setFixedSize(32, 32)
        self.setAccessibleName('交换起终点')

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(self.rect().center())
        painter.rotate(90)
        paint_planning_role(painter, QRectF(-8, -8, 16, 16), '换乘',
                            tokens.TEXT_PRIMARY if self.isEnabled() else tokens.TEXT_DISABLED)


class TripPlanningView(QWidget):
    backRequested = Signal()
    groupChanged = Signal(int)
    routeSelected = Signal(object)
    destinationSelected = Signal(object)
    residentSelected = Signal(object)
    departureChanged = Signal(object)
    swapRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 12, 0, 0)
        root.setSpacing(8)
        top = QHBoxLayout()
        self.title = _style_control(BodyLabel(), tokens.FONT_SIZE_BODY, tokens.TEXT_PRIMARY)
        top.addWidget(self.title, 1)
        self.back_button = _style_control(TransparentPushButton('返回'))
        self.back_button.clicked.connect(self.backRequested)
        top.addWidget(self.back_button)
        root.addLayout(top)

        self.endpoints = QWidget()
        endpoints = QVBoxLayout(self.endpoints)
        endpoints.setContentsMargins(12, 0, 12, 0)
        endpoints.setSpacing(4)
        endpoint_row = QHBoxLayout()
        endpoint_fields = QVBoxLayout()
        endpoint_fields.setSpacing(4)
        self.origin_label = self._endpoint(endpoint_fields, '起点')
        self.destination_label = self._endpoint(endpoint_fields, '终点')
        endpoint_row.addLayout(endpoint_fields, 1)
        self.swap_button = _SwapEndpointsButton()
        self.swap_button.clicked.connect(self.swapRequested)
        endpoint_row.addWidget(self.swap_button, 0, Qt.AlignmentFlag.AlignVCenter)
        endpoints.addLayout(endpoint_row)
        self.group_controls = QWidget()
        group_row = QHBoxLayout(self.group_controls)
        group_row.setContentsMargins(0, 0, 0, 0)
        group_row.setSpacing(6)
        group_row.addWidget(self._caption('市民群体'))
        self.group_picker = _style_control(ComboBox())
        self.group_picker.setAccessibleName('市民群体')
        self.group_picker.setFixedHeight(32)
        self.group_picker.setPlaceholderText('—')
        self.group_picker.addItems([GROUP_LABELS[key] for key in SOCIAL_GROUPS])
        self.group_picker.setCurrentIndex(-1)
        self.group_picker.currentIndexChanged.connect(self.groupChanged)
        group_row.addWidget(self.group_picker, 1)
        endpoints.addWidget(self.group_controls)
        time_row = QHBoxLayout()
        time_row.setSpacing(6)
        time_row.addWidget(self._caption('出发时间'))
        self.departure_picker = PlanningDeparture()
        self.departure_picker.changed.connect(self.departureChanged)
        self.departure_display = _EndpointLabel()
        self.departure_display.setAccessibleName('出发时间')
        time_row.addWidget(self.departure_picker, 1)
        time_row.addWidget(self.departure_display, 1)
        endpoints.addLayout(time_row)
        root.addWidget(self.endpoints)

        self.progress = IndeterminateProgressBar()
        self.progress.setFixedHeight(3)
        self.progress.setAccessibleName('规划')
        self.progress.stop()
        self.progress.hide()
        root.addWidget(self.progress)
        self.state_label = _style_control(BodyLabel(), tokens.FONT_SIZE_CAPTION, tokens.TEXT_SECONDARY)
        root.addWidget(self.state_label)
        self.state_label.hide()

        self.transit_summary = _SelectedSummary()
        self.transit_summary.hide()
        root.addWidget(self.transit_summary)

        self.stack = QStackedWidget()
        self.manual_rows = _result_list('规划', route_summaries=True)
        self.destination_rows = _result_list('查看OD')
        self.resident_rows = _result_list('出行方式')
        self.resident_result = self._resident_summary()
        self.itinerary = TransitItinerary()
        self.stack.addWidget(self.manual_rows)
        self.stack.addWidget(self.destination_rows)
        self.stack.addWidget(self.resident_result)
        self.stack.addWidget(self.itinerary)
        root.addWidget(self.stack, 1)
        self.manual_rows.itemClicked.connect(self._activate_manual_route)
        self.manual_rows.itemActivated.connect(self._activate_manual_route)
        for rows, signal in ((self.destination_rows, self.destinationSelected), (self.resident_rows, self.residentSelected)):
            rows.itemClicked.connect(lambda item, signal=signal: signal.emit(item.data(_PAYLOAD)))
            rows.itemActivated.connect(lambda item, signal=signal: signal.emit(item.data(_PAYLOAD)))
        self.hide()

    def _activate_manual_route(self, item):
        route = item.data(_PAYLOAD)
        if route is not None:
            self.routeSelected.emit(route)

    def select_manual_route(self, route):
        if route is None:
            return
        for index in range(self.manual_rows.count()):
            item = self.manual_rows.item(index)
            if item.data(_PAYLOAD) is route and not item.isHidden():
                self.manual_rows.setCurrentItem(item)
                break

    def _resident_summary(self):
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.resident_summary = _SelectedSummary()
        self.resident_summary.hide()
        layout.addWidget(self.resident_summary)
        layout.addWidget(self.resident_rows, 1)
        return box

    def _endpoint(self, layout, description):
        row = QHBoxLayout()
        row.setSpacing(6)
        caption = self._caption(description)
        color = ENDPOINT_COLORS[description]
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        caption.setFixedSize(44, 26)
        caption.setStyleSheet(f'color:white;background:{color};border-radius:13px;')
        row.addWidget(caption)
        label = _EndpointLabel()
        label.setAccessibleName(description)
        row.addWidget(label, 1)
        layout.addLayout(row)
        return label

    def _caption(self, text):
        label = _style_control(BodyLabel(text), tokens.FONT_SIZE_CAPTION, tokens.TEXT_SECONDARY)
        label.setFixedWidth(QFontMetrics(label.font()).horizontalAdvance('出发时间') + 1)
        return label

    def set_save_departure_ticks(self, ticks):
        self.departure_picker.set_ticks(ticks)

    def set_endpoints(self, origin, destination, group):
        for label, name in ((self.origin_label, origin), (self.destination_label, destination)):
            label.setText(name)
            label.setAccessibleDescription(name)
        with QSignalBlocker(self.group_picker):
            self.group_picker.setCurrentIndex(group if group is not None else -1)
        self.group_picker.setEnabled(origin != '—')
        self.swap_button.setEnabled(origin != '—' or destination != '—')

    def show_context(self, context, title, *, editable_group=False):
        self.title.setText(title)
        self.endpoints.setVisible(context in ('manual', 'transit', 'saved_route'))
        manual = context == 'manual' or editable_group
        self.group_controls.setVisible(manual)
        self.swap_button.setVisible(manual)
        self.departure_picker.setVisible(manual)
        self.departure_display.setVisible(context in ('transit', 'saved_route') and not manual)
        self.transit_summary.setVisible(context == 'transit')
        self.resident_rows.setVisible(context == 'residents')
        self.stack.setCurrentWidget({'manual': self.manual_rows, 'od': self.destination_rows,
                                     'residents': self.resident_result, 'saved_route': self.resident_result,
                                     'transit': self.itinerary}[context])

    def show_saved_route(self, route, origin, destination, entry):
        self.set_endpoints(origin, destination, entry.group)
        self.departure_display.setText(_resident_time(entry.departure_ticks) or '—')
        self.show_context('saved_route', TRAVEL_MODES.get(route.mode, ''))

    def show_itinerary(self, route, origin, destination, group, entries, *, editable_group, saved_departure_ticks=None):
        departure = self.departure_picker.ticks if editable_group else saved_departure_ticks
        chain = tuple((entry.line, entry.color) if entry.step.kind == 'ride' else None for entry in entries
                      if entry.step.kind == 'ride' or entry.step.paths)
        self.transit_summary.set_summary(_summary_for(route, departure, lines=chain))
        self.departure_display.setText(_resident_time(saved_departure_ticks) or '—')
        self.set_endpoints(origin, destination, group)
        self.show_context('transit', TRAVEL_MODES['public'], editable_group=editable_group)
        self.itinerary.set_itinerary(origin, destination, entries, show_chain=False)

    def set_loading(self, active):
        if active:
            self.progress.start()
        else:
            self.progress.stop()
        self.progress.setVisible(active)

    def set_state(self, text=''):
        self.state_label.setText(text)
        self.state_label.setVisible(bool(text))

    def show_routes(self, routes, *, line_labels=None, line_colors=None):
        self.manual_rows.clear()
        routes = tuple(route for route in routes if route.status != 'unreachable')
        labels = line_labels or {}
        colors = line_colors or {}
        default = None
        for mode in TRAVEL_MODES:
            options = [route for route in routes if route.mode == mode]
            if mode != 'public' or not options:
                for route in options:
                    self._add_route(route, labels, colors)
                continue
            options.sort(key=_public_priority_order)
            route = options.pop(0)
            item = self._add_route(route, labels, colors)
            if route.status == 'ok':
                default = route
                self.manual_rows.setCurrentItem(item)
            if options:
                self._add_route_options(options, labels, colors)
        return default

    def _add_route(self, route, labels, colors):
        name = TRAVEL_MODES[route.mode]
        lines = (tuple((labels.get(step.line_id) or '—', colors.get(step.line_id, tokens.ACCENT))
                       if step.kind == 'ride' else None for step in getattr(route, 'steps', ())
                       if step.kind == 'ride' or step.paths) if route.mode == 'public' else ())
        summary = _summary_for(route, self.departure_picker.ticks, mode=name, lines=lines)
        return _add_row(self.manual_rows, name, summary.value, summary.detail, route, summary=summary)

    def _add_route_options(self, routes, labels, colors):
        button = _style_control(TransparentPushButton(f'其他方案（{len(routes)}）', icon=FluentIcon.CHEVRON_RIGHT))
        button.setCheckable(True)
        toggle = QListWidgetItem()
        toggle.setFlags(Qt.ItemFlag.ItemIsEnabled)
        toggle.setSizeHint(QSize(0, button.sizeHint().height() + 4))
        self.manual_rows.addItem(toggle)
        self.manual_rows.setItemWidget(toggle, button)
        items = tuple(self._add_route(route, labels, colors) for route in routes)

        def set_expanded(expanded):
            for item in items:
                item.setHidden(not expanded)
            button.setIcon(FluentIcon.CHEVRON_DOWN_MED if expanded else FluentIcon.CHEVRON_RIGHT)

        set_expanded(False)
        button.toggled.connect(set_expanded)

    def show_destinations(self, destinations, names):
        self.destination_rows.clear()
        for identity, records in destinations.items():
            _add_row(self.destination_rows, names.get(identity, f'#{identity}'), f'{len(records)} 人次', '', identity)

    def show_residents(self, entries):
        self.resident_rows.clear()
        for record in entries:
            group = GROUP_LABELS[SOCIAL_GROUPS[record.group]] if 0 <= record.group < len(SOCIAL_GROUPS) else ''
            title = f'{group} #{record.citizen_id}'.strip()
            _add_row(self.resident_rows, title, TRAVEL_MODES.get(record.mode, '—'),
                     _resident_time(record.departure_ticks), record)
        self.show_resident_route(None)

    def show_resident_route(self, route):
        current = self.resident_rows.currentItem()
        entry = current.data(_PAYLOAD) if current is not None else None
        summary = (_summary_for(route, getattr(entry, 'departure_ticks', None),
                                mode=TRAVEL_MODES.get(route.mode, '')) if route is not None else None)
        self.resident_summary.set_summary(summary)
        self.resident_summary.setVisible(summary is not None)
