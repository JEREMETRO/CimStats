"""Shared line names for queries, maps, and trip views."""
import re
from collections import defaultdict
from collections.abc import Mapping

from display_rules import display_mode, format_line_name

_KNOWN_MODES = frozenset(('有轨电车', '无轨电车', '地铁', '单轨', '水上巴士'))
_NUMBERED_MODES = _KNOWN_MODES | {'公交'}


def _numbered_line_name(line):
    """Recognize whole numbered templates only, never digits inside a custom name."""
    mode = display_mode(line.get('运输制式', ''))
    name = str(line.get('线路名称') or '').strip()
    if not name:
        number = line.get('线路号')
        name = str(number) if number is not None and number != '' else ''
    marked = re.fullmatch(r'(?:\d+[A-Za-z]?(?:(?:路|号线)\s*·?|\s*·)\s*)?\*\s*(.+)', name)
    if marked and re.search(r'[\u3400-\u9fff]', marked[1]):
        return mode, marked[1], None
    raw_mode = str(line.get('运输制式') or '').strip()
    prefixes = {mode, raw_mode}
    if mode == '单轨':
        prefixes.add('单轨列车')
    prefix = next((value for value in sorted(prefixes, key=len, reverse=True)
                   if value and name.startswith(value)), '')
    candidate = name[len(prefix):].strip() if prefix else name
    match = re.fullmatch(r'(\d+[A-Za-z]?)(路|号线)?', candidate)
    return mode, name, match.groups() if match else None


def _line_company_identity(line):
    identity = line.get('公司标识')
    if identity is not None and identity != '':
        return ('id', str(identity))
    return ('name', str(line.get('原始公司名称') or line.get('公司名称') or ''))


def _display_name(parts, modes=()):
    mode, original, numbered = parts
    if numbered is None:
        return original
    identifier, suffix = numbered
    if mode == '公交':
        # Letter route codes already carry their established identity, e.g. 812E.
        return identifier if not identifier.isdigit() and suffix is None else identifier + '路'
    if mode not in _KNOWN_MODES:
        return original
    if any(other != mode for other in modes):
        return mode + identifier + '号线'
    if mode in ('地铁', '单轨') and identifier.isdigit():
        return identifier + '号线'
    return identifier + (suffix or ('路' if identifier.isdigit() else ''))


def _number_key(line, parts):
    mode, _, numbered = parts
    if numbered is not None and mode in _NUMBERED_MODES:
        return _line_company_identity(line), numbered[0].casefold()
    return None


def line_query_name(line, all_lines=None):
    """Display one route using the complete save's company context."""
    parts = _numbered_line_name(line)
    key = _number_key(line, parts)
    if key is None or parts[0] == '公交':
        return _display_name(parts)
    company, _ = key
    candidates = (_numbered_line_name(other) for other in all_lines or ()
                  if _line_company_identity(other) == company)
    modes = (mode for mode, _, numbered in candidates
             if mode in _NUMBERED_MODES and numbered is not None and numbered[0].casefold() == key[1])
    return _display_name(parts, modes)


def line_name_map(rows, *, all_lines=None):
    """Resolve an entire identity catalog with one numbering index."""
    parsed = {identity: (row, _numbered_line_name(row)) for identity, row in rows.items()}
    catalog = parsed.values() if all_lines is None else ((row, _numbered_line_name(row)) for row in all_lines)
    modes = defaultdict(set)
    for row, parts in catalog:
        key = _number_key(row, parts)
        if key is not None:
            modes[key].add(parts[0])
    return {identity: _display_name(parts, modes.get(_number_key(row, parts), ()))
            for identity, (row, parts) in parsed.items()}


def route_name_row(route):
    """Adapt a native route, map catalog row or live route to display fields."""
    field = route.get if isinstance(route, Mapping) else lambda name, default=None: getattr(route, name, default)
    number = field('number')
    raw = field('raw_name') if number is not None else None
    name = str((field('name', '') if raw is None else raw) or '').strip()
    if number is not None:
        if name == f'{number}·':
            name = str(number)
        if '·' not in name:
            name = format_line_name(number, name)
    return {'线路名称': name, '线路号': number, '运输制式': field('mode', ''),
            '公司标识': field('company_id'), '公司名称': field('company_name', '')}
