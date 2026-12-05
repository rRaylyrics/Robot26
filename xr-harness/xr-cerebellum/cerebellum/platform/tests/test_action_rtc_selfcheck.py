from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from action_models import selfcheck
from cerebellum_robot import action_public, rtc_budget, vla


def test_check_reports_warm_tail_and_cleans_up_its_private_scope(monkeypatch):
    server = SimpleNamespace(_system0_execution_id=lambda: 'device',
        _system0_motion_addr=lambda: 'registered-address', _run_lock=Mock(),
        _system0_vla_compatibility=lambda selected: [
            {'backend_id': 'api', 'compatible': True, 'reasons': []},
        ])
    server._run_lock.locked.return_value = False
    monkeypatch.setattr(selfcheck, '_srv', lambda: server)
    monkeypatch.setattr(selfcheck, '_action_backend_payload', lambda *args, **kwargs: ('api', {'transport': action_public.TRANSPORT}))
    model = Mock(action_model_rap_address='model', address='registered-address')
    model.supports_continuous_rtc.return_value = True
    monkeypatch.setattr(selfcheck, '_open_rpc', lambda option: model)
    monkeypatch.setattr(selfcheck, '_release_rpc', lambda robot: robot.close())
    monkeypatch.setattr(selfcheck, 'model_observation_snapshot', lambda *args, **kwargs: (
        {'jpeg_views': {'camera_front': 'jpeg'}, 'capture_source': 'shared_cache'}, {}))
    scopes = []

    def predict(*args, **kwargs):
        assert kwargs['use_rtc'] is False
        scope = kwargs['connection_scope']
        assert vla.is_model_probe_scope(scope)
        scopes.append(scope)
        return {'action_count': 32, 'metadata': action_public.rtc_metadata({'model': 'wall-x'}),
                'server_timing': {'infer_ms': 95, 'queue_wait_ms': 0.2},
                'roundtrip_ms': 200, 'application_roundtrip_ms': 212}

    model.send_vla_request.side_effect = predict
    clock_ms = iter((0, 5, 700, 705, 940, 1000, 1005, 1260, 1300, 1305, 1530))
    monkeypatch.setattr(selfcheck, 'time', SimpleNamespace(monotonic=lambda: next(clock_ms) / 1000))
    result = selfcheck.check({'backend': 'api'})
    assert result['robot_executed'] is False
    check = result['rtc_check']
    assert check['sample_count'] == 3 and check['eligible'] is False
    assert check['measured_total_ms'] == pytest.approx(260)
    assert check['effective_limit_ms'] == pytest.approx(114.8)
    assert check['reason'] == 'latency_exceeds_model_prefix_budget'
    assert result['p50_ms']['upstream_unattributed_ms'] == 105
    assert len(scopes) == 4 and len(set(scopes)) == 1
    assert not vla.is_model_probe_scope(scopes[0])
    model.close.assert_called_once()


def test_check_reports_incompatible_public_binding_before_any_device_or_model_io(monkeypatch):
    binding_error = 'TeleTwin Desktop 夹爪型号未声明'
    compatibility = Mock(return_value=[
        {'backend_id': 'another-model', 'compatible': True, 'reasons': []},
        {'backend_id': 'api', 'compatible': False, 'reasons': [
            {'code': 'model_observation_binding_missing', 'message': binding_error},
        ]},
    ])
    server = SimpleNamespace(_system0_execution_id=lambda: 'desktop',
        _system0_motion_addr=lambda: 'registered-address', _run_lock=Mock(),
        _system0_vla_compatibility=compatibility)
    server._run_lock.locked.return_value = False
    monkeypatch.setattr(selfcheck, '_srv', lambda: server)
    monkeypatch.setattr(selfcheck, '_action_backend_payload',
                        lambda *args, **kwargs: ('api', {'transport': action_public.TRANSPORT}))
    connect = Mock()
    monkeypatch.setattr(selfcheck, '_open_rpc', connect)

    with pytest.raises(selfcheck.ActionError, match=binding_error) as error:
        selfcheck.check({'backend': 'api'})

    assert error.value.status == 409
    assert error.value.code == 'rtc_check_observation_binding_missing'
    compatibility.assert_called_once_with('desktop')
    connect.assert_not_called()


def test_self_check_distinguishes_hardware_support_from_a_latency_failure():
    metadata = action_public.rtc_metadata({'model': 'wall-x'})
    samples = [{'observation_to_prediction_ms': 100}]
    supported = selfcheck._rtc_report(metadata, True, samples)
    assert supported['status'] == 'eligible'
    assert rtc_budget.evaluate(114.9, rtc_budget.application_contract(metadata))['eligible'] is False
    unsupported = selfcheck._rtc_report(metadata, False, samples)
    assert unsupported['reason'] == 'system0_dense_rtc_unavailable'
    assert unsupported['eligible'] is False


@pytest.mark.parametrize("limit", [0, 8])
def test_same_prefix_covers_more_wall_time_in_a_slow_world_and_less_at_double_speed(limit):
    contract = rtc_budget.application_contract(action_public.rtc_metadata({'model': 'wall-x'}))
    def assess(scale):
        return rtc_budget.evaluate_playback(400, contract, .005, limit, simulation_scale=scale)
    slow, normal, fast = assess(.25), assess(1), assess(2)
    assert slow['eligible'] and not normal['eligible'] and not fast['eligible']
    assert slow['budget_ms'] == pytest.approx(normal['budget_ms'] * 4)
    assert fast['budget_ms'] == pytest.approx(normal['budget_ms'] / 2)
    assert slow['measured_total_ms'] == fast['measured_total_ms'] == 400
    assert slow['max_delay_steps'] == fast['max_delay_steps'] == contract['max_inference_delay']


def test_read_only_check_can_propose_slowing_only_for_compatible_simulators():
    metadata = action_public.rtc_metadata({'model': 'wall-x'})
    samples = [{'observation_to_prediction_ms': 400}]
    report = selfcheck._rtc_report(metadata, True, samples, can_pace=True)
    assert report['eligible'] is None and 0 < report['proposed_simulation_scale'] < 1
    assert selfcheck._rtc_report(metadata, True, samples)['eligible'] is False
    assert selfcheck._rtc_report(metadata, False, samples, can_pace=True)['status'] == 'serial'
    assert selfcheck._rtc_report({'rtc': False}, True, samples, can_pace=True)['status'] == 'serial'
