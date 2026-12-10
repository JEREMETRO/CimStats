"""Native, read-only map rendering of immutable game geometry in metres."""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass, replace
from collections import OrderedDict
from collections.abc import Mapping
import copy
import math
import threading
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, Signal, Slot, QTimer, QObject, QRunnable, QThreadPool
from PySide6.QtGui import QBrush, QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF, QTransform
from PySide6.QtWidgets import QWidget, QApplication
from shiboken6 import isValid

import stats_tokens as tokens
from map_scale import (detail_fraction, route_width,
                       stop_outline, stop_radius)
from stats_typography import ui_font
from map_model import MapSnapshot, road_display_level
from map_visibility import (operating_paths, visible_route_stop_ids,
                            operating_leg_indices, route_stop_symbols)
from line_names import line_query_name, route_name_row
from semantic_colors import MetricLegend, is_non_social_building
from background_work import CooperativeCancellation
from map_scene_cache import SceneVariantCache, option_value, retained_resources

# Public visual interpretation, not Apple-internal style constants. Widths
# below are logical pixel symbols when a measured full road width is missing.
MAP_BACKGROUND = '#F1F4F6'
ROAD_STYLES = {
    'express': ('#F7E4AB','#D7C58F',2.8,8.0),
    'arterial': ('#FFF3D2','#D9D1B9',2.1,6.8),
    'secondary': ('#FFFFFF','#C9D1D7',1.3,5.0),
    'local': ('#FFFFFF','#D0D8DE',.65,3.6),
    'pedestrian': ('#E3E9EC','#C4CFD5',.55,2.4),
    'track': ('#9BA8B1','#E4E9ED',.8,1.5),
    'unknown': ('#D6DEE3','#E6ECEF',.55,1.2),
}
_GPU_BASE_OPTIONS = {'roads','road_levels','buildings','building_classes',
                     'building_uses','building_colors'}


def _gpu_base_key(snapshot,options):
    """Value snapshots for base options; identity for immutable saved geometry."""
    levels=options['road_levels']
    if levels is not None and all(road_display_level(road) in levels for road in snapshot.roads):
        levels=None
    filters=(None if levels is None else frozenset(levels),
             *(None if options[key] is None else frozenset(options[key])
               for key in ('building_classes','building_uses')))
    return (snapshot.source_hash,snapshot.asset_signature,
            id(snapshot.roads),id(snapshot.junctions),id(snapshot.buildings),
            options['roads'],options['buildings'],*filters,
            frozenset(options['building_colors'].items()))


def _scene_variant_key(snapshot, options, base_signature=None):
    if base_signature is None:
        base_signature = _gpu_base_key(snapshot, options)
    presentation = {key: value for key, value in options.items() if key not in _GPU_BASE_OPTIONS}
    return (_index_key(snapshot), base_signature, option_value(presentation),
            option_value(ROAD_STYLES), MAP_BACKGROUND,
            tokens.CARD_BG, tokens.TEXT_PRIMARY, tokens.TEXT_SECONDARY, tokens.ACCENT)


def _base_binding(snapshot, options, signature, root, owner):
    from map_presentation_scene import base_path,runtime_base_path
    path=(runtime_base_path(root,snapshot,signature,options) if owner is None
          else base_path(owner,snapshot,signature,options))
    return (path if path is not None else signature),path


@dataclass(frozen=True, slots=True)
class RoadStyle:
    level: str
    fill: str
    shell: str
    width: float
    casing: float


def road_style(road,zoom):
    """Shared map/legend style in logical pixels; no inferred physical width."""
    level = road_display_level(road)
    fill,shell,overview,detail = ROAD_STYLES[level]
    transition = max(0.,min(1.,(zoom-.10)/.35))
    width = overview+(detail-overview)*transition
    if zoom>.45:
        width = detail*min(2.2,math.sqrt(zoom/.45))
    if road.width is not None and road.width>0 and level!='track':
        physical_width = road.width*zoom
        blend = max(0.,min(1.,(zoom-.10)/.15))
        blend = blend*blend*(3-2*blend)
        width = width*(1-blend)+physical_width*blend
    casing = .65+.95*detail_fraction(zoom, .25)
    if level in ('local','unknown','pedestrian'):
        casing = .25+1.35*detail_fraction(zoom, .25)
    return RoadStyle(level,fill,shell,width,casing)


@dataclass(frozen=True, slots=True)
class MapSearchResult:
    kind: str
    id: int
    name: str
    bounds: tuple[float, float, float, float]

    @property
    def label(self):
        return self.name


def _bounds(points):
    points = tuple(points)
    if not points:
        return None
    xs, zs = [p[0] for p in points], [p[2] for p in points]
    return min(xs), min(zs), max(xs), max(zs)


def continuous_paths(paths):
    """Join ordered curves only at identical saved xyz; never bridge a gap."""
    runs,current = [],[]
    for path in paths:
        if not path:
            if current:
                runs.append(tuple(current))
                current = []
            continue
        if current and current[-1] == path[0]:
            current.extend(path[1:])
        else:
            if current:
                runs.append(tuple(current))
            current = list(path)
    if current:
        runs.append(tuple(current))
    return tuple(runs)


class _IndexCancelled(Exception):
    pass


def _index_check(cancelled):
    if cancelled is not None and cancelled():
        raise _IndexCancelled()


class _SpatialIndex:
    """Uniform world grid with overflow for long features; no geometry copies."""
    def __init__(self, entries, bounds, cancelled=None):
        self.cell = max(1., max(bounds[2]-bounds[0], bounds[3]-bounds[1]) / 32)
        self.bins = {}
        self.large = []
        self.entries = entries
        for i, (_, box) in enumerate(entries):
            _index_check(cancelled)
            a,b,c,d = self._cells(box)
            if (c-a+1)*(d-b+1) > 256:
                self.large.append(i)
            else:
                for x in range(a,c+1):
                    for y in range(b,d+1):
                        self.bins.setdefault((x,y), []).append(i)

    def _cells(self, box):
        return tuple(math.floor(v/self.cell) for v in box)

    def query(self, box):
        a,b,c,d = self._cells(box)
        found = set(self.large)
        if (c-a+1)*(d-b+1) > 4096:
            found.update(range(len(self.entries)))
        else:
            for x in range(a,c+1):
                for y in range(b,d+1):
                    found.update(self.bins.get((x,y), ()))
        for i in sorted(found):
            item, bounds = self.entries[i]
            if bounds[0] <= box[2] and bounds[2] >= box[0] and bounds[1] <= box[3] and bounds[3] >= box[1]:
                yield item


_INDEX_LAYERS = ('roads', 'buildings', 'routes', 'stops', 'junctions')


def _layer_key(snapshot, name):
    return (id(getattr(snapshot, name)), id(snapshot.stops if name == 'routes' else None), snapshot.bounds)


def _index_key(snapshot):
    return (snapshot.source_hash, snapshot.asset_signature, snapshot.bounds,
            *(id(getattr(snapshot, name)) for name in _INDEX_LAYERS))


@dataclass(frozen=True)
class _IndexState:
    snapshot: object
    caches: dict
    indexes: dict
    boxes: dict
    stops: dict
    roads: dict
    connection_boxes: dict
    stop_symbols: dict


def _prepare_indexes(snapshot, caches, previous=None, cancelled=None, *, cached_only=False):
    """Pure geometry preparation; published structures are never mutated."""
    caches = {name: OrderedDict(caches.get(name, ())) for name in _INDEX_LAYERS}
    if cached_only and any(_layer_key(snapshot, name) not in caches[name] for name in _INDEX_LAYERS):
        return None
    old = previous.snapshot if previous is not None else MapSnapshot()
    stops = (previous.stops if previous is not None and snapshot.stops is old.stops
             else {stop.id:stop for stop in snapshot.stops})
    roads = (previous.roads if previous is not None and snapshot.roads is old.roads
             else {road.id:road for road in snapshot.roads})
    if previous is not None and snapshot.routes is old.routes and snapshot.stops is old.stops:
        stop_symbols=previous.stop_symbols
    else:
        stop_symbols={}
        for route in snapshot.routes:
            _index_check(cancelled)
            stop_symbols[route.id]=route_stop_symbols(route,stops)
    if previous is not None and snapshot.junctions is old.junctions:
        connection_boxes = previous.connection_boxes
    else:
        connection_boxes = {}
        for junction in snapshot.junctions:
            for connection in junction.connections:
                _index_check(cancelled)
                connection_boxes[connection.id] = _bounds(p for path in connection.paths for p in path)
    indexes, boxes = {}, {}
    for name in _INDEX_LAYERS:
        _index_check(cancelled)
        items = getattr(snapshot, name)
        stop_dependency = snapshot.stops if name == 'routes' else None
        cache, key = caches[name], _layer_key(snapshot, name)
        cached = cache.get(key)
        if cached is not None:
            cache.move_to_end(key)
            indexes[name], boxes[name] = cached[2:]
            continue
        entries = []
        for item in items:
            _index_check(cancelled)
            if name in ('roads', 'routes', 'junctions'):
                points = [p for path in item.paths for p in path]
                if name == 'routes':
                    points += [p for path in item.depot_paths for p in path]
                    points += [p for leg in item.leg_paths for path in leg for p in path]
                    points += [stops[sid].position for sid in item.stop_ids if sid in stops]
            elif name == 'buildings':
                points = item.polygon or (item.position,)
            else:
                points = (item.position,)
            box = _bounds(points)
            if box:
                entries.append((item, box))
        indexes[name] = _SpatialIndex(entries, snapshot.bounds, cancelled)
        boxes[name] = {item.id:box for item, box in entries}
        cache[key] = (items, stop_dependency, indexes[name], boxes[name])
        if len(cache) > 4:
            cache.popitem(last=False)
    return _IndexState(snapshot, caches, indexes, boxes, stops, roads, connection_boxes,stop_symbols)


class _IndexSignals(QObject):
    completed = Signal(object, object)
    failed = Signal(object, str)


class _IndexJob(QRunnable):
    def __init__(self, snapshot, caches, previous):
        super().__init__()
        self.snapshot, self.key = snapshot, _index_key(snapshot)
        self.caches = {name: OrderedDict(values) for name, values in caches.items()}
        self.previous = previous
        self.cancelled = threading.Event()
        self.signals = _IndexSignals()

    def cancel(self):
        self.cancelled.set()

    def _emit(self, name, *values):
        if isValid(self.signals):
            try:
                getattr(self.signals, name).emit(*values)
            except RuntimeError:
                if isValid(self.signals):
                    raise

    def run(self):
        try:
            state = _prepare_indexes(self.snapshot, self.caches, self.previous,
                                     CooperativeCancellation(self.cancelled.is_set,budget=.006,pause=.0001))
        except _IndexCancelled:
            state = None
        except Exception as error:
            self._emit('failed', self.key, str(error))
            return
        self._emit('completed', self.key, state)



class _MapDrawing:
    """Pure image drawing shared by the widget, exports and background frames."""
    def _cooperate(self):
        pass  # Synchronous GUI painting must never sleep.

    def world_to_screen(self, point):
        x,z = (point[0],point[2]) if len(point) == 3 else point
        return QPointF(self.width()/2+(x-self.center[0])*self.zoom,
                       self.height()/2-(z-self.center[1])*self.zoom)


    def screen_to_world(self, point):
        return (self.center[0]+(point.x()-self.width()/2)/self.zoom,
                self.center[1]-(point.y()-self.height()/2)/self.zoom)


    def route_paths(self,route):
        return operating_paths(route,self.options['direction'])


    def _display_stops(self,routes,*,clip=True):
        """One symbol per station on the last painted associated visible leg."""
        selected={}
        viewport=self._viewport_bounds(40.) if clip else None
        direction=self.options['direction']
        for route in routes:
            legs=set(operating_leg_indices(route,direction))
            stop_ids=visible_route_stop_ids(route,direction)
            for leg,sid,position in self._stop_symbols.get(route.id,()):
                if self._stops[sid].can_stop is False:
                    continue
                if sid not in stop_ids or (leg!=-1 and leg not in legs):
                    continue
                if viewport and not (viewport[0]<=position[0]<=viewport[2] and
                                     viewport[1]<=position[2]<=viewport[3]):
                    continue
                selected[sid]=position
        return tuple((self._stops[sid],position) for sid,position in selected.items())


    def _draw_stop_highlight(self,painter,position):
        point=self.world_to_screen(position)
        radius=stop_radius(self.zoom)+4
        painter.setPen(QPen(QColor(tokens.ACCENT),2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(point,radius,radius)


    def _route_path_groups(self,route):
        if (self.options['distinguish_directions'] and self.options['direction']=='whole'
                and route.direction.kind=='roundtrip' and route.direction.terminal_index is not None
                and route.leg_paths):
            return ((operating_paths(route,'down'),False),(operating_paths(route,'up'),True))
        return ((self.route_paths(route),False),)


    def _route_width(self,route,default):
        from semantic_colors import canonical_key
        value = self.options['mode_widths'].get(canonical_key('mode',route.mode),default)
        try:
            value = float(value)
        except (ValueError,TypeError):
            return default
        return value if math.isfinite(value) and value>0 else default


    @staticmethod
    def road_level(road):
        """Display classes from actual asset metadata; elevation is separate."""
        return road_display_level(road)


    def route_label(self, route):
        labels = self.options.get('route_labels', {})
        return labels[route.id] if route.id in labels else line_query_name(route_name_row(route))


    def _visible(self,name,viewport=None):
        if name in self._indexes:
            for item in self._indexes[name].query(viewport or self._viewport_bounds()):
                self._cooperate()
                yield item


    def _viewport_bounds(self,padding=40.):
        tl = self.screen_to_world(QPointF(-padding,-padding))
        br = self.screen_to_world(QPointF(self.width()+padding,self.height()+padding))
        return tl[0],br[1],br[0],tl[1]


    def _polyline(self,path,offset=0.):
        self._cooperate()
        world = self._world_polygon(path)
        polygon = self._transform().map(world)
        return polygon


    def _continuous_paths(self,paths):
        paths = tuple(paths)
        key = tuple(id(path) for path in paths)
        if key not in self._continuous_cache:
            # Holding both source and result avoids id reuse by transient runs.
            self._continuous_cache[key] = (paths,continuous_paths(paths))
        return self._continuous_cache[key][1]


    def _lane_margins(self,road,lane_index,style):
        """Partition a road symbol at observed lane midpoints and outer edges.

        These are screen margins around a saved turning curve, not a claimed
        junction footprint. Outermost lanes carry the street's outer margin;
        centring every lane's width on its centreline would shrink the street.
        """
        if not road.width or road.width<=0:
            return None
        lanes = sorted((lane for lane in road.lanes
                        if lane.type_mask&0x1f000000 and
                        (lane.type_mask&3 or lane.type_mask&4 and lane.turn_directions)),
                       key=lambda lane:lane.offset)
        if len(lanes)<2:
            return None
        index = next((i for i,lane in enumerate(lanes) if lane.index==lane_index),None)
        if index is None:
            return None
        lane = lanes[index]
        if not lane.type_mask&0x300:
            return None
        low,high = -road.width/2,road.width/2
        sidewalks = [lane.offset for lane in road.lanes if lane.type_mask&0x10000]
        if sidewalks and road.sidewalk_left is not None and road.sidewalk_right is not None:
            low = min(sidewalks)-road.sidewalk_left/2
            high = max(sidewalks)+road.sidewalk_right/2
        low = (lanes[index-1].offset+lane.offset)/2 if index else low
        high = (lane.offset+lanes[index+1].offset)/2 if index+1<len(lanes) else high
        scale = style.width/road.width
        margins = (low*scale-lane.offset*self.zoom,high*scale-lane.offset*self.zoom)
        # The stored offset follows the road's canonical travel tangent.
        # Backward lanes follow the reverse tangent on their saved turn curve.
        return margins if lane.type_mask&0x100 else (-margins[1],-margins[0])


    def _lane_surface(self,path,start,end,casing):
        polygon = self._polyline(path)
        if len(polygon)<2:
            return None
        arcs = [0.]
        for a,b in zip(polygon,list(polygon)[1:]):
            arcs.append(arcs[-1]+math.hypot(b.x()-a.x(),b.y()-a.y()))
        if not arcs[-1]:
            return None
        left,right,outer_left,outer_right = [],[],[],[]
        for i,point in enumerate(polygon):
            a,b = polygon[max(0,i-1)],polygon[min(len(polygon)-1,i+1)]
            dx,dy = b.x()-a.x(),b.y()-a.y()
            length = math.hypot(dx,dy)
            normal = QPointF(-dy/length,dx/length) if length else QPointF()
            t = arcs[i]/arcs[-1]
            low,high = (start[j]*(1-t)+end[j]*t for j in (0,1))
            left.append(point+normal*low);right.append(point+normal*high)
            outer_left.append(point+normal*(low-casing/2))
            outer_right.append(point+normal*(high+casing/2))
        return (QPolygonF(left+list(reversed(right))),
                QPolygonF(outer_left+list(reversed(outer_right))))


    def _transform(self):
        return QTransform(self.zoom,0.,0.,-self.zoom,
                          self.width()/2-self.center[0]*self.zoom,
                          self.height()/2+self.center[1]*self.zoom)


    def _world_polygon(self,path):
        level = math.floor(math.log2(1/self.zoom))
        identity = (id(path),level)
        world = self._world_polygons.get(identity)
        if world is None:
            points = self._simplify(path,.65*2**level)
            world = QPolygonF([QPointF(p[0],p[2]) for p in points])
            self._world_polygons[identity] = world
        return world


    @staticmethod
    def _simplify(path,tolerance):
        """RDP with <0.65 projected pixel error, endpoints and gaps preserved."""
        if len(path)<3:
            return path
        retained = {0,len(path)-1}
        stack = [(0,len(path)-1)]
        squared = tolerance*tolerance
        while stack:
            first,last = stack.pop()
            a,b = path[first],path[last]
            dx,dz = b[0]-a[0],b[2]-a[2]
            length = dx*dx+dz*dz
            maximum,index = squared,None
            for i in range(first+1,last):
                p = path[i]
                ratio = max(0.,min(1.,((p[0]-a[0])*dx+(p[2]-a[2])*dz)/length)) if length else 0.
                distance = (p[0]-a[0]-ratio*dx)**2+(p[2]-a[2]-ratio*dz)**2
                if distance>maximum:
                    maximum,index = distance,i
            if index is not None:
                retained.add(index)
                stack.extend(((first,index),(index,last)))
        return tuple(path[i] for i in sorted(retained))


    def _path_key(self,path):
        identity = id(path)
        if identity not in self._path_keys:
            canonical = min(tuple(path),tuple(reversed(path)))
            self._path_keys[identity] = (hash(canonical),len(path),canonical[:1],canonical[-1:])
        return self._path_keys[identity]


    def _draw_path(self,painter,path,pen,offset=0.):
        if len(path)<2:
            return QPolygonF()
        polygon = self._polyline(path,offset)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPolyline(polygon)
        return polygon


    def _path_visible(self,path,viewport):
        identity=id(path)
        cached=self._path_bounds.get(identity)
        if cached is None:
            cached=(path,_bounds(path))
            self._path_bounds[identity]=cached
        box=cached[1]
        return box is not None and box[0]<=viewport[2] and box[2]>=viewport[0] and box[1]<=viewport[3] and box[3]>=viewport[1]


    def _route_color(self,route):
        colors = self.options['route_colors']
        explicit = colors.get(route.id,colors.get(str(route.id)))
        if explicit:
            return QColor(explicit)
        try:
            from semantic_colors import color_for
            return QColor(color_for('line',route.id))
        except ImportError:
            return QColor(tokens.COMPANY_COLORS[route.id % len(tokens.COMPANY_COLORS)])


    def _label(self,painter,point,text,occupied,color=tokens.TEXT_PRIMARY):
        if point.x() < -250 or point.x()>self.width() or point.y()<0 or point.y()>self.height()+12:
            return False
        if not str(text).strip():
            return False
        width = painter.fontMetrics().horizontalAdvance(str(text))+12
        rect = QRectF(point.x()+7,point.y()-12,width,22)
        if not QRectF(self.rect()).contains(rect) or any(rect.intersects(r) for r in occupied):
            return False
        occupied.append(rect.adjusted(-3,-3,3,3))
        path = QPainterPath()
        metrics = painter.fontMetrics()
        path.addText(rect.x()+6,rect.y()+metrics.ascent()+2,painter.font(),str(text))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor('#FFFFFF'),3.,Qt.PenStyle.SolidLine,Qt.PenCapStyle.RoundCap,Qt.PenJoinStyle.RoundJoin))
        painter.drawPath(path)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        painter.drawPath(path)
        return True


    def _paint_base(self,painter):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(),QColor(MAP_BACKGROUND))
        if self.options['buildings']:
            for building in self._visible('buildings'):
                if not is_non_social_building(building):
                    selected = self.options['building_classes']
                    uses = self.options['building_uses']
                    groups = building.combined_groups
                    present = {c.group for c in groups if c.count is not None and c.count>0}
                    if not present:
                        present = {'unknown'}
                    if selected is not None and not present.intersection(selected):
                        continue
                    if uses is not None and getattr(building,'usage',building.category) not in uses:
                        continue
                if len(building.polygon)<3:
                    continue
                box = self._boxes['buildings'][building.id]
                if (box[2]-box[0])*(box[3]-box[1])*self.zoom*self.zoom<.8:
                    continue
                polygon = self._polyline(building.polygon)
                if polygon.boundingRect().width()*polygon.boundingRect().height()<.8:
                    continue
                colors = self.options['building_colors']
                painter.setBrush(QColor(colors.get(building.id,colors.get(str(building.id),'#DCE3E8'))))
                painter.setPen(QPen(QColor('#C4CDD3'),.45 if self.zoom<.15 else .7))
                painter.drawPolygon(polygon)
        if self.options['roads']:
            roads = list(self._visible('roads'))
            strata = {0:[],1:[],2:[]}
            ranking = {'unknown':0,'local':1,'pedestrian':2,'secondary':3,'arterial':4,'express':5,'track':6}
            road_styles = {}
            for road in roads:
                levels = self.options['road_levels']
                if levels is not None and self.road_level(road) not in levels:
                    continue
                style = road_style(road,self.zoom)
                road_styles[road.id] = style
                level,fill,shell,width,casing = style.level,style.fill,style.shell,style.width,style.casing
                batches = []
                for i,path in enumerate(road.paths):
                    if len(path)<2:
                        batches.append((None,[]))
                        continue
                    bridge = bool(road.bridge_masks[i]) if i<len(road.bridge_masks) else road.bridge
                    tunnel = bool(road.tunnel_masks[i]) if i<len(road.tunnel_masks) else road.tunnel
                    layer = 0 if tunnel else 2 if bridge else 1
                    if batches and batches[-1][0]==layer:
                        batches[-1][1].append(path)
                    else:
                        batches.append((layer,[path]))
                for layer,paths in batches:
                    for path in self._continuous_paths(paths):
                        polygon = self._polyline(path)
                        if self.zoom<.15 and level in ('local','pedestrian','unknown') and polygon.boundingRect().width()+polygon.boundingRect().height()<1.5:
                            continue
                        strata[layer].append((ranking[level],polygon,fill,shell,width,casing,layer==0,None))
            viewport = self._viewport_bounds()
            for junction in self._visible('junctions'):
                layer = 0 if junction.tunnel else 2 if junction.bridge else 1
                for connection in junction.connections:
                    box = self._connection_boxes.get(connection.id)
                    if box is None or box[0]>viewport[2] or box[2]<viewport[0] or box[1]>viewport[3] or box[3]<viewport[1]:
                        continue
                    source = self._roads.get(connection.source_road_id)
                    target = self._roads.get(connection.target_road_id)
                    if source is None or target is None:
                        continue
                    styles = []
                    for road in (source,target):
                        style = road_styles.get(road.id)
                        if style is None:
                            style = road_style(road,self.zoom)
                            road_styles[road.id] = style
                        styles.append(style)
                    levels = self.options['road_levels']
                    if levels is not None and any(style.level not in levels for style in styles):
                        continue
                    style = min(styles,key=lambda s:s.width)
                    # Saved paths are lane centre curves, not a junction road
                    # polygon. A lane receives only a fraction of its related
                    # road's pixel symbol, never the full road width.
                    widths = [s.width/max(2,(r.lanes_a or 0)+(r.lanes_b or 0)) for r,s in zip((source,target),styles)]
                    width = max(.5,min(widths))
                    casing = .2 if self.zoom<.15 else .45
                    start = self._lane_margins(source,connection.source_lane,styles[0])
                    end = self._lane_margins(target,connection.target_lane,styles[1])
                    for path in self._continuous_paths(connection.paths):
                        if len(path)<2:
                            continue
                        polygon = self._polyline(path)
                        if self.zoom<.15 and polygon.boundingRect().width()+polygon.boundingRect().height()<1.5:
                            continue
                        surface = self._lane_surface(path,start,end,casing) if start is not None and end is not None else None
                        core,edge = surface if surface else (polygon,None)
                        fill = style.fill
                        if styles[0].fill!=styles[1].fill and polygon[0]!=polygon[-1]:
                            gradient = QLinearGradient(polygon[0],polygon[-1])
                            gradient.setColorAt(0.,QColor(styles[0].fill))
                            gradient.setColorAt(1.,QColor(styles[1].fill))
                            fill = QBrush(gradient)
                        strata[layer].append((ranking[style.level],core,fill,style.shell,width,casing,junction.tunnel,edge))
            for layer,items in strata.items():
                items.sort(key=lambda item:item[0])
                painter.setBrush(Qt.BrushStyle.NoBrush)
                # Every shell precedes every fill within its actual elevation
                # layer, so intersecting road ends never cut a dark seam.
                for _,polygon,fill,shell,width,casing,tunnel,edge_polygon in items:
                    self._cooperate()
                    if edge_polygon is not None:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QColor('#C6D0D7' if tunnel else shell))
                        painter.drawPolygon(edge_polygon,Qt.FillRule.WindingFill)
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        continue
                    # Bridge/tunnel ends are open transitions in a road, not
                    # standalone rounded symbols. Keep only restrained sides;
                    # the bridge's elevation order supplies the crossing cue.
                    cap = Qt.PenCapStyle.RoundCap if layer==1 else Qt.PenCapStyle.FlatCap
                    edge = min(casing,1.2) if layer!=1 else casing
                    pen = QPen(QColor('#C6D0D7' if tunnel else shell),width+edge,
                               Qt.PenStyle.SolidLine,cap,Qt.PenJoinStyle.RoundJoin)
                    if tunnel:
                        # Dash the exposed margins, not the road body. The
                        # pattern stays six/four pixels at every road width.
                        pen.setDashPattern([6/(width+edge),4/(width+edge)])
                    painter.setPen(pen)
                    painter.drawPolyline(polygon)
                for _,polygon,fill,shell,width,casing,tunnel,edge_polygon in items:
                    self._cooperate()
                    brush = (QBrush(QColor('#E3E9ED')) if tunnel else
                             fill if isinstance(fill,QBrush) else QBrush(QColor(fill)))
                    if edge_polygon is not None:
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(brush)
                        painter.drawPolygon(polygon,Qt.FillRule.WindingFill)
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        continue
                    cap = Qt.PenCapStyle.RoundCap if layer==1 else Qt.PenCapStyle.FlatCap
                    painter.setPen(QPen(brush,width,
                                        Qt.PenStyle.SolidLine,cap,Qt.PenJoinStyle.RoundJoin))
                    painter.drawPolyline(polygon)

    def _draw_base(self,painter):
        key=(id(self.snapshot.roads),id(self.snapshot.buildings),id(self.snapshot.junctions),
             self.options['roads'],self.options['buildings'],
             tuple(sorted(self.options['road_levels'] or ())),
             self.options['road_levels'] is None,
             tuple(sorted(self.options['building_classes'] or ())),self.options['building_classes'] is None,
             tuple(sorted(self.options['building_uses'] or ())),self.options['building_uses'] is None,
             id(self.options['building_colors']),self.zoom,self.width(),self.height(),self.ratio if isinstance(self,_FrameSurface) else self.devicePixelRatioF())
        cached=self._base_cache
        margin=192
        if cached is not None:
            old_key,center,image,owners=cached
            dx=(center[0]-self.center[0])*self.zoom
            dy=(self.center[1]-center[1])*self.zoom
        if cached is None or old_key!=key or abs(dx)>margin or abs(dy)>margin:
            surface=_FrameSurface(self)
            surface._size=QSize(self.width()+2*margin,self.height()+2*margin)
            image=QImage(round(surface.width()*surface.ratio),round(surface.height()*surface.ratio),QImage.Format.Format_ARGB32_Premultiplied)
            image.setDevicePixelRatio(surface.ratio)
            base_painter=QPainter(image)
            try:surface._paint_base(base_painter)
            finally:base_painter.end()
            # Keep identity-keyed inputs alive until the cached image is replaced.
            self._base_cache=(key,self.center,image,(self.snapshot,self.options['building_colors']))
            self._world_polygons.update(surface._world_polygons)
            self._continuous_cache.update(surface._continuous_cache)
            dx=dy=0
        painter.drawImage(QPointF(dx-margin,dy-margin),image)

    def _paint(self,painter,overlays=True):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(),QColor(MAP_BACKGROUND))
        painter.setFont(self.font())
        occupied = [QRectF(10,self.height()-55,180,45),QRectF(self.width()-45,10,35,65)]
        occupied.extend(rect.adjusted(-3,-3,3,3) for rect,_,_ in self._legend_layout(painter))
        self._draw_base(painter)
        modes = self.options['layer_modes']
        from semantic_colors import canonical_key
        visible_routes = [r for r in self._visible('routes')
                          if modes is None or canonical_key('mode',r.mode) in modes]
        routes = visible_routes if self.options['routes'] else []
        route_colors = {r.id:self._route_color(r) for r in routes}
        number_count = 0
        number_limit = max(3,int(self.width()*self.height()/(48000 if self.zoom<.15 else 20000)))
        default_width = route_width(self.zoom)
        decorations = []
        viewport = self._viewport_bounds()
        if self.options['deadhead']:
            for route in routes:
                muted = QColor(route_colors[route.id])
                muted.setAlpha(95)
                for path in self._continuous_paths(route.depot_paths):
                    if self._path_visible(path,viewport):
                        self._draw_path(painter,path,QPen(muted,self._route_width(route,2),Qt.PenStyle.DashLine))
        for route in routes:
            drawn_strokes = set()
            color = route_colors[route.id]
            line_width = self._route_width(route,default_width)
            drawings = []
            for paths,dashed in self._route_path_groups(route):
                batches = []
                for path in paths:
                    if len(path)<2 or not self._path_visible(path,viewport):
                        batches.append((None,[]))
                        continue
                    offset = 0.
                    # Labels retain source-curve identity and stable placement.
                    drawings.append(((self._path_key(path),color.name(),abs(offset),dashed),
                                     path,offset))
                    if batches and batches[-1][0]==offset:
                        batches[-1][1].append(path)
                    else:
                        batches.append((offset,[path]))
                for offset,paths in batches:
                    for path in self._continuous_paths(paths):
                        key = (self._path_key(path),color.name(),abs(offset),dashed,line_width)
                        polygon = self._polyline(path,offset)
                        if key not in drawn_strokes:
                            drawn_strokes.add(key)
                            pen = QPen(color,line_width,Qt.PenStyle.SolidLine,
                                       Qt.PenCapStyle.FlatCap if dashed else Qt.PenCapStyle.RoundCap,
                                       Qt.PenJoinStyle.RoundJoin)
                            if dashed:
                                pen.setDashPattern([8/line_width,5/line_width])
                            painter.setPen(pen)
                            painter.setBrush(Qt.BrushStyle.NoBrush)
                            painter.drawPolyline(polygon)
            decorations.append((route,color,drawings))
        # Paint every line body in query priority order before decorations;
        # an earlier route's text halo cannot interrupt a later body.
        for route,color,drawings in decorations:
            number_placed = False
            if not self.options['line_numbers'] or number_count>=number_limit:
                continue
            label=self.route_label(route)
            for key,path,offset in drawings:
                if number_placed:
                    break
                polygon=self._polyline(path,offset)
                if polygon:
                    for fraction in (.5,.3,.7,.15,.85):
                        index = fraction*(len(polygon)-1)
                        lower = int(index)
                        point = polygon[lower]+(polygon[min(lower+1,len(polygon)-1)]-polygon[lower])*(index-lower)
                        if self._label(painter,point,label,occupied,color.name()):
                            number_placed = True
                            number_count += 1
                            break
        stop_cells = set()
        displayed_stops=self._display_stops(routes)
        for stop,position in displayed_stops:
            point = self.world_to_screen(position)
            if self.options['stops']:
                cell = (int(point.x()/6),int(point.y()/6))
                if self.zoom>=.15 or cell not in stop_cells:
                    stop_cells.add(cell)
                    painter.setPen(QPen(QColor(tokens.TEXT_SECONDARY),stop_outline(self.zoom)))
                    painter.setBrush(QColor(tokens.CARD_BG))
                    radius = stop_radius(self.zoom)
                    painter.drawEllipse(point,radius,radius)
            if self.options['stops'] and self.options['stop_names'] and self.zoom>=.15:
                self._label(painter,point,stop.name,occupied)
        if self._highlight and self._highlight[0] != 'route':
            kind,identity = self._highlight
            if kind=='stop':
                position=next((p for s,p in displayed_stops if s.id==identity),None)
                if position is not None:
                    self._draw_stop_highlight(painter,position)
                kind='displayed_stop'
            index = self._indexes.get(kind+'s')
            if index:
                for item,box in index.entries:
                    if item.id == identity:
                        a = self.world_to_screen((box[0],box[1]))
                        b = self.world_to_screen((box[2],box[3]))
                        painter.setPen(QPen(QColor(tokens.ACCENT),2))
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.drawRoundedRect(QRectF(a,b).normalized().adjusted(-7,-7,7,7),5,5)
                        break
        if overlays:
            self._draw_scale(painter)
            self._draw_legend(painter)


    def _legend_layout(self,painter,rect=None):
        """Shared legend layout; external strips use their own rectangle."""
        if rect is None and self.options.get('legend_external',False):return []
        if isinstance(self.options['legend_items'],MetricLegend):
            layout=self._metric_legend_layout(painter,rect)
            return [(layout['bounds'],'',None)]
        available = self.width()-210 if rect is None else rect.width()-36
        if available<40:
            return []
        items = []
        left=190. if rect is None else rect.left()+18
        right=self.width()-20 if rect is None else rect.right()-18
        top=self.height()-52 if rect is None else rect.top()+8
        x,row = left,0
        metrics = painter.fontMetrics()
        for label,color in self.options['legend_items']:
            label = str(label).strip()
            if not label:
                continue
            text = metrics.elidedText(label,Qt.TextElideMode.ElideRight,max(1,int(available-34)))
            width = metrics.horizontalAdvance(text)+34
            if x+width>right:
                row += 1
                x = left
            if row>=2:
                break
            item_rect = QRectF(x,top+row*22,width,20)
            items.append((item_rect,text,color))
            x += width+8
        return items

    def _metric_legend_layout(self,painter,rect=None):
        legend=self.options['legend_items']
        painter.setFont(ui_font(tokens.FONT_SIZE_CAPTION))
        metrics=painter.fontMetrics()
        left=18. if rect is None else rect.left()+18
        width=max(1.,self.width()-72. if rect is None else rect.width()-36.)
        ticks=legend.ticks
        label_width=max(metrics.horizontalAdvance(label) for _,_,label,_ in ticks)+6
        stagger=any((second[0]-first[0])*width<label_width for first,second in zip(ticks,ticks[1:]))
        top=self.height()-(140. if stagger else 118.) if rect is None else rect.top()+8
        missing_width=metrics.horizontalAdvance('数据缺失')+22
        heading_rect=QRectF(left,top,width-missing_width-12,22)
        missing=QRectF(left+width-missing_width,top,missing_width,22)
        bar=QRectF(left,top+28,width,10)
        labels=[];positions=[]
        for i,(position,_,label,_) in enumerate(ticks):
            tick_x=bar.left()+position*bar.width()
            span=metrics.horizontalAdvance(label)+6
            x=max(left,min(left+width-span,tick_x-span/2))
            labels.append((QRectF(x,top+42+(22*(i%2) if stagger else 0),span,22),label))
            positions.append((tick_x,label))
        return dict(bounds=QRectF(left,top,width,86 if stagger else 64),heading=legend.heading,
                    heading_rect=heading_rect,missing=missing,bar=bar,labels=labels,ticks=positions)

    def _draw_metric_legend(self,painter,rect=None):
        legend=self.options['legend_items']
        layout=self._metric_legend_layout(painter,rect)
        painter.fillRect(layout['bounds'].adjusted(-6,-4,6,4),QColor(tokens.CARD_BG))
        painter.setPen(QColor(tokens.TEXT_SECONDARY))
        painter.drawText(layout['heading_rect'],Qt.AlignmentFlag.AlignVCenter,layout['heading'])
        missing=layout['missing']
        painter.fillRect(QRectF(missing.left(),missing.center().y()-4,12,8),QColor(legend.missing_colour))
        painter.drawText(missing.adjusted(18,0,0,0),Qt.AlignmentFlag.AlignVCenter,'数据缺失')
        bar=layout['bar']
        gradient=QLinearGradient(bar.topLeft(),bar.topRight())
        for position,color in legend.gradient_stops:gradient.setColorAt(position,QColor(color))
        painter.fillRect(bar,gradient)
        painter.setPen(QPen(QColor(tokens.TEXT_SECONDARY),1))
        for x,_ in layout['ticks']:
            painter.drawLine(QPointF(x,bar.bottom()+1),QPointF(x,bar.bottom()+4))
        for rect,label in layout['labels']:
            painter.drawText(rect,Qt.AlignmentFlag.AlignCenter,label)

    def _draw_legend(self,painter,rect=None):
        if rect is None and self.options.get('legend_external',False):return
        painter.setFont(ui_font(tokens.FONT_SIZE_CAPTION))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if isinstance(self.options['legend_items'],MetricLegend):
            self._draw_metric_legend(painter,rect)
            return
        for rect,label,color in self._legend_layout(painter,rect):
            y = rect.center().y()
            painter.setPen(QPen(QColor(color),3.,Qt.PenStyle.SolidLine,Qt.PenCapStyle.RoundCap))
            painter.drawLine(QPointF(rect.left()+3,y),QPointF(rect.left()+17,y))
            painter.setPen(QColor(tokens.TEXT_SECONDARY))
            painter.drawText(rect.adjusted(24,0,0,0),Qt.AlignmentFlag.AlignVCenter|Qt.AlignmentFlag.AlignLeft,label)


    def _draw_scale(self,painter):
        budget = min(120,max(20,self.width()/4))
        metres = budget/self.zoom
        exponent = 10**math.floor(math.log10(metres))
        length = max(v*exponent for v in (1,2,5) if v*exponent<=metres)
        pixels = length*self.zoom
        x,y = 18.,self.height()-22.
        painter.setPen(QPen(QColor(tokens.TEXT_SECONDARY),1.4))
        painter.drawLine(QPointF(x,y-5),QPointF(x,y))
        painter.drawLine(QPointF(x,y),QPointF(x+pixels,y))
        painter.drawLine(QPointF(x+pixels,y),QPointF(x+pixels,y-5))
        text = f'{length/1000:g} km' if length>=1000 else f'{length:g} m'
        painter.drawText(QRectF(x,y-28,150,20),text)
        x = self.width()-27.
        painter.drawText(QRectF(x-8,12,20,20),Qt.AlignmentFlag.AlignCenter,'N')
        painter.setBrush(QColor(tokens.TEXT_SECONDARY))
        painter.drawPolygon(QPolygonF([QPointF(x,37),QPointF(x-5,50),QPointF(x+5,50)]))



def _copy_frame_option(value):
    """Detach option values without pickling read-only query mappings."""
    if isinstance(value,Mapping):
        return {key:_copy_frame_option(item) for key,item in value.items()}
    if isinstance(value,QColor):return QColor(value)
    if isinstance(value,list):return [_copy_frame_option(item) for item in value]
    if isinstance(value,tuple):return tuple(_copy_frame_option(item) for item in value)
    if isinstance(value,set):return {_copy_frame_option(item) for item in value}
    if isinstance(value,frozenset):return frozenset(_copy_frame_option(item) for item in value)
    if is_dataclass(value) and not isinstance(value,type):
        return replace(value,**{field.name:_copy_frame_option(getattr(value,field.name))
                               for field in fields(value) if field.init})
    if isinstance(value,(str,int,float,bool,type(None))):return value
    return copy.deepcopy(value)


class _FrameSurface(_MapDrawing):
    """Detached values only: the worker never reads a QWidget."""
    def __init__(self,canvas):
        self._ui_thread = canvas._ui_thread if isinstance(canvas, _FrameSurface) else threading.get_ident()
        self._cpu_budget = CooperativeCancellation()
        self._cancelled = lambda: False
        self._size=QSize(canvas.width(),canvas.height())
        self._font=canvas.font()
        self.ratio=canvas.ratio if isinstance(canvas,_FrameSurface) else canvas.devicePixelRatioF()
        self._base_cache=canvas._base_cache
        self._vector_prepared = getattr(canvas, '_vector_prepared', None)
        if (hasattr(canvas, '_revision')
                and getattr(canvas, '_vector_key', None) != canvas._revision):
            self._vector_prepared = None
        for name in ('snapshot','center','zoom','_indexes','_stops','_roads','_stop_symbols',
                     '_connection_boxes','_boxes','_highlight'):
            setattr(self,name,getattr(canvas,name))
        self.options=_copy_frame_option(canvas.options)
        for name in ('_world_polygons','_continuous_cache','_path_keys','_path_bounds'):
            setattr(self,name,dict(getattr(canvas,name)))

    def width(self):return self._size.width()
    def height(self):return self._size.height()
    def rect(self):return QRect(0,0,self.width(),self.height())
    def font(self):return self._font

    def _cooperate(self):
        if self._cancelled():
            raise InterruptedError()
        if threading.get_ident() != self._ui_thread and self._cpu_budget():
            raise InterruptedError()

    def _paint(self, painter, overlays=True):
        if self._vector_prepared is not None and self._vector_prepared.base_complete:
            from map_vector import paint_vector_map
            return paint_vector_map(painter, self, self._vector_prepared, overlays)
        return super()._paint(painter, overlays)


class _FrameSignals(QObject):
    completed=Signal(object,object,object,object)
    failed=Signal(object,object,str)


class _FramePainter(QPainter):
    """Unwind paint state after a cooperative worker cancellation."""
    def __init__(self,image):
        super().__init__(image)
        self.depth=0

    def save(self):
        super().save();self.depth+=1

    def restore(self):
        super().restore();self.depth-=1

    def finish(self):
        while self.depth>0:
            self.restore()
        self.end()


class _FrameJob(QRunnable):
    def __init__(self,surface,key,view):
        super().__init__()
        self.surface,self.key,self.view=surface,key,view
        self.signals=_FrameSignals()
        self.cancelled=threading.Event()
        surface._cancelled=self.cancelled.is_set
        surface._cpu_budget=CooperativeCancellation(self.cancelled.is_set)

    def cancel(self):
        self.cancelled.set()

    def _emit(self,name,*values):
        # Application teardown can destroy the signal receiver/source while
        # an independent QImage is finishing. There is then nothing to publish.
        try:
            getattr(self.signals,name).emit(*values)
        except RuntimeError:
            if isValid(self.signals):
                raise

    def run(self):
        surface=self.surface
        if self.cancelled.is_set():
            self._emit('completed',self.key,self.view,None,surface)
            return
        image=QImage(round(surface.width()*surface.ratio),round(surface.height()*surface.ratio),QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(surface.ratio)
        painter=_FramePainter(image)
        try:
            surface._paint(painter,overlays=False)
        except InterruptedError:
            self._emit('completed',self.key,self.view,None,surface)
            return
        except Exception as error:
            if self.cancelled.is_set():
                self._emit('completed',self.key,self.view,None,surface)
            else:
                self._emit('failed',self.key,self.view,str(error))
            return
        finally:
            painter.finish()
        self._emit('completed',self.key,self.view,
                   None if self.cancelled.is_set() else image,surface)


class _VectorSignals(QObject):
    completed = Signal(object, object, object)
    failed = Signal(object, str)


class _VectorJob(QRunnable):
    def __init__(self, surface, key, *, pause=None, shutdown=None):
        super().__init__()
        self.surface, self.key = surface, key
        self.signals = _VectorSignals()
        self.cancelled = threading.Event()
        self.pause, self.shutdown = pause, shutdown

    def cancel(self):
        self.cancelled.set()

    def _priority_cancelled(self):
        while self.pause.is_set():
            if self.cancelled.wait(.005) or self.shutdown.is_set():
                return True
        return self.cancelled.is_set() or self.shutdown.is_set()

    def _emit(self, name, *values):
        try:
            getattr(self.signals, name).emit(*values)
        except RuntimeError:
            if isValid(self.signals):
                raise

    def run(self):
        from map_vector import VectorMapCancelled, build_vector_map
        try:
            prepared = build_vector_map(
                self.surface, CooperativeCancellation(self.cancelled.is_set,budget=.006,pause=0))
            self._emit('completed', self.key,
                       None if self.cancelled.is_set() else prepared, self.surface)
        except (InterruptedError, VectorMapCancelled):
            self._emit('completed', self.key, None, self.surface)
        except Exception as error:
            self._emit('failed', self.key, str(error))


class _RouteLayerJob(_VectorJob):
    """Prepare exact route buffers while immutable cached base data is read."""
    def run(self):
        from map_gpu_geometry import compile_gpu_route_layer
        from map_vector import gpu_vector_template
        cancelled=CooperativeCancellation(self.cancelled.is_set,budget=.006,pause=0)
        try:
            prepared=gpu_vector_template(self.surface.snapshot)
            result=compile_gpu_route_layer(self.surface,prepared,cancelled)
            self._emit('completed',self.key,result,self.surface)
        except InterruptedError:
            self._emit('completed',self.key,None,self.surface)
        except Exception as error:
            self._emit('failed',self.key,str(error))


class _GpuJob(_VectorJob):
    """Compile retained buffers off the GUI thread, once per map revision."""
    def __init__(self,surface,key,prepared,base=None,resource_sizes=None,*,pause=None,shutdown=None):
        super().__init__(surface,key,pause=pause,shutdown=shutdown)
        self.prepared=prepared
        self.base=base
        self.resource_sizes=resource_sizes

    def run(self):
        if self.pause is not None and self._priority_cancelled():
            self._emit('completed',self.key,None,self.surface)
            return
        from map_gpu_geometry import compile_gpu_layers
        from map_gpu_annotations import AnnotationCache
        try:
            check=self._priority_cancelled if self.pause is not None else self.cancelled.is_set
            cancelled=CooperativeCancellation(check,budget=.004,pause=.0001)
            base=self.base
            if base is None:base,_=_recolour_base_candidate(self.surface,cancelled)
            owner=getattr(self.surface,'_presentation_owner',None)
            publish_path=None
            if base is None:
                from map_presentation_scene import base_path,read_base,runtime_base_path
                if owner is None:
                    path=runtime_base_path(getattr(self.surface,'_runtime_scene_cache',None),self.surface.snapshot,
                                           self.surface._gpu_base_signature,self.surface.options)
                    publish_path=path
                else:
                    path=base_path(owner,self.surface.snapshot,self.surface._gpu_base_signature,self.surface.options)
                base=read_base(path,cancelled)
                if base is not None:
                    if publish_path is not None:
                        from map_presentation_scene import touch_runtime_base
                        touch_runtime_base(publish_path)
                    publish_path=None
            prepared=self.prepared
            if base is None and not prepared.base_complete:
                from map_vector import build_vector_map
                prepared=build_vector_map(self.surface,cancelled)
            self.surface._vector_prepared=prepared
            routes=getattr(self.surface,'_open_gpu_routes',None)
            if routes is None:scene=compile_gpu_layers(self.surface,prepared,cancelled,base=base)
            else:scene=compile_gpu_layers(self.surface,prepared,cancelled,base=base,routes=routes)
            annotations=AnnotationCache(self.surface,prepared)
            if hasattr(self.surface,'_scene_variant_key'):
                sources=tuple(getattr(self.surface.snapshot,name) for name in _INDEX_LAYERS)
                variant=(scene,prepared,sources)
                try:
                    resources=retained_resources(variant,cancelled,self.resource_sizes)
                except InterruptedError:
                    raise
                except Exception:
                    # Cache admission is optional; a valid compiled scene
                    # must remain usable if its size cannot be established.
                    pass
                else:
                    self.surface._scene_variant=variant
                    self.surface._scene_resources=resources
            self._emit('completed',self.key,
                       None if self.cancelled.is_set() else (scene,annotations),self.surface)
            if publish_path is not None and not self.cancelled.is_set():
                from map_presentation_scene import cache_runtime_base
                cache_runtime_base(publish_path, scene.base, cancelled)
        except InterruptedError:
            self._emit('completed',self.key,None,self.surface)
        except Exception as error:
            if self.pause is not None and self.cancelled.is_set():
                self._emit('completed',self.key,None,self.surface)
            else:
                self._emit('failed',self.key,str(error))


class _BaseJob(_VectorJob):
    """Prepare the reusable base of another preset while the save opens."""
    def __init__(self, surface, key, path, publish, resource_sizes, *, allow_build=True, pause=None, shutdown=None):
        super().__init__(surface,key,pause=pause,shutdown=shutdown)
        self.path,self.publish,self.resource_sizes=path,publish,resource_sizes
        self.allow_build=allow_build

    def run(self):
        from map_gpu_geometry import compile_gpu_layers
        from map_presentation_scene import cache_runtime_base,read_base,touch_runtime_base
        from map_vector import VectorMapCancelled,build_vector_map,gpu_vector_template
        check=self._priority_cancelled if self.pause is not None else self.cancelled.is_set
        cancelled=CooperativeCancellation(check,budget=.004,pause=.0001)
        try:
            base,prepared=_recolour_base_candidate(self.surface,cancelled)
            if base is None:
                base=read_base(self.path,cancelled)
                if base is not None and self.publish:touch_runtime_base(self.path)
                if base is None and not self.allow_build:
                    self._emit('completed',self.key,None,None)
                    return
            if prepared is None:
                prepared=(build_vector_map(self.surface,cancelled) if base is None else
                          gpu_vector_template(self.surface.snapshot))
            else:prepared=replace(prepared,routes=(),stops=())
            missing=base is None
            scene=compile_gpu_layers(self.surface,prepared,cancelled,base=base)
            snapshot=self.surface.snapshot
            value=(scene,prepared,(snapshot.roads,snapshot.junctions,snapshot.buildings))
            resources=retained_resources(value,cancelled,self.resource_sizes)
            self._emit('completed',self.key,value,resources)
            if missing and self.publish and not self.cancelled.is_set():
                cache_runtime_base(self.path,scene.base,cancelled)
        except (InterruptedError,VectorMapCancelled):
            self._emit('completed',self.key,None,None)
        except Exception as error:
            self._emit('failed',self.key,str(error))


def _recolour_base_candidate(surface,cancelled):
    candidate=getattr(surface,'_palette_candidate',None)
    if candidate is None:return None,None
    from map_gpu_geometry import GpuScene,recolour_building_base
    (scene,prepared,_),old_colors=candidate
    if not isinstance(scene.base,GpuScene):return None,None
    return recolour_building_base(scene.base,prepared,surface.snapshot.buildings,dict(old_colors),
                                 surface.options['building_colors'],cancelled)


class MapCanvas(_MapDrawing, QWidget):
    """View changes emit ``(center_x, center_z, pixels_per_metre)``.

    ``set_snapshot`` fits only the first nonempty snapshot; subsequent updates
    preserve navigation. Selection and route ordering belong to the caller.
    """
    view_changed = Signal(float, float, float)
    frame_ready = Signal()
    export_availability_changed = Signal(bool)
    legend_changed = Signal()
    render_failed = Signal(str)
    buildingClicked = Signal(int, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.snapshot = MapSnapshot()
        self.center = (0.,0.)
        self.zoom = 1.
        self._loaded = False
        self._fit_pending = False
        self._drag = None
        self._indexes = {}
        self._index_cache = {}
        self._index_state = None
        self._index_job = None
        self._static_index_job = None
        self._static_indexes = None
        self._indexes_ready = True
        self._index_failed_key = None
        self._index_closed = False
        self._pending_focus = None
        self._stops = {}
        self._stop_symbols = {}
        self._highlight = None
        self._world_polygons = {}
        self._continuous_cache = {}
        self._path_keys = {}
        self._path_bounds = {}
        self._boxes = {}
        self._roads = {}
        self._connection_boxes = {}
        self._revision = 0
        self._frame = None
        self._fallback_paint_frame = None
        self._frame_key = None
        self._frame_view = None
        self._frame_job = None
        self._base_cache = None
        self._async_render = False
        self._failed_frame_key = None
        self._failed_frame_view = None
        self._export_available = False
        self._vector_prepared = None
        self._vector_key = None
        self._vector_job = None
        self._vector_failed_key = None
        self._vector_surface = None
        self._vector_presented_key = None
        self._vector_presented_view = None
        self._vector_context_ready = False
        self._vector_gl_failed = False
        self._vector_gl_error = None
        self._vector_viewport = None
        self._gpu_scene = None
        self._gpu_annotations = None
        self._gpu_key = None
        self._gpu_job = None
        self._typed_gpu = False
        self._presentation_owner = None
        self._runtime_scene_cache = None
        self._typed_gpu_stopping = False
        self._line_analysis_busy = False
        self._gpu_pause = threading.Event()
        self._gpu_pool = None
        self._gpu_shutdown = threading.Event()
        shutdown=self._gpu_shutdown
        self.destroyed.connect(lambda *_:shutdown.set())
        self._gpu_base_signature = None
        self._base_signature = None
        self._base_binding_cache = None
        self._gpu_base_sources = ()
        self._scene_variants = SceneVariantCache()
        self._base_jobs = {}
        self._deferred_bases = {}
        self._static_gpu_job = None
        self._static_gpu_base = None
        self._active_base_probe = None
        self._open_routes_job = None
        self._open_routes = None
        self._open_base_stamp = None
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self.update)
        self.options = dict(roads=True, buildings=True, routes=True, direction='whole',
                            stops=True, stop_names=True, line_numbers=True, deadhead=False,
                            road_levels=None, building_classes=None, building_uses=None,
                            layer_modes=None, route_colors={}, route_labels={}, building_colors={},legend_items=(),legend_external=False,
                            mode_widths={},distinguish_directions=False)
        self.setFont(ui_font(tokens.FONT_SIZE_CAPTION))
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        # The native GL child paints the map. This QWidget deliberately does
        # not cover every pixel itself, so its background must be initialized
        # when Qt composes or captures the surrounding widget tree.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        if QApplication.platformName() not in ('offscreen', 'minimal'):
            from map_vector_canvas import VectorMapViewport
            self._vector_viewport = VectorMapViewport(self)
            self._vector_viewport.setGeometry(self.rect())

    def set_snapshot(self, snapshot):
        previous=self.snapshot
        if (not self._index_closed and self._index_failed_key is None and self._vector_failed_key is None
                and self._failed_frame_key is None
                and all(getattr(previous,name) is getattr(snapshot,name) for name in _INDEX_LAYERS)
                and all(getattr(previous,name)==getattr(snapshot,name) for name in
                        ('source_hash','asset_signature','bounds','schema_version','diagnostics'))):
            self.snapshot=snapshot
            return
        new_source=(snapshot.source_hash,snapshot.asset_signature)!=(previous.source_hash,previous.asset_signature)
        if new_source or any(getattr(snapshot,name) is not getattr(previous,name)
                             for name in ('roads','junctions','buildings')):
            self._base_signature=None
        empty=not any((snapshot.roads,snapshot.buildings,snapshot.routes,snapshot.stops,snapshot.junctions))
        self.snapshot = snapshot
        if (snapshot.source_hash != previous.source_hash or snapshot.asset_signature != previous.asset_signature
                or snapshot.roads is not previous.roads or snapshot.junctions is not previous.junctions
                or empty):
            self._index_cache.clear()
        self._revision += 1
        self._invalidate_vectors()
        if new_source or empty:
            self._scene_variants.clear()
            self._active_base_probe=None
            self._open_base_stamp=None
            self._gpu_scene=self._gpu_annotations=None
            self._gpu_key=self._gpu_base_signature=None
            self._gpu_base_sources=()
            if self._vector_viewport is not None:
                self._vector_viewport._release_gpu()
        self._notify_export_availability()
        self._async_render=sum(len(getattr(snapshot,name)) for name in ('roads','buildings','routes','junctions'))>1000
        if snapshot.roads is not previous.roads:
            self._world_polygons={}
            self._continuous_cache={}
            self._path_keys={}
            self._path_bounds={}
        if _index_key(snapshot) != _index_key(previous):
            self._pending_focus = None
            if (snapshot.source_hash, snapshot.asset_signature) != (previous.source_hash, previous.asset_signature):
                self._highlight = None
            if self._index_job is not None:
                self._index_job.cancel()
        self._index_failed_key = None
        self._indexes_ready = False
        self._adopt_static_indexes()
        state = _prepare_indexes(snapshot, self._index_cache, self._index_state,
                                 cached_only=self._async_render)
        if state is not None:
            self._publish_indexes(state)
        else:
            self._start_index_job()
        if not self._loaded and any((snapshot.roads,snapshot.buildings,snapshot.routes,snapshot.stops)):
            self._loaded = True
            self.fit_to_map()
            self._fit_pending = not self.isVisible()
        self.update()

    @property
    def base_preparation_pending(self):
        return bool(self._base_jobs or self._deferred_bases)

    def cancel_base_preparation(self):
        for job in self._base_jobs.values():job.cancel()
        self._base_jobs.clear()
        self._deferred_bases.clear()
        self._cancel_open_routes()

    def _cancel_open_routes(self):
        if self._open_routes_job is not None:self._open_routes_job.cancel()
        self._open_routes_job=self._open_routes=None

    def prepare_static_gpu_base(self,snapshot,*,cache_only=True):
        """Prepare the default base before the rest of the save is attached."""
        if self._index_closed or self._vector_viewport is None or self._vector_gl_failed:return
        if self._static_gpu_job is not None or self._static_gpu_base is not None:return
        from map_query import MapQuery
        _,colors=MapQuery(snapshot)._buildings_for(None,False)
        options=dict(self.options,roads=True,buildings=True,road_levels=None,building_classes=None,
                     building_uses=None,building_colors=colors)
        signature=_gpu_base_key(snapshot,options)
        binding,path=_base_binding(snapshot,options,signature,self._runtime_scene_cache,None)
        if cache_only and (path is None or not path.is_file()):return
        surface=_FrameSurface(self)
        surface.snapshot=replace(snapshot,routes=(),stops=())
        surface.options={key:_copy_frame_option(value) for key,value in options.items()}
        surface._gpu_base_signature=signature
        job=_BaseJob(surface,binding,path,path is not None,self._scene_variants.resource_sizes(),
                     allow_build=not cache_only)
        self._static_gpu_job=job
        job.signals.completed.connect(self._static_gpu_ready)
        job.signals.failed.connect(self._static_gpu_failed)
        QThreadPool.globalInstance().start(job)

    def cancel_static_gpu_base(self):
        if self._static_gpu_job is not None:self._static_gpu_job.cancel()
        self._static_gpu_job=self._static_gpu_base=None

    def _static_gpu_pending(self,signature):
        job=self._static_gpu_job
        return job is not None and job.surface._gpu_base_signature[:-1]==signature[:-1]

    def _adopt_static_gpu_base(self,signature):
        if self._static_gpu_base is None:return
        binding,value,resources,original=self._static_gpu_base
        self._static_gpu_base=None
        if original[:-1]==signature[:-1]:
            self._scene_variants.put(('background',binding),value,resources,base_binding=binding,
                                     mesh_signature=original)

    @Slot(object,object,object)
    def _static_gpu_ready(self,key,value,resources):
        job=self._static_gpu_job
        if job is None or self.sender() is not job.signals:return
        self._static_gpu_job=None
        if self._index_closed:return
        if value is not None:self._static_gpu_base=(key,value,resources,job.surface._gpu_base_signature)
        if self._active_base_probe is not None:
            self._adopt_static_gpu_base(self._current_base_key())
            self.prepare_frame()

    @Slot(object,str)
    def _static_gpu_failed(self,key,message):
        self._static_gpu_ready(key,None,None)

    def prepare_open_gpu(self):
        if not self._async_render or self._vector_viewport is None or self._vector_gl_failed:return
        if self._gpu_scene is not None or self._gpu_job is not None or self._active_base_probe is not None:return
        binding=self._current_base_binding()
        signature=self._current_base_key()
        self._adopt_static_gpu_base(signature)
        pending=self._static_gpu_pending(signature)
        if not pending and self._static_gpu_job is not None:self.cancel_static_gpu_base()
        reusable=(pending or self._scene_variants.get_mesh(signature) is not None
                  or (isinstance(binding,Path) and binding.is_file()))
        if not reusable and self.isVisible():
            # Visible interactive refresh uses the normal combined GPU job.
            self._active_base_probe=binding
            return
        if not pending:
            self.prepare_background_base(self.snapshot,self.options,owner=getattr(self,'_presentation_owner',None),
                                         cache_only=reusable,active=True)
        self._active_base_probe=binding
        if self._open_routes_job is None and self._open_routes is None and self.options['routes'] and self.snapshot.routes:
            job=_RouteLayerJob(_FrameSurface(self),self._revision)
            self._open_routes_job=job
            job.signals.completed.connect(self._open_routes_ready)
            job.signals.failed.connect(self._open_routes_failed)
            QThreadPool.globalInstance().start(job)

    @Slot(object,object,object)
    def _open_routes_ready(self,key,result,surface):
        job=self._open_routes_job
        if job is None or self.sender() is not job.signals:return
        self._open_routes_job=None
        if self._index_closed or key!=self._revision:return
        self._open_routes=result
        self.prepare_frame()

    @Slot(object,str)
    def _open_routes_failed(self,key,message):
        self._open_routes_ready(key,None,None)

    def prepare_background_base(self, snapshot, options, *, owner=None, cache_only=False, defer=True, active=False):
        if self._index_closed or self._vector_viewport is None or self._vector_gl_failed:return
        signature=_gpu_base_key(snapshot,options)
        binding,path=_base_binding(snapshot,options,signature,self._runtime_scene_cache,owner)
        if not active and binding==self._current_base_binding():return
        if self._scene_variants.get_base(binding) is not None:
            return
        if any(key[0]==binding for key in self._base_jobs):return
        if active:
            if self._active_base_probe==binding:return
            self._active_base_probe=binding
        candidate=self._scene_variants.get_mesh(signature)
        if not active and defer and candidate is None and signature[:-1]==self._current_base_key()[:-1]:
            self._deferred_bases[binding]=(snapshot,options,owner,cache_only)
            return
        if candidate is None and cache_only and (path is None or not path.is_file()):return
        surface=_FrameSurface(self)
        surface.snapshot=replace(snapshot,routes=(),stops=())
        surface.options={key:_copy_frame_option(value) for key,value in options.items()}
        surface._gpu_base_signature=signature
        surface._palette_candidate=candidate
        key=binding,object()
        isolated=active and self._typed_gpu and not cache_only
        job=_BaseJob(surface,key,path,path is not None and owner is None,
                     self._scene_variants.resource_sizes(),allow_build=not cache_only,
                     pause=self._gpu_pause if isolated else None,
                     shutdown=self._gpu_shutdown if isolated else None)
        self._base_jobs[key]=job
        job.signals.completed.connect(self._background_base_ready)
        job.signals.failed.connect(self._background_base_failed)
        if isolated:self._submit_typed_gpu(job)
        else:QThreadPool.globalInstance().start(job)

    @Slot(object,object,object)
    def _background_base_ready(self,key,value,resources):
        job=self._base_jobs.pop(key,None)
        if job is None or self._index_closed:return
        if value is not None:
            self._scene_variants.put(('background',key[0]),value,resources,base_binding=key[0],
                                     mesh_signature=job.surface._gpu_base_signature)
            if self._deferred_bases and key[0]==self._current_base_binding():
                self._prepare_deferred_bases()
        self.prepare_frame()

    @Slot(object,str)
    def _background_base_failed(self,key,message):
        import logging
        logging.getLogger(__name__).debug('Map background base preparation failed: %s',message)
        self._background_base_ready(key,None,None)

    def _prepare_deferred_bases(self):
        requests=tuple(self._deferred_bases.values())
        self._deferred_bases.clear()
        for snapshot,options,owner,cache_only in requests:
            self.prepare_background_base(snapshot,options,owner=owner,cache_only=cache_only,defer=False)

    def _publish_indexes(self, state):
        self._index_state = state
        self._index_cache = state.caches
        self._indexes, self._boxes = state.indexes, state.boxes
        self._stops, self._roads = state.stops, state.roads
        self._connection_boxes = state.connection_boxes
        self._stop_symbols = state.stop_symbols
        self._indexes_ready = True

    def prepare_static_indexes(self,snapshot):
        if self._index_closed:return
        static=replace(snapshot,routes=(),stops=())
        key=_index_key(static)
        if self._static_index_job is not None and self._static_index_job.key==key:return
        if self._static_indexes is not None and _index_key(self._static_indexes.snapshot)==key:return
        self.cancel_static_indexes()
        job=_IndexJob(static,{},None)
        self._static_index_job=job
        job.signals.completed.connect(self._static_indexes_ready)
        job.signals.failed.connect(self._static_indexes_failed)
        QThreadPool.globalInstance().start(job)

    def cancel_static_indexes(self):
        if self._static_index_job is not None:self._static_index_job.cancel()
        self._static_index_job=self._static_indexes=None

    def _same_static_map(self,snapshot):
        return (self.snapshot.source_hash==snapshot.source_hash and self.snapshot.bounds==snapshot.bounds
                and self.snapshot.asset_signature==snapshot.asset_signature
                and self.snapshot.roads is snapshot.roads and self.snapshot.junctions is snapshot.junctions)

    def _adopt_static_indexes(self):
        state=self._static_indexes
        if state is not None and self._same_static_map(state.snapshot):
            self._index_cache=state.caches
            self._index_state=state
            self._static_indexes=None

    @Slot(object,object)
    def _static_indexes_ready(self,key,state):
        job=self._static_index_job
        if job is None or self.sender() is not job.signals:return
        self._static_index_job=None
        if self._index_closed:return
        self._static_indexes=state
        self._adopt_static_indexes()
        if not self._indexes_ready:self._start_index_job()

    @Slot(object,str)
    def _static_indexes_failed(self,key,message):
        self._static_indexes_ready(key,None)

    def _start_index_job(self):
        if (self._index_closed or self._indexes_ready or self._index_job is not None
                or self._index_failed_key == _index_key(self.snapshot)):
            return
        if self._static_index_job is not None and self._same_static_map(self._static_index_job.snapshot):
            return
        job = _IndexJob(self.snapshot, self._index_cache, self._index_state)
        job.signals.completed.connect(self._indexes_completed)
        job.signals.failed.connect(self._indexes_failed)
        self._index_job = job
        QThreadPool.globalInstance().start(job)

    @Slot(object, object)
    def _indexes_completed(self, key, state):
        self._index_job = None
        if self._index_closed:
            return
        if state is not None and key == _index_key(self.snapshot):
            self._publish_indexes(state)
            pending, self._pending_focus = self._pending_focus, None
            if pending is not None and pending[0] == key:
                self.focus_result(pending[1])
            self.prepare_frame()
            self.update()
        else:
            self._start_index_job()

    @Slot(object, str)
    def _indexes_failed(self, key, message):
        self._index_job = None
        if self._index_closed:
            return
        if key == _index_key(self.snapshot):
            self._index_failed_key = key
            self._notify_export_availability()
            self.render_failed.emit(message)
        else:
            self._start_index_job()

    def closeEvent(self, event):
        self._index_closed = True
        self.cancel_static_indexes()
        self.cancel_static_gpu_base()
        self.cancel_base_preparation()
        self._notify_export_availability()
        if self._index_job is not None:
            self._index_job.cancel()
        if self._vector_job is not None:
            self._vector_job.cancel()
        if self._gpu_job is not None:
            self._gpu_job.cancel()
        self._cancel_frame_job()
        self._scene_variants.clear()
        if self._gpu_pool is not None:
            self._gpu_pool.waitForDone()
        super().closeEvent(event)

    def showEvent(self, event):
        self._index_closed = False
        self._start_index_job()
        super().showEvent(event)
        if self._typed_gpu:
            self._gpu_pause.clear()
            self.prepare_frame()
        self._notify_export_availability()
        if self._vector_viewport is not None and not self._vector_gl_failed:
            QTimer.singleShot(250, self._check_vector_context)

    def hideEvent(self,event):
        if self._typed_gpu and self._line_analysis_busy:
            self._gpu_pause.set()
        super().hideEvent(event)

    def set_options(self, **options):
        unknown = set(options) - self.options.keys()
        if unknown:
            raise TypeError('Unknown map options: ' + ', '.join(sorted(unknown)))
        if 'direction' in options and options['direction'] not in ('whole','up','down'):
            raise ValueError('direction must be whole, up or down')
        changed = {key for key, value in options.items() if value != self.options[key]}
        if not changed:
            return
        legend_changed=any(key in options and options[key]!=self.options[key]
                           for key in ('legend_items','legend_external'))
        # These values are baked into prepared world paths. Route symbols,
        # labels and legends are interpreted at paint time and can retain them.
        base_changed = bool(changed.intersection(_GPU_BASE_OPTIONS))
        reuse_geometry = (not base_changed
                          and self._vector_prepared is not None
                          and self._vector_key == self._revision)
        reuse_gpu=(changed <= {'stops','stop_names','line_numbers','legend_items','legend_external'}
                   and self._gpu_scene is not None and self._gpu_key==self._revision)
        self.options.update(options)
        if base_changed:
            self._base_signature=None
        self._revision += 1
        self._invalidate_vectors()
        if reuse_geometry:
            self._vector_key = self._revision
            self._vector_surface.options = dict(self.options)
        if reuse_gpu:
            self._gpu_key=self._revision
        self._notify_export_availability()
        if legend_changed:self.legend_changed.emit()
        self.update()

    def _changed(self,interactive=False):
        self._fit_pending = False
        if interactive:
            self._auto_fit_active = False
        self._cancel_stale_frame_job()
        self._notify_export_availability()
        if interactive:
            self._render_timer.start(100)
        else:
            self._render_timer.stop()
        self.view_changed.emit(*self.center,self.zoom)
        if self._vector_viewport is not None:
            self._vector_viewport.update()
        self.update()

    def _fit_area(self):
        provider = getattr(self,'fit_viewport_provider',None)
        return provider() if provider is not None else QRectF(40,40,max(1,self.width()-80),max(1,self.height()-80))

    def _fit_bounds(self, bounds):
        x,z,xx,zz = bounds
        area = self._fit_area()
        self.zoom = min(max(1,area.width())/max(1,xx-x),max(1,area.height())/max(1,zz-z))
        self.zoom = max(.0001,min(100.,self.zoom))
        self.center = ((x+xx)/2-(area.center().x()-self.width()/2)/self.zoom,
                       (z+zz)/2+(area.center().y()-self.height()/2)/self.zoom)
        self._last_fit_bounds = tuple(bounds)
        self._last_fit_view = self.center,self.zoom
        self._last_fit_area = area.getRect()
        self._auto_fit_active = True
        self._changed()

    def refit_if_unchanged(self):
        if (getattr(self,'_auto_fit_active',False)
                and getattr(self,'_last_fit_view',None) == (self.center,self.zoom)
                and hasattr(self,'_last_fit_bounds')
                and self._fit_area().getRect() != getattr(self,'_last_fit_area',None)):
            self._fit_bounds(self._last_fit_bounds)

    def fit_to_map(self):
        self._fit_bounds(self.snapshot.bounds)

    reset_view = fit_to_map



    def _zoom(self, factor, anchor=None, destination=None):
        if anchor is None:
            anchor = QPointF(self.width()/2,self.height()/2)
        before = self.screen_to_world(anchor)
        self.zoom = max(.0001,min(100.,self.zoom*factor))
        after = self.screen_to_world(anchor if destination is None else destination)
        self.center = (self.center[0]+before[0]-after[0],self.center[1]+before[1]-after[1])
        self._changed(interactive=True)

    def _pan(self, delta, center=None):
        center = self.center if center is None else center
        self.center = (center[0]-delta.x()/self.zoom,center[1]+delta.y()/self.zoom)
        self._changed(interactive=True)

    def touch_navigate(self, before, after, factor):
        """Publish a single view with the gesture's new scale and centroid."""
        if factor == 1. and after == before:
            return
        self._zoom(factor, self.mapFromGlobal(before), self.mapFromGlobal(after))
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def touch_navigation_end(self):
        self._drag = None
        self._render_timer.stop()
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.update()

    def zoom_in(self):
        self._zoom(1.35)

    def zoom_out(self):
        self._zoom(1/1.35)

    def event(self, event):
        if (event.type() == QEvent.Type.NativeGesture
                and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture):
            factor = 1. + event.value()
            if factor > 0.:
                self._zoom(factor, event.position())
            event.accept()
            return True
        return super().event(event)

    def wheelEvent(self,event):
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            self._zoom(2 ** (delta/480),event.position())
            event.accept()

    def mousePressEvent(self,event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag = (event.position(),self.center)
            self._drag_moved = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self,event):
        if self._drag:
            origin,center = self._drag
            delta = event.position()-origin
            if delta.manhattanLength() >= QApplication.startDragDistance():
                self._drag_moved = True
            self._pan(delta, center)
            event.accept()

    def mouseReleaseEvent(self,event):
        if event.button() == Qt.MouseButton.LeftButton:
            clicked = self._drag is not None
            if self._drag:
                self.mouseMoveEvent(event)
                clicked = not self._drag_moved
            self._drag = None
            self._render_timer.stop()
            self.update()
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            event.accept()
            if clicked:
                building = self.building_at(event.position())
                if building is not None:
                    self.buildingClicked.emit(building.id, event.globalPosition().toPoint())

    def building_at(self, position):
        """Hit only visible saved footprints; a bounding box is not a building."""
        if not self._indexes_ready or not self.options.get('buildings', True):
            return None
        index = self._indexes.get('buildings')
        if index is None:
            return None
        x, z = self.screen_to_world(position)
        hits = []
        for building in index.query((x, z, x, z)):
            if len(building.polygon) < 3:
                continue
            polygon = QPolygonF([QPointF(p[0], p[2]) for p in building.polygon])
            if polygon.containsPoint(QPointF(x, z), Qt.FillRule.OddEvenFill):
                hits.append(building)
        return max(hits, key=lambda b: (b.position[1], b.id), default=None)

    def resizeEvent(self,event):
        super().resizeEvent(event)
        if self._vector_viewport is not None:
            self._vector_viewport.setGeometry(self.rect())
        if self._fit_pending:
            self.fit_to_map()
        self._cancel_stale_frame_job()
        self._notify_export_availability()

    def search(self,text):
        if not self._indexes_ready:
            return []
        needle = str(text).strip().casefold()
        if not needle:
            return []
        results = []
        for kind,name in (('route','routes'),('stop','stops'),('building','buildings')):
            boxes = {item.id:box for item,box in self._indexes.get(name,_SpatialIndex([],self.snapshot.bounds)).entries}
            for item in getattr(self.snapshot,name):
                if kind=='stop' and item.can_stop is False:
                    continue
                label = self.route_label(item) if kind == 'route' else item.name
                if needle in label.casefold() or needle == str(item.id) or (kind=='route' and needle==str(item.number)):
                    results.append(MapSearchResult(kind,item.id,label,boxes.get(item.id,self.snapshot.bounds)))
        return results

    def focus_result(self,result):
        if result.kind=='stop' and any(stop.id==result.id and stop.can_stop is False
                                       for stop in self.snapshot.stops):
            return False
        if not self._indexes_ready:
            if any(item.id == result.id for item in getattr(self.snapshot, result.kind+'s', ())):
                self._pending_focus = (_index_key(self.snapshot), result)
                return True
            return False
        # Resolve again against the current snapshot rather than stale result bounds.
        for item,box in self._indexes.get(result.kind+'s',_SpatialIndex([],self.snapshot.bounds)).entries:
            if item.id == result.id:
                self._highlight = (result.kind,result.id)
                if result.kind=='stop':
                    from semantic_colors import canonical_key
                    modes=self.options['layer_modes']
                    routes=(r for r in self.snapshot.routes if self.options['routes'] and
                            (modes is None or canonical_key('mode',r.mode) in modes))
                    position=next((p for s,p in self._display_stops(tuple(routes),clip=False)
                                   if s.id==result.id),None)
                    if position is not None:
                        box=(position[0],position[2],position[0],position[2])
                if result.kind == 'route':
                    self._fit_bounds(box)
                else:
                    self.center = ((box[0]+box[2])/2,(box[1]+box[3])/2)
                    self.zoom = max(self.zoom,1.5)
                    self._changed()
                return True
        return False




















    def _render_key(self):
        return (self._revision,self.width(),self.height(),self.devicePixelRatioF(),self.font().toString(),self._highlight)

    def _invalidate_vectors(self):
        self._cancel_open_routes()
        self._fallback_paint_frame = None
        self._vector_failed_key = None
        self._vector_presented_key = None
        self._vector_presented_view = None
        if self._vector_job is not None:
            self._vector_job.cancel()
        if self._gpu_job is not None:
            self._gpu_job.cancel()
        self._cancel_frame_job()

    def _cancel_frame_job(self):
        if self._frame_job is not None:
            self._frame_job.cancel()

    def _cancel_stale_frame_job(self):
        job=self._frame_job
        if job is not None and (job.key!=self._render_key() or job.view!=(*self.center,self.zoom)):
            job.cancel()

    def _current_base_key(self):
        if self._base_signature is None:
            self._base_signature = _gpu_base_key(self.snapshot,self.options)
        return self._base_signature

    def _current_base_binding(self):
        signature=self._current_base_key()
        owner=getattr(self,'_presentation_owner',None)
        root=self._runtime_scene_cache
        cached=self._base_binding_cache
        if cached is None or cached[0] is not signature or cached[1] is not owner or cached[2]!=root:
            binding,_=_base_binding(self.snapshot,self.options,signature,root,owner)
            self._base_binding_cache=(signature,owner,root,binding)
        return self._base_binding_cache[3]

    def _retained_gpu_base(self):
        if self._gpu_scene is not None and self._gpu_base_signature == self._current_base_key():
            return self._gpu_scene.base
        cached=self._scene_variants.get_base(self._current_base_binding())
        return cached[0].base if cached is not None else None
        return None

    def _prepare_vectors(self):
        native=self._vector_viewport is not None and not self._vector_gl_failed
        def reusable(prepared):
            return prepared is not None and (native or getattr(prepared,'base_complete',True))

        if self._vector_key == self._revision and reusable(self._vector_prepared):
            return True
        if self._index_closed or self._vector_failed_key == self._revision:
            return False
        if self._vector_job is not None:
            return False
        binding=self._current_base_binding()
        if any(key[0]==binding for key in self._base_jobs):return False
        if native and self._static_gpu_pending(self._current_base_key()):return False
        surface = _FrameSurface(self)
        signature = surface._gpu_base_signature = self._current_base_key()
        previous = self._vector_surface
        if (reusable(self._vector_prepared) and previous is not None
                and getattr(previous,'_gpu_base_signature',None) == signature):
            self._vector_key = self._revision
            self._vector_prepared = replace(self._vector_prepared,
                                            routes=surface.snapshot.routes, stops=surface.snapshot.stops)
            surface._vector_prepared = self._vector_prepared
            self._vector_surface = surface
            return True
        cached=self._scene_variants.get(_scene_variant_key(self.snapshot,self.options,signature))
        if cached is not None and reusable(cached[1]):
            self._vector_key,self._vector_prepared=self._revision,cached[1]
            surface._vector_prepared=cached[1]
            self._vector_surface=surface
            return True
        cached=self._scene_variants.get_base(binding)
        if cached is not None and reusable(cached[1]):
            self._vector_key=self._revision
            self._vector_prepared=replace(cached[1],routes=surface.snapshot.routes,stops=surface.snapshot.stops)
            surface._vector_prepared=self._vector_prepared
            self._vector_surface=surface
            return True
        if native and ((isinstance(binding,Path) and binding.is_file())
                       or self._scene_variants.get_mesh(signature) is not None):
            from map_vector import gpu_vector_template
            self._vector_key=self._revision
            self._vector_prepared=surface._vector_prepared=gpu_vector_template(surface.snapshot)
            self._vector_surface=surface
            return True
        surface._vector_prepared = None
        if not self._async_render:
            from map_vector import build_vector_map
            try:
                prepared = build_vector_map(surface)
            except Exception as error:
                self._vectors_failed(self._revision, str(error))
                return False
            self._vector_key = self._revision
            self._vector_prepared = prepared
            self._vector_surface = surface
            return True
        job = _VectorJob(surface, self._revision)
        job.signals.completed.connect(self._vectors_completed)
        job.signals.failed.connect(self._vectors_failed)
        self._vector_job = job
        QThreadPool.globalInstance().start(job)
        return False

    @Slot(object, object, object)
    def _vectors_completed(self, key, prepared, surface):
        if self._vector_job is not None and self._vector_job.key == key:
            self._vector_job = None
        if self._index_closed:
            return
        if key != self._revision or prepared is None:
            if self._vector_job is None:
                self.prepare_frame()
            return
        self._vector_key, self._vector_prepared = key, prepared
        self._vector_surface = surface
        self.prepare_frame()
        self.update()

    @Slot(object, str)
    def _vectors_failed(self, key, message):
        if self._vector_job is not None and self._vector_job.key == key:
            self._vector_job = None
        if self._index_closed:
            return
        if key != self._revision:
            self.prepare_frame()
            return
        self._vector_failed_key = key
        self._notify_export_availability()
        self.render_failed.emit(message)

    def _paint_vectors(self, painter, *, overlays):
        from map_vector import paint_vector_map
        surface = self._vector_surface
        surface._size = QSize(self.width(), self.height())
        surface._font = self.font()
        surface.ratio = self.devicePixelRatioF()
        surface.center, surface.zoom = self.center, self.zoom
        surface._highlight = self._highlight
        paint_vector_map(painter, surface, self._vector_prepared, overlays)

    def set_presentation_owner(self, owner):
        self._presentation_owner=owner

    def set_typed_gpu(self,enabled):
        if self._typed_gpu==enabled:return
        self.stop_typed_gpu()
        self._typed_gpu=enabled
        self._typed_gpu_stopping=False
        self._line_analysis_busy=False
        self._gpu_pause.clear()

    def set_line_analysis_busy(self,busy):
        if not self._typed_gpu or self._typed_gpu_stopping or self._line_analysis_busy==busy:return
        self._line_analysis_busy=busy
        if busy and not self.isVisible():
            self._gpu_pause.set()
        else:
            self._gpu_pause.clear()
            if not busy and not self.isVisible():self.prepare_frame()

    def stop_typed_gpu(self):
        if not self._typed_gpu:return
        self._typed_gpu_stopping=True
        for job in self._base_jobs.values():
            if job.pause is not None:job.cancel()
        if self._gpu_job is not None and self._gpu_job.pause is not None:
            self._gpu_job.cancel()

    def _submit_typed_gpu(self,job):
        if self._gpu_pool is None:
            self._gpu_pool=QThreadPool(self)
            self._gpu_pool.setMaxThreadCount(1)
        self._gpu_pool.start(job)

    def _prepare_gpu(self):
        if self._gpu_key==self._revision and self._gpu_scene is not None:
            return True
        if self._gpu_job is not None or self._index_closed:
            return False
        if self._open_routes_job is not None:
            return False
        isolated=self._typed_gpu and self._async_render
        if isolated and (self._typed_gpu_stopping or self._gpu_pause.is_set()):
            return False
        surface=_FrameSurface(self)
        signature=self._current_base_key()
        surface._presentation_owner=self._presentation_owner
        surface._runtime_scene_cache=self._runtime_scene_cache
        surface._gpu_base_signature=signature
        surface._gpu_base_binding=self._current_base_binding()
        surface._palette_candidate=self._scene_variants.get_mesh(signature)
        surface._open_gpu_routes=self._open_routes
        surface._scene_variant_key=_scene_variant_key(surface.snapshot,surface.options,signature)
        cached=self._scene_variants.get(surface._scene_variant_key)
        if cached is not None:
            from map_gpu_annotations import AnnotationCache
            self._gpu_completed(self._revision,
                (cached[0],AnnotationCache(surface,self._vector_prepared)),surface)
            return True
        base=self._retained_gpu_base()
        job=_GpuJob(surface,self._revision,self._vector_prepared,base=base,
                    resource_sizes=self._scene_variants.resource_sizes(),
                    pause=self._gpu_pause if isolated else None,shutdown=self._gpu_shutdown if isolated else None)
        job.signals.completed.connect(self._gpu_completed)
        job.signals.failed.connect(self._gpu_failed)
        self._gpu_job=job
        if isolated:
            self._submit_typed_gpu(job)
        elif self._async_render:
            QThreadPool.globalInstance().start(job)
        else:
            job.run()
        return self._gpu_key==self._revision and self._gpu_scene is not None

    @Slot(object,object,object)
    def _gpu_completed(self,key,result,surface):
        if self._gpu_job is not None and self._gpu_job.key==key:
            if self._gpu_job.pause is not None and self._gpu_job.cancelled.is_set():result=None
            self._gpu_job=None
        if self._index_closed:
            return
        if key!=self._revision or result is None:
            self.prepare_frame()
            return
        self._gpu_scene,self._gpu_annotations=result
        prepared=getattr(surface,'_vector_prepared',None)
        if prepared is not None and prepared is not self._vector_prepared:
            self._vector_key,self._vector_prepared,self._vector_surface=key,prepared,surface
        if hasattr(surface,'_scene_variant'):
            try:
                self._scene_variants.put(surface._scene_variant_key,surface._scene_variant,
                                         surface._scene_resources,base_binding=getattr(surface,'_gpu_base_binding',None),
                                         mesh_signature=surface._gpu_base_signature)
            except Exception:
                # Never let cache bookkeeping fail an already valid frame.
                self._scene_variants.clear()
        # Publish cache identity only with an accepted completed layer pair.
        # Strong source references make the identity signature safe across
        # route queries, even after their former snapshots are released.
        self._gpu_base_signature=surface._gpu_base_signature
        snapshot=surface.snapshot
        self._gpu_base_sources=(snapshot.roads,snapshot.junctions,snapshot.buildings)
        self._gpu_key=key
        self._prepare_deferred_bases()
        self.prepare_frame()
        if not self.isVisible() and self.is_prepared():
            self.frame_ready.emit()
        self.update()

    @Slot(object,str)
    def _gpu_failed(self,key,message):
        cancelled=False
        if self._gpu_job is not None and self._gpu_job.key==key:
            cancelled=self._gpu_job.pause is not None and self._gpu_job.cancelled.is_set()
            self._gpu_job=None
        if self._index_closed:
            return
        if cancelled or key!=self._revision:
            self.prepare_frame()
            return
        self._vector_paint_failed(self._render_key(),(*self.center,self.zoom),message)

    def _paint_gpu_annotations(self,painter):
        from map_gpu_annotations import paint_annotations
        surface=self._vector_surface
        surface._size=QSize(self.width(),self.height())
        surface._font=self.font()
        surface.ratio=self.devicePixelRatioF()
        surface.center,surface.zoom=self.center,self.zoom
        surface._highlight=self._highlight
        paint_annotations(painter,surface,self._vector_prepared,self._gpu_annotations)

    def _vector_presented(self, key, view):
        if self._index_closed or key != self._render_key() or view != (*self.center, self.zoom):
            return
        changed = (self._vector_presented_key, self._vector_presented_view) != (key, view)
        self._vector_presented_key, self._vector_presented_view = key, view
        self._frame_key, self._frame_view = key, view
        self._failed_frame_key = self._failed_frame_view = None
        self._notify_export_availability()
        if changed:
            self.frame_ready.emit()

    def _vector_paint_failed(self, key, view, message):
        if self._index_closed or key != self._render_key() or view != (*self.center, self.zoom):
            return
        # A missing GL context changes the device, never the map data or the
        # vector scaling rules. The parent can replay the same world paths.
        self._vector_gl_failed = True
        self.cancel_base_preparation()
        self.cancel_static_gpu_base()
        self._vector_gl_error = str(message)
        self._vector_presented_key = self._vector_presented_view = None
        if self._vector_viewport is not None:
            self._vector_viewport.hide()
        self._notify_export_availability()
        self.prepare_frame()
        self.update()

    def _check_vector_context(self):
        viewport = self._vector_viewport
        if (not self._index_closed and self.isVisible() and self.width()>0 and self.height()>0
                and viewport is not None and not viewport.isValid()):
            self._vector_paint_failed(self._render_key(), (*self.center,self.zoom),
                                      'OpenGL context unavailable')

    def prepare_frame(self):
        """Prewarm hidden map pages using their current layout, without blocking."""
        if (self._vector_viewport is not None and not self._vector_gl_failed
                and self._vector_viewport.geometry()!=self.rect()):
            self._vector_viewport.setGeometry(self.rect())
            self._vector_presented_key=self._vector_presented_view=None
        self._notify_export_availability()
        self._cancel_stale_frame_job()
        if not self._indexes_ready:
            self._start_index_job()
            self.prepare_open_gpu()
            return
        if self.width()<=0 or self.height()<=0:
            return
        if not self._prepare_vectors():
            return
        if self._vector_viewport is not None and not self._vector_gl_failed:
            self._prepare_gpu()
        if self._vector_viewport is not None and not self._vector_gl_failed:
            self._cancel_frame_job()
            if self.isVisible() and (self._vector_presented_key != self._render_key()
                    or self._vector_presented_view != (*self.center,self.zoom)):
                self._vector_viewport.update()
            return
        key=self._render_key()
        view = (*self.center,self.zoom)
        if key==self._failed_frame_key and view==self._failed_frame_view:
            return
        if self._frame is None or key!=self._frame_key or (view!=self._frame_view and (self._async_render or not self._render_timer.isActive())):
            if self._async_render:
                if self._frame_job is None:
                    job=_FrameJob(_FrameSurface(self),key,view)
                    job.signals.completed.connect(self._frame_completed)
                    job.signals.failed.connect(self._frame_failed)
                    self._frame_job=job
                    self._notify_export_availability()
                    QThreadPool.globalInstance().start(job)
            else:
                self._render_frame(key,view)

    def prepare_open_frame(self):
        """Finish the actual native viewport while its page is still covered."""
        self.prepare_frame()
        if self.can_export():return True
        viewport=self._vector_viewport
        if viewport is not None and not self._vector_gl_failed:
            prepared=self.is_prepared()
            if not prepared:
                base=self._retained_gpu_base() if self._gpu_job is not None or self._open_routes_job is not None else None
                if base is None or not self._indexes_ready or self.width()<=0 or self.height()<=0:return False
                stamp=(self._revision,id(base),self.center,self.zoom,self.size(),self.devicePixelRatioF())
                if stamp==self._open_base_stamp:return False
                self._open_base_stamp=stamp
            viewport.setGeometry(self.rect())
            try:image=viewport.grabFramebuffer()
            except RuntimeError:image=None
            if prepared and (image is None or image.isNull() or not viewport.isValid()):
                self._vector_paint_failed(self._render_key(),(*self.center,self.zoom),
                                          'OpenGL context unavailable')
                self.prepare_frame()
        return self.can_export()

    def retry_failed_frame(self):
        if (self._index_failed_key is None and self._vector_failed_key is None
                and self._failed_frame_key is None):
            return
        self._index_failed_key = self._vector_failed_key = None
        self._failed_frame_key = self._failed_frame_view = None
        self.prepare_frame()

    def paintEvent(self,event):
        key, view = self._render_key(), (*self.center, self.zoom)
        if self._vector_viewport is not None and not self._vector_gl_failed:
            current = ((self._vector_presented_key, self._vector_presented_view) == (key, view)
                       and self._gpu_key == self._revision and self._gpu_scene is not None)
        elif self._vector_viewport is not None:
            current = ((self._vector_presented_key, self._vector_presented_view) == (key, view)
                       and self._fallback_paint_frame is not None and self._fallback_paint_frame[:2] == (key, view))
        else:
            current = self._frame is not None and (self._frame_key, self._frame_view) == (key, view)
        if not current or not self._indexes_ready:
            self.prepare_frame()
            key, view = self._render_key(), (*self.center, self.zoom)
        if self._vector_viewport is not None:
            if not self._vector_gl_failed:
                # The opaque GL child owns the map pixels. Fluent controls and
                # the independent legend remain siblings in MapSurface.
                return
            if (self._vector_key == self._revision and self._vector_prepared is not None
                    and getattr(self._vector_prepared,'base_complete',True)):
                painter = QPainter(self)
                if (self._failed_frame_key,self._failed_frame_view) == (key,view):
                    painter.fillRect(self.rect(),QColor(MAP_BACKGROUND))
                    painter.end()
                    return
                try:
                    cached = self._fallback_paint_frame
                    if cached is None or cached[:2] != (key, view):
                        ratio = self.devicePixelRatioF()
                        frame = QImage(round(self.width()*ratio), round(self.height()*ratio),
                                       QImage.Format.Format_ARGB32_Premultiplied)
                        frame.setDevicePixelRatio(ratio)
                        fallback = QPainter(frame)
                        try:
                            self._paint_vectors(fallback, overlays=True)
                        finally:
                            fallback.end()
                        cached = self._fallback_paint_frame = key, view, frame
                    painter.drawImage(QPointF(), cached[2])
                except Exception as error:
                    # This is the current synchronous device paint, not a
                    # late hidden preview; its failure invalidates readiness.
                    self._vector_presented_key = self._vector_presented_view = None
                    self._frame_failed(key, view, str(error))
                    return
                finally:
                    painter.end()
                self._vector_presented(key, view)
                return
        painter = QPainter(self)
        key=self._render_key()
        painter.fillRect(self.rect(),QColor(MAP_BACKGROUND))
        if self._frame is not None and key==self._frame_key:
            painter.save()
            x,z,zoom = self._frame_view
            factor = self.zoom/zoom
            painter.translate(self.width()/2*(1-factor)+(x-self.center[0])*self.zoom,
                              self.height()/2*(1-factor)+(self.center[1]-z)*self.zoom)
            painter.scale(factor,factor)
            painter.drawImage(QPointF(0,0),self._frame)
            painter.restore()
        painter.setFont(self.font())
        self._draw_scale(painter)
        self._draw_legend(painter)
        painter.end()

    @Slot(object,object,object,object)
    def _frame_completed(self,key,view,frame,surface):
        if self._frame_job is not None and (self._frame_job.key,self._frame_job.view)==(key,view):
            self._frame_job=None
        if self._index_closed:
            return
        if frame is None:
            self._notify_export_availability()
            self.prepare_frame()
            return
        if (self._vector_viewport is not None and self.isVisible()
                and self._vector_presented_key == self._render_key()
                and self._vector_presented_view == (*self.center, self.zoom)):
            return
        if key==self._render_key() and view==(*self.center,self.zoom):
            self._frame,self._frame_key,self._frame_view=frame,key,view
            if (self._vector_prepared is not None
                    and surface._vector_prepared is self._vector_prepared
                    and self._vector_key == self._revision
                    and self._vector_presented_key != key):
                # The worker has finished with these paint values. Transfer
                # its warmed paths to the first native paint without sharing
                # mutable caches with an active job or replacing live caches.
                self._vector_surface=surface
            self._base_cache=surface._base_cache
            for name in ('_world_polygons','_continuous_cache','_path_keys','_path_bounds'):
                setattr(self,name,getattr(surface,name))
            self._notify_export_availability()
            if view==(*self.center,self.zoom) and self.can_export():
                self.frame_ready.emit()
        else:
            self._notify_export_availability()
        self.update()
        if not self.isVisible() and (key!=self._render_key() or view!=(*self.center,self.zoom)):
            self.prepare_frame()

    @Slot(object,object,str)
    def _frame_failed(self,key,view,message):
        if self._frame_job is not None and (self._frame_job.key,self._frame_job.view)==(key,view):
            self._frame_job=None
        if self._index_closed:
            return
        if (self._vector_presented_key == self._render_key()
                and self._vector_presented_view == (*self.center,self.zoom)):
            return
        if key==self._render_key() and view==(*self.center,self.zoom):
            self._failed_frame_key=key
            self._failed_frame_view=view
            self._notify_export_availability()
            self.render_failed.emit(message)
        else:
            self.prepare_frame()

    def _render_frame(self,key,view):
        ratio = self.devicePixelRatioF()
        frame = QImage(round(self.width()*ratio),round(self.height()*ratio),QImage.Format.Format_ARGB32_Premultiplied)
        frame.setDevicePixelRatio(ratio)
        painter = QPainter(frame)
        _FrameSurface(self)._paint(painter,overlays=False)
        painter.end()
        self._frame,self._frame_key,self._frame_view = frame,key,view
        self._notify_export_availability()
        self.frame_ready.emit()





    def is_prepared(self):
        """Current data is ready; a viable GPU still requires presentation."""
        if self._vector_viewport is None or self._vector_gl_failed:
            return self.can_export()
        return (not self._index_closed and self._indexes_ready
                and self.width()>0 and self.height()>0
                and self._vector_key==self._revision and self._vector_prepared is not None
                and self._gpu_key==self._revision and self._gpu_scene is not None
                and self._index_failed_key!=_index_key(self.snapshot)
                and any((self.snapshot.roads,self.snapshot.buildings,self.snapshot.routes,
                         self.snapshot.stops,self.snapshot.junctions)))

    def can_export(self):
        """Whether a complete frame exists for the exact current viewport."""
        if (self._vector_viewport is not None and not self._vector_gl_failed
                and (self._gpu_key!=self._revision or self._gpu_scene is None)):
            return False
        if self._vector_viewport is not None and (self.isVisible() or not self._vector_gl_failed):
            key, view = self._render_key(), (*self.center, self.zoom)
            return (not self._index_closed and self._indexes_ready
                    and self.width()>0 and self.height()>0
                    and self._vector_key == self._revision
                    and self._vector_prepared is not None
                    and self._vector_presented_key == key
                    and self._vector_presented_view == view
                    and (self._failed_frame_key, self._failed_frame_view) != (key, view)
                    and self._index_failed_key != _index_key(self.snapshot)
                    and any((self.snapshot.roads,self.snapshot.buildings,self.snapshot.routes,
                             self.snapshot.stops,self.snapshot.junctions)))
        if (self._index_closed or not self._indexes_ready or self._frame is None
                or self._frame.isNull() or self.width()<=0 or self.height()<=0
                or self._frame_job is not None
                or self._frame_view != (*self.center, self.zoom)
                or not any((self.snapshot.roads, self.snapshot.buildings,
                            self.snapshot.routes, self.snapshot.stops, self.snapshot.junctions))):
            return False
        key = self._render_key()
        return (self._frame_key == key
                and (self._failed_frame_key, self._failed_frame_view) != (key, self._frame_view)
                and self._index_failed_key != _index_key(self.snapshot))

    def _notify_export_availability(self):
        available = self.can_export()
        if available != self._export_available:
            self._export_available = available
            self.export_availability_changed.emit(available)

    def legend_strip_height(self,width=None):
        """Measure the same independent strip that the UI and export paint."""
        if not self.options['legend_items']:return 0
        width=max(1,self.width() if width is None else int(width))
        image=QImage(1,1,QImage.Format.Format_ARGB32_Premultiplied)
        painter=QPainter(image);painter.setFont(ui_font(tokens.FONT_SIZE_CAPTION))
        try:items=self._legend_layout(painter,QRectF(0,0,width,1))
        finally:painter.end()
        return math.ceil(max(rect.bottom() for rect,_,_ in items)+8) if items else 0

    def paint_legend_strip(self,painter,rect):
        if not self.options['legend_items']:return
        painter.save()
        try:
            painter.setClipRect(rect)
            painter.fillRect(rect,QColor(tokens.CARD_BG))
            self._draw_legend(painter,QRectF(rect))
        finally:painter.restore()

    def export_size(self):
        extra=self.legend_strip_height() if self.options['legend_external'] else 0
        return QSize(self.width(),self.height()+extra)

    def export_image(self,path):
        """Export the current viewport, with the exact same rendering/options."""
        if not self.can_export():
            return False
        native=None
        if self._vector_viewport is not None and not self._vector_gl_failed:
            try:frame=self._vector_viewport.grabFramebuffer()
            except RuntimeError:frame=None
            if frame is not None and not frame.isNull() and not self._vector_gl_failed and self.can_export():
                native=frame
        image = QImage(self.export_size(),QImage.Format.Format_ARGB32_Premultiplied)
        painter = QPainter(image)
        try:
            if native is not None:
                painter.drawImage(QRectF(0,0,self.width(),self.height()),native)
            else:
                surface=_FrameSurface(self)
                if surface._vector_prepared is None or not surface._vector_prepared.base_complete:
                    from map_vector import build_vector_map
                    surface._vector_prepared=build_vector_map(surface)
                surface._paint(painter)
            data_overlay = getattr(self, '_simulation_data_overlay', None)
            if data_overlay is not None and not data_overlay.isHidden():
                data_overlay.paint_data(painter, software=native is None)
            planning_overlay = getattr(self, '_planning_overlay', None)
            if planning_overlay is not None:
                planning_overlay.paint_route(painter)
            if self.options['legend_external']:
                height=self.legend_strip_height()
                self.paint_legend_strip(painter,QRectF(0,self.height(),self.width(),height))
        finally:
            painter.end()
        return image.save(str(Path(path)))
