"""Saved-rule walking and native road-length based driving times."""
import json
from pathlib import Path

from line_duration import frame_duration_from_time_speed, vehicle_duration_ticks


def install_vehicle_catalog(runtime, runtime_data):
    S, assembly, flags = runtime.System, runtime.ASM, runtime.FLAGS | runtime.System.Reflection.BindingFlags.Static
    store_type = assembly.GetType('DataStoreManager')
    store = store_type.BaseType.GetField('s_instance', flags).GetValue(None)
    field = store_type.GetField('m_vehicles', flags)
    vehicles = S.Activator.CreateInstance(field.FieldType)
    metadata = json.loads((Path(runtime_data) / 'planning-private-vehicles.json').read_text(encoding='utf-8'))
    vehicle_type = assembly.GetType('VehicleObject')
    new = S.Runtime.Serialization.FormatterServices.GetUninitializedObject
    for identity, row in metadata['vehicles'].items():
        prefab = new(vehicle_type)
        vehicle_type.GetField('m_id', flags).SetValue(prefab, identity)
        for name, value in zip(metadata['fields'][:-1], row[:-1]):
            vehicle_type.GetField('m_' + name, flags).SetValue(prefab, S.Int32(value))
        generated_field = vehicle_type.GetField('m_generatedInfo', flags)
        generated = new(generated_field.FieldType)
        generated_field.FieldType.GetField('m_length', flags).SetValue(generated, S.Int32(row[-1]))
        generated_field.SetValue(prefab, generated)
        vehicles.Add(identity, prefab)
    field.SetValue(store, vehicles)


class PlanningTiming:
    def __init__(self, graph):
        self.g, self.S = graph, graph.S
        self.field, self.put, self.args = graph.field, graph.put, graph._args
        assembly, flags = graph.e.ASM, graph.flags
        self.new = self.S.Runtime.Serialization.FormatterServices.GetUninitializedObject
        rules = self.field(self.field(graph.root, 'm_rulesetManagerData'), 'm_ruleset')
        apply = rules.GetType().GetMethod('ApplyValue', flags)
        time_speed = int(apply.Invoke(rules, self.args(self.S.String('general'), self.S.String('time-speed'))))
        # RulesetData.Apply derives the current frame duration from the saved rule.
        self.frame = frame_duration_from_time_speed(time_speed)
        self.walk_speed = int(apply.Invoke(rules, self.args(self.S.String('general'), self.S.String('citizen-speed'))))
        if self.frame <= 0 or self.walk_speed <= 0:
            raise ValueError('Native planning timing inputs are missing from the save')
        self.put(graph.game, 'm_frameTimeSpan', self.S.Int32(self.frame))
        self.put(graph.game, 'm_citizenSpeed', self.S.Int32(self.walk_speed))
        line_type = assembly.GetType('LineData')
        self.line = self.new(line_type)
        self.line_road_length = line_type.GetMethod('GetRoadLength', flags)
        store_type = assembly.GetType('DataStoreManager')
        store = store_type.BaseType.GetField('s_instance', flags).GetValue(None)
        vehicles = self.field(store, 'm_vehicles')
        city_type = assembly.GetType('CityManager')
        self.city = self.new(city_type)
        lists = self.S.Array.CreateInstance(self.S.Collections.ArrayList, 6)
        for group in range(6):
            values = self.S.Collections.ArrayList()
            for identity in sorted(str(key) for key in vehicles.Keys):
                prefab = vehicles[identity]
                if int(self.field(prefab, 'm_socialClasses')) & (1 << group):
                    values.Add(prefab)
            lists.SetValue(values, group)
        self.put(self.city, 'm_vehiclesBySocialGroup', lists)
        self.get_vehicle = city_type.GetMethod('GetVehicle', flags)
        self.group_type = assembly.GetType('CitizenData+SocialGroup')

    @property
    def walking_model(self):
        return dict(frame_time_span=self.frame, citizen_speed=self.walk_speed)

    def _road_offset(self, road, road_length, endpoint):
        lane, offset = endpoint
        lane_length = int(self.field(self.field(road, 'm_lanes')[lane], 'm_length'))
        if lane_length <= 0:
            raise ValueError('Native private-car endpoint lane length is unavailable')
        return max(0, min(offset, lane_length)) * road_length // lane_length

    def car_ticks(self, path, first, last, group, seed, prefab=None):
        """Adapt the native line timing formula to the private car's route."""
        if prefab is None:
            args = self.args(self.S.Enum.ToObject(self.group_type, self.S.Int32(group)), self.S.UInt64(seed))
            prefab = self.get_vehicle.Invoke(self.city, args)
        if prefab is None or self.frame <= 0 or not path.Length:
            raise ValueError('Native private-car timing inputs are unavailable')
        speed = int(self.field(prefab, 'm_maxSpeed'))
        if speed <= 0:
            raise ValueError('Native private-car speed is unavailable')

        typed_path = self.S.Array.CreateInstance(self.g.road_segment_type, path.Length)
        for index, segment in enumerate(path):
            typed_path.SetValue(segment, index)
        distance = 0
        last_index = path.Length - 1
        for index, segment in enumerate(path):
            effective = int(self.line_road_length.Invoke(self.line, self.args(typed_path, self.S.Int32(index))))
            if index == 0 or index == last_index:
                road = self.field(segment, 'm_road')
                length = int(self.field(road, 'm_length'))
                begin = self._road_offset(road, length, first) if index == 0 else 0
                end = self._road_offset(road, length, last) if index == last_index else length
                driven = max(0, end - begin)
                # Clip the physical distance and keep the native junction adjustment.
                if self.field(self.field(road, 'm_type'), 'm_expressWay'):
                    length >>= 1
                    driven >>= 1
                effective += driven - length
            distance += effective
        return vehicle_duration_ticks(distance, speed, 0, 0, self.frame)


def walk_signal_units(road_count, has_signals):
    # GetRoadLength uses 35m per approach with signals and 20m without.
    # Both cases use 10m when the junction has at most two approaches.
    return (35 - 20) * road_count * 1024 if has_signals and road_count > 2 else 0


def walk_ticks(distance_km, model, *, signal_units=0):
    speed = 512 * model['citizen_speed'] // 100
    raw_distance = max(0, round(distance_km * 1000 * 1024)) + signal_units
    return (raw_distance * 16 * model['frame_time_span'] + speed-1) // speed if speed > 0 else None
