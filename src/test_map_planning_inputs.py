import hashlib
from pathlib import Path
import struct

import pytest

from map_planning_inputs import read_planning_inputs


def test_packaged_kernel_matches_the_declared_modifier_compatibility():
    from app_metadata import MODIFIER_ROUTING_VERSION,MODIFIER_ROUTING_SHA256
    kernel=Path(__file__).resolve().parents[1]/'data'/'Assembly-CSharp.modifier-routing.dll'
    assert MODIFIER_ROUTING_VERSION=='0.3.6'
    assert hashlib.sha256(kernel.read_bytes()).hexdigest()==MODIFIER_ROUTING_SHA256
    from map_planning_inputs import read_routing_interfaces
    assert read_routing_interfaces(kernel)==dict(choice=1,access=4)
    from map_planning_inputs import supports_installed_routing
    assert supports_installed_routing(kernel)


def test_portable_planning_uses_only_packaged_runtime_by_default(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import map_geometry
    import map_planning as planning

    for key in ('CIMSTATS_PLANNING_INPUT_ASSEMBLY', 'CIM2_MODIFIER_ROUTING_ASSEMBLY', 'CIM2_GAME_ROOT'):
        monkeypatch.delenv(key, raising=False)
    installed = tmp_path / 'Steam' / 'CIM2_Data'
    (installed / 'Managed').mkdir(parents=True)
    (installed / 'Managed' / 'Assembly-CSharp.dll').touch()
    monkeypatch.setattr(map_geometry, '_discover_bundles', lambda *_: installed / 'Data' / 'Bundles')
    service = SimpleNamespace(runtime_data=tmp_path / 'data', managed=tmp_path / 'game_runtime' / 'Managed',
                              bundles=None)
    bundled = service.runtime_data / 'Assembly-CSharp.modifier-routing.dll'

    assert planning._planning_input_assembly(service, bundled) == bundled
    assert planning._routing_assembly(service) == bundled
    monkeypatch.setenv('CIM2_GAME_ROOT', str(installed.parent))
    assert planning._planning_input_assembly(service, bundled) == installed / 'Managed' / 'Assembly-CSharp.dll'


@pytest.mark.parametrize('compatible',[False,True])
def test_resolver_only_selects_a_compatible_installed_walk_interface(tmp_path,monkeypatch,compatible):
    from types import SimpleNamespace
    import map_planning as planning
    import map_planning_inputs as inputs
    bundled=tmp_path/'Assembly-CSharp.modifier-routing.dll';bundled.touch()
    installed=tmp_path/'installed.dll';installed.touch()
    service=SimpleNamespace(runtime_data=tmp_path)
    monkeypatch.setattr(planning,'_planning_input_assembly',lambda *_:installed)
    monkeypatch.setattr(inputs,'supports_installed_routing',lambda *_:compatible)
    assert planning._routing_assembly(service)==(installed if compatible else bundled)


GAME_ASSEMBLY = Path(__file__).resolve().parents[1] / 'game_runtime/Managed/Assembly-CSharp.dll'


def test_reads_vanilla_game_planning_inputs():
    assert read_planning_inputs(GAME_ASSEMBLY) == {
        'quality': [3, 6, 2, 10, 7, 9],
        'money': [5, 3, 10, 1, 4, 2],
        'group_penalty': 102400,
        'source_sha256': hashlib.sha256(GAME_ASSEMBLY.read_bytes()).hexdigest(),
    }
    profile=read_planning_inputs(GAME_ASSEMBLY,include_routing_service=True)
    assert profile['routing_service'] is None


def test_reads_enrollment_from_the_same_bytes_as_the_weight_profile():
    kernel=Path(__file__).resolve().parents[1]/'data'/'Assembly-CSharp.modifier-routing.dll'
    profile=read_planning_inputs(kernel,include_routing_service=True)
    assert profile['routing_service']==(True,180,30)
    assert profile['source_sha256']==hashlib.sha256(kernel.read_bytes()).hexdigest()


def test_uses_selected_assembly_weights_and_public_constructor(tmp_path):
    original = GAME_ASSEMBLY.read_bytes()
    quality = struct.pack('<6i', 3, 6, 2, 10, 7, 9)
    # The fixture starts the citizen's public request with mask and penalty
    # constants followed by a static field load for quality. The road requests
    # use a different fourth instruction and still have their original penalty.
    public_request = b'\x02\x16\x20' + struct.pack('<i', 102400) + b'\x7e'
    assert original.count(quality) == 1
    assert original.count(public_request) == 1
    changed = original.replace(quality, struct.pack('<6i', 12, 6, 2, 10, 7, 9))
    changed = changed.replace(public_request, public_request[:3] + struct.pack('<i', 550000) + b'\x7e')
    configured = tmp_path / 'Assembly-CSharp.dll'
    configured.write_bytes(changed)

    inputs = read_planning_inputs(configured)
    assert inputs['quality'] == [12, 6, 2, 10, 7, 9]
    assert inputs['money'] == [5, 3, 10, 1, 4, 2]
    assert inputs['group_penalty'] == 550000
    assert inputs['source_sha256'] == hashlib.sha256(changed).hexdigest()
    assert configured.read_bytes() == changed


def test_rejects_an_unreadable_profile_without_defaults(tmp_path):
    unknown = tmp_path / 'Assembly-CSharp.dll'
    unknown.write_bytes(b'not a game assembly')
    with pytest.raises(ValueError):
        read_planning_inputs(unknown)
