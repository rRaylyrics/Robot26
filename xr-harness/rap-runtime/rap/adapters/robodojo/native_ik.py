"""Select an executable, nearby periodic representative of native IK solutions.

This is joint solution selection, not path planning or Cartesian target recovery.
Only complete turns are removed; angles are never clipped to a different pose.
"""
import math
import numpy as np


def select_solution(candidates, success, current, bounds):
    candidates = np.asarray(candidates, dtype=float)
    current = np.asarray(current, dtype=float)
    bounds = np.asarray(bounds, dtype=float)
    valid = np.asarray(success, dtype=bool).reshape(-1).copy()
    tau = 2 * math.pi
    # Legal integer turns for each physical articulation joint. The closest
    # integer to current state is selected within that interval, not clipped q.
    low = np.ceil((bounds[:, 0] - candidates) / tau)
    high = np.floor((bounds[:, 1] - candidates) / tau)
    turns = np.minimum(np.maximum(np.rint((current - candidates) / tau), low), high)
    normalized = candidates + tau * turns
    valid &= np.isfinite(candidates).all(axis=1) & (low <= high).all(axis=1)
    costs = np.sum((normalized - current) ** 2, axis=1)
    costs[~valid] = np.inf
    if not np.isfinite(costs).any():
        return None
    index = int(np.argmin(costs))
    return dict(index=index, joints=normalized[index].tolist(),
                raw=candidates[index].tolist(), turns=turns[index].astype(int).tolist(),
                valid_candidates=int(valid.sum()))


def solve_goal(previous, pose, current, solve):
    """Keep the last executed branch; repeated exact goals do not reroll IK.

    `previous` is committed only after an executed control interval. Direct
    joint/gripper control or episode changes invalidate that entry. IK omission
    retains the previous executed target, matching the native controller.
    """
    from copy import deepcopy
    reuse = previous is not None and previous['pose'] == pose
    if reuse:
        solution = deepcopy(previous['solution'])
    else:
        reference = previous['solution']['joint_value'] if previous else current
        solution = solve(reference)
    solution.setdefault('selection', {}).update(reused_exact_goal=reuse, solver_called=not reuse)
    return solution


def select_native_solution(candidates, success, converged, reference, bounds, preserve_branch):
    """Do not replace an infeasible local solution with a distant feasible branch.

    Native track has no path planner to validate that reconfiguration. A pose-
    converged but constrained nearest solution therefore becomes an IK failure.
    The first goal has no previously executed IK branch and selects a feasible
    solution nearest the actual measured joints.
    """
    selected = select_solution(candidates, converged if preserve_branch else success,
                               reference, bounds)
    if selected is not None:
        selected['blocked_branch'] = not bool(np.asarray(success).reshape(-1)[selected['index']])
    return selected
