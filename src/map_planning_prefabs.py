"""Building entrance data used by the game's native pedestrian anchors."""
import hashlib,json
from pathlib import Path


CATALOG = 'planning-building-doors.json'


def read_building_doors(bundles):
    import UnityPy
    positions = {}
    for path in sorted(Path(bundles).rglob('*.bundle')):
        environment = UnityPy.load(str(path))
        for obj in environment.objects:
            if obj.type.name != 'MonoBehaviour':
                continue
            values = vars(obj.read())
            identity = values.get('m_id')
            if not isinstance(identity,str) or not identity or 'm_doorPositions' not in values:
                continue
            doors = list(values['m_doorPositions'] or ())
            if identity in positions and positions[identity] != doors:
                raise ValueError(f'Conflicting building entrances: {identity}')
            positions[identity] = doors
    if not positions:
        raise ValueError('Game assets contain no building entrance records')
    return dict(schema=1,positions=positions)


def install_building_doors(runtime,directory):
    payload = (Path(directory)/CATALOG).read_bytes()
    data = json.loads(payload)
    if data.get('schema') != 1:
        raise ValueError('Unsupported building entrance catalogue')
    S = runtime.System
    flags = runtime.FLAGS|S.Reflection.BindingFlags.Static
    store_type = runtime.ASM.GetType('DataStoreManager')
    store = store_type.BaseType.GetField('s_instance',flags).GetValue(None)
    prefabs = store_type.GetField('m_placeableObjects',flags).GetValue(store)
    for prefab in prefabs.Values:
        typ = prefab.GetType()
        field = typ.GetField('m_doorPositions',flags)
        if field is None:
            continue
        identity = str(typ.GetField('m_id',flags).GetValue(prefab))
        values = data['positions'].get(identity)
        if values is None:
            raise ValueError(f'Building entrance data is missing: {identity}')
        if len(values)%3 or any(type(value) is not int for value in values):
            raise ValueError(f'Invalid building entrance coordinates: {identity}')
        field.SetValue(prefab,S.Array[S.Int32](values))
    runtime.planning_building_doors_sha256 = hashlib.sha256(payload).hexdigest()
