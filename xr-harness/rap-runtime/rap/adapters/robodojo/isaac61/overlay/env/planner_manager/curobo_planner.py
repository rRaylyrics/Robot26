"""Resolve the asset archive's author-machine paths without changing its files."""
from pathlib import Path

from rap.adapters.robodojo.isaac61 import original

_native = original('env/planner_manager/curobo_planner.py')


class CuroboPlanner(_native.CuroboPlanner):
    def _build_robot_and_scene_cfg(self, yml_data, table_height):
        robot, scene = super()._build_robot_and_scene_cfg(yml_data, table_height)
        kinematics = robot['robot_cfg']['kinematics']
        directory = Path(self.yml_path).resolve().parent
        kinematics['asset_root_path'] = str(directory)
        kinematics['urdf_path'] = str(directory / Path(kinematics['urdf_path']).name)
        return robot, scene

    def solve_native_track_ik(self, current, target, origin, joint_limits, reference=None, preserve_branch=False):
        """Select among native cuRobo seeds using physical joints and proximity.

        The upstream top-one result ranks pose accuracy, not joint continuity,
        and may contain additional full turns. Keep all successful seeds so a
        legal nearby branch is not lost before RAP can select it.
        """
        from copy import deepcopy
        import numpy as np
        from rap.adapters.robodojo.native_ik import select_native_solution, select_solution

        transformed = _native.calculate_target_pose(deepcopy(origin), self.robot_origin_pose, deepcopy(target))
        position, rotation = self._trans_from_world_to_base(
            np.asarray(self.robot_origin_pose, dtype=np.float32), np.asarray(transformed, dtype=np.float32))
        position += np.asarray(self.frame_bias)
        reference = current if reference is None else reference
        seed = self._build_joint_state(reference).position.reshape(1, 1, -1)
        result = self.ik_solver.solve_pose(
            goal_tool_poses=self._build_goal_pose(position, rotation),
            current_state=self._build_joint_state(current), seed_config=seed, return_seeds=32)
        if result.success is None or not bool(result.success.any().item()):
            return dict(status='Fail', joint_names=self.active_joints_name)
        values = result.js_solution.position.detach().cpu().numpy()
        names = list(result.js_solution.joint_names)
        values = values.reshape(-1, values.shape[-1])[:, [names.index(n) for n in self.active_joints_name]]
        converged = ((result.position_error < self.ik_solver.config.position_tolerance) &
                     (result.rotation_error < self.ik_solver.config.orientation_tolerance))
        selected = select_native_solution(values, result.success.detach().cpu().numpy(),
            converged.detach().cpu().numpy(), reference, joint_limits, preserve_branch)
        if selected is None:
            return dict(status='Fail', joint_names=self.active_joints_name,
                        reason='no successful native IK seed has an equivalent solution inside articulation limits')
        selection = dict(method='nearest_native_seed_with_legal_turns',
                        raw_joint_positions=selected['raw'], equivalent_turns=selected['turns'],
                        selected_seed=selected['index'], valid_candidates=selected['valid_candidates'],
                        reference_joint_positions=list(reference), seed_joint_positions=list(reference),
                        articulation_limits_rad=np.asarray(joint_limits).tolist(),
                        preserve_branch=preserve_branch, blocked_branch=selected['blocked_branch'])
        if selected['blocked_branch']:
            selection['rejected_joint_positions'] = selected['joints']
            index = selected['index']
            metrics = self.ik_solver.metrics_rollout.compute_metrics_from_action(
                result.solution.reshape(len(values), 1, -1))
            constraints = {}
            for collection in (metrics.costs_and_constraints.constraints,
                               metrics.costs_and_constraints.hybrid_costs_constraints):
                for name, tensor in zip(collection.names, collection.values):
                    value = float(tensor.reshape(len(values), -1)[index].max().item())
                    if value > 0:
                        constraints[name] = value
            nearest_success = select_solution(values, result.success.detach().cpu().numpy(),
                                              reference, joint_limits)
            selection['failure_evidence'] = dict(
                position_error_m=float(result.position_error.reshape(-1)[index].item()),
                orientation_error_rad=float(result.rotation_error.reshape(-1)[index].item()),
                violated_constraints=constraints,
                constraint_values_are_costs_not_distances=True,
                successful_candidate_count=int(result.success.sum().item()),
                nearest_success_max_joint_delta_rad=(float(np.max(np.abs(
                    np.asarray(nearest_success['joints']) - reference))) if nearest_success else None))
            causes = ', '.join(constraints) or 'native feasibility constraints'
            return dict(status='Fail', joint_names=self.active_joints_name, selection=selection,
                        reason=f'Nearest IK branch converged in pose but violates {causes}. '
                               'No unplanned branch switch. Inspect measured state and choose a different '
                               'evidenced approach/orientation; repeating or only raising this goal may '
                               'retain the same constrained branch.')
        return dict(status='Success', joint_names=self.active_joints_name,
                    joint_value=selected['joints'], selection=selection)
