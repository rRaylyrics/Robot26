"""Physical feedback alongside the unchanged native policy normalization.

X5 policy range is [-.01, .044] m while its physical joints stop at 0 m.
Do not rescale policy inputs or replace the native drive targets here.
"""
import math

CLOSED_TOLERANCE_M = 0.0005


def physical_targets(robot, normalized):
    low, high = robot.gripper_scale
    primary = low + (high-low) * (normalized if robot.gripper_move['sign'] == 1 else 1-normalized)
    _, ratio, offset = robot.gripper_move['mimic']
    return [primary, primary*ratio + offset]


def physical_normalized(robot, position, limits):
    """Physical travel fraction, independent of the native preload range."""
    endpoints = [min(limits[0][1], max(limits[0][0], physical_targets(robot, u)[0]))
                 for u in (0, 1)]
    closed, opened = endpoints
    if not all(map(math.isfinite, [position, closed, opened])) or opened == closed:
        raise ValueError('invalid physical gripper opening range')
    return min(1.0, max(0.0, (position-closed)/(opened-closed)))


def target_info(robot, normalized, limits):
    requested = physical_targets(robot, normalized)
    if (len(limits) != len(requested) or any(len(pair) != 2 or
            not all(math.isfinite(x) for x in pair) or pair[0] > pair[1] for pair in limits)):
        raise ValueError('invalid physical gripper limits')
    effective = [min(hi, max(lo, value)) for value, (lo, hi) in zip(requested, limits)]
    low, high = robot.gripper_scale
    if not math.isfinite(high-low) or high <= low:
        raise ValueError('invalid native gripper scale')
    value = (effective[0]-low)/(high-low)
    return dict(requested_joint_positions_m=requested, effective_joint_positions_m=effective,
                effective_normalized=physical_normalized(robot, effective[0], limits),
                effective_native_normalized=value if robot.gripper_move['sign'] == 1 else 1-value,
                limited=any(a != b for a, b in zip(requested, effective)))


def physical_state(robot, positions, limits):
    positions = [float(x) for x in positions]
    closed = target_info(robot, 0, limits)
    opened = target_info(robot, 1, limits)
    if len(positions) != len(closed['effective_joint_positions_m']) or not all(map(math.isfinite, positions)):
        raise ValueError('nonfinite or invalid physical gripper state')
    return dict(joint_names=list(robot.gripper_joints_name), joint_positions_m=positions,
                joint_limits_m=limits,
                opening_m=abs(positions[0]-closed['effective_joint_positions_m'][0]),
                opening_normalized=physical_normalized(robot, positions[0], limits),
                opening_reference='primary finger travel from physical closed limit; NOT total jaw gap',
                closed=all(abs(a-b) <= CLOSED_TOLERANCE_M for a,b in
                           zip(positions,closed['effective_joint_positions_m'])),
                closed_tolerance_m=CLOSED_TOLERANCE_M,
                reachable_normalized_range=sorted([closed['effective_native_normalized'],opened['effective_native_normalized']]),
                grasp_status='unknown')


def target_error(robot, measured, target):
    """Use both physical fingers; report error in native normalized units too."""
    errors = [abs(a-b) for a,b in zip(measured['joint_positions_m'],target['effective_joint_positions_m'])]
    spans = [abs(a-b) for a,b in zip(physical_targets(robot,0),physical_targets(robot,1))]
    if len(errors) != len(spans) or any(span <= 0 for span in spans):
        raise ValueError('invalid gripper feedback dimensions or mimic span')
    return max(error/span for error,span in zip(errors,spans)), max(errors)
