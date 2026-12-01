"""Screen-space labels for the confirmed stops and lines of one itinerary."""
from bisect import bisect_left
from dataclasses import dataclass
from itertools import accumulate
from math import ceil

from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainterPath, QPainterPathStroker, QPen

from map_planning_badges import ENDPOINT_COLORS, paint_planning_badge, planning_badge_width
from stats_typography import ui_font
import stats_tokens as tokens


@dataclass(frozen=True)
class JourneyStop:
    id: int
    name: str
    position: tuple[float, float, float]
    role: str = ''


def _distance(a, b):
    return QLineF(a, b).length()


def _visible_intervals(paths, rect):
    corners = (rect.topLeft(), rect.topRight(), rect.bottomRight(), rect.bottomLeft())
    edges = tuple(QLineF(a, b) for a, b in zip(corners, corners[1:] + corners[:1]))
    for path in paths:
        for a, b in zip(path, path[1:]):
            if (max(a.x(), b.x()) < rect.left() or min(a.x(), b.x()) > rect.right()
                    or max(a.y(), b.y()) < rect.top() or min(a.y(), b.y()) > rect.bottom()):
                continue
            visible = [point for point in (a, b) if rect.contains(point)]
            if len(visible) < 2:
                line = QLineF(a, b)
                for edge in edges:
                    kind, point = line.intersects(edge)
                    if kind == QLineF.IntersectionType.BoundedIntersection:
                        visible.append(point)
                visible.sort(key=lambda point: _distance(a, point))
            if len(visible) >= 2 and (length := _distance(visible[0], visible[-1])):
                yield visible[0], visible[-1], length


def _line_anchors(paths, rect):
    visible = tuple(_visible_intervals(paths, rect))
    if not visible:
        return
    ends = tuple(accumulate(interval[2] for interval in visible))
    length = ends[-1]
    middle = min(20, max(4, ceil(length / 44)))
    count = 2 * middle + 1
    for index in sorted(range(count), key=lambda i: abs(i - middle)):
        travel = length * (index + .5) / count
        interval = bisect_left(ends, travel)
        a, b, size = visible[interval]
        offset = travel - (ends[interval - 1] if interval else 0)
        yield a + (b - a) * (offset / size)


def _edge_slides(size):
    middle = size / 2
    for step in range(8, ceil(middle), 8):
        yield -middle - step
        yield -middle + step
    yield -size
    yield 0


def _ride_clearance(entries):
    path = QPainterPath()
    for _, paths in entries:
        for line in paths:
            if len(line) < 2:
                continue
            path.moveTo(line[0])
            for point in line[1:]:
                path.lineTo(point)
    stroker = QPainterPathStroker()
    # Include the selected ride's white outline and space beyond its edge.
    stroker.setWidth(12)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return stroker.createStroke(path)


class PlanningLabels:
    def __init__(self, canvas, endpoints, entries, selected, exclusions):
        self.canvas_zoom = canvas.zoom
        self.rect = QRectF(canvas.rect()).adjusted(4, 4, -4, -4)
        self.occupied = list(exclusions)
        self.labels = []
        self.dots = []
        self._marker_boxes = []
        self.font = ui_font(tokens.FONT_SIZE_CAPTION, 600)
        self.metrics = QFontMetricsF(self.font)
        self.ride_clearance = _ride_clearance(entries)
        self._layout(canvas, endpoints, entries, selected)

    def _layout(self, canvas, endpoints, entries, selected):
        endpoint_labels = []
        for building, name in zip(endpoints, ('起点', '终点')):
            if building is not None:
                point = canvas.world_to_screen(building.position)
                if self.rect.contains(point):
                    self._dot(point, ENDPOINT_COLORS[name], 5, True)
                    endpoint_labels.append((point, name))

        # A stop can be visited twice or be shared by adjacent legs. Retain
        # one marker for that physical ID, with the selected leg taking priority.
        stops = {}
        rides = sorted(entries, key=lambda row: row[0].step.identity != selected)
        for entry, _ in rides:
            for stop in entry.stops:
                previous = stops.get(stop.id)
                if previous is None or (stop.role and not previous[0].role):
                    stops[stop.id] = stop, entry.color

        important, ordinary = [], []
        for stop, color in stops.values():
            point = canvas.world_to_screen(stop.position)
            if self.rect.contains(point):
                record = point, stop, color
                (important if stop.role else ordinary).append(record)
        for point, stop, color in important:
            self._dot(point, color, 4)
        self.occupied.extend(self._marker_boxes)
        for point, text in endpoint_labels:
            self._label((point,), text, ENDPOINT_COLORS[text], badge=True, role=text)
        for point, stop, color in important:
            self._label((point,), stop.name, color, role=stop.role)
        for entry, paths in rides:
            if entry.line and entry.line != '—':
                self._label(_line_anchors(paths, self.rect), entry.line, entry.color, badge=True)

        for point, stop, color in ordinary:
            if not any(box.contains(point) for box in self._marker_boxes):
                self._dot(point, color, 2.3)

    def _dot(self, point, color, radius, filled=False):
        self.dots.append((point, color, radius, filled))
        half = max(6, radius + 2)
        self._marker_boxes.append(QRectF(point.x() - half, point.y() - half, half * 2, half * 2))

    def _label(self, anchors, text, color, *, badge=False, role=''):
        max_width = max(30, min(178, self.rect.width() * .55))
        padding = planning_badge_width('', role)
        text = self.metrics.elidedText(text, Qt.TextElideMode.ElideRight, int(max_width - padding))
        width = planning_badge_width(text, role)
        height = 22
        anchors = tuple(anchors)
        horizontal, vertical = tuple(_edge_slides(width)), tuple(_edge_slides(height))
        distances = ((8, 12, 18, 24, 32) if self.canvas_zoom < .2 and (not badge or role)
                     else (8, 12, 18, 24, 32, 42, 54, 65))
        for distance in distances:
            left, top = -width - distance, -height - distance
            offsets = [(distance, -height / 2), (left, -height / 2), (-width / 2, top), (-width / 2, distance)]
            # Sliding the box along an edge leaves its gap to the anchor constant.
            offsets.extend((x, y) for x in horizontal for y in (top, distance))
            offsets.extend((x, y) for y in vertical for x in (distance, left))
            offsets.extend(((distance, top), (left, top), (distance, distance), (left, distance)))
            for point in anchors:
                for dx, dy in offsets:
                    rect = QRectF(point.x() + dx, point.y() + dy, width, height)
                    if (self.rect.contains(rect) and not any(rect.intersects(r) for r in self.occupied)
                            and not self.ride_clearance.intersects(rect)):
                        self.occupied.append(rect.adjusted(-3, -3, 3, 3))
                        leader = point if distance > 10 else None
                        self.labels.append((rect, text, color, badge, role, leader))
                        return True
        return False

    def paint(self, painter):
        white = QColor(tokens.CARD_BG)
        for rect, _, _, _, _, leader in self.labels:
            if leader is not None:
                edge = QPointF(min(max(leader.x(), rect.left()), rect.right()),
                               min(max(leader.y(), rect.top()), rect.bottom()))
                painter.setPen(QPen(QColor(tokens.TEXT_SECONDARY), .7))
                painter.drawLine(leader, edge)
        for point, color, radius, filled in self.dots:
            edge = QColor(color)
            painter.setPen(QPen(white if filled else edge, 1.8 if radius > 3 else 1.1))
            painter.setBrush(edge if filled else white)
            painter.drawEllipse(point, radius, radius)
        for rect, text, color, line, role, _ in self.labels:
            paint_planning_badge(painter, rect, text, color, line=line, role=role,
                                 endpoint=role in ENDPOINT_COLORS)
