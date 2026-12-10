"""Native access/egress binding for interface versions 3 and 4.

The caller owns the serialized graph and shared walk. Consume inspection
outputs inside this scope, then close access before closing the shared walk.
Only preparation readiness is decoded; inspection and trace statuses are
preserved without treating failures or missing records as unreachable.
"""
from dataclasses import dataclass
from enum import IntEnum

MEASUREMENT_SEED=1337
ACCESS_VERSIONS=(3,4)


class AccessStatus(IntEnum):
    PENDING=0
    READY=1
    RETIRED=2
    FAILED=3


class AccessTimingError(ValueError):
    def __init__(self,status):
        self.status=int(status)
        super().__init__(f'Modifier access preparation failed with status {status}')


@dataclass(frozen=True)
class AccessTrace:
    status: int
    fixed_length: int
    points_fixed: tuple | None
    kind: int = 1
    reason: int = 0


class OfflineAccessTiming:
    WALK_METHODS=('BeginOfflineAccessWalk','StepOfflineAccessWalk',
                  'EndOfflineAccessWalk','GetAccessWalkTrace','TakeOfflineWalkAction')
    def __init__(self,graph,walk,choice_methods):
        getter=choice_methods.get('RoutingAccessTimingVersion')
        version=int(getter.Invoke(None,None)) if getter is not None else None
        if version not in ACCESS_VERSIONS:raise ValueError('Modifier access timing interface v3 or v4 is unavailable')
        self.version=version
        self.inspect_method=f'InspectTimedChoicesV{version}'
        self.score_method=f'ScoreTimedPathV{version}'
        self.trace_method='GetAccessSegmentV4' if version==4 else 'GetAccessWalkTrace'
        missing=[name for name in self.WALK_METHODS if name not in walk.methods]
        if self.trace_method not in walk.methods and self.trace_method not in missing:
            missing.append(self.trace_method)
        missing.extend(name for name in (self.inspect_method,self.score_method) if name not in choice_methods)
        if missing:raise ValueError('Incomplete Modifier access timing interface: '+', '.join(missing))
        self.graph,self.walk,self.choice_methods=graph,walk,choice_methods
        self.handle=self.walk_handle=None

    def begin(self,action,origin,destination,citizen,measurement_seed=MEASUREMENT_SEED):
        self.close()
        S=self.graph.S
        self.walk_handle=self.walk.prepare()
        self.handle=self.walk.call('BeginOfflineAccessWalk',self.walk_handle,action,origin,destination,
                                  S.Int32(citizen),S.UInt64(measurement_seed))
        if self.handle is None:raise ValueError('Modifier access timing did not create a handle')
        return self

    def prepare(self,action,origin,destination,citizen,measurement_seed=MEASUREMENT_SEED,*,cancelled=lambda:False):
        try:
            self.begin(action,origin,destination,citizen,measurement_seed)
            while True:
                if cancelled():raise InterruptedError('Modifier access preparation cancelled')
                status=self.step()
                self.drain()
                if status==AccessStatus.READY:return self
                if status!=AccessStatus.PENDING:raise AccessTimingError(status)
        except BaseException:
            self.close()
            raise

    def _active(self):
        if self.handle is None:raise ValueError('Modifier access timing has no active request')

    def step(self,waypoints=8192,microseconds=10000):
        self._active();S=self.graph.S
        return int(self.walk.call('StepOfflineAccessWalk',self.handle,S.Int32(waypoints),S.Int32(microseconds)))

    def drain(self):
        self._active();count=0
        while (action:=self.walk.call('TakeOfflineWalkAction',self.walk_handle)) is not None:
            self.graph.execute.Invoke(action,self.graph._args(self.walk.layer))
            count+=1
        return count

    def inspect(self,action,maximum,gap,buffer,limit=5):
        self._active();S=self.graph.S
        args=self.graph._args(self.walk_handle,self.handle,action,S.Int32(maximum),S.Int32(gap),
                              S.Int32(buffer),S.Int32(limit),None,None,None,None,None)
        status=int(self.choice_methods[self.inspect_method].Invoke(None,args))
        return status,tuple(args[index] for index in range(7,12))

    def score(self,action,path,departure,gap,buffer):
        self._active();S=self.graph.S
        args=self.graph._args(self.walk_handle,self.handle,action,path,S.Int64(departure),
                              S.Int32(gap),S.Int32(buffer),None,None)
        status=int(self.choice_methods[self.score_method].Invoke(None,args))
        return status,args[7],args[8]

    def trace(self,start,node):
        self._active();S=self.graph.S
        if self.version==4:
            args=self.graph._args(self.handle,S.Boolean(start),node,S.Int32(0),S.Int32(0),S.Int64(-1),None)
            status=self.walk.methods[self.trace_method].Invoke(None,args)
            kind,reason,length,points=(args[i] for i in range(3,7))
        else:
            args=self.graph._args(self.handle,S.Boolean(start),node,S.UInt32(0),None)
            status=self.walk.methods[self.trace_method].Invoke(None,args)
            kind,reason,length,points=1,0,args[3],args[4]
        copied=None if points is None else tuple((int(p.x),int(p.y),int(p.z)) for p in points)
        return AccessTrace(int(status),int(length),copied,int(kind),int(reason))

    def close(self):
        handle,self.handle=self.handle,None
        try:
            if handle is not None:self.walk.call('EndOfflineAccessWalk',handle)
        finally:self.walk_handle=None

    def __enter__(self):
        self._active();return self

    def __exit__(self,*_):self.close()
