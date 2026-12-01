"""SQLite presentation records for immutable CPU-side map buffers."""
from dataclasses import fields
from hashlib import sha256
import json
import os
import pickle

import numpy as np

from map_presentation_store import (_ERRORS, _GeometryUnpickler, open_records,
                                    presentation_path, presentation_root, read_record, write_records)


def base_path(owner, snapshot, signature, options):
    if presentation_root() is None or getattr(owner, 'presentation_geometry', None) is None:
        return None
    source = owner.geometry
    if (snapshot.roads is not source.roads or snapshot.junctions is not source.junctions
            or (snapshot.buildings and snapshot.buildings is not source.buildings)):
        return None
    from map_canvas import ROAD_STYLES
    roads, buildings, levels, classes, uses, _ = signature[5:]
    color_binding = sha256(json.dumps(sorted((str(key), value) for key, value in
                                      options['building_colors'].items()),
                                      separators=(',', ':')).encode()).hexdigest()
    filters = [sorted(keys) if keys is not None else None for keys in (levels, classes, uses)]
    return presentation_path('base', (owner.presentation_geometry, 1, roads, buildings,
                                      bool(snapshot.buildings), filters, color_binding, ROAD_STYLES))


def _scalar_tuple(value):
    if isinstance(value, tuple):
        return tuple(map(_scalar_tuple, value))
    return value.item() if isinstance(value, np.generic) else value


def runtime_base_path(root, snapshot, signature, options):
    if root is None or not snapshot.source_hash or not snapshot.asset_signature:
        return None
    from map_canvas import ROAD_STYLES
    roads, buildings, levels, classes, uses, _ = signature[5:]
    filters = [sorted(keys) if keys is not None else None for keys in (levels, classes, uses)]
    selected = [building.id for building in snapshot.buildings]
    colors = sorted((str(key), value) for key, value in options['building_colors'].items())
    binding = (snapshot.source_hash, snapshot.asset_signature, snapshot.schema_version, roads, buildings,
               filters, selected, colors, ROAD_STYLES)
    key = sha256(json.dumps([1, 'native-base', binding], separators=(',', ':')).encode()).hexdigest()
    return root / f'base-{key}.sqlite'


def cache_runtime_base(path, scene, cancelled):
    if sum(getattr(scene, field).nbytes for field in ('materials', 'indices', 'vertices')) > 352 * 1024**2:
        return
    try:
        from map_vector import _check
        write_base(path, scene, lambda: _check(cancelled))
        from re import fullmatch
        recent=[]
        for item in path.parent.glob('base-*.sqlite'):
            if item != path and fullmatch(r'base-[a-f0-9]{64}\.sqlite', item.name):
                stat=item.stat()
                recent.append((stat.st_mtime_ns,item,stat.st_size))
        size=path.stat().st_size
        for index, (_, item, length) in enumerate(sorted(recent,reverse=True)):
            if index>=3 or size+length>768*1024**2:
                item.unlink(missing_ok=True)
            else:size+=length
    except (*_ERRORS, InterruptedError):
        pass  # Rendering remains available when the optional cache is busy.


def touch_runtime_base(path):
    try:os.utime(path, None)
    except OSError:pass


def write_base(path, scene, check):
    from map_gpu_geometry import GpuCommand
    names = tuple(field.name for field in fields(GpuCommand))

    def records():
        yield 'key', path.stem.encode()
        rows = tuple(_scalar_tuple(tuple(getattr(command, name) for name in names)) for command in scene.commands)
        yield 'commands', pickle.dumps(rows, protocol=5)
        for name, dtype in (('materials', '<f4'), ('indices', '<u4'), ('vertices', '<f4')):
            yield name, np.asarray(getattr(scene, name), dtype=dtype).tobytes()

    write_records(path, records(), check)


def read_base(path, cancelled):
    if path is None:
        return None
    from map_gpu_geometry import GpuCommand, GpuScene
    from map_gpu_visibility import SceneVisibility
    from map_vector import _check
    try:
        with open_records(path) as connection:
            if read_record(connection, 'key') != path.stem.encode():
                return None
            rows = _GeometryUnpickler(read_record(connection, 'commands'), geometry=False).load()
            commands = tuple(GpuCommand(*row) for row in rows)
            _check(cancelled)
            materials = np.frombuffer(read_record(connection, 'materials'), dtype='<f4').reshape(-1, 40)
            _check(cancelled)
            indices = np.frombuffer(read_record(connection, 'indices'), dtype='<u4')
            _check(cancelled)
            vertices = np.frombuffer(read_record(connection, 'vertices'), dtype='<f4').reshape(-1, 16)
        _check(cancelled)
        if len(indices) and (indices.max() >= len(vertices) or not len(materials)):
            return None
        for command in commands:
            if (command.mode not in ('triangles', 'winding') or command.start < 0 or command.count < 0
                    or command.start + command.count > len(indices) or command.cover_start < 0
                    or command.cover_count < 0 or command.cover_start + command.cover_count > len(indices)):
                return None
        visibility = SceneVisibility.build(commands, cancelled)
        return GpuScene(vertices, materials, commands, indices, visibility)
    except InterruptedError:
        raise
    except (*_ERRORS, AttributeError, IndexError, TypeError):
        return None
