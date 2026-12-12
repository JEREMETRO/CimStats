"""Present the saved Cimod directional timetables on the existing line model."""

from collections import defaultdict
from json import loads

from display_rules import display_map_km, format_garage
from line_schedule import MINUTE_TICKS, STOP_GAP_TICKS, interval_text


def line_direction_data(line):
    profile = line.get('原生分向班表') if line else None
    return profile if profile and set(profile.get('directions', ())) == {'down', 'up'} else None


def profile_matches_route(profile, route):
    """Bind simulated observations to the saved order, including repeated stops."""
    if not profile or route is None:
        return False
    ids = profile['native_stop_ids']
    saved = profile.get('saved_ids', ids)
    observed = (route.depot_id, *route.stop_ids)
    return (len(ids) == len(observed)
            and route.direction.kind == 'roundtrip' and route.direction.terminal_index == profile['split'] - 1
            and all(actual == declared or stored == 0 and actual is not None and actual < 0
                    for actual, declared, stored in zip(observed, ids, saved)))


def _entries(week):
    """Merge identical daily rows by mask without erasing equal-time native records."""
    masks = defaultdict(int)
    for day, rows in enumerate(week):
        for tick, size, config, table in rows:
            masks[tick, size, config, table] |= 1 << day
    return [
        {'发班_tick': ticks, '首选车型': size, '列车配置': config, '时刻表序号': table,
         '运行日掩码': mask, 'native_operating_day': True}
        for (ticks, size, config, table), mask in sorted(masks.items(), key=lambda item: (item[0][0], item[0][3]))
    ]


def load_directional_profiles(export_dir):
    path = export_dir / 'cimod-directional-timetables.json'
    if not path.is_file():
        return {}
    try:
        return loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def load_directional_line(profile, line, schedule_groups, *, operating_date=None):
    if not profile or set(profile['directions']) != {'down', 'up'}:
        return
    company = line['公司名称']
    mode = line['运输制式']
    depots = tuple(format_garage(company, mode, depot['name'] or depot['number']) for depot in profile['depots'])
    day = (operating_date.weekday() + 1) % 7 if operating_date is not None else None
    directions = {}
    intervals = []
    for side, data in profile['directions'].items():
        days, groups, prepared = schedule_groups(_entries(data['week']))
        length = data['map_length']
        km = display_map_km(length / 1024000) if length is not None else None
        ticks = data['duration_ticks']
        minutes = None if ticks is None else ticks / MINUTE_TICKS
        directions[side] = {
            '班次': groups, '显示日组': days, '时刻表': prepared,
            '地图里程': km, '单程时间': minutes, '站点数': data['station_count'],
            '核定速度': km * 60 / minutes if km is not None and minutes else None,
            'week': data['week'],
        }
        if day is not None:
            daily_rows = data['week'][day]
            gaps = [right[0] - left[0] for left, right in zip(daily_rows, daily_rows[1:])
                    if right[0] - left[0] < STOP_GAP_TICKS]
            mean = sum(gaps) / len(gaps) / MINUTE_TICKS if gaps else None
            directions[side].update(当日发班数=len(daily_rows), 平均间隔=interval_text(mean))
            intervals.extend(gaps)
    line['原生分向班表'] = dict(depots=depots, directions=directions, split=profile['split'],
                                  native_stop_ids=profile['native_stop_ids'], saved_ids=profile.get('saved_ids', profile['native_stop_ids']),
                                  operating_weekday=day)
    if day is not None:
        counts = [(facts['当日发班数'], facts) for facts in directions.values()]
        count = sum(n for n, _ in counts)
        mean_interval = sum(intervals) / len(intervals) / MINUTE_TICKS if intervals else None
        passenger = line['今日客流']
        totals = {}
        for field, label, digits in (('单程时间', '行车总时间', 2), ('地图里程', '行车总里程', 6)):
            totals[label] = (None if any(n and facts[field] is None for n, facts in counts)
                             else round(sum(n * facts[field] for n, facts in counts if n), digits))
        km = totals['行车总里程']
        need = profile.get('vehicle_needs') or {}
        avg = need.get('average_1024')
        line.update(totals, 当日发班数=count, 已确认当日发班数=count,
                    班次数据完整=True, 运行日未知班次=[], 班次诊断=[],
                    今日平均单班人次=round(passenger / count, 2) if count else 0,
                    今日平均车公里人次=round(passenger / km, 2) if km else None if km is None else 0,
                    理论最大车辆需求数=need.get('peak'),
                    平均车辆需求数=avg / 1024 if avg is not None else None,
                    平均间隔=interval_text(mean_interval),
                    当日发班数Tooltip='模拟当日上下行客运班次合计。',
                    平均车辆需求数Tooltip='按双向班表计算的周平均车辆需求。')
