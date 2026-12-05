"""RAP extensions to the official cuRobo planner; no second GPU planner."""
import numpy as np
from .trajectory import active_trajectory


class PlannerExtension:
    def plan_path(self, *args, **kwargs):
        result = super().plan_path(*args, **kwargs)
        if result.get("status") == "Success":
            result.update(joint_names=list(self.active_joints_name),
                          dt=float(self.dt) if self.dt is not None else None,
                          collision_scope="self_and_configured_table")
        return result

    def _extract_trajectory(self, tensor, batched, traj_joint_names=None):
        if tensor is None:
            return None
        return active_trajectory(np.asarray(tensor.detach().cpu()), self.active_joints_name,
                                 self.cspace_joint_names, self._active_to_cspace_idx,
                                 batched=batched, joint_names=traj_joint_names)
