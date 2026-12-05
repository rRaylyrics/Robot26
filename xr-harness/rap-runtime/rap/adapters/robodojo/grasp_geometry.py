"""Geometric grasp frame from the loaded parallel-finger collision meshes.

This is a RAP-derived reference, not an asset-authored TCP or contact detector.
"""
import numpy as np


def contact_center(triangles, inward):
    """Area centroid of the innermost planar face facing the other finger."""
    triangles = np.asarray(triangles, dtype=float)
    normals = np.cross(triangles[:, 1]-triangles[:, 0], triangles[:, 2]-triangles[:, 0])
    areas = np.linalg.norm(normals, axis=1) / 2
    normals /= np.maximum(2 * areas[:, None], 1e-20)
    centers = triangles.mean(axis=1)
    aligned = (normals @ inward > 1-1e-5) & (areas > 1e-12)
    if not aligned.any():
        raise ValueError('Finger collision mesh has no planar inward contact face')
    planes = centers @ inward
    selected = aligned & (np.abs(planes - planes[aligned].max()) < 1e-6)
    return np.average(centers[selected], weights=areas[selected], axis=0)


def jaw_opening(geometry, positions):
    """Total inner-face separation, projected along the asset's opening axis."""
    gap = geometry['jaw_opening']
    return max(0.0, float(gap['reference_gap_m'] + np.dot(
        np.asarray(positions) - gap['reference_joint_positions_m'],
        gap['joint_coefficients'])))


def describe_grasp(stage, root_path, joint_names, closed_positions, ee_link):
    """Read static local contact points once per loaded/reset scene, on its owner thread."""
    from pxr import Usd, UsdGeom, UsdPhysics, Gf
    joints = {p.GetName(): UsdPhysics.PrismaticJoint(p)
              for p in Usd.PrimRange(stage.GetPrimAtPath(root_path))
              if p.IsA(UsdPhysics.PrismaticJoint)}
    if len(joint_names) != 2:
        raise ValueError('Grasp center requires two parallel prismatic fingers')
    cache, contacts, reference_points = UsdGeom.XformCache(), [], []
    finger_bounds = []
    for name, closed in zip(joint_names, closed_positions):
        joint = joints[name]
        if str(joint.GetBody0Rel().GetTargets()[0]) != root_path + '/' + ee_link:
            raise ValueError('Gripper fingers must attach to the native EEF link')
        path = str(joint.GetBody1Rel().GetTargets()[0])
        finger = stage.GetPrimAtPath(path)
        axis = np.eye(3)['XYZ'.index(joint.GetAxisAttr().Get())]
        # Local joint +axis is the opening direction, including the mirrored finger.
        inward = -np.asarray(Gf.Rotation(joint.GetLocalRot1Attr().Get()).TransformDir(Gf.Vec3d(*axis)))
        inverse = np.linalg.inv(np.asarray(cache.GetLocalToWorldTransform(finger)).T)
        triangles, meshes = [], []
        for prim in Usd.PrimRange(finger):
            if not prim.IsA(UsdGeom.Mesh):
                continue
            ancestor = prim
            while ancestor != finger and not ancestor.HasAPI(UsdPhysics.CollisionAPI):
                ancestor = ancestor.GetParent()
            if not ancestor.HasAPI(UsdPhysics.CollisionAPI) or UsdPhysics.CollisionAPI(ancestor).GetCollisionEnabledAttr().Get() is False:
                continue
            mesh = UsdGeom.Mesh(prim)
            if any(n != 3 for n in mesh.GetFaceVertexCountsAttr().Get()):
                raise ValueError('Grasp contact geometry requires triangulated collision meshes')
            T = inverse @ np.asarray(cache.GetLocalToWorldTransform(prim)).T
            points = np.asarray(mesh.GetPointsAttr().Get()) @ T[:3, :3].T + T[:3, 3]
            faces = np.asarray(mesh.GetFaceVertexIndicesAttr().Get()).reshape(-1, 3)
            if mesh.GetOrientationAttr().Get() == 'leftHanded':
                faces = faces[:, ::-1]
            triangles.extend(points[faces]); meshes.append(str(prim.GetPath()))
        if not triangles:
            raise ValueError(f'No collision mesh for gripper finger {path}')
        point = contact_center(triangles, inward)
        def joint_frame(position, rotation):
            T = np.eye(4)
            T[:3, :3] = np.asarray(Gf.Matrix3d(rotation)).T
            T[:3, 3] = position
            return T
        parent = joint_frame(joint.GetLocalPos0Attr().Get(), joint.GetLocalRot0Attr().Get())
        child = joint_frame(joint.GetLocalPos1Attr().Get(), joint.GetLocalRot1Attr().Get())
        displacement = np.eye(4); displacement[:3, 3] = axis * closed
        T = parent @ displacement @ np.linalg.inv(child)
        reference_points.append(T[:3, :3] @ point + T[:3, 3])
        vertices = np.asarray(triangles).reshape(-1, 3) @ T[:3, :3].T + T[:3, 3]
        finger_bounds.append((vertices.min(axis=0), vertices.max(axis=0)))
        contacts.append(dict(joint=name, link=finger.GetName(),
            point_in_link=point.tolist(), reference_position_m=closed, mesh_paths=meshes,
            opening_axis_tcp=(parent[:3, :3] @ axis).tolist()))
    T = np.eye(4); T[:3, 3] = np.mean(reference_points, axis=0)
    for contact, bounds in zip(contacts, finger_bounds):
        contact["collision_bounds_tcp_at_reference"] = (np.asarray(bounds) - T[:3, 3]).tolist()
    # Project face separation, not centroid distance: tangential offsets are not width.
    opening_axis = np.asarray(contacts[0]['opening_axis_tcp'])
    gap = dict(axis_tcp=opening_axis.tolist(),
        reference_gap_m=float((reference_points[0]-reference_points[1]) @ opening_axis),
        reference_joint_positions_m=list(closed_positions), joint_names=list(joint_names),
        joint_coefficients=[float(np.asarray(c['opening_axis_tcp']) @ opening_axis) * sign
                            for c, sign in zip(contacts, (1, -1))],
        definition='Total distance between inner finger contact planes in metres: max(0, reference_gap_m + dot(joint_positions_m - reference_joint_positions_m, joint_coefficients)). Derived from USD collision faces and prismatic joint frames; not object width or grasp detection.')
    fingertip = dict(axis_tcp=[1, 0, 0],
        offset_m=float(max(high[0] for _, high in finger_bounds) - T[0, 3]),
        definition="Farthest finger collision vertex along native EEF/TCP +X, relative to grasp TCP. Axial extent, not a new TCP or world-Z clearance. Finger bounds use the closed reference; translate each by opening_axis_tcp * (measured joint position - reference_position_m) before applying T_world_tcp.")
    return dict(T_eef_tcp=T.tolist(),
        source='RAP-derived from loaded USD collision meshes and prismatic joints',
        definition='Fixed grasp TCP: midpoint of inward contact-face area centroids at physically closed reference positions; axes equal native EEF. Not instantaneous object contact.',
        position_unit='m', contacts=contacts, fingertip_extent=fingertip, jaw_opening=gap)
