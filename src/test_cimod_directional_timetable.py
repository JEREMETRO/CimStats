from datetime import date
from hashlib import sha256
from struct import pack

import pytest

from cimod_timetable import (
    DAY, FOOTER, MAGIC, MINUTE_TICKS, Departure, Period, _expand,
    directional_vehicle_needs, read_directional_timetables,
)
from line_cimod_schedule import load_directional_line
from report_model import _schedule_groups


def test_cimod_save_partitions_preserve_over_midnight_and_equal_time_rows(tmp_path):
    def period(start, end, interval, *imported):
        value = pack('<qqiiIB', start * MINUTE_TICKS, end * MINUTE_TICKS, interval, 1, 7, bool(imported))
        return value if not imported else value + pack('<i', len(imported)) + b''.join(
            pack('<qiIi', tick * MINUTE_TICKS, size, 7, table) for tick, size, table in imported)

    def week(*sunday):
        return bytes((7, 0, len(sunday))) + b''.join(sunday) + b''.join(bytes((d, 0)) for d in range(1, 7))

    stations = (100, 101, 102, 200, 201, 202)
    header = pack('<4siiIIIii6IB', b'B2TS', 4, 1, 99, 100, 200, 3, len(stations), *stations, 0)
    schedules = (header + bytes(48)
                 + week(period(0, 60, 10, (15, 1, 0), (15, 2, 1)), period(1440, 1440, 1))
                 + week(period(1437, 1443, 3)) + pack('<iiB3s', 0, 0, 3, b'bus'))
    payload = pack('<4sB4sqi', b'GBS1', 4, b'city', 1, len(schedules)) + schedules + pack('<i', 0) + b'BSM1\0'
    target = tmp_path / 'city.save'
    target.write_bytes(b'native-save' + payload + FOOTER.pack(len(payload), sha256(payload).digest(), MAGIC))

    record = read_directional_timetables(target)[99]
    assert record.stop_ids == stations and record.split_index == 3
    assert [row.ticks for row in record.weeks[0][0]] == [15 * MINUTE_TICKS, 15 * MINUTE_TICKS, DAY]
    assert [row.size for row in record.weeks[0][0]] == [1, 2, 1]
    assert [row.ticks for row in record.weeks[1][0]] == [m * MINUTE_TICKS for m in (1437, 1440, 1443)]

    line = {'公司名称': '甲公司', '运输制式': '公交'}
    load_directional_line({
        'split': 3, 'native_stop_ids': stations, 'depots': [{'name': '甲站', 'number': 1}, {'name': '乙站', 'number': 2}],
        'directions': {side: dict(map_length=1024000, duration_ticks=3*MINUTE_TICKS, station_count=2,
                                 week=[[(row.ticks, row.size, row.configuration, row.table) for row in day]
                                       for day in week])
                       for side, week in zip(('down', 'up'), record.weeks)},
    }, line, _schedule_groups)
    choices = line['原生分向班表']['directions']
    assert [row['display_time'] for row in choices['down']['班次']['周日']] == ['00:15', '00:15', '次日00:00']
    assert [row['display_time'] for row in choices['up']['班次']['周日']] == ['23:57', '次日00:00', '次日00:03']
    assert choices['up']['核定速度'] == 40

    target.write_bytes(target.read_bytes().replace(b'city', b'town'))
    with pytest.raises(ValueError, match='校验失败'):
        read_directional_timetables(target)


def test_dual_line_daily_totals_use_the_same_passenger_departures_as_both_direction_tabs():
    minute = MINUTE_TICKS
    monday_down = [[20 * minute, 1, 0, 0], [20 * minute, 1, 0, 1]]
    monday_up = [[15 * minute, 1, 0, 0], [25 * minute, 1, 0, 0], [DAY + minute, 1, 0, 0]]
    profile = {
        'split': 3, 'native_stop_ids': (10, 11, 12, 20, 21, 22),
        'depots': [{'name': '甲站', 'number': 1}, {'name': '乙站', 'number': 2}],
        'directions': {
            side: dict(map_length=length, duration_ticks=duration * minute, station_count=2,
                       week=[[], rows, [], [], [], [], []])
            for side, length, duration, rows in (
                ('down', 1024000, 12, monday_down), ('up', 2048000, 18, monday_up))
        },
        'vehicle_needs': {'peak': 3, 'average_1024': 512},
    }
    line = {'公司名称': '甲公司', '运输制式': '公交', '今日客流': 24, '当日发班数': 99,
            '理论最大车辆需求数': 90, '平均车辆需求数': 60}
    load_directional_line(profile, line, _schedule_groups, operating_date=date(2013, 7, 1))
    assert line['当日发班数'] == line['已确认当日发班数'] == 5
    assert line['行车总时间'] == 78
    assert line['行车总里程'] == 16
    assert line['今日平均单班人次'] == 4.8
    assert line['理论最大车辆需求数'] == 3
    assert line['平均车辆需求数'] == .5
    directions = line['原生分向班表']['directions']
    assert [branch['当日发班数'] for branch in directions.values()] == [2, 3]
    assert [branch['时刻表']['周一']['count'] for branch in directions.values()] == [2, 3]


def test_cimod_fleet_releases_a_vehicle_before_simultaneous_checkout_across_week_boundary():
    row = lambda minute: Departure(minute * MINUTE_TICKS, 1, 0, 0)
    down = [[row(5)], [], [], [], [], [], []]
    up = [[], [], [], [], [], [], [row(1435)]]
    duties = ((5 * MINUTE_TICKS, 60 * MINUTE_TICKS), (0, 5 * MINUTE_TICKS))
    assert directional_vehicle_needs((down, up), duties) == {'peak': 1, 'average_1024': 6}


def test_cimod_fixed_endpoints_and_next_operating_day_boundary():
    hour = 60 * MINUTE_TICKS
    rows = _expand((Period(DAY-hour, DAY, 2147483646, 1, 0),),
                   (Period(0, hour, 30, 1, 0),))
    assert [row.ticks for row in rows] == [DAY-hour]
    assert [row.ticks for row in _expand((Period(0, hour, 2147483646, 1, 0),))] == [0, hour]
