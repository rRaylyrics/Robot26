"""Pure numeric multiview geometry; no sensors, scene ground truth or robot control."""
import math


def _dot(a, b):
    return sum(x*y for x, y in zip(a, b))


def _solve(matrix, vector):
    rows = [list(row) + [v] for row, v in zip(matrix, vector)]
    for i in range(3):
        pivot = max(range(i, 3), key=lambda j: abs(rows[j][i]))
        rows[i], rows[pivot] = rows[pivot], rows[i]
        if abs(rows[i][i]) < 1e-12:
            raise ValueError('Singular camera geometry')
        divisor = rows[i][i]
        rows[i] = [v/divisor for v in rows[i]]
        for j in range(3):
            if j != i:
                factor = rows[j][i]
                rows[j] = [a-factor*b for a, b in zip(rows[j], rows[i])]
    return [row[3] for row in rows]


def _matrix(value, n):
    if len(value) != n or any(len(row) != n for row in value):
        raise ValueError(f'Expected {n} by {n} matrix')
    result = [[float(v) for v in row] for row in value]
    if not all(math.isfinite(v) for row in result for v in row):
        raise ValueError('Nonfinite camera calibration')
    return result


def triangulate(views, max_reprojection_error_px=3.0, min_ray_angle_deg=1.0):
    """Fit >=2 rays from undistorted pixels, K and optical T_world_camera (metres).

    All views must observe the same stationary point and use the same world frame.
    Rigid transforms map camera to world: optical +X right, +Y down, +Z forward.
    Returns no point for ill-conditioned, behind-camera or inconsistent geometry.
    """
    if len(views) < 2:
        raise ValueError('Triangulation needs at least two views of the same point')
    if not (0 < max_reprojection_error_px < math.inf and 0 < min_ray_angle_deg <= 90):
        raise ValueError('Invalid triangulation quality thresholds')
    cameras, rays, centers = [], [], []
    for view in views:
        if view.get('distortion_model', 'none') not in ('none', 'rectified') or any(view.get('distortion_coefficients', [])):
            raise ValueError('Use undistorted/rectified pixels and matching K; distorted pixels are unsupported')
        K, T = _matrix(view['K'], 3), _matrix(view['T_world_camera'], 4)
        if K[0][0] <= 0 or K[1][1] <= 0 or max(abs(K[2][i] - (i == 2)) for i in range(3)) > 1e-9:
            raise ValueError('K must have positive focal lengths and last row [0, 0, 1]')
        pixel = [float(v) for v in view['pixel']]
        if len(pixel) != 2 or not all(map(math.isfinite, pixel)):
            raise ValueError('pixel must be finite [u, v]')
        if 'image_size' in view:
            size = view['image_size']
            if len(size) != 2 or any(not math.isfinite(v) or v <= 0 or int(v) != v for v in size):
                raise ValueError('image_size must be positive integer [width, height]')
            if any(p < 0 or p >= n for p, n in zip(pixel, size)):
                raise ValueError('pixel is outside image_size; use native image coordinates')
        R = [row[:3] for row in T[:3]]
        determinant = sum(R[0][i] * (R[1][(i+1)%3]*R[2][(i+2)%3] - R[1][(i+2)%3]*R[2][(i+1)%3]) for i in range(3))
        if (max(abs(T[3][i] - (i == 3)) for i in range(4)) > 1e-6 or
                abs(determinant - 1) > 1e-5 or
                max(abs(_dot(a, b) - (i == j)) for i, a in enumerate(R) for j, b in enumerate(R)) > 1e-5):
            raise ValueError('T_world_camera must be a rigid camera-to-world transform')
        camera_ray = _solve(K, pixel + [1.0])
        ray = [_dot(row, camera_ray) for row in R]
        norm = math.sqrt(_dot(ray, ray))
        rays.append([v/norm for v in ray])
        centers.append([row[3] for row in T[:3]])
        cameras.append((K, R, pixel))
    angle = max(math.degrees(math.acos(min(1.0, abs(_dot(a, b)))))
                for i, a in enumerate(rays) for b in rays[i+1:])
    result = dict(ok=False, point_world_m=None, ray_angle_deg=angle)
    if angle < min_ray_angle_deg:
        return dict(result, reason='Insufficient parallax; use another camera/viewpoint')
    projections = [[[(i == j) - ray[i]*ray[j] for j in range(3)] for i in range(3)] for ray in rays]
    A = [[sum(P[i][j] for P in projections) for j in range(3)] for i in range(3)]
    b = [sum(_dot(P[i], center) for P, center in zip(projections, centers)) for i in range(3)]
    try:
        point = _solve(A, b)
    except ValueError as exc:
        return dict(result, reason=str(exc))
    errors, depths, distances = [], [], []
    for (K, R, pixel), center, ray in zip(cameras, centers, rays):
        relative = [a-b for a, b in zip(point, center)]
        camera_point = [_dot(column, relative) for column in zip(*R)]
        depths.append(camera_point[2])
        if camera_point[2] <= 1e-9:
            return dict(result, reason='Estimated point is at or behind a camera', depths_m=depths)
        projected = [_dot(row, camera_point) for row in K]
        if abs(projected[2]) < 1e-12:
            return dict(result, reason='Invalid image projection')
        errors.append(math.hypot(*(projected[i]/projected[2]-pixel[i] for i in (0, 1))))
        along = _dot(relative, ray)
        distances.append(math.sqrt(sum((v-along*d)**2 for v, d in zip(relative, ray))))
    result.update(reprojection_errors_px=errors, depths_m=depths, ray_distances_m=distances)
    if max(errors) > max_reprojection_error_px:
        return dict(result, reason='Reprojection error exceeds threshold; recheck correspondence/calibration')
    return dict(result, ok=True, point_world_m=point, reason='')
