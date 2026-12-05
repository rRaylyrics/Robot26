import json
import math
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import simulation_pacing as pacing


def test_rtc_off_does_not_limit_requested_world_speed():
    result = pacing.budget(.4, [4.0], rtc=False, enabled=True, maximum='unlimited')
    assert result['effective'] == 'unlimited' and result['rtc_limit'] is None


def test_rtc_budget_uses_end_to_end_tail_and_reserves_margin():
    result = pacing.budget(.4, [.1] * 19 + [1.0], rtc=True, enabled=True, maximum=16)
    assert result['latency_p95_ms'] == 100
    assert result['effective'] == pytest.approx(.4 / .175, abs=1e-6)
    assert pacing.budget(.4, [1.0], rtc=True, enabled=True, maximum=16)['effective'] < 1


def test_unknown_latency_is_not_a_certificate_for_acceleration():
    result = pacing.budget(.4, [float('nan'), float('inf'), True, -1], rtc=True, enabled=True, maximum='unlimited')
    assert result['effective'] == 1 and result['state'] == 'awaiting_measurement'
    assert pacing.budget(.4, [], rtc=True, enabled=True, maximum=.25)['effective'] == .25


@pytest.mark.parametrize('scale', [0, -1, True, float('nan'), '16', None])
def test_reject_invalid_maximum(scale):
    with pytest.raises(ValueError):
        pacing.validate({'enabled': True, 'maximum': scale})


def test_disabled_acceleration_still_allows_rtc_to_slow_world():
    assert pacing.budget(.4, [1.0], rtc=True, enabled=False, maximum=16)['effective'] < 1
    assert pacing.budget(.4, [.01], rtc=True, enabled=False, maximum=16)['effective'] == 1


def test_failed_prefix_adjustment_waits_for_recovery_boundary(tmp_path):
    robot = SimpleNamespace(set_simulation_time_scale=Mock())
    config = {'settings': {'enabled': True, 'maximum': 16}, 'rtc': True, 'window_s': .4,
              'telemetry_path': str(tmp_path/'telemetry.json'), 'latencies_s': []}
    controller = pacing.RuntimePacing(robot, config, Mock())
    robot.set_simulation_time_scale.assert_called_once_with(1)
    controller.observe(1.0, rejected=True)
    assert robot.set_simulation_time_scale.call_count == 1
    controller.recover()
    assert robot.set_simulation_time_scale.call_args.args[0] < 1
    assert json.loads((tmp_path/'telemetry.json').read_text())['reanchors'] == 1


def test_runtime_never_raises_speed_above_user_ceiling(tmp_path):
    robot = SimpleNamespace(set_simulation_time_scale=Mock())
    controller = pacing.RuntimePacing(robot, {'settings': {'enabled': True, 'maximum': .5},
        'rtc': True, 'window_s': .4, 'telemetry_path': str(tmp_path/'t'), 'latencies_s': [.01]}, Mock())
    assert controller.current == .5
    controller.configure(.8)
    assert controller.current == .5


def test_rtc_cap_is_restored_after_run_without_changing_user_preference(tmp_path):
    robot = SimpleNamespace(set_simulation_time_scale=Mock())
    controller = pacing.RuntimePacing(robot, {'settings': {'enabled': True, 'maximum': 16},
        'rtc': True, 'window_s': .4, 'telemetry_path': str(tmp_path/'t'), 'latencies_s': [.5]}, Mock())
    assert controller.current < 1
    controller.close()
    robot.set_simulation_time_scale.assert_called_with(16)


def test_telemetry_failure_does_not_turn_completed_motion_into_failure(tmp_path, monkeypatch):
    robot = SimpleNamespace(set_simulation_time_scale=Mock())
    log = Mock()
    controller = pacing.RuntimePacing(robot, {'settings': {'enabled': False, 'maximum': 1},
        'rtc': True, 'window_s': .4, 'telemetry_path': str(tmp_path/'t')}, log)
    monkeypatch.setattr(pacing, '_write', Mock(side_effect=OSError('disk unavailable')))
    controller.observe(.2, rejected=True)
    assert log.call_args.args == ('simulation_pacing_telemetry_error',)


def test_only_declared_simulation_can_receive_policy(monkeypatch):
    monkeypatch.setattr(pacing, 'settings', lambda _: {'enabled': True, 'maximum': 16})
    assert pacing.for_profile('physical', {'kind': 'physical', 'descriptor': {}}, True, {}) is None


def test_generic_registered_input_is_identified_by_native_world_capabilities(tmp_path, monkeypatch):
    monkeypatch.setenv('CEREBELLUM_DATA_ROOT', str(tmp_path))
    profile = {'kind': 'input', 'descriptor': {'runtime_id': 'native-sim',
        'rap_devices': [{'instance_id': 'world1', 'type': 'simulation'}],
        'rap_capabilities': [{'instance_id': 'world1', 'capability': name, 'binding_digest': name,
                              'definition': {'kind': kind}} for name, kind in
                             [('clock', 'state'), ('set_time_scale', 'action')]]}}
    result = pacing.for_profile('generic-registered-machine', profile, False, {'id': 'vla'})
    assert result['simulation_instance'] == 'world1'
    assert result['report']['rtc_limit'] is None
    profile['descriptor']['rap_devices'][0]['type'] = 'robot'
    assert pacing.for_profile('physical-with-same-name', profile, False, {}) is None


def test_save_is_config_only_and_blocks_during_motion(tmp_path, monkeypatch):
    import threading
    monkeypatch.setenv('CEREBELLUM_DATA_ROOT', str(tmp_path))
    server = SimpleNamespace(_run_lock=threading.Lock(), _active={'instruction': 'task'},
                             _teleop_state={'active': False})
    request = {'system0': 'sim', 'rtc': True, 'backend': 'vla', 'enabled': True, 'maximum': 16}
    assert pacing.save(server, request)[1] == 409
    server._active['instruction'] = None
    monkeypatch.setattr(pacing, 'configuration', lambda *a: {'rtc': True, 'window_s': .4, 'latencies_s': [.2]})
    value, status = pacing.save(server, request)
    assert status == 200 and value['report']['effective'] < 16
    assert pacing.settings('sim') == {'enabled': True, 'maximum': 16}


def physics_report(rate=2.5):
    return {'initial': {'mode': 'initial_hold_physics', 'fingerprint': 'gpu-sdk-scene',
        'physics_configuration_changed': False, 'hardware': {'task': 'scene', 'sdk_revision': 'sdk'},
        'rows': [{'quality': quality, 'requested_time_scale': 'unlimited', 'control_steps': 12,
                  'completed_source_frames': 12, 'simulated_s': .4, 'wall_s': .4 / rate,
                  'achieved_real_time_factor': rate} for quality in ('preview', 'standard', 'high')]}}


@pytest.mark.parametrize('rtc,latencies,expected', [(False, [100], 2.25), (True, [.01], 2.25), (True, [1], .307692)])
def test_hardware_ceiling_applies_even_without_rtc(rtc, latencies, expected):
    hardware = pacing.hardware_profile(physics_report(), {}, 'scene')
    result = pacing.budget(.4, latencies, rtc=rtc, enabled=True, maximum='unlimited', hardware=hardware)
    assert result['effective'] == pytest.approx(expected, abs=1e-6)
    if not rtc:
        assert result['rtc_limit'] is None and result['speed_limit'] == 2.25
    assert pacing.budget(.4, latencies, rtc=rtc, enabled=True, maximum=.25, hardware=hardware)['effective'] == .25


def test_quality_requirement_uses_most_demanding_configured_consumer():
    report = physics_report()
    report['initial']['rows'][-1].update(wall_s=.8, achieved_real_time_factor=.5)
    hardware = pacing.hardware_profile(report, {'settings': {'preview': 'preview', 'observation': 'high', 'recording': 'standard'}}, 'scene')
    assert hardware['quality'] == 'high' and hardware['limit'] == .45


@pytest.mark.parametrize('change', ['render_only', 'other_scene', 'stale_scene', 'changed_physics',
                                  'paced', 'no_frames', 'nan', 'boolean', 'false_rate'])
def test_render_only_stale_or_invalid_probes_do_not_certify_acceleration(change):
    report = physics_report()
    initial = report['initial']
    if change == 'render_only': initial['mode'] = 'idle_render'
    if change == 'other_scene': initial['hardware']['task'] = 'other'
    if change == 'stale_scene': report['latest'] = {'status': 'not_measured_for_current_scene'}
    if change == 'changed_physics': initial['physics_configuration_changed'] = True
    for row in initial['rows']:
        if change == 'paced': row['requested_time_scale'] = 1
        if change == 'no_frames': row['completed_source_frames'] = 0
        if change == 'nan': row['wall_s'] = float('nan')
        if change == 'boolean': row['simulated_s'] = True
        if change == 'false_rate': row['achieved_real_time_factor'] = 16
    hardware = pacing.hardware_profile(report, {}, 'scene')
    assert hardware['state'] == 'awaiting_physics_measurement'
    assert pacing.budget(None, [], rtc=False, enabled=True, maximum=16, hardware=hardware)['effective'] == 1


def test_hardware_metadata_comes_from_shared_observation_owner(monkeypatch):
    from cerebellum_robot import platform_observations as pool
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb
    from google.protobuf.json_format import ParseDict
    frame = pb.DataFrame()
    for name, value in [('performance_profile', physics_report()), ('render_quality', {'settings': {'recording': 'standard'}})]:
        sample = frame.samples.add(target=pb.TargetRef(instance_id='world', capability=name))
        ParseDict(value, sample.values)
    reader = Mock(return_value=frame)
    monkeypatch.setattr(pool, 'native_read', reader)
    profile = {'connection': {'motion_addr': 'sim:123'}, 'descriptor': {'selected_scene': 'scene',
        'rap_capabilities': [{'instance_id': 'world', 'capability': name} for name in ('performance_profile', 'render_quality')]}}
    result = pacing.read_hardware(profile, 'world')
    assert result['state'] == 'measured' and result['limit'] == 2.25
    assert reader.call_args.args[0] == 'sim:123'
    request = reader.call_args.args[1]
    assert {(t.instance_id, t.capability) for t in request.targets} == {('world', 'performance_profile'), ('world', 'render_quality')}
    assert request.max_age_ms == 1000


def test_runtime_restores_hardware_bound_after_rtc_run(tmp_path):
    robot = SimpleNamespace(set_simulation_time_scale=Mock())
    controller = pacing.RuntimePacing(robot, {'settings': {'enabled': True, 'maximum': 16},
        'rtc': True, 'window_s': .4, 'hardware': {'limit': 2.25},
        'telemetry_path': str(tmp_path/'t'), 'latencies_s': [.5]}, Mock())
    assert controller.current < 1
    controller.close()
    robot.set_simulation_time_scale.assert_called_with(2.25)
    assert json.loads((tmp_path/'t').read_text())['rtc'] is True


@pytest.mark.parametrize('age,actual,skip',[(.05,1,True),(.8,1,False),(.05,.5,False)])
def test_initial_pace_noop_requires_fresh_matching_native_clock(monkeypatch,age,actual,skip):
    from cerebellum_robot import platform_observations as pool
    from cerebellum_robot.rap_v3_protocol import rap_pb2 as pb
    frame=pb.DataFrame(samples=[pb.Sample(timestamp_unix_ns=time.time_ns()-int(age*1e9),timestamp_source='native_clock_read_completed')])
    frame.samples[0].values.update({'requested_time_scale':actual})
    monkeypatch.setattr(pool,'configured',lambda:True)
    read=Mock(return_value=frame);monkeypatch.setattr(pool,'native_read',read)
    robot=SimpleNamespace(address='declared-sim',_stub=SimpleNamespace(),set_simulation_time_scale=Mock())
    controller=pacing.RuntimePacing(robot,{'simulation_instance':'world','settings':{'enabled':False,'maximum':1},'rtc':False},Mock())
    assert controller.current==1 and bool(robot.set_simulation_time_scale.call_count)==(not skip)
    assert read.call_args.args[1].targets[0].instance_id=='world'
    if skip:assert robot._stub._simulation_time_scale==1
