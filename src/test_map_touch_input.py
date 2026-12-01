"""Map and route-list gestures delivered through Qt's touchscreen event path."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QInputDevice, QNativeGestureEvent, QTouchEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem

from map_canvas import MapCanvas
from map_model import MapBuilding, MapSnapshot
from map_preset_panels import _RouteList
from stats_style import initialize_theme


@pytest.fixture
def touch():
    app = QApplication.instance() or QApplication([])
    initialize_theme(app)
    yield app, QTest.createTouchDevice(QInputDevice.DeviceType.TouchScreen)
    app.processEvents()


def test_map_pinch_keeps_world_anchor_and_pans_with_centroid(touch):
    app, device = touch
    canvas = MapCanvas(); canvas.resize(400, 300); canvas.show(); app.processEvents()
    seen = []; canvas.view_changed.connect(lambda *view: seen.append(view))
    events = QTest.touchEvent(canvas.window(), device, False)
    try:
        events.press(0, QPoint(100, 100), canvas).commit()
        events.stationary(0).press(1, QPoint(200, 100), canvas).commit()
        assert canvas.zoom == 1 and canvas.center == (0., 0.)
        # Twice the spacing, with the centroid also moving 20 right / 30 down.
        events.move(0, QPoint(70, 130), canvas).move(1, QPoint(270, 130), canvas).commit()
        assert canvas.zoom == pytest.approx(2)
        assert canvas.center == pytest.approx((-35., 40.))
        events.release(0, QPoint(70, 130), canvas).release(1, QPoint(270, 130), canvas).commit()
        assert len(seen) == 1
    finally:
        canvas.close()


def test_pinch_on_complete_map_surface_handles_touch_and_native_zoom(touch):
    from map_page import _MapSurface

    app, touchscreen = touch
    canvas = MapCanvas()
    surface = _MapSurface(canvas)
    surface.resize(500, 340); surface.show(); app.processEvents()
    events = QTest.touchEvent(surface.window(), touchscreen, False)
    try:
        events.press(0, QPoint(150, 160), canvas).press(1, QPoint(250, 160), canvas).commit()
        events.move(0, QPoint(100, 160), canvas).move(1, QPoint(300, 160), canvas).commit()
        events.release(0, QPoint(100, 160), canvas).release(1, QPoint(300, 160), canvas).commit()
        assert canvas.zoom == pytest.approx(2.)

        pos = QPointF(206.25, 158.5)
        anchor = canvas.screen_to_world(pos)
        touchpad = QTest.createTouchDevice(QInputDevice.DeviceType.TouchPad)
        event = QNativeGestureEvent(Qt.NativeGestureType.ZoomNativeGesture, touchpad, 2,
                                    pos, canvas.mapTo(surface, pos), canvas.mapToGlobal(pos),
                                    .25, QPointF())
        QApplication.sendEvent(canvas, event)
        assert event.isAccepted() and canvas.zoom == pytest.approx(2.5)
        assert canvas.screen_to_world(pos) == pytest.approx(anchor)
    finally:
        surface.close()


@pytest.mark.parametrize('checked', [False, True])
def test_route_list_swipe_does_not_activate_or_select_release_row(touch, checked):
    app, device = touch
    panel = _RouteList(checked=checked, persistent=True)
    panel.set_routes([dict(id=i, name=str(i), mode='bus', selectable=i != 0) for i in range(80)], set())
    panel.resize(320, 340); panel.show(); app.processEvents()
    view = panel.line_list.viewport()
    panel.line_list.setCurrentRow(-1)
    activated, changed = [], []
    panel.activated.connect(activated.append); panel.changed.connect(changed.append)
    events = QTest.touchEvent(view.window(), device, False)
    try:
        events.press(0, QPoint(80, 170), view).commit()
        events.move(0, QPoint(80, 70), view).commit()
        events.release(0, QPoint(80, 70), view).commit()
        assert panel.line_list.verticalScrollBar().value() > 0
        assert panel.line_list.currentRow() == -1
        assert activated == changed == []
        item = panel.line_list.itemAt(QPoint(80, 70)); identity = item.data(Qt.ItemDataRole.UserRole)
        events.press(0, QPoint(80, 70), view).commit()
        events.release(0, QPoint(80, 70), view).commit()
        if checked:
            assert changed == []
            option = QStyleOptionViewItem(); option.initFrom(panel.line_list)
            panel.line_list.itemDelegate().initStyleOption(option, panel.line_list.indexFromItem(item))
            option.rect = panel.line_list.visualItemRect(item)
            indicator = panel.line_list.style().subElementRect(
                QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, panel.line_list).center()
            events.press(0, indicator, view).commit(); events.release(0, indicator, view).commit()
            QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=indicator)
            assert changed == [{identity}, set()]
            assert item.checkState() == Qt.CheckState.Unchecked
            panel.line_list.setCurrentItem(item)
            QTest.keyClick(panel.line_list, Qt.Key.Key_Space)
            assert changed[-1] == {identity}
            panel.set_selection(set())
            assert panel.line_list.item(0).data(Qt.ItemDataRole.CheckStateRole) is None
        else:
            assert activated == [identity]
    finally:
        panel.close()


def test_planning_swipe_can_continue_into_outer_scroll_area_at_list_end(touch):
    from map_preset_panels import PlanningPanel

    app, device = touch
    panel = PlanningPanel(); panel.resize(320, 420)
    panel.set_options({'building_classes': [dict(id=key, name=key) for key in ('Worker', 'Student')]})
    panel.set_routes([dict(id=i, name=str(i), mode='bus', selectable=True) for i in range(80)], {0})
    panel.show(); app.processEvents()
    list_bar = panel.line_list.verticalScrollBar(); outer_bar = panel.verticalScrollBar()
    list_bar.setValue(list_bar.maximum() - 3)
    view = panel.line_list.viewport(); app.processEvents()
    start = QPoint(80, view.visibleRegion().boundingRect().bottom() - 9)
    end = start - QPoint(0, 35)
    try:
        assert view.visibleRegion().contains(end) and outer_bar.maximum() >= 32
        # The list moves inside the panel once the outer scrollbar moves.
        end_in_panel = view.mapTo(panel, end)
        events = QTest.touchEvent(panel, device, False)
        events.press(0, view.mapTo(panel, start), panel).commit()
        events.move(0, end_in_panel, panel).commit()
        events.release(0, end_in_panel, panel).commit()
        assert list_bar.value() == list_bar.maximum()
        assert outer_bar.value() == 32
        assert panel.state()['selected_ids'] == {0}
        outer_bar.setValue(0)
        box = panel.class_grid.buttons['Worker']
        indicator = QPoint(10, box.height() // 2)
        events.press(0, indicator, box).commit(); events.release(0, indicator, box).commit()
        assert panel.state()['building_classes'] == {'Student'}
    finally:
        panel.close()


@pytest.fixture
def map_canvas(touch):
    app, device = touch
    canvas = MapCanvas(); canvas.resize(400, 300)
    canvas.set_snapshot(MapSnapshot(buildings=(MapBuilding(
        7, 'house', 'test footprint', (0., 0., 0.),
        ((-100., 0., -100.), (100., 0., -100.), (100., 0., 100.), (-100., 0., 100.))),),
        bounds=(-100., -100., 100., 100.)))
    canvas.show(); app.processEvents()
    if expected := os.environ.get('CIM2_TEST_EXPECTED_DPR'):
        assert canvas.devicePixelRatioF() == pytest.approx(float(expected))
    canvas.center = (0., 0.); canvas.zoom = 1.
    yield canvas, QTest.touchEvent(canvas.window(), device, False)
    canvas.close()


@pytest.mark.parametrize('release_only', [False, True])
def test_map_single_finger_drag_then_tap_preserves_hit_testing(map_canvas, release_only):
    canvas, events = map_canvas
    clicked = []; canvas.buildingClicked.connect(lambda identity, _: clicked.append(identity))
    events.press(0, QPoint(200, 150), canvas).commit()
    if not release_only:
        events.move(0, QPoint(203, 150), canvas).commit()
        assert canvas.center == (0., 0.)
        events.move(0, QPoint(240, 180), canvas).commit()
    events.release(0, QPoint(260, 190), canvas).commit()
    assert canvas.center == pytest.approx((-60., 40.))
    assert clicked == []
    events.press(0, QPoint(200, 150), canvas).commit()
    events.release(0, QPoint(200, 150), canvas).commit()
    assert clicked == [7]
    QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(200, 150))
    assert clicked == [7, 7]


@pytest.mark.parametrize('lift_first', [0, 1])
def test_pinch_finger_join_and_leave_preserves_navigation_without_click(map_canvas, lift_first):
    canvas, events = map_canvas
    clicked = []; canvas.buildingClicked.connect(lambda *args: clicked.append(args))
    events.press(0, QPoint(100, 100), canvas).commit()
    events.move(0, QPoint(120, 110), canvas).commit()
    assert canvas.center == pytest.approx((-20., 10.))
    events.stationary(0).press(1, QPoint(220, 110), canvas).commit()
    assert canvas.center == pytest.approx((-20., 10.))
    events.move(0, QPoint(70, 110), canvas).move(1, QPoint(270, 110), canvas).commit()
    assert canvas.zoom == pytest.approx(2)
    assert canvas.center == pytest.approx((-35., 30.))
    points = [QPoint(70, 110), QPoint(270, 110)]
    remaining = 1 - lift_first
    events.release(lift_first, points[lift_first], canvas).stationary(remaining).commit()
    assert canvas.center == pytest.approx((-35., 30.))
    point = points[remaining] + QPoint(20, 10)
    events.move(remaining, point, canvas).commit()
    events.release(remaining, point, canvas).commit()
    assert canvas.center == pytest.approx((-45., 35.))
    assert clicked == []


@pytest.mark.parametrize('interruption', ['cancel', 'hide', 'deactivate'])
def test_map_pinch_interruption_releases_state_and_next_tap_works(touch, map_canvas, interruption):
    app, device = touch
    canvas, events = map_canvas
    clicked = []; canvas.buildingClicked.connect(lambda identity, _: clicked.append(identity))
    events.press(0, QPoint(150, 150), canvas).press(1, QPoint(250, 150), canvas).commit()
    events.move(0, QPoint(130, 150), canvas).move(1, QPoint(270, 150), canvas).commit()
    if interruption == 'cancel':
        QApplication.sendEvent(canvas, QTouchEvent(QEvent.Type.TouchCancel, device))
    elif interruption == 'hide':
        canvas.hide()
    else:
        QApplication.sendEvent(canvas, QEvent(QEvent.Type.WindowDeactivate))
    after = canvas.center, canvas.zoom
    events.release(0, QPoint(100, 150), canvas).release(1, QPoint(300, 150), canvas).commit()
    assert (canvas.center, canvas.zoom) == after and clicked == []
    assert app._cimstats_touch_input._mode == 'idle'
    assert canvas.cursor().shape() == Qt.CursorShape.OpenHandCursor
    canvas.show(); app.processEvents()
    events.press(0, QPoint(200, 150), canvas).commit()
    events.release(0, QPoint(200, 150), canvas).commit()
    assert clicked == [7]


@pytest.mark.parametrize('start_zoom,expected', [(75., 100.), (.00015, .0001)])
def test_map_pinch_uses_shared_zoom_limits(map_canvas, start_zoom, expected):
    canvas, events = map_canvas
    canvas.zoom = start_zoom
    events.press(0, QPoint(150, 150), canvas).press(1, QPoint(250, 150), canvas).commit()
    left, right = (100, 300) if expected == 100. else (180, 220)
    events.move(0, QPoint(left, 150), canvas).move(1, QPoint(right, 150), canvas).commit()
    events.release(0, QPoint(left, 150), canvas).release(1, QPoint(right, 150), canvas).commit()
    assert canvas.zoom == pytest.approx(expected)
    assert canvas.center == pytest.approx((0., 0.), abs=1e-8)


def test_map_touch_under_transparent_render_child_uses_canvas(touch, map_canvas):
    from PySide6.QtWidgets import QWidget
    app, _ = touch
    canvas, events = map_canvas
    child = QWidget(canvas)
    child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    child.setGeometry(canvas.rect()); child.show(); app.processEvents()
    assert not child.testAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents)
    events.press(0, QPoint(150, 150), canvas).press(1, QPoint(250, 150), canvas).commit()
    events.move(0, QPoint(100, 150), canvas).move(1, QPoint(300, 150), canvas).commit()
    events.release(0, QPoint(100, 150), canvas).release(1, QPoint(300, 150), canvas).commit()
    assert canvas.zoom == pytest.approx(2)


def test_map_interactive_child_swipe_does_not_navigate_or_click(touch, map_canvas):
    from PySide6.QtWidgets import QPushButton
    app, device = touch
    canvas, _ = map_canvas
    button = QPushButton('map action', canvas)
    button.setGeometry(30, 30, 150, 70); button.show(); app.processEvents()
    clicked = []; button.clicked.connect(lambda: clicked.append(True))
    events = QTest.touchEvent(button.window(), device, False)
    events.press(0, QPoint(40, 40), button).commit()
    events.move(0, QPoint(90, 40), button).commit()
    events.release(0, QPoint(90, 40), button).commit()
    assert canvas.center == (0., 0.) and canvas.zoom == 1.
    assert clicked == []
    events.press(0, QPoint(40, 40), button).commit()
    events.release(0, QPoint(40, 40), button).commit()
    assert clicked == [True]
