from types import SimpleNamespace as Obj
import pytest
from map_planning_walk import delivered_events,OfflineWalkTiming


@pytest.mark.parametrize('version',[None,3,4,5])
def test_transit_factory_negotiates_the_actual_loaded_kernel(monkeypatch,version):
    import map_planning_modifier as base
    import map_planning_modifier_v3 as access
    getter=None if version is None else Obj(Invoke=lambda *_:version)
    helper=Obj(GetMethod=lambda *_:getter)
    graph=Obj(e=Obj(ASM=Obj(GetType=lambda *_:helper)),flags=0)
    monkeypatch.setattr(base,'ModifierTransit',lambda *_:'v2')
    monkeypatch.setattr(access,'ModifierTransitV3',lambda *_:'v3')
    if version==5:
        with pytest.raises(ValueError,match='Unsupported'):
            base.create_modifier_transit(graph,None)
    else:
        assert base.create_modifier_transit(graph,None)==('v3' if version in (3,4) else 'v2')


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


def test_transfer_geometry_keeps_the_native_physical_distance():
    from map_model import MapSnapshot
    from map_planning_geometry import PlanningGeometry
    geometry = PlanningGeometry(MapSnapshot())
    geometry._road_paths = lambda road:((((0.,0.,0.),(100.,0.,0.)),),True)
    row = dict(steps=[dict(kind='walk',road={},distance_km=1.5,distance_authoritative=True)])
    geometry._transit(row)
    assert row['steps'][0]['distance_km'] == row['walk_distance_km'] == 1.5


def test_v3_geometry_uses_measured_trace_once_and_rejects_foreign_world():
    from map_model import MapSnapshot
    from map_planning_geometry import PlanningGeometry
    from map_planning_modifier_v3 import ModifierTransitV3
    geometry=PlanningGeometry(MapSnapshot())
    geometry._road_paths=lambda *_:pytest.fail('A V3 trace must not be independently rerouted')
    row=dict(steps=[dict(kind='walk',road={},native_walk_trace_fixed=((1024,0,2048),(2048,0,2048)),
                         distance_km=.001,distance_authoritative=True,travel_time_ticks=123)])
    geometry.apply(row)
    geometry.apply(row)
    assert row['walk_paths']==[((1.,0.,2.),(2.,0.,2.))]
    assert row['walk_distance_km']==.001 and row['steps'][0]['travel_time_ticks']==123
    world=object();foreign=object();one=Obj(world=None);two=Obj(world=foreign)
    modifier=ModifierTransitV3.__new__(ModifierTransitV3)
    modifier.graph=Obj(game=world)
    modifier.S=Obj(Object=Obj(ReferenceEquals=lambda a,b:a is b))
    modifier.field=lambda obj,_:obj.world
    modifier.put=lambda obj,_,value:setattr(obj,'world',value)
    with pytest.raises(ValueError,match='different world'):
        modifier._own_buildings(one,two)
    assert one.world is None and two.world is foreign
    two.world=None
    modifier._own_buildings(one,two)
    assert one.world is two.world is world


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


def test_private_access_v3_preserves_native_status_trace_and_scoped_lifetime():
    from map_planning_access_v3 import OfflineAccessTiming
    shared,access,action,origin,destination,layer,ticket=(object() for _ in range(7))
    calls=[];points=[Obj(x=1024,y=2048,z=3072)];tickets=[ticket];statuses=iter((0,1))
    def walk_call(name,*args):
        calls.append((name,args))
        if name=='BeginOfflineAccessWalk':return access
        if name=='StepOfflineAccessWalk':return next(statuses)
        if name=='TakeOfflineWalkAction':return tickets.pop() if tickets else None
    def trace(_owner,args):
        assert args[:3]==[access,True,action]
        args[3:]=[4_126_720,points]
        return 1
    def inspect(_owner,args):
        assert args[:7]==[shared,access,action,0,180,30,5]
        args[7:]=[(1,),(2,),(3,),(4,),(5,)]
        return 2  # Retirement is not an empty candidate pool.
    def score(_owner,args):
        assert args[:7]==[shared,access,action,(),123,180,30]
        args[7:]=[(),(10,20)]
        return 4  # The stored path's node is absent from this view.
    methods={name:Obj() for name in OfflineAccessTiming.WALK_METHODS}
    methods['GetAccessWalkTrace']=Obj(Invoke=trace)
    choices={'RoutingAccessTimingVersion':Obj(Invoke=lambda *_:3),
             'InspectTimedChoicesV3':Obj(Invoke=inspect),'ScoreTimedPathV3':Obj(Invoke=score)}
    graph=Obj(S=Obj(Int32=int,UInt32=int,Int64=int,UInt64=int,Boolean=bool),_args=lambda *a:list(a),
              execute=Obj(Invoke=lambda ticket,args:calls.append(('execute',(ticket,args[0])))))
    walk=Obj(methods=methods,call=walk_call,prepare=lambda:shared,layer=layer)
    binding=OfflineAccessTiming(graph,walk,choices)
    with binding.prepare(action,origin,destination,7):
        assert calls[0][1]==(shared,action,origin,destination,7,1337)
        assert binding.inspect(action,0,180,30)==(2,((1,),(2,),(3,),(4,),(5,)))
        assert binding.score(action,(),123,180,30)==(4,(),(10,20))
        copied=binding.trace(True,action)
    points[0].x=0
    assert copied.status==1 and copied.fixed_length==4_126_720
    assert copied.points_fixed==((1024,2048,3072),)
    assert ('execute',(ticket,layer)) in calls
    assert calls[-1]==('EndOfflineAccessWalk',(access,))
    assert binding.handle is None and binding.walk_handle is None
    with pytest.raises(InterruptedError):
        binding.prepare(action,origin,destination,7,cancelled=lambda:True)
    assert calls[-1]==('EndOfflineAccessWalk',(access,)) and binding.handle is None
    with pytest.raises(ValueError,match='v3 or v4 is unavailable'):
        OfflineAccessTiming(graph,walk,{})


def test_v4_terminal_keeps_native_clock_without_a_measured_walk():
    rows = ((1,100,100,120,130,200),(-2,-1,200,200,200,200))
    steps,metrics,arrival = delivered_events(rows,((854188,13),),100,(100,30),1,10,1,0,allow_terminal_completion=True)
    assert steps[-1] == dict(departure_ticks=200,arrival_ticks=200,native_terminal_completion=True)
    assert metrics['walk_minutes'] == 20/600_000_000
    assert arrival == 200
    with pytest.raises(ValueError,match='egress'):
        delivered_events(rows,((854188,13),),100,(100,30),1,10,1,0)


@pytest.mark.parametrize('terminal',[(-2,0,200,200,200,200),(-2,-1,200,201,201,201),(-3,-1,200,200,200,200)])
def test_v4_rejects_malformed_terminal_events(terminal):
    with pytest.raises(ValueError,match='egress'):
        delivered_events(((1,100,100,120,130,200),terminal),((854188,13),),100,(100,30),1,10,1,0,
                         allow_terminal_completion=True)


def test_terminal_geometry_keeps_measured_walk_and_ride_only():
    from map_model import MapSnapshot
    from map_planning_geometry import PlanningGeometry
    from map_planning import route_from_native
    geometry=PlanningGeometry(MapSnapshot())
    geometry._ride=lambda _:(( ((1.,0.,0.),(2.,0.,0.)),),(),True)
    geometry._direction_stop=lambda _:None
    geometry._road_paths=lambda *_:pytest.fail('Terminal completion must never ask for a road path')
    endpoints=dict(from_id=1,to_id=2,from_kind='stop',to_kind='building')
    row=dict(mode='public',status='ok',steps=[
        dict(kind='walk',native_walk_trace_fixed=((0,0,0),(1024,0,0)),distance_km=.001,**endpoints),
        dict(kind='ride',transit=[],**endpoints),
        dict(kind='terminal_completion',terminal_completion_reason=2,arrival_ticks=200,**endpoints)])
    geometry.apply(row)
    route=route_from_native(row)
    assert row['geometry_complete']
    assert route.walk_distance_km==.001
    assert route.distance_scope=='measured_segments'
    assert route.steps[-1].paths==() and route.steps[-1].distance_km is None
    assert route.steps[-1].terminal_completion_reason==2
