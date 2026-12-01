"""Writable job storage is separate from immutable release packages."""
import os
from pathlib import Path
from re import fullmatch


def jobs_directory(app_dir: Path) -> Path:
    app_dir = app_dir.resolve()
    for parent in (app_dir, *app_dir.parents):
        marker = parent / '.savestats-workspace'
        if marker.is_file() and marker.read_text(encoding='utf-8').strip() == 'CIM2_SaveStats':
            return parent / 'jobs'
    local = Path(os.environ.get('LOCALAPPDATA', str(Path.home() / 'AppData/Local')))
    return local / 'CIM2_SaveStats' / 'jobs'


def map_cache_directory(jobs: Path) -> Path:
    configured = os.environ.get('CIMSTATS_MAP_CACHE_ROOT')
    return (Path(configured) if configured else jobs / 'map-cache') / 'map-snapshots'


def retain_map_snapshots(cache, snapshot):
    if cache is None or Path(cache).name != 'map-snapshots' or not snapshot.source_hash:
        return
    cache = Path(cache)
    target = cache / f'{snapshot.source_hash}-{snapshot.asset_signature}-v{snapshot.schema_version}.json.gz'
    try:
        os.utime(target, None)
        candidates = []
        for path in cache.glob('*.json.gz'):
            if path != target and fullmatch(r'[a-f0-9]{64}-[a-f0-9]{64}-v\d+\.json\.gz', path.name):
                try:
                    candidates.append((path.stat().st_mtime_ns, path))
                except OSError:
                    continue
        for _, path in sorted(candidates, reverse=True)[2:]:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass  # A usable map should survive a busy or read-only cache.


def application_version(bundle: Path) -> str:
    return (bundle / 'VERSION').read_text(encoding='utf-8').strip()
