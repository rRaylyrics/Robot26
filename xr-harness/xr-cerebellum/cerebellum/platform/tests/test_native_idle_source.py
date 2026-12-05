"""Idle reads follow the System0 从端; active runs and explicit reads stay fixed.

2026-11-14 用户定调：控制台不再有「下一任务执行设备」，唯一能改执行设备的入口是
System0 面板的主从切换。这里锁定：遗留 native_context 选择不再重定向空闲读取、
状态采集或快照，活动任务仍然优先。
"""
import threading
from types import SimpleNamespace
from unittest import mock

import pytest
from cerebellum_robot.motion_pb2 import RobotState
from data_sources.run_source import RunSource
from domains import system0
import server_obs


def make_host(slave='native', stored='legacy'):
    profile = {'id': 'native', 'descriptor': {'runtime_id': 'native-runtime',
        'rpc_service': 'rap.v3.RAP', 'cameras': [
            {'id': 'camera_front', 'whep_url': 'http://native/front/whep'}]},
        'connection': {'motion_addr': 'native:50057'}}
    host = SimpleNamespace(_active={}, SYSTEM0_LOCK=threading.RLock(),
        _system0={'system0': 'legacy', 'slave': {'system0': slave}, 'updated_at': 1,
                  'native_context': {'schema_version': 1, 'mode': 'native',
                                     'revision': 2, 'selected_machine_id': stored}},
        SYSTEM0_BY_ID={'native': profile, 'legacy': {'descriptor': {'runtime_id': 'legacy-runtime'}}},
        SYSTEM0_REGISTRY=SimpleNamespace(connections={
            'native': {'motion_addr': 'native:50057'}, 'legacy': {'motion_addr': 'legacy:50055'}}, errors={}),
        SYSTEM0_SELECTION_ERROR='', _media_relay=None,
        CEREBELLUM_MANAENV_MEDIA_STREAM_BASE='', CEREBELLUM_MEDIA_STREAM_BASE='')
    host._system0_execution_id = system0._system0_execution_id
    host._system0_motion_addr = system0._system0_motion_addr
    host._system0_media_stream_base = system0._system0_media_stream_base
    host._system0_camera_streams = system0._system0_camera_streams
    return host


def test_idle_reads_follow_the_selected_slave_and_ignore_stale_native_selection(monkeypatch):
    host = make_host(slave='native', stored='legacy')
    monkeypatch.setattr(system0, '_srv', lambda: host)
    assert system0._system0_execution_id() == 'native'
    assert system0._system0_motion_addr() == 'native:50057'
    assert system0._system0_motion_addr('legacy') == 'legacy:50055'
    assert system0._system0_observation_key()[:2] == ('native', 'native:50057')
    with mock.patch('rap_discovery.describe', return_value=host.SYSTEM0_BY_ID['native']['descriptor']):
        assert system0._system0_camera_streams()[0]['whep_url'] == 'http://native/front/whep'


def test_state_capture_uses_slave_and_is_not_redirected_by_stored_native_selection(monkeypatch):
    host = make_host(slave='native', stored='legacy')
    host._snapshot = lambda: {'busy': False}
    monkeypatch.setattr(system0, '_srv', lambda: host)
    monkeypatch.setattr(server_obs, '_srv', lambda: host)
    sample = RobotState(timestamp_unix_ms=123, timestamp_source='actual-source')
    sample.left.joints_pos.extend([.2, .3])
    def read(request, timeout):
        host._system0['native_context']['selected_machine_id'] = 'legacy'
        host._system0['native_context']['revision'] += 1
        return sample
    with mock.patch('motion_client.stub', return_value=SimpleNamespace(GetState=read)) as connect:
        result = server_obs._state_payload()
    connect.assert_called_once_with('native:50057')
    assert result['robot']['system0'] == 'native'
    assert result['robot']['timestamp_unix_ms'] == 123
    assert result['robot']['left']['joints_pos'] == [.2, .3]


@pytest.mark.parametrize('problem', ['unknown', 'offline', 'malformed'])
def test_invalid_legacy_state_never_falls_back_to_the_stored_native_selection(monkeypatch, problem):
    host = make_host(slave='', stored='native')
    if problem == 'unknown':
        host._system0['native_context']['selected_machine_id'] = 'missing'
    elif problem == 'offline':
        host.SYSTEM0_REGISTRY.errors['native'] = 'Describe unavailable'
    else:
        host._system0['native_context']['revision'] = True
    monkeypatch.setattr(system0, '_srv', lambda: host)
    assert system0._system0_execution_id() == ''
    assert system0._system0_motion_addr() == ''
    assert all('native/front' not in (camera.get('whep_url') or '')
               for camera in system0._system0_camera_streams())


def test_active_run_remains_primary_over_idle_slave_and_legacy(monkeypatch):
    host = make_host(slave='legacy', stored='native')
    source = RunSource.capture(task_id='running', machine_id='run', motion_addr='run:50058',
        media_stream_base='', profile={'descriptor': {'runtime_id': 'run-runtime'}})
    host._active = {'_execution_source': source}
    monkeypatch.setattr(system0, '_srv', lambda: host)
    assert system0._system0_execution_id() == 'run'
    assert system0._system0_motion_addr() == 'run:50058'
    assert system0._system0_observation_key() == source.observation_key
    assert system0._system0_motion_addr('native') == 'native:50057'


def test_snapshot_stays_on_slave_when_stored_native_selection_changes(monkeypatch):
    host = make_host(slave='native', stored='legacy')
    host._settings_snapshot = lambda: {}
    host._system0_public_profile = lambda profile: {'descriptor': profile.get('descriptor')}
    host._system0_profiles_payload = lambda: []
    host._system0_selected_scene = lambda machine: None
    host._system0_scene_options = lambda machine: []
    host._system0_machine_snapshot = lambda machine: {'id': machine}
    host._system0_teleop_features = lambda devices: {}
    options, backend = mock.Mock(return_value=[]), mock.Mock(return_value='')
    host._system0_vla_options, host._system0_vla_backend = options, backend
    host._vla_backends = lambda: {'options': []}
    host.motion_client = SimpleNamespace(stub=lambda address: SimpleNamespace(
        status=lambda timeout: SimpleNamespace(capabilities=[])))
    def scene_runtime(machine):
        host._system0['native_context'].update(selected_machine_id='legacy', revision=3)
    def describe(connection):
        assert connection['motion_addr'] == 'native:50057'
        return {'cameras': [{'id': 'camera_front', 'whep_url': 'http://native/front/whep'}]}
    monkeypatch.setattr(system0, '_srv', lambda: host)
    monkeypatch.setattr(system0, '_scene_runtime', scene_runtime)
    with mock.patch('rap_discovery.describe', side_effect=describe):
        result = system0._system0_snapshot()
    assert result['execution'] == 'native' and result['execution_target'] is None
    assert result['execution_scope'] == 'legacy_bimanual'
    assert result['preview_target'] is None
    assert result['motion_addr'] == 'native:50057'
    assert result['camera_streams'][0]['whep_url'] == 'http://native/front/whep'
    assert options.call_args.args[0] == 'native'
    assert backend.call_args.args[0] == 'native'


def test_teleop_feature_projection_uses_slave_profile(monkeypatch):
    host = make_host(slave='native', stored='legacy')
    monkeypatch.setattr(system0, '_srv', lambda: host)
    with mock.patch('cerebellum_robot.motion_bridge.select_adapter', return_value={
            'id': 'native-adapter', 'label': 'native', 'capability': 'move', 'action': 'native'}) as select:
        result = system0._system0_teleop_features({'slave': {'system0': 'native'}},
                                                  execution_source=None)
    assert select.call_args.args[0]['runtime_id'] == 'native-runtime'
    assert result['slave_adapter']['id'] == 'native-adapter'
