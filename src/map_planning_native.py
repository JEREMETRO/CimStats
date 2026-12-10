"""Run original CIM2 search and inspect saved resident plans in the worker."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
from typing import NamedTuple

from map_native_coverage import NativeCoverageQuery
from map_planning import _write_wire
from map_planning_modifier import create_modifier_transit
from map_planning_names import planning_stop_name
from map_planning_runtime import NativeGraph, load_runtime
from map_planning_timing import PlanningTiming, walk_signal_units


_STATUS_MODES = {
    'InitWalking': 'walk', 'Walking': 'walk',
    'InitDriving': 'car', 'WalkDriving': 'car', 'Driving': 'car',
    'InitTransport': 'public', 'WalkTransport': 'public', 'Transport': 'public',
}
_PATH_FIELDS = {'walk': 'm_walkPath', 'car': 'm_carPath', 'public': 'm_transportPath'}


class _TransitLeg(NamedTuple):
    line_id: int
    board_index: int
    alight_index: int
    board_id: int
    alight_id: int
    board: object
    alight: object
    line: object = None

    @property
    def reference(self):
        return self.line_id, self.board_index, self.board_id, self.alight_id


def _ride_runs(legs):
    run = [legs[0]]
    for next_leg in legs[1:]:
        previous = run[-1]
        # Modifier's timetable scorer treats only adjacent native slots on
        # the same line as one occupied vehicle run.
        if (previous.line_id != next_leg.line_id or previous.board_index + 1 != next_leg.board_index
                or previous.alight_id != next_leg.board_id):
            yield run
            run = []
        run.append(next_leg)
    yield run


def _seed(source_hash, routing_hash, origin, destination, group, citizen, departure):
    identity = f'planning-v2:{source_hash}:{routing_hash}:{origin}:{destination}:{group}:{citizen}:{departure}'
    return int.from_bytes(hashlib.sha256(identity.encode('ascii')).digest()[:8], 'little')


class PlanningGraph(NativeGraph):
    def __init__(self, runtime, root, catalog, source_hash, routing_hash, routing_inputs=None, *, routing_source=None):
        super().__init__(runtime, root)
        self.root, self.catalog = root, catalog
        self.source_hash = source_hash
        self.routing_hash = routing_hash
        clock = self.field(root, 'm_simulationTime')
        self.save_clock_ticks = int(clock.Ticks) if clock is not None else None
        self.coverage = None
        self.modifier = None
        self._line_stop_names = {}
        self.citizen_type = runtime.ASM.GetType('CitizenData')
        self.stop_type = runtime.ASM.GetType('StopData')
        self.walker_type = runtime.ASM.GetType('CharacterData')
        self.walker_step = next(m for m in self.walker_type.GetMethods(self.flags)
                                if m.Name == 'UpdateTargetPosition' and len(m.GetParameters()) == 1)
        self.item_type = runtime.ASM.GetType('PathManager+PathFindAction+SegmentItem')
        self.transit_type = runtime.ASM.GetType('TransportPathSegment')
        self.public_ctor = next(c for c in self.action_type.GetConstructors(self.flags)
                                if len(c.GetParameters()) == 7)
        if routing_inputs is None:
            from map_planning_inputs import read_planning_inputs
            routing_inputs = read_planning_inputs(runtime.ASM.Location,include_routing_service=True)
        self.planning_inputs = routing_inputs
        self.weights = routing_inputs['quality'], routing_inputs['money']
        self.group_penalty = routing_inputs['group_penalty']
        self.subtract = runtime.ASM.GetType('FixedVector3D').GetMethod('op_Subtraction', self.flags)
        self.vector_length = runtime.ASM.GetType('FixedMath').GetMethod('VectorLength3D', self.flags)
        helper = runtime.ASM.GetType('CIM2ArrivalMargin')
        stage = runtime.ASM.GetType('CIM2StageTransit')
        public_choice = helper.GetMethod('InspectTimedChoices', self.flags) if helper is not None else None
        saved_stage = stage is not None and stage.GetMethod('InspectSavedPlan', self.flags) is not None
        self.routing_active = bool(helper is not None and (public_choice is not None or saved_stage)
                                   and helper.GetMethod('TimedPathContains', self.flags) is not None
                                   and helper.GetMethod('RoutingOptimizationEnabled', self.flags).Invoke(None, None))
        from map_planning_inputs import read_routing_service
        configured_service = routing_inputs.get('routing_service')
        self.routing_service = None
        if self.routing_active:
            if configured_service is None:
                self.routing_service = read_routing_service(runtime.ASM.Location)
            else:
                self.routing_service = tuple(configured_service)
        same_input_kernel = routing_hash.lower()==routing_inputs['source_sha256'].lower()
        self.public_core_mismatch = (routing_source=='bundled_fallback' and configured_service is not None
                                     and not same_input_kernel)
        self.directional_timetable = False
        self.directional_timetable_restored = False
        self.directional_timetable_error = None
        choice_method = helper.GetMethod('RoutingChoiceVersion', self.flags) if helper is not None else None
        percent_method = helper.GetMethod('RoutingCandidatePercent', self.flags) if helper is not None else None
        if (public_choice is None or choice_method is None or percent_method is None
                or int(choice_method.Invoke(None, None)) != 1):
            raise ValueError('Modifier choice interface v1 is required')
        percent = int(percent_method.Invoke(None, None))
        if not 0 <= percent <= 100:
            raise ValueError('Modifier returned an invalid candidate range')
        from app_metadata import MODIFIER_ROUTING_VERSION,MODIFIER_ROUTING_SHA256
        self.routing_status = dict(modifier_version=(MODIFIER_ROUTING_VERSION
                                   if routing_hash.lower()==MODIFIER_ROUTING_SHA256 else None),choice_interface=1,
                                   candidate_percent=percent, dll_sha256=routing_hash,
                                   input_sha256=routing_inputs['source_sha256'],
                                   routing_service=self.routing_service,
                                   routing_service_source='input_assembly' if configured_service is not None else 'routing_kernel',
                                   routing_source=routing_source,same_input_kernel=same_input_kernel,
                                   public_core_mismatch=self.public_core_mismatch,
                                   directional_timetable=False)
        walk_version = helper.GetMethod('RoutingWalkTimingVersion',self.flags)
        self.routing_status['walk_timing_interface'] = int(walk_version.Invoke(None,None)) if walk_version else 1
        access_version = helper.GetMethod('RoutingAccessTimingVersion',self.flags)
        self.routing_status['access_timing_interface'] = int(access_version.Invoke(None,None)) if access_version else None
        self.routing_status['building_entrances_sha256'] = getattr(runtime,'planning_building_doors_sha256',None)
        self.timing = PlanningTiming(self)

    def restore_timetable(self, save):
        from cimod_timetable import has_timetable_extension, read_directional_timetables
        if not has_timetable_extension(save):
            return
        helper = self.e.ASM.GetType('CIM2ArrivalMargin')
        adapter = self.e.ASM.GetType('CIM2.Bus.BusGameAdapter')
        version = helper.GetMethod('RoutingDirectionalTimetableVersion', self.flags)
        restore = adapter.GetMethod('RestoreOfflineTimetables', self.flags) if adapter is not None else None
        if (version is None or restore is None or not self.routing_active
                or self.routing_status['access_timing_interface'] != 4 or int(version.Invoke(None, None)) != 1):
            try:
                self.directional_timetable = bool(read_directional_timetables(save))
            except ValueError:
                self.directional_timetable = True
            self.routing_status['directional_timetable'] = self.directional_timetable
            return

        from map_name_source import read_save_map_name
        self.directional_timetable = True
        self.routing_status['directional_timetable'] = True
        modifier = None
        try:
            map_name = read_save_map_name(save).raw_reference
            if not map_name or self.save_clock_ticks is None:
                raise ValueError('Original map identity or save clock is unavailable')
            self.coverage = NativeCoverageQuery(self.e, self.root, self.catalog, field=self.field)
            if self.coverage.manager is None or self.coverage._guarded_cells:
                raise ValueError(self.coverage.diagnostic or 'Native stop grid is incomplete')
            modifier = create_modifier_transit(self, self.coverage.manager)
            modifier.set_departure(self.save_clock_ticks)
            stream = self.S.IO.File.OpenRead(str(save))
            try:
                args = self._args(self.game, stream, self.S.String(map_name),
                                  self.S.Int64(self.save_clock_ticks), None, None)
                status = int(restore.Invoke(None, args))
            finally:
                stream.Dispose()
            if status != 1:
                raise ValueError(str(args[5] or f'Cimod timetable restore status {status}'))
            self.routing_status['directional_timetable_interface'] = 1
            self.routing_status['registered_timetable_line_ids'] = [int(identity) for identity in args[4]]
            self.modifier = modifier
            self.directional_timetable_restored = True
        except (ValueError, self.S.Exception) as error:
            if modifier is not None:
                modifier.close()
            inner = getattr(error, 'InnerException', None)
            self.directional_timetable_error = str(inner if inner is not None else error)
            self.routing_status['directional_timetable_error'] = self.directional_timetable_error

    def _identity(self, obj):
        return int(self.field(obj, 'm_objectID') or 0)

    def _args(self, *args):
        return self.S.Array[self.S.Object](args)

    def _execute(self, action, segments):
        S = self.S
        offsets = [(segment, self.field(segment, 'm_startOffset'), self.field(segment, 'm_endOffset'))
                   for segment in segments if segment is not None]
        try:
            self.execute.Invoke(action, self._args(self.layer))
        except Exception:
            self.poisoned = True
            raise
        finally:
            for segment, start, end in offsets:
                self.put(segment, 'm_startOffset', S.Int32(start))
                self.put(segment, 'm_endOffset', S.Int32(end))
        path = self.field(action, 'm_result')
        # Execute keeps the chosen start segment's search score after removing
        # its queue/parent pointers. This is the native randomized impedance.
        return (path, int(self.field(path[0], 'm_tempRefValue'))) if path is not None and path.Length else (None, None)

    def _road_path(self, origin, destination, *, citizen, seed, walk, group=0):
        S = self.S
        ok, start = self.access(origin, citizen, seed, walk=walk)
        if not ok:
            return None, None, 'origin_not_accessible'
        ok, end = self.access(destination, citizen, int(start[2]), walk=walk)
        if not ok:
            return None, None, 'destination_not_accessible'
        action = self.ctor.Invoke(self._args(S.UInt32(0 if walk else 32), S.UInt32(102400),
                                             S.UInt32(10), S.UInt32(10),
                                             start[4], S.Int32(start[6]), end[4], S.Int32(end[6]),
                                             start[5], S.Int32(start[7]), end[5], S.Int32(end[7]), S.UInt64(end[2])))
        path, cost = self._execute(action, (start[4], start[5], end[4], end[5]))
        if path is None:
            return None, None, 'no_native_path'
        first = self._access_endpoint(path[0], start, walk=walk)
        last = self._access_endpoint(path[path.Length - 1], end, walk=walk)
        if walk:
            return self._walking_road_refs(path, first, last, start, end, seed), cost, None
        data = self._road_refs(path, first, last, walk)
        data['travel_time_ticks'] = self.timing.car_ticks(path,
            self._raw_access_endpoint(path[0], start), self._raw_access_endpoint(path[path.Length-1], end),
            group, seed)
        return data, cost, None

    def _raw_access_endpoint(self, chosen, args):
        for segment, offset, lane in zip((args[4], args[5]), (args[6], args[7]), (args[8], args[9])):
            if self.S.Object.ReferenceEquals(segment, chosen):
                return int(lane), int(offset)
        raise ValueError('Native road path endpoint is unavailable')

    def _access_endpoint(self, chosen, args, *, walk):
        return self._road_endpoint(chosen, (args[4], args[5]), (args[6], args[7]), (args[8], args[9]), walk=walk)

    def _road_endpoint(self, chosen, segments, offsets, lanes, *, walk):
        for segment, offset, lane in zip(segments, offsets, lanes):
            if self.S.Object.ReferenceEquals(segment, chosen):
                road = self.field(segment, 'm_road')
                selected = self.field(road, 'm_lanes')[int(lane)]
                offset = int(offset)
                if walk:
                    # FindRoadPosition gives the reverse pedestrian search
                    # remaining distance, while the curve table is forward.
                    offset = self._walking_offset(segment, selected, offset)
                return int(lane), self._curve_position(selected, offset, road)
        raise ValueError('Native result did not retain a selected road endpoint')

    def _walking_offset(self, segment, lane, offset):
        return int(self.field(lane, 'm_length')) - offset if int(self.field(segment, 'm_typeMask')) & 2 else offset

    def _road_refs(self, path, first, last, walk):
        refs = []
        for segment in path:
            if not self.road_segment_type.IsInstanceOfType(segment):
                raise ValueError('Native road calculation returned an unsupported segment')
            road = self.field(segment, 'm_road')
            mask = int(self.field(segment, 'm_typeMask'))
            refs.append(dict(id=self._identity(road), reverse=bool(mask & 2),
                             min_lane=int(self.field(segment, 'm_minLane')),
                             max_lane=int(self.field(segment, 'm_maxLane'))))
        return dict(references=refs, first=first, last=last, walk=walk)

    def _walking_road_refs(self, path, first, last, start, end, seed):
        S, field, put = self.S, self.field, self.put
        segments = list(path)
        if len(segments) == 1 and first[0] != last[0]:
            # CharacterData.AddPath uses a two-segment crossing when the
            # native search finds one road with opposite endpoint sidewalks.
            segment = segments[0]
            road = field(segment, 'm_road')
            lanes = field(road, 'm_lanes')
            a, b = lanes[first[0]], lanes[last[0]]
            start_offset = self._walking_offset(segment, a, self._raw_access_endpoint(segment, start)[1])
            end_offset = self._walking_offset(segment, b, self._raw_access_endpoint(segment, end)[1])
            forward = field(road, 'm_walkSegmentA')
            backward = field(road, 'm_walkSegmentB')
            if forward is not None and backward is not None:
                forward_distance = int(field(a, 'm_length')) + int(field(b, 'm_length')) - start_offset - end_offset
                segments = [forward, backward] if forward_distance < start_offset + end_offset else [backward, forward]
        result = self._road_refs(segments, first, last, True)
        refs = result['references']
        result['junction_paths'] = joints = []
        result['signal_weights'] = weights = []
        path = S.Array.CreateInstance(self.road_segment_type, len(segments))
        for index, segment in enumerate(segments):
            path.SetValue(segment, index)
        walker = S.Runtime.Serialization.FormatterServices.GetUninitializedObject(self.walker_type)
        put(walker, 'm_path', path)
        put(walker, 'm_endLane', S.Int32(last[0]))
        lane = first[0]
        args = self._args(S.UInt64(seed))
        for index, (segment, ref) in enumerate(zip(segments, refs)):
            ref.update(min_lane=lane, max_lane=lane)
            if index + 1 < len(segments):
                points, lane, weight = self._walking_junction(walker, args, index, segment, lane)
                joints.append(points)
                weights.append(weight)
        return result

    def _walking_junction(self, walker, args, index, segment, lane):
        S, field, put = self.S, self.field, self.put
        road = field(segment, 'm_road')
        reverse = bool(int(field(segment, 'm_typeMask')) & 2)
        endpoint = 0 if reverse else int(field(field(road, 'm_lanes')[lane], 'm_length'))
        junction = field(road, 'm_startJunction' if reverse else 'm_endJunction')
        path = field(walker, 'm_path')
        following = field(path[index + 1], 'm_road')
        next_lane = (int(field(walker, 'm_endLane')) if index + 2 == path.Length else
                     len(field(following, 'm_lanes')) - (2 if lane == len(field(road, 'm_lanes')) - 2 else 1))
        junction_roads = field(junction, 'm_roads')
        if junction_roads is None or not len(junction_roads):
            return (), next_lane, 0
        # Run only the native crossing. Its waypoint builder also marks the
        # crossing in the scratch graph; restore every road it can touch.
        saved = []
        for entry in junction_roads:
            linked = field(entry, 'm_road')
            if linked is not None:
                saved.append((linked, field(linked, 'm_crossWalkState1'), field(linked, 'm_crossWalkState2')))
        for name, value in (('m_segmentIndex', index), ('m_laneIndex', lane),
                            ('m_segmentPos', endpoint), ('m_laneOffset', 0),
                            ('m_targetJunctionState', -1), ('m_junctionState', 0), ('m_junctionPos', 0)):
            put(walker, name, S.Int32(value))
        points = []
        try:
            for _ in range(512):
                self.walker_step.Invoke(walker, args)
                v = field(walker, 'm_target')
                points.append((int(v.x) / 1024, int(v.y) / 1024, int(v.z) / 1024))
                if int(field(walker, 'm_targetJunctionState')) < 0:
                    if int(field(walker, 'm_segmentIndex')) == index + 1:
                        weight = walk_signal_units(len(junction_roads), bool(field(junction, 'm_trafficLights')))
                        return tuple(points), int(field(walker, 'm_laneIndex')), weight
                    break
        except S.Exception:
            return (), next_lane, 0
        finally:
            for linked, first, second in saved:
                put(linked, 'm_crossWalkState1', S.Int32(first))
                put(linked, 'm_crossWalkState2', S.Int32(second))
            put(walker, 'm_currentRoad', None)
            put(walker, 'm_roadState', S.Int32(0))
        return (), next_lane, 0

    def _get_stops(self, obj, *, arrival):
        if self.coverage is None:
            self.coverage = NativeCoverageQuery(self.e, self.root, self.catalog, field=self.field)
        manager = self.coverage.manager
        if manager is None:
            raise ValueError(self.coverage.diagnostic)
        if self.coverage._guarded_cells:
            raise ValueError('Native transit stop grid has an unterminated cell chain')
        pos = self.field(obj, 'm_position')
        args = self._args(pos, self.S.Int32(0), self.S.Int32(0))
        current = manager.GetType().GetMethod('GetStops', self.flags).Invoke(manager, args)
        items = self.S.Array.CreateInstance(self.item_type, int(args[2]))
        for i in range(items.Length):
            if current is None:
                raise ValueError('Native stop grid query returned an incomplete chain')
            node = current
            current = self.field(node, 'm_tempNext')
            self.put(node, 'm_tempNext', None)
            stop_pos = self.field(self.field(node, 'm_stop'), 'm_position')
            delta = self.subtract.Invoke(None, self._args(pos, stop_pos))
            distance = 2 * int(self.vector_length.Invoke(None, self._args(delta)))
            if arrival:
                stops = self.field(self.field(node, 'm_line'), 'm_stops')
                index = next((i for i, other in enumerate(self.e.array_values(stops))
                              if self.S.Object.ReferenceEquals(other, node)), None)
                if index is None:
                    continue
                node = stops[(index - 1) % stops.Length]
            segment = self.field(node, 'm_segment')
            item = self.S.Activator.CreateInstance(self.item_type)
            self.put(item, 'm_segment', segment)
            self.put(item, 'm_offset', self.S.Int32(distance if arrival else -1 - distance))
            items.SetValue(item, i)
        return items

    def _transit_leg(self, segment):
        if not self.transit_type.IsInstanceOfType(segment):
            raise ValueError('Native transit path contains an unsupported segment')
        line = self.field(segment, 'm_line')
        stops = self.field(line, 'm_stops')
        index = int(self.field(segment, 'm_stopIndex'))
        next_index = (index + 1) % stops.Length
        departure = self.field(stops[index], 'm_stop')
        arrival = self.field(stops[next_index], 'm_stop')
        return _TransitLeg(self._identity(line), index, next_index, self._identity(departure),
                           self._identity(arrival), departure, arrival, line)

    def _passenger_stop(self, stop):
        if not self.stop_type.IsInstanceOfType(stop):
            return None, None
        prefab = self.field(stop, 'm_prefabObject')
        if prefab is None or self.field(prefab, 'm_waypoint') is not False:
            return None, None
        metadata = self.catalog.get(str(self.field(prefab, 'm_id') or ''), {})
        number = self.field(stop, 'm_number')
        return self._identity(stop), planning_stop_name(self.field(stop, 'm_name'), number,
                                                        metadata.get('type_ids') or ())

    def _line_names(self, line_id, line):
        if line_id not in self._line_stop_names:
            names = {}
            for entry in self.e.array_values(self.field(line, 'm_stops')):
                identity, name = self._passenger_stop(self.field(entry, 'm_stop'))
                if identity is not None and name:
                    names[identity] = name
            self._line_stop_names[line_id] = names
        return self._line_stop_names[line_id]

    def _step_endpoints(self, start, end, start_kind, end_kind):
        return dict(from_id=self._identity(start), to_id=self._identity(end),
                    from_kind=start_kind, to_kind=end_kind,
                    from_stop_name=self._passenger_stop(start)[1] if start_kind == 'stop' else None,
                    to_stop_name=self._passenger_stop(end)[1] if end_kind == 'stop' else None)

    def _walk_step(self, start, end, start_kind, end_kind, citizen, seed):
        step = self._step_endpoints(start, end, start_kind, end_kind)
        step['kind'] = 'walk'
        if (start_kind == end_kind == 'stop' and step['from_id'] > 0 and step['from_id'] == step['to_id']
                and self._passenger_stop(start)[0] is not None):
            step['distance_km'] = 0.
        elif seed is not None:
            refs, _, failure = self._road_path(start, end, citizen=citizen, seed=seed, walk=True)
            if not failure:
                step['road'] = refs
        return step

    def _transit_refs(self, path, origin, destination, *, citizen=0, seed=None, step_times=()):
        legs = [self._transit_leg(segment) for segment in path]
        runs = tuple(_ride_runs(legs))
        steps = []
        stop_names = {}
        def append_walk(start,end,start_kind,end_kind):
            timing = step_times[len(steps)] if step_times else {}
            if timing.get('native_terminal_completion'):
                steps.append(dict(kind='terminal_completion',**self._step_endpoints(start,end,start_kind,end_kind)))
            elif 'native_walk_trace_fixed' in timing:
                # Use the trajectory that supplied the native clock.
                steps.append(dict(kind='walk',**self._step_endpoints(start,end,start_kind,end_kind)))
            else:
                steps.append(self._walk_step(start,end,start_kind,end_kind,citizen,seed))
        start, start_kind = origin, 'building'
        for run in runs:
            first, last = run[0], run[-1]
            line_names=self._line_names(first.line_id, first.line)
            stop_names.update(line_names)
            append_walk(start,first.board,start_kind,'stop')
            endpoints = self._step_endpoints(first.board, last.alight, 'stop', 'stop')
            board_stop_id=self._passenger_stop(first.board)[0]
            arrivals=[self._passenger_stop(leg.alight) for leg in run]
            alight_stop_id=arrivals[-1][0]
            passed=[(identity,name) for identity,name in arrivals[:-1] if identity is not None]
            station_count=len(passed)+1 if board_stop_id is not None and alight_stop_id is not None else None
            steps.append(dict(kind='ride', line_id=first.line_id,
                              board_stop_id=board_stop_id, alight_stop_id=alight_stop_id,
                              first_stop_index=first.board_index, last_stop_index=last.alight_index,
                              passed_stop_names=passed, station_count=station_count,
                              transit=[leg.reference for leg in run], **endpoints))
            start, start_kind = last.alight, 'stop'
        append_walk(start,destination,start_kind,'building')
        if step_times:
            if len(step_times) != len(steps):
                raise ValueError('Native transit timing and itinerary steps differ')
            for step, timing in zip(steps, step_times):
                # Saved transit contains the vehicle chain. The scorer's
                # access estimates do not describe saved pedestrian trips.
                if seed is not None or step['kind'] in ('ride','terminal_completion'):
                    step.update(timing)
        return dict(steps=steps, transfers=len(runs) - 1, transit_stop_names=list(stop_names.items()))

    def _public_action(self, origin, destination, group, seed):
        origins = self._get_stops(origin, arrival=False)
        if not origins.Length:
            return None, 'origin_not_accessible'
        destinations = self._get_stops(destination, arrival=True)
        if not destinations.Length:
            return None, 'destination_not_accessible'
        S = self.S
        quality, money = self.weights
        action = self.public_ctor.Invoke(self._args(S.UInt32(0), S.UInt32(self.group_penalty),
                                                    S.UInt32(quality[group]), S.UInt32(money[group]),
                                                    origins, destinations, S.UInt64(seed)))
        return action, None

    def _transit_paths(self, origin, destination, *, group, citizen, seed, walking_seed, departure_ticks):
        action, reason = self._public_action(origin, destination, group, seed)
        if action is None:
            return (), reason
        if self.modifier is None:
            self.modifier = create_modifier_transit(self, self.coverage.manager)
        try:
            self.modifier.set_departure(departure_ticks)
            candidates = self.modifier.search_candidates(action, origin, destination, citizen, group, limit=5)
        except Exception:
            self.poisoned = True
            raise
        if not candidates:
            return (), 'no_native_path'
        rows = []
        for candidate in candidates:
            data = self._transit_refs(candidate.path, origin, destination, citizen=citizen, seed=walking_seed,
                                      step_times=getattr(candidate, 'step_times', ()))
            rows.append(dict(mode='public', status='ok', impedance=candidate.cost,
                             departure_ticks=departure_ticks, arrival_ticks=candidate.arrival_ticks,
                             travel_time_ticks=candidate.arrival_ticks-departure_ticks,
                             choice_weight=candidate.choice_weight, pool_probability=candidate.pool_probability,
                             candidate_count=candidate.candidate_count,
                             choice_version=getattr(candidate, 'choice_version', 1),
                             candidate_percent=getattr(candidate, 'candidate_percent', 10),
                             geometry_adjusted=getattr(candidate, 'geometry_adjusted', False),
                             sampled_metrics=getattr(candidate, 'sampled_metrics', ()),
                             delivered_metrics=getattr(candidate, 'delivered_metrics', None), **data))
        return rows, None

    def _plan_mode(self, mode, origin, destination, *, group, citizen, departure_ticks):
        identity = (self.source_hash, self.routing_hash, self._identity(origin), self._identity(destination), group, citizen)
        road_seed = _seed(*identity, 0)
        if mode == 'public':
            rows, reason = self._transit_paths(origin, destination, group=group, citizen=citizen,
                                              seed=_seed(*identity, departure_ticks), walking_seed=road_seed,
                                              departure_ticks=departure_ticks)
            return rows or [dict(mode=mode, status='unreachable', reason=reason)]
        else:
            data, cost, reason = self._road_path(origin, destination, citizen=citizen, seed=road_seed,
                                                  walk=mode == 'walk', group=group)
            if data is not None:
                duration = data.pop('travel_time_ticks', None)
                data = dict(roads=[data], arrival_ticks=departure_ticks+duration if duration is not None else None)
                if mode == 'walk':data['walking_model'] = self.timing.walking_model
        if data is None:
            return dict(mode=mode, status='unreachable', reason=reason)
        arrival = data.get('arrival_ticks')
        return dict(mode=mode, status='ok', impedance=cost, departure_ticks=departure_ticks,
                    travel_time_ticks=arrival-departure_ticks if arrival is not None else None, **data)

    def plan(self, origin_id, destination_id, group, modes, departure_ticks=None):
        if departure_ticks is None:
            departure_ticks = self.save_clock_ticks
        if type(departure_ticks) is not int or not 0 < departure_ticks <= 3155378975999999999:
            raise ValueError('Invalid or unavailable planning clock')
        origin, destination = self.buildings.get(origin_id), self.buildings.get(destination_id)
        results = []
        for mode in modes:
            if origin is None or destination is None:
                result = dict(mode=mode, status='unavailable', reason='building_missing')
            elif origin_id == destination_id:
                result = dict(mode=mode, status='unavailable', reason='same_building')
            elif mode == 'public' and self.directional_timetable and not self.directional_timetable_restored:
                if self.directional_timetable_error is None:
                    result = dict(mode=mode, status='unavailable', reason='directional_timetable_unsupported')
                else:
                    result = dict(mode=mode, status='unavailable', reason='directional_timetable_restore_failed',
                                  error=self.directional_timetable_error)
            elif mode=='public' and self.public_core_mismatch:
                result = dict(mode=mode, status='unavailable', reason='installed_modifier_incompatible')
            elif not self.routing_active:
                result = dict(mode=mode, status='unavailable', reason='modifier_routing_unavailable')
            elif self.poisoned:
                result = dict(mode=mode, status='unavailable', reason='native_graph_unavailable')
            else:
                try:
                    result = self._plan_mode(mode, origin, destination, group=group, citizen=0,
                                             departure_ticks=departure_ticks)
                except (ValueError, self.S.Exception) as error:
                    result = dict(mode=mode, status='unavailable', reason='native_error', error=str(error))
            if isinstance(result, list):
                results.extend(result)
            else:
                results.append(result)
        return results

    def _resident_path(self, citizen, mode):
        data = self.field(citizen, _PATH_FIELDS[mode]) if mode is not None else None
        path = self.field(data, 'm_path')
        return data, path if path is not None and path.Length else None

    def _residents(self, building):
        rows = self.field(building, 'm_residents')
        seen = set()
        for citizen in self.e.array_values(rows):
            identity = self.field(citizen, 'm_citizenID')
            source = self.field(citizen, 'm_sourceLocation')
            target = self.field(citizen, 'm_targetLocation')
            if identity is None or identity in seen or not self.S.Object.ReferenceEquals(source, building):
                continue
            destination = self._identity(target)
            status = str(self.field(citizen, 'm_status'))
            if destination <= 0 or destination == self._identity(building) or status in ('Init', 'Removed'):
                continue
            seen.add(identity)
            mode = _STATUS_MODES.get(status)
            _, path = self._resident_path(citizen, mode)
            departure = int(self.field(citizen, 'm_departureTime')) if mode is not None else 0
            yield citizen, target, dict(citizen_id=int(identity), origin_id=self._identity(building),
                                        destination_id=destination, group=int(self.field(citizen, 'm_socialGroup')),
                                        mode=mode, departure_ticks=departure or None,
                                        has_saved_path=path is not None)

    def od(self, building_id):
        return [entry for _, _, entry in self._residents(self.buildings.get(building_id))]

    def resident(self, **entry):
        mode = entry['mode']
        origin = self.buildings.get(entry['origin_id'])
        for citizen, destination, other in self._residents(origin):
            if entry != other:
                continue
            data, path = self._resident_path(citizen, mode)
            if path is None:
                return dict(mode=mode, status='unavailable', reason='saved_route_missing')
            departure = entry.get('departure_ticks')
            clock = dict(departure_ticks=departure)
            if mode == 'public':
                step_times = ()
                # The saved plan retains native ride segments. Future walking
                # accesses are not serialized as a complete door-to-door path.
                if (departure is not None and self.routing_service and self.routing_service[0]
                        and not self.public_core_mismatch
                        and (not self.directional_timetable or self.directional_timetable_restored)):
                    action, reason = self._public_action(origin, destination, entry['group'], 0)
                    if action is not None:
                        if self.modifier is None:
                            self.modifier = create_modifier_transit(self, self.coverage.manager)
                        self.modifier.set_departure(departure)
                        arrival = self.modifier.saved_arrival(action,path,origin=origin,destination=destination,
                                                              citizen=entry['citizen_id'])
                        if arrival is not None:
                            step_times = self.modifier.step_times
                return dict(mode=mode, status='ok', reason='saved_route', distance_scope='ride',
                            **clock, **self._transit_refs(path, origin, destination, step_times=step_times))
            endpoints = []
            raw_endpoints = []
            for side, segment in (('start', path[0]), ('end', path[path.Length - 1])):
                segments = [self.field(data, f'm_{side}Segment{i}') for i in (1, 2)]
                offsets = [self.field(data, f'm_{side}Offset{i}') for i in (1, 2)]
                lanes = [self.field(data, f'm_{side}Lane{i}') for i in (1, 2)]
                endpoints.append(self._road_endpoint(segment, segments, offsets, lanes, walk=mode == 'walk'))
                raw_endpoints.append(next((int(lane),int(offset)) for other,offset,lane in zip(segments,offsets,lanes)
                    if self.S.Object.ReferenceEquals(other,segment)))
            road = self._road_refs(path, *endpoints, mode == 'walk')
            if mode == 'walk':
                return dict(mode=mode, status='ok', reason='saved_route', distance_scope='unavailable',
                            roads=[road], **clock)
            prefab = self.field(citizen, 'm_vehiclePrefab')
            if prefab is None:
                car = self.field(citizen, 'm_myCar') or self.field(citizen, 'm_car')
                prefab = self.field(car, 'm_prefabObject')
            duration = self.timing.car_ticks(path, *raw_endpoints, entry['group'], entry['citizen_id'], prefab)
            clock.update(travel_time_ticks=duration,
                         arrival_ticks=departure+duration if departure is not None else None)
            return dict(mode=mode, status='ok', reason='saved_route', roads=[road], **clock)
        return dict(mode=mode, status='unavailable', reason='resident_plan_missing')


def _input():
    if sys.stdin is not None:
        return sys.stdin.buffer
    # On Windows a one-file windowed executable may omit sys.stdin while
    # the process still has a valid inherited stdin pipe.
    import ctypes
    import msvcrt
    get_handle = ctypes.windll.kernel32.GetStdHandle
    get_handle.restype = ctypes.c_void_p
    handle = get_handle(-10)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise RuntimeError('Native planning input pipe is unavailable')
    return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY), 'rb')


def worker_main(config_path):
    from map_geometry import _digest
    config = json.loads(Path(config_path).read_text(encoding='utf-8'))
    job = Path(config['job'])
    try:
        save = Path(config['save'])
        source_hash = _digest(save)
        if config['source_hash'] and source_hash != config['source_hash']:
            raise ValueError('Map geometry and native planning save have different identities')
        runtime, root, catalog = load_runtime(config)
        routing_assembly = Path(config.get('assembly') or Path(config['managed']) / 'Assembly-CSharp.dll')
        graph = PlanningGraph(runtime, root, catalog, source_hash, _digest(routing_assembly),
                              routing_inputs=config.get('planning_inputs'),routing_source=config.get('routing_source'))
        graph.restore_timetable(save)
        commands = {'plan': graph.plan, 'od': graph.od, 'resident': graph.resident}
        stream = _input()
    except Exception as error:
        _write_wire(job / 'ready.json', dict(error=f'{type(error).__name__}: {error}'))
        return
    _write_wire(job / 'ready.json', dict(value=dict(source_hash=source_hash, routing_hash=graph.routing_hash,
                                                   save_clock_ticks=graph.save_clock_ticks,
                                                   planning_inputs=graph.planning_inputs,
                                                   routing_status=graph.routing_status)))
    try:
        with stream:
            for line in stream:
                request = json.loads(line)
                target = job / f'{request.pop("number")}.json'
                try:
                    value = dict(value=commands[request.pop('operation')](**request))
                except Exception as error:
                    value = dict(error=f'{type(error).__name__}: {error}')
                _write_wire(target, value)
                if graph.poisoned:
                    return
    finally:
        if graph.modifier is not None:
            graph.modifier.close()


if __name__ == '__main__':
    worker_main(sys.argv[1])
