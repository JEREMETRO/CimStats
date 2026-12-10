"""Read-only building route planning over one isolated saved-game graph."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
import json
from math import dist, fsum
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Lock
import time

from map_model import Path as WorldPath, Point


MODES = ('walk', 'public', 'car')
@dataclass(frozen=True, slots=True)
class PlanningStep:
    identity: tuple
    kind: str
    from_id: int
    to_id: int
    from_kind: str
    to_kind: str
    distance_km: float | None
    paths: tuple[WorldPath, ...]
    line_id: int | None = None
    board_stop_id: int | None = None
    alight_stop_id: int | None = None
    first_stop_index: int | None = None
    last_stop_index: int | None = None
    direction_stop_id: int | None = None
    from_stop_name: str | None = None
    to_stop_name: str | None = None
    segment_refs: tuple[tuple[int, int, int, int], ...] = ()
    direction_stop_name: str | None = None
    passed_stop_names: tuple[tuple[int, str | None], ...] = ()
    station_count: int | None = None
    travel_time_ticks: int | None = None
    waiting_time_ticks: int | None = None
    departure_ticks: int | None = None
    arrival_ticks: int | None = None
    stop_positions: tuple[tuple[int, int, Point], ...] = ()
    terminal_completion_reason: int | None = None


@dataclass(frozen=True, slots=True)
class PlanningRoute:
    mode: str
    status: str
    reason: str | None
    distance_km: float | None
    impedance: int | None
    transfers: int | None
    paths: tuple[WorldPath, ...]
    distance_scope: str = 'trip'
    ride_distance_km: float | None = None
    walk_distance_km: float | None = None
    ride_paths: tuple[WorldPath, ...] = ()
    walk_paths: tuple[WorldPath, ...] = ()
    steps: tuple[PlanningStep, ...] = ()
    departure_ticks: int | None = None
    travel_time_ticks: int | None = None
    arrival_ticks: int | None = None
    choice_weight: float | None = None
    pool_probability: float | None = None
    candidate_count: int | None = None
    choice_version: int | None = None
    candidate_percent: int | None = None
    geometry_adjusted: bool = False
    sampled_metrics: tuple = ()
    delivered_metrics: dict | None = None
    signal_delay_ticks: int | None = None


@dataclass(frozen=True, slots=True)
class PlanningOD:
    citizen_id: int
    origin_id: int
    destination_id: int
    group: int
    mode: str | None
    departure_ticks: int | None
    has_saved_path: bool


def _paths(rows):
    return tuple(tuple(tuple(point) for point in path) for path in rows)


def _step_from_native(index, row):
    route = row.get('line_id')
    first, last = row.get('first_stop_index'), row.get('last_stop_index')
    identity = (index, row['kind'], row['from_kind'], row['from_id'], row['to_kind'], row['to_id'], route, first, last)
    return PlanningStep(identity, row['kind'], row['from_id'], row['to_id'], row['from_kind'], row['to_kind'],
                        row.get('distance_km'), _paths(row.get('paths', ())),
                        route, row.get('board_stop_id'), row.get('alight_stop_id'), first, last,
                        row.get('direction_stop_id'), row.get('from_stop_name'), row.get('to_stop_name'),
                        tuple(tuple(segment) for segment in row.get('transit', ())),
                        row.get('direction_stop_name'), tuple(tuple(v) for v in row.get('passed_stop_names', ())),
                        row.get('station_count'), row.get('travel_time_ticks'), row.get('waiting_time_ticks'),
                        row.get('departure_ticks'), row.get('arrival_ticks'),
                        tuple((slot, identity, tuple(point)) for slot, identity, point in row.get('stop_positions', ())),
                        row.get('terminal_completion_reason'))


def route_from_native(row):
    paths = _paths(row.get('paths', ()))
    distance_scope = row.get('distance_scope', 'trip')
    distance = (fsum(dist(a, b) for path in paths for a, b in zip(path, path[1:])) / 1000
                if row['status'] == 'ok' and distance_scope != 'unavailable'
                and 'paths' in row and row.get('geometry_complete', True) else None)
    return PlanningRoute(row['mode'], row['status'], row.get('reason'), distance,
                         row.get('impedance'), row.get('transfers'), paths, distance_scope,
                         row.get('ride_distance_km'), row.get('walk_distance_km'),
                         _paths(row.get('ride_paths', ())), _paths(row.get('walk_paths', ())),
                         tuple(_step_from_native(index, step) for index, step in enumerate(row.get('steps', ()))),
                         row.get('departure_ticks'), row.get('travel_time_ticks'), row.get('arrival_ticks'),
                         row.get('choice_weight'), row.get('pool_probability'), row.get('candidate_count'),
                         row.get('choice_version'), row.get('candidate_percent'), row.get('geometry_adjusted', False),
                         tuple(row.get('sampled_metrics', ())), row.get('delivered_metrics'))


def _file_identity(path):
    state = path.stat()
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


def _planning_input_assembly(service, routing_assembly):
    configured = os.environ.get('CIMSTATS_PLANNING_INPUT_ASSEMBLY')
    if configured:
        return Path(configured).resolve()
    if os.environ.get('CIM2_MODIFIER_ROUTING_ASSEMBLY'):
        return Path(routing_assembly)
    game = os.environ.get('CIM2_GAME_ROOT')
    if game:
        return Path(game) / 'CIM2_Data' / 'Managed' / 'Assembly-CSharp.dll'
    if service.managed.parent.name.lower() == 'cim2_data':
        return service.managed / 'Assembly-CSharp.dll'
    return Path(routing_assembly)


def _write_wire(path, value):
    staged = path.with_suffix('.partial')
    staged.write_text(json.dumps(value, separators=(',', ':')), encoding='utf-8')
    staged.replace(path)


def _routing_assembly(service, configured=None):
    if configured:
        return Path(configured).resolve()
    bundled = service.runtime_data / 'Assembly-CSharp.modifier-routing.dll'
    installed = _planning_input_assembly(service, bundled)
    if installed != bundled and installed.is_file():
        from map_planning_inputs import supports_installed_routing
        if supports_installed_routing(installed):
            return installed
    return bundled


class NativePlanningSource:
    """One worker per save. Calls are serial and belong on a background thread."""

    def __init__(self, save_path, *, managed_root=None, runtime_data=None, cache_dir=None, geometry=None,
                 modifier_assembly=None):
        from map_geometry import MapGeometryService
        self.save_path = Path(save_path).resolve()
        self._geometry_service = MapGeometryService(cache_dir=cache_dir, managed_root=managed_root,
                                                    runtime_data=runtime_data)
        artifact = modifier_assembly or os.environ.get('CIM2_MODIFIER_ROUTING_ASSEMBLY')
        self._configured_assembly = artifact
        self._assembly = (Path(artifact).resolve() if artifact else
                          self._geometry_service.runtime_data / 'Assembly-CSharp.modifier-routing.dll')
        self._geometry = geometry
        self._geometry_index = None
        self._plans = OrderedDict()
        self._source_hash = self._routing_hash = self.save_clock_ticks = None
        self._closed = Event()
        self._lock = Lock()
        self._process = None
        self._temporary = None
        self._identity = None
        self._number = 0
        self._input_assembly = None
        self._input_identity = None
        self._kernel_identity = None
        self._building_identity = None
        self.planning_inputs = None
        self.routing_status = None

    def _check(self, cancelled):
        from map_geometry import _check
        _check(lambda: self._closed.is_set() or (cancelled is not None and cancelled()))

    def _result(self, path, cancelled):
        deadline = time.monotonic() + 240
        while not path.is_file():
            self._check(cancelled)
            if self._process.poll() is not None:
                raise RuntimeError('Native planning worker closed before returning a result')
            if time.monotonic() >= deadline:
                raise TimeoutError('Native planning worker did not return a result')
            time.sleep(.025)
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        finally:
            path.unlink()
        if 'error' in value:
            raise RuntimeError(value['error'])
        if _file_identity(self.save_path) != self._identity:
            raise RuntimeError('Planning save changed during the query')
        self._check(cancelled)
        return value['value']

    def _start(self, cancelled):
        self._check(cancelled)
        if self._identity is not None and _file_identity(self.save_path) != self._identity:
            raise RuntimeError('Planning save changed after loading')
        if self._process is not None and self._process.poll() is None:
            from map_planning_prefabs import CATALOG
            if (self._input_identity == _file_identity(self._input_assembly)
                    and self._kernel_identity == _file_identity(self._assembly)
                    and self._building_identity == _file_identity(self._geometry_service.runtime_data/CATALOG)):
                return
            self._plans.clear()
        self._stop()
        self._identity = _file_identity(self.save_path)
        service = self._geometry_service
        from map_planning_prefabs import CATALOG
        self._building_identity = _file_identity(service.runtime_data/CATALOG)
        from map_planning_inputs import read_planning_inputs
        self._assembly = _routing_assembly(service, self._configured_assembly)
        self._kernel_identity = _file_identity(self._assembly)
        self._input_assembly = _planning_input_assembly(service, self._assembly)
        self._input_identity = _file_identity(self._input_assembly)
        inputs = read_planning_inputs(self._input_assembly,include_routing_service=True)
        inputs['assembly_path'] = str(self._input_assembly)
        bundled = service.runtime_data / 'Assembly-CSharp.modifier-routing.dll'
        routing_source = ('explicit' if self._configured_assembly else
                          'bundled_fallback' if self._assembly == bundled else 'installed')
        # Use the existing local map cache root. Some Windows hosts give TEMP
        # a path containing URI delimiters which .NET cannot load from.
        service.cache_dir.mkdir(parents=True, exist_ok=True)
        self._temporary = tempfile.TemporaryDirectory(prefix='planning-', dir=service.cache_dir)
        job = Path(self._temporary.name)
        config = job / 'config.json'
        _write_wire(config, dict(save=str(self.save_path), job=str(job), managed=str(service.managed),
                                 runtime_data=str(service.runtime_data),
                                 assembly=str(self._assembly) if self._assembly.is_file() else None,
                                 bundles=str(service.bundles) if service.bundles else None,
                                 asset_catalog=str(service.asset_catalog) if service.asset_catalog.is_file() else None,
                                 planning_inputs=inputs,routing_source=routing_source,
                                 source_hash=getattr(self._geometry, 'source_hash', '')))
        tail = (['--map-planning-native-worker', str(config)] if getattr(sys, 'frozen', False) else
                ['-B', str(Path(__file__).with_name('map_planning_native.py')), str(config)])
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        try:
            self._process = subprocess.Popen([sys.executable, *tail], stdin=subprocess.PIPE,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                             creationflags=flags)
            ready = self._result(job / 'ready.json', cancelled)
            self._source_hash = ready['source_hash']
            self._routing_hash = ready['routing_hash']
            self.save_clock_ticks = ready['save_clock_ticks']
            self.planning_inputs = ready['planning_inputs']
            self.routing_status = ready['routing_status']
        except BaseException:
            self._stop()
            raise

    def _stop(self):
        from map_geometry import _stop_worker
        process, self._process = self._process, None
        self.routing_status = None
        if process is not None:
            process.stdin.close()
            if process.poll() is None:
                _stop_worker(process)
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None

    def warmup(self, cancelled=None):
        with self._lock:
            self._start(cancelled)
            return self.save_clock_ticks

    def set_geometry(self, geometry):
        if self._geometry is geometry:
            return
        if (self._source_hash and geometry is not None and geometry.source_hash
                and geometry.source_hash != self._source_hash):
            raise ValueError('Map geometry and native planning save have different identities')
        self._geometry = geometry
        self._geometry_index = None
        self._plans.clear()

    def _request(self, operation, cancelled, **data):
        with self._lock:
            self._start(cancelled)
            self._number += 1
            name = f'{self._number}.json'
            wire = json.dumps(dict(data, operation=operation, number=self._number)).encode('ascii')
            try:
                self._process.stdin.write(wire + b'\n')
                self._process.stdin.flush()
                return self._result(Path(self._temporary.name) / name, cancelled)
            except BaseException:
                self._stop()
                raise

    def _route(self, row, cancelled):
        if row.get('roads') or row.get('steps'):
            from map_planning_geometry import PlanningGeometry
            if self._geometry_index is None:
                if self._geometry is None:
                    self._geometry = self._geometry_service.load(self.save_path, cancelled)
                self._geometry_index = PlanningGeometry(self._geometry)
            self._geometry_index.apply(row)
        route = route_from_native(row)
        if row.get('walking_model') is not None and route.distance_km is not None:
            from map_planning_timing import walk_ticks
            model = row['walking_model']
            base = walk_ticks(route.distance_km, model)
            if base is not None:
                signal_units = sum(weight for road in row['roads'] for weight in road.get('signal_weights', ()))
                duration = walk_ticks(route.distance_km, model, signal_units=signal_units)
                route = replace(route, travel_time_ticks=duration,
                                arrival_ticks=route.departure_ticks+duration if route.departure_ticks is not None else None,
                                signal_delay_ticks=duration-base)
        return route

    def plan(self, origin_id, destination_id, *, group=0, modes=MODES, departure_ticks=None, cancelled=None):
        modes = tuple(modes)
        if not 0 <= group <= 5 or any(mode not in MODES for mode in modes):
            raise ValueError('Unknown planning group or travel mode')
        if departure_ticks is not None and (type(departure_ticks) is not int
                                            or not 0 < departure_ticks <= 3155378975999999999):
            raise ValueError('Invalid planning departure time')
        self.warmup(cancelled)
        departure = self.save_clock_ticks if departure_ticks is None else departure_ticks
        key = (self._source_hash, self._routing_hash, int(origin_id), int(destination_id), int(group), modes, departure,
               self.planning_inputs['source_sha256'])
        if key in self._plans:
            self._plans.move_to_end(key)
            return self._plans[key]
        rows = self._request('plan', cancelled, origin_id=key[2], destination_id=key[3], group=key[4],
                             modes=modes, departure_ticks=departure)
        result = tuple(self._route(row, cancelled) for row in rows)
        if all(route.status != 'unavailable' for route in result):
            self._plans[key] = result
            if len(self._plans) > 16:
                self._plans.popitem(last=False)
        return result

    def building_od(self, building_id, *, cancelled=None):
        return tuple(PlanningOD(**row) for row in
                     self._request('od', cancelled, building_id=int(building_id)))

    def resident_route(self, entry: PlanningOD, *, cancelled=None):
        if entry.mode is None:
            return None
        row = self._request('resident', cancelled, **asdict(entry))
        return self._route(row, cancelled)

    def close(self):
        self._closed.set()
        with self._lock:
            self._stop()
