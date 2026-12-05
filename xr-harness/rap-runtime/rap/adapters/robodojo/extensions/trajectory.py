"""Dependency-light extraction of named active joints from planner trajectories."""
import numpy as np


def active_trajectory(array, active_names, cspace_names, active_to_cspace, *, batched=False, joint_names=None):
    arr = np.asarray(array)
    target_ndim = 3 if batched else 2
    while arr.ndim > target_ndim:
        arr = arr[:, 0] if batched else arr[0]
    if not batched and arr.ndim == 1:
        arr = arr.reshape(1, -1)
    if batched and arr.ndim == 2:
        arr = arr.reshape(1, arr.shape[0], arr.shape[1])
    if arr.ndim != target_ndim:
        raise ValueError(f"Invalid planner trajectory shape: {arr.shape}")
    dof = arr.shape[-1]
    if joint_names:
        names = list(joint_names)
        if len(names) != dof or len(set(names)) != len(names):
            raise ValueError("Invalid planner trajectory joint names")
        try:
            return arr[..., [names.index(n) for n in active_names]]
        except ValueError:
            raise ValueError(f"Trajectory joint_names {names} do not contain all active joints {active_names}") from None
    if dof == len(cspace_names):
        return arr[..., active_to_cspace]
    if dof == len(active_names):
        return arr
    raise ValueError(f"Unexpected planner trajectory DOF: {dof}")
