import json
from types import SimpleNamespace as Obj
import pytest
from map_planning_prefabs import CATALOG,install_building_doors


def runtime_with_prefab(identity):
    class Array:
        def __class_getitem__(cls,typ): return list
    class Field:
        def __init__(self,name): self.name=name
        def GetValue(self,obj): return getattr(obj,self.name)
        def SetValue(self,obj,value): setattr(obj,self.name,value)
    typ=Obj(GetField=lambda name,flags:Field(name))
    prefab=Obj(m_id=identity,m_doorPositions=None,GetType=lambda:typ)
    store=Obj(m_placeableObjects=Obj(Values=[prefab]))
    manager=Obj(BaseType=Obj(GetField=lambda *a:Obj(GetValue=lambda obj:store)),
                GetField=lambda *a:Field('m_placeableObjects'))
    runtime=Obj(FLAGS=0,ASM=Obj(GetType=lambda name:manager),
                System=Obj(Reflection=Obj(BindingFlags=Obj(Static=0)),Int32=int,Array=Array))
    return runtime,prefab


def test_native_prefab_receives_fixed_point_entrances_before_use(tmp_path):
    values=[43499,1024,49944,-43499,1024,49944]
    (tmp_path/CATALOG).write_text(json.dumps(dict(schema=1,positions={'palace':values})))
    runtime,prefab=runtime_with_prefab('palace')
    install_building_doors(runtime,tmp_path)
    assert prefab.m_doorPositions==values
    assert len(runtime.planning_building_doors_sha256)==64


def test_missing_entrance_metadata_does_not_silently_fall_back_to_center(tmp_path):
    (tmp_path/CATALOG).write_text(json.dumps(dict(schema=1,positions={})))
    runtime,prefab=runtime_with_prefab('palace')
    with pytest.raises(ValueError,match='missing: palace'):
        install_building_doors(runtime,tmp_path)


def test_changed_entrances_invalidate_the_live_worker_and_old_results(tmp_path):
    from map_planning import NativePlanningSource,_file_identity
    save,source,kernel=(tmp_path/name for name in ('input.save','source.dll','kernel.dll'))
    catalog=tmp_path/CATALOG
    for path in (save,source,kernel,catalog):path.write_bytes(b'old')
    reader=NativePlanningSource.__new__(NativePlanningSource)
    reader.save_path,reader._input_assembly,reader._assembly=save,source,kernel
    reader._identity,reader._input_identity,reader._kernel_identity=map(_file_identity,(save,source,kernel))
    reader._building_identity=_file_identity(catalog)
    reader._geometry_service=Obj(runtime_data=tmp_path)
    reader._process=Obj(poll=lambda:None)
    reader._plans={'previous':'result'}
    reader._check=lambda *_:None
    # An unchanged catalogue keeps the existing worker and query result.
    reader._start(None)
    assert reader._plans=={'previous':'result'}
    catalog.write_bytes(b'new entrance coordinates')
    def stopped():raise RuntimeError('worker restart reached')
    reader._stop=stopped
    with pytest.raises(RuntimeError,match='restart reached'):
        reader._start(None)
    assert reader._plans=={}
