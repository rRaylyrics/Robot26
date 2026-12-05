"""A read retry and one admission must never switch RAP endpoints mid-flight.

All transports here are test doubles. No device, model, or motion is contacted.
"""
from types import SimpleNamespace
from unittest import mock

import grpc
import pytest

import server_obs
import server
from domains import run_launch, system0
from launch import runtime_support
from test_native_operation_pin import _AdmissionServer, _admission_call, DESCRIPTOR, BASE_REQ


SOURCE = "g-source:50057"
OTHER = "other-device:50055"


class _Unavailable(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE


@pytest.mark.parametrize("explicit", [False, True])
def test_preflight_retry_rebuilds_only_original_endpoint(explicit):
    host = SimpleNamespace(_system0_motion_addr=mock.Mock(return_value=SOURCE))
    calls = []

    def read(*args, **kwargs):
        calls.append(SOURCE)
        # A concurrent next-task selection must not redirect this retry.
        host._system0_motion_addr.return_value = OTHER
        if len(calls) == 1:
            raise _Unavailable()

    stub = SimpleNamespace(GetState=read)
    with mock.patch.object(server_obs, "_srv", return_value=host), \
         mock.patch.object(server_obs.motion_client, "stub", return_value=stub) as connect, \
         mock.patch.object(server_obs.motion_client, "reset") as reset:
        if explicit:
            server_obs._preflight_robot_state(motion_addr=SOURCE)
        else:
            server_obs._preflight_robot_state()
    assert connect.call_args_list == [mock.call(SOURCE), mock.call(SOURCE)]
    reset.assert_called_once_with(SOURCE)
    assert len(calls) == 2
    assert host._system0_motion_addr.call_count == (0 if explicit else 1)


@pytest.mark.parametrize("address", [None, "", "   "])
def test_missing_selection_does_not_open_default_desktop_connection(address):
    host = SimpleNamespace(_system0_motion_addr=lambda: address)
    with mock.patch.object(server_obs, "_srv", return_value=host), \
         mock.patch.object(server_obs.motion_client, "stub") as connect:
        with pytest.raises(ValueError, match="execution endpoint"):
            server_obs._preflight_robot_state()
        with pytest.raises(ValueError, match="execution endpoint"):
            server_obs._stub(motion_addr=address)
    connect.assert_not_called()


def test_admitted_launcher_does_not_resolve_new_selection(monkeypatch, tmp_path):
    class EnvCheckpoint(Exception):
        pass

    profile = {"descriptor": {"rpc_service": "rap.v3.RAP"}}
    monkeypatch.setattr(server, "RUNS_ROOT", str(tmp_path))
    monkeypatch.setattr(server, "_SENTINEL_TMP", str(tmp_path))
    monkeypatch.setattr(server, "_system0_selected_id", mock.Mock(
        side_effect=AssertionError("must use admitted machine id")))
    monkeypatch.setattr(server, "_system0_motion_addr", mock.Mock(
        side_effect=AssertionError("must use admitted endpoint")))
    rtc = mock.Mock(return_value=False)
    monkeypatch.setattr(run_launch, "dense_rtc_supported", rtc)
    environment = mock.Mock(side_effect=EnvCheckpoint)
    monkeypatch.setattr(server, "_source_env", environment)
    with pytest.raises(EnvCheckpoint):
        run_launch._launch_run(
            "endpoint checkpoint", cycles=1, brain_url="", brain_id="",
            task_id="endpoint-checkpoint", run_mode="watcher", watcher_scheme="none",
            rtc=True, admitted_system0="g-native", admitted_profile=profile,
            admitted_motion_addr=SOURCE)
    environment.assert_called_once_with(motion_addr=SOURCE)
    rtc.assert_called_once_with(profile)


def test_source_environment_honors_explicit_endpoint(monkeypatch, tmp_path):
    host = SimpleNamespace(EXAMPLES=str(tmp_path), _system0_motion_addr=mock.Mock(
        side_effect=AssertionError("must not use next-task selection")))
    monkeypatch.setattr(runtime_support, "_runtime", lambda: host)
    assert runtime_support._source_env(motion_addr=SOURCE)["CEREBELLUM_MOTION_ADDR"] == SOURCE
    with pytest.raises(ValueError, match="execution endpoint"):
        runtime_support._source_env(motion_addr="")


@pytest.mark.parametrize('legacy_error', ['', 'stale legacy anchor'])
def test_simulation_reset_uses_admitted_endpoint_and_timeout(monkeypatch, legacy_error):
    host = SimpleNamespace(
        SYSTEM0_BY_ID={},
        _system0_motion_addr=mock.Mock(side_effect=AssertionError("must not re-resolve")),
    )
    monkeypatch.setattr(system0, "_srv", lambda: host)
    monkeypatch.setattr(system0, "_system0_selection_error", lambda: legacy_error)
    transport = mock.Mock()
    transport.env_read.return_value = {"episode_id": "original-episode"}
    with mock.patch.object(server_obs.motion_client, "stub_raw", return_value=transport) as connect:
        system0._reset_simulation_before_run(
            "g-native", motion_addr=SOURCE, profile={"reset_timeout_s": 17})
    connect.assert_called_once_with(SOURCE)
    operation_record = transport.env_reset.call_args.kwargs.pop('expected_source', None)
    transport.env_reset.assert_called_once_with(expected_episode_id="original-episode", timeout=17.0)
    if operation_record is not None:
        assert operation_record['pin']['rap_addr'] == SOURCE


@pytest.mark.parametrize('tuple_profile', [False, True])
def test_simulation_reset_uses_frozen_admission_operation_pin(monkeypatch, tuple_profile):
    from data_sources.run_source import RunSource
    host = SimpleNamespace(
        SYSTEM0_BY_ID={},
        _system0_motion_addr=mock.Mock(side_effect=AssertionError("must not re-resolve")),
    )
    monkeypatch.setattr(system0, "_srv", lambda: host)
    monkeypatch.setattr(system0, "_system0_selection_error", lambda: 'stale legacy anchor')
    source = RunSource.capture(task_id='reset-task', machine_id='g-native',
        motion_addr=SOURCE, media_stream_base='', profile={'reset_timeout_s': 17,
        'descriptor': {'rpc_service': 'rap.v3.RAP', 'runtime_id': 'runtime-original',
        'native_view': {'protocol_version': '3', 'runtime_id': 'runtime-original',
        'capabilities': [{'instance_id': 'environment', 'capability': 'reset',
                          'binding_digest': 'reset-original'}]}}})
    transport = mock.Mock()
    transport.env_read.return_value = {'episode_id': 'original-episode'}
    admitted_profile=source.profile_copy()
    if tuple_profile:
        admitted_profile['descriptor']['native_view']['capabilities']=tuple(admitted_profile['descriptor']['native_view']['capabilities'])
    with mock.patch.object(server_obs.motion_client, 'stub_raw', return_value=transport):
        system0._reset_simulation_before_run('g-native', motion_addr=SOURCE,
            profile=admitted_profile, execution_source=source)
    transport.env_reset.assert_called_once_with(expected_episode_id='original-episode',
        timeout=17.0, expected_source=source.operation_record())


@pytest.mark.parametrize("scheme,replay_preference,expected_status", [
    ("model", False, 202), ("observe", True, 202), ("model", True, 400),
])
def test_admission_uses_one_endpoint_and_profile_after_registry_refresh(
        scheme, replay_preference, expected_status):
    class Host(_AdmissionServer):
        RUN_FAST_ACCEPT = True

        def __init__(self):
            super().__init__(DESCRIPTOR, native_id=None)
            self._system0 = {"system0": "desk", "master": {"system0": None},
                             "slave": {"system0": "g-native"}}
            self.SYSTEM0_REGISTRY.connections["g-native"]["motion_addr"] = SOURCE
            self.SYSTEM0_BY_ID["g-native"] = {
                "descriptor": {"runtime_id": "g-original", "action": {"layout": "original-layout"}},
                "media_stream_base": "http://g-media",
            }
            self.seen = {}
            self.service = SimpleNamespace(
                worker_environment=self.environment,
                reserve_worker=lambda owner: None,
            )

        @property
        def _command_service(self):
            return self.service

        def _system0_motion_addr(self, system0_id=None):
            assert system0_id == "g-native", "must not resolve the master/default"
            self.seen.setdefault("resolutions", []).append(system0_id)
            return self.SYSTEM0_REGISTRY.connections[system0_id]["motion_addr"]

        def _preflight_robot_state(self, *, motion_addr=None):
            self.seen["preflight"] = motion_addr
            # Simulate discovery refreshing the same registered id while the
            # accepted task is being prepared. The old object is mutated too.
            self.SYSTEM0_REGISTRY.connections["g-native"]["motion_addr"] = OTHER
            self.SYSTEM0_BY_ID["g-native"]["descriptor"]["action"]["layout"] = "other-layout"
            self.SYSTEM0_BY_ID["g-native"]["media_stream_base"] = "http://other-media"

        def environment(self, addresses, *, task_id):
            self.seen["reservation"] = set(addresses)
            return {"CEREBELLUM_COMMAND_OWNER": "test-owner"}

        def _recording_start(self, **kwargs):
            self.seen["recording"] = kwargs
            return {}

        def _launch_run(self, **kwargs):
            self.seen["launch"] = kwargs
            return {}

        @staticmethod
        def _recording_attach_grounding(*args):
            pass

        @staticmethod
        def _tri_bool(req, key):
            return req.get(key)

    host = Host()
    try:
        with mock.patch.dict(BASE_REQ, {"execution_scheme": scheme,
                                       "takeover_replay": replay_preference}):
            payload, status = _admission_call(host, DESCRIPTOR)
        assert status == expected_status, payload
        if expected_status == 400:
            assert "接管轨迹回放" in payload["error"]
            assert not host.seen
            return
        assert host.seen["preflight"] == SOURCE
        assert host.seen["resolutions"] == ["g-native"]
        if scheme == "model":
            assert host.seen["reservation"] == {SOURCE}
        else:
            assert "reservation" not in host.seen
        assert host.seen["recording"]["motion_addr"] == SOURCE
        assert host.seen["recording"]["action_layout"] == "original-layout"
        assert host.seen["recording"]["media_stream_base"] == "http://g-media"
        assert host.seen["recording"]["capture_replay"] is False
        launch = host.seen["launch"]
        if scheme == "model":
            assert launch["command_env"]["CEREBELLUM_MOTION_ADDR"] == SOURCE
        else:
            assert launch["command_env"] is None
            assert launch["takeover_replay"] is False
        assert launch["admitted_system0"] == "g-native"
        assert launch["admitted_motion_addr"] == SOURCE
        assert launch["admitted_profile"]["descriptor"]["action"]["layout"] == "original-layout"
    finally:
        host._release_run_lock()


def test_managed_reset_binds_private_source_on_gateway_credential(monkeypatch):
    from data_sources.run_source import RunSource
    import grpc
    from cerebellum_robot import rap_transport
    source=RunSource.capture(task_id='new-run',machine_id='g',motion_addr=SOURCE,media_stream_base='',
        profile={'descriptor':{'runtime_id':'g','rap_capabilities':[{'instance_id':'environment',
            'capability':'reset','binding_digest':'original-reset'}]}})
    service=mock.Mock(endpoints=['action','control','environment'])
    service.worker_environment.return_value={'CEREBELLUM_COMMAND_OWNER':'scoped-reset','CEREBELLUM_COMMAND_TOKEN':'private'}
    service.reserve_worker.return_value={'reservation':'generation'}
    service.revoke_worker.return_value={}
    host=SimpleNamespace(_command_service=service)
    monkeypatch.setattr(system0,'_srv',lambda:host)
    raw=mock.Mock();raw.env_read.return_value={'episode_id':'terminal'}
    scoped=mock.Mock()
    monkeypatch.setattr(server_obs.motion_client,'stub_raw',lambda _:raw)
    channel=mock.MagicMock()
    monkeypatch.setattr(grpc,'insecure_channel',lambda _:channel)
    constructor=mock.Mock(return_value=scoped)
    monkeypatch.setattr(rap_transport,'RapTransport',constructor)
    system0._reset_simulation_before_run('g',motion_addr=SOURCE,profile=source.profile_copy(),execution_source=source,
        reset_options={'step_limit': 2000}, expected_episode_id='terminal')
    service.worker_environment.assert_called_once_with({SOURCE},expected_sources={SOURCE:source.operation_record()})
    scoped.env_reset.assert_called_once_with(expected_episode_id='terminal',timeout=300.,options={'step_limit':2000})
    assert constructor.call_args.kwargs['command_routing']['owner']=='scoped-reset'
    service.revoke_worker.assert_called_once_with('scoped-reset',reservation_token={'reservation':'generation'})


def test_reset_rejects_a_changed_episode_before_native_write(monkeypatch):
    monkeypatch.setattr(system0, '_srv', lambda: SimpleNamespace(SYSTEM0_BY_ID={}))
    monkeypatch.setattr(system0, '_system0_selection_error', lambda: '')
    raw = mock.Mock(); raw.env_read.return_value = {'episode_id': 'new-episode'}
    monkeypatch.setattr(server_obs.motion_client, 'stub_raw', lambda _: raw)
    with pytest.raises(ValueError, match='回合已改变'):
        system0._reset_simulation_before_run('sim', motion_addr=SOURCE, profile={},
            reset_options={'step_limit':2000}, expected_episode_id='old-episode')
    raw.env_reset.assert_not_called()
