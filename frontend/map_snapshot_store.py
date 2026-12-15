"""Fast local map snapshots using the shared bounded geometry record codec."""
import os
from pathlib import Path
from re import fullmatch

from map_geometry import SCHEMA_VERSION, _check, _digest, restore_depot_turnarounds, snapshot_asset_signature
from map_model import MapSnapshot
from map_presentation_store import (_ERRORS, _GeometryUnpickler, geometry_bytes,
                                    open_records, read_record, write_records)


_VERSION = 1


def _path(cache, source_hash, asset_signature):
    return Path(cache) / f'typed-{_VERSION}-v{SCHEMA_VERSION}-{source_hash}-{asset_signature}.sqlite'


def _read(path, source_hash, asset_signature, cancelled):
    try:
        with open_records(path) as connection:
            if read_record(connection, 'key') != path.stem.encode():
                return None
            snapshot = _GeometryUnpickler(read_record(connection, 'rows'), geometry=True).load()
        _check(cancelled)
        if (type(snapshot) is MapSnapshot and snapshot.source_hash == source_hash
                and snapshot.asset_signature == asset_signature
                and snapshot.schema_version == SCHEMA_VERSION):
            return restore_depot_turnarounds(snapshot)
    except (*_ERRORS, AttributeError, IndexError, TypeError):
        pass
    return None


def _retain(path):
    try:
        os.utime(path, None)
        others = []
        for item in path.parent.glob('typed-*.sqlite'):
            if item != path and fullmatch(r'typed-\d+-v\d+-[a-f0-9]{64}-[a-f0-9]{64}\.sqlite', item.name):
                others.append((item.stat().st_mtime_ns, item))
        for _, item in sorted(others, reverse=True)[2:]:
            item.unlink(missing_ok=True)
    except OSError:
        pass


def write_snapshot(cache, snapshot, cancelled=None):
    path = _path(cache, snapshot.source_hash, snapshot.asset_signature)
    payload = geometry_bytes(snapshot)
    records = (('key', path.stem.encode()), ('rows', payload))
    write_records(path, records, lambda: _check(cancelled))
    _retain(path)
    return path


def load_snapshot(service, source, cache, cancelled=None):
    """Keep source/asset/schema identity; convert a legacy cache only once."""
    source = Path(source)
    if cache is None or not source.is_file():
        return service.load(source, cancelled, use_disk_cache=True)
    _check(cancelled)
    source_hash = _digest(source, cancelled)
    asset_signature = snapshot_asset_signature(source, service._asset_signature(cancelled))
    path = _path(cache, source_hash, asset_signature)
    snapshot = _read(path, source_hash, asset_signature, cancelled)
    if snapshot is not None:
        _retain(path)
        return snapshot
    snapshot = service.load(source, cancelled, use_disk_cache=True)
    try:
        write_snapshot(cache, snapshot, cancelled)
    except (*_ERRORS, AttributeError, TypeError):
        pass
    return snapshot
