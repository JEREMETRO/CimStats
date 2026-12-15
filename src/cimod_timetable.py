"""Read Cimod's saved timetable snapshot without loading the game plug-in."""

from dataclasses import dataclass
from hashlib import sha256
from operator import is_
from pathlib import Path
from struct import Struct

from line_schedule import MINUTE_TICKS, STOP_GAP_TICKS

DAY = 1440 * MINUTE_TICKS
WEEK = 7 * DAY
MAX_PAYLOAD = 64 * 1024 * 1024
MAX_ROWS = 2_000_000
FOOTER = Struct('<q32s16s')
MAGIC = b'CIM2BUSSAVE00001'


@dataclass(frozen=True, slots=True)
class Departure:
    ticks: int
    size: int
    configuration: int
    table: int


@dataclass(frozen=True, slots=True)
class Period:
    start: int
    end: int
    interval: int
    size: int
    configuration: int
    imported: tuple[Departure, ...] | None = None
    pattern: tuple[Departure, ...] = ()


@dataclass(frozen=True, slots=True)
class DirectionalTimetable:
    main_depot_id: int
    secondary_depot_id: int
    split_index: int
    stop_ids: tuple[int, ...]
    vehicle_type: str
    weeks: tuple
    legacy_baseline: tuple


@dataclass(frozen=True, slots=True)
class ServiceTable:
    days: int
    start: int
    end: int
    interval: int
    size: int
    configuration: int
    ticks: tuple[int, ...]


class _Reader:
    def __init__(self, data):
        self.data = memoryview(data)
        self.offset = 0
        self.rows = 0

    @property
    def remaining(self):
        return len(self.data) - self.offset

    def read(self, size):
        if not 0 <= size <= self.remaining:
            raise ValueError('Cimod 班表数据长度无效')
        offset = self.offset
        self.offset += size
        return self.data[offset:self.offset]

    def fields(self, fmt):
        field = Struct('<' + fmt)
        return field.unpack(self.read(field.size))

    def count(self, limit, minimum_size):
        count, = self.fields('i')
        if not 0 <= count <= limit or count * minimum_size > self.remaining:
            raise ValueError('Cimod 班表记录数无效')
        return count

    def row_count(self, size, limit=65536):
        count = self.count(min(limit, MAX_ROWS - self.rows), size)
        self.rows += count
        return count

    def flag(self):
        flag, = self.fields('B')
        if flag > 1:
            raise ValueError('Cimod 班表标志无效')
        return bool(flag)

    def dotnet_string(self):
        count = 0
        for shift in range(0, 35, 7):
            digit, = self.fields('B')
            count |= (digit & 127) << shift
            if digit < 128:
                return self.read(count).tobytes().decode('utf-8')
        raise ValueError('Cimod 班表字符串长度无效')

    def finish(self):
        if self.remaining:
            raise ValueError('Cimod 班表数据尾部存在未知字段')


def _departures(reader):
    rows = tuple(Departure(*reader.fields('qiIi')) for _ in range(reader.row_count(20)))
    if any(not 0 <= row.ticks < 2 * DAY or row.table < 0 for row in rows):
        raise ValueError('Cimod 发车记录无效')
    return rows


def _period(reader, version):
    start, end, interval, size, configuration, kind = reader.fields('qqiiIB')
    if not 0 <= start <= end < 2 * DAY or end - start > DAY or interval < 0:
        raise ValueError('Cimod 班表时段无效')
    if not 0 <= kind <= (3 if version >= 4 else 2 if version >= 3 else 1):
        raise ValueError('Cimod 班表时段类型未知')
    if kind == 0:
        return Period(start, end, interval, size, configuration)
    rows = _departures(reader)
    if kind == 2:
        if len(rows) < 2:
            raise ValueError('Cimod 车型循环无效')
        return Period(start, end, interval, size, configuration, pattern=rows)
    if not 0 <= start < end <= DAY or start % MINUTE_TICKS or end % MINUTE_TICKS:
        raise ValueError('Cimod 原班表时段无效')
    if bool(rows) != bool(interval) or any(not start <= row.ticks % DAY < end for row in rows):
        raise ValueError('Cimod 原班表发车记录与时段不匹配')
    if kind == 3:
        _departures(reader)  # Saved editing basis, not the active dispatch rows.
    return Period(start, end, interval, size, configuration, imported=rows)


def _starts_at(period, ticks):
    if not period.interval:
        return False
    if period.imported is not None:
        return bool(period.imported and period.imported[0].ticks == ticks)
    return period.start == ticks


def _expand(periods, next_periods=()):
    rows = []
    for index, period in enumerate(periods):
        if not period.interval:
            continue
        if period.imported is not None:
            rows.extend(period.imported)
            continue
        shared = period.start != period.end and period.end >= DAY and any(
            _starts_at(other, period.end - DAY) for other in next_periods)
        for other_index, other in enumerate(periods):
            if index == other_index:
                continue
            shared |= period.start != period.end and _starts_at(other, period.end)
            if other.interval and other.imported is None and (
                    period.start == other.start or period.start < other.end and other.start < period.end):
                raise ValueError('Cimod 班表时段重叠')
        stop = period.end if shared else period.end + 1
        first_only, first_and_last = 2147483647, 2147483646
        times = range(period.start, stop, period.interval * MINUTE_TICKS)
        if period.interval in (first_only, first_and_last):
            times = ((period.start, period.end) if period.interval == first_and_last and
                     period.start < period.end < stop else (period.start,))
        for ordinal, ticks in enumerate(times):
            if period.pattern:
                match = period.pattern[ordinal % len(period.pattern)]
                size, configuration = match.size, match.configuration
            else:
                size, configuration = period.size, period.configuration
            rows.append(Departure(ticks, size, configuration, -1))
    rows.sort(key=lambda row: (row.ticks, row.table))
    if any(left.ticks == right.ticks and (left.table < 0 or left.table == right.table)
           for left, right in zip(rows, rows[1:])):
        raise ValueError('Cimod 班表发车记录重复')
    return tuple(rows)


def _week(reader, version, optional=False):
    count, = reader.fields('B')
    if optional and count == 0:
        return ()
    if count != 7:
        raise ValueError('Cimod 班表星期数量无效')
    week = {}
    for _ in range(count):
        day, periods = reader.fields('BB')
        if day in week or day >= 7 or periods > 32:
            raise ValueError('Cimod 班表星期或时段数无效')
        week[day] = tuple(_period(reader, version) for _ in range(periods))
    return tuple(_expand(week[day], week[(day + 1) % 7]) for day in range(7))


def _legacy_table(reader, *, snapshot):
    days, = reader.fields('i')
    if snapshot:
        group, = reader.fields('i')
        if group & ~127:
            raise ValueError('Cimod 原班表星期无效')
    start, end, interval, size, configuration = reader.fields('qqqiI')
    if snapshot:
        role, = reader.fields('B')
        if role > 5:
            raise ValueError('Cimod 原班表类型未知')
    rows = tuple(row[0] for row in Struct('<q').iter_unpack(reader.read(8 * reader.row_count(8))))
    if any(not 0 <= tick < 2 * DAY for tick in rows):
        raise ValueError('Cimod 原班表发车记录无效')
    return days, start, end, interval, size, configuration, tuple(sorted(set(rows)))


def _snapshot(data):
    reader = _Reader(data)
    magic, version = reader.fields('4si')
    if magic != b'B2TS' or not 1 <= version <= 4:
        raise ValueError('Cimod 班表版本不受支持')
    by_line, seen = {}, set()
    for _ in range(reader.count(32768, 75)):
        line, main, secondary, split = reader.fields('IIIi')
        count = reader.count(8192, 4)
        stops = tuple(row[0] for row in Struct('<I').iter_unpack(reader.read(4 * count)))
        legacy_mode = reader.flag()
        reader.read(48)  # Last / pending departure and ordinal in both directions.
        down = _week(reader, version)
        up = _week(reader, version, optional=not secondary)
        baseline = tuple(_legacy_table(reader, snapshot=True) for _ in range(reader.count(8192, 45)))
        if version >= 2:
            reader.read(12 * reader.count(65536, 12))  # Pre-conversion in-flight assignments.
        type_name = 'bus'
        if version >= 3:
            type_size, = reader.fields('B')
            if not 0 < type_size <= 128:
                raise ValueError('Cimod 班表制式无效')
            type_name = reader.read(type_size).tobytes().decode('utf-8')
        if line in seen:
            raise ValueError('Cimod 班表线路重复')
        seen.add(line)
        if secondary:
            if not main or main == secondary or not 0 < split < count or len(up) != 7:
                raise ValueError('Cimod 班表主副站无效')
            if any(len(a) != len(b) for a, b in zip(down, up)):
                raise ValueError('Cimod 双向班次不平衡')
        elif not main or split != -1 or up:
            raise ValueError('Cimod 单车库班表无效')
        if not legacy_mode:
            weeks = (down, up) if secondary else (down,)
            by_line[line] = DirectionalTimetable(main, secondary, split, stops, type_name, weeks, baseline)
    reader.finish()
    return by_line


def _envelope(payload, *, map_name=None, save_ticks=None):
    reader = _Reader(payload)
    marker, = reader.fields('4s')
    if marker not in (b'GBS1', b'GBS2'):
        raise ValueError('Cimod 班表存档扩展格式未知')
    original_map = reader.dotnet_string()
    clock, = reader.fields('q')
    if ((map_name is not None and original_map != map_name)
            or (save_ticks is not None and clock != save_ticks)):
        raise ValueError('Cimod 班表与存档地图或时间不符')
    schedules = _snapshot(reader.read(reader.count(MAX_PAYLOAD, 1)))
    for _ in range(reader.count(32768, 8)):
        reader.read(4)  # Archived line identity.
        for _ in range(reader.count(8192, 40)):
            _legacy_table(reader, snapshot=False)
    if marker == b'GBS2':
        for _ in range(reader.count(32768, 8)):
            reader.read(4)
            reader.read(12 * reader.count(65536, 12))
    if reader.remaining:
        city_marker, = reader.fields('4s')
        if city_marker != b'BSM1':
            raise ValueError('Cimod 城市班表模式格式未知')
        legacy_city = reader.flag()
    else:
        legacy_city = False
    reader.finish()
    return {} if legacy_city else schedules


def has_timetable_extension(path):
    with Path(path).open('rb') as stream:
        if stream.seek(0, 2) < FOOTER.size:
            return False
        stream.seek(-len(MAGIC), 2)
        return stream.read(len(MAGIC)) == MAGIC


def read_directional_timetables(path, *, map_name=None, save_ticks=None):
    """Read active Cimod schedules, with one or two directions per saved line."""
    with Path(path).open('rb') as stream:
        length = stream.seek(0, 2)
        if length < FOOTER.size:
            return {}
        stream.seek(-FOOTER.size, 2)
        size, digest, magic = FOOTER.unpack(stream.read(FOOTER.size))
        if magic != MAGIC:
            return {}
        if not 0 < size <= min(MAX_PAYLOAD, length - FOOTER.size):
            raise ValueError('Cimod 班表扩展长度无效')
        stream.seek(length - FOOTER.size - size)
        payload = stream.read(size)
        if sha256(payload).digest() != digest:
            raise ValueError('Cimod 班表扩展校验失败')
    return _envelope(payload, map_name=map_name, save_ticks=save_ticks)


def native_tables(line, field, array):
    """Read every ordinary row, including duplicate departures and disabled templates."""
    for table in array(field(line, 'm_timeTables')):
        days, start, end, interval, size, config = (
            int(field(table, key) or 0) for key in ('m_activeDays', 'm_startTime', 'm_endTime',
                                                    'm_interval', 'm_preferSize', 'm_trainConfiguration'))
        ticks = tuple(int(field(row, 'm_departure') or 0) for row in array(field(table, 'm_rows')))
        yield ServiceTable(days, start, end, interval, size, config, ticks)


def _baseline(tables):
    return tuple((t.days, t.start, t.end, t.interval, t.size, t.configuration, tuple(sorted(set(t.ticks))))
                 for t in tables)


def _active_tables(tables, day):
    return tuple(row[1:] for row in tables if row[0] & (1 << day) and row[-1])


def _fine_tables(week):
    """Mirror MakeNativeTables, combining identical days into weekday masks.

    A source index distinguishes simultaneous extra services. Keep shutdown
    gaps separate so that map service filters never span a break in service.
    """
    masks = {}
    for day, rows in enumerate(week):
        groups = {}
        segment = 0
        for index, row in enumerate(rows):
            if index and row.ticks - rows[index - 1].ticks >= STOP_GAP_TICKS:
                segment += 1
            groups.setdefault((segment, row.table, row.size, row.configuration), []).append(row.ticks)
        for (_, source, size, configuration), ticks in groups.items():
            key = source, size, configuration, tuple(ticks)
            masks[key] = masks.get(key, 0) | (1 << day)
    return tuple(ServiceTable(mask, ticks[0], ticks[-1],
                              ticks[1] - ticks[0] if len(ticks) > 1 else MINUTE_TICKS,
                              size, configuration, ticks)
                 for (_, size, configuration, ticks), mask in masks.items())


def directional_vehicle_needs(weeks, duties):
    """Apply Cimod's exact weekly checkout/return occupancy to both depots."""
    if not any(rows for week in weeks for rows in week):
        return {'peak': 0, 'average_1024': 0}
    if not duties or any(lead < 0 or duration <= 0 for lead, duration in duties):
        return None
    changes = []
    active = occupied = 0
    for week, (lead, duration) in zip(weeks, duties):
        cycles, remainder = divmod(duration, WEEK)
        for day, rows in enumerate(week):
            for row in rows:
                start = (day * DAY + row.ticks - lead) % WEEK
                occupied += duration
                active += cycles
                if remainder:
                    end = start + remainder
                    active += int(end >= WEEK)
                    changes.extend(((start, 1), (end % WEEK, -1)))
    peak = active
    for _, change in sorted(changes):  # Return releases the vehicle before a simultaneous dispatch.
        active += change
        peak = max(peak, active)
    return {'peak': peak, 'average_1024': occupied * 1024 // WEEK}


def _saved_geometry(slots, calls, field, array):
    from map_route_metrics import saved_leg_map_length

    if not calls:
        return dict(map_length=None, duration_ticks=None, station_count=0, passenger_bounds=None)
    first, last = calls[0], calls[-1]
    legs = slots[first:last]
    facts = dict(station_count=len(calls), passenger_bounds=(first, last))
    if any(field(slot, 'm_pathDirty') is not False for slot in legs):
        return dict(map_length=None, duration_ticks=None, **facts)
    lengths = [saved_leg_map_length(field(slot, 'm_path'), field, array) for slot in legs]
    length = sum(lengths) if all(value is not None for value in lengths) else None
    offsets = [field(slot, 'm_timeOffset') for slot in slots[first:last+1]]
    duration = None
    if (all(offset is not None and int(offset) >= 0 for offset in offsets)
            and all(int(a) <= int(b) for a, b in zip(offsets, offsets[1:]))):
        delta = int(offsets[-1]) - int(offsets[0])
        if delta > 0 or length == 0:
            duration = delta
    return dict(map_length=length, duration_ticks=duration, **facts)


def _match_stops(record, line, field, array, same_object):
    """Validate the complete native stop order before accepting either kind of schedule."""
    if field(line, 'm_complete') is not True:
        return None
    split = record.split_index
    slots = array(field(line, 'm_stops'))
    stops = [field(slot, 'm_stop') for slot in slots]
    depot = field(line, 'm_depot')
    main = stops[0] if stops else None
    if (len(stops) < 2 or len(stops) != len(record.stop_ids) or any(stop is None for stop in stops)
            or str(field(field(line, 'm_type'), 'm_id') or '') != record.vehicle_type
            or record.stop_ids[0] != record.main_depot_id
            or not same_object(depot, main)
            or main.GetType().Name != 'DepotData'
            or (split >= 0 and (split >= len(stops) or record.stop_ids[split] != record.secondary_depot_id))):
        return None
    # The original offline deserializer leaves the registered ID of a
    # DepotData at zero. Match the game's object references and exact split
    # occurrence as well as every native stop ID that survived deserialization.
    depots_by_slot = [stop.GetType().Name == 'DepotData' for stop in stops]
    native_split = next((i for i, stop in enumerate(stops)
                         if depots_by_slot[i] and not same_object(depot, stop)), -1)
    saved_ids = tuple(int(field(stop, 'm_objectID') or 0) for stop in stops)
    if native_split != split or any(actual != expected and (actual != 0 or not is_depot)
                                   for actual, expected, is_depot in zip(saved_ids, record.stop_ids, depots_by_slot)):
        return None
    return slots, stops, depots_by_slot, saved_ids


def single_depot_tables(timetables, line, field, array, *, same_object=is_, original=None):
    """Resolve a single-depot line without promoting it to a two-direction profile.

    None selects the original native tables. An empty tuple is an explicitly
    empty fine schedule and must never bring the compatibility rows back.
    """
    record = timetables.get(int(field(line, 'm_objectID') or 0)) if timetables else None
    if record is None or record.secondary_depot_id or not _match_stops(record, line, field, array, same_object):
        return None
    if original is None:
        original = tuple(native_tables(line, field, array))
    projected = _baseline(original)
    week = list(record.weeks[0])
    # A later edit in the original game supersedes only the days it changed.
    for day in range(7):
        if _active_tables(projected, day) != _active_tables(record.legacy_baseline, day):
            week[day] = sorted((Departure(tick, table.size, table.configuration, index)
                                for index, table in enumerate(original) if table.days & (1 << day)
                                for tick in table.ticks), key=lambda row: (row.ticks, row.table))
    return _fine_tables(week)


def export_line_directional(timetables, line, field, array, can_stop_here, *, same_object=is_, duty_times=None):
    """Bind a dual-depot record to the exact serialized line, then project native facts."""
    record = timetables.get(int(field(line, 'm_objectID') or 0)) if timetables else None
    if record is None or not record.secondary_depot_id:
        return None
    matched = _match_stops(record, line, field, array, same_object)
    if matched is None:
        return None
    slots, stops, depots_by_slot, saved_ids = matched
    split = record.split_index
    projected = _baseline(native_tables(line, field, array))
    if any(_active_tables(projected, day) != _active_tables(record.legacy_baseline, day) for day in range(7)):
        # Original game's editor can leave a stale extension. Its compatibility
        # schedule then wins on load, so don't present the stale paired plan.
        return None
    depots = []
    directions = {}
    for direction, start, end, week in zip(('down', 'up'), (0, split), (split, len(stops)), record.weeks):
        this_depot = stops[start]
        depots.append(dict(name=str(field(this_depot, 'm_name') or ''),
                           number=int(field(this_depot, 'm_number') or 0)))
        statuses = [False if depots_by_slot[i] else can_stop_here(stops[i]) for i in range(start+1, end)]
        calls = [i for i, stops_here in enumerate(statuses, start+1) if stops_here is True]
        metrics = (_saved_geometry(slots, calls, field, array) if all(value is not None for value in statuses)
                   else dict(map_length=None, duration_ticks=None, station_count=None))
        schedules = [[[row.ticks, row.size, row.configuration, row.table] for row in day] for day in week]
        directions[direction] = dict(**metrics, week=schedules)
    duties = duty_times(line, slots, split) if duty_times is not None else None
    return dict(split=split, native_stop_ids=record.stop_ids, saved_ids=saved_ids, depots=depots,
                directions=directions, vehicle_needs=directional_vehicle_needs(record.weeks, duties))
