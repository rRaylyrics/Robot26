from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cerebellum_robot.robot_rpc import RobotRpc, RtcChunkPreparationError


def test_each_rtc_stream_uses_one_description_and_cold_recovery_refreshes():
    robot = RobotRpc.__new__(RobotRpc)
    robot.timeout_s = 3
    descriptions = [SimpleNamespace(capabilities=['binding-A']), SimpleNamespace(capabilities=['binding-B'])]
    robot._stub = SimpleNamespace(describe=Mock(side_effect=descriptions),
                                  submit_rtc_chunk=Mock(return_value={'ok': True}))
    robot._prepare_model_trajectory_rows = Mock(side_effect=lambda rows, caps, request, **kwargs: (rows, 'native'))
    for n in range(4):
        robot.submit_rtc_chunk([[0.] * 14], session_id='stream-A', request_id=str(n),
            instruction='', anchor=[0.] * 14, control_dt_s=.05, interpolation=1, first_chunk=n == 0)
    assert robot._stub.describe.call_count == 1
    assert all(c.args[1] == ['binding-A'] for c in robot._prepare_model_trajectory_rows.call_args_list)
    assert all(c.kwargs == {'anchor_index': 1} for c in robot._prepare_model_trajectory_rows.call_args_list)
    robot.submit_rtc_chunk([[0.] * 14], session_id='stream-B', request_id='fresh',
        instruction='', anchor=[0.] * 14, control_dt_s=.05, interpolation=1, first_chunk=True)
    assert robot._stub.describe.call_count == 2
    assert robot._prepare_model_trajectory_rows.call_args.args[1] == ['binding-B']


def test_rtc_projects_measured_anchor_but_rejects_out_of_range_model_target():
    robot = RobotRpc.__new__(RobotRpc)
    robot.timeout_s = 3
    robot._stub = SimpleNamespace(
        describe=Mock(return_value=SimpleNamespace(capabilities=[])),
        submit_rtc_chunk=Mock(return_value={'ok': True}),
    )
    robot._model_uses_device_binding = lambda: True
    robot._model_prediction_gripper_range = [0, 1.526]
    robot.vla_unified_options = {"embodiment": "quanta_x1_pro/gripper-g"}
    robot.action_model_binding = lambda: {'arms': {
        side: {'command_range': [0, 1], 'reference_frame': 'native', 'cmd_frame': 'native'}
        for side in ('left', 'right')
    }}
    target = [0.] * 14
    target[6], target[13] = .763, .763
    anchor = [0.] * 14
    anchor[6], anchor[13] = -.000946, 1.532
    args = dict(session_id='stream', request_id='candidate', instruction='pick up the cube',
                anchor=anchor, control_dt_s=.00674, interpolation=5, first_chunk=True)

    robot.submit_rtc_chunk([target], **args)

    sent = robot._stub.submit_rtc_chunk.call_args
    assert (sent.kwargs['anchor'][6], sent.kwargs['anchor'][13]) == (0, 1)
    assert (sent.args[0][0][6], sent.args[0][0][13]) == (.5, .5)
    assert (anchor[6], anchor[13]) == (-.000946, 1.532)

    robot._stub.submit_rtc_chunk.reset_mock()
    target[6] = -.000946
    with pytest.raises(RtcChunkPreparationError, match='violates its source contract'):
        robot.submit_rtc_chunk([target], **args)
    robot._stub.submit_rtc_chunk.assert_not_called()


def test_world_pacing_rejects_physical_source_before_dispatch():
    robot = RobotRpc.__new__(RobotRpc)
    robot.timeout_s = 3
    robot._stub = SimpleNamespace(describe=Mock(return_value=SimpleNamespace(devices=[], capabilities=[])), execute=Mock())
    with pytest.raises(ValueError, match='not a declared simulation'):
        robot.set_simulation_time_scale(16)
    robot._stub.execute.assert_not_called()
