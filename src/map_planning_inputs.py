"""Read resident transit request parameters from a game assembly."""
from __future__ import annotations

import hashlib
from pathlib import Path
import struct

import dnfile
from dncil.cil.body.reader import read_method_body_from_bytes
from dncil.cil.error import MethodBodyFormatError
from pefile import PEFormatError


def _only(items, label):
    results = list(items)
    if len(results) != 1:
        raise ValueError(f'Expected one {label} in the game assembly')
    return results[0]


def _instructions(pe, parent, name):
    method = _only((row.row for row in parent.MethodList if str(row.row.Name) == name), name)
    return read_method_body_from_bytes(pe.get_data(method.Rva)).instructions


def _field_token(owner, name):
    row = _only((row for row in owner.FieldList if str(row.row.Name) == name), name)
    return 0x04000000 | row.row_index


def _int_constant(instruction):
    name = instruction.mnemonic
    if name in ('ldc.i4', 'ldc.i4.s'):
        return int(instruction.operand)
    if name.startswith('ldc.i4.') and name[-1] in '012345678':
        return int(name[-1])
    if name == 'ldc.i4.m1':
        return -1
    return None


def _operand_token(instruction):
    return getattr(instruction.operand, 'value', None)


def _weight_array(pe, initializer, static_field, rvas):
    store = _only((i for i, ins in enumerate(initializer)
                   if ins.mnemonic == 'stsfld' and _operand_token(ins) == static_field),
                  'citizen weight initializer')
    source = initializer[store - 5:store]
    if (len(source) != 5 or _int_constant(source[0]) != 6
            or [ins.mnemonic for ins in source[1:]] != ['newarr', 'dup', 'ldtoken', 'call']):
        raise ValueError('Unsupported citizen weight array initializer')
    values = list(struct.unpack('<6i', pe.get_data(rvas[_operand_token(source[3])], 24)))
    if any(value < 0 for value in values):
        raise ValueError('Negative citizen choice weight in the game assembly')
    return values


def _native_instructions(pe, instructions):
    marker_end = False
    skipping = False
    for instruction in instructions:
        if marker_end:
            if instruction.mnemonic != 'pop':
                raise ValueError('Invalid CitizenData injection marker')
            marker_end = skipping = False
            continue
        if instruction.mnemonic == 'ldstr':
            marker = pe.net.user_strings.get(_operand_token(instruction) & 0xFFFFFF).value
            if marker == 'CIM2_ASYNC_BEGIN' and not skipping:
                skipping = True
            elif marker == 'CIM2_ASYNC_END' and skipping:
                marker_end = True
            elif marker in ('CIM2_ASYNC_BEGIN', 'CIM2_ASYNC_END'):
                raise ValueError('Unmatched CitizenData injection marker')
        if not skipping:
            yield instruction
    if skipping:
        raise ValueError('Unclosed CitizenData injection marker')


def _transit_penalty(citizen, instructions, constructor, quality, money):
    call = _only((i for i, ins in enumerate(instructions)
                  if ins.mnemonic == 'newobj' and _operand_token(ins) == constructor),
                 'resident public transport request')
    args = instructions[call - 15:call]
    if len(args) != 15 or args[0].mnemonic != 'ldarg.0' or _int_constant(args[1]) != 0:
        raise ValueError('Unsupported resident public transport request')
    social_group = _field_token(citizen, 'm_socialGroup')
    for index, weight in ((3, quality), (7, money)):
        field, owner, group, item = args[index:index + 4]
        if (field.mnemonic != 'ldsfld' or _operand_token(field) != weight
                or owner.mnemonic != 'ldarg.0' or group.mnemonic != 'ldfld'
                or _operand_token(group) != social_group or item.mnemonic != 'ldelem.i4'):
            raise ValueError('Unsupported resident public transport request weights')
    penalty = _int_constant(args[2])
    if penalty is None:
        raise ValueError('Resident public transport penalty is not a constant')
    return penalty & 0xFFFFFFFF


def read_planning_inputs(path, *, include_routing_service=False):
    """Read a profile and hash from the same bytes without loading the DLL."""
    data = Path(path).read_bytes()
    pe = None
    try:
        pe = dnfile.dnPE(data=data, clr_lazy_load=True)
        tables = pe.net.mdtables
        citizen = _only((row for row in tables.TypeDef if str(row.TypeName) == 'CitizenData'), 'CitizenData')
        action = _only((row for row in tables.TypeDef if str(row.TypeName) == 'PathFindAction'), 'PathFindAction')
        # The transit constructor takes four UInt32 arguments, two endpoint
        # arrays and the seed. The road constructors have other arities.
        constructor = _only((row for row in action.MethodList if str(row.row.Name) == '.ctor'
                             and row.row.Signature.value.startswith(b'\x20\x07\x01\x09\x09\x09\x09')),
                            'seven-argument public transport constructor')
        quality = _field_token(citizen, 'QualityImportance')
        money = _field_token(citizen, 'MoneyImportance')
        initializer = _instructions(pe, citizen, '.cctor')
        rvas = {0x04000000 | row.Field.row_index: row.Rva for row in tables.FieldRva}
        tick_idle = list(_native_instructions(pe, _instructions(pe, citizen, 'TickIdle')))
        profile = {
            'quality': _weight_array(pe, initializer, quality, rvas),
            'money': _weight_array(pe, initializer, money, rvas),
            'group_penalty': _transit_penalty(citizen, tick_idle, 0x06000000 | constructor.row_index, quality, money),
            'source_sha256': hashlib.sha256(data).hexdigest(),
        }
        if include_routing_service:
            profile['routing_service'] = _routing_service(pe)
        return profile
    except (AttributeError, KeyError, PEFormatError, MethodBodyFormatError, struct.error) as error:
        raise ValueError('Unable to read resident transit inputs from the game assembly') from error
    finally:
        if pe is not None:
            pe.close()


def _routing_service(pe):
    types = pe.net.mdtables.TypeDef
    helper = next((row for row in types if str(row.TypeName) == 'CIM2ArrivalMargin'), None)
    if helper is None:
        return None
    enroll = _only((row for row in helper.MethodList if str(row.row.Name) == 'Enroll'), 'transit enrollment')
    manager = _only((row for row in types if str(row.TypeName) == 'PathManager'), 'PathManager')
    instructions = _instructions(pe, manager, 'AddAction')
    token = 0x06000000 | enroll.row_index
    index = _only((i for i, instruction in enumerate(instructions)
                   if instruction.mnemonic == 'call' and _operand_token(instruction) == token),
                  'transit enrollment call')
    args = instructions[index - 5:index]
    if len(args) != 5 or [arg.mnemonic for arg in args[:2]] != ['ldarg.1', 'ldarg.2']:
        raise ValueError('Unsupported transit enrollment arguments')
    enabled, gap, buffer = (_int_constant(arg) for arg in args[2:])
    if enabled not in (0, 1) or gap is None or not 1 <= gap <= 1440 or buffer is None or not 0 <= buffer <= 1440:
        raise ValueError('Invalid transit service parameters')
    return bool(enabled), gap, buffer


def read_routing_service(path):
    """Read the actual AddAction enrollment literals from the assembly."""
    pe = None
    try:
        pe = dnfile.dnPE(data=Path(path).read_bytes(), clr_lazy_load=True)
        return _routing_service(pe)
    except (AttributeError, KeyError, PEFormatError, MethodBodyFormatError, struct.error) as error:
        raise ValueError('Unable to read transit service configuration') from error
    finally:
        if pe is not None:
            pe.close()


def _routing_interfaces(path, *, require_access_contract=False):
    """Identify installed APIs once, without executing the game assembly."""
    pe = None
    try:
        pe = dnfile.dnPE(data=Path(path).read_bytes(), clr_lazy_load=True)
        helper = next((row for row in pe.net.mdtables.TypeDef
                       if str(row.TypeName) == 'CIM2ArrivalMargin'), None)
        versions={'choice':0,'access':0}
        if helper is None:
            return versions
        names={str(row.row.Name) for row in helper.MethodList}
        for key,name in (('choice','RoutingChoiceVersion'),('access','RoutingAccessTimingVersion')):
            if name not in names:
                continue
            code=[instruction for instruction in _instructions(pe,helper,name) if instruction.mnemonic!='nop']
            if len(code)!=2 or code[1].mnemonic!='ret' or (version:=_int_constant(code[0])) is None:
                raise ValueError('Unsupported routing version getter')
            versions[key]=version
        if require_access_contract:
            from map_planning_access_v3 import ACCESS_VERSIONS, OfflineAccessTiming
            version=versions['access']
            if versions['choice']!=1 or version not in ACCESS_VERSIONS:
                return False
            if not {'InspectTimedChoices',f'InspectTimedChoicesV{version}',f'ScoreTimedPathV{version}',
                    'RoutingWalkTimingVersion','RoutingCandidatePercent','RoutingOptimizationEnabled',
                    'TimedPathContains'}.issubset(names):
                return False
            walk=next((row for row in pe.net.mdtables.TypeDef if str(row.TypeName)=='CIM2WalkTiming'),None)
            if walk is None:
                return False
            walk_names={str(row.row.Name) for row in walk.MethodList}
            required=set(OfflineAccessTiming.WALK_METHODS)
            required.update(('BeginOfflineWalkTiming','StepOfflineWalkTiming','EndOfflineWalkTiming','InspectStatus'))
            if version==4:
                required.add('GetAccessSegmentV4')
            return required.issubset(walk_names)
        return versions
    finally:
        if pe is not None:
            pe.close()


def read_routing_interfaces(path):
    return _routing_interfaces(path)


def supports_installed_routing(path):
    return _routing_interfaces(path,require_access_contract=True) is True


def read_choice_interface(path):
    return read_routing_interfaces(path)['choice']
