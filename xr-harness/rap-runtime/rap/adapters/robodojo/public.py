"""RoboDojo's explicit contract parameters and asset-derived spatial graph."""
from ...contracts import declare
from ...model import dictionary, struct
from ...protocol import rap_pb2 as pb
from ...conformance.core import suite_for_contract
from .constants import ARMS, CAMERAS, SIDE_OF_ARM


def contracts(capabilities):
    bodies = []
    for cap in capabilities:
        params = {}
        semantics = dictionary(cap.definition.semantics)
        # These fields specialize instances. Units, completion/cancel rules and
        # native execution semantics remain in the shared, pinned contract body.
        for key, schema in {
            'control_dt_s': {'type': 'number', 'exclusiveMinimum': 0},
            'target_frame': {'type': 'string'},
            'tcp_frame': {'type': 'string'}, 'eef_frame': {'type': 'string'},
            'eef_link': {'type': 'string'}, 'tcp_definition': {'type': 'string'},
            'T_eef_tcp': {'type': 'array'}, 'tcp_geometry': {'type': 'object'},
            'jaw_opening': {'type': 'object'}, 'calibration': {'type': 'object'},
            # Per-instance identity attributes, never shared body constants.
            'side': {'enum': ['left', 'right']}, 'mount': {'type': 'string'},
            'view': {'type': 'string'},
            'role': {'type': 'array', 'items': {'type': 'string'}},
        }.items():
            if key in semantics:
                params[key] = (schema, ['/semantics/' + key])
        if cap.capability == 'move_joints':
            params['joint_count'] = ({'type': 'integer', 'minimum': 1}, [
                '/input/properties/joint_positions/minItems', '/input/properties/joint_positions/maxItems'])
        bodies.append(declare(cap, params, suite=suite_for_contract(cap.definition.profile)))
    return bodies


def structure(adapter, model):
    if 'environment' not in model.devices:
        return  # No environment owner was registered by this embedding.
    frames = {'environment_world': model.frame('environment_world', 'environment',
        '+X left arm to right arm; +Y robot toward workspace; +Z up')}
    if adapter.worker.info.get('body_reference'):
        body = model.frame('robot_base', 'robot', adapter.worker.info['body_reference']['definition'])
        model.transforms.append(pb.TransformSource(parent_frame=frames['environment_world'], child_frame=body,
            dynamic=pb.DynamicTransform(capability=model.capabilities[ARMS[0] + '.state'].identity,
                                        field='spatial_reference.T_reference_body')))
    for arm in ARMS:
        side = SIDE_OF_ARM[arm]
        model.devices[arm].semantics.CopyFrom(struct({
            **dictionary(model.devices[arm].semantics),
            'side': side, 'relative_to': dictionary(frames['environment_world']),
            'side_definition': 'native dual-X5 installation; not inferred from route names'}))
        info = adapter.worker.info['tcp_frames'][arm]
        if adapter.worker.info.get('body_reference'):
            base = model.frame(arm + '.base', arm, 'loaded articulation root; metres, right handed')
            model.transforms.append(pb.TransformSource(parent_frame=frames['environment_world'], child_frame=base,
                dynamic=pb.DynamicTransform(capability=model.capabilities[arm + '.state'].identity, field='T_world_base')))
        for name in ('tcp_frame', 'eef_frame'):
            frames[info[name]] = model.frame(info[name], arm, 'native end-effector axes')
        model.transforms.append(pb.TransformSource(parent_frame=frames['environment_world'],
            child_frame=frames[info['eef_frame']], dynamic=pb.DynamicTransform(
                capability=model.capabilities[arm + '.state'].identity, field='T_world_eef')))
        model.transforms.append(pb.TransformSource(parent_frame=frames[info['eef_frame']],
            child_frame=frames[info['tcp_frame']], fixed=struct({'matrix': info['T_eef_tcp']})))
    for camera in CAMERAS:
        calibration = adapter.worker.info['camera_calibration'][camera]
        optical = model.frame(calibration['optical_frame_id'], camera, '+X right; +Y down; +Z forward')
        mount = calibration['mount']
        parent = mount['parent_frame']
        if parent not in frames:
            raise ValueError('camera mount references an undeclared frame')
        # Installed on the world for the front camera; never invent a moving head.
        owner = next(f.owner for f in model.frames if f.identity == frames[parent])
        model.relations.append(pb.Relation(kind='mounted_on', child=model.devices[camera].identity, parent=owner))
        model.transforms.append(pb.TransformSource(parent_frame=frames[parent], child_frame=optical,
            fixed=struct({'matrix': mount['T_parent_camera']})))
