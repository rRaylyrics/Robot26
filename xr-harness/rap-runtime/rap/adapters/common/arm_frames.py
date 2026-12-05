"""Publish the policy calibration as explicit static/dynamic coordinate edges."""
from ...contracts import declare
from ...model import dictionary, struct, capability_key
from ...protocol import rap_pb2 as pb
from ...spatial import TransformGraph, name, IDENTITY
from .pose import matrix, from_matrix, errors


def native_frame(platform, owner):
    from .policy import load_policy
    return load_policy(platform).native_frame(owner)


def tcp_frame(side):
    return 'arm.'+side+'.tcp'


def install(adapter, model):
    native = getattr(adapter.native,'describe_structure',None)
    if native:native(model)
    frames = {name(f.identity):f.identity for f in model.frames}
    def frame(key, owner, convention):
        if key not in frames:frames[key] = model.frame(key,owner,convention)
        return frames[key]
    def fixed(parent,child,value):
        if parent == child:
            if any(e>1e-8 for e in errors(value,IDENTITY)):
                raise ValueError('same frame cannot have a nonidentity calibration')
            return
        candidate = pb.TransformSource(parent_frame=frames[parent],child_frame=frames[child],fixed=struct({'matrix':matrix(value)}))
        for existing in model.transforms:
            if existing.parent_frame == candidate.parent_frame and existing.child_frame == candidate.child_frame:
                if not existing.HasField('fixed') or any(e>1e-8 for e in errors(from_matrix(dictionary(existing.fixed)['matrix']),value)):
                    raise ValueError('conflicting calibration for '+child)
                return
        model.transforms.append(candidate)
    config = adapter.config
    if config:
        task = config['task_frame']
        frame(task,'environment' if 'environment' in model.devices else 'robot','calibrated task reference; right handed')
    for side,owner in adapter.members.items():
        reference = native_frame(adapter.platform,owner)
        reported = 'arm.'+side+'.reported'
        frame(reference,owner,'native reported-pose reference axes; see native capability contract')
        frame(reported,owner,'native reported orientation; not necessarily a physical tool frame')
        model.transforms.append(pb.TransformSource(parent_frame=frames[reference],child_frame=frames[reported],
            dynamic=pb.DynamicTransform(capability=model.capabilities['arm.state'].identity,
                field='arms.'+side+'.T_native_reported')))
        if config:
            frame(tcp_frame(side),owner,'calibrated controlled TCP; XYZ/XYZW, metres')
            cal = config['arms'][side]
            fixed(task,reference,cal['task_from_native'])
            fixed(reported,tcp_frame(side),cal['reported_to_tcp'])
    # Extra installation calibrations are explicit; never invent unknown camera
    # mounts, a global world origin or an identity connection across robots.
    for extra in (config or {}).get('frames',[]):
        if extra['name'] in frames:raise ValueError('extra calibration frame already exists')
        frame(extra['name'],extra['owner'],'operator-calibrated frame; right handed')
    for extra in (config or {}).get('frames',[]):
        if extra['parent'] not in frames:raise ValueError('extra frame has unknown parent')
        fixed(extra['parent'],extra['name'],extra['pose'])
    adapter.graph = TransformGraph(model)
    for cap in model.capabilities.values():
        if cap.instance_id != 'arm':continue
        binding = dictionary(cap.definition.semantics)['binding']
        binding['spatial'] = dict(frames=[dictionary(f) for f in model.frames],
            transforms=[dictionary(t) for t in model.transforms],
            cmd_frames=adapter.graph.connected(config['task_frame']) if config else [],
            tcp_frames={s:tcp_frame(s) for s in adapter.members} if config else {})
        cap.definition.semantics.fields['binding'].struct_value.CopyFrom(struct(binding))
        declare(cap,{'binding':({'type':'object'},['/semantics/binding'])})
        model.catalogue.validate(cap)
        if cap.capability == 'move_eef':
            dependencies = {capability_key(d.target) for d in cap.dependencies}
            for edge in model.transforms:
                if edge.HasField('dynamic'):
                    ref = edge.dynamic.capability
                    target = adapter.graph.targets[ref.scope,ref.local_id]
                    if capability_key(target) not in dependencies:
                        cap.dependencies.add(target=target,reason='Command frame transform source')
                        dependencies.add(capability_key(target))
