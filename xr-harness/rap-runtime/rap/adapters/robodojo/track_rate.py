"""Online joint-space rate limiting; no IK, path search or collision planning.

Each call samples only the next physics interval of a bounded acceleration /
velocity move to rest at the current target. Position and velocity survive
control/input boundaries. Retargeting brakes before reversing when necessary.
"""
import math
import numpy as np

VELOCITY_RAD_S = 0.8
ACCELERATION_RAD_S2 = 2.0


def advance_axis(position, velocity, target, dt, vmax, amax):
    remaining = dt
    # An externally disturbed/initialized overspeed cannot be removed with an
    # instantaneous velocity change while also respecting acceleration.
    if abs(velocity) > vmax:
        acc = -math.copysign(amax, velocity)
        duration = min(remaining, (abs(velocity) - vmax) / amax)
        position += velocity * duration + .5 * acc * duration**2
        velocity += acc * duration
        remaining -= duration
        if remaining <= 1e-12:
            return position, velocity
    distance = target - position
    if abs(distance) < 1e-12 and abs(velocity) < 1e-12:
        return target, 0.0
    stop_distance = velocity * abs(velocity) / (2 * amax)
    direction = 1.0 if distance >= stop_distance else -1.0
    u = direction * velocity
    peak = min(vmax, math.sqrt(max(0.0, amax * direction * distance + .5 * u*u)))
    accelerate = max(0.0, (peak-u) / amax)
    cruise_distance = direction * distance - (2 * peak*peak-u*u) / (2*amax)
    cruise = max(0.0, cruise_distance / peak) if peak > 1e-12 else 0.0
    decelerate = peak / amax
    for acceleration, duration in ((direction*amax, accelerate), (0., cruise), (-direction*amax, decelerate)):
        take = min(remaining, duration)
        position += velocity*take + .5*acceleration*take*take
        velocity += acceleration*take
        remaining -= take
        if remaining <= 1e-12:
            return position, velocity
    return target, 0.0


def sample(position, velocity, target, dt, count, vmax, amax=ACCELERATION_RAD_S2):
    q, v = np.asarray(position, dtype=float).copy(), np.asarray(velocity, dtype=float).copy()
    rows = []
    for _ in range(count):
        for j in range(len(q)):
            q[j], v[j] = advance_axis(q[j], v[j], target[j], dt, vmax[j], amax)
        rows.append(dict(position=q.tolist(), velocity=v.tolist()))
    return rows


def stopping_position(position, velocity, amax=ACCELERATION_RAD_S2):
    q, v = np.asarray(position), np.asarray(velocity)
    return (q + v * np.abs(v) / (2*amax)).tolist()
