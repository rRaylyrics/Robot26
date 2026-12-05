import uuid
import pytest
from cerebellum_robot.public_model_profiles import infer_bound_public
from cerebellum_robot.vla import VLAServiceError, VLAProtocolError

NATIVE = 'fixture_sim'
PEER = 'quanta_x1_pro/gripper-g'


@pytest.fixture(autouse=True)
def native_profile(monkeypatch):
    from cerebellum_robot.action_public import GRIPPER_MAX
    monkeypatch.setitem(GRIPPER_MAX, NATIVE, 1.0)


def request():
    arm = dict(reference_frame='environment_world', model_body_frame='robot_base',
               state_tool='native_ee', command_tool='native_ee', feedback_unit='normalized_0_1',
               feedback_range=[0, 1], command_range=[0, 1], body_reference=dict(root_world=[1, 0, 0, 0, 0, 0, 1],
               eef_to_tcp=[0, .1, 0, 0, 0, 0, 1], episode_id='ep'))
    binding = dict(runtime_id=str(uuid.uuid4()), model_embodiment=NATIVE, compatible_embodiments=[PEER],
                   arms={side: dict(arm) for side in ('left', 'right')})
    state = {side: dict(end_pose=[1, 0, .4, 0, 0, 0, 1], gripper=.5, gripper_unit='normalized_0_1')
             for side in binding['arms']}
    return dict(binding=binding, state=state, unified_options={'embodiment':'auto'}, timeout_s=5, uri='ws://fixture.local')


def test_auto_selects_once_and_converts_the_original_measurement_for_each_profile():
    kwargs = request()
    attempts = []
    def infer(*, state, unified_options, **rest):
        profile = unified_options['embodiment']
        attempts.append((profile, state['left']['gripper']))
        if profile == NATIVE:
            raise VLAServiceError('unsupported', code='unsupported_embodiment')
        assert state['left']['end_pose'][:3] == [0, 0, .4]
        return {}
    result = infer_bound_public(infer, **kwargs)
    assert result['embodiment_mapping']['model_gripper_range'] == [0, 1.526]
    assert result['source_embodiment'] == PEER
    infer_bound_public(infer, **kwargs, prev_action_chunk=[[0]*14])
    assert attempts == [(NATIVE, .5), (PEER, .763), (PEER, .763)]
    assert kwargs['state']['left']['gripper'] == .5


def test_auth_protocol_errors_and_manual_pins_do_not_trigger_conversion():
    for profile, exc in [('auto', VLAServiceError('auth', status=401)),
                         ('auto', VLAProtocolError('invalid prediction')),
                         (NATIVE, VLAServiceError('unsupported', code='unsupported_embodiment'))]:
        kwargs = request()
        kwargs['unified_options']['embodiment'] = profile
        calls = []
        def infer(**options):
            calls.append(options['unified_options']['embodiment'])
            raise exc
        with pytest.raises(VLAProtocolError):
            infer_bound_public(infer, **kwargs)
        assert calls == [NATIVE]
    with pytest.raises(ValueError, match='RTC prefix'):
        infer_bound_public(infer, **request(), prev_action_chunk=[[0]*14])
