"""Selected native direction metrics reach the actual map information panel."""
import pytest
from PySide6.QtCore import QSettings


@pytest.fixture
def direction_page(qt_application, tmp_path):
    from map_model import MapRoute, MapSnapshot, RouteDirection
    from map_page import MapPage
    tick = 600_000_000
    paths = (((0., 0., 0.), (100., 0., 0.)),
             ((100., 0., 0.), (0., 0., 0.)))
    route = MapRoute(20, '7路', 7, 'a', '公司', 'bus', (1, 2, 1), paths,
        RouteDirection('roundtrip', 1), ((paths[0],), (paths[1],)),
        depot_paths=(((0., 0., 0.), (10., 0., 0.)),),
        leg_map_length_units=(512000, 1024000),
        depot_map_length_units=(25600, 51200),
        stop_arrival_offsets_ticks=(0, 12*tick, 30*tick))
    page = MapPage(QSettings(str(tmp_path/'directions.ini'), QSettings.Format.IniFormat))
    page.set_session(dict(save_key='directions', simulation_time='2013-05-23T23:59:00',
        lines=[{'对象ID': 20, '线路名称': '7路', '线路号': 7, '运输制式': '公交',
            '公司标识': 'a', '公司名称': '公司', '地图里程': 3.15,
            '单程时间': 55, '核定速度': 3.44, '当日发班数': 0, '今日客流': 0, '站点数': 3,
            '时刻表': {}, '原始字段': {'单程时间_tick': 55*tick, '客流_今日': 0, '时刻表数': 0}}]))
    page.set_snapshot(MapSnapshot(routes=(route,), bounds=(0, 0, 100, 100)))
    page.set_preset('single')
    assert page.show_route(20, page.save_token)
    yield page
    page.close(); page.deleteLater()


def test_direction_changes_update_lengths_time_speed_and_full_line_visibility(direction_page):
    panel = direction_page.single_panel
    assert panel.fact_labels['geometry_km'].text() == '2 km'
    assert panel.information_labels['单程时间'].text() == '18 min'
    assert panel.information_labels['核定速度'].text() == '6.66 km/h'
    assert '地图里程' not in panel.information_labels
    panel.direction_buttons['down'].click()
    assert panel.fact_labels['geometry_km'].text() == '1 km'
    assert panel.information_labels['单程时间'].text() == '12 min'
    assert panel.information_labels['核定速度'].text() == '5 km/h'
    panel.deadhead_check.click()
    assert panel.fact_labels['geometry_km'].text() == '1.05 km'
    assert panel.information_labels['核定速度'].text() == '5 km/h'
    panel.direction_buttons['both'].click()
    assert panel.information_labels['地图里程'].text() == '3.15 km'
    assert panel.information_labels['单程时间'].text() == '55 min'
    assert panel.information_labels['核定速度'].text() == '3.44 km/h'


def test_full_catalog_sort_metadata_refreshes_when_statistics_change(direction_page):
    from copy import deepcopy
    page=direction_page
    snapshot=page.query.snapshot
    first=page._presentation_catalog()[0]
    assert first['passengers']==0
    assert first['scheduled_departures']==0
    session=deepcopy(page.session)
    session['lines'][0]['原始字段'].update(客流_今日=30,开线日期='2013-05-22T12:00:01')
    page.set_session(session);page.set_snapshot(snapshot)
    second=page._presentation_catalog()[0]
    assert second['name']=='7路'
    assert second['passengers']==30
    assert second['opened_at']=='2013-05-22T12:00:01'
    assert first['passengers']==0


def test_station_count_updates_in_actual_direction_panel(direction_page):
    panel=direction_page.single_panel
    assert panel.information_labels['站点数'].text()=='2 站'
    panel.direction_buttons['down'].click()
    assert panel.information_labels['站点数'].text()=='2 站'
    panel.direction_buttons['both'].click()
    assert panel.information_labels['站点数'].text()=='3 站'


def test_map_direction_labels_follow_the_selected_route_kind(direction_page):
    from dataclasses import replace
    from map_model import RouteDirection

    page = direction_page
    panel = page.single_panel
    buttons = ('down', 'up', 'whole')
    assert [panel.direction_buttons[key].text() for key in buttons] == ['去程', '返程', '全程']
    assert panel.information_captions['geometry_km'].text() == '返程长度'
    panel.direction_buttons['down'].click()
    assert panel.information_captions['单程时间'].text() == '核定时间（去程）'

    snapshot = page.query.snapshot
    route = replace(snapshot.routes[0], direction=RouteDirection('roundtrip', 1, terminal_rule='depot_turnaround'))
    page.set_snapshot(replace(snapshot, routes=(route,)))
    assert page.show_route(20, page.save_token)
    assert [panel.direction_buttons[key].text() for key in buttons] == ['下行', '上行', '双向']

    page.set_snapshot(snapshot)
    assert page.show_route(20, page.save_token)
    assert [panel.direction_buttons[key].text() for key in buttons] == ['去程', '返程', '全程']
