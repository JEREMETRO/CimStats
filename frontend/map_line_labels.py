"""Resolve every map label from the complete line-query catalog."""
from collections import defaultdict
from collections.abc import Mapping

from line_names import line_name_map, route_name_row
from map_service_time import optional_integer


def resolve_line_labels(routes, *, lines=()):
    lines = tuple(lines)
    rows = defaultdict(list)
    for line in lines:
        identity = optional_integer(line.get('对象ID', line.get('原始字段', {}).get('对象ID')))
        if identity is not None:
            rows[identity].append(line)
    adapted = {}
    for route in routes or ():
        identity = route.get('id') if isinstance(route, Mapping) else route.id
        if identity is not None:
            matches = rows.get(identity, ())
            adapted[identity] = matches[0] if len(matches) == 1 else route_name_row(route)
    catalog = lines + tuple(row for identity, row in adapted.items() if len(rows.get(identity, ())) != 1) if lines else None
    return line_name_map(adapted, all_lines=catalog)


def geometry_line_labels(geometry, *, lines=()):
    snapshot = getattr(geometry, 'snapshot', geometry)
    return resolve_line_labels(getattr(snapshot, 'routes', ()), lines=lines)
