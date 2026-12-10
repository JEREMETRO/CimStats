"""Timetable periods shared by parsed day groups and simulated operating days."""

WEEKEND_PEAK_MINUTES=(10*60+30,17*60+30)

PERIOD_RULES = {
    'morning_peak': (('07:30', '09:30'),),
    'evening_peak': (('17:00', '19:30'),),
    'peak': (('07:30', '09:30'), ('17:00', '19:30')),
    'offpeak': (('05:30', '07:30'), ('09:30', '17:00'), ('19:30', '24:00')),
    'night': (('00:00', '05:30'),),
}
PERIOD_LABELS = {'morning_peak': '早高峰', 'evening_peak': '晚高峰',
                 'peak': '高峰', 'offpeak': '平峰', 'night': '夜间'}


def _weekend_period_rules():
    first,last=WEEKEND_PEAK_MINUTES
    def clock(minute):return f'{minute//60:02d}:{minute%60:02d}'
    return {'peak':((clock(first),clock(last)),),
            'offpeak':((PERIOD_RULES['night'][0][1],clock(first)),(clock(last),'24:00')),
            'night':PERIOD_RULES['night']}


def period_rules_for_day(day,rules=None):
    if rules is not None:return rules
    return _weekend_period_rules() if day.weekday()>=5 else PERIOD_RULES


def period_rules_for_group(group,rules=None):
    if rules is not None:return rules
    return _weekend_period_rules() if group in ('周六','周日','周末','周六至周日','周六、周日') else PERIOD_RULES


def period_layout(rules):
    return ('single_peak' if rules.get('peak') and not (rules.get('morning_peak') or rules.get('evening_peak'))
            else 'split_peak')
