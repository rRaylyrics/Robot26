"""Read sensor calibration, never scene/object ground truth. Optical axes are ROS/OpenCV."""
import numpy as np
from .constants import ARMS, CAMERAS, SIDES, SIDE_OF_ARM


def attach_render_parameters(env):
    """绑定官方 tiled 采集器的实际 render product，不创建第二套图像采集。"""
    import omni.replicator.core as rep
    env._rap_camera_params = {}
    for name, product in zip(env.camera_manager.camera_names[0], env.capture_manager.tiled_render_products):
        annotator = rep.AnnotatorRegistry.get_annotator('CameraParams', device='cpu')
        annotator.attach([product.path])
        env._rap_camera_params[name] = annotator


def pose_matrix(pose):
    """XYZ/XYZW pose to T_world_tcp; same origin and tool as end_pose."""
    p = array(pose)
    if p.shape != (7,) or np.linalg.norm(p[3:]) == 0:
        raise ValueError('pose requires XYZ and a nonzero XYZW quaternion')
    x, y, z, w = p[3:] / np.linalg.norm(p[3:])
    T = np.eye(4)
    T[:3, :3] = [[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)],
                 [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)],
                 [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)]]
    T[:3, 3] = p[:3]
    return T


def base_references(env, robots):
    """Loaded articulation bases plus an explicit virtual dual-arm assembly frame.

    RoboDojo has two separately mounted arms, not a Quanta chassis. The common
    frame is defined at the midpoint of their roots with the first root's axes.
    It is a retargeting reference, not an invented physical chassis calibration.
    """
    rm = env.robot_manager
    origin = array(rm.scene.env_origins[0])
    bases = []
    for robot in robots:
        entity = rm.robot_key[rm.robot_list.index(robot)]
        position = array(entity.data.root_pos_w[0]) - origin
        wxyz = array(entity.data.root_quat_w[0])
        bases.append(pose_matrix([*position, *wxyz[1:], wxyz[0]]))
    body = bases[0].copy()
    body[:3, 3] = np.mean([value[:3, 3] for value in bases], axis=0)
    return bases, body


def calibration(record, parent_frame, T_world_parent):
    """Only static calibration belongs in Describe, never live world poses."""
    keys = ('width', 'height', 'K', 'projection_model', 'distortion_model',
            'distortion_coefficients', 'optical_frame_convention', 'position_unit',
            'pixel_convention', 'image_transform')
    return {**{key: record[key] for key in keys},
            'mount': dict(parent_frame=parent_frame,
                T_parent_camera=(np.linalg.inv(T_world_parent) @ record['T_world_camera']).tolist()),
            'transform_convention': 'T_A_B maps B to A; row-major matrices; column vectors; metres'}


def camera_descriptions(env, robots, tools):
    """Read the loaded SDK optics and USD mounting links, only on Isaac's owner thread."""
    from pxr import Usd, UsdGeom, UsdPhysics
    from isaacsim.core.utils.stage import get_current_stage
    rm, manager = env.robot_manager, env.camera_manager
    origin = array(rm.scene.env_origins[0])
    tcp_paths = {}
    tcp_frames = {}
    for side, arm, robot in zip(SIDES, ARMS, robots):
        entity = rm.robot_key[rm.robot_list.index(robot)]
        path = entity.root_physx_view.prim_paths[0] + '/' + robot.ee_link_name
        tcp_paths[path] = arm + '.tcp'
        tcp_frames[arm] = dict(tcp_frame=arm + '.tcp', eef_frame=arm+'.eef', eef_link=robot.ee_link_name,
                              tcp_definition=tools[side]['definition'], T_eef_tcp=tools[side]['T_eef_tcp'],
                              tcp_geometry=tools[side])
    sensors = dict(zip(manager.camera_names[0], manager.cameras[0]))
    stage, result = get_current_stage(), {}
    # A camera may sit on separate links rigidly attached to the TCP. Collapse
    # only enabled fixed joints, never a revolute/prismatic joint, into that frame.
    fixed = {}
    for prim in stage.Traverse():
        if not prim.IsA(UsdPhysics.FixedJoint):
            continue
        joint = UsdPhysics.FixedJoint(prim)
        if joint.GetJointEnabledAttr().Get() is False:
            continue
        a, b = joint.GetBody0Rel().GetTargets(), joint.GetBody1Rel().GetTargets()
        if a and b:
            a, b = str(a[0]), str(b[0])
            fixed.setdefault(a, set()).add(b)
            fixed.setdefault(b, set()).add(a)
    for name, native in CAMERAS.items():
        record = inspect_camera(sensors[native], origin, env._rap_camera_params[native].get_data())
        link = manager.camera_config[native].camera.get('mount_link')
        parent, T = 'environment_world', np.eye(4)
        if link:
            path = '/World/envs/env_0/' + link
            pending, seen = [path], set()
            while pending:
                candidate = pending.pop()
                if candidate in tcp_paths:
                    path = candidate
                    break
                if candidate not in seen:
                    seen.add(candidate)
                    pending.extend(fixed.get(candidate, set()) - seen)
            parent = tcp_paths.get(path, link)
            # USD matrices use row vectors; RAP uses column vectors.
            T = np.asarray(UsdGeom.Xformable(stage.GetPrimAtPath(path)).ComputeLocalToWorldTransform(
                Usd.TimeCode.Default()), dtype=float).T.copy()
            if path in tcp_paths:
                T = T @ tools[SIDE_OF_ARM[tcp_paths[path].split('.')[0]]]['T_eef_tcp']
            T[:3, 3] -= origin
        result[name] = dict(optical_frame_id=native + '_optical', **calibration(record, parent, T))
        if link:
            result[name]['mount']['link'] = link
    return result, tcp_frames


def array(value):
    if hasattr(value, 'detach'):
        value = value.detach().cpu().numpy()
    result = np.asarray(value, dtype=float)
    if not np.isfinite(result).all():
        raise ValueError('Nonfinite camera calibration')
    return result


def inspect_camera(camera, environment_origin, parameters):
    width, height = map(int, camera.get_resolution())
    # Isaac 的 USD aperture 字段可能与渲染器的 aspect-fit 不一致；以实际投影为准。
    if not parameters:
        raise ValueError('Camera render projection is not ready')
    projection = array(parameters['cameraProjection']).reshape(4, 4)
    # CameraParams 使用 USD 行向量、OpenGL -Z 前向；输出仍是 OpenCV +Z 内参。
    K = np.array([[projection[0, 0] * width / 2, 0, (1 - projection[2, 0]) * width / 2],
                  [0, projection[1, 1] * height / 2, (1 + projection[2, 1]) * height / 2],
                  [0, 0, 1]])
    view = array(camera.get_view_matrix_ros())  # SDK world -> optical camera, column vectors
    model = camera.get_lens_distortion_model()
    if model != 'pinhole':
        raise ValueError(f'Unsupported camera projection: {model}; cannot claim zero distortion')
    if K.shape != (3, 3) or view.shape != (4, 4) or width < 1 or height < 1:
        raise ValueError('Invalid camera calibration dimensions')
    if K[0, 0] <= 0 or K[1, 1] <= 0 or not np.allclose(K[2], [0, 0, 1]):
        raise ValueError('Invalid pinhole intrinsics')
    transform = np.linalg.inv(view)
    transform[:3, 3] -= array(environment_origin)
    rotation = transform[:3, :3]
    if (not np.allclose(rotation.T @ rotation, np.eye(3), atol=1e-5)
            or not np.isclose(np.linalg.det(rotation), 1, atol=1e-5)
            or not np.allclose(transform[3], [0, 0, 0, 1])):
        raise ValueError('Camera transform is not rigid')
    return dict(width=width, height=height, K=K.tolist(), projection_model='pinhole',
                distortion_model='none', distortion_coefficients=[],
                T_world_camera=transform.tolist(), reference_frame='environment_world',
                optical_frame_convention='+X right, +Y down, +Z forward', position_unit='m',
                transform_convention='row-major matrix; column vectors; camera optical to environment_world',
                pixel_convention='u right, v down; native image pixel coordinates',
                image_transform='native_unmodified')


def camera_metadata(env, *, episode_id, simulation_step, capture_id):
    manager = env.camera_manager
    sensors = dict(zip(manager.camera_names[0], manager.cameras[0]))
    origin = env.robot_manager.scene.env_origins[0]
    result = {}
    for name, native in CAMERAS.items():
        record = inspect_camera(sensors[native], origin, env._rap_camera_params[native].get_data())
        result[name] = dict(record, camera_id=name, optical_frame_id=native + '_optical',
                            episode_id=episode_id, simulation_step=simulation_step,
                            capture_id=capture_id,
                            synchronization='same owner-thread snapshot; physics fixed during RGB and pose acquisition')
    return result
