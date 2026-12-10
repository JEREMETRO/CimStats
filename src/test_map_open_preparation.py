from types import SimpleNamespace as NS
from threading import Event

import pytest
from PySide6.QtCore import QSettings, Signal
from PySide6.QtWidgets import QWidget
from map_open_preparation import MapOpenPreparation


def test_cold_native_base_starts_before_spatial_indexes_finish(qt_application, monkeypatch):
    import map_canvas
    from map_model import MapRoad, MapSnapshot

    canvas = map_canvas.MapCanvas()
    road = MapRoad(1, 'road', 'Road', (((0., 0., 0.), (10., 0., 10.)),))
    canvas.snapshot = MapSnapshot(roads=(road,))
    canvas._async_render = True
    canvas._indexes_ready = False
    canvas._vector_viewport = NS()
    started = []
    monkeypatch.setattr(map_canvas, 'QThreadPool', NS(globalInstance=lambda: NS(start=started.append)))
    try:
        canvas.prepare_open_gpu()
        jobs = [job for job in started if isinstance(job, map_canvas._BaseJob)]
        assert len(jobs) == 1 and jobs[0].allow_build
        assert jobs[0].surface.snapshot.roads is canvas.snapshot.roads
        assert not canvas._indexes_ready and canvas._gpu_scene is None
    finally:
        canvas._vector_viewport = None
        canvas.close()


def test_statistics_can_finish_while_the_homepage_is_still_working(qt_application, monkeypatch, tmp_path):
    import desktop_app
    import latest_info_controller
    from test_latest_info_integration import session, wait_for

    started, release = Event(), Event()
    original = latest_info_controller.build_latest_info

    def blocked_home(*args, **kwargs):
        started.set()
        if not release.wait(5):
            raise RuntimeError('Homepage test was never released')
        return original(*args, **kwargs)

    monkeypatch.setattr(latest_info_controller, 'build_latest_info', blocked_home)
    monkeypatch.setattr(desktop_app, 'QSettings',
                        lambda *_: QSettings(str(tmp_path / 'parallel.ini'), QSettings.Format.IniFormat))
    monkeypatch.setattr(desktop_app.MainWindow, 'check_install', lambda _: None)
    window = desktop_app.MainWindow()
    try:
        data = session(save=str(tmp_path / 'city.save'))
        window.on_completed(data)
        wait_for(qt_application, started.is_set)
        wait_for(qt_application, lambda: window.statistics_page.snapshot is not None, timeout=3)
        assert window.latest_info_controller.snapshot is None
        assert window.statistics_page.store is data['_history_store']
        assert window._awaiting_dashboards
        release.set()
        wait_for(qt_application, lambda: not window._awaiting_dashboards)
    finally:
        release.set()
        window.close()


def test_loading_waits_for_map_and_preserves_progress_budget(qt_application):
    class Page(QWidget):
        failed=Signal(str)
    page=Page();page.query=object();page.session={}
    page.ensure_loaded=lambda:None;page._prepare_hidden_layout=lambda:None
    ready=[False]
    canvas=page.canvas=NS(snapshot=NS(roads=(1,),buildings=(),routes=(),stops=()),
        _indexes_ready=True,_vector_key=1,_revision=1,prepare_open_frame=lambda:ready[0],refit_if_unchanged=lambda:None)
    gate=MapOpenPreparation(page);gate.begin()
    assert gate.progress(100,False)==85
    assert not gate.poll()
    ready[0]=True
    assert gate.poll()
    gate.charts_ready=True
    assert gate.progress(100,True)==99
    page.close()


def test_opening_finishes_at_the_current_frame_while_optional_workers_run(qt_application):
    from map_page import MapPage

    class Page(QWidget):
        failed = Signal(str)

    page = Page()
    page.query = object()
    page.session = {}
    page.ensure_loaded = page._prepare_hidden_layout = lambda: None
    page.planning = NS(warming=True)
    first_frame = [False]
    page.canvas = NS(snapshot=NS(roads=(1,), buildings=(), routes=(), stops=()),
        _indexes_ready=True, _vector_key=1, _revision=1, base_preparation_pending=True,
        prepare_open_frame=lambda: first_frame[0], refit_if_unchanged=lambda: None)
    if (source_pending := getattr(MapPage, 'map_preparation_pending', None)) is not None:
        page.map_preparation_pending = lambda: source_pending(page)
    gate = MapOpenPreparation(page)
    try:
        gate.begin()
        gate.charts_ready = True
        assert not gate.poll()
        assert gate.progress(100, True) == 97
        first_frame[0] = True
        assert gate.poll()
        assert gate.progress(100, True) == 99
    finally:
        page.close()

def test_pending_geometry_and_failure_remain_in_loading(qt_application):
    class Page(QWidget):
        failed=Signal(str)
    page=Page();page.query=None;page.session={};page._prefetch_path='pending.save'
    seen=[];page.ensure_loaded=lambda:seen.append(True)
    gate=MapOpenPreparation(page);gate.begin()
    assert seen==[True] and not gate.poll()
    page.failed.emit('failure')
    gate.begin()  # A prefetched map may fail before the parser hands off rows.
    with pytest.raises(RuntimeError,match='failure'):gate.poll()
    page.close()


@pytest.mark.parametrize('map_outcome', ['ready', 'error', 'timeout'])
def test_opening_dashboard_releases_the_shell_after_map_settles(qt_application, monkeypatch, tmp_path, map_outcome):
    import desktop_app
    from map_model import MapSnapshot
    from test_latest_info_integration import session, wait_for

    monkeypatch.setattr(desktop_app, 'QSettings',
                        lambda *_: QSettings(str(tmp_path / 'shell.ini'), QSettings.Format.IniFormat))
    monkeypatch.setattr(desktop_app.MainWindow, 'check_install', lambda _: None)
    critical = []
    monkeypatch.setattr(desktop_app.QMessageBox, 'critical', lambda *args: critical.append(args[1:]))
    window = desktop_app.MainWindow()
    source = tmp_path / 'city.save'
    source.touch()
    page = window.map_page
    attempts = []
    monkeypatch.setattr(page, 'ensure_loaded', lambda: attempts.append(True))
    window.show()
    try:
        data = session(save=str(source))
        window.loading_overlay.begin('准备图表')
        window.on_completed(data)
        wait_for(qt_application, lambda: window._map_open.charts_ready)
        assert window._awaiting_dashboards
        assert window.loading_overlay.isVisible()
        latest = window.latest_info_controller.snapshot
        stats = window.statistics_page.snapshot
        assert latest is not None and stats is not None

        generation = page._generation
        if map_outcome == 'error':
            page._failed(page._generation, '测试地图打开失败')
        elif map_outcome == 'timeout':
            window._ready_started -= 301
        else:
            page.set_snapshot(MapSnapshot())
        wait_for(qt_application, lambda: not window._awaiting_dashboards)
        assert not critical
        assert window.data is data and page.session is data
        assert window.latest_info_controller.snapshot is latest and window.statistics_page.snapshot is stats
        window.navigate(3)
        assert window.statistics_page.isVisible()
        assert not window.empty_state.isVisible()

        if map_outcome != 'ready':
            expected = '测试地图打开失败' if map_outcome == 'error' else '地图读取失败'
            assert expected in page.status.text()
            if map_outcome == 'timeout':
                page._failed(generation, '过期地图请求失败')
                assert expected in page.status.text()
            initial_attempts = len(attempts)
            window.navigate(1)
            assert len(attempts) == initial_attempts + 1
    finally:
        window.close()
