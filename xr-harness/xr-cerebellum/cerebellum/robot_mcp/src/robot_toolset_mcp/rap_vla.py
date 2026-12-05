"""Explicit Wall-X / OpenPI model bindings to discovered RAP capabilities."""
import math

from .vla import infer_action_chunk

TRAJECTORY = 'rap://motion/arm-ee-trajectory/v1'
MOVE_EEF = 'rap://robodojo/move-eef/v2'
MOVE_JOINTS = 'rap://robodojo/move-joints/v2'


def quaternion(rpy):
    r, p, y = [v / 2 for v in rpy]
    sr, sp, sy = math.sin(r), math.sin(p), math.sin(y)
    cr, cp, cy = math.cos(r), math.cos(p), math.cos(y)
    return [sr*cp*cy-cr*sp*sy, cr*sp*cy+sr*cp*sy, cr*cp*sy-sr*sp*cy, cr*cp*cy+sr*sp*sy]


class VlaBinding:
    """A config assertion about model frames/units, checked against Describe.

    There is no inferred transform or gripper unit conversion. A deployment must
    explicitly bind its trained model to the observed arm and camera identities.
    """
    def __init__(self, client, config):
        self.client, self.config = client, config
        values = config.rap_vla_binding
        self.format = values.get('format')
        if self.format not in {'wallx_eef14', 'openpi_joint14'} or not config.vla_uri:
            raise ValueError('VLA requires websocket_uri and explicit rap_binding.format')
        self.arms = values.get('arms', {})
        self.cameras = values.get('cameras', {})
        self.profile = values.get('action_profile')
        self.control_dt = float(values.get('control_dt_s', .02))
        if self.profile not in ({MOVE_JOINTS} if self.format == 'openpi_joint14' else {TRAJECTORY, MOVE_EEF}):
            raise ValueError('VLA binding requires a supported exact action_profile')
        if set(self.arms) != {'left', 'right'} or len(set(self.arms.values())) != 2:
            raise ValueError('VLA binding requires distinct left/right arm instances')
        if set(self.cameras) != {'camera_front', 'camera_left', 'camera_right'} or len(set(self.cameras.values())) != 3:
            raise ValueError('VLA binding requires three distinct camera instances')
        self.capability = {TRAJECTORY: 'follow_trajectory', MOVE_EEF: 'move_eef', MOVE_JOINTS: 'move_joints'}[self.profile]
        self.gripper_fields = {}
        for arm in self.arms.values():
            cap = client.capabilities.get((arm, self.capability))
            state = client.capabilities.get((arm, 'state'))
            if not cap or not state or cap['definition']['profile'] != self.profile:
                raise ValueError('VLA binding does not match discovered arm/action profiles')
            state_semantics = state['definition']['semantics']
            field = state_semantics.get('vla_gripper_field', 'gripper')
            if state_semantics.get('gripper_normalization') == 'physical_joint_limits':
                if field != 'gripper_native' or state_semantics.get('vla_gripper_normalization') != 'native_policy':
                    raise ValueError('physical gripper state requires an explicit native VLA observation field')
            if field not in {'gripper', 'gripper_native'}:
                raise ValueError('unsupported VLA gripper observation field')
            self.gripper_fields[arm] = field
            if self.profile == MOVE_JOINTS:
                semantics = cap['definition']['semantics']
                if semantics.get('joint_unit') != 'rad' or semantics.get('joint_order') != 'same as state.joints_pos':
                    raise ValueError('OpenPI requires radians in state.joints_pos joint order')
                if (semantics.get('gripper_unit') != 'normalized_0_1' or
                        state['definition']['semantics'].get('gripper_unit') != 'normalized_0_1'):
                    raise ValueError('OpenPI requires normalized gripper_unit')
                if semantics.get('control_dt_s') != self.control_dt:
                    raise ValueError('OpenPI control_dt_s must match one RAP action step')
                continue
            for actual in (cap['definition']['semantics'], state['definition']['semantics']):
                if actual.get('tool_reference') == 'grasp_center' and values.get('tool_reference') != 'grasp_center':
                    raise ValueError('EEF VLA requires explicit tool_reference=grasp_center matching the trained model; native link poses are not grasp TCP poses')
                for key in ('reference_frame', 'gripper_unit'):
                    if not values.get(key) or values[key] != actual.get(key):
                        raise ValueError(f'VLA model {key} does not match RAP capability')
                if actual.get('position_unit') != 'm':
                    raise ValueError('Wall-X binding requires metre positions')
            if state['definition']['semantics'].get('pose_format') != 'xyz_xyzw':
                raise ValueError('VLA binding requires quaternion arm state')
        for camera in self.cameras.values():
            cap = client.capabilities.get((camera, 'rgb'))
            if not cap or cap['definition']['kind'] != 'observation':
                raise ValueError('VLA binding camera is not advertised')
        if not math.isfinite(self.control_dt) or self.control_dt <= 0:
            raise ValueError('VLA control_dt_s must be positive and finite')

    def infer(self, instruction):
        refs = [{'instance_id': arm, 'capability': 'state'} for arm in self.arms.values()]
        refs += [{'instance_id': camera, 'capability': 'rgb'} for camera in self.cameras.values()]
        refs += [{'instance_id': camera, 'capability': 'camera_geometry'}
                 for camera in self.cameras.values() if (camera, 'camera_geometry') in self.client.capabilities]
        observation = self.client.read(observation=True, targets=refs)
        samples = {(s['target']['instance_id'], s['target']['capability']): s for s in observation['samples']}
        views = {name: samples[(camera, 'rgb')]['path'] for name, camera in self.cameras.items()}
        state = {name: samples[(arm, 'state')]['values'] for name, arm in self.arms.items()}
        # Copy only the model view; the Agent/audit observation stays physical.
        state = {side: {**values, 'gripper': values[self.gripper_fields[self.arms[side]]]}
                 for side, values in state.items()}
        episode = ''
        if self.client.environment is not None:
            episodes = {s.get('episode_id') for s in state.values()}
            if len(episodes) != 1 or not all(episodes):
                raise ValueError('missing or mixed observation episode IDs')
            episode = episodes.pop()
        if self.format == 'openpi_joint14':
            from .openpi import infer
            model_state = []
            for side in ('left', 'right'):
                arm = state[side]
                if len(arm['joints_pos']) != 6:
                    raise ValueError('OpenPI requires six measured joints per arm')
                model_state.extend(arm['joints_pos'] + [arm['gripper']])
            if any(not math.isfinite(x) for x in model_state):
                raise ValueError('nonfinite OpenPI state')
            result = infer(self.config.vla_uri, instruction,
                           {name: views[key] for key, name in [('camera_front', 'cam_high'),
                            ('camera_left', 'cam_left_wrist'), ('camera_right', 'cam_right_wrist')]},
                           model_state, self.config.motion_timeout_s)
        else:
            result = infer_action_chunk(instruction=instruction, views=views, state=state,
                uri=self.config.vla_uri, skip_first_step=False, max_action_steps=None)
        batches = self.batches(result['actions'], validate=False)
        errors = []
        for index, targets in enumerate(batches):
            try:
                self.client.validate_targets(targets)
            except Exception as exc:
                errors.append({'batch': index, 'error': str(exc)})
        return {'format': self.format, 'action_profile': self.profile, 'batches': batches,
                'expected_episode_id': episode, 'validation_errors': errors,
                'observation': observation, 'raw_actions': result['actions']}

    def batches(self, actions, *, validate=True):
        if not actions or any(len(row) != 14 or any(isinstance(x, bool) or not isinstance(x, (float,int)) or not math.isfinite(x) for x in row) for row in actions):
            raise ValueError('VLA must return finite 14D action rows')
        if self.profile == TRAJECTORY:
            batches = [[{'instance_id':self.arms[side], 'capability':self.capability,
                'action':{'steps':[row[offset:offset+7] for row in actions], 'control_dt_s':self.control_dt}}
                for side, offset in [('left',0),('right',7)]]]
        elif self.profile == MOVE_JOINTS:
            batches = [[{'instance_id': self.arms[side], 'capability': self.capability,
                         'action': {'joint_positions': row[offset:offset+6], 'gripper': row[offset+6],
                                    'steps': 1, 'completion': 'commands_sent'}}
                        for side, offset in [('left', 0), ('right', 7)]] for row in actions]
        else:
            batches = []
            for row in actions:
                batches.append([{'instance_id':self.arms[side], 'capability':self.capability,
                    'action':{'target_pose':row[offset:offset+3] + quaternion(row[offset+3:offset+6]),
                              'gripper':row[offset+6], 'steps':1,
                              'completion':'commands_sent'}}
                    for side, offset in [('left',0),('right',7)]])
        # Validate the entire chunk before starting its action stream.
        if validate:
            for targets in batches:
                self.client.validate_targets(targets)
        return batches
