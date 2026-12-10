"""Opt-in local GUI acceptance using the actual application and real sessions.

Normal startup never imports this module. Outputs and settings are isolated;
the delivered executable exercises its own startup and parser dispatch.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import traceback


def _resize_for_workarea(window, width, height):
    from PySide6.QtCore import QSize
    from window_workarea import fit_window_to_workarea
    window._smoke_requested_size = [width, height]
    fit_window_to_workarea(window, requested_size=QSize(width, height))


def _window_workarea_evidence(widget):
    from PySide6.QtCore import QPoint, QRect
    window = widget.window()
    screen = window.screen()
    available, full, frame = screen.availableGeometry(), screen.geometry(), window.frameGeometry()
    def rectangle(rect):
        return [rect.x(), rect.y(), rect.width(), rect.height()]
    visible = QRect(window.mapToGlobal(QPoint(0, 0)), window.size()) if window.isMaximized() else frame
    inside = available.contains(visible)
    assert inside, ('window exceeds available workarea', rectangle(visible), rectangle(available))
    native = {}
    if hasattr(window,'_vector_surface_anchor'):
        import ctypes
        from ctypes import wintypes
        import win32con, win32gui
        handle = int(window.winId())
        style = win32gui.GetWindowLong(handle,win32con.GWL_STYLE)
        dwm = ctypes.windll.dwmapi.DwmGetWindowAttribute
        dwm.argtypes = [wintypes.HWND,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD]
        enabled = ctypes.c_int()
        result = dwm(handle,1,ctypes.byref(enabled),ctypes.sizeof(enabled))
        assert style&win32con.WS_CAPTION and style&win32con.WS_THICKFRAME, 'Native window border was lost'
        assert result==0 and enabled.value==1, 'DWM window decoration was lost'
        native = dict(native_handle=handle,native_style=hex(style),native_caption=True,
                      native_resize_border=True,dwm_nonclient_rendering=True)
    return dict(requested_size=getattr(window, '_smoke_requested_size', None),
                actual_window_size=[window.width(), window.height()],
                available_geometry=rectangle(available), screen_geometry=rectangle(full),
                frame_geometry=rectangle(frame), visible_geometry=rectangle(visible),
                within_available_geometry=inside,
                dpr=window.devicePixelRatioF(),**native)


def main(launcher: Path, argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--save', type=Path)
    source.add_argument('--job', type=Path)
    parser.add_argument('--tag', default='真实存档验收')
    parser.add_argument('--expected-dpr', type=float, required=True)
    parser.add_argument('--keep-open', action='store_true')
    parser.add_argument('--loading-profile-only', action='store_true')
    args = parser.parse_args(argv)
    if args.loading_profile_only and not args.save:
        parser.error('--loading-profile-only requires --save')
    original = args.save or args.job
    if not original.exists():
        parser.error('Save/session does not exist')
    if args.output.exists():
        parser.error('Use a new output directory')
    args.output.mkdir(parents=True)
    from startup_bootstrap import main as bootstrap_main

    def factory():
        from PySide6.QtCore import QSettings, QTimer
        import desktop_app
        settings = QSettings(str(args.output / 'prefs.ini'), QSettings.Format.IniFormat)
        desktop_app.QSettings = lambda *_args: settings
        desktop_app.JOBS = args.output / 'parsed-jobs'
        window = desktop_app.MainWindow()
        _resize_for_workarea(window, 960, 680)

        def begin():
            if window.property('startupHandoffPending'):
                QTimer.singleShot(30, begin)
                return
            try:
                if args.loading_profile_only:
                    from loading_profile import profile_loading
                    profile_loading(window, args)
                else:
                    _exercise(window, desktop_app, args)
                if args.keep_open:
                    _resize_for_workarea(window, 960, 680)
                    window.navigate(0)
                    window.show()
                    return
                code = 0
            except Exception:
                (args.output / 'failure.txt').write_text(traceback.format_exc(), encoding='utf-8')
                code = 1
            window.statistics_page.stop_workers()
            from PySide6.QtWidgets import QApplication
            def finish():
                if window.close():
                    QApplication.instance().exit(code)
                else:
                    QTimer.singleShot(30, finish)
            finish()

        QTimer.singleShot(0, begin)
        return window

    result = bootstrap_main(launcher, window_factory=factory, trace_path=args.output / 'startup.json')
    if result:
        return result
    if (args.output / 'failure.txt').is_file():
        return 1
    try:
        trace = json.loads((args.output / 'startup.json').read_text(encoding='utf-8'))
        names = [event['event'] for event in trace]
        assert 'helper_spawn_started' not in names
        assert names.index('logo_first_paint') < names.index('desktop_import_started') < names.index('window_first_paint')
        assert len({event['window_id'] for event in trace if 'window_id' in event}) == 1
    except Exception:
        (args.output / 'failure.txt').write_text(traceback.format_exc(), encoding='utf-8')
        return 1
    return 0



def _map_click(widget, settle):
    """Use the live widget's input path, including its enclosing scroll area."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    parent = widget.parentWidget()
    while parent is not None:
        if callable(getattr(parent, 'ensureWidgetVisible', None)):
            parent.ensureWidgetVisible(widget); settle(50); break
        parent = parent.parentWidget()
    assert widget.isVisible() and widget.isEnabled(), widget.accessibleName()
    QTest.mouseClick(widget, Qt.MouseButton.LeftButton)
    settle(50)


def _map_type(edit, text, settle):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    _map_click(edit, settle)
    QTest.keyClick(edit, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(edit, text)
    QTest.keyClick(edit, Qt.Key.Key_Return)
    settle(50)


def _map_choose(combo, value, settle):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    if combo.currentData() == value:
        return
    index = combo.findData(value); assert index >= 0
    _map_click(combo, settle); settle(300)
    menu = combo.dropMenu; assert menu is not None and menu.isVisible()
    view = menu.view
    item = next(view.item(i) for i in range(view.count())
                if view.item(i).text().strip() == combo.itemText(index))
    view.scrollToItem(item); settle(50)
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualItemRect(item).center())
    settle(50)
    assert combo.currentData() == value


def _map_stable(page, settle, wait_until):
    def ready():
        motion = getattr(page, 'motion', getattr(page, '_navigation_motion', None))
        return page.canvas.can_export() and not (motion is not None and motion.running)
    page.canvas.prepare_frame()
    wait_until(ready, 120)
    settle(300)
    assert ready(), 'map changed during stable capture delay'


def _map_vector_capture(canvas, output, name):
    """Record the native GL buffer separately from the composited UI image."""
    viewport = getattr(canvas, '_vector_viewport', None)
    if viewport is None:
        return None  # Offscreen/minimal Qt has no native OpenGL child.
    prepared = getattr(canvas, '_vector_prepared', None)
    vector_key = getattr(canvas, '_vector_key', None)
    assert prepared is not None and vector_key == canvas._revision, 'current vector geometry is not prepared'
    key, view = canvas._render_key(), (*canvas.center, canvas.zoom)
    assert (canvas._vector_presented_key, canvas._vector_presented_view) == (key, view), (
        'map capture has no current vector presentation', name)

    framebuffer = viewport.grabFramebuffer()
    fallback = bool(canvas._vector_gl_failed)
    valid = bool(viewport.isValid())
    framebuffer_path = None
    if not framebuffer.isNull():
        framebuffer_path = output / (name + '-vector-framebuffer.png')
        assert framebuffer.save(str(framebuffer_path))
    from PySide6.QtGui import QColor
    from map_canvas import MAP_BACKGROUND
    background = QColor(MAP_BACKGROUND)
    def map_pixels(image):
        xs = range(image.width() // 10, image.width() * 9 // 10,
                   max(1, image.width() // 100))
        ys = range(image.height() // 10, image.height() * 9 // 10,
                   max(1, image.height() // 100))
        near_background = ink = 0
        for y in ys:
            for x in xs:
                colour = image.pixelColor(x, y)
                difference = max(abs(a - b) for a, b in zip(colour.getRgb()[:3], background.getRgb()[:3]))
                near_background += difference <= 8
                ink += colour.alpha() > 0 and difference > 8
        # Close views can lie entirely inside an observed wide road. Its fill
        # is valid geometry; the ancestor/reference comparison still rejects
        # a wrong composition without requiring empty map background here.
        assert ink, ('map capture has no visible geometry', name, near_background, ink)
        return dict(background_samples=near_background, geometry_samples=ink)
    if not fallback:
        assert valid and canvas._vector_context_ready, 'OpenGL viewport was not initialized'
        assert framebuffer_path is not None, 'OpenGL viewport returned an empty framebuffer'
        assert framebuffer.width() > 0 and framebuffer.height() > 0
        # Exclude the scale and corner controls; a blank GL surface must not
        # pass merely because an older QWidget bitmap or UI overlay is present.
        pixels = map_pixels(framebuffer)
        assert canvas._frame_job is None, 'native vector presentation started a raster frame job'
    else:
        fallback_image = canvas.grab().toImage()
        assert not fallback_image.isNull(), 'vector CPU fallback returned an empty map image'
        pixels = map_pixels(fallback_image)

    renderer=getattr(viewport,'_gpu_renderer',None)
    retained={}
    if not fallback:
        assert renderer is not None and renderer.scene is not None, 'current map has no retained GPU scene'
        routes=getattr(renderer,'_routes_renderer',None)
        native=renderer._submitter is not None and (routes is None or routes._submitter is not None)
        if getattr(sys,'frozen',False):
            assert native, 'frozen map is missing its native submission component'
        retained=dict(retained_gpu=True,native_submission=native,
                      uploaded_bytes=renderer.uploaded_bytes,
                      base_vertex_buffer=renderer.vertex_buffer.bufferId(),
                      route_vertex_buffer=routes.vertex_buffer.bufferId() if routes else None,
                      direct_array_upload=renderer.direct_upload and (routes is None or routes.direct_upload))
    return dict(viewport_valid=valid, viewport_dpr=viewport.devicePixelRatioF(),
                framebuffer_dpr=framebuffer.devicePixelRatioF(),
                framebuffer_size=[framebuffer.width(), framebuffer.height()],
                framebuffer=str(framebuffer_path) if framebuffer_path else None,
                gl_fallback=fallback, vector_key=vector_key, vector_revision=canvas._revision,
                vector_presented_key=list(canvas._vector_presented_key),
                vector_prepared=True, current_vector_presentation=True, **pixels, **retained)


def _map_composition_mismatch(actual, expected):
    """Permit sample coverage changes at edges while rejecting background noise."""
    import numpy as np
    difference = np.max(np.abs(actual.astype(int)-expected.astype(int)), axis=2)
    padded = np.pad(expected.astype(int), ((1, 1), (1, 1), (0, 0)), mode='edge')
    edge = np.zeros(expected.shape[:2], dtype=bool)
    for dy in range(3):
        for dx in range(3):
            neighbour = padded[dy:dy+expected.shape[0], dx:dx+expected.shape[1]]
            edge |= np.max(np.abs(neighbour-expected.astype(int)), axis=2) > 2
    # Fractional DPR captures and framebuffer readback can resolve one of
    # four MSAA samples differently at an edge. Uniform regions stay strict.
    return (difference > 2) & ~((difference <= 64) & edge)


def _assert_map_composition(widget, captured, canvas):
    """Compare the original ancestor capture before any framebuffer readback."""
    viewport = getattr(canvas, '_vector_viewport', None)
    if viewport is None or canvas._vector_gl_failed:
        return None
    import numpy as np
    from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSizeF, Qt
    from PySide6.QtGui import QImage, QPainter
    from PySide6.QtWidgets import QWidget
    ratio = captured.devicePixelRatioF()
    origin = canvas.mapTo(widget, QPoint())
    crop = QRectF(QPointF(origin)*ratio, QSizeF(canvas.size())*ratio).toAlignedRect()
    width, height = crop.width(), crop.height()
    framebuffer = viewport.grabFramebuffer()
    assert framebuffer.size() == canvas.size()*ratio, 'vector frame has the wrong dimensions'
    # QWidget's non-backing-store capture draws the framebuffer into the
    # viewport's logical rectangle. A fractional origin or extent changes
    # which physical rows are sampled, so reproduce that exact projection.
    if framebuffer.format() == QImage.Format.Format_RGB32:
        framebuffer.reinterpretAsFormat(QImage.Format.Format_ARGB32_Premultiplied)
    projected = QImage(captured.size(), QImage.Format.Format_ARGB32_Premultiplied)
    projected.setDevicePixelRatio(ratio)
    projected.fill(Qt.GlobalColor.transparent)
    painter = QPainter(projected)
    try:
        painter.drawImage(QRect(origin, canvas.size()), framebuffer)
    finally:
        painter.end()
    def pixels(image):
        image = image.convertToFormat(QImage.Format.Format_RGBA8888)
        return np.frombuffer(image.bits(), np.uint8).reshape(
            image.height(), image.bytesPerLine()//4, 4)[:, :image.width()].copy()
    actual = pixels(captured.toImage().copy(crop))
    expected = pixels(projected.copy(crop))
    assert actual.shape == expected.shape, 'composited map has the wrong dimensions'
    mask = expected[:, :, 3] != 0
    # Search, zoom and loading controls are siblings deliberately over the map.
    for overlay in canvas.parentWidget().findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
        if overlay is canvas or not overlay.isVisible():
            continue
        bounds = QRectF(QPointF(overlay.mapTo(widget, QPoint()))*ratio,
                        QSizeF(overlay.size())*ratio).toAlignedRect()
        left, upper = bounds.x()-crop.x(), bounds.y()-crop.y()
        right, lower = left+bounds.width(), upper+bounds.height()
        if right <= 0 or lower <= 0 or left >= width or upper >= height:
            continue
        mask[max(0, upper-2):min(height, lower+2), max(0, left-2):min(width, right+2)] = False
    assert np.any(mask), 'no uncovered map pixels to verify'
    mismatch = _map_composition_mismatch(actual[:, :, :3], expected[:, :, :3])
    fraction = float(np.count_nonzero(mismatch & mask)/np.count_nonzero(mask))
    assert fraction < .001, ('composited map differs from its current vector frame', fraction)
    return dict(pixels_compared=int(np.count_nonzero(mask)), mismatch_fraction=fraction)


def _map_passenger_input_case(page, settle, wait_until, capture):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    _map_click(page.preset_pivot.items['network'], settle)
    _map_click(page.dock.tabs['filters'], settle)
    panel = page.panel_set
    _map_click(panel.reset_filters, settle)
    _map_stable(page, settle, wait_until)
    section = panel.filter_sections['passengers']
    if not section.is_expanded(): _map_click(section.toggle, settle)
    before = page.result; revision = page.canvas._revision
    editor = panel.passenger_editor
    _map_type(editor.min_edit, '5000', settle)
    _map_type(editor.max_edit, '15000', settle)
    typed = [editor.min_edit.text(), editor.max_edit.text()]
    positions = list(editor.axis.values())
    assert typed == ['5000', '15000'] and positions == [316, 548], (typed, positions)
    assert page.result is before and page.canvas._revision == revision
    assert panel.state()['passenger_min'] is None and panel.state()['passenger_max'] is None
    _map_stable(page, settle, wait_until); capture('map-native-passenger-typed')
    QTest.keyClick(editor.axis.handles[0], Qt.Key.Key_Right)
    settle(50)
    moved = editor.axis.values()[0]
    assert moved == 317 and editor.max_edit.text() == '15000'
    assert abs(float(editor.min_edit.text()) - 50000*(moved/1000)**2) < .01
    assert page.result is before and page.canvas._revision == revision
    slider_inputs = [editor.min_edit.text(), editor.max_edit.text()]
    _map_stable(page, settle, wait_until); capture('map-native-passenger-slider')
    _map_click(section.apply_button, settle)
    assert not section.is_expanded() and page.result is not before
    assert panel.state()['passenger_min'] == float(slider_inputs[0])
    assert panel.state()['passenger_max'] == 15000
    expected = {route.id for route in page.query.snapshot.routes
                if (value := page.query.stats.get(route.id)) is not None
                and value.passengers is not None and float(slider_inputs[0]) <= value.passengers <= 15000}
    assert {route.id for route in page.result.routes} == expected
    _map_stable(page, settle, wait_until); capture('map-native-passenger-confirmed')
    return dict(typed_inputs=typed, typed_positions=positions, slider_inputs=slider_inputs,
                draft_preserved_map=True, confirmed_collapsed=True,
                confirmed_route_ids=sorted(expected), summary=section.summary_label.text())


def _exercise_map_inputs(win, page, settle, wait_until, capture):
    """Frozen save/job smoke: actual Qt mouse/keyboard paths, no fake models."""
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem
    from unicodedata import normalize
    win.raise_(); win.activateWindow(); settle(300)
    canvas = page.canvas
    _map_stable(page, settle, wait_until)
    prepared = getattr(canvas, '_vector_prepared', None)
    vector_key = getattr(canvas, '_vector_key', None)
    assert prepared is not None and vector_key == canvas._revision
    def assert_reused_vector():
        assert canvas._vector_prepared is prepared and canvas._vector_key == vector_key, (
            'drag or zoom rebuilt immutable vector geometry')
        if getattr(canvas, '_vector_viewport', None) is not None and not canvas._vector_gl_failed:
            assert canvas._frame_job is None, 'native vector interaction started a raster frame job'
    center, zoom = canvas.center, canvas.zoom
    origin = QPoint(canvas.width()//2, canvas.height()//2)
    target = origin+QPoint(55,35)
    QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=origin)
    QTest.mouseMove(canvas, target, delay=30)
    QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=target)
    assert canvas.center != center
    assert_reused_vector()
    QApplication.sendEvent(canvas, QWheelEvent(QPointF(origin), QPointF(canvas.mapToGlobal(origin)),
        QPoint(), QPoint(0,120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.ScrollUpdate, False))
    assert canvas.zoom > zoom
    assert_reused_vector()
    _map_stable(page, settle, wait_until); capture('map-native-drag-zoom')
    navigation = dict(dragged=True, zoomed=True, center=list(canvas.center), zoom=canvas.zoom,
                      canvas_size=[canvas.width(),canvas.height()], window_size=[win.width(),win.height()],
                      vector_prepared_reused=True)

    _map_click(page.preset_pivot.items['single'], settle)
    _map_click(page.dock.tabs['lines'], settle)
    listing = page.single_list_panel; view = listing.route_list
    item = next(view.item(i) for i in range(view.count()) if view.item(i).flags() & Qt.ItemFlag.ItemIsEnabled)
    identity = item.data(Qt.ItemDataRole.UserRole)
    view.scrollToItem(item); settle(50)
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualItemRect(item).center())
    _map_stable(page, settle, wait_until)
    assert page.single_panel.state()['selected_route_id'] == identity
    assert page.surface.search_button.isVisible() and not page.surface.search.isVisible()
    native_window=win.window().windowHandle()
    assert native_window is not None
    QTest.mouseMove(native_window, canvas.mapTo(win.window(),QPoint(canvas.width()-30,canvas.height()-50)))
    settle(50)
    QTest.mouseMove(native_window,page.surface.search_button.mapTo(win.window(),page.surface.search_button.rect().center()))
    try:
        wait_until(lambda: page.surface.search.isVisible(), 5)
    except (RuntimeError,AssertionError):
        from PySide6.QtGui import QCursor
        point=page.surface.search_button.mapToGlobal(page.surface.search_button.rect().center())
        under=QApplication.widgetAt(QCursor.pos())
        raise AssertionError(dict(hover_failed=True,active=win.isActiveWindow(),
                                  cursor=[QCursor.pos().x(),QCursor.pos().y()],target=[point.x(),point.y()],
                                  under=type(under).__name__,under_is_target=under is page.surface.search_button,
                                  button_under_mouse=page.surface.search_button.underMouse())) from None
    _map_type(page.surface.search, '7', settle)
    expected = {row['id'] for row in page._presentation_catalog()
                if any('7' in normalize('NFKC',str(value)) for value in (row.get('search_name') or row['name'], row.get('number')) if value is not None)}
    found = {result.id for result in page.search('7')}
    assert found == expected
    if page.surface.results.isVisible():
        actual = {page.surface.results.item(i).data(Qt.ItemDataRole.UserRole).id
                  for i in range(page.surface.results.count())}
        assert actual == expected
    else:
        assert (not expected and page.single_panel.state()['selected_route_id'] == identity
                or len(expected) == 1 and page.single_panel.state()['selected_route_id'] in expected)
    _map_stable(page, settle, wait_until); capture('map-native-search-7')
    search = dict(query='7', matches=sorted(found), labels=[result.label for result in page.search('7')], hover_expanded=True)
    current=page.surface.results.currentItem()
    if page.surface.results.isVisible() and current is not None and current.flags() & Qt.ItemFlag.ItemIsEnabled:
        QTest.keyClick(page.surface.results, Qt.Key.Key_Return)
        assert page.single_panel.state()['selected_route_id'] in expected
        assert {route.id for route in page.result.routes} == {page.single_panel.state()['selected_route_id']}
        _map_stable(page,settle,wait_until);capture('map-native-search-selected')
    search['selected_id']=page.single_panel.state()['selected_route_id']
    # Dismiss results through the map and return through the actual list tab.
    QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(canvas.width()-60,60))
    _map_click(page.dock.tabs['lines'], settle)
    identity = page.single_panel.state()['selected_route_id']
    sort_view = (*canvas.center,canvas.zoom)
    original_ids = {view.item(i).data(Qt.ItemDataRole.UserRole) for i in range(view.count())}
    _map_choose(listing.sort_combo, 'passengers', settle)
    if not listing.state()['sort_desc']: _map_click(listing.sort_order_button, settle)
    order = [view.item(i).data(Qt.ItemDataRole.UserRole) for i in range(view.count())]
    values = [getattr(page.query.stats.get(key),'passengers',None) for key in order]
    known = [value for value in values if value is not None]
    assert known == sorted(known, reverse=True)
    assert values == known+[None]*(len(values)-len(known))
    assert set(order) == original_ids and view.currentItem().data(Qt.ItemDataRole.UserRole) == identity
    assert page.single_panel.state()['selected_route_id'] == identity
    assert (*canvas.center,canvas.zoom) == sort_view
    _map_stable(page, settle, wait_until); capture('map-native-list-sorted')
    sorting = dict(by='passengers', descending=True, order=order, values=values, selected_id=identity, selection_preserved=True)

    _map_click(page.preset_pivot.items['planning'], settle)
    _map_stable(page, settle, wait_until)
    catalog = {row['id']:row for row in page._presentation_catalog()}
    for building in canvas.snapshot.buildings:
        source = building.service_lines
        if not (source.known and source.complete and source.route_ids and not source.unresolved_refs
                and all(key in catalog for key in source.route_ids) and len(building.polygon)>=3): continue
        if not any(catalog.get(key,{}).get('selectable') for key in source.route_ids): continue
        point = canvas.world_to_screen((sum(p[0] for p in building.polygon)/len(building.polygon),
                                        sum(p[2] for p in building.polygon)/len(building.polygon))).toPoint()
        hit = canvas.building_at(point)
        if canvas.rect().contains(point) and hit is not None and hit.id == building.id: break
    else: raise AssertionError('No visible native building has a selectable service-line menu')
    QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=point); settle(50)
    menu = page.planning_panel.building_menu
    assert menu is not None and menu.isVisible() and menu.source_complete
    candidates = [menu.line_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(menu.line_list.count())]
    assert candidates == [key for key in dict.fromkeys(source.route_ids) if key in catalog]
    enabled = {key for key in candidates if catalog[key]['selectable']}
    outside = set(page.planning_panel.state()['selected_ids'])-enabled
    _map_click(menu.clear_selection, settle)
    chosen = next(menu.line_list.item(i) for i in range(menu.line_list.count())
                  if menu.line_list.item(i).data(Qt.ItemDataRole.UserRole) in enabled)
    menu.line_list.scrollToItem(chosen); settle(50)
    option = QStyleOptionViewItem(); option.initFrom(menu.line_list)
    menu.line_list.itemDelegate().initStyleOption(option, menu.line_list.indexFromItem(chosen))
    option.rect = menu.line_list.visualItemRect(chosen)
    indicator = menu.line_list.style().subElementRect(
        QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, menu.line_list)
    assert not indicator.isEmpty(), 'building route has no checkbox indicator'
    QTest.mouseClick(menu.line_list.viewport(), Qt.MouseButton.LeftButton, pos=indicator.center())
    settle(50)
    assert chosen.checkState() == Qt.CheckState.Checked
    assert set(page.planning_panel.state()['selected_ids']) == outside | {chosen.data(Qt.ItemDataRole.UserRole)}
    selected_one=sorted(page.planning_panel.state()['selected_ids'])
    _map_stable(page, settle, wait_until); capture('map-native-building-selected')
    option.rect = menu.line_list.visualItemRect(chosen)
    indicator = menu.line_list.style().subElementRect(
        QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, menu.line_list)
    assert not indicator.isEmpty(), 'building route has no checkbox indicator'
    QTest.mouseClick(menu.line_list.viewport(), Qt.MouseButton.LeftButton, pos=indicator.center())
    settle(50)
    assert chosen.checkState() == Qt.CheckState.Unchecked
    assert set(page.planning_panel.state()['selected_ids']) == outside
    selected_after_cancel = sorted(page.planning_panel.state()['selected_ids'])
    _map_stable(page, settle, wait_until); capture('map-native-building-cancelled')
    _map_click(menu.select_all, settle)
    assert set(page.planning_panel.state()['selected_ids']) == outside | enabled
    _map_stable(page, settle, wait_until); capture('map-native-building-all')
    building_evidence = dict(building_id=building.id,building_name=building.name,source=source.source,
                             candidate_ids=candidates,candidate_labels=[menu.line_list.item(i).text() for i in range(menu.line_list.count())],
                             selectable_ids=sorted(enabled),selected_one=selected_one,outside_ids=sorted(outside),
                             selected_after_cancel=selected_after_cancel,native_indicator_cancelled=True,
                             selected_ids=sorted(page.planning_panel.state()['selected_ids']),native_complete=True,
                             clicked_canvas_position=[point.x(),point.y()])
    _map_click(menu.close_button, settle)
    passenger = _map_passenger_input_case(page,settle,wait_until,capture)
    _map_click(page.panel_set.reset_filters, settle)
    _map_click(page.dock.tabs['display'], settle)
    panel=page.panel_set; metrics=[]
    _map_click(panel.controls['color_by'].buttons['interval'], settle)
    for mode in ('daytime','peak','all_day','passengers'):
        if mode == 'passengers': _map_click(panel.controls['color_by'].buttons['passengers'], settle)
        else: _map_choose(panel.controls['interval_mode'], mode, settle)
        _map_stable(page,settle,wait_until); capture('map-native-legend-'+mode)
        legend=canvas.options['legend_items']
        expected_metric='passengers' if mode=='passengers' else 'interval_peak' if mode=='peak' else 'interval'
        assert getattr(legend,'metric',None) == expected_metric
        metrics.append(dict(mode=mode,title=legend.title,date=legend.date,source=legend.source,unit=legend.unit,
                            labels=list(legend.labels),gradient_stops=list(legend.gradient_stops),
                            missing_colour=legend.missing_colour,route_colors=dict(page.result.route_colors)))
    return dict(navigation=navigation,search=search,sorting=sorting,building=building_evidence,passengers=passenger,metrics=metrics)


def _exercise_map_zoom_views(window,page,settle,wait,capture):
    """Keep full-window evidence at city, district and street symbol scales."""
    from map_scale import route_width,stop_radius
    canvas = page.canvas
    previous_preset = page.preset
    previous_state = page.panel_set.state()
    previous_view = (*canvas.center,canvas.zoom)
    page.set_preset('network')
    state = page.panel_set.state()
    state.update(color_by='line',line_numbers=True,stops=True,stop_names=True,
                 passenger_min=None,passenger_max=None,
                 manual_line_ids={r.id for r in page.query.snapshot.routes})
    page.apply_state(state)
    wait(lambda:canvas.can_export(),120)
    route = next(r for r in canvas.snapshot.routes if any(len(path)>1 for path in canvas.route_paths(r)))
    path = max(canvas.route_paths(route),key=lambda path:len(path))
    a,b = max(zip(path,path[1:]),key=lambda pair:(pair[1][0]-pair[0][0])**2+(pair[1][2]-pair[0][2])**2)
    center = ((a[0]+b[0])/2,(a[2]+b[2])/2)
    # Include a real lane-displacement case in every detailed native capture.
    import math
    symbols=canvas._display_stops(canvas.snapshot.routes,clip=False)
    shifted=[(stop,point) for stop,point in symbols if math.dist(stop.position,point)>2.]
    focus_stop=focus_point=None
    if shifted:
        focus_stop,focus_point=min(shifted,key=lambda row:math.hypot(row[1][0]-center[0],row[1][2]-center[1]))
        center=(focus_point[0],focus_point[2])
    prepared = canvas._vector_prepared
    rows = []
    for width,height in ((960,680),(1440,960)):
        _resize_for_workarea(window,width,height);settle()
        canvas.fit_to_map();wait(lambda:canvas.can_export(),120)
        fit_view = (*canvas.center,canvas.zoom)
        for name,zoom,position in (('city',fit_view[2],fit_view[:2]),
                                   ('district',.25,center),('street',1.,center),('near',4.,center),
                                   ('close',16.,center),('maximum',100.,center)):
            canvas.center=position;canvas.zoom=zoom;canvas._changed(interactive=True)
            wait(lambda:canvas.can_export(),120);settle()
            capture(f'map-zoom-{name}-{width}x{height}')
            assert canvas._vector_prepared is prepared, 'Zoom rebuilt world geometry'
            if name!='city' and focus_stop is not None:
                assert dict((s.id,p) for s,p in canvas._display_stops(canvas.snapshot.routes))[focus_stop.id]==focus_point
            rows.append(dict(name=name,zoom=zoom,center=list(position),
                             automatic_line_width=route_width(zoom),shared_line_offset=0.,
                             station_id=focus_stop.id if focus_stop else None,
                             station_symbol=list(focus_point) if focus_point else None,
                             station_native_position=list(focus_stop.position) if focus_stop else None,
                             stop_radius=stop_radius(zoom),window=_window_workarea_evidence(window)))
    page.apply_state(previous_state)
    page.set_preset(previous_preset)
    canvas.center=previous_view[:2];canvas.zoom=previous_view[2];canvas._changed()
    wait(lambda:canvas.can_export(),120)
    return rows


def _map_current_export(page, path):
    from PySide6.QtGui import QImage
    assert page.canvas.can_export(), 'map export requires the current complete frame'
    assert page.export_image(path)
    image=QImage(str(path))
    assert not image.isNull() and image.size()==page.canvas.export_size()
    legend_height=page.canvas.legend_strip_height() if page.canvas.options['legend_external'] else 0
    assert image.width()==page.canvas.width() and image.height()==page.canvas.height()+legend_height
    return dict(path=str(path),size=[image.width(),image.height()],
                canvas_size=[page.canvas.width(),page.canvas.height()],legend_height=legend_height)


def _exercise_route_exports(win, page, route, output, settle, wait_until, capture):
    """Use the normal single-route entry and asynchronous export for all formats."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    from PySide6.QtTest import QTest
    import route_export_dialog
    from route_export_model import measure_output
    win.navigate(1)
    assert page.show_route(route.id, page.save_token)
    _map_stable(page, settle, wait_until)
    wait_until(page.can_export, 120)
    picker = route_export_dialog.FluentFileDialog
    original_picker = picker.__dict__['getSaveFileName']
    evidence = []
    dialog = None
    try:
        for fmt in ('PNG', 'JPG', 'PDF'):
            destination = output / ('single-route.' + fmt.lower())
            assert not destination.exists(), 'single-route export output already exists'
            win._export_action('map-png')
            dialog = page._route_export_dialog
            assert isinstance(dialog, route_export_dialog.RouteExportDialog) and dialog.isVisible()
            assert dialog._request.route_id == route.id
            for key in ('data', 'settings', 'data', 'settings'):
                _map_click(dialog.tabs.items[key], settle)
                assert dialog.pages.currentIndex() == (0 if key == 'settings' else 1)
                assert dialog.tabs.currentRouteKey() == key
            assert dialog.orientation_control.isVisible()
            orientation = 'landscape' if fmt == 'PNG' else 'portrait'
            _map_click(dialog.orientation_control._buttons[orientation], settle)
            _map_click(dialog.format_control._buttons[fmt], settle)
            _map_click(dialog.ppi_control._buttons['80'], settle)
            width_editor = dialog.width_edit.lineEdit()
            _map_click(width_editor, settle)
            QTest.keyClick(width_editor, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            QTest.keyClicks(width_editor, '127')
            QTest.keyClick(width_editor, Qt.Key.Key_Tab)
            settle(50)
            _map_click(dialog.format_control._buttons[fmt], settle)
            wait_until(lambda: not dialog.preview.image.isNull() or dialog.error_label.isVisible(), 120)
            assert not dialog.preview.image.isNull(), dialog.error_label.text()
            options = dialog.options()
            assert options.format == fmt and options.ppi == 80 and options.width_mm == 127
            assert options.orientation == orientation
            size = measure_output(options)
            preview_size = [dialog.preview.image.width(), dialog.preview.image.height()]
            capture('single-route-export-preview-' + fmt.lower(), dialog)
            completed = []
            dialog.exported.connect(completed.append)
            picker.getSaveFileName = staticmethod(lambda *_args, **_kwargs: (str(destination), ''))
            _map_click(dialog.export_button, settle)
            wait_until(lambda: bool(completed) or dialog.error_label.isVisible(), 120)
            assert completed, dialog.error_label.text()
            assert len(completed) == 1 and Path(completed[0].path) == destination
            assert destination.is_file() and destination.stat().st_size > 0
            if fmt == 'PDF':
                with destination.open('rb') as stream:
                    assert stream.read(5) == b'%PDF-'
            else:
                image = QImage(str(destination))
                assert not image.isNull() and (image.width(), image.height()) == size.pixels
            evidence.append(dict(format=fmt, path=str(destination), bytes=destination.stat().st_size,
                route_id=route.id, ppi=options.ppi, width_mm=size.width_mm, height_mm=size.height_mm,
                size=list(size.pixels), preview_size=preview_size, preview_nonempty=True,
                orientation=options.orientation, tab_round_trips=True,
                normal_export_entry=True, exported_signal=True))
            dialog = None  # Successful exports close and dispose their own dialog.
    finally:
        picker.getSaveFileName = original_picker
        if dialog is not None and page._route_export_dialog is dialog:
            dialog.reject()
    return evidence


def _exercise_city_period_inputs(win, page, settle, wait_until, capture):
    """Switch the actual city controls and capture only matching query results."""
    win.navigate(3)
    wait_until(lambda: page.tab_bar.items['city'].isVisible()
               and page.tab_bar.items['city'].isEnabled(), 120)
    _map_click(page.tab_bar.items['city'], settle)
    _map_click(page.city_mode_control._buttons['default'], settle)
    wait_until(lambda: page.city_snapshot is not None and page.city_snapshot.filters.comparison is None
               and not page.workers and not page.network_workers, 120)
    window = (page.city_snapshot.filters.start, page.city_snapshot.filters.end)
    grain = page.city_snapshot.filters.grain
    original_size = (win.width(), win.height())
    evidence = []
    for mode in ('default', 'period'):
        _map_click(page.city_mode_control._buttons[mode], settle)
        if mode == 'period':
            _map_choose(page.compare_combo, 'previous', settle)
        comparison = page._route_comparison('city')
        assert (comparison is not None) == (mode == 'period')
        wait_until(lambda: page.city_snapshot is not None
                   and page.city_snapshot.filters.comparison == comparison
                   and (page.city_snapshot.filters.start, page.city_snapshot.filters.end) == window
                   and page.city_snapshot.filters.grain == grain
                   and not page.query_timer.isActive() and not page.workers and not page.network_workers, 120)
        for width, height in ((960, 680), (1440, 960)):
            _resize_for_workarea(win, width, height); settle(300)
            snapshot = page.city_snapshot
            assert snapshot.filters.companies == ()
            assert snapshot.filters.comparison == comparison
            name = f'city-native-{mode}-{width}x{height}'
            capture(name)
            kpis = {key: dict(title=value.title, value=str(value.value) if value.value is not None else None,
                unit=value.unit, complete=value.complete, reason=value.reason,
                observed=value.observed.isoformat() if value.observed is not None else None,
                comparison_available=value.comparison.available,
                comparison_amount=str(value.comparison.amount) if value.comparison.amount is not None else None)
                for key, value in snapshot.kpis.items()}
            evidence.append(dict(case=name, mode=mode, requested_size=[width, height],
                actual_size=[win.width(), win.height()], window=[stamp.isoformat() for stamp in window],
                comparison=[stamp.isoformat() for stamp in comparison] if comparison else None,
                range_key=page.range_preset, grain=grain, comparison_key=page.city_comparison_preset,
                companies=list(snapshot.filters.companies), kpis=kpis))
    _map_click(page.city_mode_control._buttons['default'], settle)
    wait_until(lambda: page.city_snapshot is not None and page.city_snapshot.filters.comparison is None
               and not page.workers and not page.network_workers, 120)
    _resize_for_workarea(win, *original_size)
    return evidence


def _company_comparison_evidence(page):
    available = len(page.companies) >= 2
    assert page.analysis_mode_control._buttons['companies'].isEnabled() == available
    assert page.network_mode_control._buttons['companies'].isEnabled() == available
    return dict(company_count=len(page.companies), comparison_available=available)


def _exercise(win, desktop_app, args):
    from dataclasses import replace
    from PySide6.QtCore import QEventLoop, QPoint, QTimer, Qt
    from PySide6.QtWidgets import QApplication, QToolTip
    from shiboken6 import isValid
    from report_model import load_session
    from stats_charts import ChartPanel
    app = QApplication.instance()
    records = []

    def settle(ms=300):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def wait_until(predicate, timeout=120):
        end = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= end:
                raise RuntimeError('Application readiness timed out')
            settle(25)
        settle()

    def capture(name, widget=win, *, delay=300, activate=True):
        if delay:
            settle(delay)
        path = args.output / (name + '.png')
        captured = widget.grab()
        assert captured.save(str(path))
        composited = None
        if app.platformName() == 'windows' and activate:
            widget.window().raise_()
            widget.window().activateWindow()
            settle(80)
            import ctypes
            foreground = ctypes.windll.user32.GetForegroundWindow
            foreground.restype = ctypes.c_void_p
            if widget.window().isActiveWindow() and foreground() == int(widget.window().winId()):
                position = widget.mapToGlobal(QPoint(0, 0))
                pixels = widget.screen().grabWindow(0, position.x(), position.y(),
                                                    widget.width(), widget.height())
                if foreground() == int(widget.window().winId()):
                    composited = args.output / (name + '-composited.png')
                    assert pixels.save(str(composited))
        records.append({'case':name, 'size':[widget.width(), widget.height()],
                        'screenshot':str(path), 'composited':str(composited) if composited else None})
        records[-1]['workarea'] = _window_workarea_evidence(widget)
        if name.startswith('map-'):
            canvas=win.map_page.canvas
            assert canvas.can_export(), 'map capture must use the current complete frame'
            motion=getattr(win.map_page,'motion',getattr(win.map_page,'_navigation_motion',None))
            assert motion is None or not motion.running, 'map capture must wait for navigation animation'
            records[-1].update(canvas_size=[canvas.width(),canvas.height()],dpr=canvas.devicePixelRatioF(),
                               center=list(canvas.center),zoom=canvas.zoom,complete_frame=True,animation_stable=True)
            strip=win.map_page.surface.legend_strip
            assert canvas.options['legend_external']
            if canvas.legend_strip_height():
                assert strip.isVisible() and canvas.geometry().bottom()<strip.geometry().top()
                assert strip.height()==canvas.legend_strip_height()
            else:
                assert strip.isHidden()
            def geometry(widget):
                rect=widget.geometry()
                return [rect.x(),rect.y(),rect.width(),rect.height()]
            records[-1].update(plot_rect=geometry(canvas),legend_rect=geometry(strip),legend_covers_map=False)
            records[-1]['composition'] = _assert_map_composition(widget, captured, canvas)
            vector = _map_vector_capture(canvas, args.output, name)
            if vector is not None:
                records[-1]['vector'] = vector

    assert abs(win.devicePixelRatioF() - args.expected_dpr) < .001, (win.devicePixelRatioF(), args.expected_dpr)
    from app_metadata import APP_NAME
    assert win.windowTitle() == APP_NAME
    assert win.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert win.titleBar.height() == 32 and win.titleBar.iconLabel.isVisible()
    capture('startup-welcome')
    digest = None
    if args.save:
        digest = hashlib.sha256(args.save.read_bytes()).hexdigest()
        errors = []
        win.start_parse(args.save)
        assert win.worker is not None
        win.worker.failed.connect(errors.append)
        capture('actual-save-parsing')
        wait_until(lambda: bool(errors) or (win.worker is None and bool(win.data) and not win._awaiting_dashboards), 360)
        assert not errors, errors
        assert hashlib.sha256(args.save.read_bytes()).hexdigest() == digest
        data = win.data
        job = desktop_app.JOBS / data['manifest']['job_id']
    else:
        job = args.job
        data = load_session(job, args.tag)
        manifest = json.loads((job / 'manifest.json').read_text(encoding='utf-8'))
        data['manifest'] = manifest
        data['save_path'] = manifest['save_path']
        data['outputs'] = manifest['output_files']
        data['validation_status'] = manifest['validation_status']
        win.on_completed(data)
        wait_until(lambda: not win._awaiting_dashboards)
    page = win.statistics_page
    company_comparison = _company_comparison_evidence(page)
    for width, height in ((960, 680), (1600, 900)):
        _resize_for_workarea(win, width, height)
        for index, label in ((0, 'home'), (2, 'lines'), (3, 'stats')):
            win.navigate(index)
            settle()
            if index == 2 and data.get('lines'):
                win.line_clicked(0, 0)
            if index != 3:
                capture(f'{label}-{width}x{height}')
            else:
                for family in ('company', 'network', 'city'):
                    page.tab_bar.setCurrentItem(family)
                    page._tab_changed(family)
                    capture(f'stats-{family}-{width}x{height}')
        win.navigate(0)
        for _ in range(50):
            win._refresh_exports()
        assert win.header.export_menu.view.count() == 6
        assert len(win.header.export_menu.actions()) == 5
        win.header._show_export_menu()
        capture(f'export-{width}x{height}', win.header.export_menu)
        win.header.export_menu.close()
    map_page = win.map_page
    map_errors = []
    map_page.failed.connect(map_errors.append)
    win.navigate(1)
    wait_until(lambda: bool(map_errors) or map_page.result is not None, 360)
    assert not map_errors, map_errors
    route = next(route for route in map_page.query.snapshot.routes
                 if route.mode != 'waterbus' and any(len(path) > 1 for path in route.paths))
    map_facts = {}
    for width, height in ((1440, 960), (960, 680)):
        _resize_for_workarea(win, width, height)
        settle()
        for preset in ('single', 'network', 'planning'):
            map_page.set_preset(preset)
            if preset == 'single':
                map_page.show_route(route.id, map_page.save_token)
            elif preset == 'planning':
                map_page.planning_panel.selectionChanged.emit({route.id})
                assert map_page.planning_panel.state()['building_emphasis'] is True
            map_page.canvas.prepare_frame()
            wait_until(lambda: bool(map_errors) or (
                map_page.canvas._frame_key == map_page.canvas._render_key()
                and map_page.canvas._frame_view == (*map_page.canvas.center, map_page.canvas.zoom)), 120)
            assert not map_errors, map_errors
            capture(f'map-{preset}-{width}x{height}')
            if preset == 'single':
                map_facts = {key: label.text() for key, label in map_page.single_panel.fact_labels.items()}
            elif preset == 'network':
                for panel in ('filters', 'display'):
                    map_page.dock.activate_panel(panel)
                    capture(f'map-network-{panel}-{width}x{height}')
                map_page.dock.activate_panel('layers')
    _resize_for_workarea(win, 1440, 960)
    settle()
    map_native_inputs = _exercise_map_inputs(win,map_page,settle,wait_until,capture)
    map_zoom_views = _exercise_map_zoom_views(win,map_page,settle,wait_until,capture)
    assert not map_errors, map_errors
    map_current_export = _map_current_export(map_page,args.output/'map-current.png')
    route_exports = _exercise_route_exports(win,map_page,route,args.output,settle,wait_until,capture)
    city_period_inputs = _exercise_city_period_inputs(win,page,settle,wait_until,capture)
    _resize_for_workarea(win, 960, 680)
    win.navigate(3)
    page.tab_bar.setCurrentItem('network')
    page._tab_changed('network')
    wait_until(lambda: page.network_snapshot is not None)
    average_chart = next(c for c in page.network_snapshot.charts if c.key == 'vehicles-running')
    page._network_options_changed(replace(page.network_options, vehicle='maximum'))
    wait_until(lambda: page.network_snapshot is not None)
    demand = next(v for v in page.network_snapshot.summaries[0].values if v.metric_id == 'vehicles-running')
    assert demand.complete and not demand.context and demand.title == '车辆'
    assert next(c for c in page.network_snapshot.charts if c.key == 'vehicles-running') == average_chart
    capture('demand-with-average-trend')
    page.network_mode_control.setCurrentKey('period')
    wait_until(lambda: page.network_snapshot is not None
               and page.network_snapshot.options.mode == 'period'
               and not page.network_workers and not page.workers)
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    comparison = next(p for p in page.network_dashboard.findChildren(ChartPanel)
                      if p.chart_views and p.mode == 'trend-bar'
                      and len({s.stack or s.key for s in p.chart_views[0].data.series}) >= 2)
    ancestor = comparison.parentWidget()
    while ancestor is not None:
        if callable(getattr(ancestor, 'ensureWidgetVisible', None)):
            ancestor.ensureWidgetVisible(comparison)
            break
        ancestor = ancestor.parentWidget()
    settle()
    bar_evidence = []

    def inspect_bars(panel, name):
        canvas = panel.chart_views[0]
        canvas.grab()
        hits = {}
        for index, stack, path in canvas._bar_hits:
            hits.setdefault(stack, (index, path.boundingRect().center()))
        assert len(hits) >= 2, name
        for position, (stack, (index, point)) in enumerate(list(hits.items())[:2]):
            QApplication.sendEvent(canvas, QMouseEvent(QEvent.Type.MouseMove, point,
                canvas.mapToGlobal(point.toPoint()), Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
            settle()
            canvas.grab()
            assert canvas._hover == index and canvas._hover_stack == stack
            rows = canvas._tooltip_rows(index, stack)
            members = [s for s in canvas.visible_series() if (s.stack or s.key) == stack
                       and index < len(s.values) and s.values[index] is not None]
            assert rows and len(rows) == len(members)
            tip = canvas._overflow_tip
            if tip is not None and tip.isVisible():
                assert tip.height() >= tip.content_layout[1]
                assert tip.screen().availableGeometry().contains(tip.geometry())
                capture(name + '-' + str(position) + '-tooltip', tip, delay=0, activate=False)
            capture(name + '-' + str(position), panel, activate=False)
            bar_evidence.append({'case':name, 'stack':stack,
                                 'title':members[0].titles[index], 'rows':len(rows),
                                 'overflow':bool(tip is not None and tip.isVisible())})
        QApplication.sendEvent(canvas, QMouseEvent(QEvent.Type.MouseMove, QPointF(1, 1),
            canvas.mapToGlobal(QPoint(1, 1)), Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
        settle()
        assert canvas._hover is None
        assert canvas._overflow_tip is None or not canvas._overflow_tip.isVisible()

    inspect_bars(comparison, 'comparison-bars')
    clone = comparison._open_fullscreen()
    settle()
    inspect_bars(clone, 'comparison-bars-expanded')
    clone.fullscreen_button.click()
    settle()
    compact_comparison = comparison._create_clone(win)
    compact_comparison.set_compact_height(190)
    compact_comparison.setGeometry(80, 130, 400, 190)
    compact_comparison.show()
    compact_comparison.raise_()
    settle()
    inspect_bars(compact_comparison, 'comparison-bars-400x190')
    compact_comparison.close()
    compact_comparison.deleteLater()
    settle()
    company = next(p for p in page.company_dashboard.findChildren(ChartPanel) if p.result is not None and p.chart_views)
    compact = ChartPanel(company.title_label.text(), default_mode=company.mode,
                         allowed_modes=company._allowed_modes if company._restricted_modes else None)
    compact.set_company_palette({key:color.name() for key, color in company._company_palette.items()})
    compact.set_category_palette(company._category_palette)
    compact.set_result(company.result, company.companies)
    compact.set_compact_height(190)
    _resize_for_workarea(compact, 400, 190)
    compact.show()
    capture('compact-400x190', compact)
    compact.close()
    for family in ('company', 'network', 'city', 'home'):
        win.navigate(0 if family == 'home' else 3)
        if family != 'home':
            page.tab_bar.setCurrentItem(family)
            page._tab_changed(family)
        _resize_for_workarea(win, 960, 680)
        settle()
        if family == 'home':
            source = win.latest_info_page.trend
        elif family == 'city':
            source = page.city_dashboard.panels['population']
        else:
            dashboard = page.company_dashboard if family == 'company' else page.network_dashboard
            wait_until(lambda: any(p.result is not None and p.chart_views
                                   for p in dashboard.findChildren(ChartPanel)))
            source = next(p for p in dashboard.findChildren(ChartPanel) if p.result is not None and p.chart_views)
        ancestor = source.parentWidget()
        while ancestor is not None:
            if callable(getattr(ancestor, 'ensureWidgetVisible', None)):
                ancestor.ensureWidgetVisible(source)
                settle()
                break
            ancestor = ancestor.parentWidget()
        clone = source._open_fullscreen()
        detail = source._fullscreen_dialog
        assert clone is not None and detail is not None and not detail.isWindow()
        settle()
        assert clone.fullscreen_button.isVisible() and clone.fullscreen_button.isEnabled()
        assert clone.geometry().bottom() <= detail.height()
        picture = detail.grab().toImage()
        for point in [QPoint(3, 3), *(c.mapTo(detail, QPoint(2, 2)) for c in clone.chart_views)]:
            assert picture.pixelColor(point).name() == '#ffffff'
        capture('expanded-' + family, detail)
        hidden = set(clone._hidden_groups)
        clone.fullscreen_button.click()
        wait_until(lambda: not isValid(detail) or not detail.isVisible(), 5)
        assert source._hidden_groups == hidden
    win.navigate(0)
    win.showNormal()
    _resize_for_workarea(win, 960, 680)
    settle()
    # A previous detail/activation can leave native geometry pending.
    _resize_for_workarea(win, 960, 680)
    settle()
    _window_workarea_evidence(win)
    home_structure = {}
    for name, panel in (('passengers', win.latest_info_page.passengers),
                        ('departures', win.latest_info_page.departures)):
        panel.show_structure()
        win.latest_info_page.scroll.ensureWidgetVisible(panel)
        settle()
        rows = panel.visible_mode_rows()
        assert rows and all(row.number.isVisible() and row.share.isVisible() for row in rows)
        assert panel.ring.center_total.isVisible() or panel.total_label.isVisible()
        home_structure[name] = {'structure': [{'count':row.number.text(), 'share':row.share.text()} for row in rows]}
        capture('home-structure-' + name, panel)
        panel.show_ranking()
        settle()
        ranking = panel.visible_ranking_rows()
        assert ranking and all(row.number.isVisible() for row in ranking)
        assert all(row.number.contentsRect().width() >= row.number.fontMetrics().horizontalAdvance(row.number.text())
                   for row in ranking)
        home_structure[name]['ranking'] = [{'key':row.line.key, 'count':row.number.text()} for row in ranking]
        capture('home-ranking-' + name, panel)
        panel.show_line_share()
        settle()
        shares = panel.visible_share_rows()
        assert shares and all(row.number.isVisible() and row.share.isVisible() for row in shares)
        assert panel.share_ring.center_total.isVisible() != panel.total_label.isVisible()
        assert all(row.name.width() <= 112 for row in shares)
        assert len({row.number.x() for row in shares}) == len({row.share.x() for row in shares}) == 1
        ring_left = panel.share_ring.mapTo(panel.line_share, QPoint(0, 0)).x()
        data_right = max(row.share.mapTo(panel.line_share, row.share.rect().bottomRight()).x() for row in shares)
        assert abs(ring_left - (panel.line_share.width() - 1 - data_right)) <= 8
        for row in shares:
            assert row.number.x() - row.name.geometry().right() - 1 >= 4
            assert row.share.x() - row.number.geometry().right() - 1 == 8
            assert all(field.contentsRect().width() >= field.fontMetrics().horizontalAdvance(field.text())
                       for field in (row.number, row.share))
            assert panel.rect().contains(row.mapTo(panel, row.rect().bottomRight()))
        home_structure[name]['line_share'] = [{'key':row.entry.key, 'count':row.number.text(), 'share':row.share.text()}
                                              for row in shares]
        home_structure[name]['line_share_total'] = panel.share_ring.center_total.text()
        home_structure[name]['line_share_columns'] = {'name_width':shares[0].name.width(),
            'count_x':shares[0].number.x(), 'share_x':shares[0].share.x(), 'row_width':shares[0].width()}
        capture('home-line-share-' + name, panel)
        panel.show_structure()
    # Compare both real model-backed cards at identical narrow/medium/wide
    # widths, rather than inferring the narrow case from a wide screenshot.
    from PySide6.QtWidgets import QWidget, QVBoxLayout
    from stats_controls import StatisticsScrollArea
    from latest_info_charts import PassengerRanking, DepartureStructure
    home_structure_responsive = []
    snapshot = win.latest_info_controller.snapshot
    for width in (400, 520, 864):
        host = QWidget(win, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        outer = QVBoxLayout(host)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = StatisticsScrollArea(host)
        scroll.setWidgetResizable(True)
        body = QWidget()
        scroll.setWidget(body)
        outer.addWidget(scroll)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        passengers, departures = PassengerRanking(), DepartureStructure()
        passengers.set_data(snapshot.lines, snapshot.passenger_top10, snapshot.passenger_modes)
        departures.set_data(snapshot.lines, snapshot.departure_modes, snapshot.total_departures)
        for panel in (passengers, departures):
            panel.show_line_share()
            layout.addWidget(panel)
        content_height = passengers.height() + departures.height() + 12
        scrollbar_width = scroll.verticalScrollBar().sizeHint().width()
        _resize_for_workarea(host, width + scrollbar_width, content_height)
        host.show()
        settle()
        geometries = []
        for name, panel in (('passengers', passengers), ('departures', departures)):
            scroll.ensureWidgetVisible(panel)
            settle()
            rows = panel.visible_share_rows()
            assert rows and all(row.number.isVisible() and row.share.isVisible() for row in rows)
            assert all(field.width() >= field.fontMetrics().horizontalAdvance(field.text())
                       for row in rows for field in (row.number, row.share))
            left = panel.share_ring.mapTo(panel.line_share, QPoint(0, 0)).x()
            right = panel.line_share.width() - 1 - max(
                row.share.mapTo(panel.line_share, row.share.rect().bottomRight()).x() for row in rows)
            assert abs(left - right) <= 8
            dot_left = rows[0].dot.mapTo(panel.line_share, QPoint(0, 0)).x()
            ring_right = panel.share_ring.mapTo(panel.line_share, panel.share_ring.rect().bottomRight()).x()
            ring_gap = dot_left - ring_right - 1
            name_gap = rows[0].number.x() - rows[0].name.geometry().right() - 1
            if panel.width() >= 520:
                assert max(left, right, ring_gap, name_gap) - min(left, right, ring_gap, name_gap) <= 2
            else:
                assert ring_gap >= 16 and name_gap >= 4
            assert all(row.share.x() - row.number.geometry().right() - 1 == 8 for row in rows)
            assert len({row.number.x() for row in rows}) == len({row.share.x() for row in rows}) == 1
            assert all(panel.rect().contains(row.mapTo(panel, row.rect().bottomRight())) for row in rows)
            geometries.append({'left':left, 'right':right, 'ring_gap':ring_gap, 'name_gap':name_gap,
                               'name_width':rows[0].name.width(), 'count_width':rows[0].number.width(),
                               'share_width':rows[0].share.width(), 'actual_card_width':panel.width()})
            capture('home-line-share-' + name + '-workarea-' + str(width), host)
        assert geometries[0] == geometries[1]
        capture('home-line-share-responsive-' + str(width), host)
        home_structure_responsive.append({'width':width, 'passengers':geometries[0], 'departures':geometries[1]})
        host.close()
        host.deleteLater()
        settle()
    # Use actual native button contents and painted arrow bounds, after theme
    # polish. Check all captions in both real home cards at the current DPR.
    from PySide6.QtCore import QRectF
    from PySide6.QtWidgets import QStyle, QStyleOptionButton
    for name, panel in (('passengers', win.latest_info_page.passengers),
                        ('departures', win.latest_info_page.departures)):
        panel.show_ranking()
        win.latest_info_page.scroll.ensureWidgetVisible(panel)
        menu = panel.mode_combo
        for index in range(menu.count()):
            menu.setCurrentIndex(index)
            settle()
            arrows = []
            original = menu._drawDropDownIcon
            menu._drawDropDownIcon = lambda painter, rect: (arrows.append(QRectF(rect)), original(painter, rect))[-1]
            try:
                menu.grab()
            finally:
                menu._drawDropDownIcon = original
            option = QStyleOptionButton()
            menu.initStyleOption(option)
            contents = menu.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, option, menu)
            ink = menu.fontMetrics().boundingRect(contents, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, menu.text())
            assert arrows and ink.right() + 4 < arrows[-1].left()
            assert contents.contains(ink)
            capture('home-mode-menu-' + name + '-' + str(index), panel, delay=0, activate=False)
        panel.show_structure()
    for index, text in enumerate(('查看完整名称', '长标签验证：真实公司的完整名称    前一完整日' * 4, '短说明')):
        QToolTip.showText(win.mapToGlobal(QPoint(260, 180)), text, win)
        settle()
        tooltip = next((w for w in app.topLevelWidgets() if w.objectName() == 'qtooltip_label' and w.isVisible()), None)
        assert tooltip is not None
        assert tooltip.font().pixelSize() == 12 and not tooltip.font().bold()
        capture('native-tooltip-' + str(index), tooltip, delay=0, activate=False)
    QToolTip.hideText()
    settle()
    # Exercise the same export functions shipped in the GUI, using this real
    # snapshot. File picking is verified separately; no source file is edited.
    from latest_info_exports import export_latest_info_png, export_latest_info_xlsx
    from PySide6.QtGui import QImage
    from openpyxl import load_workbook
    exports = args.output / 'exports'
    exports.mkdir()
    export_latest_info_png(win.latest_info_page.export_target(), exports / 'home.png')
    export_latest_info_xlsx(win.latest_info_controller.snapshot,
                            win.latest_info_controller.alerts_snapshot, exports / 'home.xlsx')
    assert not QImage(str(exports / 'home.png')).isNull()
    exported = [exports / 'home.xlsx']
    if args.save:
        from display_rules import export_precision_workbook
        for kind, source in data.get('outputs', {}).items():
            if Path(source).suffix.lower() != '.xlsx':
                continue
            before = hashlib.sha256(Path(source).read_bytes()).hexdigest()
            destination = exports / (kind + '.xlsx')
            export_precision_workbook(source, destination)
            assert hashlib.sha256(Path(source).read_bytes()).hexdigest() == before
            exported.append(destination)
        assert len(exported) >= 3
    workbooks = []
    for path in exported:
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            assert workbook.worksheets and all(sheet.max_row > 0 for sheet in workbook.worksheets)
            workbooks.append({'path':str(path), 'sheets':workbook.sheetnames})
        finally:
            workbook.close()
    from datetime import datetime, timedelta
    from PySide6.QtSvgWidgets import QSvgWidget
    from about_dialog import AboutDialog
    from stats_range_picker import RangePicker
    from stats_dialogs import _MessageSurface
    from window_chrome import FluentFileDialog
    now = datetime(2013, 5, 21)
    dialogs = [('about', AboutDialog(win)),
               ('range', RangePicker(now - timedelta(days=1), now, parent=win)),
               ('message', _MessageSurface('验证窗口', '窗口行为检查', win)),
               ('export-file-picker', FluentFileDialog(win, '保存 XLSX', str(job), 'Excel 工作簿 (*.xlsx)'))]
    dialogs[-1][1].setAcceptMode(FluentFileDialog.AcceptMode.AcceptSave)
    dialogs[-1][1].setFileMode(FluentFileDialog.FileMode.AnyFile)
    for name, dialog in dialogs:
        dialog.show()
        settle()
        if dialog.isWindow():
            assert dialog.windowFlags() & Qt.WindowType.FramelessWindowHint
        else:
            assert dialog.window() is win
        icon = dialog.windowIcon().pixmap(16, 16).toImage()
        assert not icon.isNull()
        assert all(icon.pixelColor(x, y).alpha() == 0
                   for x in range(icon.width()) for y in range(icon.height()))
        if name == 'about':
            assert not dialog.findChildren(QSvgWidget)
        if hasattr(dialog, 'titleBar'):
            assert not dialog.titleBar.iconLabel.isVisible()
        capture('secondary-' + name, dialog)
        dialog.close()
        settle()
        dialog.deleteLater()
        settle()
    report = {'frozen':bool(getattr(sys, 'frozen', False)), 'executable':sys.executable,
              'scale':os.environ.get('QT_SCALE_FACTOR', '1'), 'dpr':win.devicePixelRatioF(),
              'real_job':str(job), 'real_history_rows':len(data.get('history', [])),
              'current_demand':str(demand.value), 'raw_save':str(args.save) if args.save else None,
              'raw_save_sha256_unchanged':digest, 'synthetic_tooltip_style_probe':True,
              'comparison_bars':bar_evidence, 'exported_workbooks':workbooks, 'cases':records}
    report['company_comparison'] = company_comparison
    report['home_structure'] = home_structure
    report['map'] = {'schema': map_page.query.snapshot.schema_version,
                     'route_id': route.id, 'single_facts': map_facts,
                     'routes': len(map_page.query.snapshot.routes),
                     'buildings': len(map_page.query.snapshot.buildings)}
    report['map']['native_inputs'] = map_native_inputs
    report['map']['zoom_views'] = map_zoom_views
    report['map']['current_export'] = map_current_export
    report['map']['single_route_exports'] = route_exports
    report['city_period_inputs'] = city_period_inputs
    report['home_structure_responsive'] = home_structure_responsive
    (args.output / 'evidence.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
