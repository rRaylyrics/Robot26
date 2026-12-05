"""Launch and pairing consume the admitted device, even as global choice changes."""
import copy
import json
from types import SimpleNamespace
from unittest import mock

import pytest

import server
from client import runtime
from data_sources.run_source import RunSource
from domains import run_launch
from domains import system0


def source(profile=None):
    return RunSource.capture(task_id="pinned-task", machine_id="original",
        motion_addr="original:50057", media_stream_base="",
        profile=profile or {"descriptor": {"runtime_id": "original-runtime",
                                           "motion_contract": "rap://x2real/official"}})


@pytest.mark.parametrize("follow", [False, True])
def test_pairing_retains_active_destination_and_input_snapshot(follow):
    pinned = source()
    profiles = {"input": {"descriptor": {"runtime_id": "input-runtime"},
                           "connection": {"motion_addr": "stale-input:1"}},
                "next": {"descriptor": {"runtime_id": "next-runtime"}}}
    choices = {"system0": "input", "master": {"system0": "input"},
               "slave": {"system0": "next"}, "teleop": {"input_mode": "pose_source"}}
    registry = SimpleNamespace(connections={
        "input": {"id": "input", "motion_addr": "input:1"},
        "next": {"id": "next", "motion_addr": "next:1"}})
    def describe(connection):
        assert connection["motion_addr"] == "input:1", "must not re-describe a new destination"
        choices["teleop"]["input_mode"] = "joint_source"
        registry.connections["input"]["motion_addr"] = "rebound-input:1"
        return {"runtime_id": "input-runtime"}

    with mock.patch.object(server, "_active", {"_execution_source": pinned}), \
            mock.patch.object(server, "_system0", choices), \
            mock.patch.object(server, "SYSTEM0_BY_ID", profiles), \
            mock.patch.object(server, "SYSTEM0_REGISTRY", registry), \
            mock.patch.object(server, "SYSTEM0_SELECTION_ERROR", "old legacy destination missing"), \
            mock.patch("rap_discovery.describe_input", side_effect=describe) as probe, \
            mock.patch("cerebellum_robot.rap_control.plan", return_value={}) as plan:
        runtime._rap_control_plan(follow=follow)
    probe.assert_called_once()
    input_profile, output_profile = plan.call_args.args
    assert input_profile["connection"]["motion_addr"] == "input:1"
    assert output_profile["connection"]["motion_addr"] == "original:50057"
    assert output_profile["descriptor"]["runtime_id"] == "original-runtime"
    assert plan.call_args.kwargs["input_mode"] == "pose_source"


def test_explicit_pairing_source_is_available_before_run_publication():
    pinned = source()
    with mock.patch.object(server, "_active", {}), \
            mock.patch.object(server, "_system0", {"master": {"system0": "input"}}), \
            mock.patch.object(server, "SYSTEM0_BY_ID", {"input": {}}), \
            mock.patch.object(server, "SYSTEM0_REGISTRY", SimpleNamespace(connections={
                "input": {"id": "input", "motion_addr": "input:1"}})), \
            mock.patch.object(server, "SYSTEM0_SELECTION_ERROR", ""), \
            mock.patch("rap_discovery.describe_input", return_value={}), \
            mock.patch("cerebellum_robot.rap_control.plan", return_value={}) as plan:
        runtime._rap_control_plan(execution_source=pinned)
    assert plan.call_args.args[1]["connection"]["motion_addr"] == pinned.motion_addr


def test_vla_frame_for_g_does_not_read_legacy_pair_or_desktop():
    with mock.patch.object(server.motion_client, "stub_raw", side_effect=AssertionError("unexpected RPC")):
        assert runtime._vla_rap_pose_frame(execution_source=source()) is None


def test_world_frame_policy_requires_explicit_calibration_not_current_home_samples():
    pinned = source({"descriptor": {"motion_contract": "rap://robodojo/move-eef/v2"}})
    with mock.patch.object(server.motion_client, "stub_raw", side_effect=AssertionError("guessed calibration")):
        with pytest.raises(ValueError, match="calibration"):
            runtime._vla_rap_pose_frame(execution_source=pinned)


def test_declared_vla_frame_is_copied_without_mutating_profile():
    frame = {"world_from_vla": {side: {"rotation": [0, 0, 0, 1], "translation": [1, 2, 3]}
                                for side in ["left", "right"]}, "source": "explicit-calibration"}
    pinned = source({"vla_rap_pose_frame": frame, "descriptor": {}})
    result = runtime._vla_rap_pose_frame(execution_source=pinned)
    assert result == frame
    result["world_from_vla"]["left"]["translation"][0] = 99
    assert pinned.profile_copy()["vla_rap_pose_frame"] == frame


@pytest.mark.parametrize("rotation", [[0, 0, 0, 0], [0, 0, float("nan"), 1], [0, 1]])
def test_invalid_declared_frame_is_rejected(rotation):
    frame = {"world_from_vla": {side: {"rotation": rotation, "translation": [0, 0, 0]}
                                for side in ["left", "right"]}}
    with pytest.raises(ValueError, match="calibration"):
        runtime._vla_rap_pose_frame(execution_source=source({"descriptor": {}, "vla_rap_pose_frame": frame}))


def test_launcher_discards_inherited_model_frame_in_observation_mode(monkeypatch, tmp_path):
    class Checkpoint(Exception):
        pass
    environment = {"CEREBELLUM_VLA_RAP_POSE_FRAME": json.dumps({"stale": True})}
    monkeypatch.setattr(server, "RUNS_ROOT", str(tmp_path))
    monkeypatch.setattr(server, "_SENTINEL_TMP", str(tmp_path))
    monkeypatch.setattr(server, "_source_env", lambda **kwargs: environment)
    frame = mock.Mock(side_effect=AssertionError("observe must not resolve a model frame"))
    monkeypatch.setattr(server, "_vla_rap_pose_frame", frame)
    monkeypatch.setattr(server, "_write_follow_config", mock.Mock(side_effect=Checkpoint))
    pinned = source()
    with pytest.raises(Checkpoint):
        run_launch._launch_run("observation", 1, "", "", pinned.task_id,
            run_mode="watcher", watcher_scheme="none", admitted_system0=pinned.machine_id,
            admitted_profile=pinned.profile_copy(), admitted_motion_addr=pinned.motion_addr,
            admitted_media_stream_base="")
    assert "CEREBELLUM_VLA_RAP_POSE_FRAME" not in environment
    frame.assert_not_called()


def test_vla_backend_matches_admitted_profile_before_active_publication(monkeypatch):
    profile = {'descriptor': {'rpc_service': 'rap.v3.RAP',
        'motion_contract': 'rap://motion/dual-arm-ee-trajectory/v1',
        'rap_capabilities': [dict(instance_id=side,capability='follow_trajectory',
            definition=dict(kind='action',semantics=dict(layout='xyz_rpy_gripper'),
                input=dict(properties=dict(control_dt_s=dict(minimum=.005),interpolation=dict(maximum=20)))))
            for side in ('left','right')],
        'cameras': [{'id': f'camera_{slot}'} for slot in ['front', 'left', 'right']]}}
    options = [{'id': 'eef', 'transport': 'harrix-msgpack'},
               {'id': 'joints', 'transport': 'openpi-joint14'}]
    host = SimpleNamespace(_active={}, _system0={'system0': 'original'},
        SYSTEM0_SELECTION_ERROR='stale legacy anchor',
        SYSTEM0_BY_ID={'original': {'discovery_error': 'stale registry'}},
        SYSTEM0_REGISTRY=SimpleNamespace(errors={'original': 'stale registry'}),
        _vla_backends=lambda: {'options': options, 'default': 'joints'},
        _vla_supports_system0=system0._vla_supports_system0,
        _system0_vla_options=system0._system0_vla_options)
    monkeypatch.setattr(system0, '_srv', lambda: host)
    assert system0._system0_vla_backend('original', 'eef', profile=profile) == 'eef'
    assert system0._system0_vla_backend('original', 'eef') == ''
    profile['descriptor']['cameras'].pop()
    assert system0._system0_vla_backend('original', 'eef', profile=profile) == ''
