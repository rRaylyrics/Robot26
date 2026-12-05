"""T1 empirical guard tests on the real unified-v3 code (d3161629+).

These pin the ACTUAL native admission behavior, refuting the stale-linh
workflow agent's claim that the identifiers do not exist. Verified against
the source-of-truth worktree, not a 259-commit-old baseline.

Covers:
  - _native_vla_contract_error: single-arm UR (move_joints) honestly rejected
    without fabricating a 14-D dual-arm contract; dual-arm follow_trajectory
    admitted; move_eef NOT aliased to follow_trajectory.
  - native manual teleop: admission passes the native execution_source to
    _teleop_start (capability judged by rap_control.plan, NOT the legacy
    teleop_available flag, which only gates native_target is None).
"""
from __future__ import annotations

import copy
import pathlib
import sys
from data_sources.run_source import _freeze
from types import SimpleNamespace
from unittest import mock

import pytest

PLATFORM = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM))

import server  # noqa: E402,F401  (admission imports resolve against this module)
from domains import run_admission  # noqa: E402
from domains.run_admission import _native_vla_contract_error, _native_model_contract_error  # noqa: E402


def _traj_cap(instance, layout="xyz_rpy_gripper"):
    return {
        "instance_id": instance,
        "capability": "follow_trajectory",
        "definition": {
            "kind": "action",
            "semantics": {"layout": layout},
            "input": {"properties": {
                "control_dt_s": {"minimum": 0.02},
                "interpolation": {"maximum": 1.0}}},
        },
    }


def _profile(caps):
    return {"descriptor": {"rap_capabilities": copy.deepcopy(caps)}}


def test_single_arm_ur_move_joints_is_honestly_rejected_not_aliased():
    """UR (move_joints/joint_command only) must NOT get a fabricated VLA contract."""
    profile = _profile([
        {"instance_id": "arm1", "capability": "move_joints",
         "definition": {"kind": "action", "semantics": {},
                        "input": {"properties": {}}}},
        {"instance_id": "arm1", "capability": "joint_command",
         "definition": {"kind": "action", "semantics": {},
                        "input": {"properties": {}}}},
    ])
    error = _native_vla_contract_error(profile)
    assert "follow_trajectory" in error
    assert "move_eef" in error  # explains it will not be aliased


def test_dual_arm_follow_trajectory_is_admitted():
    profile = _profile([_traj_cap("arm1"), _traj_cap("arm2")])
    assert _native_vla_contract_error(profile) == ""


def test_move_eef_is_not_aliased_to_follow_trajectory():
    profile = _profile([
        {"instance_id": inst, "capability": "move_eef",
         "definition": {"kind": "action", "semantics": {"layout": "xyz_rpy_gripper"},
                        "input": {"properties": {}}}}
        for inst in ("arm1", "arm2")
    ])
    assert _native_vla_contract_error(profile)


def test_wrong_layout_is_rejected():
    profile = _profile([_traj_cap("arm1", layout="joint7"),
                        _traj_cap("arm2", layout="joint7")])
    error = _native_vla_contract_error(profile)
    assert "layout" in error


def test_missing_control_dt_is_rejected():
    cap = _traj_cap("arm1")
    del cap["definition"]["input"]["properties"]["control_dt_s"]
    profile = _profile([cap, _traj_cap("arm2")])
    error = _native_vla_contract_error(profile)
    assert "control_dt_s" in error


def test_checkpoint_profile_requires_native_frame_and_normalized_target_declaration():
    option = {'profile': {'pose_reference': 'init_ee_pose', 'gripper_convention': 'native',
        'gripper_calibration': {'encoding': 'linear_opening', 'direction': 'positive_opens',
            'arms': [{'closed': -.9, 'open': .9}, {'closed': -.7, 'open': .7}]}}}
    cap = _traj_cap('arm1')
    cap['definition']['input']['properties']['cmd_frame'] = {'enum': ['init_ee_pose']}
    cap['definition']['semantics'].update(gripper_normalization=('official normalized gripper target: 0 closed, 1 open; the official action manager maps it to its raw joint range'), gripper_closed=0, gripper_open=1.89)
    cap['parameters'] = {'policy_init_ee_pose_supported': True}
    cap2 = copy.deepcopy(cap)
    cap2['instance_id'] = 'arm2'
    native = {'devices': [{'instance_id': 'arm1', 'type': 'arm'},
                          {'instance_id': 'arm2', 'type': 'arm'}],
              'capabilities': [cap, cap2]}
    profile = {'descriptor': {'native_view': native}}
    assert _native_model_contract_error(profile, option) == ''
    cap['parameters']['policy_init_ee_pose_supported'] = False
    assert 'reset reference' in _native_model_contract_error(profile, option)
    cap['parameters']['policy_init_ee_pose_supported'] = True
    cap['definition']['input']['properties']['cmd_frame'] = {'enum': ['environment_world']}
    assert 'model frame' in _native_model_contract_error(profile, option)
    cap['definition']['input']['properties']['cmd_frame'] = {'enum': ['init_ee_pose']}
    cap['definition']['semantics']['gripper_normalization'] = 'unknown'
    assert 'normalized [0,1]' in _native_model_contract_error(profile, option)
    desktop = {'profile': {'state': {'left_key': 'follow1_pos', 'right_key': 'follow2_pos'}}}
    cap['definition']['semantics']['gripper_normalization'] = normalized = (
        'official normalized gripper target: 0 closed, 1 open; '
        'the official action manager maps it to its raw joint range')
    assert 'explicit model gripper/frame' in _native_model_contract_error(profile, desktop)


def test_native_protocol_shape_and_summary_shape_are_both_supported():
    option = {'profile': {'pose_reference': 'init_ee_pose', 'gripper_convention': 'native',
        'gripper_calibration': {'encoding': 'linear_opening', 'direction': 'positive_opens',
            'arms': [{'closed': -.9, 'open': .9}, {'closed': -.7, 'open': .7}]}}}
    cap = _traj_cap('arm1')
    cap['definition']['input']['properties']['cmd_frame'] = {'enum': ['init_ee_pose']}
    cap['definition']['semantics'].update(gripper_normalization=(
        'official normalized gripper target: 0 closed, 1 open; '
        'the official action manager maps it to its raw joint range'),
        gripper_closed=0, gripper_open=1.89)
    cap['parameters'] = {'policy_init_ee_pose_supported': True}
    cap2 = copy.deepcopy(cap)
    cap2['instance_id'] = 'arm2'
    devices = [{'instance_id': 'arm1', 'type': 'arm'}, {'instance_id': 'arm2', 'type': 'arm'}]
    # Live protocol declarations use devices/capabilities, not the legacy
    # rap_devices/rap_capabilities summary. Do not mistake the capability
    # summary {"joint_zero_available": true} for a complete capability list.
    protocol = {'descriptor': {'native_view': {
        'protocol_version': '3', 'devices': devices, 'capabilities': [cap, cap2]}}}
    protocol['descriptor']['native_view'] = _freeze(protocol['descriptor']['native_view'])
    assert _native_model_contract_error(protocol, option) == ''
    summary = {'descriptor': {'native_view': {'joint_zero_available': True},
                              'rap_devices': devices, 'rap_capabilities': [cap, cap2]}}
    assert _native_model_contract_error(summary, option) == ''
    missing = {'descriptor': {'native_view': {'joint_zero_available': True}}}
    assert 'two declared arm' in _native_model_contract_error(missing, option)


def test_rap_control_plan_consumes_execution_source_for_teleop(monkeypatch):
    """Exercise admission instead of checking the spelling of its source."""
    from client import runtime
    marker = object()
    observed = []
    def reject(**kwargs):
        observed.append(kwargs)
        raise ValueError("stopped before motion")
    monkeypatch.setattr(runtime, "_rap_teleop", None)
    monkeypatch.setattr(runtime, "_rap_control_plan", reject)
    import pytest
    with pytest.raises(ValueError, match="stopped before motion"):
        runtime._teleop_start("test", execution_source=marker, platform_only=True)
    assert observed == [{"execution_source": marker, "prefer_native": False}]
