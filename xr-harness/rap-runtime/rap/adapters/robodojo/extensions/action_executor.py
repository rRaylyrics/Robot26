"""RAP-owned execution extracted from official EvalEnv; see NOTICE.

Joint interpolation matches the pinned official implementation. EEF path
planning and physical collision checks are RAP extensions.
"""
from copy import deepcopy
import numpy as np


class NativeActionExecutor:
    def get_action_type(self, action):
        action_type = []
        for robot in self.robot_manager.robot_list:
            if robot.type != "target":
                continue
            key_name = self.robot_manager.process_name(robot.arm_name)
            if key_name in action.keys() and "joint" not in action_type:
                action_type.append("joint")
            key_name = f"{robot.arm_name.split('_')[0]}_ee_pose"
            if key_name in action.keys() and "ee" not in action_type:
                action_type.append("ee")
        if len(action_type) == 0:
            raise ValueError(f"Cannot infer action type from action dict keys: {action.keys()}")
        if len(action_type) > 1:
            raise ValueError(f"Multiple action types found in action dict keys: {action.keys()}")
        return action_type[0]


    def process_control_info(self, control_info, env_idx):
        """Expand one-step `control_info` into a per-step control sequence.

        This method returns a list with `interpolation_nums` control dicts
        (deep copies of the input), then overwrites arm/gripper positions
        frame by frame:

        - First 80% (floor) steps: linear interpolation from current state
            to target state.
        - Last 20% steps: hold the target state.

        Notes:
        - Arm joints are interpolated in joint space.
        - For grippers, interpolation is done on the primary scalar opening,
            then mapped to mimic joints.
        - Gripper values are clamped to `robot.gripper_scale` to avoid
            out-of-range commands.

        Args:
                control_info: One-step target control dict for a single env.
                env_idx: Environment index used to read current robot states.

        Returns:
                List[dict]: A control sequence of length `interpolation_nums`.
        """
        interpolation_nums = int(self.obs_manager.collect_interval)
        if interpolation_nums <= 0:
            return [deepcopy(control_info)]

        control_info_list = [deepcopy(control_info) for _ in range(interpolation_nums)]
        for robot in self.robot_manager.robot_list:
            if robot.type != "target":
                if hasattr(self, "support_arm_action") and len(self.support_arm_action[env_idx]) > 0:
                    for i in range(interpolation_nums):
                        if len(self.support_arm_action[env_idx]) == 0:
                            break
                        control_info_list[i].update(self.support_arm_action[env_idx][0])
                        self.support_arm_action[env_idx].pop(0)

            key_name = self.robot_manager.process_name(robot.arm_name)
            if key_name in control_info.keys():
                position = control_info[key_name]["position"]
                current_position = self.robot_manager.get_joint(robot, env_idx_list=[env_idx])[env_idx]
                if current_position is not None:
                    interp_count = int(np.floor(interpolation_nums * 0.8))

                    current_arr = np.array(current_position)
                    target_arr = np.array(position)

                    for i in range(interp_count):
                        alpha = (i + 1) / (interp_count + 1)
                        interp_pos = (1 - alpha) * current_arr + alpha * target_arr
                        control_info_list[i][key_name]["position"] = interp_pos.tolist()

                    for i in range(interp_count, interpolation_nums):
                        control_info_list[i][key_name]["position"] = target_arr.tolist()

            key_name = self.robot_manager.process_name(robot.gripper_name)
            if key_name in control_info.keys() and robot.ee_type == "gripper":
                position = control_info[key_name]["position"][0]
                current_position = self.robot_manager.get_end_effector_real_val(robot, env_idx_list=[env_idx])[
                    env_idx
                ][0]
                if current_position is not None:
                    interp_count = int(np.floor(interpolation_nums * 0.8))

                    scale = robot.gripper_scale
                    for i in range(interp_count):
                        alpha = (i + 1) / (interp_count + 1)
                        interp_pos = (1 - alpha) * current_position + alpha * position
                        interp_pos = np.clip(interp_pos, scale[0], scale[1])
                        vals = [
                            interp_pos,
                            interp_pos * robot.gripper_move["mimic"][1] + robot.gripper_move["mimic"][2],
                        ]
                        control_info_list[i][key_name]["position"] = vals

                    position = np.clip(position, scale[0], scale[1])
                    vals = [
                        position,
                        position * robot.gripper_move["mimic"][1] + robot.gripper_move["mimic"][2],
                    ]
                    for i in range(interp_count, interpolation_nums):
                        control_info_list[i][key_name]["position"] = vals

        return control_info_list


    def validate_action_dict(self, action_dict: dict) -> None:
        """Validate that a policy action dict uses the expected per-arm keys
        and per-key dimensions for this robot.

        Args:
            action_dict: action mapping returned by the policy. Single-arm
                robots use unprefixed keys (e.g. ``arm_joint_state``,
                ``ee_pose``); bi-manual robots use ``left_``/``right_`` prefixes.

        Raises:
            ValueError: unexpected keys, forbidden prefixes, or wrong dimensions.
            TypeError: a value is not array-like.
        """
        arm_dims = deepcopy(self.robot_action_dim_info["arm_dim"])
        ee_dims = deepcopy(self.robot_action_dim_info["ee_dim"])

        if len(arm_dims) != len(ee_dims):
            raise ValueError(
                f"robot_action_dim_info mismatch: len(arm_dim)={len(arm_dims)} != len(ee_dim)={len(ee_dims)}"
            )

        arm_count = len(arm_dims)

        if arm_count == 1:
            expected = {
                "arm_joint_state": arm_dims[0],
                "ee_joint_state": ee_dims[0],
                "ee_pose": 7,
                "tcp_pose": 7,
                "delta_ee_pose": 7,
            }
            forbidden_prefixes = ("left_", "right_")

        elif arm_count == 2:
            expected = {
                "left_arm_joint_state": arm_dims[0],
                "left_ee_joint_state": ee_dims[0],
                "left_ee_pose": 7,
                "left_tcp_pose": 7,
                "left_delta_ee_pose": 7,
                "right_arm_joint_state": arm_dims[1],
                "right_ee_joint_state": ee_dims[1],
                "right_ee_pose": 7,
                "right_tcp_pose": 7,
                "right_delta_ee_pose": 7,
            }
            forbidden_prefixes = ()
        else:
            raise ValueError(f"Unsupported arm count: {arm_count}")

        if forbidden_prefixes:
            bad_prefixed_keys = [k for k in action_dict.keys() if k.startswith(forbidden_prefixes)]
            if bad_prefixed_keys:
                raise ValueError(f"Single-arm robot should not contain prefixed keys, but got: {bad_prefixed_keys}")
        unexpected_keys = [k for k in action_dict if k not in expected]
        if unexpected_keys:
            raise ValueError(f"Unexpected state keys: {unexpected_keys}")

        for key, expected_dim in expected.items():
            if key not in action_dict.keys():
                continue
            value = action_dict[key]

            if not isinstance(value, (np.ndarray, list, tuple)):
                raise TypeError(f"action_dict['{key}'] must be array-like, got {type(value)}")

            arr = np.asarray(value)

            if arr.ndim != 1:
                raise ValueError(f"action_dict['{key}'] must be 1D, got shape {arr.shape}")

            if arr.shape[0] != expected_dim:
                raise ValueError(
                    f"action_dict['{key}'] dim mismatch: expected {expected_dim}, got shape {arr.shape}"
                )


    def step(self, env_idx_list, decimation=1):
        meta_control_list = self.robot_manager.control_manager.pop(env_idx_list)
        for _ in range(decimation):
            super().step(meta_control_list=meta_control_list)
            self.sim_step(render=False)


    def have_empty(self, env_idx_list=None):
        if env_idx_list is None:
            env_idx_list = list(range(self.num_envs))
        return len(self.get_control_empty(env_idx_list=env_idx_list)) != 0


    def get_control_empty(self, env_idx_list=None):
        if env_idx_list is None:
            env_idx_list = list(range(self.num_envs))
        return self.robot_manager.control_manager.get_empty(env_idx_list=env_idx_list)


    def prepare_action(self, action, env_idx, robots=None):
        """Convert an action without enqueueing, advancing physics, or spending budget.

        Return native controls and raw IK results so callers can reject an
        unsuccessful or invalid solution before moving either arm.
        """
        self.validate_action_dict(action)
        action_type = self.get_action_type(action)
        robots = self.robot_manager.robot_list if robots is None else robots
        ik_results = {}
        control_info = dict()
        if action_type == "joint":
            for robot in robots:
                if robot.type != "target":
                    continue
                key_name = self.robot_manager.process_name(robot.arm_name)
                control_info[key_name] = {
                    "position": action[key_name],
                }

                key_name = self.robot_manager.process_name(robot.gripper_name)
                if robot.ee_type == "gripper":
                    val = deepcopy(action[key_name][0])
                    val = np.clip(val, 0, 1)
                    if robot.gripper_move["sign"] == 1:
                        val = val * (robot.gripper_scale[1] - robot.gripper_scale[0]) + robot.gripper_scale[0]
                    else:
                        val = (1 - val) * (
                            robot.gripper_scale[1] - robot.gripper_scale[0]
                        ) + robot.gripper_scale[0]
                    vals = [
                        val,
                        val * robot.gripper_move["mimic"][1] + robot.gripper_move["mimic"][2],
                    ]
                    control_info[key_name] = {"position": vals}
                elif robot.ee_type == "hand":
                    control_info[key_name] = {
                        "position": action[key_name],
                    }
                else:
                    pass
        elif action_type == "ee":
            for robot in robots:
                if robot.type != "target":
                    continue
                name = robot.arm_name.split("_")[0]
                key_name = f"{name}_ee_pose"
                obs_name = self.robot_manager.process_name(robot.arm_name)
                target_pose = action[key_name]
                ik_result = self.robot_manager.solve_ik(
                    target_pose=target_pose,
                    env_idx=env_idx,
                    robot=robot,
                )
                ik_results[robot.arm_name] = ik_result
                if ik_result["status"] == "Success":
                    control_info[obs_name] = {
                        "position": ik_result["joint_value"],
                    }

                key_name = self.robot_manager.process_name(robot.gripper_name)
                if robot.ee_type == "gripper":
                    val = deepcopy(action[key_name][0])
                    val = np.clip(val, 0, 1)
                    if robot.gripper_move["sign"] == 1:
                        val = val * (robot.gripper_scale[1] - robot.gripper_scale[0]) + robot.gripper_scale[0]
                    else:
                        val = (1 - val) * (
                            robot.gripper_scale[1] - robot.gripper_scale[0]
                        ) + robot.gripper_scale[0]
                    vals = [
                        val,
                        val * robot.gripper_move["mimic"][1] + robot.gripper_move["mimic"][2],
                    ]
                    control_info[key_name] = {"position": vals}
                elif robot.ee_type == "hand":
                    control_info[key_name] = {
                        "position": action[key_name],
                    }
                else:
                    pass
        return control_info, ik_results

    def execute_control_info(self, controls, env_idx_list):
        """Run native interpolation and the native queue, without episode bookkeeping."""
        if len(controls) != len(env_idx_list):
            raise ValueError("controls and environment indices must have equal length")
        sequences = [self.process_control_info(control, env_idx)
                     for control, env_idx in zip(controls, env_idx_list)]
        self.execute_control_sequence(sequences, env_idx_list)

    def prepare_eef_path(self, target_pose, env_idx, robot):
        """Delegate planning to official cuRobo without advancing physics."""
        rm = self.robot_manager
        current = rm.get_joint(robot, env_idx_list=[env_idx])[env_idx]
        return rm.planner[robot.robot_name].plan_path(
            current, target_pose, deepcopy(robot.entity_origin_pose))

    def execute_control_sequence(self, sequences, env_idx_list):
        """Execute already time-sampled controls, without re-interpolation.

        Planned arm waypoints/velocities must be preserved at the physics dt.
        Equal lengths keep the native multi-environment queue synchronized.
        """
        if len(sequences) != len(env_idx_list) or not sequences:
            raise ValueError("sequences and environment indices must have equal nonzero length")
        if not sequences[0] or any(len(s) != len(sequences[0]) for s in sequences):
            raise ValueError("control sequences must have equal nonzero length")
        self.robot_manager.control_manager.push(env_idx_list, sequences)
        while not self.have_empty(env_idx_list):
            self.step(env_idx_list=env_idx_list)
            if self.physx_monitor_enabled:
                self._check_physx_broken_envs()
                self._check_endpose_finite(env_idx_list)
