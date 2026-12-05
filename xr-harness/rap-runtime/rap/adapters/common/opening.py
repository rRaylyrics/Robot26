"""Versioned physical opening interface over explicit backend-owned mappings.

This composition changes the public contract, never the native SDK. Deployment
must opt in and clients must re-Describe; existing native contracts stay intact.
"""
from copy import deepcopy
from dataclasses import asdict, dataclass
import math

from ...contracts import declare
from ...model import dictionary, struct

OPENING = {'type': 'number', 'minimum': 0, 'maximum': 1}
SEMANTICS = 'opening; 0=closed, maximum=open'


@dataclass(frozen=True)
class OpeningMap:
    state_closed: float
    state_open: float
    command_closed: float
    command_open: float
    source: str
    # A native actuator can have a closing preload outside its physical travel.
    # Exactly closed retains that preload; positive openings use physical travel.
    closing_preload: float | None = None
    tool_type: str = 'unknown'

    def __post_init__(self):
        numbers = [self.state_closed, self.state_open, self.command_closed, self.command_open]
        if self.closing_preload is not None:
            numbers.append(self.closing_preload)
        if (not self.source or any(not math.isfinite(v) for v in numbers)
                or self.state_closed == self.state_open or self.command_closed == self.command_open):
            raise ValueError('opening requires finite calibrated endpoints and their source')

    def command(self, value):
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError('opening command must be finite and in [0,1]')
        if value == 0 and self.closing_preload is not None:
            return self.closing_preload
        return self.command_closed + value * (self.command_open - self.command_closed)

    def state(self, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError('opening feedback must be finite')
        fraction = (value - self.state_closed) / (self.state_open - self.state_closed)
        # Measured overshoot is retained explicitly, rather than passed as a new
        # physical endpoint or fed back as an out-of-contract model command.
        return min(1., max(0., fraction)), fraction


def _parameter_paths(value, path=''):
    result = {}
    if isinstance(value, dict):
        if set(value) == {'$parameter'}:
            return {value['$parameter']: [path]}
        children = value.items()
    elif isinstance(value, list):
        children = enumerate(value)
    else:
        return result
    for key, child in children:
        pointer = str(key).replace('~', '~0').replace('/', '~1')
        for name, paths in _parameter_paths(child, path + '/' + pointer).items():
            result.setdefault(name, []).extend(paths)
    return result


class OpeningAdapter:
    """Retain native batching, RTC, owner threads, clocks and completion rules."""
    def __init__(self, native, mappings, arm_order):
        self.native = native
        self.mappings = dict(mappings)  # instance -> OpeningMap, supplied by backend
        self.arm_order = list(arm_order)
        self.capabilities = deepcopy(native.capabilities)
        self.contracts = list(getattr(native, 'contracts', ()))
        bodies = {b.identity.uri: b for b in self.contracts}
        self.changed = set()
        self.anchor_groups = {}
        for cap in self.capabilities:
            mapping = self.mappings.get(cap.instance_id)
            if mapping is None:
                continue
            inputs, outputs = dictionary(cap.definition.input), dictionary(cap.definition.output)
            props = inputs.get('properties', {})
            field = 'gripper' if 'gripper' in outputs.get('properties', {}) else 'position'
            state = cap.capability == 'state' and field in outputs.get('properties', {})
            motion = cap.capability in ('move_eef', 'move_joints', 'follow_trajectory', 'set_gripper_position')
            if not state and not motion:
                continue
            if state:
                outputs['properties'][field] = deepcopy(OPENING)
                outputs['properties']['opening_feedback'] = {'type': 'object', 'properties': {
                    'native_value': {'type': 'number'}, 'unbounded_fraction': {'type': 'number'},
                    'limited': {'type': 'boolean'}}, 'required': ['native_value', 'unbounded_fraction', 'limited']}
            else:
                for key in ('gripper', 'position'):
                    if key in props:
                        props[key] = deepcopy(OPENING)
                if 'steps' in props and cap.capability == 'follow_trajectory':
                    row = props['steps']['items']
                    fields = row.setdefault('prefixItems', [deepcopy(row.get('items', {'type': 'number'})) for _ in range(7)])
                    fields[6] = {'anyOf': [deepcopy(OPENING), {'type': 'null'}]} if native_nulls(row) else deepcopy(OPENING)
                # Rich native feedback remains explicitly native. It must not
                # masquerade as the new normalized state interface.
                if 'feedback' in outputs.get('properties', {}):
                    outputs['properties']['native_feedback'] = outputs['properties'].pop('feedback')
                    outputs['required'] = ['native_feedback' if k == 'feedback' else k for k in outputs.get('required', [])]
            old_uri = cap.definition.profile
            source_body = bodies.get(old_uri)
            parameters = {}
            if source_body:
                schemas = dictionary(source_body.parameters_schema).get('properties', {})
                parameters = {key: (schemas[key], paths) for key, paths in _parameter_paths(dictionary(source_body.template)).items()}
                # Endpoint/unit/range parameters now have fixed standard meanings.
                parameters = {key: pair for key, pair in parameters.items()
                              if not any(p.startswith('/semantics/gripper_') for p in pair[1])}
            cap.definition.profile = old_uri + '/opening/v1'
            cap.definition.input.CopyFrom(struct(inputs))
            cap.definition.output.CopyFrom(struct(outputs))
            semantics = dictionary(cap.definition.semantics)
            self.anchor_groups[cap.instance_id, cap.capability] = semantics.get('target_groups', [self.arm_order])
            semantics.update(gripper_unit='normalized_0_1', gripper_range=[0, 1],
                gripper_closed=0, gripper_open=1, gripper_semantics=SEMANTICS,
                gripper_normalization='physical opening fraction; 0 closed, 1 open',
                gripper_out_of_range='reject command; retain unbounded measured fraction in opening_feedback',
                gripper_feedback='Read gripper/position is calibrated opening; native command, effort and grasp success are distinct',
                opening_mapping={**asdict(mapping), 'native_contract': old_uri,
                                 'feedback': 'clamped physical travel fraction; unbounded value retained in opening_feedback',
                                 'meaning': 'calibrated opening coordinate; not jaw width, effort, contact or grasp success'},
                native_feedback='native units and native completion evidence; use Read state for normalized measured opening')
            if state:
                semantics.update(vla_gripper_field=field, vla_gripper_normalization='physical_opening')
            if cap.capability == 'set_gripper_position':
                semantics['position_unit'] = 'normalized_0_1'
            cap.definition.semantics.CopyFrom(struct(semantics))
            parameters['opening_mapping'] = ({'type': 'object'}, ['/semantics/opening_mapping'])
            cap.ClearField('contract')
            cap.ClearField('parameters')
            self.contracts.append(declare(cap, parameters))
            self.changed.add((cap.instance_id, cap.capability))

    def __getattr__(self, name):
        if name == 'plan':
            plan = getattr(self.native, name)
            return lambda targets, episode: plan(self._translate(targets), episode)
        return getattr(self.native, name)

    def _translate(self, targets):
        result = deepcopy(targets)
        for target in result:
            if (target['instance_id'], target['capability']) not in self.changed:
                continue
            mapping = self.mappings[target['instance_id']]
            action = target['action']
            for field in ('gripper', 'position'):
                if field in action:
                    action[field] = mapping.command(action[field])
            if target['capability'] == 'follow_trajectory':
                for row in action.get('steps', []):
                    row[6] = mapping.command(row[6])
                anchor = action.get('anchor')
                if anchor:
                    if len(anchor) == 7:
                        anchor[6] = mapping.command(anchor[6])
                    elif len(anchor) == 7 * len(self.arm_order):
                        groups = [g for g in self.anchor_groups[target['instance_id'], target['capability']]
                                  if target['instance_id'] in g and len(g) * 7 == len(anchor)]
                        if len(groups) != 1:
                            raise ValueError('opening anchor arm group is ambiguous')
                        for index, arm in enumerate(groups[0]):
                            anchor[index * 7 + 6] = self.mappings[arm].command(anchor[index * 7 + 6])
                    else:
                        raise ValueError('opening anchor does not match the declared arm group')
        return result

    def validate(self, targets):
        return self.native.validate(self._translate(targets))

    def execute(self, targets, context):
        result = self.native.execute(self._translate(targets), context)
        if isinstance(result, dict) and 'feedback' in result:
            result = {**result, 'native_feedback': result['feedback']}
            del result['feedback']
        return result

    def read(self, targets):
        samples = self.native.read(targets)
        for sample in samples:
            key = sample.target.instance_id, sample.target.capability
            if key not in self.changed or sample.WhichOneof('payload') != 'values' or key[1] != 'state':
                continue
            value = dictionary(sample.values)
            field = 'gripper' if 'gripper' in value else 'position'
            raw = value[field]
            value[field], unbounded = self.mappings[key[0]].state(raw)
            value['opening_feedback'] = dict(native_value=raw, unbounded_fraction=unbounded,
                                              limited=not 0 <= unbounded <= 1)
            sample.values.CopyFrom(struct(value))
        return samples


def native_nulls(row):
    return any('null' in str(item) for item in row.get('prefixItems', []))
