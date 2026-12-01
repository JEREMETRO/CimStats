from dataclasses import dataclass, replace
from threading import Event
from types import SimpleNamespace

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSettings, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from map_model import GroupCount, MapBuilding, MapRoute, MapSnapshot, MapStop
from map_page import MapPage
from map_planning import PlanningRoute, PlanningStep
from map_planning_badges import planning_badge_width
from map_planning_labels import JourneyStop, PlanningLabels


@dataclass(frozen=True)
class ResidentTrip:
    citizen_id: int
    origin_id: int = 1
    destination_id: int = 2
    mode: str = 'walk'
    group: int = 0
    departure_ticks: int = 0
    has_saved_path: bool = True


@dataclass(frozen=True)
class Route:
    mode: str
    status: str = 'ok'
    reason: str | None = None
    distance_km: float = 1.25
    impedance: float = 75.0
    transfers: int | None = None
    paths: tuple = (((0.0, 0.0, 0.0), (8.0, 0.0, 13.0)),)
    distance_scope: str = 'trip'
    ride_distance_km: float | None = None
    walk_distance_km: float | None = None


class Source:
    def __init__(self, path, **options):
        self.paths = ((path, options),)
        self.ready = Event()
        self.od_started = Event()
        self.od_release = Event()
        self.od_release.set()
        self.calls = []
        self.routes = (Route('walk'), Route('public', transfers=0, ride_distance_km=1.13, walk_distance_km=0.12),
                       Route('car'))

    def plan(self, start, end, *, cancelled, **options):
        self.calls.append(('plan', start, end, options['group']))
        return self.routes

    def warmup(self, *, cancelled):
        self.calls.append(('warmup',))

    def building_od(self, start, *, cancelled):
        self.calls.append(('od', start))
        self.od_started.set()
        self.od_release.wait(2)
        return ResidentTrip(3), ResidentTrip(4)

    def resident_route(self, record, *, cancelled):
        self.calls.append(('resident', record.citizen_id))
        return Route(record.mode)

    def close(self):
        self.ready.set()


def _until(check):
    for _ in range(200):
        if check():
            return
        QTest.qWait(10)
    assert check()


def test_building_menu_drives_planning_overlay_and_preserves_resident_records(tmp_path):
    app = QApplication.instance() or QApplication([])
    page = MapPage(QSettings(str(tmp_path / 'map.ini'), QSettings.Format.IniFormat))
    sources = []

    def open_source(*args, **kwargs):
        source = Source(*args, **kwargs)
        sources.append(source)
        return source

    page.planning.set_source_factory(open_source)
    start = MapBuilding(1, 'start', '起点楼', (0, 0, 0),
                        combined_groups=(GroupCount('BlueCollar', 2), GroupCount('WhiteCollar', 5)))
    end = MapBuilding(2, 'end', '终点楼', (8, 0, 13))
    saved = tmp_path / 'city.save'
    saved.touch()
    snapshot = MapSnapshot(buildings=(start, end), stops=(MapStop(10, '市民广场', (1, 0, 3), True),
                                                         MapStop(11, '中央车站', (7, 0, 12), True)),
                           routes=(MapRoute(3, '45', 45, 'company', '公司', 'bus', (10, 11), ()),
                                   MapRoute(4, '102', 102, 'company', '公司', 'bus', (10, 11), ())))
    page._prefetch_snapshot = snapshot
    page._prefetch_path = saved
    page.set_session({'save_path': str(saved), 'save_key': 'city'})
    page.set_preset('planning')
    page.resize(960, 680)
    page.show()
    app.processEvents()
    panel = page.planning_panel
    center = page.canvas.mapToGlobal(QPoint(50, 50))

    assert page.show_building(end.id, center)
    panel.building_menu.planning_actions['destination'].click()
    assert page.show_building(start.id, center)
    panel.building_menu.planning_actions['origin'].click()
    trips = panel.trip_planning
    _until(lambda: trips.manual_rows.count() == 3)
    assert '乘车 1.13 km，步行 0.12 km' in trips.manual_rows.item(1).data(Qt.ItemDataRole.AccessibleTextRole)

    before = (page.canvas.snapshot, page.canvas.center, page.canvas.zoom, page.canvas.geometry(),
              page.canvas._revision)
    trips.manual_rows.itemClicked.emit(trips.manual_rows.item(1))
    assert page.planning.overlay.route.mode == 'public'
    assert before == (page.canvas.snapshot, page.canvas.center, page.canvas.zoom, page.canvas.geometry(),
                      page.canvas._revision)
    assert page.show_building(start.id, center)
    panel.building_menu.planning_actions['od'].click()
    assert page.planning.overlay.route is None
    _until(lambda: trips.destination_rows.count() == 1)
    trips.destination_rows.itemClicked.emit(trips.destination_rows.item(0))
    assert trips.resident_rows.count() == 2
    _until(lambda: page.planning.overlay.route is not None)
    assert page.planning._context == 'saved_route'
    assert trips.resident_rows.isHidden()
    trips.back_button.click()
    trips.resident_rows.itemClicked.emit(trips.resident_rows.item(1))
    _until(lambda: page.planning.overlay.route is not None)
    assert sources[0].calls == [('warmup',), ('plan', 1, 2, 1), ('od', 1), ('resident', 3), ('resident', 4)]
    trips.back_button.click()
    trips.back_button.click()
    trips.back_button.click()
    assert trips.manual_rows.count() == 3
    assert trips.origin_label.text() == '起点楼'
    assert trips.destination_label.text() == '终点楼'
    assert not trips.origin_label.toolTip() and not trips.destination_label.toolTip()
    trips.set_save_departure_ticks(635071520610000000)
    assert not trips.departure_picker.calendar.toolTip()
    assert page.planning.overlay.route is None

    source = sources[0]
    walk = PlanningStep(('walk', 0), 'walk', 1, 10, 'building', 'stop', 0.05,
                        (((0, 0, 0), (1, 0, 3)),), travel_time_ticks=610_000_000)
    ride = PlanningStep(('ride', 1), 'ride', 10, 11, 'stop', 'stop', 1.25,
                        (((1, 0, 3), (7, 0, 12)),), line_id=3, board_stop_id=10, alight_stop_id=11,
                        travel_time_ticks=15_591_000_000, waiting_time_ticks=0)
    transit = PlanningRoute('public', 'ok', None, 1.3, 75, 0, walk.paths + ride.paths,
                            ride_distance_km=1.25, walk_distance_km=0.05, steps=(walk, ride),
                            travel_time_ticks=16_201_000_000, choice_weight=1, pool_probability=0.25,
                            candidate_count=7)
    alternative_ride = replace(ride, line_id=4, distance_km=1.1,
                               paths=(((1, 0, 3), (2, 0, 11), (7, 0, 12)),),
                               travel_time_ticks=10_190_000_000, waiting_time_ticks=1_210_000_000)
    alternative = replace(transit, distance_km=1.15, ride_distance_km=1.1, impedance=60,
                          paths=walk.paths + alternative_ride.paths, steps=(walk, alternative_ride),
                          travel_time_ticks=12_010_000_000, choice_weight=0.5, pool_probability=0.125)
    source.routes = (Route('walk'), transit, Route('car'), alternative)
    source.od_started.clear()
    source.od_release.clear()
    assert page.show_building(start.id, center)
    panel.building_menu.planning_actions['od'].click()
    assert source.od_started.wait(2)
    assert page.show_building(end.id, center)
    panel.building_menu.planning_actions['destination'].click()
    trips.group_picker.setCurrentIndex(2)
    source.od_release.set()
    _until(lambda: trips.manual_rows.count() >= 4)
    assert trips.stack.currentWidget() is trips.manual_rows
    assert trips.destination_rows.count() == 0
    assert source.calls[-2:] == [('od', 1), ('plan', 1, 2, 2)]

    higher_weight = trips.manual_rows.item(1)
    fastest = trips.manual_rows.item(3)
    assert '45路' in higher_weight.data(Qt.ItemDataRole.AccessibleTextRole)
    assert '28分' in higher_weight.data(Qt.ItemDataRole.AccessibleTextRole)
    assert '候选占比 25%' in higher_weight.data(Qt.ItemDataRole.AccessibleTextRole)
    assert trips.manual_rows.currentItem() is higher_weight
    assert page.planning.overlay.route is transit
    options_button = trips.manual_rows.itemWidget(trips.manual_rows.item(2))
    assert fastest.isHidden()
    assert '其他方案' in options_button.text()
    QTest.mouseClick(options_button, Qt.MouseButton.LeftButton)
    assert not fastest.isHidden()
    assert page.planning.overlay.route is transit
    assert '102路' in fastest.data(Qt.ItemDataRole.AccessibleTextRole)
    assert '21分' in fastest.data(Qt.ItemDataRole.AccessibleTextRole)
    assert '候选占比 12.5%' in fastest.data(Qt.ItemDataRole.AccessibleTextRole)
    assert not fastest.toolTip() and not higher_weight.toolTip()
    assert '全部 7 条合格候选' in higher_weight.data(Qt.ItemDataRole.AccessibleDescriptionRole)
    QTest.mouseClick(trips.manual_rows.viewport(), Qt.MouseButton.LeftButton,
                     pos=trips.manual_rows.visualItemRect(higher_weight).center())
    assert page.planning.overlay.route is transit
    assert trips.stack.currentWidget() is trips.itinerary
    labels = [trips.itinerary.item(i).text() for i in range(trips.itinerary.count())]
    assert any('步行 50 米，2分' in text for text in labels)
    assert any('上车 市民广场' in text and '下车 中央车站' in text for text in labels)
    assert any('等车 0分，乘车 26分' in text for text in labels)
    assert not trips.transit_summary.toolTip()
    assert all(not trips.itinerary.item(i).toolTip() for i in range(trips.itinerary.count()))
    page.canvas.center = (5000, 5000)
    page.canvas.zoom = 1.
    page.canvas._changed()
    view_before = page.canvas.center, page.canvas.zoom, page.canvas._revision
    trips.itinerary.itemClicked.emit(trips.itinerary.item(1))
    assert page.planning.overlay.step is walk
    assert page.canvas.center != view_before[0]
    assert (page.canvas.zoom, page.canvas._revision) == view_before[1:]
    visible_view = page.canvas.center, page.canvas.zoom
    trips.itinerary.itemClicked.emit(trips.itinerary.item(2))
    assert page.planning.overlay.step is ride
    assert (page.canvas.center, page.canvas.zoom) == visible_view
    trips.back_button.click()
    assert trips.stack.currentWidget() is trips.manual_rows
    assert page.planning.overlay.step is None
    assert not higher_weight.isHidden()
    assert trips.manual_rows.currentItem() is higher_weight
    QTest.mouseClick(trips.manual_rows.viewport(), Qt.MouseButton.LeftButton,
                     pos=trips.manual_rows.visualItemRect(fastest).center())
    assert trips.stack.currentWidget() is trips.itinerary
    assert page.planning.overlay.route is alternative
    assert '候选占比 12.5%' in trips.transit_summary.accessibleName()
    assert '21分' in trips.transit_summary.accessibleName()
    assert '等车 3分，乘车 17分' in trips.itinerary.item(2).text()
    trips.itinerary.itemClicked.emit(trips.itinerary.item(2))
    assert page.planning.overlay.step is alternative_ride
    trips.back_button.click()
    assert trips.stack.currentWidget() is trips.manual_rows
    assert not higher_weight.isHidden()
    QTest.mouseClick(options_button, Qt.MouseButton.LeftButton)
    assert fastest.isHidden()

    departure_before = trips.departure_picker.ticks
    trips.swap_button.click()
    _until(lambda: source.calls[-1] == ('plan', 2, 1, 2))
    assert trips.origin_label.text() == '终点楼'
    assert trips.destination_label.text() == '起点楼'
    assert trips.departure_picker.ticks == departure_before

    page.cancel_prefetch()
    assert not trips.isVisible()
    assert page.planning.overlay.route is None
    assert sources[0].ready.wait(2)
    page.close()


def test_small_scale_transfer_label_slides_into_a_nearby_gap():
    app = QApplication.instance() or QApplication([])
    canvas = SimpleNamespace(rect=lambda: QRect(0, 0, 380, 260), zoom=.1,
                             world_to_screen=lambda position: QPointF(position[0], position[2]))
    stop = JourneyStop(10, '换乘站', (145, 0, 117), '换乘')
    x, _, y = stop.position
    width = planning_badge_width(stop.name, stop.role)
    left, right = x - width * .75 - 5, x + width * .25 + 5
    exclusions = (QRectF(4, y - 41, left - 4, 34), QRectF(right, y - 41, 376 - right, 34),
                  QRectF(4, y + 7, 372, 34))
    ride = SimpleNamespace(step=SimpleNamespace(identity=1), stops=(stop,), line='8路', color='#0C59A5')
    paths = ((QPointF(20, y), QPointF(350, y)),)
    labels = PlanningLabels(canvas, (), ((ride, paths),), None, exclusions)

    rect = next(rect for rect, text, *_ in labels.labels if text == stop.name)
    assert rect.left() <= x <= rect.right()
    assert 6 <= y - rect.bottom() <= 16
    assert not any(rect.intersects(block) for block in exclusions)
    assert not labels.ride_clearance.intersects(rect)
    assert any(text == '8路' for _, text, *_ in labels.labels)

    ordinary_stop = JourneyStop(11, '中途站', (290, 0, 117))
    ride.stops = (stop, ordinary_stop)
    canvas.zoom = .3
    labels = PlanningLabels(canvas, (), ((ride, paths),), None, ())
    assert all(text != ordinary_stop.name for _, text, *_ in labels.labels)
    assert any(point == QPointF(290, 117) for point, *_ in labels.dots)


def test_route_summary_uses_shared_badges_and_hides_unreachable_options():
    from map_trip_planning import TripPlanningView, _SUMMARY, _summary_for
    app = QApplication.instance() or QApplication([])
    view = TripPlanningView()
    step = PlanningStep(('ride', 1), 'ride', 10, 11, 'stop', 'stop', 1.25, (), line_id=24)
    direct = PlanningRoute('public', 'ok', None, 1.25, 75, 0, (), ride_distance_km=1.25,
                           steps=(step,), travel_time_ticks=600_000_000, pool_probability=.7)
    transfer = replace(direct, transfers=1, pool_probability=.3)
    unreachable = replace(direct, mode='walk', status='unreachable')
    view.set_endpoints('棒球场', '高中', 0)
    view.show_context('manual', '规划')
    selected = view.show_routes((unreachable, transfer, direct), line_labels={24: '24路'},
                                line_colors={24: '#1976D2'})
    view.resize(360, 680)
    view.show()
    app.processEvents()
    assert selected is direct
    assert view.manual_rows.count() == 3
    first = view.manual_rows.item(0).data(_SUMMARY)
    second = view.manual_rows.item(2).data(_SUMMARY)
    assert first.transfers == '直达' and second.transfers == '换乘1次'
    assert first.lines == (('24路', '#1976D2'),)
    assert '候选占比 70%' in first.detail and '换乘次数' not in first.detail
    assert '·' not in first.accessible_text()
    assert view.group_picker.mapTo(view, QPoint()).x() == view.departure_picker.calendar.mapTo(view, QPoint()).x()
    assert view.back_button.y() >= 12
    saved_walk = replace(direct, mode='walk', distance_scope='unavailable', distance_km=None,
                         impedance=None, transfers=None, travel_time_ticks=None, arrival_ticks=None)
    saved_summary = _summary_for(saved_walk, mode='步行')
    assert (saved_summary.duration, saved_summary.arrival, saved_summary.value, saved_summary.detail) == ('', '', '', '')
    saved_transit = _summary_for(replace(direct, distance_scope='ride'))
    assert saved_transit.duration == saved_transit.arrival == ''
    assert saved_transit.value == '乘车 1.25 km'
    view.close()
