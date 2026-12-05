"""Hardware grouping and an opt-in, calibrated dual-arm policy contract.

Native capabilities remain authoritative. No implicit frame, TCP, gripper or
joint-count conversion is permitted. One group command becomes one native batch.
"""
from copy import deepcopy
import math
import time

from jsonschema import Draft202012Validator, ValidationError

from ...contracts import declare, digest
from ...model import ActionFailed, capability_key, dictionary, struct
from ...protocol import rap_pb2 as pb
from .pose import compose, inverse, pose, errors, matrix
from .arm_frames import native_frame, tcp_frame

from .policy import PLATFORMS, load_policy

SIDES = ('left', 'right')


def obj(properties=None, required=None):
    properties = properties or {}
    return dict(type='object', properties=properties,
                required=list(properties) if required is None else required, additionalProperties=False)


POSE = dict(type='array', items={'type':'number'}, minItems=7, maxItems=7)
TEXT = {'type':'string', 'minLength':1}
MATRIX = {'type':'array','minItems':4,'maxItems':4,'items':{'type':'array','minItems':4,'maxItems':4,'items':{'type':'number'}}}
GRIPPER = obj({k:{'type':'number'} for k in
               ('command_closed', 'command_open', 'state_closed', 'state_open')})
ARM_CONFIG = obj({'native_signature':TEXT, 'task_from_native':POSE, 'reported_to_tcp':POSE,
                  'gripper':GRIPPER}, ['native_signature','task_from_native','reported_to_tcp'])
CONFIG_SCHEMA = obj({'version':{'const':1}, 'platform':{'enum':list(PLATFORMS)},
    'task_frame':TEXT, 'calibration_id':TEXT, 'arms':obj({s:ARM_CONFIG for s in SIDES}),
    'execution':{'type':'object'},
    'frames':{'type':'array','items':obj({'name':TEXT,'parent':TEXT,'owner':TEXT,'pose':POSE})}},
    ['version','platform','task_frame','calibration_id','arms','execution'])
EXECUTION_SCHEMAS = {platform: load_policy(platform).execution_schema for platform in PLATFORMS}


# The arm-group form lives in a dependency-free module so description builders can
# use it without pulling this policy module's jsonschema requirement.
from .device_forms import ARM_GROUP_SEMANTICS, group_devices  # noqa: F401


def members(platform):
    """Side -> published arm entity ID used by the calibrated-policy wrapper."""
    load_policy(platform)
    return {side: f'arm{index}' for index, side in enumerate(SIDES, 1)}


def validate_input(schema, value):
    try:
        Draft202012Validator(schema).validate(value)
    except ValidationError as exc:
        raise ValueError(exc.message) from exc


def native_signature(adapter, platform, side):
    owner = members(platform)[side]
    name = load_policy(platform).motion_name
    caps = {capability_key(c): c for c in adapter.capabilities}
    return digest({n:dictionary(caps[owner+'.'+n].definition) for n in ('state', name)})


def config_template(adapter, platform):
    """An intentionally non-executable template: never guess real calibration."""
    return dict(version=1, platform=platform, task_frame='workcell', calibration_id='',
        arms={s:dict(native_signature=native_signature(adapter, platform, s),
                     task_from_native=None, reported_to_tcp=None) for s in SIDES},
        execution=deepcopy(load_policy(platform).execution_template))


class ArmGroup:
    """Adapter composition; cancellation/recording still belong to the native executor."""
    def __init__(self, native, platform, config=None):
        if platform not in PLATFORMS:
            raise ValueError('unsupported arm policy platform')
        self.native, self.platform = native, platform
        self.policy = load_policy(platform)
        self.devices = deepcopy(native.devices)
        group_devices(self.devices)
        self.members = members(platform)
        self.capabilities = deepcopy(native.capabilities)
        self.native_caps = {capability_key(c):c for c in native.capabilities}
        self.contracts = list(getattr(native, 'contracts', ()))
        self.config = deepcopy(config)
        self.graph = None
        if config is not None:
            Draft202012Validator(CONFIG_SCHEMA).validate(config)
            if config['platform'] != platform:
                raise ValueError('policy calibration platform mismatch')
            Draft202012Validator(EXECUTION_SCHEMAS[platform]).validate(config['execution'])
            for side in SIDES:
                cal = config['arms'][side]
                if cal['native_signature'] != native_signature(native, platform, side):
                    raise ValueError(side+': native pose contract changed; recalibrate policy binding')
                pose(cal['task_from_native']); pose(cal['reported_to_tcp'])
                if 'gripper' in cal:
                    if self.policy.gripper_error:
                        raise ValueError(self.policy.gripper_error)
                    g = cal['gripper']
                    if any(not math.isfinite(v) for v in g.values()) or any(
                            g[p+'_closed'] == g[p+'_open'] for p in ('command','state')):
                        raise ValueError('gripper calibration requires finite distinct endpoints')
        state_dependencies = [pb.TargetRef(instance_id=v,capability='state') for v in self.members.values()]
        self._add('state', 'read', obj(), obj({
            'calibrated':{'type':'boolean'}, 'task_frame':{'type':'string'},
            'arms':obj({s:obj({'target':obj({'instance_id':TEXT,'capability':{'const':'state'}}),
                'native':{'type':'object'}, 'timestamp_unix_ns':TEXT, 'clock_id':TEXT,
                'timestamp_source':TEXT, 'native_frame':{'type':'string'},
                'native_reference_frame':TEXT, 'T_native_reported':MATRIX,
                'reference_frame':TEXT, 'tcp_frame':TEXT, 'T_reference_tcp':MATRIX, 'pose':POSE,
                'gripper':{'type':'number'}},
                ['target','native','timestamp_unix_ns','clock_id','timestamp_source','native_frame','native_reference_frame','T_native_reported']) for s in SIDES}),
            'skew_ms':{'type':'number','minimum':0},
            'freshness':obj({'basis':{'enum':['wall_age','current_step']},
                'validated_at_unix_ns':TEXT, 'episode_id':TEXT,
                'simulation_step':{'type':'integer','minimum':0}},
                ['basis','validated_at_unix_ns'])}), state_dependencies)
        if config is not None:
            goal = obj({'pose':POSE, 'gripper':{'type':'number','minimum':0,'maximum':1}}, ['pose'])
            self._add('move_eef', 'write', obj({'cmd_frame':TEXT, 'arms':obj({s:goal for s in SIDES}),
                'completion':{'enum':['commands_sent','target_reached']} }),
                {'type':'object'}, [*state_dependencies, *[
                    pb.TargetRef(instance_id=v,capability=self.motion_name) for v in self.members.values()]])

    def __getattr__(self, name):
        if name == 'plan':
            native_plan = getattr(self.native, name)  # Preserve absence on non-planning backends.
            return lambda targets, episode: native_plan(self._translate(targets), episode)
        return getattr(self.native, name)

    @property
    def motion_name(self):
        return self.policy.motion_name

    def _add(self, name, access, inputs, outputs, dependencies):
        resources = sorted({r for v in self.members.values()
            for r in self.native_caps[v+'.'+self.motion_name].resources}) if access == 'write' else []
        cap = pb.CapabilityInstance(instance_id='arm', capability=name, verification='untested',
            resources=resources, dependencies_complete=True,
            dependencies=[pb.CapabilityDependency(target=t,reason='Explicit native dual-arm binding') for t in dependencies],
            definition=pb.CapabilityDefinition(profile=f'rap://draft/arm-group/{name.replace("_", "-")}/v3',
                summary='Dual-arm policy '+name, access=access, kind='action' if access=='write' else 'state',
                input=struct(inputs), output=struct(outputs), semantics=struct({
                    'binding':{'members':self.members, 'calibration':self.config},
                    'pose_format':'xyz_xyzw',
                    'cmd_frame':'required reference frame name from Describe.frames; target TCPs are declared in binding.spatial.tcp_frames',
                    'transform_convention':'T_A_B maps B coordinates into A; row-major 4x4, column vectors, metres',
                    'frame_resolution':'resolve once at batch execution start; moving TCP/camera frames are frozen for this batch; not historical image coordinates or continuous tracking', 'position_unit':'m', 'angle_unit':'rad',
                    'max_rate_hz':20, 'pausable':False,
                    'completion':'commands_sent does not imply convergence; target_reached checks both measured TCPs within 0.01 m and 0.1 rad after native execution, no retries',
                    'gripper':'optional calibrated opening fraction: 0 closed, 1 open; not width, force or grasp success',
                    'timing':'one native batch using deployment execution parameters; no common servo-rate guarantee',
                    'state_freshness':'capture age <= 500 ms, or live native validation of a current step-driven episode/step; common source clock; inter-arm skew <= 100 ms',
                    'timestamps':'nested arm timestamps always retain original capture times; current_step Sample timestamp is validation time with timestamp_source=step_validated; max_age_ms then bounds validation age, not capture age',
                    'cancel':'cancel the original Write; native stop and cleanup must finish',
                    'joint_policy':'native joint vectors are not portable across kinematics'})))
        body = declare(cap, {'binding':({'type':'object'}, ['/semantics/binding'])})
        self.contracts.append(body)
        self.capabilities.append(cap)

    def describe_structure(self, model):
        from .arm_frames import install
        install(self, model)

    def _freshness(self, samples):
        stamps = [s.timestamp_unix_ns for s in samples]
        now = time.time_ns()
        if (not samples or any(not s.clock_id or not s.timestamp_source for s in samples) or
                len({s.clock_id for s in samples}) != 1 or
                any(stamp<=0 or stamp>now for stamp in stamps) or max(stamps)-min(stamps)>100_000_000):
            raise ValueError('transform requires comparable fresh timestamps with <= 100 ms skew')
        value = {'basis':'wall_age','validated_at_unix_ns':str(now)}
        if any(now-stamp>500_000_000 for stamp in stamps):
            validator = getattr(self.native,'current_state_snapshot',None)
            if validator is None:raise ValueError('transform source is stale')
            value.update(validator(samples),basis='current_step')
        return value

    def _command_in_task_frame(self, targets):
        if not any(t['instance_id']=='arm' for t in targets):return targets,None
        if len(targets)!=1 or targets[0]['capability']!='move_eef' or self.config is None:
            raise ValueError('arm.move_eef requires calibration and cannot mix with native targets')
        action = targets[0]['action']
        cap = next(c for c in self.capabilities if c.instance_id=='arm' and c.capability=='move_eef')
        validate_input(dictionary(cap.definition.input),action)
        task,cmd = self.config['task_frame'],action['cmd_frame']
        if cmd == task:
            transform = [0,0,0,0,0,0,1]
            resolution = dict(parent_frame=task,child_frame=cmd,matrix=matrix(transform),freshness={'basis':'fixed'},sources=[])
        else:
            if self.graph is None:raise ValueError('coordinate graph must be registered before resolving command frames')
            transform,resolution = self.graph.resolve(task,cmd,self.read,self._freshness)
        resolved = deepcopy(targets)
        resolved[0]['action']['cmd_frame'] = task
        for goal in resolved[0]['action']['arms'].values():
            goal['pose'] = compose(transform,pose(goal['pose']))
        return resolved,resolution

    def _convert_pose(self, side, value, *, to_native=False):
        cal = self.config['arms'][side]
        a, b = cal['task_from_native'], cal['reported_to_tcp']
        return (compose(compose(inverse(a), value), inverse(b)) if to_native
                else compose(compose(a, value), b))

    def _translate(self, targets):
        targets, _ = self._command_in_task_frame(targets)
        return self._translate_resolved(targets)

    def _translate_resolved(self, targets):
        if not any(t['instance_id']=='arm' for t in targets):
            return targets
        if len(targets)!=1 or targets[0]['capability']!='move_eef' or self.config is None:
            raise ValueError('arm.move_eef requires calibration and cannot mix with native targets')
        action = targets[0]['action']
        result = []
        for side, owner in self.members.items():
            goal = action['arms'][side]
            value = self._convert_pose(side, pose(goal['pose']), to_native=True)
            gripper = None
            if 'gripper' in goal:
                cal = self.config['arms'][side].get('gripper')
                if cal is None:
                    raise ValueError(side+': no gripper calibration/writer; refusing entire batch')
                gripper = cal['command_closed'] + goal['gripper']*(cal['command_open']-cal['command_closed'])
            options = deepcopy(self.config['execution'])
            options = self.policy.encode(value, gripper, action['completion'], options)
            native_cap = self.native_caps[owner+'.'+self.motion_name]
            validate_input(dictionary(native_cap.definition.input), options)
            result.append(dict(instance_id=owner,capability=self.motion_name,action=options))
        return result

    def validate(self, targets):
        self.native.validate(self._translate(targets))

    def execute(self, targets, context):
        context.checkpoint()
        resolved, resolution = self._command_in_task_frame(targets)
        translated = self._translate_resolved(resolved)
        self.native.validate(translated)
        context.checkpoint()
        result = self.native.execute(translated, context)
        if targets[0]['instance_id'] != 'arm':
            return result
        context.checkpoint()
        completion = targets[0]['action']['completion']
        output = {'completion':completion, 'native_result':result, 'cmd_frame':targets[0]['action']['cmd_frame'],
                  'reference_frame':self.config['task_frame'], 'frame_resolution':resolution,
                  'resolved_goals':resolved[0]['action']['arms']}
        # Preserve Runtime's existing stream lifecycle and per-batch counters.
        for key in ('stream_end_reason','executed_steps','first_command_unix_ms','last_command_unix_ms'):
            if key in result:
                output[key] = result[key]
        if completion == 'target_reached':
            try:
                observed = dictionary(self.read([pb.TargetRef(instance_id='arm',capability='state')])[0].values)
                checks = {}
                for side in SIDES:
                    goal = resolved[0]['action']['arms'][side]
                    p, r = errors(observed['arms'][side]['pose'], goal['pose'])
                    checks[side] = dict(position_error_m=p, rotation_error_rad=r, reached=p<=.01 and r<=.1)
                output.update(feedback=observed, errors=checks)
                if not all(c['reached'] for c in checks.values()):
                    raise ValueError('one or both TCPs did not reach the requested target')
            except Exception as exc:
                output.update(completion='not_reached', failed_stage='completion')
                raise ActionFailed(str(exc), output) from exc
        return output

    def read(self, targets):
        if not any(t.instance_id=='arm' for t in targets):
            return self.native.read(targets)
        expanded = {}
        for t in targets:
            if t.instance_id=='arm' and t.capability!='state':
                raise ValueError('unknown arm read capability')
            for leaf in ([pb.TargetRef(instance_id=v,capability='state') for v in self.members.values()]
                         if t.instance_id=='arm' else [t]):
                expanded[capability_key(leaf)] = leaf
        samples = {capability_key(s.target):s for s in self.native.read(list(expanded.values()))}
        # The native adapter may echo either the published entity ID or the
        # legacy side token on the returned sample; accept both during migration.
        leaves = {}
        for side, entity in self.members.items():
            sample = samples.get(entity + '.state')
            if sample is None:
                sample = samples[side + '.state']
            leaves[side] = sample
        stamps = [s.timestamp_unix_ns for s in leaves.values()]
        now = time.time_ns()
        if (any(not s.clock_id or not s.timestamp_source for s in leaves.values()) or
                len({s.clock_id for s in leaves.values()})!=1 or
                any(stamp<=0 or stamp>now for stamp in stamps) or max(stamps)-min(stamps)>100_000_000):
            raise ValueError('arm group requires fresh comparable timestamps with <= 100 ms skew')
        freshness = {'basis':'wall_age', 'validated_at_unix_ns':str(now)}
        if any(now-stamp>500_000_000 for stamp in stamps):
            validator = getattr(self.native, 'current_state_snapshot', None)
            if validator is None:
                raise ValueError('arm group requires fresh source timestamps')
            freshness.update(validator(list(leaves.values())), basis='current_step',
                             validated_at_unix_ns=str(time.time_ns()))
        value = dict(calibrated=self.config is not None, task_frame=self.config['task_frame'] if self.config else '',
                     arms={}, skew_ms=(max(stamps)-min(stamps))/1e6, freshness=freshness)
        for side,s in leaves.items():
            raw = dictionary(s.values)
            entry = dict(target=dictionary(s.target),native=raw,timestamp_unix_ns=str(s.timestamp_unix_ns),
                         clock_id=s.clock_id,timestamp_source=s.timestamp_source,native_frame=s.frame_id,
                         native_reference_frame=native_frame(self.platform,self.members[side]),
                         T_native_reported=matrix(pose(raw['end_pose'])))
            if self.config:
                entry['pose'] = self._convert_pose(side, pose(raw['end_pose']))
                entry.update(reference_frame=self.config['task_frame'],tcp_frame=tcp_frame(side),
                             T_reference_tcp=matrix(entry['pose']))
                cal = self.config['arms'][side].get('gripper')
                if cal:
                    entry['gripper'] = (raw['gripper']-cal['state_closed'])/(cal['state_open']-cal['state_closed'])
            value['arms'][side] = entry
        group = pb.Sample(target=pb.TargetRef(instance_id='arm',capability='state'),values=struct(value),
            timestamp_unix_ns=(int(freshness['validated_at_unix_ns']) if freshness['basis']=='current_step' else min(stamps)),
            clock_id=leaves['left'].clock_id,
            timestamp_source='step_validated' if freshness['basis']=='current_step' else 'computed',
            frame_id=value['task_frame'],encoding='application/json')
        return [group if t.instance_id=='arm' else samples[capability_key(t)] for t in targets]

    def status(self):
        status = dict(self.native.status())
        for c in self.capabilities:
            if c.instance_id!='arm':
                continue
            failures = [capability_key(d.target)+': '+status.get(capability_key(d.target),('unavailable','missing'))[1]
                        for d in c.dependencies if status.get(capability_key(d.target),('unavailable',''))[0]!='available']
            status[capability_key(c)] = ('unavailable','; '.join(failures)) if failures else ('available','')
        return status
