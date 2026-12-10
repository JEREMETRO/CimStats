import pytest

from map_planning import MODES, PlanningOD, route_from_native
from map_model import MapBuilding, MapLane, MapRoad, MapRoute, MapSnapshot, MapStop, RouteDirection
from map_planning_geometry import PlanningGeometry
from map_planning_native import _TransitLeg, _ride_runs
from map_planning_names import planning_building_name, planning_stop_name


def _step(kind, start, end, *, from_kind='stop', to_kind='stop', **data):
    return dict(kind=kind, from_id=start, to_id=end, from_kind=from_kind, to_kind=to_kind, **data)


def _car_timing_route(road_specs):
    from types import SimpleNamespace as Obj
    from map_planning_timing import PlanningTiming

    class Array(list):
        @property
        def Length(self):
            return len(self)

        def SetValue(self, value, index):
            self[index] = value

    path = Array(Obj(m_road=Obj(m_length=road_length, m_type=Obj(m_expressWay=express),
                                m_lanes=[Obj(m_length=lane_length)]), folded=folded)
                 for road_length, lane_length, express, folded in road_specs)
    timing = PlanningTiming.__new__(PlanningTiming)
    timing.S = Obj(Int32=int, Array=Obj(CreateInstance=lambda typ, count: Array([None]*count)))
    timing.g = Obj(road_segment_type=None)
    timing.frame = 300000
    timing.field = getattr
    timing.args = lambda *args: args
    timing.line = Obj()
    timing.line_road_length = Obj(Invoke=lambda line, args: args[0][args[1]].folded)
    return timing, path, Obj(m_maxSpeed=6000)


def test_car_timing_applies_native_junction_distance_with_partial_endpoint_roads():
    timing, path, car = _car_timing_route((
        (100000, 50000, False, 123000),
        (200000, 200000, True, 100000),
        (50000, 40000, False, 50000),
    ))
    # The first road includes the junction cost and starts 20000 units in.
    # The central express road is already halved. The last clips to 30000.
    assert timing.car_ticks(path, (0, 10000), (0, 24000), 0, 0, car) == 186300000


def test_car_timing_clips_both_positions_on_the_same_express_road():
    timing, path, car = _car_timing_route(((100000, 80000, True, 50000),))
    assert timing.car_ticks(path, (0, 12800), (0, 48000), 0, 0, car) == 17400000


def test_length_comes_from_drawn_geometry_and_impedance_is_raw():
    route = route_from_native(dict(mode='car', status='ok', impedance=584001,
                                   paths=[[[0, 0, 0], [300, 0, 400]]]))
    assert route.distance_km == .5
    assert route.impedance == 584001
    assert route.transfers is None


def test_unreachable_route_does_not_report_zero_impedance_or_length():
    route = route_from_native(dict(mode='public', status='unreachable', reason='no_native_path'))
    assert (route.distance_km, route.impedance, route.transfers, route.paths) == (None, None, None, ())
    assert MODES == ('walk', 'public', 'car')


def test_candidate_metadata_keeps_whole_pool_probability():
    route = route_from_native(dict(mode='public', status='ok', impedance=5218967,
                                   departure_ticks=100, arrival_ticks=160, travel_time_ticks=60,
                                   choice_weight=.521, pool_probability=.13, candidate_count=8))
    assert (route.choice_weight, route.pool_probability, route.candidate_count) == (.521, .13, 8)
    assert (route.impedance, route.travel_time_ticks, route.arrival_ticks) == (5218967, 60, 160)


def test_native_plan_preserves_multiple_public_alternatives():
    from types import SimpleNamespace
    from map_planning_native import PlanningGraph
    graph = PlanningGraph.__new__(PlanningGraph)
    graph.buildings = {1: object(), 2: object()}
    graph.routing_active, graph.poisoned = True, False
    graph.directional_timetable = False
    graph.directional_timetable_restored = False
    graph.directional_timetable_error = None
    graph.public_core_mismatch = False
    graph.S = SimpleNamespace(Exception=ValueError)
    alternatives = [dict(mode='public', status='ok', impedance=10),
                    dict(mode='public', status='ok', impedance=20)]
    graph._plan_mode = lambda mode, *args, **kwargs: alternatives if mode == 'public' else dict(mode=mode, status='ok')
    rows = graph.plan(1, 2, 0, MODES, departure_ticks=100)
    assert [row['mode'] for row in rows] == ['walk', 'public', 'public', 'car']
    assert rows[1:3] == alternatives
    graph.public_core_mismatch = True
    rows = graph.plan(1, 2, 0, MODES, departure_ticks=100)
    assert rows == [dict(mode='walk',status='ok'),
                    dict(mode='public',status='unavailable',reason='installed_modifier_incompatible'),
                    dict(mode='car',status='ok')]
    graph.directional_timetable = True
    rows = graph.plan(1, 2, 0, MODES, departure_ticks=100)
    assert rows[1] == dict(mode='public', status='unavailable', reason='directional_timetable_unsupported')
    assert [rows[0]['status'], rows[2]['status']] == ['ok', 'ok']
    graph.directional_timetable_restored = True
    graph.public_core_mismatch = False
    rows = graph.plan(1, 2, 0, MODES, departure_ticks=100)
    assert rows[1:3] == alternatives
    graph.directional_timetable_restored = False
    graph.directional_timetable_error = 'Saved stops changed'
    rows = graph.plan(1, 2, 0, MODES, departure_ticks=100)
    assert rows[1] == dict(mode='public', status='unavailable',
                           reason='directional_timetable_restore_failed', error='Saved stops changed')


@pytest.mark.parametrize('restore_status', [1, -1])
def test_extended_timetable_requires_native_restore(monkeypatch, tmp_path, restore_status):
    from types import SimpleNamespace as Obj
    import map_planning_native as native
    import map_name_source
    from cimod_timetable import FOOTER, MAGIC

    save = tmp_path / 'city.save'
    save.write_bytes(b'save' + FOOTER.pack(1, bytes(32), MAGIC))
    calls = []
    stream = Obj(Dispose=lambda: calls.append('close'))
    manager = object()
    game = object()

    def restore(target, args):
        assert args == [game, stream, ':42:Original Map', 1234, None, None]
        calls.append('restore')
        args[4:] = [[123, 456], None] if restore_status == 1 else [None, 'Stop slots changed']
        return restore_status

    methods = dict(RoutingDirectionalTimetableVersion=Obj(Invoke=lambda *args: 1),
                   RestoreOfflineTimetables=Obj(Invoke=restore))
    assembly = Obj(GetType=lambda name: Obj(GetMethod=lambda method, flags: methods.get(method)))
    graph = native.PlanningGraph.__new__(native.PlanningGraph)
    graph.e, graph.flags = Obj(ASM=assembly), 0
    graph.root, graph.catalog, graph.game = object(), {}, game
    graph.S = Obj(String=str, Int64=int, Exception=RuntimeError,
                  IO=Obj(File=Obj(OpenRead=lambda path: stream)))
    graph.save_clock_ticks, graph.routing_active = 1234, True
    graph.routing_status = {'access_timing_interface': 4}
    graph.modifier, graph.directional_timetable_restored = None, False
    graph._args = lambda *args: list(args)
    modifier = Obj(set_departure=lambda ticks: calls.append(ticks), close=lambda: calls.append('dispose'))
    monkeypatch.setattr(map_name_source, 'read_save_map_name', lambda path: Obj(raw_reference=':42:Original Map'))
    monkeypatch.setattr(native, 'NativeCoverageQuery', lambda *args, **kwargs: Obj(manager=manager, _guarded_cells=()))
    monkeypatch.setattr(native, 'create_modifier_transit', lambda graph, manager: modifier)

    graph.restore_timetable(save)

    assert calls[:3] == [1234, 'restore', 'close']
    assert graph.directional_timetable
    assert graph.directional_timetable_restored == (restore_status == 1)
    if restore_status == 1:
        assert graph.modifier is modifier
        assert graph.routing_status['registered_timetable_line_ids'] == [123, 456]
    else:
        assert graph.modifier is None
        assert graph.directional_timetable_error == 'Stop slots changed'
        assert calls[-1] == 'dispose'


def test_each_public_alternative_keeps_its_own_path_score_and_arrival():
    from types import SimpleNamespace as Obj
    from map_planning_native import PlanningGraph
    graph = PlanningGraph.__new__(PlanningGraph)
    graph._public_action = lambda *args: (object(), None)
    first, second = object(), object()
    graph._transit_refs = lambda path, *args, **kwargs: dict(steps=[path], transfers=0 if path is first else 1)
    graph.modifier = Obj(set_departure=lambda ticks: None, search_candidates=lambda *args, **kwargs: (
        Obj(path=first, cost=90, arrival_ticks=160, choice_weight=.8, pool_probability=.4, candidate_count=8),
        Obj(path=second, cost=80, arrival_ticks=180, choice_weight=.6, pool_probability=.3, candidate_count=8)))
    rows, reason = graph._transit_paths(None, None, group=0, citizen=0, seed=1, walking_seed=1,
                                       departure_ticks=100)
    assert reason is None
    assert [(r['steps'], r['impedance'], r['arrival_ticks'], r['transfers']) for r in rows] == [
        ([first], 90, 160, 0), ([second], 80, 180, 1)]
    assert [r['travel_time_ticks'] for r in rows] == [60, 80]


def test_static_walking_request_stays_identical_when_the_departure_clock_changes():
    from types import SimpleNamespace as Obj
    from map_planning import NativePlanningSource
    from map_planning_native import PlanningGraph

    graph = PlanningGraph.__new__(PlanningGraph)
    graph.source_hash, graph.routing_hash = 'save', 'routing'
    graph._identity = int
    graph.timing = Obj(walking_model=dict(citizen_speed=100, frame_time_span=300000))
    curves = (((0, 0, 0), (100, 0, 0)), ((0, 0, 0), (200, 0, 0)))
    reader = NativePlanningSource.__new__(NativePlanningSource)
    reader._geometry_index = PlanningGeometry(MapSnapshot(roads=(MapRoad(1, '', '', curves),)))
    seeds = []

    def road_path(origin, destination, *, citizen, seed, walk, group):
        seeds.append(seed)
        length = (1 + seed % 2) * 32768
        ref = dict(id=1, reverse=False, min_lane=0, max_lane=0)
        return dict(references=[ref], first=(0, 0), last=(0, length), walk=walk), seed, None

    graph._road_path = road_path
    first, last = (reader._route(
        graph._plan_mode('walk', 100, 200, group=0, citizen=0, departure_ticks=ticks), None)
        for ticks in (100, 200))
    assert seeds[0] == seeds[1]
    assert first.paths == last.paths
    assert first.travel_time_ticks == last.travel_time_ticks > 0
    assert last.arrival_ticks - first.arrival_ticks == 100


def test_od_retains_individual_identity_and_unknown_mode():
    first = PlanningOD(1, 20, 21, 1, None, 100, False)
    second = PlanningOD(2, 20, 21, 1, 'public', 150, True)
    assert first != second
    assert first.mode is None
    assert second.has_saved_path


def test_native_offsets_crop_the_directional_road_drawing():
    curve = ((0, 0, 0), (25, 0, 0), (50, 0, 0), (75, 0, 0), (100, 0, 0))
    geometry = PlanningGeometry(MapSnapshot(roads=(MapRoad(10, '', '', (curve,)),)))
    ref = dict(id=10, reverse=True, min_lane=0, max_lane=1)
    row = dict(mode='car', status='ok', roads=[dict(references=[ref], first=[1, 24576],
                                                   last=[1, 8192], walk=False)])
    geometry.apply(row)
    route = route_from_native(row)
    assert route.paths == (((75, 0, 0), (50, 0, 0), (25, 0, 0)),)
    assert route.distance_km == .05


def test_reverse_pedestrian_search_offset_is_converted_back_to_forward_curve_position():
    from types import SimpleNamespace as Obj
    from map_planning_native import PlanningGraph

    lane = Obj(m_length=24576, m_bezierPos=[i * 8192 for i in range(7)])
    road = Obj(m_lanes=[lane], m_segments=(object(), object()))
    start = Obj(m_road=road, m_typeMask=1)
    reverse = Obj(m_road=road, m_typeMask=2)
    graph = PlanningGraph.__new__(PlanningGraph)
    graph.S = Obj(Object=Obj(ReferenceEquals=lambda first, second: first is second))
    graph.field = getattr
    endpoints = [start, reverse], [20480, 4096], [0, 0]
    assert graph._road_endpoint(reverse, *endpoints, walk=True) == (0, 40960)


def test_reverse_walking_keeps_bidirectional_sidewalk_geometry():
    curve = ((0, 0, 0), (25, 0, 0), (50, 0, 0), (75, 0, 0), (100, 0, 0))
    lane = MapLane(1, 0x10100, 0, 4.)
    road = MapRoad(10, '', '', (curve,), lanes=(lane,))
    geometry = PlanningGeometry(MapSnapshot(roads=(road,)))
    ref = dict(id=10, reverse=True, min_lane=1, max_lane=1)
    row = dict(mode='walk', status='ok', roads=[dict(references=[ref], first=[1, 24576],
                                                    last=[1, 8192], walk=True)])
    geometry.apply(row)
    route = route_from_native(row)
    assert route.paths == (((75, 0, -4), (50, 0, -4), (25, 0, -4)),)


def test_walking_uses_native_crosswalk_geometry_between_the_selected_sidewalks():
    a, b, c, d = ((x, 0, 0) for x in (0, 10, 20, 30))
    crossing = (b, (15, 0, 4), c)
    sidewalk = MapLane(0, 0x10100, 0, 0.)
    roads = (MapRoad(1, '', '', ((a, b),), lanes=(sidewalk,)),
             MapRoad(2, '', '', ((c, d),), lanes=(sidewalk,)))
    geometry = PlanningGeometry(MapSnapshot(roads=roads))
    refs = [dict(id=i, reverse=False, min_lane=0, max_lane=0) for i in (1, 2)]
    data = dict(references=refs, first=[0, 0], last=[0, 32768], walk=True, junction_paths=[crossing])
    row = dict(mode='walk', status='ok', roads=[data])
    geometry.apply(row)
    route = route_from_native(row)
    assert route.paths == ((a, b), crossing, (c, d))
    assert route.distance_km > .03

    data['junction_paths'] = [()]
    geometry.apply(row)
    route = route_from_native(row)
    assert route.paths == ((a, b), (c, d))
    assert route.distance_km is None


def test_walking_signal_time_adds_wait_for_each_pass_without_changing_mileage():
    from map_planning import NativePlanningSource
    from map_planning_timing import walk_signal_units

    assert [walk_signal_units(roads, lights) // 1024 for roads, lights in
            ((2, True), (3, False), (3, True))] == [0, 0, 45]
    a, b, c, d = ((x, 0, z) for x, z in ((0, 0), (10, 0), (20, 0), (20, 20)))
    lane = MapLane(0, 0x10100, 0, 0.)
    roads = (MapRoad(1, '', '', ((a, b),), lanes=(lane,), express=True),
             MapRoad(2, '', '', ((c, d, c),), lanes=(lane,)))
    reader = NativePlanningSource.__new__(NativePlanningSource)
    reader._geometry_index = PlanningGeometry(MapSnapshot(roads=roads))
    refs = [dict(id=identity, reverse=reverse, min_lane=0, max_lane=0)
            for identity, reverse in ((1, False), (2, False), (1, True))]
    data = dict(references=refs, first=[0, 0], last=[0, 0], walk=True,
                junction_paths=[(b, c), (c, b)], signal_weights=[45 * 1024, 45 * 1024])
    row = dict(mode='walk', status='ok', roads=[data], departure_ticks=1_000_000_000,
               walking_model=dict(citizen_speed=100, frame_time_span=300000))
    route = reader._route(row, None)
    # 80m physically, including both crosswalks, plus 45m twice for the signal.
    assert route.distance_km == .080
    assert route.travel_time_ticks == 1_632_000_000
    assert route.signal_delay_ticks == 864_000_000
    assert route.arrival_ticks == 2_632_000_000


def test_transit_draws_the_exact_saved_leg_when_the_stop_pair_repeats():
    first = (((0, 0, 0), (5, 0, 0)),)
    middle = (((5, 0, 0), (10, 0, 0)),)
    last = (((12, 0, 0), (15, 0, 0)),)
    route = MapRoute(25, '', 25, '', '', 'bus', (1, 2, 1, 2), (),
                     leg_paths=(first, middle, last), depot_id=99)
    geometry = PlanningGeometry(MapSnapshot(routes=(route,)))
    ride = _step('ride', 1, 2, line_id=25, transit=[[25, 1, 1, 2]])
    access = _step('walk', 101, 1, from_kind='building')
    result = dict(mode='public', status='ok', steps=[access, ride], transfers=0, distance_scope='ride')
    geometry.apply(result)
    saved = route_from_native(result)
    assert saved.paths == first
    assert saved.distance_scope == 'ride'
    assert saved.ride_distance_km == .005
    assert saved.walk_distance_km is None
    assert saved.ride_paths == first
    assert saved.walk_paths == ()
    assert saved.steps[0].distance_km is None
    assert saved.steps[1].segment_refs == ((25, 1, 1, 2),)


def test_transit_projects_repeated_stops_onto_their_actual_ride_and_joins_continuous_paths():
    a, b, c, d, e = ((x, 0, 0) for x in (0, 25, 50, 75, 100))
    route = MapRoute(25, '', 25, '', '', 'bus', (1, 2, 1, 2), (),
                     leg_paths=(((a, b), (b, c)), ((c, d),), ((d, e),)), depot_id=99)
    stops = (MapStop(1, '首站', (30, 0, 9), True), MapStop(2, '次站', (65, 0, 9), True))
    geometry = PlanningGeometry(MapSnapshot(routes=(route,), stops=stops))
    row = dict(mode='public', status='ok', distance_scope='ride', steps=[
        _step('ride', 1, 2, line_id=25, board_stop_id=1, alight_stop_id=2,
              first_stop_index=1, last_stop_index=4,
              transit=[(25, 1, 1, 2), (25, 2, 2, 1), (25, 3, 1, 2)])])
    geometry.apply(row)
    step, = route_from_native(row).steps
    assert step.paths == ((a, b, c, d, e),)
    assert step.stop_positions == ((1, 1, a), (2, 2, c), (3, 1, d), (4, 2, e))


def test_transit_does_not_connect_across_missing_geometry_or_use_an_off_line_stop():
    a, b, c = ((x, 0, 0) for x in (0, 50, 100))
    route = MapRoute(25, '', 25, '', '', 'bus', (1, 2, 3, 4, 5), (),
                     leg_paths=(((a, b),), (), (), ((b, c),)))
    stops = tuple(MapStop(i, '', (i, 0, 5), True) for i in route.stop_ids)
    geometry = PlanningGeometry(MapSnapshot(routes=(route,), stops=stops))
    row = dict(mode='public', status='ok', distance_scope='ride', steps=[
        _step('ride', 1, 5, line_id=25, board_stop_id=1, alight_stop_id=5,
              first_stop_index=0, last_stop_index=4, transit=[
                  (25, 0, 1, 2), (25, 1, 2, 3), (25, 2, 3, 4), (25, 3, 4, 5)])])
    geometry.apply(row)
    trip = route_from_native(row)
    assert trip.ride_paths == ((a, b), (b, c))
    assert trip.ride_distance_km is None
    assert trip.steps[0].stop_positions == ((0, 1, a), (1, 2, b), (3, 4, b), (4, 5, c))


@pytest.mark.parametrize('enabled',[True,False])
def test_saved_transit_only_predicts_ride_timing_when_service_is_enabled(enabled):
    from types import SimpleNamespace as Obj
    from map_planning_native import PlanningGraph

    graph = PlanningGraph.__new__(PlanningGraph)
    graph.routing_service = (enabled,180,45)
    graph.public_core_mismatch = False
    graph.directional_timetable = False
    graph.directional_timetable_restored = False
    graph.directional_timetable_error = None
    graph.buildings = {100: 100}
    graph._identity = int
    graph._passenger_stop = lambda stop: (stop, str(stop))
    graph._transit_leg = lambda leg: leg
    graph._line_names = lambda line_id, line: {}
    path = (_TransitLeg(25, 1, 2, 10, 20, 10, 20),)
    entry = dict(citizen_id=3, origin_id=100, destination_id=200, group=0, mode='public',
                 departure_ticks=100, has_saved_path=True)
    graph._residents = lambda origin: [(object(), 200, entry)]
    graph._resident_path = lambda citizen, mode: (None, path)
    graph._public_action = lambda *args: (object(), None)
    scoring_inputs=[]
    def saved_arrival(action,path,**context):
        scoring_inputs.append(context)
        return 360
    graph.modifier = Obj(set_departure=lambda ticks: None, saved_arrival=saved_arrival, step_times=(
        dict(travel_time_ticks=20, departure_ticks=100, arrival_ticks=120),
        dict(travel_time_ticks=180, departure_ticks=140, arrival_ticks=320, waiting_time_ticks=20),
        dict(travel_time_ticks=40, departure_ticks=320, arrival_ticks=360),
    ))
    data = graph.resident(**entry)
    assert scoring_inputs==([dict(origin=100,destination=200,citizen=3)] if enabled else [])
    access, ride, egress = data['steps']
    assert data['departure_ticks'] == 100
    assert 'travel_time_ticks' not in data and 'arrival_ticks' not in data
    assert 'travel_time_ticks' not in access and 'departure_ticks' not in access
    assert 'travel_time_ticks' not in egress and 'arrival_ticks' not in egress
    assert ride.get('travel_time_ticks') == (180 if enabled else None)
    assert ride.get('waiting_time_ticks') == (20 if enabled else None)


def test_saved_walking_route_keeps_geometry_without_reporting_trip_distance_or_time():
    from types import SimpleNamespace as Obj
    from map_planning_native import PlanningGraph

    class Path(list):
        Length = 1

    segment = object()
    stored_path = Obj(m_startSegment1=segment, m_startOffset1=0, m_startLane1=0,
                      m_endSegment1=segment, m_endOffset1=32768, m_endLane1=0)
    entry = dict(citizen_id=3, origin_id=100, destination_id=200, group=0, mode='walk',
                 departure_ticks=100, has_saved_path=True)
    road = MapRoad(10, '', '', (((0, 0, 0), (100, 0, 0)),))
    geometry = PlanningGeometry(MapSnapshot(roads=(road,)))
    graph = PlanningGraph.__new__(PlanningGraph)
    graph.buildings = {100: object()}
    graph.S = Obj(Object=Obj(ReferenceEquals=lambda first, second: first is second))
    graph.field = lambda obj, name: getattr(obj, name, None)
    graph._residents = lambda origin: [(object(), object(), entry)]
    graph._resident_path = lambda citizen, mode: (stored_path, Path([segment]))
    graph._road_endpoint = lambda segment, segments, offsets, lanes, **kwargs: (0, offsets[0])
    graph._road_refs = lambda path, first, last, walk: dict(
        references=[dict(id=10, reverse=False, min_lane=0, max_lane=0)],
        first=first, last=last, walk=walk)
    graph.timing = Obj(walking_model=(100, 300000))

    row = graph.resident(**entry)
    geometry.apply(row)
    route = route_from_native(row)
    assert route.paths == road.paths
    assert route.distance_scope == 'unavailable'
    assert 'walking_model' not in row
    assert (route.distance_km, route.travel_time_ticks, route.arrival_ticks) == (None, None, None)
    assert route.departure_ticks == 100


def test_manual_transit_reports_ride_and_walk_geometry_separately():
    ride = (((200, 0, 0), (1200, 0, 0)),)
    line = MapRoute(25, '', 25, '', '', 'bus', (1, 2), (), leg_paths=(ride,),
                    direction=RouteDirection('one_way'))
    road = MapRoad(10, '', '', (((0, 0, 0), (200, 0, 0)),))
    stops = (MapStop(1, '起站', (200, 0, 0), True), MapStop(2, '终站', (1200, 0, 0), True))
    geometry = PlanningGeometry(MapSnapshot(roads=(road,), routes=(line,), stops=stops))
    access = dict(references=[dict(id=10, reverse=False, min_lane=0, max_lane=0)],
                  first=[0, 0], last=[0, 32768], walk=True)
    steps = [_step('walk', 101, 1, from_kind='building', road=access),
             _step('ride', 1, 2, line_id=25, board_stop_id=1, alight_stop_id=2,
                   first_stop_index=0, last_stop_index=1, transit=[[25, 0, 1, 2]]),
             _step('walk', 2, 2, distance_km=0.)]
    result = dict(mode='public', status='ok', steps=steps, transfers=0)
    geometry.apply(result)
    trip = route_from_native(result)
    assert trip.ride_distance_km == 1.
    assert trip.walk_distance_km == .2
    assert trip.distance_km == 1.2
    assert trip.ride_paths == ride
    assert trip.walk_paths == (((0, 0, 0), (200, 0, 0)),)
    assert [step.distance_km for step in trip.steps] == [.2, 1., 0.]
    assert trip.steps[1].direction_stop_id == 2
    assert trip.steps[1].direction_stop_name == '终站'
    assert trip.steps[1].paths == ride
    assert len({step.identity for step in trip.steps}) == 3


def test_direction_name_comes_from_the_terminal_in_each_native_ride_direction():
    line = MapRoute(25, '', 25, '', '', 'bus', (10, 11, 12, 13), (),
                    direction=RouteDirection('roundtrip', terminal_index=2))
    stops = tuple(MapStop(i, '', (i, 0, 0), True) for i in line.stop_ids)
    geometry = PlanningGeometry(MapSnapshot(routes=(line,), stops=stops))
    result = dict(mode='public', status='ok', steps=[
        _step('ride', 10, 11, line_id=25, board_stop_id=10, alight_stop_id=11,
              first_stop_index=0, last_stop_index=1, transit=[]),
        _step('ride', 12, 13, line_id=25, board_stop_id=12, alight_stop_id=13,
              first_stop_index=2, last_stop_index=3, transit=[]),
    ], transit_stop_names=[[11, '中途站'], [12, '公交站12'], [13, '另一终站']])
    geometry.apply(result)
    trip = route_from_native(result)
    assert [(step.direction_stop_id, step.direction_stop_name) for step in trip.steps] == [
        (12, '公交站12'), (13, '另一终站')]


def test_same_line_reboarding_starts_a_new_ride_at_the_actual_boarding_slot():
    legs = [_TransitLeg(25, 1, 2, 200, 201, None, None),
            _TransitLeg(25, 2, 3, 201, 202, None, None),
            _TransitLeg(25, 6, 7, 202, 203, None, None)]
    assert list(_ride_runs(legs)) == [legs[:2], legs[2:]]


def test_missing_historical_walk_does_not_replace_same_stop_transfer_or_hide_rides():
    first = (((0, 0, 0), (100, 0, 0)),)
    second = (((100, 0, 0), (400, 0, 0)),)
    geometry = PlanningGeometry(MapSnapshot(routes=(
        MapRoute(10, '', 10, '', '', 'bus', (1, 2), (), leg_paths=(first,)),
        MapRoute(20, '', 20, '', '', 'bus', (2, 3), (), leg_paths=(second,)),
    )))
    result = dict(mode='public', status='ok', distance_scope='ride', transfers=1, steps=[
        _step('walk', 100, 1, from_kind='building'),
        _step('ride', 1, 2, line_id=10, transit=[(10, 0, 1, 2)]),
        _step('walk', 2, 2, distance_km=0.),
        _step('ride', 2, 3, line_id=20, transit=[(20, 0, 2, 3)]),
        _step('walk', 3, 200, to_kind='building'),
    ])
    geometry.apply(result)
    saved = route_from_native(result)
    assert [step.distance_km for step in saved.steps] == [None, .1, 0., .3, None]
    assert saved.walk_distance_km is None
    assert saved.distance_km == saved.ride_distance_km == .4
    assert saved.steps[1].paths == first
    assert saved.steps[3].paths == second


def test_building_names_use_native_asset_prefix_and_preserve_instance_name():
    building = MapBuilding(40, 'gherkin', '', (0, 0, 0))
    assert planning_building_name(building) == '圣玛丽斧街30号'
    variation = MapBuilding(41, 'hypermarket-new-variant', '', (0, 0, 0))
    assert planning_building_name(variation) == '大卖场'
    custom = MapBuilding(42, 'hypermarket', ' 市民服务中心 ', (0, 0, 0))
    assert planning_building_name(custom) == '市民服务中心'


def test_default_station_names_use_native_number_and_shared_display_rule():
    assert planning_stop_name(None, 371, ['bus', 'trolley']) == '公交站371'
    assert planning_stop_name(None, 23, ['metro']) == '地铁站23'
    assert planning_stop_name('滨河中学', 23, ['metro']) == '滨河中学'


def test_timetable_merges_exact_deliveries_without_renormalizing_native_probabilities():
    from map_planning_candidates import TransitAlternative, combine_inspected_choices, inspect_sample_metrics

    def choice(delivered, sampled, cost, probability):
        sample = inspect_sample_metrics(sampled, (probability, 20, 5, 5, .5, 0, 1, 1, 30, cost, 0))
        return delivered, TransitAlternative(delivered, cost, 30, None, probability, None, 0,
                                             geometry_adjusted=delivered != sampled, sampled_metrics=(sample,))

    first, second, combined, adjusted = ((1, 1),), ((2, 1),), ((3, 1),), ((3, 2),)
    choices = [choice(second, second, 30, .2), choice(combined, combined, 40, .15),
               choice(first, first, 30, .2), choice(combined, adjusted, 40, .1)]
    ranked = combine_inspected_choices(choices, pool_complete=False, invalid_count=1)
    assert [row.path for row in ranked] == [combined, first, second]
    assert [row.pool_probability for row in ranked] == [.25, .2, .2]
    assert all(row.candidate_count is None and row.invalid_candidate_count == 1 for row in ranked)
    assert ranked[0].geometry_adjusted
    assert [sample['path'] for sample in ranked[0].sampled_metrics] == [combined, adjusted]
    assert [sample['pool_probability'] for sample in ranked[0].sampled_metrics] == [.15, .1]
    assert all(row.candidate_count == 3 for row in combine_inspected_choices(choices, True, 0))
