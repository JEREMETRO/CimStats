"""Present the saved Cimod directional timetables on the existing line model."""

from collections import defaultdict
from json import loads

from display_rules import display_map_km, format_garage
from line_schedule import MINUTE_TICKS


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


def load_directional_line(profile, line, schedule_groups):
    if not profile or set(profile['directions']) != {'down', 'up'}:
        return
    company = line['公司名称']
    mode = line['运输制式']
    depots = tuple(format_garage(company, mode, depot['name'] or depot['number']) for depot in profile['depots'])
    directions = {}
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
    line['原生分向班表'] = dict(depots=depots, directions=directions, split=profile['split'],
                                  native_stop_ids=profile['native_stop_ids'], saved_ids=profile.get('saved_ids', profile['native_stop_ids']))
