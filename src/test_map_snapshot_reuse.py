from dataclasses import replace
from map_canvas import MapCanvas,_index_key
from map_model import MapRoad,MapSnapshot


def test_typed_snapshot_reuses_real_identity_and_rebuilds_changed_or_corrupt_cache(tmp_path):
    from hashlib import sha256
    from map_geometry import SCHEMA_VERSION
    from map_snapshot_store import load_snapshot
    source=tmp_path/'city.save'
    source.write_bytes(b'city source')
    cache=tmp_path/'map-snapshots'
    class Service:
        asset='a'*64
        calls=0
        def _asset_signature(self,cancelled):return self.asset
        def load(self,path,cancelled,**options):
            self.calls+=1
            return MapSnapshot(roads=(MapRoad(1,'road','Road',(((0.,0.,0.),(10.,0.,10.)),)),),
                source_hash=sha256(path.read_bytes()).hexdigest(),asset_signature=self.asset,
                schema_version=SCHEMA_VERSION)
    service=Service()
    first=load_snapshot(service,source,cache)
    assert load_snapshot(service,source,cache)==first
    assert service.calls==1
    next(cache.glob('typed-*.sqlite')).write_bytes(b'incomplete cache')
    assert load_snapshot(service,source,cache)==first
    assert service.calls==2
    service.asset='b'*64
    assert load_snapshot(service,source,cache).asset_signature=='b'*64
    assert service.calls==3
    source.write_bytes(b'changed source')
    assert load_snapshot(service,source,cache).source_hash==sha256(source.read_bytes()).hexdigest()
    assert service.calls==4


def test_repeated_snapshot_preserves_preparation_and_changed_source_invalidates(qt_application):
    canvas=MapCanvas();canvas.resize(400,300)
    road=MapRoad(1,'road','road',(((0.,0.,0.),(100.,0.,100.)),))
    try:
        canvas.set_snapshot(MapSnapshot(roads=(road,),bounds=(0.,0.,100.,100.)))
        canvas.prepare_frame()
        revision,prepared,state=canvas._revision,canvas._vector_prepared,canvas._index_state
        canvas.set_snapshot(replace(canvas.snapshot))
        assert (canvas._revision,canvas._vector_prepared,canvas._index_state)==(revision,prepared,state)
        canvas.set_snapshot(replace(canvas.snapshot,roads=(replace(road,name='changed'),)))
        assert canvas._revision>revision
        revision=canvas._revision
        canvas._index_failed_key=_index_key(canvas.snapshot)
        canvas.set_snapshot(canvas.snapshot)
        assert canvas._revision>revision and canvas._index_failed_key is None
    finally:canvas.close()


def test_static_indexes_are_reused_when_the_current_canvas_attaches(qt_application):
    from time import monotonic
    from PySide6.QtTest import QTest

    canvas=MapCanvas()
    road=MapRoad(1,'road','Road',(((0.,0.,0.),(10.,0.,10.)),))
    snapshot=MapSnapshot(roads=(road,),source_hash='save',asset_signature='assets',bounds=(0,0,10,10))
    try:
        canvas.prepare_static_indexes(snapshot)
        deadline=monotonic()+5
        while canvas._static_indexes is None and monotonic()<deadline:QTest.qWait(5)
        assert canvas._static_indexes is not None
        roads=canvas._static_indexes.indexes['roads']
        canvas.set_snapshot(snapshot)
        assert canvas._index_state.indexes['roads'] is roads
        assert canvas._static_indexes is None
    finally:canvas.close()
