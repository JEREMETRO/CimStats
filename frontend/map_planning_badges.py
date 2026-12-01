"""Transport-colored badges shared by the itinerary and its map labels."""
from math import ceil

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainterPath, QPen

from stats_typography import ui_font
import stats_tokens as tokens


ENDPOINT_COLORS = {'起点': tokens.ERROR_COLOR, '终点': '#00875A'}


def _filled_arrows(*polygons):
    path = QPainterPath()
    for points in polygons:
        path.moveTo(*points[0])
        for point in points[1:]:
            path.lineTo(*point)
        path.closeSubpath()
    return path


_UP_ARROW = ((6, 1), (11, 6), (7.5, 6), (7.5, 11), (4.5, 11), (4.5, 6), (1, 6))
_ROLES = {
    '上车': _filled_arrows(_UP_ARROW),
    '下车': _filled_arrows(tuple((x, 12 - y) for x, y in _UP_ARROW)),
    '换乘': _filled_arrows(
        ((1, 2.4), (7.4, 2.4), (7.4, .6), (11, 3.5), (7.4, 6.4), (7.4, 4.6), (1, 4.6)),
        ((11, 7.4), (4.6, 7.4), (4.6, 5.6), (1, 8.5), (4.6, 11.4), (4.6, 9.6), (11, 9.6)),
    ),
}


def _luminance(color):
    channels = color.getRgbF()[:3]
    linear = (value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4 for value in channels)
    return sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))


def _contrast(first, second):
    a, b = sorted((_luminance(first), _luminance(second)))
    return (b + .05) / (a + .05)


def planning_badge_width(text, role=''):
    metrics = QFontMetricsF(ui_font(tokens.FONT_SIZE_CAPTION, 600))
    return ceil(metrics.horizontalAdvance(text)) + 14 + (16 if role in _ROLES else 0)


def paint_planning_role(painter, rect, role, color):
    icon = _ROLES.get(role)
    if icon is None:
        return
    accent = QColor(color)
    if _contrast(accent, QColor(tokens.CARD_BG)) < 3:
        accent = QColor(tokens.TEXT_PRIMARY)
    painter.save()
    painter.translate(rect.topLeft())
    painter.scale(rect.width() / 12, rect.height() / 12)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(accent)
    painter.drawPath(icon)
    painter.restore()


def paint_planning_badge(painter, rect, text, color, *, line=False, role='', endpoint=False):
    color = QColor(color)
    white, ink = QColor(tokens.CARD_BG), QColor(tokens.TEXT_PRIMARY)
    painter.setPen(QPen(color, 1))
    painter.setBrush(color if line else white)
    radius = rect.height() / 2 if endpoint else tokens.RADIUS_CONTROL
    painter.drawRoundedRect(rect, radius, radius)
    text_area = rect.adjusted(6, 0, -6, 0)
    if role in _ROLES:
        icon_area = QRectF(text_area.x(), rect.center().y() - 6, 12, 12)
        paint_planning_role(painter, icon_area, role, color)
        text_area.adjust(16, 0, 0, 0)
    painter.setFont(ui_font(tokens.FONT_SIZE_CAPTION, 600))
    metrics = QFontMetricsF(painter.font(), painter.device())
    text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, max(0., text_area.width()))
    painter.setPen(max((white, ink), key=lambda foreground: _contrast(color, foreground)) if line else ink)
    painter.drawText(text_area, Qt.AlignmentFlag.AlignCenter, text)
