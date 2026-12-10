"""Run Modifier's transit search and score saved plans against an isolated clock."""
from __future__ import annotations

from map_planning_candidates import (MAX_COST, TICKS_PER_MINUTE, TransitAlternative,
                                     combine_inspected_choices, inspect_sample_metrics)


def _step_time(departure, arrival, waiting=0):
    return dict(departure_ticks=departure, arrival_ticks=arrival,
                travel_time_ticks=arrival - departure, waiting_time_ticks=waiting)


def create_modifier_transit(graph,transport):
    helper=graph.e.ASM.GetType('CIM2ArrivalMargin')
    getter=helper.GetMethod('RoutingAccessTimingVersion',graph.flags) if helper is not None else None
    if getter is not None:
        from map_planning_access_v3 import ACCESS_VERSIONS
        if int(getter.Invoke(None,None)) not in ACCESS_VERSIONS:
            raise ValueError('Unsupported Modifier access timing interface')
        from map_planning_modifier_v3 import ModifierTransitV3
        return ModifierTransitV3(graph,transport)
    return ModifierTransit(graph,transport)


class ModifierTransit:
    def __init__(self, graph, transport):
        self.graph = graph
        self.S = graph.S
        self.field, self.put, self.args = graph.field, graph.put, graph._args
        assembly = graph.e.ASM
        helper = assembly.GetType('CIM2ArrivalMargin')
        if helper is None or helper.GetMethod('InspectTimedChoices', graph.flags) is None:
            raise ValueError('Modifier choice inspection is unavailable')
        self.methods = {method.Name: method for method in helper.GetMethods(graph.flags)}
        if ('RoutingChoiceVersion' not in self.methods or 'RoutingCandidatePercent' not in self.methods
                or int(self._invoke('RoutingChoiceVersion')) != 1):
            raise ValueError('Unsupported Modifier choice inspection version')
        if not self._invoke('RoutingOptimizationEnabled'):
            raise ValueError('Modifier routing optimization is disabled in this assembly')

        state = graph.game
        self.new = self.S.Runtime.Serialization.FormatterServices.GetUninitializedObject
        manager_type = assembly.GetType('PathManager')
        self.manager = self.new(manager_type)
        self.enqueue = manager_type.GetMethod('AddAction', graph.flags)
        layers = self.S.Array.CreateInstance(graph.layer_type, 4)
        layers.SetValue(graph.layer, 3)
        self.put(self.manager, 'm_layers', layers)
        self.put(self.manager, 'm_layerCount', self.S.Int32(4))
        self.put(graph.layer, 'm_queueLock', self.S.Object())
        self.put(state, 'm_pathManager', self.manager)

        saved_transport = self.field(graph.root, 'm_transportManagerData')
        head = self.field(saved_transport, 'm_firstLine')
        self.put(transport, 'm_gameState', state)
        self.put(transport, 'm_firstLine', head)
        self.put(state, 'm_transportManager', transport)
        self.put(state, 'm_maxCatchmentArea', self.S.Int32(graph.coverage.max_catchment_fixed))
        self.clock = None
        self.arrival_ticks = None
        self.step_times = ()
        frame = graph.timing.frame
        rules = self.field(self.field(graph.root, 'm_rulesetManagerData'), 'm_ruleset')
        apply = rules.GetType().GetMethod('ApplyValue', graph.flags)
        speed = int(apply.Invoke(rules, self.args(self.S.String('general'), self.S.String('citizen-speed'))))
        if not frame or speed <= 0:
            raise ValueError('Native Modifier timing inputs are missing from the save')
        self.put(state, 'm_frameTimeSpan', self.S.Int32(frame))
        self.put(state, 'm_citizenSpeed', self.S.Int32(speed))
        seen = set()
        while head is not None:
            identity = graph._identity(head)
            if identity in seen:
                raise ValueError('Saved transport line chain contains a cycle')
            seen.add(identity)
            self.put(head, 'm_gameState', state)
            if graph.directional_timetable:
                for slot in graph.e.array_values(self.field(head, 'm_stops')):
                    stop = self.field(slot, 'm_stop')
                    if stop is not None and self.field(stop, 'm_gameState') is None:
                        self.put(stop, 'm_gameState', state)
            head = self.field(head, 'm_nextLine')
        self.walk = None
        walk_version = self.methods.get('RoutingWalkTimingVersion')
        walk_version = int(walk_version.Invoke(None,None)) if walk_version is not None else 1
        if walk_version not in (1,2):
            raise ValueError('Unsupported Modifier pedestrian timing interface')
        if walk_version == 2:
            if 'InspectTimedChoicesV2' not in self.methods or assembly.GetType('CIM2WalkTiming') is None:
                raise ValueError('Modifier advertised an incomplete pedestrian timing interface')
            from map_planning_walk import OfflineWalkTiming
            self.walk = OfflineWalkTiming(graph,self.manager,self.new)

    def close(self):
        if self.walk is not None:
            self.walk.close()

    def _invoke(self, method, *args):
        return self.methods[method].Invoke(None, self.args(*args))

    def set_departure(self, ticks):
        if self.clock is None or ticks != self.clock.Ticks:
            self.clock = self.S.DateTime(self.S.Int64(ticks))
            self.put(self.graph.game, 'm_simulationTime', self.clock)
            # Keep the unchanged road graph and timetable patterns. The
            # departure-window snapshot is tied to the previous clock.
            self._invoke('ResetWindowCache')

    def _score_timed_path(self, action, path, gap, buffer):
        S = self.S
        departure = int(self.clock.Ticks)
        args = self.args(action, path, self.graph.game, S.Int64(departure),
                         S.Int32(gap), S.Int32(buffer),
                         S.Int64(0), S.UInt64(0))
        score = int(self.methods['ScoreTimedPath'].Invoke(None, args))
        arrival = int(args[6])
        if score == MAX_COST or arrival < departure:
            return None, None, None
        return score, arrival, int(args[7])

    def _timed_steps(self, action, path, gap, buffer, expected_arrival):
        """Read the same clock events as ScoreTimedPath for a successfully scored chain."""
        S, field = self.S, self.field
        state = self.graph.game
        gap, buffer = S.Int32(gap), S.Int32(buffer)
        departure = time = int(self.clock.Ticks)
        offset = int(self._invoke('RequestStartOffset', action, path[0]))
        access = (-offset - 1) // 2 if offset < 0 else 0
        previous = previous_line = previous_group = None
        previous_slot = -1
        ride_ticks = walk_ticks = 0
        fare_groups = 1
        steps = []
        for node in path:
            line = field(node, 'm_line')
            fare_group = field(node, 'm_groupObject')
            slot = int(field(node, 'm_stopIndex'))
            same_ride = S.Object.ReferenceEquals(previous_line, line) and previous_slot + 1 == slot
            distance = access if previous is None else int(self._invoke('Connection', previous, node)) // 2
            walk = int(self._invoke('TimingWalk', S.Int64(distance), state))
            walk_ticks += walk
            if previous is not None and not S.Object.ReferenceEquals(previous_group, fare_group):
                fare_groups += 1
            if same_ride:
                # The scorer applies the connection before traversing the
                # next segment, without a new walk or boarding step.
                time += walk
            else:
                if previous is not None:
                    steps.append(_step_time(board, time, waiting))
                ready = time + walk
                steps.append(_step_time(time, ready))
                board = int(self._invoke('BoardFor', action, line, S.Int32(slot), S.Int64(ready), gap, buffer))
                if board < ready:
                    return (), None
                waiting = board - ready
                time = board
            stops = field(line, 'm_stops')
            ride = int(field(stops[slot + 1], 'm_timeOffset')) - int(field(stops[slot], 'm_timeOffset'))
            ride_ticks += ride
            time += ride
            previous, previous_line, previous_slot, previous_group = node, line, slot, fare_group
        steps.append(_step_time(board, time, waiting))
        egress = min((int(field(item, 'm_offset')) // 2 for item in field(action, 'm_endSegments')
                      if S.Object.ReferenceEquals(field(item, 'm_segment'), previous)
                      and int(field(item, 'm_offset')) >= 0), default=None)
        if egress is None:
            return (), None
        exit_walk = int(self._invoke('TimingWalk', S.Int64(egress), state))
        arrival = time + exit_walk
        if arrival != expected_arrival:
            return (), None
        steps.append(_step_time(time, arrival))
        walk_ticks += exit_walk
        door_ticks = arrival - departure
        metrics = dict(ride_minutes=ride_ticks / TICKS_PER_MINUTE, walk_minutes=walk_ticks / TICKS_PER_MINUTE,
                       wait_minutes=(door_ticks - ride_ticks - walk_ticks) / TICKS_PER_MINUTE,
                       boardings=len(steps) // 2, fare_groups=fare_groups, door_minutes=door_ticks / TICKS_PER_MINUTE)
        return tuple(steps), metrics

    def _execute_queued(self, action):
        graph, S = self.graph, self.S
        queued = self.field(graph.layer, 'm_queueFirst')
        if queued is None or not S.Object.ReferenceEquals(queued, action):
            raise ValueError('Modifier planning queue lost its active request')
        following = self.field(queued, 'm_next')
        self.put(graph.layer, 'm_queueFirst', following)
        if following is None:
            self.put(graph.layer, 'm_queueLast', None)
        self.put(queued, 'm_next', None)
        graph.execute.Invoke(action, self.args(graph.layer))

    def saved_arrival(self, action, path, *, origin=None, destination=None, citizen=0):
        """Score the stored path; cancel its request without searching a new path."""
        self.arrival_ticks = None
        self.step_times = ()
        if self.walk is not None:
            method = self.methods.get('ScoreTimedPathV2')
            if method is None:
                raise ValueError('Modifier v2 saved-path scoring is unavailable')
            _,gap,buffer = self.graph.routing_service
            args = self.args(self.walk.prepare(),action,path,self.S.Int64(self.clock.Ticks),
                             self.S.Int32(gap),self.S.Int32(buffer),None,None)
            status = int(method.Invoke(None,args))
            if status == 4:
                return None
            if status != 1:
                raise ValueError(f'Modifier saved-path inspection failed with status {status}')
            from map_planning_walk import delivered_events
            groups = [self.field(node,'m_groupObject') for node in path]
            fare_groups = 1+sum(not self.S.Object.ReferenceEquals(a,b) for a,b in zip(groups,groups[1:]))
            units = max(1.,int(self._invoke('TimedProxy',self.S.Int64(TICKS_PER_MINUTE),self.graph.game)))
            self.step_times,_,self.arrival_ticks = delivered_events(args[6],self._path_key(path),
                int(self.clock.Ticks),args[7],fare_groups,int(self.field(action,'m_groupPenalty')),units,0)
            return self.arrival_ticks
        self.enqueue.Invoke(self.manager, self.args(self.S.Int32(3), action))
        job = self.field(action, 'CIM2_TransitJob')
        if job is None:
            raise ValueError('Modifier did not enroll the saved route')
        try:
            if not self.field(job, 'ServiceEnabled'):
                return None
            gap, buffer = self.field(job, 'Gap'), self.field(job, 'Buffer')
            _, self.arrival_ticks, _ = self._score_timed_path(action, path, gap, buffer)
            if self.arrival_ticks is not None:
                self.step_times, _ = self._timed_steps(action, path, gap, buffer, self.arrival_ticks)
            return self.arrival_ticks
        finally:
            self._invoke('Cancel', action)
            self._execute_queued(action)

    def _mix_planning_seed(self, action, origin, destination, citizen, group):
        graph, S = self.graph, self.S
        owner = self.new(graph.citizen_type)
        self.put(owner, 'm_gameState', graph.game)
        self.put(owner, 'm_sourceLocation', origin)
        self.put(owner, 'm_targetLocation', destination)
        self.put(owner, 'm_citizenID', S.Int32(citizen))
        self.put(owner, 'm_socialGroup', S.Enum.ToObject(self.graph.metadata(owner, 'm_socialGroup').FieldType,
                                                       S.Int32(group)))
        self.put(owner, 'm_pathFindAction', action)
        self._invoke('MixPassengerSeed', action, owner)

    def _path_key(self, path):
        field = self.field
        return tuple((int(field(field(segment, 'm_line'), 'm_objectID')),
                      int(field(segment, 'm_stopIndex'))) for segment in path)

    def search_candidates(self, action, origin, destination, citizen, group, limit=5):
        """Inspect the native candidate pool without scheduling the request."""
        S, field = self.S, self.field
        service = getattr(self.graph, 'routing_service', None)
        if service is None:
            raise ValueError('Modifier operating parameters are unavailable')
        enabled, gap, buffer = service
        if not enabled or not self._invoke('TimedRequest', action):
            raise ValueError('Modifier timetable candidate search is unavailable')
        if (field(action, 'CIM2_TransitJob') is not None or field(action, 'm_next') is not None
                or S.Object.ReferenceEquals(field(self.graph.layer, 'm_queueFirst'), action)
                or S.Object.ReferenceEquals(field(self.graph.layer, 'm_queueLast'), action)):
            raise ValueError('Modifier choice inspection requires an unqueued, exclusive request')
        percent = int(self._invoke('RoutingCandidatePercent'))
        if not 0 <= percent <= 100:
            raise ValueError('Invalid Modifier candidate percentage')
        seed, taste = field(action, 'm_randomSeed'), field(action, 'CIM2_TransitTaste')
        try:
            self._mix_planning_seed(action, origin, destination, citizen, group)
            if self.walk is not None:
                return self._inspect_v2(action,gap,buffer,percent,limit)
            args = self.args(action, S.Int32(self._invoke('CorrectedMaxLines')), S.Int32(gap),
                             S.Int32(buffer), S.Int32(limit), None, None, None)
            count = int(self.methods['InspectTimedChoices'].Invoke(None, args))
            sampled, delivered, metrics = args[5], args[6], args[7]
            if not 0 <= count <= limit or any(len(rows) != count for rows in (sampled, delivered, metrics)):
                raise ValueError('Invalid Modifier choice inspection result')
            return self._inspected_deliveries(action, gap, buffer, percent, limit, sampled, delivered, metrics)
        finally:
            self.put(action, 'm_randomSeed', S.UInt64(seed))
            self.put(action, 'CIM2_TransitTaste', S.Int32(taste))

    def _inspect_v2(self,action,gap,buffer,percent,limit):
        S = self.S
        handle = self.walk.prepare()
        args = self.args(handle,action,S.Int32(self._invoke('CorrectedMaxLines')),S.Int32(gap),
                         S.Int32(buffer),S.Int32(limit),None,None,None,None,None)
        status = int(self.methods['InspectTimedChoicesV2'].Invoke(None,args))
        if status != 1:
            raise ValueError(f'Modifier delivered choice inspection failed with status {status}')
        sampled,delivered,metrics,events,scores = (args[i] for i in range(6,11))
        return self._decode_delivered_choices(action,percent,limit,sampled,delivered,metrics,events,scores)

    def _decode_delivered_choices(self,action,percent,limit,sampled,delivered,metrics,events,scores,*,decorate=None,
                                  allow_terminal_completion=False):
        from map_planning_walk import delivered_events
        S = self.S
        count = len(delivered)
        if count>limit or any(len(rows)!=count for rows in (sampled,metrics,events,scores)):
            raise ValueError('Invalid Modifier v2 choice inspection result')
        penalty = int(self.field(action,'m_groupPenalty'))
        units = max(1.,int(self._invoke('TimedProxy',S.Int64(TICKS_PER_MINUTE),self.graph.game)))
        taste = int(self.field(action,'CIM2_TransitTaste'))
        choices = []
        for sample,path,values,rows,score in zip(sampled,delivered,metrics,events,scores):
            key = self._path_key(path)
            before = inspect_sample_metrics(self._path_key(sample),values)
            if before['taste_code'] != taste:
                raise ValueError('Modifier reported a different passenger type')
            groups = [self.field(node,'m_groupObject') for node in path]
            fare_groups = 1+sum(not S.Object.ReferenceEquals(a,b) for a,b in zip(groups,groups[1:]))
            steps,actual,arrival = delivered_events(rows,key,int(self.clock.Ticks),score,
                                                    fare_groups,penalty,units,taste,
                                                    allow_terminal_completion=allow_terminal_completion)
            if decorate is not None:
                decorate(path,steps)
            choices.append((key,TransitAlternative(path,int(score[0]),arrival,None,
                before['pool_probability'],None,0,steps,choice_version=1,candidate_percent=percent,
                geometry_adjusted=before['path']!=key,sampled_metrics=(before,),delivered_metrics=actual)))
        return combine_inspected_choices(choices,pool_complete=count<limit,invalid_count=0)

    def _inspected_deliveries(self, action, gap, buffer, percent, limit, sampled, delivered, metrics):
        choices = []
        invalid = 0
        penalty = int(self.field(action, 'm_groupPenalty'))
        units = max(1.0, int(self._invoke('TimedProxy', self.S.Int64(TICKS_PER_MINUTE), self.graph.game)))
        taste = int(self.field(action, 'CIM2_TransitTaste'))
        for sample_path, actual_path, sample_values in zip(sampled, delivered, metrics):
            before = inspect_sample_metrics(self._path_key(sample_path), sample_values)
            if before['taste_code'] != taste:
                raise ValueError('Modifier reported a different passenger type')
            cost, arrival, preference = self._score_timed_path(action, actual_path, gap, buffer)
            if cost is None:
                invalid += 1
                continue
            steps, actual = self._timed_steps(action, actual_path, gap, buffer, arrival)
            if not steps:
                raise ValueError('Modifier timetable steps do not match the scored arrival')
            actual.update(fare_quality_minutes=(preference - (actual['fare_groups'] - 1) * penalty) / units,
                          transfer_penalty_minutes=(actual['boardings'] - 1) * penalty / units,
                          cost=cost, taste_code=taste)
            key = self._path_key(actual_path)
            choices.append((key, TransitAlternative(
                actual_path, cost, arrival, None, before['pool_probability'], None, 0, steps,
                choice_version=1, candidate_percent=percent, geometry_adjusted=before['path'] != key,
                sampled_metrics=(before,), delivered_metrics=actual)))
        if not choices and invalid:
            raise ValueError('Modifier could not score any of the delivered timetable paths')
        return combine_inspected_choices(choices, pool_complete=len(delivered) < limit, invalid_count=invalid)
