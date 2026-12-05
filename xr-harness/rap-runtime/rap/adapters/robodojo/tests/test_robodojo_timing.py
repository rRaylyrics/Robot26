"""Automatic action duration at the native boundary; no Isaac or live worker."""
import numpy as np
import pytest

from rap.adapters.robodojo.tests.test_robodojo_engine import engine, joint_target, target


def finish(e):
    while not e.tick()["action_complete"]:
        pass
    return e.feedback()


def test_blocked_gripper_finishes_without_claiming_contact_or_reached():
    e = engine()
    plan = e.prepare([dict(instance_id="gripper1", capability="set_gripper_position",
                          action={"position": 0})])
    result = finish(e)
    assert result["executed_steps"] == 3 < plan["required_steps"]
    assert result["planned_steps"] == plan["required_steps"]
    detail = result["feedback"]["gripper1"]
    assert not detail["gripper_reached"] and detail["grasp_status"] == "unknown"
    assert not result["target_reached"]


def test_stalled_arm_ends_at_bounded_duration_with_measured_failure():
    e = engine()
    plan = e.prepare([target(x=.1)])
    result = finish(e)
    assert result["executed_steps"] == plan["required_steps"]
    assert not result["feedback"]["arm1"]["arm_reached"]


def test_early_completion_does_not_cut_native_trajectory_short():
    e = engine()
    original = e.env.prepare_eef_path
    def long_path(*args, **kwargs):
        path = original(*args, **kwargs)
        path["position"] = np.linspace(np.zeros(6), [.1]*6, 71)
        path["velocity"] = np.zeros_like(path["position"])
        return path
    e.env.prepare_eef_path = long_path
    report = e.prepare([target()])
    result = finish(e)
    assert report["trajectory_steps"] == 7
    assert result["executed_steps"] == 9  # three stable samples, after full path
    points = [row["left_arm_joint_state"]["position"] for seq in e.sequences for row in seq]
    np.testing.assert_allclose(points[:70], e.pending["paths"]["left"]["position"])


@pytest.mark.parametrize("joints", [[.1]*6, [.8]*6])
def test_joint_command_uses_one_native_interval_without_rap_speed_limits(joints):
    e = engine()
    e._velocity_limits = lambda *args: pytest.fail("joint commands must not read RAP timing limits")
    report = e.prepare([joint_target(joints=joints)])
    assert report["required_steps"] == report["trajectory_steps"] == 1
    assert report["duration_s"] == pytest.approx(.04)
    assert not e.pending["paths"] and not e.solves
    assert e.tick()["action_complete"]
    assert e.steps == 1 and e.physics_steps == 10
    assert e.native_calls[0][0][0]["left"]["joints_pos"] == joints


def test_two_joint_targets_share_one_native_interval_including_grippers():
    e = engine()
    requests = [joint_target(), joint_target("arm2", [-.2]*6)]
    for t in requests: t["action"]["gripper"] = 0
    assert e.prepare(requests)["required_steps"] == 1
    assert e.tick()["action_complete"]
    assert len(e.native_calls) == 1 and not e.solves
    assert e.applied[0]["left"]["gripper"] == e.applied[0]["right"]["gripper"] == 0


def test_preview_and_execution_share_duration_and_episode_budget():
    e = engine()
    request = [joint_target()]
    preview = e.plan(request)
    assert preview["ok"] and not e.native_calls and e.steps == 0
    e.step_limit = preview["required_steps"] - 1
    rejected = e.plan(request)
    assert not rejected["ok"] and "remaining episode budget" in rejected["reason"]
    with pytest.raises(ValueError, match="remaining episode budget"):
        e.prepare(request)
    assert not e.native_calls and e.steps == 0
    e.step_limit = preview["required_steps"]
    assert e.prepare(request)["required_steps"] == preview["required_steps"]
    result = finish(e)
    assert result["executed_steps"] == preview["required_steps"]
    assert e.done and e.truncated


def test_track_is_one_control_interval_without_action_steps():
    e = engine()
    request = target()
    request["action"]["mode"] = "track"
    e.step_limit = 1
    assert e.prepare([request])["required_steps"] == 1
    assert e.tick()["action_complete"]
    assert e.steps == 1 and e.physics_steps == e.decimation
