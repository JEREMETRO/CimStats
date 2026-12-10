"""Modifier v2's isolated pedestrian preparation and delivered clock events."""
from map_planning_candidates import MAX_COST, TICKS_PER_MINUTE


class OfflineWalkTiming:
    def __init__(self,graph,manager,new):
        self.graph,self.handle = graph,None
        helper = graph.e.ASM.GetType('CIM2WalkTiming')
        self.methods = {m.Name:m for m in helper.GetMethods(graph.flags)}
        S = graph.S
        self.layer = new(graph.layer_type)
        graph.put(self.layer,'m_priorityBuffer',S.Array.CreateInstance(graph.segment_type,1024))
        graph.put(self.layer,'m_queueLock',S.Object())
        graph.field(manager,'m_layers').SetValue(self.layer,2)

    def call(self,name,*args):
        return self.methods[name].Invoke(None,self.graph._args(*args))

    def prepare(self):
        if self.handle is not None:
            status = int(self.call('InspectStatus',self.handle,self.graph.game))
            if status == 1:
                return self.handle
            self.close()
        self.handle = self.call('BeginOfflineWalkTiming',self.graph.game)
        S = self.graph.S
        try:
            while True:
                status = int(self.call('StepOfflineWalkTiming',self.handle,S.Int32(512),
                                       S.Int32(12),S.Int32(8192),S.Int32(10000)))
                while (action := self.call('TakeOfflineWalkAction',self.handle)) is not None:
                    self.graph.execute.Invoke(action,self.graph._args(self.layer))
                if status == 1:
                    return self.handle
                if status != 0:
                    raise ValueError(f'Modifier pedestrian preparation failed with status {status}')
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle is not None:
            handle,self.handle = self.handle,None
            self.call('EndOfflineWalkTiming',handle)


def delivered_events(events,path_keys,departure,scores,fare_groups,penalty,units,taste,*,allow_terminal_completion=False):
    """Use native delivered events directly, without rebuilding their clocks."""
    rows = tuple(tuple(map(int,row)) for row in events)
    if len(rows) != len(path_keys)+1 or any(len(row) != 6 for row in rows):
        raise ValueError('Invalid Modifier delivered event shape')
    cost,preference = map(int,scores)
    if cost == MAX_COST:
        raise ValueError('Modifier rejected the delivered route')
    steps = []
    current = None
    clock = departure
    ride = walking = waiting = boardings = 0
    for i,(flag,distance,start,ready,board,alight) in enumerate(rows[:-1]):
        continuing = (i>0 and path_keys[i][0] == path_keys[i-1][0]
                      and path_keys[i][1] == path_keys[i-1][1]+1)
        if (flag != int(not continuing) or distance<0 or start!=clock
                or not start<=ready<=board<=alight):
            raise ValueError('Modifier delivered event sequence is inconsistent')
        walking += ready-start
        waiting += board-ready
        ride += alight-board
        if flag:
            if current is not None:
                steps.append(current)
            walk = dict(departure_ticks=start,arrival_ticks=ready,travel_time_ticks=ready-start,
                        native_walk_fixed=distance)
            # Access/egress follow the request's offsets. Only transfers use
            # the prepared directed station-to-station physical length.
            if i:
                walk.update(distance_km=distance/1_024_000,distance_authoritative=True)
            steps.append(walk)
            current = dict(departure_ticks=board,waiting_time_ticks=board-ready)
            boardings += 1
        current.update(arrival_ticks=alight,travel_time_ticks=alight-current['departure_ticks'])
        clock = alight
    flag,distance,start,ready,board,alight = rows[-1]
    terminal_completion = allow_terminal_completion and flag == -2 and distance == -1 and start == ready
    physical_egress = flag == -1 and distance >= 0
    if (not (terminal_completion or physical_egress) or start != clock or not start<=ready
            or ready!=board or board!=alight or current is None):
        raise ValueError('Invalid Modifier delivered egress event')
    steps.append(current)
    if terminal_completion:
        steps.append(dict(departure_ticks=start,arrival_ticks=ready,native_terminal_completion=True))
    else:
        steps.append(dict(departure_ticks=start,arrival_ticks=ready,travel_time_ticks=ready-start,
                          native_walk_fixed=distance))
    walking += ready-start
    door = ready-departure
    if ride+walking+waiting != door:
        raise ValueError('Modifier delivered durations do not sum to door-to-door time')
    metrics = dict(ride_minutes=ride/TICKS_PER_MINUTE,walk_minutes=walking/TICKS_PER_MINUTE,
                   wait_minutes=waiting/TICKS_PER_MINUTE,boardings=boardings,fare_groups=fare_groups,
                   door_minutes=door/TICKS_PER_MINUTE,
                   fare_quality_minutes=(preference-(fare_groups-1)*penalty)/units,
                   transfer_penalty_minutes=(boardings-1)*penalty/units,cost=cost,taste_code=taste)
    return tuple(steps),metrics,ready
