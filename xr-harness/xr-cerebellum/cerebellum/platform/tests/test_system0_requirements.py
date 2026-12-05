"""system0_requirements：主/从侧能力需求表（rap_control.plan 的 UI 同口径镜像）。

覆盖：instance-id 前缀匹配（桌面 runtime 家族不声明 arm_role）、声明语义优先、
缺失清单如实列出、follow 变体、率下限、夹爪/跟随门控。
"""
from __future__ import annotations

import copy
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import system0_requirements as req  # noqa: E402


def state_cap(instance_id, **semantics):
    base = {"position_unit": "m", "angle_unit": "rad", "gripper_unit": "rad",
            "pose_format": "xyz_xyzw", "max_rate_hz": 20}
    base.update(semantics)
    return {"instance_id": instance_id, "capability": "state",
            "definition": {"kind": "state", "profile": req.STATE_PROFILE,
                           "semantics": base}}


def trajectory_cap(instance_id, group, **semantics):
    base = {"layout": "xyz_rpy_gripper", "max_position_step_m": .08,
            "max_rotation_step_rad": 1.04, "gripper_range": [0, 4],
            "target_groups": [group]}
    base.update(semantics)
    return {"instance_id": instance_id, "capability": "follow_trajectory",
            "definition": {"kind": "action", "profile": req.TRAJECTORY_PROFILE,
                           "semantics": base,
                           "input": {"properties": {
                               "control_dt_s": {"minimum": .005},
                               "interpolation": {"maximum": 9}}}}}


def hand_guiding_cap(instance_id):
    return {"instance_id": instance_id, "capability": "hand_guiding",
            "definition": {"kind": "action", "profile": req.HAND_GUIDING_PROFILE}}


def gripper_cap(instance_id):
    return {"instance_id": instance_id, "capability": "set_gripper_position",
            "definition": {"kind": "action", "profile": req.GRIPPER_PROFILE}}


MASTER_ARMS = ["master_left", "master_right"]
SLAVE_ARMS = ["slave_left", "slave_right"]
FULL_SLAVE_GROUP = [*SLAVE_ARMS]


def descriptor(caps):
    return {"runtime_id": "runtime", "rap_capabilities": caps}


def master_descriptor(follow=False, rate=20):
    caps = [state_cap(arm) for arm in MASTER_ARMS]
    if follow:
        caps += [trajectory_cap(arm, MASTER_ARMS) for arm in MASTER_ARMS]
    else:
        caps += [hand_guiding_cap(arm) for arm in MASTER_ARMS]
    if rate != 20:
        for cap in caps[:2]:
            cap["definition"]["semantics"]["max_rate_hz"] = rate
    return descriptor(caps)


def slave_descriptor():
    caps = [trajectory_cap(arm, FULL_SLAVE_GROUP) for arm in SLAVE_ARMS]
    caps += [state_cap(arm) for arm in SLAVE_ARMS]
    return descriptor(caps)


class MatchTests(unittest.TestCase):
    def test_master_and_slave_satisfied_without_declared_arm_role(self):
        # 桌面 runtime 家族从不声明 arm_role：仅凭 instance_id 前缀匹配。
        master = req.match(master_descriptor(), "master")
        slave = req.match(slave_descriptor(), "slave")
        self.assertTrue(master["ok"], master["missing"])
        self.assertTrue(slave["ok"], slave["missing"])
        self.assertEqual(master["rate_hz"], 20)
        self.assertTrue(all(item["satisfied"] for item in master["requirements"]))

    def test_declared_semantics_override_the_instance_id_prefix(self):
        caps = [state_cap(arm) for arm in MASTER_ARMS]
        caps += [hand_guiding_cap(arm) for arm in MASTER_ARMS]
        # 旧 arm_role 是历史属性提示，不能让另一个应用角色丢失能力。
        caps[0]["definition"]["semantics"].update(arm_role="slave", side="left")
        report = req.match(descriptor(caps), "master")
        self.assertTrue(report["ok"])
        self.assertNotIn("state.left", report["missing"])
        # 同一状态也能供从侧读取；没有轨迹能力才会缺从侧动作。
        slave_report = req.match(descriptor(caps), "slave")
        self.assertFalse(slave_report["ok"])
        self.assertNotIn("state.left", slave_report["missing"])

    def test_missing_capabilities_are_listed_with_reasons(self):
        report = req.match(descriptor([]), "master")
        self.assertFalse(report["ok"])
        # 空能力表连主侧 state 都没有，率取缺省封顶 20，不额外抱怨 rate。
        # hand_guiding 是可选项：只列必需项，原生手引导缺失不阻塞可用性。
        self.assertEqual(set(report["missing"]), {"state.left", "state.right"})
        optional = {item["key"] for item in report["requirements"]
                    if item.get("optional") and not item["satisfied"]}
        self.assertEqual(optional, {"hand_guiding.left", "hand_guiding.right"})
        detail = next(item["detail"] for item in report["requirements"] if item["key"] == "state.left")
        self.assertIn("缺少", detail)
        self.assertIn(req.STATE_PROFILE, detail)

    def test_unit_and_pose_format_violations_are_reported(self):
        caps = [state_cap(arm, position_unit="mm") for arm in MASTER_ARMS]
        caps += [hand_guiding_cap(arm) for arm in MASTER_ARMS]
        report = req.match(descriptor(caps), "master")
        self.assertFalse(report["ok"])
        self.assertTrue(all("position_unit" in item["detail"]
                            for item in report["requirements"] if item["key"].startswith("state.")))

    def test_master_rate_floor_rejects_slow_state_streams(self):
        report = req.match(master_descriptor(rate=5), "master")
        self.assertFalse(report["ok"])
        self.assertIn("rate", report["missing"])
        self.assertEqual(report["rate_hz"], 5)

    def test_slave_rate_is_not_enforced_outside_follow_mode(self):
        caps = slave_descriptor()["rap_capabilities"]
        for cap in caps[-2:]:
            cap["definition"]["semantics"]["max_rate_hz"] = 5
        report = req.match(descriptor(caps), "slave")
        # plan() 的非 follow 路径只对主侧状态流执行频率下限。
        self.assertTrue(report["ok"], report["missing"])

    def test_follow_mode_requires_master_trajectory_output(self):
        self.assertTrue(req.master_follow_supported(master_descriptor(follow=True)))
        report = req.match(master_descriptor(), "master", follow=True)
        self.assertFalse(report["ok"])
        self.assertIn("trajectory.left", report["missing"])
        self.assertTrue(report["follow"])

    def test_slave_rejects_missing_target_group_and_bad_schema(self):
        caps = [trajectory_cap(arm, ["other_pair"]) for arm in SLAVE_ARMS]
        caps += [state_cap(arm) for arm in SLAVE_ARMS]
        report = req.match(descriptor(caps), "slave")
        self.assertFalse(report["ok"])
        self.assertIn("trajectory.target_groups", report["missing"])
        # Motion step limits are optional SDK metadata and no longer gate
        # availability; a missing required action schema still does.
        caps[0]["definition"]["input"] = {}
        report = req.match(descriptor(caps), "slave")
        self.assertIn("trajectory.left", report["missing"])

    def test_unknown_side_rejected(self):
        with self.assertRaises(ValueError):
            req.match({}, "third")


class FeatureGateTests(unittest.TestCase):
    def test_gripper_supported_needs_both_slave_arms(self):
        self.assertFalse(req.gripper_supported(slave_descriptor()))
        caps = slave_descriptor()["rap_capabilities"] + [gripper_cap(arm) for arm in SLAVE_ARMS]
        self.assertTrue(req.gripper_supported(descriptor(caps)))

    def test_state_rate_hz_reports_the_usable_pair_rate(self):
        self.assertEqual(req.state_rate_hz(slave_descriptor(), "slave"), 20)
        caps = slave_descriptor()["rap_capabilities"]
        caps[-1]["definition"]["semantics"]["max_rate_hz"] = 12
        self.assertEqual(req.state_rate_hz(descriptor(caps), "slave"), 12)
        self.assertEqual(req.state_rate_hz(descriptor([]), "slave"), 20)  # 缺省封顶


if __name__ == "__main__":
    unittest.main()


def neutral_descriptor(native=False, grippers=True):
    ids = ["arm1", "arm2"]
    caps = []
    devices = []
    for ident in ids:
        devices.append(dict(instance_id=ident, type="arm", parent_id="robot"))
        state = state_cap(ident, side='left' if ident == 'arm1' else 'right')
        if native:
            state["definition"]["profile"] = "rap://robodojo/arm-state/v2"
            state["definition"]["semantics"].update(gripper_unit="normalized_0_1", gripper_range=[0,1],
                vla_gripper_field="gripper_native")
            action = {"instance_id": ident, "capability": "move_eef", "definition": {
                "kind": "action", "profile": "rap://robodojo/move-eef/v2", "semantics": {
                    "pose_format": "xyz_xyzw", "position_unit": "m", "gripper_unit": "normalized_0_1",
                    "gripper_range": [0,1], "synchronous_targets": True},
                "input": {"properties": {"target_pose": {}, "gripper": {}}}}}
        else:
            action = trajectory_cap(ident, ids, position_unit="m", angle_unit="rad", gripper_unit="rad")
        caps.extend([state, action])
        if grippers:
            grip = gripper_cap(ident+".gripper")
            grip["definition"]["profile"] = "rap://robodojo/set-gripper/v2"
            caps.append(grip)
            devices.append(dict(instance_id=ident+".gripper", type="gripper", parent_id=ident))
    return {**descriptor(caps), "rap_devices": devices}


def test_neutral_pair_is_slave_without_slave_prefix():
    for native in (False, True):
        desc = neutral_descriptor(native)
        report = req.match(desc, "slave")
        assert report["ok"], report
        assert {t["instance_id"] for t in report["state_targets"]} == {"arm1", "arm2"}
        assert req.gripper_supported(desc)
        # 读得到臂状态不等于支持原生手引导：它列为可选缺失，但不判不可用。
        master = req.match(desc, "master")
        assert "hand_guiding.left" not in master["missing"]
        assert {item["key"] for item in master["requirements"]
                if item.get("optional") and not item["satisfied"]} == {
                    "hand_guiding.left", "hand_guiding.right"}


def test_gripper_is_optional_and_duplicate_arms_are_not_guessed():
    desc = neutral_descriptor(True, grippers=False)
    assert req.match(desc, "slave")["ok"]
    assert not req.gripper_supported(desc)
    duplicate = copy.deepcopy(desc["rap_capabilities"][0])
    duplicate["instance_id"] = "spare_left"
    desc["rap_capabilities"].append(duplicate)
    desc["rap_devices"].append(dict(instance_id="spare_left", type="arm", semantics={"side": "left"}))
    assert "state.left" in req.match(desc, "slave")["missing"]


def _without_motion_step_metadata(desc):
    for cap in desc["rap_capabilities"]:
        if cap["capability"] == "follow_trajectory":
            cap["definition"]["semantics"].pop("max_position_step_m", None)
            cap["definition"]["semantics"].pop("max_rotation_step_rad", None)
    return desc


def test_availability_does_not_require_optional_motion_step_metadata():
    report = req.match(_without_motion_step_metadata(slave_descriptor()), "slave")
    assert report["ok"], report["missing"]


def test_availability_still_rejects_bad_schema_and_units_without_step_metadata():
    desc = _without_motion_step_metadata(slave_descriptor())
    desc["rap_capabilities"][0]["definition"]["input"] = {}
    report = req.match(desc, "slave")
    assert not report["ok"] and "trajectory.left" in report["missing"]

    desc = _without_motion_step_metadata(slave_descriptor())
    for cap in desc["rap_capabilities"]:
        if cap["capability"] == "state":
            cap["definition"]["semantics"]["position_unit"] = "mm"
    report = req.match(desc, "slave")
    assert not report["ok"]


def test_explicit_malformed_motion_step_metadata_is_not_available():
    for key in ("max_position_step_m", "max_rotation_step_rad"):
        for bad in (0, -1.0, float("inf"), float("nan"), True, "0.1"):
            desc = slave_descriptor()
            for cap in desc["rap_capabilities"]:
                if cap["capability"] == "follow_trajectory":
                    cap["definition"]["semantics"][key] = bad
            report = req.match(desc, "slave")
            assert not report["ok"], (key, bad, report["missing"])


def test_modern_desktop_haptic_inputs_and_vendor_gripper_contracts():
    desc = neutral_descriptor(False)
    # Four physical arms are selected by class and side; no hardware role IDs.
    desc['rap_devices'] = []
    desc['rap_capabilities'] = []
    for ordinal, side in enumerate(('left', 'right'), 1):
        for ident, kind in ((f'arm{ordinal}', 'follower'), (f'arm{ordinal+2}', 'haptic')):
            desc['rap_devices'].append(dict(instance_id=ident, type='arm', semantics=dict(side=side, **{'class':kind})))
            state = state_cap(ident, position_unit='m', pose_format='xyz_xyzw', gripper_unit='rad')
            state['definition']['semantics'].update(side=side)
            state['definition']['output'] = {'properties': {'end_pose': {}, 'joints_pos': {}}}
            desc['rap_capabilities'].append(state)
            if kind == 'haptic':
                guide = hand_guiding_cap(ident)
                guide['definition']['profile'] = 'rap://desktop/motion/arm-hand-guiding/device/v2'
                desc['rap_capabilities'].append(guide)
            else:
                grip = gripper_cap(ident)
                grip['definition']['profile'] = 'rap://desktop/motion/arm-gripper-position/device/v2'
                desc['rap_capabilities'].append(grip)
    modes = req.input_modes(desc)
    assert modes['handles'] and modes['default'] == 'handles'
    assert modes['source_roles'] == []  # Device classes do not become hardware roles.
    assert req.gripper_supported(desc)
