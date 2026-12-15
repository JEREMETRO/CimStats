"""Single-depot Cimod schedules must survive the legacy five-minute projection."""
from datetime import date
from hashlib import sha256
from struct import pack
from types import SimpleNamespace as Obj

import pytest

import cimod_timetable as ct
from build_line_workbook import group_rows, schedule_columns
from line_schedule import MINUTE_TICKS as M, weekly_vehicle_slots
from map_query import _day_entries
from test_line_schedule import session_fixture


def field(obj, name):
    return getattr(obj, name, None)


def native(days=30, minutes=(360, 370, 380, 390, 400, 410)):
    return Obj(m_activeDays=days, m_startTime=360*M, m_endTime=410*M, m_interval=10*M,
               m_preferSize=1, m_trainConfiguration=0,
               m_rows=[Obj(m_departure=t*M) for t in minutes])


def ring():
    stops = [Obj(m_objectID=i, GetType=lambda i=i: Obj(Name='DepotData' if i == 100 else 'StopData'))
             for i in (100, 101, 102)]
    return Obj(m_objectID=99, m_complete=True, m_type=Obj(m_id='bus'), m_depot=stops[0],
               m_stops=[Obj(m_stop=s) for s in stops], m_timeTables=[native()])


def save_fixture(tmp_path, *, legacy=False, legacy_city=False, empty=False):
    header = pack('<4siiIIIii3IB', b'B2TS', 4, 1, 99, 100, 0, -1, 3, 100, 101, 102, legacy)
    baseline = native()
    rows = baseline.m_rows
    original = (pack('<iiiqqqiIBi', 1, 30, 30, 360*M, 410*M, 10*M, 1, 0, 0, len(rows))
                + b''.join(pack('<q', row.m_departure) for row in rows))
    fine = pack('<qqiiIB', 360*M, 411*M, 17, 3, 9, 0)
    week = bytearray([7])
    for day in range(7):
        active = not empty and 1 <= day <= 4
        week.extend((day, active))
        if active:
            week.extend(fine)
    snapshot = header + bytes(48) + week + b'\0' + original + pack('<iB3s', 0, 3, b'bus')
    payload = (pack('<4sB4sqi', b'GBS1', 4, b'city', 1, len(snapshot))
               + snapshot + pack('<i4sB', 0, b'BSM1', legacy_city))
    target = tmp_path / 'city.save'
    target.write_bytes(b'save' + payload + ct.FOOTER.pack(len(payload), sha256(payload).digest(), ct.MAGIC))
    return target


def test_single_depot_uses_active_minutes_size_and_configuration_without_direction_tabs(tmp_path):
    path = save_fixture(tmp_path)
    schedules = ct.read_directional_timetables(path, map_name='city', save_ticks=1)
    line = ring()
    assert len(schedules[99].weeks) == 1
    assert ct.single_depot_tables(schedules, line, field, list) == (
        ct.ServiceTable(30, 360*M, 411*M, 17*M, 3, 9, (360*M, 377*M, 394*M, 411*M)),)
    assert ct.export_line_directional(schedules, line, field, list, lambda _: True) is None
    assert [t.ticks for t in ct.native_tables(line, field, list)] == [tuple(range(360*M, 411*M, 10*M))]
    with pytest.raises(ValueError, match='地图或时间'):
        ct.read_directional_timetables(path, map_name='other')
    with pytest.raises(ValueError, match='地图或时间'):
        ct.read_directional_timetables(path, save_ticks=2)


def test_single_depot_does_not_resurrect_old_rows_or_overwrite_a_new_native_edit(tmp_path):
    line = ring()
    schedules = ct.read_directional_timetables(save_fixture(tmp_path, empty=True))
    assert ct.single_depot_tables(schedules, line, field, list) == ()
    schedules = ct.read_directional_timetables(save_fixture(tmp_path))
    line.m_timeTables = [native(2, (365, 375)), native(28)]
    resolved = ct.single_depot_tables(schedules, line, field, list)
    assert {t.days: t.ticks for t in resolved} == {2: (365*M, 375*M), 28: (360*M, 377*M, 394*M, 411*M)}
    line.m_stops[1].m_stop.m_objectID = 400
    assert ct.single_depot_tables(schedules, line, field, list) is None
    for flags in ({'legacy': True}, {'legacy_city': True}):
        records = ct.read_directional_timetables(save_fixture(tmp_path, **flags))
        assert ct.single_depot_tables(records, ring(), field, list) is None


def test_ring_groups_keep_extra_departures_and_do_not_bridge_an_idle_period():
    rows = [ct.Departure(t*M, 2, 0, table) for t, table in ((367, 0), (367, 1), (384, 0), (1041, 0))]
    tables = ct._fine_tables([[], rows, rows, [], [], [], []])
    assert [(t.days, t.ticks) for t in tables] == [
        (6, (367*M, 384*M)), (6, (367*M,)), (6, (1041*M,))]


def session_line(tmp_path, monkeypatch, departures):
    return session_fixture(tmp_path, monkeypatch, departures=[
        {'发班_tick': str(t*M), '时刻表_运行日掩码': str(mask), '时刻表_首选车型': '3',
         '时刻表序号': str(index), '发班序号': '1'} for index, (mask, t) in enumerate(departures, 1)],
        line_extra={'Cimod环行班表': '1', '平均车辆需求数_缓存_fixed': '99999'})['lines'][0]


def test_ring_departs_on_exact_minutes_even_when_vehicle_counts_use_five_minute_slots(tmp_path, monkeypatch):
    departures = [(30, minute) for minute in (360, 377, 394, 411)]
    line = session_line(tmp_path, monkeypatch, departures)
    assert [r['display_time'] for r in line['班次']['周一至周四']] == ['06:00', '06:17', '06:34', '06:51']
    assert line['当日发班数'] == 4 and line['平均间隔'] == '17m0s'
    assert weekly_vehicle_slots(((mask, t*M) for mask, t in departures), 60*M) == (4, 97)
    assert line['平均车辆需求数'] == 97/1024


def test_ring_preserves_explicit_service_day_and_map_calendar_day(tmp_path, monkeypatch):
    line = session_line(tmp_path, monkeypatch, [(1, 1457), (2, 33), (2, 1438), (2, 1451)])
    assert [r['display_time'] for r in line['班次']['周一']] == ['00:33', '23:58', '次日00:11']
    assert sorted(int(r['发班_tick']) for r in _day_entries(line, date(2024, 1, 1))) == [17*M, 33*M, 1438*M]
    assert [int(r['发班_tick']) for r in _day_entries(line, date(2024, 1, 2))] == [11*M]


def test_workbook_uses_separate_columns_for_distinct_fine_weekdays():
    assert schedule_columns([{'运行日掩码': '127'}]) == ('周一至周四', '周五', '周六', '周日')
    columns = schedule_columns([{'运行日掩码': '2'}, {'运行日掩码': '28'}])
    grouped = group_rows([{'时刻表_运行日掩码': '2', '发班时间': '06:17'},
                          {'时刻表_运行日掩码': '28', '发班时间': '06:19'}], columns)
    assert [grouped[day][0]['发班时间'] for day in columns[:4]] == ['06:17', '06:19', '06:19', '06:19']
    assert all(not grouped[day] for day in columns[4:])


def test_upgrade_bypasses_legacy_sqlite_and_gzip_then_reuses_fine_snapshot(tmp_path, monkeypatch):
    from dataclasses import asdict, replace
    import gzip
    import json

    from map_geometry import MapGeometryService, SCHEMA_VERSION, snapshot_asset_signature
    from map_model import MapSnapshot
    from map_snapshot_store import load_snapshot, write_snapshot

    cache = tmp_path / 'map-snapshots'
    cache.mkdir()
    source = save_fixture(tmp_path)
    original = tmp_path / 'original.save'
    original.write_bytes(b'original game' * 10)
    signature = 'a' * 64
    assert snapshot_asset_signature(original, signature) == signature
    old = MapSnapshot(source_hash=sha256(source.read_bytes()).hexdigest(), asset_signature=signature,
                      schema_version=SCHEMA_VERSION, diagnostics=('legacy',))
    fine = replace(old, asset_signature=snapshot_asset_signature(source, signature), diagnostics=('fine',))
    assert len(fine.asset_signature) == 64 and fine.asset_signature != signature
    monkeypatch.setattr(MapGeometryService, '_asset_signature', lambda self, cancelled: signature)
    write_snapshot(cache, old)
    for snapshot in (old, fine):
        path = cache / f'{snapshot.source_hash}-{snapshot.asset_signature}-v{SCHEMA_VERSION}.json.gz'
        with gzip.open(path, 'wt', encoding='utf-8') as stream:
            json.dump(asdict(snapshot), stream)
    assert load_snapshot(MapGeometryService(cache), source, cache) == fine
    monkeypatch.setattr(MapGeometryService, 'load', lambda *args, **opts: pytest.fail('missed typed cache'))
    assert load_snapshot(MapGeometryService(cache), source, cache) == fine
