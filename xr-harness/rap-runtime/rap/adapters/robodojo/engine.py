"""Pinned RoboDojo native API boundary. Imported only after AppLauncher starts.

Uses the RAP-owned action executor over official task classes; no policy server or old System0 dependency.
The task/observation/reward managers are native; RAP owns the one-env loop.
"""
from contextlib import suppress
from copy import deepcopy
import math
import os
from pathlib import Path
import subprocess
import time
import uuid

from .constants import (ARMS, CAMERAS, CAMERA_MOUNT, CAMERA_SIDE, CAMERA_VIEW,
                       GRIPPER_OF_ARM, SIDES, SIDE_OF_ARM,
                       action_mode, motion_arms)
from .gripper import physical_state, target_info, target_error

PINNED_REVISION = "f57e1633ffed59761bc8e568cfe7530c4b33381c"


def pose_wxyz(pose):
    norm = math.hypot(*pose[3:])
    if not norm or not all(math.isfinite(v) for v in pose):
        raise ValueError("invalid XYZ/XYZW pose")
    return list(pose[:3]) + [pose[6] / norm] + [v / norm for v in pose[3:6]]


def pose_xyzw(pose):
    values = [float(v) for v in pose]
    return values[:3] + values[4:7] + [values[3]]


def pose_error(actual, target):
    position = math.dist(actual[:3], target[:3])
    qa, qt = actual[3:], target[3:]
    dot = abs(sum(a*b for a, b in zip(qa, qt)) / (math.hypot(*qa) * math.hypot(*qt)))
    return position, 2 * math.acos(min(1.0, max(0.0, dot)))


def opening(robot, physical):
    low, high = robot.gripper_scale
    value = (float(physical) - low) / (high - low)
    return min(1.0, max(0.0, value if robot.gripper_move["sign"] == 1 else 1 - value))



class RoboDojoEngine:
    def __init__(self, app, root, output, task, seed, device):
        from importlib.metadata import version
        import numpy as np
        from omegaconf import OmegaConf
        self.np, self.OmegaConf = np, OmegaConf
        self.root, self.output, self.app = Path(root), Path(output), app
        self.simulator_version = version('isaacsim')
        self.device = device
        self.env = self.obs = None
        self.task, self.seed = task, seed
        self.episode_id = ""
        self.ready, self.error = False, ""
        self.pending = None
        self._gripper_targets = {}
        self.steps = self.physics_steps = 0
        self.success = self.done = self.terminated = self.truncated = False
        self.reward = self.score_value = 0.0
        self.score_final = False
        self.instruction = ""
        self.revision = subprocess.check_output(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()
        if self.revision != PINNED_REVISION:
            raise ValueError(f"RoboDojo {PINNED_REVISION} required; found {self.revision}. Validate a new revision before updating engine.py.")
        # Do not execute untested interactive/support-arm task logic silently.
        self.reset(seed=seed, task=task)

    def _configuration(self, task, seed):
        from utils.load_file import load_yaml
        from utils.pipeline_utils import process_config, process_randomization
        from env.seed_manager.seed_manager import SeedManager
        if task not in self.task_names():
            raise ValueError(f"task has no saved arx_x5 evaluation layouts: {task}")
        directory = self.root / "env_cfg"
        evaluation = load_yaml(str(directory / "arx_x5.yml"))
        evaluation.update(task_name=task, num_envs=1, seed=0, device_id=int(self.device.split(":")[-1]))
        cfg = {name: load_yaml(str(directory / name / (evaluation["config"][name] + ".yml")))
               for name in ("sim", "scene", "camera", "robot")}
        for camera in CAMERAS.values():
            cfg["camera"]["annotator"][camera]["distance_to_image_plane_capture"] = {
                "type": "distance_to_image_plane", "device": "cpu"}
        cfg.update(task_env=load_yaml(str(self.root / "task/RoboDojo/config" / (task + ".yml"))),
                   eval_cfg=evaluation)
        config, _ = process_config(process_randomization(self.OmegaConf.create(cfg)), task_name=task)
        config.sim.scene.num_envs = 1
        config.sim.seed = [seed]
        # Keep upstream physics device/Fabric defaults. --device selects the
        # launcher GPU; forcing CUDA physics here would change task dynamics.
        config.camera.default_frequency = evaluation["observation"]["collect_freq"]
        seeds = SeedManager(config.eval_cfg)
        seeds.init_eval()
        layout = seeds.get_seed_scene_info(seed)  # validate before replacing the current env
        return config, layout

    def task_names(self):
        return [item['id'] for item in self.task_catalog() if item['available']]

    def task_catalog(self):
        import ast
        directory = self.root / "Assets/Eval_Layout/RoboDojo/arx_x5/0"
        names = sorted({p.stem.rsplit("_", 1)[0] for p in directory.glob("*_*.json")
                        if (self.root / "task/RoboDojo/tasks" / (p.stem.rsplit("_", 1)[0] + ".py")).is_file()})
        result = []
        for name in names:
            tree = ast.parse((self.root / 'task/RoboDojo/tasks' / (name+'.py')).read_text())
            interactive = any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                and node.value.value is True and any(isinstance(target, ast.Attribute)
                    and target.attr == 'interact' and isinstance(target.value, ast.Name)
                    and target.value.id == 'self' for target in node.targets) for node in ast.walk(tree))
            result.append(dict(id=name, label=name, available=not interactive,
                **({'unavailable_reason': '任务要求交互参与，当前双臂执行器不支持'} if interactive else {})))
        return result

    def reset(self, seed=None, task="", expected_episode_id="", options=None):
        options = {} if options is None else options
        if (not isinstance(options, dict) or set(options) - {"disable_step_limit","step_limit","recording_id","frame_index"}
                or ("recording_id" in options) != ("frame_index" in options)
                or not isinstance(options.get("disable_step_limit", False), bool)
                or ("step_limit" in options and (isinstance(options["step_limit"], bool)
                    or not isinstance(options["step_limit"], (int, float))
                    or not math.isfinite(options["step_limit"])
                    or not 1 <= options["step_limit"] <= 2**53-1
                    or int(options["step_limit"]) != options["step_limit"]
                    or options.get("disable_step_limit") or "recording_id" in options))):
            raise ValueError("invalid reset options; recording_id and frame_index are required together")
        from task.RoboDojo.task_registry import load_task_class
        from env.observation_manager.obs_manager import ObsManager
        if expected_episode_id and expected_episode_id != self.episode_id:
            raise ValueError("episode_id changed; refresh Env.GetState before resetting")
        source = None
        if "recording_id" in options:
            from .replay import load_prefix
            source, drives = load_prefix(self.output, options["recording_id"], options["frame_index"],
                                         self.revision, self.simulator_version)
            original = source["env"]
            if (task and task != original["task"]) or (seed is not None and seed != original["seed"]):
                raise ValueError("task/seed conflict with recording")
            task, seed = original["task"], original["seed"]
            if options.get("disable_step_limit") is False and original["step_limit"] is None:
                raise ValueError("cannot re-enable a native budget during frame restore")
        task = task or self.task
        seed = self.seed if seed is None else seed
        if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
            raise ValueError("seed must be a nonnegative saved layout index")
        config, layout = self._configuration(task, seed)
        _, task_class = load_task_class(task)
        self.ready, self.error = False, ""
        self.pending = None
        self._gripper_targets = {}
        self._track_ik = {}
        self._track_reference = {}
        try:
            if self.env is not None and (task != self.task or not
                    self.env.scene_manager.layout_manager.can_reuse_layout(0, layout)):
                self.obs = None
                self.env.close()
                self.env = None
                self.robots = []
                import gc
                gc.collect()
            if self.env is None:
                from .extensions.action_executor import NativeActionExecutor
                from .extensions import attach_extensions
                owner = self

                class NativeEnv(NativeActionExecutor, task_class):
                    def step(self, env_idx_list, decimation=1):
                        for _ in range(decimation):
                            super().step(env_idx_list, decimation=1)
                            owner.physics_steps += 1

                self.env = NativeEnv(config, self.app)
                attach_extensions(self.env)
            env = self.env
            env.eval_seed = 0
            env.success, env.end_flag = [True], [False]
            if getattr(env, "interact", False) or any(r.type != "target" for r in env.robot_manager.robot_list):
                raise ValueError("support-arm/interactive tasks need a separate execution adapter")
            self.robots = [env.robot_manager.get_robot_by_arm_name(name + "_arm") for name in SIDES]
            if any(r is None or r.ee_type != "gripper" for r in self.robots):
                raise ValueError("this adapter requires two target arms with parallel grippers")
            env.scene_manager.layout_manager.replay = True
            env.scene_manager.layout_manager.set_saved_layout(0, layout)
            for annotator in getattr(env, "_rap_camera_params", {}).values():
                annotator.detach()
            env.reset(seed=[seed])
            self._restore_scene_gravity()
            env.scene_manager.apply_saved_poses(env_idx_list=[0])
            if not env.scene_manager.layout_manager.layout_valid[0]:
                raise RuntimeError("official layout validity check failed")
            stable, _ = env.scene_manager.layout_manager.check_layout_stability(env)
            if not stable:
                raise RuntimeError("official layout stability check failed")
            self.task, self.seed = task, seed
            self.config = config
            self.physics_dt = float(config.sim.dt)
            self.control_dt_s = 1 / float(config.eval_cfg.observation.collect_freq)
            ratio = self.control_dt_s / self.physics_dt
            if not math.isclose(ratio, round(ratio), abs_tol=1e-8):
                raise RuntimeError("official action interval must be an integer number of physics steps")
            self.decimation = int(round(ratio))
            observation = deepcopy(config.eval_cfg.observation)
            observation["save_dir"] = str(self.output)
            observation["vision"]["depth"] = True
            # RAP reads the measured arm state once alongside the camera group.
            observation["robot"] = dict(joint_states=False, world_ee_state=False)
            self.obs = ObsManager(observation, 1, self.physics_dt, task,
                                  config.eval_cfg.get("description", {}), seeds_per_env=[seed])
            self.obs.initialize(env)
            env.obs_manager = self.obs
            env.physx_monitor_enabled = False
            env.robot_action_dim_info = {"arm_dim": [len(r.arm_joints_name) for r in self.robots],
                                         "ee_dim": [1] * len(self.robots)}
            print("RAP worker: native scene ready; settling and capturing cameras", flush=True)
            from .camera_geometry import attach_render_parameters
            attach_render_parameters(env)
            # Match the official EvalEnv setup settling phase; outside the
            # episode's action budget. Render from the live physics state.
            for _ in range(10):
                env.render()
            for i in range(200):
                env.sim_step()
                if i % 5 == 0:
                    self.obs.render_for_capture()
                    self.obs.get_obs()
            rm = env.robot_manager
            rm.set_origin_endpose()
            rm.set_robot_init_state()
            env.reward_manager.init_state()
            env.run_reward()
            if hasattr(env, "get_score"):
                env.get_score()  # register task scoring rules, not a score query
            from .completion import completion_contract
            self.completion = completion_contract(env.reward_manager)
            self.instruction = str(self.obs.instruction[0])
            self.steps = self.physics_steps = 0
            self.native_step_limit = int(env.step_lim)
            self.step_limit = (None if options.get("disable_step_limit", False)
                               else int(options.get("step_limit", self.native_step_limit)))
            self.done = self.success = self.terminated = self.truncated = False
            self.reward = self.score_value = 0.0
            self.score_final = False
            self.episode_id = uuid.uuid4().hex
            self.ready = True
            self.restored_from = None
            self.last_drive = None
            self._home_joints = {}
            self.grasp_geometry = self._load_grasp_geometry()
            self.hold()
            self._home_joints = {a: v['joints_pos'] for a, v in self.arms().items()}
            if source is not None:
                self.step_limit = original["step_limit"]
                self._home_joints = {a: v["joints_pos"] for a, v in self.arms().items()}
                for drive in drives:
                    if self.done:
                        raise RuntimeError("replay terminated before the requested frame")
                    self._advance(drive)
                self._verify_frame(source)
                if options.get("disable_step_limit"):
                    self.step_limit = None
                self.restored_from = dict(recording_id=options["recording_id"],
                    frame_index=int(options["frame_index"]), episode_id=original["episode_id"])
            print(f"RAP worker: episode {self.episode_id} ready", flush=True)
            return self.env_state()
        except Exception as exc:
            self.ready, self.error = False, str(exc)
            # Never reuse a half-initialized environment (especially after a
            # task switch whose metadata still names the previous task).
            self.obs = None
            if self.env is not None:
                try:
                    with suppress(Exception):
                        self.env.close()
                finally:
                    self.env = None
            raise

    def _load_grasp_geometry(self):
        from isaacsim.core.utils.stage import get_current_stage
        from .grasp_geometry import describe_grasp, jaw_opening
        rm = self.env.robot_manager
        geometries = {arm: describe_grasp(get_current_stage(),
            rm.robot_key[rm.robot_list.index(robot)].root_physx_view.prim_paths[0],
            robot.gripper_joints_name,
            target_info(robot, 0, self._gripper_limits(robot))['effective_joint_positions_m'],
            robot.ee_link_name) for arm, robot in zip(SIDES, self.robots)}

        for arm, robot in zip(SIDES, self.robots):
            geometry = geometries[arm]
            geometry['jaw_opening']['range_m'] = sorted(jaw_opening(geometry,
                target_info(robot, u, self._gripper_limits(robot))['effective_joint_positions_m'])
                for u in (0, 1))
        return geometries

    def _restore_scene_gravity(self):
        # Native CPU reset destroys/recreates wrappers on the same prim.
        # destroy() disables live PhysX gravity without changing the USD asset.
        from pxr import PhysxSchema
        for obj in self.env.scene_manager.get_objects(env_ids=[0], object_type="rigid").values():
            disabled = PhysxSchema.PhysxRigidBodyAPI(obj.prim).GetDisableGravityAttr().Get()
            view = obj._rigid_prim_view
            (view.disable_gravities if disabled else view.enable_gravities)()

    def require_ready(self):
        if not self.ready:
            raise RuntimeError(self.error or "environment is not ready")

    def arms(self):
        from .grasp_geometry import jaw_opening
        from .camera_geometry import pose_matrix, base_references
        rm = self.env.robot_manager
        bases, body = base_references(self.env, self.robots)
        result = {}
        for arm, robot, base in zip(SIDES, self.robots, bases):
            joints = self.np.asarray(rm.get_joint(robot, [0])[0], dtype=float)
            grip = rm.get_end_effector_real_val(robot, [0])[0]
            # Official ObsManager uses the last drive target for policy state;
            # measured fingers can stop on an object or the physical limit.
            commanded_grip = rm.control_manager.prev_control[0][rm.process_name(robot.gripper_name)]["position"][0]
            physical = physical_state(robot, grip, self._gripper_limits(robot))
            physical['jaw_opening_m'] = jaw_opening(self.grasp_geometry[arm], physical['joint_positions_m'])
            pose = pose_xyzw(rm.get_real_endpose(robot, [0], is_relative=True)[0])
            if not self.np.isfinite(joints).all() or not all(math.isfinite(v) for v in pose):
                raise RuntimeError("nonfinite robot state")
            eef = pose_matrix(pose)
            tcp = eef @ self.grasp_geometry[arm]['T_eef_tcp']
            result[arm] = dict(eef_frame=arm+'.eef', T_world_eef=eef.tolist(), eef_pose=pose,
                               end_pose=tcp[:3, 3].tolist()+pose[3:], gripper=physical["opening_normalized"],
                               tcp_frame=arm + '.tcp', T_world_tcp=tcp.tolist(),
                               gripper_native=opening(robot, commanded_grip), joints_pos=joints.tolist(),
                               gripper_physical=physical,
                               T_world_base=base.tolist(),
                               spatial_reference=dict(reference_frame='environment_world', body_frame='robot_base',
                                   T_reference_body=body.tolist(), T_eef_tcp=self.grasp_geometry[arm]['T_eef_tcp'],
                                   source='same-capture loaded articulation roots; virtual midpoint with first-root axes; asset-derived EEF to grasp TCP'),
                               episode_id=self.episode_id, simulation_step=self.physics_steps)
            if getattr(self, '_home_joints', {}).get(arm):
                result[arm]['home_reference'] = dict(
                    joint_positions=list(self._home_joints[arm]), episode_id=self.episode_id,
                    joint_names=list(robot.arm_joints_name), unit='rad',
                    source='measured episode initial joints after native reset settling')
        return result

    def _command_state(self):
        # Native prev_control is feedback-limited by MetaControl, not the
        # requested target. Keep closing preload across omitted gripper inputs.
        key = (self.episode_id, self.physics_steps)
        if getattr(self, "_measured_key", None) == key:
            # Command defaults may replace the gripper field. Keep the sensor
            # snapshot unmodified for readers, recording, and tracking feedback.
            state = {arm: values.copy() for arm, values in self._measured_arms.items()}
        else:
            state = self.arms()
        for arm, values in state.items():
            values["gripper"] = self._gripper_targets.get(arm, values["gripper_native"])
        return state

    def _gripper_limits(self, robot):
        rm = self.env.robot_manager
        entity = rm.robot_key[rm.robot_list.index(robot)]
        return entity.data.joint_pos_limits[0, robot.gripper_joint_indices].detach().cpu().numpy().tolist()

    def plan(self, targets, expected_episode_id=""):
        report, _ = self._assess(targets, expected_episode_id)
        return report

    def prepare(self, targets):
        self.pending = None
        report, plan = self._assess(targets)
        if not report["ok"]:
            raise ValueError(report["reason"])
        self.pending = plan
        return report

    def _assess(self, targets, expected_episode_id=""):
        self.require_ready()
        for target in targets:
            action_mode(target["action"])
        remaining = None if self.step_limit is None else max(0, self.step_limit - self.steps)
        report = dict(ok=False, reason="", episode_id=self.episode_id, episode_step=self.steps,
                      remaining_steps=remaining, required_steps=None)
        if expected_episode_id and expected_episode_id != self.episode_id:
            return dict(report, reason="stale episode"), None
        if any(t['action'].get('expected_episode_id', self.episode_id) != self.episode_id for t in targets):
            return dict(report, reason="stale episode; no motion executed"), None
        if self.done:
            return dict(report, reason="episode is finished; reset required"), None
        try:
            plan = self._plan_batch(targets)
        except ValueError as exc:
            return dict(report, reason=str(exc)), None
        if plan["tracking"] and targets[0]["action"].get("completion") == "target_reached" and remaining:
            plan["count"] = min(plan["count"], remaining)
        required = plan["count"]
        report["required_steps"] = required
        report["trajectory_steps"] = plan["trajectory_steps"]
        report["duration_s"] = required * self.physics_dt * self.decimation
        if remaining is not None and required > remaining:
            return dict(report, reason=f"planned action requires up to {required} steps; remaining episode budget {remaining}; no motion executed"), None
        return dict(report, ok=True), plan

    def _plan_batch(self, targets):
        measured = self._command_state()
        goals = deepcopy(measured)
        paths = {}
        track_ik = {}
        gripper_steps = 1
        tracking = action_mode(targets[0]["action"]) == "track"
        native_joints = all(t["capability"] == "move_joints" for t in targets)
        # Solve all arms before moving either one; IK failure cannot cause a
        # half-executed dual-arm request.
        for target, arm in zip(targets, motion_arms(targets)):
            action = target["action"]
            robot = self.robots[SIDES.index(arm)]
            grip = action["position"] if target["capability"] == "set_gripper_position" else action.get("gripper", measured[arm]["gripper"])
            goals[arm]["gripper"] = min(1.0, max(0.0, grip))
            goals[arm]["gripper_target"] = target_info(robot, goals[arm]["gripper"], self._gripper_limits(robot))
            if not tracking and not native_joints:
                travel = self.np.abs(self.np.asarray(goals[arm]["gripper_target"]["effective_joint_positions_m"])
                                     - measured[arm]["gripper_physical"]["joint_positions_m"])
                seconds = float(self.np.max(travel / self._velocity_limits(robot, robot.gripper_joint_indices)))
                gripper_steps = max(gripper_steps, math.ceil(seconds / (self.physics_dt * self.decimation)))
            if target["capability"] == "move_eef":
                from .camera_geometry import pose_matrix
                tcp_target = pose_xyzw(pose_wxyz(action['target_pose']))
                native = pose_matrix(tcp_target) @ self.np.linalg.inv(self.grasp_geometry[arm]['T_eef_tcp'])
                pose = pose_wxyz(native[:3, 3].tolist()+tcp_target[3:])
                planner = self.env.robot_manager.planner[robot.robot_name]
                if planner.ee_link != robot.ee_link_name:
                    raise ValueError("planner/observation tool frame mismatch")
                goals[arm]["end_pose"] = tcp_target
                if tracking:
                    solution = self._solve_track_ik(robot, planner, pose, measured[arm]["joints_pos"], arm)
                    track_ik[arm] = dict(pose=pose, solution=solution)
                    goals[arm]["joints_pos"] = solution["joint_value"]
                    continue
                solution = self.env.prepare_eef_path(pose, 0, robot)
                if solution.get("status") != "Success":
                    detail = f": {solution['reason']}" if solution.get("reason") else ""
                    raise ValueError(f"collision-aware planning failed for {arm}{detail}; no motion executed")
                if list(solution["joint_names"]) != list(robot.arm_joints_name):
                    raise ValueError("planned joint order mismatch")
                positions = self.np.asarray(solution["position"], dtype=float)
                velocities = self.np.asarray(solution["velocity"], dtype=float)
                n = len(measured[arm]["joints_pos"])
                if (positions.ndim != 2 or positions.shape[0] < 2 or positions.shape[1] != n
                        or velocities.shape != positions.shape
                        or not self.np.isfinite(positions).all() or not self.np.isfinite(velocities).all()):
                    raise ValueError("invalid planned joint trajectory")
                if not math.isclose(float(solution["dt"]), self.physics_dt, rel_tol=1e-6):
                    raise ValueError("planned trajectory dt differs from physics dt")
                if self.np.max(self.np.abs(positions[0] - measured[arm]["joints_pos"])) > 1e-3:
                    raise ValueError("planned trajectory does not start at measured joints")
                # Check every waypoint against the loaded articulation limits,
                # including intermediate overshoot, before moving either arm.
                self._validate_joints(robot, positions, arm)
                # The first sample is the current state at t=0. Execute t=dt,
                # ... at the native dt, without compressing or truncating it.
                required = math.ceil((len(positions) - 1) / self.decimation)
                paths[arm] = dict(position=positions[1:], velocity=velocities[1:],
                                  required_steps=required, samples=len(positions)-1,
                                  collision_scope=solution["collision_scope"])
                joints = positions[-1].tolist()
                goals[arm]["joints_pos"] = joints
            elif target["capability"] == "move_joints":
                joints = self.np.asarray(action["joint_positions"], dtype=float)
                self._validate_joints(robot, joints, arm)
                goals[arm]["joints_pos"] = joints.tolist()
        trajectory_steps = max((p["required_steps"] for p in paths.values()), default=1)
        # A bounded settling window permits contact-blocked fingers without
        # waiting forever. It is included in the episode-budget preflight.
        count = 1 if tracking or native_joints else max(trajectory_steps, gripper_steps) + math.ceil(.4 / (self.physics_dt * self.decimation))
        if tracking and targets[0]["action"].get("completion") == "target_reached":
            count = max(1, math.ceil(.4 / (self.physics_dt * self.decimation)))
        return dict(goals=goals, targets=targets, count=count, executed=0, paths=paths, track_ik=track_ik,
                    measured_joints={arm: values["joints_pos"] for arm, values in measured.items()},
                    trajectory_steps=trajectory_steps, tracking=tracking, settled=0,
                    last_fingers={arm: measured[arm]["gripper_physical"]["joint_positions_m"] for arm in motion_arms(targets)})

    def _velocity_limits(self, robot, indices):
        rm = self.env.robot_manager
        entity = rm.robot_key[rm.robot_list.index(robot)]
        speeds = entity.data.joint_vel_limits[0, indices].detach().cpu().numpy()
        if not self.np.isfinite(speeds).all() or self.np.any(speeds <= 0):
            raise ValueError("asset joint velocity limits must be finite and positive")
        return speeds

    def _joint_limits(self, robot):
        rm = self.env.robot_manager
        entity = rm.robot_key[rm.robot_list.index(robot)]
        return entity.data.joint_pos_limits[0, robot.arm_joint_indices].detach().cpu().numpy()

    def _solve_track_ik(self, robot, planner, pose, current, arm):
        from .native_ik import solve_goal

        previous = getattr(self, "_track_ik", {}).get(arm)
        native_solve = getattr(planner, "solve_native_track_ik", None)
        limits = self._joint_limits(robot)

        def solve(reference):
            if native_solve is None:
                return self.env.robot_manager.solve_ik(pose, 0, robot, trans="world")
            return native_solve(current, pose, robot.entity_origin_pose, limits,
                                reference=reference, preserve_branch=previous is not None)

        solution = solve_goal(previous, pose, current, solve)
        if solution["status"] != "Success":
            reason = solution.get("reason")
            detail = f": {reason}" if reason else ""
            raise ValueError(f"tracking IK failed for {arm}{detail}; no motion executed")
        joints = self.np.asarray(solution["joint_value"], dtype=float)
        if (list(solution["joint_names"]) != list(robot.arm_joints_name)
                or joints.shape != (len(robot.arm_joints_name),)
                or not self.np.isfinite(joints).all()):
            raise ValueError(f"invalid tracking IK solution for {arm}")
        if native_solve is None and not solution["selection"]["reused_exact_goal"]:
            reference = previous["solution"]["joint_value"] if previous else current
            joints = self._nearest_ik_joints(robot, joints, reference, arm, limits=limits)
        else:
            self._validate_joints(robot, joints, arm, limits=limits)
        return dict(solution, joint_value=joints.tolist())

    def _nearest_ik_joints(self, robot, joints, current, arm, *, limits=None):
        """Select the legal 2π equivalents closest to the reference joints."""
        if limits is None:
            limits = self._joint_limits(robot)
        period = 2 * math.pi
        lower = self.np.ceil((limits[:, 0] - joints) / period)
        upper = self.np.floor((limits[:, 1] - joints) / period)
        if self.np.any(lower > upper):
            raise ValueError(f"no joint-limit-valid tracking IK equivalent for {arm}; no motion executed")
        turns = self.np.clip(self.np.rint((current - joints) / period), lower, upper)
        nearest = joints + period * turns
        self._validate_joints(robot, nearest, arm, limits=limits)
        return nearest

    def _validate_joints(self, robot, joints, arm, *, limits=None):
        if limits is None:
            limits = self._joint_limits(robot)
        if self.np.any(joints < limits[:, 0]) or self.np.any(joints > limits[:, 1]):
            raise ValueError(f"joint limit exceeded for {arm}; no motion executed")

    def _native_controls(self, values):
        rm = self.env.robot_manager
        action = {}
        for arm, robot in zip(SIDES, self.robots):
            action[rm.process_name(robot.arm_name)] = values[arm]["joints_pos"]
            action[rm.process_name(robot.gripper_name)] = [values[arm]["gripper"]]
        controls, _ = self.env.prepare_action(action, 0)
        return controls

    def _apply(self, values):
        from env.robot_manager.control_manager import MetaControl
        rm = self.env.robot_manager
        control = deepcopy(rm.control_manager.prev_control[0])
        control.update(self._native_controls(values))
        meta = MetaControl(control)
        rm.control_robot([meta])
        rm.control_manager.update_prev_control(0, meta)

    def _arm_joint_velocity(self, robot):
        rm = self.env.robot_manager
        entity = rm.robot_key[rm.robot_list.index(robot)]
        return entity.data.joint_vel[0, robot.arm_joint_indices].detach().cpu().tolist()

    def _track_sequence(self, controls, plan):
        from .track_rate import VELOCITY_RAD_S, sample, stopping_position

        sequence = self.env.process_control_info(controls, 0)
        if len(sequence) != self.decimation:
            raise RuntimeError("native control interval differs from physics decimation")
        requested = {arm for target, arm in zip(plan["targets"], motion_arms(plan["targets"]))
                     if target["capability"] in ("move_eef", "move_joints")}
        previous = getattr(self, "_track_reference", {})
        next_reference = {}
        for arm, robot in zip(SIDES, self.robots):
            reference = previous.get(arm)
            if reference is None:
                reference = dict(position=plan["measured_joints"][arm], velocity=self._arm_joint_velocity(robot))
            position, velocity = reference["position"], reference["velocity"]
            goal = plan["goals"][arm]["joints_pos"] if arm in requested else stopping_position(position, velocity)
            vmax = self.np.minimum(VELOCITY_RAD_S, self._velocity_limits(robot, robot.arm_joint_indices))
            samples = sample(position, velocity, goal, self.physics_dt, self.decimation, vmax)
            self._validate_joints(robot, self.np.asarray([row["position"] for row in samples]), arm)
            key = self.env.robot_manager.process_name(robot.arm_name)
            for row, values in zip(sequence, samples):
                row[key] = values
            next_reference[arm] = samples[-1]
        return sequence, next_reference

    def tick(self):
        self.require_ready()
        plan = self.pending
        if plan is None or self.done or plan["executed"] >= plan["count"]:
            raise ValueError("no executable action row")
        controls = self._native_controls(plan["goals"])
        track_reference = {}
        if plan["tracking"]:
            sequence, track_reference = self._track_sequence(controls, plan)
            drive = {"sequence": sequence}
        elif plan["paths"]:
            # Native interpolation remains for grippers and any non-EEF arm.
            # Replace planned arm controls at every physics sample, preserving
            # the planner's curve and feed-forward velocities exactly.
            sequence = self.env.process_control_info(controls, 0)
            if len(sequence) != self.decimation:
                raise RuntimeError("native control interval differs from physics decimation")
            for arm, path in plan["paths"].items():
                robot = self.robots[SIDES.index(arm)]
                key = self.env.robot_manager.process_name(robot.arm_name)
                for i, sample in enumerate(sequence):
                    index = plan["executed"] * self.decimation + i
                    if index < path["samples"]:
                        sample[key] = {"position": path["position"][index].tolist(),
                                       "velocity": path["velocity"][index].tolist()}
                    else:
                        sample[key] = {"position": path["position"][-1].tolist(),
                                       "velocity": [0.0] * len(robot.arm_joint_indices)}
            drive = {"sequence": sequence}
        else:
            drive = {"control": controls}
        result = self._advance(drive)
        self._track_reference = track_reference
        if plan["tracking"]:
            history = getattr(self, "_track_ik", {})
            for arm in motion_arms(plan["targets"]):
                history.pop(arm, None)
            history.update(plan["track_ik"])
            self._track_ik = history
        else:
            self._track_ik = {}
        plan["executed"] += 1
        if not plan["tracking"] and plan["executed"] >= plan["trajectory_steps"]:
            feedback = self.feedback()["feedback"]
            stable = True
            for target, arm in zip(plan["targets"], motion_arms(plan["targets"])):
                detail = feedback[target["instance_id"]]
                fingers = detail["measured"]["gripper_physical"]["joint_positions_m"]
                stopped = max(abs(a-b) for a,b in zip(fingers, plan["last_fingers"][arm])) <= 1e-4
                stable &= detail.get("arm_reached", True) and (detail["gripper_reached"] or stopped)
                plan["last_fingers"][arm] = fingers
            plan["settled"] = plan["settled"] + 1 if stable else 0
        result["needs_tracking_feedback"] = plan["tracking"] and plan["targets"][0]["action"].get("completion") == "target_reached"
        result["action_complete"] = plan["executed"] >= plan["count"] or plan["settled"] >= 3
        return result

    def _advance(self, drive):
        if "sequence" in drive:
            self.env.execute_control_sequence([drive["sequence"]], [0])
        else:
            self.env.execute_control_info([drive["control"]], [0])
        controls = drive["sequence"][-1] if "sequence" in drive else drive["control"]
        for arm, robot in zip(SIDES, self.robots):
            key = self.env.robot_manager.process_name(robot.gripper_name)
            if key in controls:
                self._gripper_targets[arm] = opening(robot, controls[key]["position"][0])
        self.last_drive = drive
        self.steps += 1
        rm = self.env.reward_manager
        with self.env.scene_manager.layout_manager.reward_geometry():
            rm.step(env_idx_list=[0])
        budget_exhausted = self.step_limit is not None and self.steps >= self.step_limit
        self.score_final = budget_exhausted or not self.env.success[0]
        reward = rm.get_reward(final_check=self.score_final)
        self.reward = float(reward[0])
        self.success = self.reward > 1 - 1e-3
        self.terminated = self.success or not self.env.success[0]
        self.truncated = budget_exhausted and not self.terminated
        self.done = self.terminated or self.truncated
        self.env.end_flag[0] = self.done
        self.score_value = float(rm.get_score(reward)[0])
        return {"done": self.done, "steps": self.steps}

    def _verify_frame(self, target):
        env = target["env"]
        if (self.steps != env["steps"] or self.physics_steps != env["physics_steps"]
                or self.done or self.score_value != env["score"]["score"]):
            raise RuntimeError("replayed step, terminal state or official score differs from recorded frame")

        def verify_pose(actual, expected):
            position, rotation = pose_error(actual, expected)
            if not (position <= .001 and rotation <= .01):
                raise RuntimeError(f"replayed pose differs by {position:g} m, {rotation:g} rad")

        for arm, state in self.arms().items():
            old = target["arms"][arm]
            verify_pose(state["end_pose"], old["end_pose"])
            if not (self.np.allclose(state["joints_pos"], old["joints_pos"], atol=.01, rtol=0)
                    and self.np.allclose(state["gripper_physical"]["joint_positions_m"],
                                         old["gripper_physical"]["joint_positions_m"], atol=.001, rtol=0)):
                raise RuntimeError(f"replayed {arm} joints differ from recorded frame")
        scene = self.recording_scene()
        if scene["objects"].keys() != target["objects"].keys() or scene.get("checks") != target.get("checks"):
            raise RuntimeError("replayed objects or task checks differ")
        for name, obj in scene["objects"].items():
            expected = target["objects"][name]
            verify_pose(obj["pose"], expected["pose"])
            if "joints" in expected:
                actual_joints = obj["joints"]
                if (actual_joints.keys() != expected["joints"].keys() or any(
                        not math.isclose(actual_joints[key]["position"], joint["position"], abs_tol=1e-4, rel_tol=0)
                        for key, joint in expected["joints"].items())):
                    raise RuntimeError(f"replayed {name} articulation joints differ from recorded frame")

    def feedback(self, measured=None):
        self.require_ready()
        if self.pending is None:
            raise ValueError("no action feedback")
        if measured is None:
            measured = self.arms()
        feedback = {}
        reached = True
        for target, arm in zip(self.pending["targets"], motion_arms(self.pending["targets"])):
            ident, action = target["instance_id"], target["action"]
            position, rotation = pose_error(measured[arm]["end_pose"], self.pending["goals"][arm]["end_pose"])
            robot = self.robots[SIDES.index(arm)]
            gripper_target = self.pending["goals"][arm]["gripper_target"]
            grip, physical_error = target_error(robot, measured[arm]["gripper_physical"], gripper_target)
            gripper_reached = grip <= 0.1
            detail = dict(gripper_error=grip, target_gripper=self.pending["goals"][arm]["gripper"],
                          effective_target_gripper=gripper_target["effective_normalized"],
                          gripper_target=deepcopy(gripper_target), gripper_physical_error_m=physical_error,
                          gripper_reached=gripper_reached, grasp_status="unknown", measured=measured[arm])
            if target["capability"] == "move_joints":
                joint_error = max(abs(a-b) for a,b in zip(measured[arm]["joints_pos"], self.pending["goals"][arm]["joints_pos"]))
                detail.update(joint_error_rad=joint_error, arm_reached=joint_error <= action.get("joint_tolerance_rad", 0.05))
            else:
                detail.update(position_error_m=position, orientation_error_rad=rotation)
                if target["capability"] == "move_eef":
                    detail["arm_reached"] = (position <= action.get("position_tolerance_m", 0.02)
                                             and rotation <= action.get("orientation_tolerance_rad", 0.1))
            if target["capability"] == "set_gripper_position":
                detail["reached"] = gripper_reached
            else:
                detail["reached"] = detail["arm_reached"] and (gripper_reached or not action.get("require_gripper_reached", False))
            reached = reached and detail["reached"]
            feedback[ident] = detail
            if arm in self.pending["track_ik"]:
                solution = self.pending["track_ik"][arm]["solution"]
                detail["ik_joint_positions"] = solution["joint_value"]
                detail["ik_selection"] = deepcopy(solution["selection"])
            if arm in self.pending["paths"]:
                goal_joints = self.pending["goals"][arm]["joints_pos"]
                path = self.pending["paths"][arm]
                feedback[ident].update(planning={"status": "succeeded", "required_steps": path["required_steps"],
                    "physics_samples": path["samples"], "collision_scope": path["collision_scope"]},
                    joint_tracking_error_rad=max(abs(a-b) for a, b in zip(measured[arm]["joints_pos"], goal_joints)))
                if target["capability"] == "move_eef":
                    detail["ik_joint_positions"] = goal_joints
        return dict(episode_id=self.episode_id, executed_steps=self.pending["executed"],
                    planned_steps=self.pending["count"],
                    feedback=feedback, target_reached=reached, completion="commands_sent",
                    done=self.done, episode_success=self.success, simulation_step=self.physics_steps, ik_success=True if any(t["capability"] == "move_eef" for t in self.pending["targets"]) else None)

    def hold(self):
        if self.ready:
            state = self._command_state()
            self._measured_key = None
            self._apply(state)
        self.pending = None
        self._track_reference = {}
        self._track_ik = {}
        return {"held": self.ready, "simulation_advanced": False}

    def recording_scene(self):
        """Read scene truth once per physics state, including the pre-action pose."""
        layout = self.env.scene_manager.layout_manager
        objects = {}
        for kind in ("Rigid", "Articulation"):
            for record in layout.get_layout_records(0, kind):
                name = record["inst_name"]
                position, rotation = layout.get_instance_pose(env_idx=0, inst_name=name)
                objects[name] = dict(label=record.get("label"), kind=kind,
                                     pose=pose_xyzw([*position, *rotation]))
                if kind == "Articulation":
                    obj = layout.get_scene_object(inst_name=name, env_idx=0)
                    objects[name]["joints"] = obj.get_all_joints_info()
        state = dict(objects=objects)
        if self.task == "stack_blocks":
            rm = self.env.reward_manager
            opened, stacked = rm.score_list[0][1]
            home = rm.all_robot_back_to_origin()[1]
            state["checks"] = {
                "score_stages_completed": rm.score_completed_count[0],
                "gripper_open_threshold": opened[1]["open_threshold"],
                "home_axis_threshold_m": home["pos_threshold"],
                "home_rotation_threshold_deg": home["rot_threshold"],
                "stacked": rm.check_once(deepcopy(stacked), 0),
                "xy_threshold_m": stacked[1]["xy_threshold"][0],
                "grippers_open": rm.check_once(deepcopy(opened), 0),
                "home": {arm: rm.check_once(rm.is_robot_back_to_origin(robot.arm_name), 0)
                         for arm, robot in zip(SIDES, self.robots)},
            }
        return state

    def snapshot(self):
        """Raw, aligned capture on the owner thread; no image/video encoding here."""
        self.require_ready()
        capture_id = uuid.uuid4().hex
        result = {"arms": self.arms(), "env": self.env_snapshot(include_score=True),
                  "fps": 1 / self.control_dt_s}
        key = (self.episode_id, self.physics_steps)
        self._measured_key, self._measured_arms = key, result["arms"]
        if getattr(self, "_recording_key", None) != key:
            try:
                if self.steps == 0 and not self._home_joints:
                    self._home_joints = {a: v["joints_pos"] for a, v in result["arms"].items()}
                self._recording_scene = self.recording_scene()
            except Exception as exc:
                self._recording_scene = {"error": str(exc)}
            self._recording_key = key
        result["scene"] = self._recording_scene
        result["drive"] = getattr(self, "last_drive", None)
        result["episode_metadata"] = dict(upstream_revision=self.revision,
            simulator_version=self.simulator_version, rap_revision=os.environ.get("RAP_REVISION"),
            frame="environment_world", pose_format="xyz_xyzw", position_unit="m",
            initial_joints_rad=getattr(self, "_home_joints", {}))
        for arm in result['arms'].values():
            arm['capture_id'] = capture_id
        try:
            from .camera_geometry import camera_metadata
            self.obs.render_for_capture()
            data = self.obs.get_obs(env_idx_list=[0])[0]["vision"]
            result["rgb"] = {camera: data[native]["color"] for camera, native in CAMERAS.items()}
            result["depth"] = {camera: data[native]["depth"] for camera, native in CAMERAS.items()}
            result["camera_geometry"] = camera_metadata(self.env, episode_id=self.episode_id,
                simulation_step=self.physics_steps, capture_id=capture_id)
        except Exception as exc:
            result["camera_error"] = str(exc)
        result["timestamp_unix_ns"] = time.time_ns()
        for record in result.get("camera_geometry", {}).values():
            record["timestamp_unix_ns"] = str(result["timestamp_unix_ns"])
        return result

    def devices(self):
        """Loaded devices and logical camera group; mounting frames live in calibration."""
        available = set(self.env.camera_manager.camera_names[0])
        missing = set(CAMERAS.values()) - available
        if missing:
            raise ValueError(f"loaded asset is missing cameras: {sorted(missing)}")
        devices = [dict(instance_id="robot", type="robot", parent_id="")]
        for arm, side, robot in zip(ARMS, SIDES, self.robots):
            devices.append(dict(instance_id=arm, type="arm", parent_id="robot",
                                semantics={"side": side, "model": robot.robot_name}))
            devices.extend(dict(instance_id=f"{arm}.{name}", type="joint", parent_id=arm)
                           for name in robot.arm_joints_name)
            devices.append(dict(instance_id=GRIPPER_OF_ARM[arm], type="gripper",
                                parent_id=arm, semantics={"side": side}))
        devices.append(dict(instance_id="cam", type="camera_group", parent_id="robot"))
        devices.extend(dict(instance_id=name, type="camera", parent_id="cam",
                            semantics={"mount": CAMERA_MOUNT[name], "view": CAMERA_VIEW[name],
                                       **({"side": CAMERA_SIDE[name]} if name in CAMERA_SIDE else {})})
                       for name in CAMERAS)
        return devices

    def describe(self):
        from ..common.episode_budget import TARGET
        from .camera_geometry import camera_descriptions
        from .gripper import target_info
        from env.camera_manager.capture.render_sync import zero_delay_active
        cameras, tcp_frames = camera_descriptions(self.env, self.robots, self.grasp_geometry)
        opening_maps = {}
        for arm, robot in zip(ARMS, self.robots):
            limits = self._gripper_limits(robot)
            closed, opened = (target_info(robot, u, limits) for u in (0, 1))
            opening_maps[arm] = dict(state_closed=0, state_open=1,
                command_closed=closed['effective_native_normalized'],
                command_open=opened['effective_native_normalized'], closing_preload=0,
                tool_type=robot.gripper_name,
                source='loaded RoboDojo gripper_scale, mimic joints and physical joint limits')
        return dict(backend="robodojo", upstream_revision=self.revision, robot="arx_x5",
                    gripper_opening_maps=opening_maps,
                    joint_home_motion={arm: dict(joint_names=list(robot.arm_joints_name),
                        velocity_limits_rad_s=self._velocity_limits(robot, robot.arm_joint_indices).tolist(),
                        transition_dt_s=(int(self.decimation * .8) + 1) * self.physics_dt,
                        progress_field='simulation_step', progress_per_interval=self.decimation)
                        for arm, robot in zip(ARMS, self.robots)},
                    body_reference=dict(frame='robot_base', kind='virtual_assembly',
                        definition='midpoint of the two loaded articulation roots, axes of the first root; not a physical chassis or Quanta calibration'),
                    camera_calibration=cameras, tcp_frames=tcp_frames,
                    simulator_version=self.simulator_version, simulation_clock={'available': True},
                    devices=self.devices(), arm_joint_counts={arm: len(r.arm_joints_name) for arm,r in zip(ARMS,self.robots)},
                    zero_delay_rendering=zero_delay_active(),
                    tasks=self.task_names(), task_catalog=self.task_catalog(),
                    task_support="dual target arms; support-arm/interactive tasks rejected",
                    scene_switch_mode="hot", seed_selection=True,
                    current_task=self.task, eval_seed=0, control_dt_s=self.control_dt_s,
                    physics_dt_s=self.physics_dt, reset_seed="saved layout index",
                    episode_budget=dict(unit='native_control_steps', applies_to='new_episode',
                        limit_option='step_limit', disable_option='disable_step_limit',
                        default_state_field='native_step_limit', current_state_field='step_limit',
                        live_target=TARGET),
                    reset_options={"type": "object", "properties": {
                        "recording_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
                        "frame_index": {"type": "integer", "minimum": 0},
                        "step_limit": {"type": "integer", "minimum": 1, "maximum": 2**53-1,
                            "description": "Override the native action-control-step budget for the new episode only, not physics steps or model cycles. Omit to restore this task's official budget; cannot combine with frame restore or disable_step_limit=true."},
                        "disable_step_limit": {"type": "boolean", "default": False,
                            "description": "Disable the official action-step budget for this episode only; success/failure still ends it."}},
                        "dependentRequired": {"recording_id": ["frame_index"], "frame_index": ["recording_id"]},
                        "allOf": [{"not": {"required": ["step_limit", "recording_id"]}},
                            {"not": {"required": ["step_limit", "disable_step_limit"],
                                "properties": {"disable_step_limit": {"const": True}}}}],
                        "additionalProperties": False},
                    score_source="official task.run_reward/get_score and RewardManager",
                    completion=self.completion,
                    recording=dict(action_state_trace="recording.state_trace; gzip JSONL, pre-action then one row per video frame", supported=True, automatic_execute_action=True, keyframes=True, cameras=list(CAMERAS), fps=1 / self.control_dt_s,
                        format="mp4", codec="h264", timebase="simulation",
                        capture="shared owner-thread RGBD capture; one video frame per executed control step; idle frames are preview-only",
                        storage="server output/recordings; action clips finalized before terminal result; manual clips on stop/reset/shutdown"),
                    lockstep=True, observation_advances_physics=False,
                    reset_deduplication="runtime memory only; retained 256 requests; no persistence across restart")

    def env_state(self):
        limit = getattr(self, "step_limit", 0)
        return dict(ready=self.ready, error=self.error, episode_id=self.episode_id, task=self.task,
                    seed=self.seed, instruction=self.instruction, steps=self.steps,
                    step_limit=limit, native_step_limit=getattr(self, 'native_step_limit', limit),
                    step_limit_enabled=limit is not None, physics_steps=self.physics_steps,
                    physics_dt_s=self.physics_dt, decimation=self.decimation,
                    simulation_time_s=self.physics_steps * self.physics_dt,
                    remaining_steps=None if limit is None else max(0, limit - self.steps),
                    done=self.done, success=self.success, terminated=self.terminated, truncated=self.truncated,
                    restored_from=getattr(self, "restored_from", None))

    def set_episode_budget(self, expected_episode_id, **options):
        from ..common.episode_budget import live_options
        options = live_options(options, expected=expected_episode_id, episode=self.episode_id,
                               ended=self.done or not self.ready, steps=self.steps,
                               native=self.native_step_limit, maximum=(1 << 53)-1)
        self.step_limit = (None if options.get('disable_step_limit')
                           else options.get('step_limit', self.native_step_limit))
        state = self.env_state()
        return {key: state[key] for key in (
            'episode_id', 'steps', 'step_limit', 'step_limit_enabled', 'remaining_steps')}

    def env_snapshot(self, include_score=False):
        # Worker dispatch is serial on the simulator owner thread. No tick/reset
        # can interleave these reads, and neither read advances physics/scoring.
        state = self.env_state()
        if include_score:
            state["score"] = self.score()
        return state

    def score(self):
        self.require_ready()
        # Read-only cached result; do not call final_check or consume score
        # transitions just because an evaluator polls this endpoint.
        return dict(episode_id=self.episode_id, steps=self.steps, score=self.score_value,
                    benchmark_score=1.0 if self.success else (self.score_value / 100 if hasattr(self.env, "get_score") else 0.0),
                    reward=self.reward, success=self.success, done=self.done,
                    terminal=self.done, final_checks_applied=self.score_final,
                    step_limit=self.step_limit, step_limit_enabled=self.step_limit is not None,
                    source="RoboDojo.RewardManager", scale="native task score")

    def close(self):
        if self.env is not None:
            self.env.close()
            self.env = None
        self.ready = False
        return {}
