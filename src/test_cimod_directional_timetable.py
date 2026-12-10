from hashlib import sha256
from struct import pack

import pytest

from cimod_timetable import DAY, FOOTER, MAGIC, MINUTE_TICKS, read_directional_timetables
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
