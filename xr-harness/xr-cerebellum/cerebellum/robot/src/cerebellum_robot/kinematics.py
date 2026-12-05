"""Bounded FK/IK conversion using Pinocchio, without device or motion I/O.

Install xr-cerebellum-robot[kinematics]. A model is explicitly bound by URDF
digest, joint order, base frame and tool frame; a device name is never a model.
Native robot IK remains preferred. These numerical results do not certify a
collision-free path or make a checkpoint transferable to another morphology.
"""
from __future__ import annotations
import hashlib
import math
import time
import xml.etree.ElementTree as ET


class KinematicsError(ValueError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


class PinocchioKinematics:
    """Fixed-base scalar-joint model; explicit unsupported-model rejection."""
    def __init__(self, urdf, *, sha256, joint_names, base_frame, tool_frame):
        if not isinstance(urdf, str) or len(urdf.encode()) > 4*1024*1024:
            raise KinematicsError('invalid_model', 'URDF must be bounded XML text')
        if hashlib.sha256(urdf.encode()).hexdigest() != sha256:
            raise KinematicsError('model_digest_mismatch', 'URDF does not match the declared SHA256')
        if '<!DOCTYPE' in urdf.upper() or '<!ENTITY' in urdf.upper():
            raise KinematicsError('invalid_model', 'URDF entity declarations are not supported')
        root = ET.fromstring(urdf)
        if root.tag != 'robot': raise KinematicsError('invalid_model', 'URDF root must be robot')
        if len(root.findall('joint')) > 64:
            raise KinematicsError('model_capacity', 'At most 64 joints per conversion model')
        children = {j.find('child').get('link') for j in root.findall('joint') if j.find('child') is not None}
        roots = {link.get('name') for link in root.findall('link')} - children
        if roots != {base_frame}:
            raise KinematicsError('base_frame_mismatch', 'Declared base must be the URDF fixed root')
        try:
            import pinocchio as pin
            import numpy as np
        except ImportError as exc:
            raise KinematicsError('solver_unavailable', 'Install xr-cerebellum-robot[kinematics]') from exc
        self.pin, self.np = pin, np
        self.model = pin.buildModelFromXML(urdf)
        if any(j.nq != 1 or j.nv != 1 for j in list(self.model.joints)[1:]):
            raise KinematicsError('unsupported_joint', 'Only fixed-base scalar bounded joints are supported')
        actual = list(self.model.names)[1:]
        if list(joint_names) != actual or len(set(actual)) != len(actual):
            raise KinematicsError('joint_order_mismatch', 'Declared joint order must match the bound URDF model')
        self.joint_names = tuple(actual)
        if not actual or not self.model.existFrame(tool_frame):
            raise KinematicsError('tool_frame_missing', 'A named tool frame and active joints are required')
        self.frame = self.model.getFrameId(tool_frame)
        self.lower, self.upper = self.model.lowerPositionLimit.copy(), self.model.upperPositionLimit.copy()
        self.velocity = self.model.velocityLimit.copy()
        if (not np.all(np.isfinite(self.lower)) or not np.all(np.isfinite(self.upper))
                or not np.all(self.upper > self.lower) or np.any(np.abs(self.lower) > 1e6)
                or np.any(np.abs(self.upper) > 1e6) or not np.all(np.isfinite(self.velocity))
                or np.any(self.velocity <= 0)):
            raise KinematicsError('joint_limits_missing', 'Finite position and positive velocity limits are required')
        self.identity = dict(sha256=sha256, joint_names=actual, base_frame=base_frame, tool_frame=tool_frame,
                             solver='pinocchio', solver_version=pin.__version__)

    def _joints(self, joints):
        q = self.np.asarray(joints, dtype=float)
        if q.shape != (self.model.nq,) or not self.np.all(self.np.isfinite(q)):
            raise KinematicsError('invalid_joints', 'Joint vector has wrong length or nonfinite values')
        if self.np.any(q < self.lower) or self.np.any(q > self.upper):
            raise KinematicsError('joint_limits_exceeded', 'Joint vector is outside the declared model limits')
        return q.copy()

    def _target(self, pose):
        p = self.np.asarray(pose, dtype=float)
        if p.shape != (7,) or not self.np.all(self.np.isfinite(p)):
            raise KinematicsError('invalid_pose', 'Pose must be finite xyz + quaternion xyzw')
        norm = float(self.np.linalg.norm(p[3:]))
        if abs(norm-1) > .001:
            raise KinematicsError('invalid_quaternion', 'Quaternion must be normalized')
        return self.pin.SE3(self.pin.Quaternion(p[3:]/norm).matrix(), p[:3])

    def _placement(self, data, q):
        self.pin.forwardKinematics(self.model, data, q)
        self.pin.updateFramePlacements(self.model, data)
        return data.oMf[self.frame]

    def forward(self, joints):
        q = self._joints(joints)
        pose = self._placement(self.model.createData(), q)
        return [*pose.translation.tolist(), *self.pin.Quaternion(pose.rotation).coeffs().tolist()]

    def inverse(self, pose, *, seed, max_iterations=200, timeout_s=.25,
                position_tolerance_m=1e-4, rotation_tolerance_rad=1e-3):
        if isinstance(max_iterations, bool) or not isinstance(max_iterations, int) or not 1 <= max_iterations <= 2000:
            raise KinematicsError('invalid_budget', 'IK iteration budget must be 1..2000')
        for value in (timeout_s, position_tolerance_m, rotation_tolerance_rad):
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise KinematicsError('invalid_budget', 'IK budgets and tolerances must be positive and finite')
        q = self._joints(seed); target = self._target(pose)
        data = self.model.createData(); deadline = time.monotonic()+timeout_s
        # Pinocchio's documented CLIK algorithm: SE(3) logarithm, Jlog6 and
        # damped least squares. Backtracking and hard joint bounds fail closed.
        for _ in range(max_iterations):
            current = self._placement(data, q)
            delta = current.actInv(target)
            error = self.pin.log6(delta).vector
            if (self.np.linalg.norm(delta.translation) <= position_tolerance_m
                    and self.np.linalg.norm(self.pin.log3(delta.rotation)) <= rotation_tolerance_rad):
                return q.tolist()
            if time.monotonic() >= deadline: break
            jac = self.pin.computeFrameJacobian(self.model, data, q, self.frame, self.pin.LOCAL)
            jac = -self.pin.Jlog6(delta.inverse()) @ jac
            velocity = -jac.T @ self.np.linalg.solve(jac @ jac.T + 1e-6*self.np.eye(6), error)
            step = self.np.clip(velocity, -.15, .15)
            cost = float(error @ error)
            accepted = False
            for factor in (1., .5, .25, .125, .0625, .03125):
                candidate = q+factor*step
                if self.np.any(candidate < self.lower) or self.np.any(candidate > self.upper): continue
                residual = self.pin.log6(self._placement(data, candidate).actInv(target)).vector
                if float(residual @ residual) < cost:
                    q = candidate; accepted = True; break
            if not accepted: break
        raise KinematicsError('ik_not_converged', 'No feasible converged IK solution within the local seed, limits and budget')

    def inverse_trajectory(self, poses, *, seed, command_dt_s):
        """Validate the whole conversion before returning any executable rows."""
        if isinstance(command_dt_s, bool) or not math.isfinite(command_dt_s) or command_dt_s <= 0:
            raise KinematicsError('invalid_period', 'Command period must be positive and finite')
        if not isinstance(poses, (list, tuple)) or not 1 <= len(poses) <= 256:
            raise KinematicsError('invalid_trajectory', 'Trajectory must contain 1..256 poses')
        previous = self._joints(seed)
        rows = []
        for pose in poses:
            q = self.np.asarray(self.inverse(pose, seed=previous))
            if self.np.any(self.np.abs(q-previous) > self.velocity*command_dt_s + 1e-9):
                raise KinematicsError('joint_velocity_exceeded', 'IK trajectory exceeds declared joint velocity; no rows emitted')
            rows.append(q.tolist()); previous = q
        return rows


def calculate(request):
    """Common calculation boundary for the platform; deliberately performs no Write."""
    model = request['model']
    solver = PinocchioKinematics(**model)
    operation = request['operation']
    inputs = request['input']
    if operation == 'forward': result = solver.forward(inputs['joints'])
    elif operation == 'inverse': result = solver.inverse(inputs['pose'], seed=inputs['seed'])
    elif operation == 'inverse_trajectory': result = solver.inverse_trajectory(**inputs)
    else: raise KinematicsError('unsupported_conversion', 'Supported operations: forward, inverse, inverse_trajectory')
    return dict(ok=True, result=result, model=solver.identity, motion_executed=False,
                validation_scope='kinematics_and_joint_limits; collision checking and device binding are separate')


if __name__ == '__main__':
    import json
    import sys
    try:
        payload = sys.stdin.buffer.read(5*1024*1024+1)
        if len(payload) > 5*1024*1024: raise KinematicsError('request_capacity', 'Conversion request too large')
        response = calculate(json.loads(payload))
    except Exception as exc:
        response = dict(ok=False, code=getattr(exc,'code','invalid_conversion'), error=str(exc), motion_executed=False)
    print(json.dumps(response, allow_nan=False))
