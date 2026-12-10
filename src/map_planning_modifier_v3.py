"""Access/egress adapter for the versioned Modifier interface."""
from map_planning_access_v3 import OfflineAccessTiming, AccessTimingError
from map_planning_modifier import ModifierTransit
from map_planning_walk import delivered_events
from map_planning_candidates import TICKS_PER_MINUTE


class ModifierTransitV3(ModifierTransit):
    def __init__(self,graph,transport):
        super().__init__(graph,transport)
        if self.walk is None:
            raise ValueError('Modifier V3 requires pedestrian timing v2')
        self.access=OfflineAccessTiming(graph,self.walk,self.methods)
        self._endpoints=None

    def _own_buildings(self,origin,destination):
        # Deserialization strips runtime backreferences. Restore only missing
        # references; never reassign an object belonging to another world.
        for building in (origin,destination):
            prior=self.field(building,'m_gameState')
            if prior is not None and not self.S.Object.ReferenceEquals(prior,self.graph.game):
                raise ValueError('Planning building belongs to a different world')
        for building in (origin,destination):
            self.put(building,'m_gameState',self.graph.game)

    def search_candidates(self,action,origin,destination,citizen,group,limit=5):
        self._own_buildings(origin,destination)
        self._endpoints=(origin,destination,citizen)
        try:
            return super().search_candidates(action,origin,destination,citizen,group,limit)
        finally:
            self._endpoints=None

    def _decorate(self,path,steps):
        for start,node,step in ((True,path[0],steps[0]),(False,path[-1],steps[-1])):
            trace=self.access.trace(start,node)
            if trace.status!=1:
                raise AccessTimingError(trace.status)
            if step.get('native_terminal_completion'):
                if (start or trace.kind!=2 or trace.reason not in (1,2)
                        or trace.fixed_length!=-1 or trace.points_fixed is not None):
                    raise ValueError('Modifier terminal completion does not match its segment')
                step['terminal_completion_reason']=trace.reason
                continue
            if (trace.kind!=1 or trace.reason!=0 or trace.fixed_length!=step['native_walk_fixed']
                    or trace.points_fixed is None):
                raise ValueError('Modifier access trajectory and clock distance differ')
            step.update(native_walk_trace_fixed=trace.points_fixed,
                        distance_km=trace.fixed_length/1_024_000,distance_authoritative=True)

    def _inspect_v2(self,action,gap,buffer,percent,limit):
        origin,destination,citizen=self._endpoints
        with self.access.prepare(action,origin,destination,citizen):
            status,output=self.access.inspect(action,self._invoke('CorrectedMaxLines'),gap,buffer,limit)
            if status!=1:
                raise AccessTimingError(status)
            return self._decode_delivered_choices(action,percent,limit,*output,decorate=self._decorate,
                                                  allow_terminal_completion=self.access.version==4)

    def score_saved(self,action,path,origin,destination,citizen):
        """Predict the saved ride chain now; never claim historical walk data."""
        self._own_buildings(origin,destination)
        _,gap,buffer=self.graph.routing_service
        with self.access.prepare(action,origin,destination,citizen):
            status,events,scores=self.access.score(action,path,self.clock.Ticks,gap,buffer)
            if status!=1:
                raise AccessTimingError(status)
            groups=[self.field(node,'m_groupObject') for node in path]
            fare_groups=1+sum(not self.S.Object.ReferenceEquals(a,b) for a,b in zip(groups,groups[1:]))
            units=max(1.,int(self._invoke('TimedProxy',self.S.Int64(TICKS_PER_MINUTE),self.graph.game)))
            steps,metrics,arrival=delivered_events(events,self._path_key(path),int(self.clock.Ticks),
                scores,fare_groups,int(self.field(action,'m_groupPenalty')),units,
                int(self.field(action,'CIM2_TransitTaste')),allow_terminal_completion=self.access.version==4)
            self._decorate(path,steps)
            return steps,metrics,arrival

    def saved_arrival(self,action,path,*,origin=None,destination=None,citizen=0):
        self.arrival_ticks=None
        self.step_times=()
        if origin is None or destination is None:
            raise ValueError('Modifier V3 saved-path scoring requires both original buildings')
        self.step_times,_,self.arrival_ticks=self.score_saved(action,path,origin,destination,citizen)
        return self.arrival_ticks

    def close(self):
        if hasattr(self,'access'):
            self.access.close()
        super().close()
