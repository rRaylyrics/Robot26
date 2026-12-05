"""Native action preparation and interpolation without Isaac or policy services."""
from collections import deque
from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from rap.adapters.robodojo.extensions.action_executor import NativeActionExecutor


class Base:
    def step(self, meta_control_list):
        self.applied.append(meta_control_list[0])


class Executor(NativeActionExecutor, Base):
    def __init__(self):
        robots = [SimpleNamespace(type='target', arm_name=arm+'_arm', gripper_name=arm+'_ee',
            ee_type='gripper', gripper_scale=[0., .04], gripper_move={'sign':1, 'mimic':[None,-1,0]})
            for arm in ('left','right')]
        self.robot_manager = SimpleNamespace(robot_list=robots, process_name=lambda n:n+'_joint_state',
            get_joint=lambda robot,env_idx_list:{0:np.zeros(6)},
            get_end_effector_real_val=lambda robot,env_idx_list:{0:[.04,-.04]},
            solve_ik=lambda **kw:{'status':'Success', 'joint_names':list('abcdef'), 'joint_value':np.ones(6)})
        self.obs_manager = SimpleNamespace(collect_interval=10)
        self.robot_action_dim_info = {'arm_dim':[6,6], 'ee_dim':[1,1]}
        self.num_envs = 1
        self.physx_monitor_enabled = False
        self.applied = []
        self.physics_steps = 0
        self.sim_step = self._step
        queue = deque()
        self.robot_manager.control_manager = SimpleNamespace(
            push=lambda ids,seqs:queue.extend(seqs[0]),
            get_empty=lambda env_idx_list:[0] if not queue else [],
            pop=lambda ids:[queue.popleft()])

    def _step(self, **kwargs):
        self.physics_steps += 1


def test_prepare_eef_is_side_effect_free_and_exposes_raw_solver_result():
    e=Executor()
    action={'left_ee_pose':[0,0,1,1,0,0,0],'left_ee_joint_state':[1.5]}
    control,ik=e.prepare_action(action,0,robots=e.robot_manager.robot_list[:1])
    assert ik['left_arm']['status']=='Success'
    assert control['left_ee_joint_state']['position']==[.04,-.04]
    assert list(control)==['left_arm_joint_state','left_ee_joint_state']
    assert e.physics_steps==0 and e.applied==[]


def test_failed_ik_can_be_rejected_without_any_execution():
    e=Executor();e.robot_manager.solve_ik=lambda **kw:{'status':'Fail'}
    control,ik=e.prepare_action({'left_ee_pose':[0,0,1,1,0,0,0],'left_ee_joint_state':[0]},0,
                                 robots=e.robot_manager.robot_list[:1])
    assert ik['left_arm']['status']=='Fail'
    assert 'left_arm_joint_state' not in control
    assert e.physics_steps==0 and e.applied==[]


def test_native_queue_preserves_eighty_percent_ramp_and_twenty_percent_hold():
    e=Executor();control={'left_arm_joint_state':{'position':[1.]*6},
                          'left_ee_joint_state':{'position':[0.,0.]}}
    original=deepcopy(control)
    e.execute_control_info([control],[0])
    assert e.physics_steps==len(e.applied)==10
    assert [row['left_arm_joint_state']['position'][0] for row in e.applied]==pytest.approx(
        [i/9 for i in range(1,9)]+[1,1])
    assert [row['left_ee_joint_state']['position'][0] for row in e.applied]==pytest.approx(
        [.04*(1-i/9) for i in range(1,9)]+[0,0])
    assert control==original


def test_native_planned_sequence_preserves_curve_and_velocity_without_interpolation():
    e=Executor()
    curve=[{'left_arm_joint_state':{'position':[q]*6, 'velocity':[v]*6}} for q,v in [(0,0),(.3,.2),(.1,-.2),(.2,0)]]
    e.process_control_info=lambda *a: pytest.fail('must not re-interpolate planned paths')
    e.execute_control_sequence([curve],[0])
    assert e.applied==curve and e.physics_steps==4


@pytest.mark.parametrize("status", ["Success", "Fail"])
def test_native_plan_uses_current_joints_and_world_pose_without_execution(status):
    e=Executor();r=e.robot_manager.robot_list[0];r.robot_name='x5';r.entity_origin_pose=[1,2,3,1,0,0,0]
    seen=[]
    native = {'status': status, 'position': np.zeros((2,6)), 'velocity': np.ones((2,6))}
    def plan(*args):seen.append(args);return native
    e.robot_manager.planner={'x5':SimpleNamespace(plan_path=plan)}
    target=[.2,.1,1,1,0,0,0]
    assert e.prepare_eef_path(target,0,r) is native
    assert len(seen) == 1
    assert np.array_equal(seen[0][0],np.zeros(6))
    assert seen[0][1:]==(target,r.entity_origin_pose)
    assert e.physics_steps==0 and not e.applied


def test_mismatched_native_sequences_fail_before_queue_submission():
    e=Executor()
    with pytest.raises(ValueError):e.execute_control_sequence([[{},{}],[{}]],[0,1])
    assert e.physics_steps==0 and not e.applied
