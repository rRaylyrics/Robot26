"""Real Pinocchio calculations on an explicit toy URDF; no robot acceptance."""
import hashlib
import pytest
import numpy as np
from cerebellum_robot.kinematics import PinocchioKinematics, KinematicsError

pytest.importorskip('pinocchio')


def model_text():
    links = ['<link name="base"/>']
    previous = 'base'
    for i, axis in enumerate(('1 0 0','0 1 0','0 0 1','1 0 0','0 1 0','0 0 1')):
        name = 'tool' if i == 5 else f'link{i}'
        kind = 'prismatic' if i < 3 else 'revolute'
        bound = .2 if i < 3 else 1
        links.extend([f'<link name="{name}"/>',
            f'<joint name="j{i}" type="{kind}"><parent link="{previous}"/><child link="{name}"/>'
            f'<axis xyz="{axis}"/><limit lower="{-bound}" upper="{bound}" effort="10" velocity="1"/></joint>'])
        previous = name
    return '<robot name="conversion-fixture">'+''.join(links)+'</robot>'


def solver(**overrides):
    urdf = model_text()
    options = dict(sha256=hashlib.sha256(urdf.encode()).hexdigest(), joint_names=[f'j{i}' for i in range(6)], base_frame='base', tool_frame='tool')
    options.update(overrides)
    return PinocchioKinematics(urdf, **options)


def test_real_fk_ik_round_trip_and_trajectory_preserve_every_row():
    value = solver()
    target = [.05,.03,.02,.1,.05,-.05]
    pose = value.forward(target)
    actual = value.inverse(pose, seed=[0]*6)
    assert np.allclose(value.forward(actual), pose, atol=1e-4)
    poses = [value.forward([factor*q for q in target]) for factor in (.2,.4,.6,.8,1.)]
    rows = value.inverse_trajectory(poses, seed=[0]*6, command_dt_s=.1)
    assert len(rows) == len(poses)
    assert all(np.allclose(value.forward(row), pose, atol=1e-4) for row,pose in zip(rows,poses))


@pytest.mark.parametrize('overrides,code', [({'sha256':'0'*64},'model_digest_mismatch'),
    ({'joint_names':['j1','j0','j2','j3','j4','j5']},'joint_order_mismatch'),
    ({'base_frame':'wrong'},'base_frame_mismatch'),({'tool_frame':'missing'},'tool_frame_missing')])
def test_model_binding_is_required(overrides, code):
    with pytest.raises(KinematicsError) as error: solver(**overrides)
    assert error.value.code == code


def test_unreachable_invalid_and_rate_violating_goals_never_return_rows():
    value = solver()
    for pose, code in [([5,0,0,0,0,0,1],'ik_not_converged'),([0,0,0,0,0,0,0],'invalid_quaternion')]:
        with pytest.raises(KinematicsError) as error: value.inverse(pose, seed=[0]*6)
        assert error.value.code == code
    with pytest.raises(KinematicsError) as error: value.forward([1]*6)
    assert error.value.code == 'joint_limits_exceeded'
    with pytest.raises(KinematicsError) as error:
        value.inverse_trajectory([value.forward([0]*6),value.forward([.1,0,0,0,0,0])], seed=[0]*6, command_dt_s=.001)
    assert error.value.code == 'joint_velocity_exceeded'
