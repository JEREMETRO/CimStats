"""Local, source-bound derived records for a prepared analysis presentation."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from functools import lru_cache
import json
import os
from pathlib import Path
import pickle
import sqlite3
import tempfile


# Advance when the source snapshot representation or prepared scene format changes.
_VERSION = 1
_MAX_BYTES = 768 * 1024**2
_ERRORS = (OSError, ValueError, EOFError, OverflowError, sqlite3.Error, pickle.UnpicklingError)
_GEOMETRY_TYPES = frozenset({
    'GroupCount', 'GroupFunctionCount', 'MapLane', 'MapRoad', 'BuildingServiceLines',
    'ServiceTimetable', 'RouteService', 'MapBuilding', 'MapStop', 'MapJunctionConnection',
    'MapJunction', 'RouteDirection', 'MapCorridorSegment', 'MapRoute', 'MapSnapshot',
})


def presentation_root():
    root = os.environ.get('CIMSTATS_PRESENTATION_ROOT')
    return Path(root) / 'map' if root and Path(root).is_absolute() else None


def presentation_path(kind, binding):
    root = presentation_root()
    if root is None:
        return None
    key = sha256(json.dumps([_VERSION, kind, binding], sort_keys=True,
                            separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return root / f'{kind}-{key}.sqlite'


def geometry_path(binding):
    legacy = presentation_path('geometry', binding)
    return legacy.with_name('geometry-v2-' + legacy.name[len('geometry-'):]) if legacy is not None else None


def open_records(path):
    if path is None or not path.is_file() or path.stat().st_size > _MAX_BYTES + 8 * 1024**2:
        raise FileNotFoundError(path)
    connection = sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_BYTES)
    connection.execute('PRAGMA trusted_schema=OFF')
    return closing(connection)


def read_record(connection, name):
    row = connection.execute('SELECT checksum, payload FROM records WHERE name=?', (name,)).fetchone()
    if row is None or not isinstance(row[1], bytes) or sha256(row[1]).digest() != row[0]:
        raise ValueError('Missing or corrupt presentation record')
    return row[1]


def write_records(path, records, check):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=path.stem + '-', suffix='.tmp', dir=path.parent)
    os.close(handle)
    temp = Path(temp)
    try:
        with closing(sqlite3.connect(temp)) as connection:
            connection.execute('PRAGMA journal_mode=OFF')
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_BYTES)
            connection.execute('CREATE TABLE records(name TEXT PRIMARY KEY, checksum BLOB, payload BLOB)')
            total = 0
            for name, payload in records:
                check()
                total += len(payload)
                if total > _MAX_BYTES:
                    raise ValueError('Presentation records exceed storage bound')
                connection.execute('INSERT INTO records VALUES(?,?,?)', (name, sha256(payload).digest(), payload))
            connection.commit()
        check()
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


class _GeometryUnpickler(pickle.Unpickler):
    def __init__(self, payload, *, geometry):
        super().__init__(BytesIO(payload))
        self.geometry = geometry

    def find_class(self, module, name):
        if self.geometry and module == 'map_model' and name in _GEOMETRY_TYPES:
            import map_model
            return getattr(map_model, name)
        raise pickle.UnpicklingError('Unexpected presentation geometry type')

    def persistent_load(self, pid):
        raise pickle.UnpicklingError('Persistent object references are disabled')


@lru_cache(maxsize=len(_GEOMETRY_TYPES))
def _geometry_fields(cls):
    from dataclasses import fields
    return tuple(field.name for field in fields(cls))


class _GeometryPickler(pickle.Pickler):
    """Restore fixed records through their original immutable constructors."""
    def reducer_override(self, value):
        cls = type(value)
        if cls.__module__ == 'map_model' and cls.__name__ in _GEOMETRY_TYPES:
            return cls, tuple(getattr(value, name) for name in _geometry_fields(cls))
        return NotImplemented


def geometry_bytes(value):
    stream = BytesIO()
    _GeometryPickler(stream, protocol=5).dump(value)
    return stream.getvalue()


def read_source_rows(kind, binding):
    path = presentation_path(kind, binding)
    if path is None:
        return None
    candidates = (geometry_path(binding), path) if kind == 'geometry' else (path,)
    for path in candidates:
        try:
            with open_records(path) as connection:
                if read_record(connection, 'key') != path.stem.encode():
                    continue
                payload = read_record(connection, 'rows')
                rows = _GeometryUnpickler(payload, geometry=kind == 'geometry').load()
                if kind == 'geometry':
                    from map_model import MapSnapshot
                    if type(rows) is MapSnapshot and rows.source_hash == binding[0]:
                        from map_geometry import restore_depot_turnarounds
                        return restore_depot_turnarounds(rows)
                elif type(rows) is dict:
                    return rows
        except (*_ERRORS, AttributeError, IndexError, TypeError):
            pass
    return None


def write_source_rows(kind, binding, rows, check):
    path = geometry_path(binding) if kind == 'geometry' else presentation_path(kind, binding)
    if path is None:
        raise ValueError('CIMSTATS_PRESENTATION_ROOT is required for presentation preparation')
    def records():
        yield 'key', path.stem.encode()
        yield 'rows', geometry_bytes(rows) if kind == 'geometry' else pickle.dumps(rows, protocol=5)
    write_records(path, records(), check)
