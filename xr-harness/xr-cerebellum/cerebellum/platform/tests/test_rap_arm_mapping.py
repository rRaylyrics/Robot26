"""Role selection and camera slots read declared facts, never entity names."""
from cerebellum_robot.rap_arm_mapping import role_caps
from cerebellum_robot.rap_transport import _camera_slot


def _cap(ident, capability, kind, semantics=None):
    return {"instance_id": ident, "capability": capability,
            "definition": {"kind": kind, "semantics": semantics or {}}}


def _descriptor(devices, caps):
    return {"rap_devices": devices, "rap_capabilities": caps}


def test_neutral_arm_pair_can_fill_either_application_role():
    descriptor = _descriptor(
        [{"instance_id": "arm1", "type": "arm", "semantics": {"side": "left"}},
         {"instance_id": "arm2", "type": "arm", "semantics": {"side": "right"}}],
        [_cap("arm1", "state", "state", {"side": "left"}),
         _cap("arm2", "state", "state", {"side": "right"}),
         _cap("arm1", "move_joints", "action"),
         _cap("arm2", "move_joints", "action")])
    for role in ("master", "slave"):
        states = role_caps(descriptor, role)[("state", "state")]
        assert states == {"left": descriptor["rap_capabilities"][0],
                          "right": descriptor["rap_capabilities"][1]}
        actions = role_caps(descriptor, role)[("action", "move_joints")]
        assert set(actions) == {"left", "right"}


def test_desktop_hardware_class_selects_arms_without_role_names():
    descriptor = _descriptor(
        [{"instance_id": "arm1", "type": "arm", "semantics": {"side": "left", "class": "follower"}},
         {"instance_id": "arm2", "type": "arm", "semantics": {"side": "right", "class": "follower"}},
         {"instance_id": "arm3", "type": "arm", "semantics": {"side": "left", "class": "haptic"}},
         {"instance_id": "arm4", "type": "arm", "semantics": {"side": "right", "class": "haptic"}}],
        [_cap(f"arm{i}", "state", "state") for i in range(1, 5)])
    assert set(role_caps(descriptor, "slave")[("state", "state")]) == {"left", "right"}
    slave = role_caps(descriptor, "slave")[("state", "state")]
    master = role_caps(descriptor, "master")[("state", "state")]
    assert slave["left"]["instance_id"] == "arm1" and master["left"]["instance_id"] == "arm3"
    assert slave["right"]["instance_id"] == "arm2" and master["right"]["instance_id"] == "arm4"


def test_camera_view_attribute_fills_the_platform_slot():
    assert _camera_slot("camera.wrist1", {"view": "left_wrist_view"}) == "camera_left"
    assert _camera_slot("camera.wrist2", {"view": "right_wrist_view"}) == "camera_right"
    assert _camera_slot("camera.front", {"view": "primary_front_view"}) == "camera_front"


def test_native_camera_slots_are_derived_from_raw_rap_facts():
    from cerebellum.platform.system0_features import _camera_slots

    descriptor = {
        "rap_devices": [
            {"instance_id": "camera.wrist1", "type": "camera",
             "semantics": {"view": "left_wrist_view"}},
            {"instance_id": "camera.wrist2", "type": "camera",
             "semantics": {"view": "right_wrist_view"}},
        ],
        "rap_capabilities": [
            {"instance_id": "camera.front", "capability": "rgb",
             "definition": {"kind": "observation", "semantics": {}}},
            {"instance_id": "camera.wrist1", "capability": "rgb",
             "definition": {"kind": "observation", "semantics": {}}},
            {"instance_id": "camera.wrist2", "capability": "rgb",
             "definition": {"kind": "observation", "semantics": {}}},
        ],
    }
    assert _camera_slots(descriptor) == {"camera_front", "camera_left", "camera_right"}


def test_single_hardware_pair_is_available_for_either_application_role():
    # A hardware class or a legacy role hint cannot remove the only physical
    # pair from the application's other role.
    for hardware_class in ('haptic', 'follower'):
        descriptor = _descriptor(
            [{'instance_id': f'arm{i}', 'type': 'arm',
              'semantics': {'side': side, 'class': hardware_class}}
             for i, side in enumerate(('left', 'right'), 1)],
            [_cap(f'arm{i}', name, kind)
             for i in (1, 2) for name, kind in (('state', 'state'), ('move_joints', 'action'))])
        for role in ('master', 'slave'):
            groups = role_caps(descriptor, role)
            assert set(groups[('action', 'move_joints')]) == {'left', 'right'}


def test_explicit_application_arm_bindings_override_hardware_preference():
    descriptor = _descriptor(
        [{'instance_id': f'arm{i}', 'type': 'arm',
          'semantics': {'side': side, 'class': kind}}
         for i, side, kind in [(1, 'left', 'follower'), (2, 'right', 'follower'),
                               (3, 'left', 'haptic'), (4, 'right', 'haptic')]],
        [_cap(f'arm{i}', 'state', 'state') for i in range(1, 5)])
    descriptor['application_arm_bindings'] = {'master': {'left': 'arm1', 'right': 'arm2'},
                                               'slave': {'left': 'arm3', 'right': 'arm4'}}
    assert role_caps(descriptor, 'slave')[('state', 'state')]['left']['instance_id'] == 'arm3'
    assert role_caps(descriptor, 'master')[('state', 'state')]['left']['instance_id'] == 'arm1'


def test_native_routes_are_opaque_and_side_is_declared():
    from cerebellum.platform.system0_requirements import input_modes

    for routes, environment in [(("arm3", "arm4"), "physical"),
                                (("right", "model/arm"), "simulation")]:
        left, right = routes
        caps = [_cap(route, "state", "state") for route in reversed(routes)]
        for cap in caps:
            cap["definition"].update(access="read", output={"properties": {"joints_pos": {}}})
        caps[0]["parameters"] = {"side": "right"}
        if environment == "simulation":
            caps[0]["definition"]["output"]["properties"]["sim_only"] = {}
        desc = _descriptor([
            {"instance_id": right, "type": "arm", "semantics": {"environment": environment}},
            {"instance_id": left, "type": "arm", "semantics": {"side": "left"}},
        ], caps)
        desc["protocol_version"] = "3"

        states = role_caps(desc, "master")[("state", "state")]
        assert {side: cap["instance_id"] for side, cap in states.items()} == {
            "left": left, "right": right,
        }
        modes = input_modes(desc)
        assert modes["joint_source"] and not modes["pose_source"]

        desc["rap_devices"][0]["semantics"]["side"] = "left"
        assert "right" not in role_caps(desc, "master")[("state", "state")]
        assert not input_modes(desc)["joint_source"]


def test_native_alias_looking_names_do_not_supply_missing_semantics():
    routes = ("master_left", "left", "arm1")
    desc = _descriptor(
        [{"instance_id": ident, "type": "arm"} for ident in routes],
        [_cap(ident, "state", "state", {"arm_role": "master", "side": "left"}) for ident in routes],
    )
    desc["protocol_version"] = "3"
    assert role_caps(desc, "master") == {}


def test_native_ambiguous_same_class_candidates_need_explicit_binding():
    routes = ("slave_left", "extra")
    desc = _descriptor(
        [{"instance_id": ident, "type": "arm", "semantics": {"side": "left", "class": "follower"}}
         for ident in routes],
        [_cap(ident, "state", "state") for ident in routes],
    )
    desc["protocol_version"] = "3"
    assert role_caps(desc, "slave") == {}
    desc["application_arm_bindings"] = {"slave": {"left": "extra"}}
    assert role_caps(desc, "slave")[("state", "state")]["left"]["instance_id"] == "extra"
    desc["rap_capabilities"][1]["definition"]["access"] = "write"
    assert role_caps(desc, "slave") == {}
