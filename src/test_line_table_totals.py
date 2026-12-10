from decimal import Decimal

from line_table_totals import parsed_line_totals


def test_parsed_line_totals_use_matched_plan_and_passenger_operands():
    totals = parsed_line_totals([
        {'地图里程': 2, '当日发班数': 2, '单程时间': 6, '今日客流': 8, '每周收入': 0},
        {'地图里程': 3, '当日发班数': 10, '单程时间': 9, '今日客流': 28},
        {'地图里程': None, '当日发班数': 3, '单程时间': 20, '今日客流': 0},
        {'地图里程': 6, '当日发班数': 4, '单程时间': 0, '今日客流': None},
        {'今日客流': 5, '当日发班数': 0, '地图里程': 0}
    ])
    assert totals['地图里程'] == Decimal('2.75') and totals['当日发班数'] == 19
    assert totals['今日客流'] == 41
    assert totals['每周收入'] == 0 and totals['每周支出'] is None
    assert totals['单程时间'] == Decimal(162) / 15
    assert totals['核定速度'] == Decimal(2040) / 102
    assert totals['今日平均单班人次'] == Decimal(36) / 15
    assert totals['今日平均车公里人次'] == Decimal(36) / 34
    assert parsed_line_totals([{'地图里程': None}])['地图里程'] is None
