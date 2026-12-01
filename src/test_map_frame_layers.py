from map_frame_layers import LayerFrames


class Backend:
    def __init__(self):
        self.captured=[];self.shown=[];self.released=[]
    def capture(self,width,height,target):
        frame=object();self.captured.append((frame,target));return frame
    def show(self,frame,width,height,target):self.shown.append((frame,target))
    def release(self,frame):self.released.append(frame)
    def close(self):pass


def test_base_and_decorations_have_separate_retained_frames():
    backend=Backend();cache=LayerFrames(backend=backend)
    base,route=object(),object()
    cache.capture(('base',1),base,100,100,7)
    cache.capture(('decorated',1),route,100,100,7)
    assert cache.restore(('base',1),base,100,100,8)
    assert cache.restore(('decorated',1),route,100,100,8)
    assert not cache.restore(('base',1),object(),100,100,8)
    assert not cache.restore(('base',1),base,200,100,8)
    assert len(backend.captured)==2 and len(backend.shown)==2


def test_cached_frames_obey_budget_and_release_on_close():
    backend=Backend();cache=LayerFrames(backend=backend,byte_limit=800,max_entries=3)
    owners=[object() for _ in range(3)]
    for i,owner in enumerate(owners):cache.capture(('base',i),owner,10,10,7)
    assert not cache.restore(('base',0),owners[0],10,10,7)
    assert cache.restore(('base',2),owners[2],10,10,7)
    assert len(backend.released)==1
    assert not cache.capture(('base',4),object(),100,100,7)
    cache.close()
    assert len(backend.released)==3
