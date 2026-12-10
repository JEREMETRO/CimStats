"""Resolve game-selected road and transit references against the map snapshot."""
from __future__ import annotations

from collections import defaultdict
from math import ceil, dist, fsum, hypot


def _km(paths):
    return fsum(dist(a, b) for path in paths for a, b in zip(path, path[1:])) / 1000


def _at(path, index):
    first = min(int(index), len(path) - 2)
    fraction = index - first
    return tuple(a + (b - a) * fraction for a, b in zip(path[first], path[first + 1]))


def _slice(path, start, end):
    """Clip by the native sampled cubic parameter in either direction."""
    if len(path) < 2 or start == end:
        return ()
    if start > end:
        return _slice(path, end, start)[::-1]
    size = len(path) - 1
    lo, hi = max(0., start) * size, min(1., end) * size
    return (_at(path, lo), *path[int(lo) + 1:ceil(hi)], _at(path, hi))


def _shift_lane(path, offset):
    if not offset or len(path) < 4:
        return path
    result = []
    for index, (x, y, z) in enumerate(path):
        # Geometry samples are uniform in cubic t. Four samples recover the
        # exact derivative, including the first and last sample of the curve.
        first = min(max(index - 1, 0), len(path) - 4)
        t = index - first
        weights = (-(3*t*t - 12*t + 11) / 6, (3*t*t - 10*t + 6) / 2,
                   -(3*t*t - 8*t + 3) / 2, (3*t*t - 6*t + 2) / 6)
        samples = path[first:first + 4]
        dx = sum(weight * point[0] for weight, point in zip(weights, samples))
        dz = sum(weight * point[2] for weight, point in zip(weights, samples))
        tangent = hypot(dx, dz)
        result.append((x + offset * dz / tangent, y, z - offset * dx / tangent) if tangent else (x, y, z))
    return tuple(result)


class PlanningGeometry:
    def __init__(self, snapshot):
        self.roads = {road.id: road for road in snapshot.roads}
        self.connections = defaultdict(list)
        for junction in snapshot.junctions:
            for connection in junction.connections:
                self.connections[connection.source_road_id, connection.target_road_id].append(connection)
        self.routes = {route.id: route for route in snapshot.routes}
        self.passenger_stops = {stop.id for stop in snapshot.stops if stop.can_stop is True}
        self.passenger_stop_names = {stop.id: stop.name for stop in snapshot.stops if stop.can_stop is True and stop.name}
        self.legs = {(route.id, slot, start, end): path for route in snapshot.routes
                     for slot, (start, end, path) in enumerate(zip(route.stop_ids, route.stop_ids[1:], route.leg_paths),
                                                               start=int(route.depot_id is not None))}

    @staticmethod
    def _lanes(road, ref, mode):
        # Pedestrian lanes carry the forward lane flag in both directions.
        direction = 0x300 if mode == 0x10000 else 0x200 if ref['reverse'] else 0x100
        return tuple(lane for lane in road.lanes
                     if lane.type_mask & mode and lane.type_mask & direction
                     and ref['min_lane'] <= lane.index <= ref['max_lane'])

    def _lane_chain(self, edges, mode):
        """Select render lanes inside the game's road results, preserving turns."""
        options = [self._lanes(road, ref, mode) or (None,) for road, ref in edges]
        states = {lane: (0, abs(lane.offset) if lane else 0., (lane,), ()) for lane in options[0]}
        for index, (a, b) in enumerate(zip(edges, edges[1:]), 1):
            before, first = a
            after, second = b
            continuous = before.id == after.id and first['reverse'] == second['reverse']
            turns = {(c.source_lane, c.target_lane): c for c in self.connections[before.id, after.id]
                     if c.type_mask & mode and c.paths}
            next_states = {}
            for lane in options[index]:
                choices = []
                for previous, (breaks, offsets, line, joins) in states.items():
                    indices = (previous.index, lane.index) if previous is not None and lane is not None else None
                    joined = continuous and previous == lane
                    turn = turns.get(indices) if not joined else None
                    choices.append((breaks + int(not joined and turn is None), offsets + (abs(lane.offset) if lane else 0.),
                                    (*line, lane), (*joins, turn)))
                next_states[lane] = min(choices, key=lambda state: state[:2])
            states = next_states
        _, _, lanes, turns = min(states.values(), key=lambda state: state[:2])
        return lanes, turns

    def _road_paths(self, data):
        refs = data['references']
        if not refs or any(ref['id'] not in self.roads or not self.roads[ref['id']].paths for ref in refs):
            return (), False
        edges = [(self.roads[ref['id']], ref) for ref in refs]
        junction_paths = data.get('junction_paths')
        if junction_paths is None:
            lanes, turns = self._lane_chain(edges, 0x10000 if data['walk'] else 0x1000000)
            known = True
        else:
            lanes = tuple(next((lane for lane in road.lanes if lane.index == ref['min_lane']), None)
                          for road, ref in edges)
            known = (all(lanes) and all(junction_paths)
                     and (len(edges) > 1 or data['first'][0] == data['last'][0]))
        paths = []
        previous = ()
        for index, ((road, ref), lane) in enumerate(zip(edges, lanes)):
            reverse = ref['reverse']
            count = len(road.paths)
            start, end = (count, 0) if reverse else (0, count)
            if index == 0:
                start = data['first'][1] / 32768
            if index == len(edges) - 1:
                end = data['last'][1] / 32768
            low, high = sorted((start, end))
            order = range(int(low), min(count, ceil(high)))
            current = []
            for curve in reversed(order) if reverse else order:
                begin, finish = max(low - curve, 0.), min(high - curve, 1.)
                if reverse:
                    begin, finish = finish, begin
                center = road.paths[curve]
                path = _slice(_shift_lane(center, lane.offset) if lane else center, begin, finish)
                if path:
                    current.append(path)
            if junction_paths is not None and index and previous and current:
                crossing = junction_paths[index - 1]
                if crossing:
                    # Road sampling and the native crossing use the same
                    # lane; include its boundary waypoints in the curve.
                    points = (previous[-1][-1], *(tuple(point) for point in crossing), current[0][0])
                    paths.append((points[0], *(b for a, b in zip(points, points[1:]) if a != b)))
            paths.extend(current)
            previous = current
            if junction_paths is None and index < len(turns) and turns[index] is not None:
                paths.extend(turns[index].paths)
        return tuple(paths), known

    def _direction_stop(self, step):
        route = self.routes.get(step.get('line_id'))
        if route is None or step.get('board_stop_id') is None or step.get('alight_stop_id') is None:
            return None
        offset = int(route.depot_id is not None)
        first, last = step['first_stop_index'] - offset, step['last_stop_index'] - offset
        if not 0 <= first < last < len(route.stop_ids):
            return None
        if (route.stop_ids[first], route.stop_ids[last]) != (step['board_stop_id'], step['alight_stop_id']):
            return None
        if route.direction.kind == 'one_way':
            boundary = len(route.stop_ids) - 1
        elif route.direction.kind == 'roundtrip' and route.direction.terminal_index is not None:
            split = route.direction.terminal_index
            if first < split < last:
                return None
            boundary = split if last <= split else len(route.stop_ids) - 1
        else:
            return None
        terminal = route.stop_ids[boundary]
        return terminal if terminal in self.passenger_stops else None

    def _ride(self, references):
        paths, positions = [], {}
        current = None
        complete = bool(references)
        for reference in references:
            _, slot, start, end = reference
            leg = self.legs.get(tuple(reference))
            if not leg:
                current = None
                complete = False
                continue
            if start in self.passenger_stops:
                positions[slot, start] = leg[0][0]
            if end in self.passenger_stops:
                positions[slot + 1, end] = leg[-1][-1]
            for path in leg:
                if current is not None and current[-1] == path[0]:
                    current.extend(path[1:])
                else:
                    current = list(path)
                    paths.append(current)
        return (tuple(tuple(path) for path in paths),
                tuple((slot, identity, point) for (slot, identity), point in positions.items()),
                complete)

    def _transit(self, row):
        paths = {'ride': [], 'walk': []}
        distances = {'ride': [], 'walk': []}
        ordered = []
        native_stop_names = dict(row.get('transit_stop_names', ()))
        for step in row['steps']:
            kind = step['kind']
            if kind == 'terminal_completion':
                step.update(paths=(),distance_km=None)
                if row.get('distance_scope','trip')=='trip':
                    row['distance_scope']='measured_segments'
                continue
            if kind == 'ride':
                pieces, step['stop_positions'], known = self._ride(step['transit'])
                distance = _km(pieces) if known else None
                terminal = self._direction_stop(step)
                step['direction_stop_id'] = terminal
                step['direction_stop_name'] = native_stop_names.get(terminal) or self.passenger_stop_names.get(terminal)
            elif 'native_walk_trace_fixed' in step:
                trace = tuple(tuple(value/1024 for value in point) for point in step['native_walk_trace_fixed'])
                pieces = (trace,) if trace else ()
                distance = step['distance_km']
            elif step.get('road') is not None:
                pieces, known = self._road_paths(step['road'])
                distance = (step['distance_km'] if step.get('distance_authoritative')
                            else _km(pieces) if known else None)
            else:
                pieces, distance = (), step.get('distance_km')
            step.update(paths=pieces, distance_km=distance)
            distances[kind].append(distance)
            paths[kind].extend(pieces)
            ordered.extend(pieces)
        for kind in paths:
            row[kind + '_paths'] = paths[kind]
            values = distances[kind]
            if values and all(value is not None for value in values):
                row[kind + '_distance_km'] = fsum(values)
        complete = ('ride_distance_km' in row and
                    (row.get('distance_scope') == 'ride' or 'walk_distance_km' in row))
        return ordered, complete

    def apply(self, row):
        if row.get('steps'):
            paths, complete = self._transit(row)
        else:
            roads = [self._road_paths(road) for road in row.get('roads', ())]
            paths = [path for pieces, _ in roads for path in pieces]
            complete = bool(roads) and all(known for _, known in roads)
        row['paths'] = paths
        row['geometry_complete'] = complete
        if not complete and row.get('reason') is None:
            row['reason'] = 'incomplete_geometry'
