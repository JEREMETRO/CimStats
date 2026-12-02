"""Isolated loading and managed access to the original saved routing graph."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import sys


def lane_curve_position(table, offset, curve_count):
    """VehicleData.UpdatePosition's saved-table mapping to a road cubic."""
    low, high = offset >> 12, (offset + 4095) >> 12
    def signed24(value):
        value = int(value) & 0xffffff
        return value - 0x1000000 if value & 0x800000 else value
    a, b = signed24(table[low]), signed24(table[high])
    value = a + ((b - a) * (offset & 4095) >> 12)
    return max(0, min(value, curve_count * 32768 - 1))


def load_runtime(config):
    from map_geometry import _install_catalog, _read_catalog, _restore_lookup, probe_script
    job, managed = Path(config['job']), Path(config['managed'])
    runtime = job / 'runtime'
    runtime.mkdir()
    shutil.copy2(Path(config['runtime_data']) / 'UnityEngine.dll', runtime / 'UnityEngine.dll')
    source = Path(config.get('assembly') or managed / 'Assembly-CSharp.dll')
    os.environ.update(CIM2_ASSEMBLY_SOURCE=str(source),
                      CIM2_PROBE_OUTPUT=str(runtime / 'Assembly-CSharp.probe.dll'),
                      CIM2_KEEP_AFTER_DESERIALIZE='0', CIM2_KEEP_AFTER_TYPES='')
    prepared = runpy.run_path(str(probe_script()), run_name='__routing_probe__')
    metadata = prepared.get('pe')
    try:
        _restore_lookup(runtime / 'Assembly-CSharp.probe.dll', source, source_metadata=metadata)
    finally:
        if metadata is not None:
            metadata.close()
    os.utime(runtime / 'Assembly-CSharp.probe.dll', None)
    os.environ.update(CIM2_RUNTIME_DATA_DIR=str(runtime), CIM2_MANAGED_ROOT=str(managed),
                      CIM2_PAYLOAD_DIR=str(job / 'payload'))
    sys.argv = ['map_planning_runtime', config['save']]
    import extract_runtime_data as runtime_api
    if config.get('asset_catalog'):
        catalog = json.loads(Path(config['asset_catalog']).read_text(encoding='utf-8'))
    elif config.get('bundles'):
        catalog = _read_catalog(config['bundles'])
    else:
        raise ValueError('Native routing requires the original road type catalogue')
    _install_catalog(runtime_api, catalog)
    from map_planning_prefabs import install_building_doors
    install_building_doors(runtime_api,config['runtime_data'])
    from map_planning_timing import install_vehicle_catalog
    install_vehicle_catalog(runtime_api, config['runtime_data'])
    root, _ = runtime_api.load_root(True)
    return runtime_api, root, catalog


class NativeGraph:
    def __init__(self, runtime, root, requests=None):
        self.e, self.S = runtime, runtime.System
        self.flags = runtime.FLAGS | self.S.Reflection.BindingFlags.Static
        self.fields = {}
        self.direct_fields = set()
        self.segment_type = runtime.ASM.GetType('PathManager+Segment')
        self.action_type = runtime.ASM.GetType('PathManager+PathFindAction')
        self.road_segment_type = runtime.ASM.GetType('RoadPathSegment')
        self.layer_type = runtime.ASM.GetType('PathManager+Layer')
        self.find = runtime.ASM.GetType('CitizenData').GetMethod('FindRoadPosition', self.flags)
        self.execute = self.action_type.GetMethod('Execute', self.flags)
        self.poisoned = False
        self.ctor = next(c for c in self.action_type.GetConstructors(self.flags) if len(c.GetParameters()) == 13)
        new = self.S.Runtime.Serialization.FormatterServices.GetUninitializedObject
        self.layer = new(self.layer_type)
        self.put(self.layer, 'm_priorityBuffer', self.S.Array.CreateInstance(self.segment_type, 1024))
        self.game = new(runtime.ASM.GetType('GameState'))
        manager = new(runtime.ASM.GetType('ObjectManager'))
        divisions = self.field(self.field(root, 'm_objectManagerData'), 'm_divisions')
        if divisions is None:
            raise ValueError('Save has no original spatial divisions')
        self.put(manager, 'm_divisions', divisions)
        self.put(manager, 'm_gameState', self.game)
        self.put(self.game, 'm_objectManager', manager)
        wanted = (None if requests is None else
                  {row[endpoint] for row in requests for endpoint in ('origin', 'destination')})
        self.buildings = {}
        road_type = runtime.ASM.GetType('RoadData')
        placement_type = runtime.ASM.GetType('PlacementData')
        update_bounds = road_type.GetMethod('UpdateBounds', self.flags)
        updated_roads = set()
        for x in range(divisions.GetLength(0)):
            for z in range(divisions.GetLength(1)):
                cell = divisions.GetValue(x, z)
                for obj in runtime.array_values(self.field(cell, 'm_largeObjects')):
                    if obj is None:
                        continue
                    identity = int(self.field(obj, 'm_objectID') or 0)
                    # ObjectManager's native load setter calls UpdateBounds.
                    # Only road bounds are used by the private-car access query.
                    if road_type.IsInstanceOfType(obj) and identity not in updated_roads:
                        update_bounds.Invoke(obj, None)
                        updated_roads.add(identity)
                    if identity > 0 and (wanted is None or identity in wanted) and placement_type.IsInstanceOfType(obj):
                        self.buildings[identity] = obj

    def metadata(self, obj, key):
        token = (type(obj), key)
        if token not in self.fields:
            metadata = obj.GetType().GetField(key, self.flags)
            self.fields[token] = metadata
            if metadata is not None and (metadata.FieldType.IsValueType or metadata.FieldType.FullName == 'System.String'):
                self.direct_fields.add(token)
        return self.fields[token]

    def field(self, obj, key):
        if obj is None:
            return None
        metadata = self.metadata(obj, key)
        if (type(obj), key) in self.direct_fields:
            try:
                return getattr(obj, key)
            except AttributeError:
                pass
        return metadata.GetValue(obj) if metadata is not None else None

    def put(self, obj, key, value):
        self.metadata(obj, key).SetValue(obj, value)

    def access(self, placement, citizen, seed, *, walk=False):
        args = self.S.Array[self.S.Object]([
            self.game, self.S.Int32(citizen), self.S.UInt64(seed), placement,
            None, None, self.S.Int32(0), self.S.Int32(0), self.S.Int32(0), self.S.Int32(0), self.S.Boolean(walk)])
        return bool(self.find.Invoke(None, args)), args

    def _curve_position(self, lane, offset, road):
        return lane_curve_position(self.field(lane, 'm_bezierPos'), offset,
                                   len(self.field(road, 'm_segments')))
