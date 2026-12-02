from types import SimpleNamespace as Obj
import pytest
from map_planning_walk import delivered_events,OfflineWalkTiming


def test_native_delivered_clock_and_transfer_distance_remain_authoritative():
    rows = ((1,100,100,120,130,200),(0,0,200,200,200,270),
            (1,1_536_000,270,360,380,450),(-1,40,450,460,460,460))
    steps,metrics,arrival = delivered_events(rows,((1,0),(1,1),(2,0)),100,(100,30),2,10,1,0)
    assert arrival == 460 and len(steps) == 5
    assert steps[1]['travel_time_ticks'] == 140
    assert steps[2]['travel_time_ticks'] == 90 and steps[2]['distance_km'] == 1.5
    assert steps[2]['distance_authoritative']
    assert 'distance_authoritative' not in steps[0] and 'distance_authoritative' not in steps[-1]
    assert metrics['boardings'] == 2 and metrics['fare_quality_minutes'] == 20
    assert sum(metrics[k] for k in ('ride_minutes','walk_minutes','wait_minutes')) == pytest.approx(metrics['door_minutes'])


def test_inconsistent_native_event_is_reported_as_failure():
    rows = ((1,100,101,120,130,200),(-1,40,200,210,210,210))
    with pytest.raises(ValueError,match='sequence'):
        delivered_events(rows,((1,0),),100,(100,30),1,10,1,0)


@pytest.mark.parametrize('status',[0,2,3,5])
def test_unready_stale_or_failed_inspection_does_not_become_unreachable(status):
    from map_planning_modifier import ModifierTransit
    transit = ModifierTransit.__new__(ModifierTransit)
    transit.S = Obj(Int32=int)
    transit.args = lambda *values: values
    transit.walk = Obj(prepare=lambda:object())
    transit._invoke = lambda *_:0
    transit.methods = {'InspectTimedChoicesV2':Obj(Invoke=lambda *_:status)}
    with pytest.raises(ValueError,match=f'status {status}'):
        transit._inspect_v2(object(),180,30,10,5)


@pytest.mark.parametrize('status',[0,2,3,5])
def test_saved_path_runtime_failure_does_not_become_an_empty_route(status):
    from map_planning_modifier import ModifierTransit
    transit = ModifierTransit.__new__(ModifierTransit)
    transit.S = Obj(Int32=int,Int64=int)
    transit.args = lambda *values: values
    transit.clock = Obj(Ticks=100)
    transit.graph = Obj(routing_service=(True,180,30))
    transit.walk = Obj(prepare=lambda:object())
    transit.methods = {'ScoreTimedPathV2':Obj(Invoke=lambda *_:status)}
    with pytest.raises(ValueError,match=f'status {status}'):
        transit.saved_arrival(object(),object())


def test_transfer_geometry_keeps_the_native_physical_distance():
    from map_model import MapSnapshot
    from map_planning_geometry import PlanningGeometry
    geometry = PlanningGeometry(MapSnapshot())
    geometry._road_paths = lambda road:((((0.,0.,0.),(100.,0.,0.)),),True)
    row = dict(steps=[dict(kind='walk',road={},distance_km=1.5,distance_authoritative=True)])
    geometry._transit(row)
    assert row['steps'][0]['distance_km'] == row['walk_distance_km'] == 1.5


def test_offline_preparation_executes_each_ticket_once_and_reuses_ready_handle():
    walk = OfflineWalkTiming.__new__(OfflineWalkTiming)
    handle,ticket,layer = object(),object(),object()
    executed,ended,steps = [],[],[]
    tickets = []
    def call(name,*args):
        if name == 'BeginOfflineWalkTiming': return handle
        if name == 'InspectStatus': return 1
        if name == 'StepOfflineWalkTiming':
            steps.append(1)
            if len(steps) == 1: tickets.append(ticket)
            return 0 if len(steps) == 1 else 1
        if name == 'TakeOfflineWalkAction': return tickets.pop() if tickets else None
        if name == 'EndOfflineWalkTiming': ended.append(args[0])
    walk.call,walk.handle,walk.layer = call,None,layer
    walk.graph = Obj(S=Obj(Int32=int),game=object(),_args=lambda *a:a,
                     execute=Obj(Invoke=lambda action,args:executed.append((action,args))))
    assert walk.prepare() is walk.prepare() is handle
    assert executed == [(ticket,(layer,))] and len(steps) == 2
    walk.close()
    walk.close()
    assert ended == [handle]
