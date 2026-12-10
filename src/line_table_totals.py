"""Line table totals computed from each metric's original observations."""
from decimal import Decimal, InvalidOperation


def aggregate_line_totals(rows, *, sum_fields, ratios, max_fields=(), fixed_denominators=None):
    rows = tuple(rows)
    fixed_denominators = fixed_denominators or {}
    result = {}
    for field in sum_fields:
        values = [value for cells, _ in rows if (value := cells.get(field)) is not None]
        result[field] = sum(values) if values else None
    # Map kilometres describe a typical line among the filtered records.
    distances = [distance for cells, _ in rows if (distance := cells.get('地图里程')) is not None]
    result['地图里程'] = sum(distances) / len(distances) if distances else None
    for field in max_fields:
        result[field] = max((value for cells, _ in rows if (value := cells.get(field)) is not None),
                            default=None)
    for field, pair_key in ratios.items():
        pairs = [pair for _, evidence in rows
                 if (pair := evidence.get(pair_key)) is not None and pair[1] > 0]
        if not pairs:
            result[field] = None
            continue
        numerator = sum(value for value, _ in pairs)
        denominator = (fixed_denominators[field] if field in fixed_denominators
                       else sum(weight for _, weight in pairs))
        result[field] = numerator / denominator
    return result


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


_PARSED_SUM_FIELDS = ('折算里程', '当日发班数', '理论最大车辆需求数',
                      '今日客流', '每周收入', '每周支出')
_PARSED_RATIOS = ('单程时间', '核定速度', '今日平均单班人次', '今日平均车公里人次')


def parsed_line_totals(rows):
    def with_observations(row):
        numbers = {field: _number(row.get(field)) for field in (*_PARSED_SUM_FIELDS, '地图里程', '单程时间')}
        runs, duration, distance, riders = (numbers[field] for field in
                                          ('当日发班数', '单程时间', '地图里程', '今日客流'))
        pairs = {}
        if runs is not None and runs > 0:
            if duration is not None and duration > 0:
                pairs['单程时间'] = runs * duration, runs
                if distance is not None and distance > 0:
                    pairs['核定速度'] = runs * distance * 60, runs * duration
            if riders is not None:
                pairs['今日平均单班人次'] = riders, runs
                if distance is not None and distance > 0:
                    pairs['今日平均车公里人次'] = riders, runs * distance
        return numbers, pairs

    return aggregate_line_totals(map(with_observations, rows), sum_fields=_PARSED_SUM_FIELDS,
                                 ratios={field: field for field in _PARSED_RATIOS})
