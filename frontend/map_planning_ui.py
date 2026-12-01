"""Shared desktop controller for saved-game planning and its map overlay."""
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import logging
from pathlib import Path
from threading import Condition, Event, Thread

from PySide6.QtCore import QLineF, QObject, QRectF, Qt, Signal, Slot
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from display_rules import compact_stop_name
from map_model import SOCIAL_GROUPS
from map_planning_labels import JourneyStop, PlanningLabels
from map_planning_names import planning_building_name
from map_transit_itinerary import ItineraryStep
from semantic_colors import color_for
import stats_tokens as tokens


_LOGGER = logging.getLogger(__name__)
_TICKS_PER_MINUTE = 600_000_000


def _context_ticks(session):
    value = session.get('simulation_time')
    if isinstance(value, str):
        if session.get('simulation_date') and len(value) <= 8:
            value = f"{session['simulation_date']} {value}"
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is not None:
        return None
    elapsed = value - datetime(1, 1, 1)
    minutes = elapsed.days * 1440 + elapsed.seconds // 60
    return minutes * _TICKS_PER_MINUTE or None


def _name(building):
    return planning_building_name(building) if building is not None else '—'


def _default_group(building):
    counts = {row.group: row.count for row in building.combined_groups if row.count is not None and row.count > 0}
    return max((i for i, name in enumerate(SOCIAL_GROUPS) if name in counts),
               key=lambda i: counts[SOCIAL_GROUPS[i]], default=None)


@dataclass(frozen=True)
class _SaveInput:
    path: Path
    managed_root: str | None
    source_hash: str | None = None
    owner: str | None = None
    map_path: Path | None = None
    parsed_path: Path | None = None

    def resolve(self, cancelled):
        if self.source_hash is None:
            return self.path
        candidates = [self.path]
        if self.parsed_path is not None:
            candidates.append(self.parsed_path)
        for root in self.map_path.parents:
            metadata = root / 'launch.json'
            if not metadata.is_file():
                continue
            try:
                launch = json.loads(metadata.read_text(encoding='utf-8-sig'))
                if launch.get('session_id') != self.owner:
                    continue
                declared = launch.get('source_save')
                if isinstance(declared, str) and declared:
                    candidates.append(root / declared)
                # Some historical descriptors contain a filename decoded with a
                # different Windows code page. Admit only the same save content.
                candidates.extend((root / 'profile' / 'Saves').glob('*.save'))
                candidates.extend(root.glob('*.save'))
                break
            except (OSError, ValueError):
                continue
        for path in dict.fromkeys(candidates):
            if cancelled():
                break
            if path.suffix.lower() != '.save' or not path.is_file():
                continue
            try:
                digest = sha256()
                with path.open('rb') as stream:
                    while not cancelled() and (block := stream.read(1024 * 1024)):
                        digest.update(block)
                if not cancelled() and digest.hexdigest() == self.source_hash:
                    return path
            except OSError:
                continue
        raise ValueError('Could not resolve the saved geometry source')


def _open_source(path, **options):
    from map_planning import NativePlanningSource

    return NativePlanningSource(path, **options)


class _PlanningSession:
    """A serialized native session with one replaceable pending UI request."""

    def __init__(self, save, geometry, cache_dir, factory, answer):
        self.save = save
        self.geometry = geometry
        self.cache_dir = cache_dir
        self.factory = factory
        self.answer = answer
        self.finished = Event()
        self._closed = Event()
        self._condition = Condition()
        self._pending = None
        Thread(target=self._run, daemon=True, name='map-planning').start()

    def submit(self, generation, operation, args, options):
        with self._condition:
            self._pending = generation, operation, args, options
            self._condition.notify()

    def clear_pending(self):
        with self._condition:
            self._pending = None

    def set_geometry(self, geometry):
        with self._condition:
            self.geometry = geometry

    def close(self):
        self._closed.set()
        with self._condition:
            self._condition.notify()

    def _run(self):
        source = None
        cancelled = self._closed.is_set
        try:
            def open_source():
                path = self.save.resolve(cancelled)
                if cancelled():
                    return None
                return self.factory(path, managed_root=self.save.managed_root,
                                    cache_dir=self.cache_dir, geometry=self.geometry)

            clock = None
            try:
                source = open_source()
                if source is not None:
                    clock = source.warmup(cancelled=cancelled)
            except Exception:
                if not cancelled():
                    _LOGGER.warning('Planning source warmup failed', exc_info=True)
            if not cancelled():
                self.answer(self, 0, 'warmup', clock, False)
            while not cancelled():
                with self._condition:
                    self._condition.wait_for(lambda: self._pending is not None or cancelled())
                    if cancelled():
                        break
                    generation, operation, args, options = self._pending
                    self._pending = None
                    geometry = self.geometry
                try:
                    if source is None:
                        source = open_source()
                        if source is None:
                            break
                    bind = getattr(source, 'set_geometry', None)
                    if bind is not None:
                        bind(geometry)
                    result = getattr(source, operation)(*args, cancelled=cancelled, **options)
                except Exception:
                    if cancelled():
                        break
                    _LOGGER.warning('Planning operation %s failed', operation, exc_info=True)
                    self.answer(self, generation, operation, None, True)
                else:
                    if not cancelled():
                        self.answer(self, generation, operation, result, False)
        finally:
            try:
                if source is not None:
                    source.close()
            finally:
                self.finished.set()


class PlanningOverlay(QWidget):
    def __init__(self, canvas, host):
        super().__init__(host)
        self.canvas = canvas
        self.route = None
        self.entries = ()
        self.step = self.step_point = None
        self.endpoints = (None, None)
        self._projection_key = self._label_key = None
        self._strokes = ()
        self._labels = None
        self.active = False
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setGeometry(canvas.geometry())
        self.hide()
        canvas.view_changed.connect(lambda *_: self.update())

    def set_route(self, route, entries=()):
        self.route = route if route is not None and route.status == 'ok' and route.paths else None
        self.entries = tuple(entries) if self.route is not None else ()
        self.step = self.step_point = None
        self._projection_key = self._label_key = None
        self._strokes = ()
        self._labels = None
        self._refresh()

    def set_step(self, step, point=None):
        self.step, self.step_point = step, point
        self.update()

    def set_endpoints(self, origin, destination):
        self.endpoints = (origin, destination)
        self._label_key = None
        self._refresh()

    def set_active(self, active):
        self.active = active
        self._refresh()

    def _refresh(self):
        self.setVisible(self.active and (self.route is not None or any(self.endpoints)))
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        self.paint_route(painter)

    def paint_route(self, painter):
        if not self.active:
            return
        self._prepare_scene()
        painter.save()
        painter.setClipRect(self.canvas.rect())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        selected = self.step.identity if self.step is not None else None
        for entry, path, _, color, dashed in self._strokes:
            if selected is None or entry is None or entry.step.identity != selected:
                self._paint_path(painter, path, color, dashed, 3, muted=selected is not None)
        if selected is not None:
            for entry, path, _, color, dashed in self._strokes:
                if entry is not None and entry.step.identity == selected:
                    self._paint_path(painter, path, color, dashed, 5, muted=False)
                    break
        self._labels.paint(painter)
        if self.step_point is not None:
            painter.setPen(QPen(QColor(tokens.CARD_BG), 2))
            painter.setBrush(QColor(tokens.TEXT_SECONDARY))
            painter.drawEllipse(self.canvas.world_to_screen(self.step_point), 6, 6)
        painter.restore()

    def _project(self, sections):
        traffic = []
        for entry, paths, color, dashed in sections:
            points = tuple(tuple(map(self.canvas.world_to_screen, path)) for path in paths if len(path) > 1)
            stroke = QPainterPath()
            for line in points:
                stroke.moveTo(line[0])
                for point in line[1:]:
                    stroke.lineTo(point)
            traffic.append((entry, stroke, points, color, dashed))
        return tuple(traffic)

    def _prepare_scene(self):
        canvas = self.canvas
        view = (*canvas.center, canvas.zoom, canvas.width(), canvas.height())
        if view != self._projection_key:
            if self.entries:
                parts = ((entry, entry.step.paths, entry.color, entry.step.kind == 'walk') for entry in self.entries)
            elif self.route is not None and self.route.mode == 'public':
                ride = getattr(self.route, 'ride_paths', ())
                walk = getattr(self.route, 'walk_paths', ())
                parts = ((None, walk, tokens.TEXT_SECONDARY, True),
                         (None, ride if ride or walk else self.route.paths, tokens.TEXT_SECONDARY, False))
            elif self.route is not None:
                walking = self.route.mode == 'walk'
                parts = ((None, self.route.paths, tokens.TEXT_SECONDARY if walking else tokens.ACCENT, walking),)
            else:
                parts = ()
            self._strokes = self._project(parts)
            self._projection_key = view
            self._label_key = None

        host = self.parentWidget()
        exclusions = [QRectF(10, canvas.height() - 55, 173, 44), QRectF(canvas.width() - 44, 10, 37, 54)]
        for name in ('search_button', 'search', 'results', 'controls'):
            widget = getattr(host, name, None)
            if widget is not None and not widget.isHidden():
                exclusions.append(QRectF(widget.geometry().translated(-self.pos())).adjusted(-4, -4, 4, 4))
        selected = self.step.identity if self.step is not None else None
        label_key = (view, selected, tuple(rect.getRect() for rect in exclusions))
        if label_key != self._label_key:
            rides = tuple((entry, points) for entry, _, points, _, _ in self._strokes
                          if entry is not None and entry.step.kind == 'ride')
            self._labels = PlanningLabels(canvas, self.endpoints, rides, selected, exclusions)
            self._label_key = label_key

    @staticmethod
    def _paint_path(painter, path, color, dashed, width, *, muted):
        if path.isEmpty():
            return
        casing, stroke = QColor(tokens.CARD_BG), QColor(color)
        if muted:
            casing.setAlpha(155)
            stroke.setAlpha(100)
        cap = Qt.PenCapStyle.FlatCap if dashed else Qt.PenCapStyle.RoundCap
        for shade, thickness in ((casing, width + 3), (stroke, width)):
            pen = QPen(shade, thickness, Qt.PenStyle.SolidLine, cap, Qt.PenJoinStyle.RoundJoin)
            if dashed:
                pen.setDashPattern([8 / thickness, 5 / thickness])
            painter.setPen(pen)
            painter.drawPath(path)


class PlanningController(QObject):
    _answered = Signal(object, int, str, object, bool)

    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.overlay = PlanningOverlay(page.canvas, page.surface)
        self.overlay.stackUnder(page.surface.loading)
        page.canvas._planning_overlay = self.overlay
        self.panel = None
        self.view = None
        self._factory = _open_source
        self._save = self._geometry = self._worker = None
        self._buildings = {}
        self._stops = {}
        self._generation = 0
        self._warming = self._querying = False
        self._source_clock_ticks = self._context_clock_ticks = self._departure_ticks = None
        self._retired = []
        self._answered.connect(self._receive, Qt.ConnectionType.QueuedConnection)
        self._reset_context()

    def set_source_factory(self, factory):
        self._factory = factory

    @property
    def available(self):
        return self._save is not None and bool(self._buildings)

    @property
    def warming(self):
        return self._warming

    def bind_panel(self, panel):
        self.panel = panel
        self.view = panel.trip_planning
        panel.planningAction.connect(self.building_action)
        self.view.groupChanged.connect(self._group_changed)
        self.view.departureChanged.connect(self._departure_changed)
        self.view.backRequested.connect(self._back)
        self.view.routeSelected.connect(self._open_route)
        self.view.itinerary.stepSelected.connect(self._select_step)
        self.view.destinationSelected.connect(self._open_destination)
        self.view.residentSelected.connect(self._open_resident)
        self.view.swapRequested.connect(self._swap_endpoints)
        status = self.page.status
        policy = status.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        status.setSizePolicy(policy)
        self._show_departure_default()

    def set_session(self, session, *, owner=None):
        if owner is not None:
            self.set_owner(owner, session)
        else:
            path = session.get('save_path')
            self._set_save(self._input(path, session.get('managed_root')) if path else None)
        self._context_clock_ticks = _context_ticks(session)
        self._show_departure_default()

    @staticmethod
    def _input(path, managed_root):
        return _SaveInput(Path(path).resolve(), managed_root)

    def prefetch_save(self, path, managed_root):
        self._set_save(self._input(path, managed_root))
        self._ensure_worker()

    def set_owner(self, owner, static):
        static = static or {}
        cached = static.get('save_path')
        save = _SaveInput(Path(owner.source_save).resolve(), static.get('managed_root'), owner.source_hash,
                          owner.source, owner.map_path, Path(cached) if cached else None)
        if save != self._save:
            self._set_save(save)

    def set_snapshot(self, snapshot):
        if self._geometry is snapshot:
            return
        self._geometry = snapshot
        self._buildings = {building.id: building for building in snapshot.buildings}
        self._stops = {stop.id: stop for stop in snapshot.stops if stop.can_stop is not False}
        if self.available:
            self._ensure_worker()
            self._worker.set_geometry(snapshot)

    def _set_save(self, save):
        if save == self._save:
            return
        if (save is not None and save.source_hash and self._save is not None and self._worker is not None
                and self._save.path == save.path and self._save.managed_root == save.managed_root):
            # The descriptor validates this would-be seed. The live worker
            # verifies its actual loaded hash when the geometry is attached.
            self._save = self._worker.save = save
            return
        self._save = save
        self._geometry = None
        self._buildings = {}
        self._stops = {}
        self._warming = False
        self._source_clock_ticks = self._departure_ticks = None
        self._invalidate()
        if self._worker is not None:
            self._worker.close()
            self._retired.append(self._worker)
            self._worker = None
        self._retired = [worker for worker in self._retired if not worker.finished.is_set()]
        self._reset_context()

    def _planning_departure(self):
        return self._departure_ticks or self._context_clock_ticks or self._source_clock_ticks

    def _show_departure_default(self):
        if self.view is not None:
            self.view.set_save_departure_ticks(self._planning_departure())

    def close(self):
        if self._save is not None:
            self.set_session({})
        self._retired = [worker for worker in self._retired if not worker.finished.is_set()]
        return not self._retired

    def _reset_context(self):
        self._context = None
        self._itinerary_return = None
        self.origin = self.destination = self.od_origin = self.od_destination = self.resident = None
        self.group = None
        self._destinations = {}
        self._manual_key = None
        if self.view is not None:
            self.view.show_routes(())
            self.view.show_destinations({}, {})
            self.view.show_residents(())
            self.panel.show_trip_planning(False)
        self._sync_status()

    def _sync_status(self):
        if self.view is not None:
            showing_route = self._context == 'transit' or self.overlay.route is not None
            self.page.status.setVisible(not (self.overlay.active and showing_route))

    def set_active(self, active):
        self.overlay.set_active(active)
        self._sync_status()
        if not active:
            self.overlay.set_step(None)
            if self.view is not None:
                self.view.itinerary.clearSelection()

    def building_action(self, action, building):
        if not self.available:
            return
        dock = self.page.docks['planning']
        dock.activate_panel('planning')
        dock.set_panel_collapsed('planning', False)
        self.panel.show_trip_planning(True)
        if action == 'od':
            self._invalidate()
            self.od_origin = building
            self.od_destination = self.resident = None
            self._destinations = {}
            self.view.show_destinations({}, {})
            self._show_context('od', _name(building))
            self.overlay.set_endpoints(building, None)
            self._submit('building_od', building.id)
            return

        if action == 'origin' and (self.origin is None or self.origin.id != building.id):
            self.group = _default_group(building)
        setattr(self, action, building)
        self._invalidate()
        self._show_manual()

    def _show_context(self, context, title):
        self._context = context
        self.view.show_context(context, title)
        self.view.set_state()
        self._sync_status()

    def _show_manual(self):
        self._show_context('manual', '规划')
        self.view.set_endpoints(_name(self.origin), _name(self.destination), self.group)
        self.overlay.set_endpoints(self.origin, self.destination)
        self.view.set_loading(self._warming)
        self._query_manual()

    def _query_manual(self):
        key = (self.origin.id, self.destination.id, self.group, self._planning_departure()) if (
            self.origin is not None and self.destination is not None and self.group is not None) else None
        if key == self._manual_key and key is not None:
            return
        self.view.show_routes(())
        self._manual_key = None
        if key is not None:
            if key[3] is None and self._warming:
                self.view.set_loading(True)
                return
            self._submit('plan', *key[:2], group=key[2], departure_ticks=key[3])

    def _departure_changed(self, ticks):
        if type(ticks) is not int or ticks == self._planning_departure():
            return
        self._departure_ticks = ticks
        if self._context == 'manual' or (self._context == 'transit' and self._itinerary_return == 'manual'):
            self._invalidate()
            self._show_manual()

    def _group_changed(self, group):
        if self.origin is not None and group >= 0 and self.group != group:
            self._invalidate()
            self.group = group
            self._show_manual()

    def _swap_endpoints(self):
        if self._context != 'manual' and not (self._context == 'transit' and self._itinerary_return == 'manual'):
            return
        self._invalidate()
        self.origin, self.destination = self.destination, self.origin
        if self.group is None and self.origin is not None:
            self.group = _default_group(self.origin)
        self._show_manual()

    def _open_destination(self, destination):
        if self._context != 'od':
            return
        self._invalidate()
        self.od_destination = destination
        self.resident = None
        self._show_context('residents', self.building_name(destination))
        self.overlay.set_endpoints(self.od_origin, self._buildings.get(destination))
        records = self._destinations[destination]
        self.view.show_residents(records)
        if records:
            selected = next((index for index, record in enumerate(records)
                             if record.mode is not None and record.has_saved_path), 0)
            self.view.resident_rows.setCurrentRow(selected)
            self._open_resident(records[selected])

    def _open_resident(self, entry):
        if self._context != 'residents':
            return
        if entry == self.resident:
            if self.overlay.route is not None:
                self._open_route(self.overlay.route)
            return
        self._invalidate()
        self.resident = entry
        self.overlay.set_endpoints(self._buildings.get(entry.origin_id), self._buildings.get(entry.destination_id))
        self.view.show_resident_route(None)
        self.view.set_state()
        if entry.mode is None or not entry.has_saved_path:
            self.view.set_state('路径暂不可用')
        else:
            self._submit('resident_route', entry)

    def _back(self):
        if self._context in ('transit', 'saved_route'):
            self.overlay.set_step(None)
            self.view.itinerary.clearSelection()
            context = self._itinerary_return
            title = '规划' if context == 'manual' else self.building_name(self.od_destination)
            self._show_context(context, title)
            if context == 'manual':
                self.view.select_manual_route(self.overlay.route)
            return
        self._invalidate()
        if self._context == 'residents':
            self.resident = self.od_destination = None
            self._show_context('od', _name(self.od_origin))
            self.overlay.set_endpoints(self.od_origin, None)
        elif self._context == 'od' and (self.origin is not None or self.destination is not None):
            self._show_manual()
        else:
            self._context = None
            self.panel.show_trip_planning(False)
            self._sync_status()

    def building_name(self, identity):
        return _name(self._buildings.get(identity))

    def building(self, identity):
        return self._buildings.get(identity)

    def _stop_name(self, identity, fallback=None):
        if identity is None:
            return ''
        stop = self._stops.get(identity)
        names = getattr(self.page, '_analytics_names_for', None)
        current = names(self._geometry).get(identity) if names is not None else None
        return fallback or compact_stop_name(current or (stop.name if stop is not None else '')) or ''

    def _itinerary_steps(self, route):
        query = getattr(self.page, '_planning_query', None) or self.page.query
        labels = query.line_labels
        lines = {line.id: line for line in self._geometry.routes}
        ride_count = sum(step.kind == 'ride' for step in route.steps)
        ride_index = 0
        entries = []
        for step in route.steps:
            if step.kind == 'ride':
                board = self._stop_name(step.board_stop_id, getattr(step, 'from_stop_name', None)) or '—'
                alight = self._stop_name(step.alight_stop_id, getattr(step, 'to_stop_name', None)) or '—'
                direction = self._stop_name(getattr(step, 'direction_stop_id', None),
                                            getattr(step, 'direction_stop_name', None))
                line = lines.get(step.line_id)
                color = color_for('mode', line.mode) if line is not None else tokens.TEXT_SECONDARY
                stops = self._ride_markers(step, line, board, alight, first=ride_index == 0,
                                           last=ride_index == ride_count - 1)
                entries.append(ItineraryStep(step, board, alight, labels.get(step.line_id) or '—', direction,
                                            color=color, stops=stops))
                ride_index += 1
            else:
                start = self.building_name(step.from_id) if step.from_kind == 'building' else self._stop_name(
                    step.from_id, getattr(step, 'from_stop_name', None)) or '—'
                end = self.building_name(step.to_id) if step.to_kind == 'building' else self._stop_name(
                    step.to_id, getattr(step, 'to_stop_name', None)) or '—'
                entries.append(ItineraryStep(step, start, end, transfer=step.from_kind == step.to_kind == 'stop'))
        return entries

    def _ride_markers(self, step, line, board, alight, *, first, last):
        positions = tuple(getattr(step, 'stop_positions', ()))
        if positions:
            markers = []
            for slot, identity, point in positions:
                boarding = slot == step.first_stop_index and identity == step.board_stop_id
                alighting = slot == step.last_stop_index and identity == step.alight_stop_id
                role = ('上车' if first else '换乘') if boarding else (
                    ('下车' if last else '换乘') if alighting else '')
                if not role and (identity not in self._stops or self._stops[identity].can_stop is not True):
                    continue
                name = board if boarding else alight if alighting else self._stop_name(identity)
                markers.append(JourneyStop(identity, '' if name == '—' else name, tuple(point), role))
            return tuple(markers)
        passed = tuple(getattr(step, 'passed_stop_names', ()))
        if not passed and line is not None and step.first_stop_index is not None and step.last_stop_index is not None:
            offset = int(line.depot_id is not None)
            start, end = step.first_stop_index - offset, step.last_stop_index - offset
            if (0 <= start < end < len(line.stop_ids)
                    and (line.stop_ids[start], line.stop_ids[end]) == (step.board_stop_id, step.alight_stop_id)):
                passed = tuple((identity, None) for identity in line.stop_ids[start + 1:end]
                               if identity in self._stops and self._stops[identity].can_stop is True)
        records = [(identity, self._stop_name(identity, name), '') for identity, name in passed]
        records = [(identity, name, role) for identity, name, role in records
                   if identity not in (step.board_stop_id, step.alight_stop_id)]
        records.extend(((step.board_stop_id, board, '上车' if first else '换乘'),
                        (step.alight_stop_id, alight, '下车' if last else '换乘')))
        return tuple(JourneyStop(identity, '' if name == '—' else name, self._stops[identity].position, role)
                     for identity, name, role in records if identity in self._stops)

    def _draw_route(self, route):
        has_itinerary = route.mode == 'public' and route.status == 'ok' and getattr(route, 'steps', ())
        entries = self._itinerary_steps(route) if has_itinerary else ()
        self.overlay.set_route(route, entries)
        self._sync_status()
        return entries

    def _open_route(self, route):
        if route is None or self._context not in ('manual', 'residents'):
            return
        entries = self._draw_route(route)
        if not entries:
            if self._context == 'residents' and route.status == 'ok' and self.resident is not None:
                self._itinerary_return = 'residents'
                self._context = 'saved_route'
                origin, destination = self.overlay.endpoints
                self.view.show_saved_route(route, _name(origin), _name(destination), self.resident)
                self._sync_status()
            return
        self._itinerary_return = self._context
        self._context = 'transit'
        self._sync_status()
        manual = self._itinerary_return == 'manual'
        origin, destination = self.overlay.endpoints
        self.view.set_state()
        self.view.show_itinerary(route, _name(origin), _name(destination), self.group if manual else None,
                                 entries, editable_group=manual,
                                 saved_departure_ticks=self.resident.departure_ticks if not manual and self.resident else None)

    def _select_step(self, step):
        if self._context != 'transit' or self.overlay.route is None:
            return
        point = None
        if not step.paths and step.from_kind == step.to_kind == 'stop' and step.from_id == step.to_id:
            stop = self._stops.get(step.from_id)
            point = stop.position if stop is not None else None
        self.overlay.set_step(step, point)
        self._reveal_step(((point,),) if point is not None else step.paths)

    def _reveal_step(self, paths):
        canvas = self.page.canvas
        points = [point for path in paths for point in path]
        if not points:
            return
        area = canvas._fit_area()
        if area.isEmpty():
            return
        projected = [tuple(map(canvas.world_to_screen, path)) for path in paths]
        if any(area.contains(point) for line in projected for point in line):
            return
        corners = (area.topLeft(), area.topRight(), area.bottomRight(), area.bottomLeft())
        edges = tuple(QLineF(a, b) for a, b in zip(corners, corners[1:] + corners[:1]))
        if any(QLineF(a, b).intersects(edge)[0] == QLineF.IntersectionType.BoundedIntersection
               for line in projected for a, b in zip(line, line[1:]) for edge in edges):
            return
        x, z = zip(*((point[0], point[2]) for point in points))
        left, right, bottom, top = min(x), max(x), min(z), max(z)
        fit = min((area.width() * .9) / max(1, right - left), (area.height() * .9) / max(1, top - bottom))
        midpoint = canvas.world_to_screen(((left + right) / 2, (bottom + top) / 2))
        canvas._zoom(min(1., fit / canvas.zoom), midpoint, area.center())

    def _invalidate(self):
        self._generation += 1
        self._querying = False
        self.overlay.set_route(None)
        self.overlay.set_endpoints(None, None)
        self._sync_status()
        if self._worker is not None:
            self._worker.clear_pending()
        if self.view is not None:
            self.view.set_loading(False)
            self.view.manual_rows.clearSelection()
            self.view.itinerary.clear()

    def _ensure_worker(self):
        if self._worker is None:
            self._warming = True
            self._worker = _PlanningSession(self._save, self._geometry, self.page.cache_dir,
                                            self._factory, self._answered.emit)

    def _submit(self, operation, *args, **options):
        self._ensure_worker()
        self._querying = True
        self.view.set_loading(True)
        self._worker.submit(self._generation, operation, args, options)

    @Slot(object, int, str, object, bool)
    def _receive(self, worker, generation, operation, result, failed):
        if worker is self._worker and operation == 'warmup':
            self._warming = False
            self._source_clock_ticks = (result // _TICKS_PER_MINUTE * _TICKS_PER_MINUTE
                                        if type(result) is int else None)
            self._show_departure_default()
            if self.view is not None and not self._querying:
                self.view.set_loading(False)
                if self._context == 'manual' and self._manual_key is None:
                    self._query_manual()
            return
        if worker is not self._worker or generation != self._generation:
            return
        self._querying = False
        self.view.set_loading(False)
        if operation == 'plan':
            self._manual_key = (self.origin.id, self.destination.id, self.group, self._planning_departure()) if not failed else None
            query = getattr(self.page, '_planning_query', None) or self.page.query
            colors = {route.id: color_for('mode', route.mode) for route in self._geometry.routes}
            default = self.view.show_routes(result or (), line_labels=getattr(query, 'line_labels', None),
                                            line_colors=colors)
            if result and all(route.status == 'unreachable' for route in result):
                self.view.set_state('不可达')
            if default is not None and self._context == 'manual':
                self._draw_route(default)
        elif operation == 'building_od' and not failed:
            for entry in result:
                self._destinations.setdefault(entry.destination_id, []).append(entry)
            self._destinations = dict(sorted(self._destinations.items(),
                key=lambda item: (-len(item[1]), self.building_name(item[0]), item[0])))
            names = {identity: self.building_name(identity) for identity in self._destinations}
            self.view.show_destinations(self._destinations, names)
            if not result:
                self.view.set_state('暂无已规划目的地')
        elif operation == 'resident_route' and result is not None:
            self.view.show_resident_route(result)
            self._open_route(result)
        if failed or (operation == 'resident_route' and result is None):
            self.view.set_state('路径暂不可用')
            if operation == 'resident_route':
                self.resident = None
