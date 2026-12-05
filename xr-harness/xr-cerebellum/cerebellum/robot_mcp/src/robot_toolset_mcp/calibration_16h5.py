"""Live tag16h5 Head-to-right-arm grasp-pose calibration.

The tag board is observed by the fixed Head color camera and the moving right
wrist camera in the same robot observation.  A shared tag gives
``T_right_camera_from_head`` without relying on a previously captured wrist
pose.  The live right flange pose and fixed wrist hand-eye calibration then
complete the transform into the right-arm neutral/control frame.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import cv2
import numpy as np
import yaml


def _matrix(value: Any, rows: int, columns: int, label: str) -> np.ndarray:
    result = np.asarray(value, dtype=np.float64)
    if result.shape != (rows, columns) or not np.isfinite(result).all():
        raise ValueError(f"{label} must be a finite {rows}x{columns} matrix")
    return result


def _vector(value: Any, size: int, label: str) -> np.ndarray:
    result = np.asarray(value, dtype=np.float64).reshape(-1)
    if result.size != size or not np.isfinite(result).all():
        raise ValueError(f"{label} must contain {size} finite values")
    return result


def _rotation_angle_deg(rotation: np.ndarray) -> float:
    cosine = np.clip((np.trace(rotation) - 1.0) / 2.0, -1.0, 1.0)
    return math.degrees(math.acos(float(cosine)))


def _project_rotation(value: np.ndarray) -> np.ndarray:
    u, _, vt = np.linalg.svd(value)
    rotation = u @ vt
    if np.linalg.det(rotation) < 0.0:
        u[:, -1] *= -1.0
        rotation = u @ vt
    return rotation


def _quaternion_to_rotation(quaternion: Sequence[float]) -> np.ndarray:
    x, y, z, w = _vector(quaternion, 4, "right.end_pose quaternion")
    norm = float(np.linalg.norm([x, y, z, w]))
    if norm < 1e-9:
        raise ValueError("right.end_pose quaternion has zero norm")
    x, y, z, w = (np.asarray([x, y, z, w]) / norm).tolist()
    return np.asarray(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def _rotation_to_euler_xyz(rotation: np.ndarray) -> list[float]:
    pitch = math.asin(max(-1.0, min(1.0, -float(rotation[2, 0]))))
    if abs(math.cos(pitch)) > 1e-7:
        roll = math.atan2(float(rotation[2, 1]), float(rotation[2, 2]))
        yaw = math.atan2(float(rotation[1, 0]), float(rotation[0, 0]))
    else:
        roll = math.atan2(-float(rotation[1, 2]), float(rotation[1, 1]))
        yaw = 0.0
    return [roll, pitch, yaw]


def load_16h5_calibration(path: str | Path) -> dict[str, Any]:
    """Load and validate the checked-in live tag/hand-eye calibration."""
    source = Path(path).expanduser().resolve()
    document = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    if not isinstance(document, Mapping) or int(document.get("version", 0)) != 1:
        raise ValueError(f"unsupported 16h5 calibration file: {source}")
    tag = document.get("tag") or {}
    head = document.get("head_camera") or {}
    right = document.get("right_camera") or {}
    hand_eye = document.get("right_hand_eye") or {}
    grasp = document.get("grasp_mapping") or {}
    for label, value in (
        ("tag", tag),
        ("head_camera", head),
        ("right_camera", right),
        ("right_hand_eye", hand_eye),
        ("grasp_mapping", grasp),
    ):
        if not isinstance(value, Mapping):
            raise ValueError(f"{label} must be a mapping in {source}")
    if str(tag.get("family") or "").lower() != "tag16h5":
        raise ValueError("only the tag16h5 family is supported")
    tag_size_m = float(tag.get("size_m", 0.0))
    if not 0.005 <= tag_size_m <= 0.25:
        raise ValueError("tag.size_m must be in [0.005, 0.25]")

    def camera(value: Mapping[str, Any], label: str) -> dict[str, Any]:
        intrinsic = _matrix(value.get("intrinsic"), 3, 3, f"{label}.intrinsic")
        distortion = _vector(
            value.get("distortion", ()),
            4 if value.get("distortion_model") == "fisheye" else 5,
            f"{label}.distortion",
        )
        model = str(value.get("distortion_model") or "pinhole")
        if model not in {"pinhole", "fisheye"}:
            raise ValueError(f"unsupported {label}.distortion_model: {model}")
        return {"intrinsic": intrinsic, "distortion": distortion, "model": model}

    preferred_ids = tuple(int(value) for value in tag.get("preferred_ids", ()))
    if not preferred_ids:
        raise ValueError("tag.preferred_ids must not be empty")
    result = {
        "source": str(source),
        "tag_size_m": tag_size_m,
        "preferred_ids": preferred_ids,
        "allow_other_common_ids": bool(tag.get("allow_other_common_ids", False)),
        "minimum_common_tags": int(tag.get("minimum_common_tags", 1)),
        "max_reprojection_rms_px": float(tag.get("max_reprojection_rms_px", 3.0)),
        "max_translation_spread_m": float(tag.get("max_translation_spread_m", 0.025)),
        "max_rotation_spread_deg": float(tag.get("max_rotation_spread_deg", 3.0)),
        "head": camera(head, "head_camera"),
        "right": camera(right, "right_camera"),
        "right_camera_from_flange": _matrix(
            hand_eye.get("transform_right_camera_from_flange"),
            4,
            4,
            "right_hand_eye.transform_right_camera_from_flange",
        ),
        "tcp_offset_from_flange_m": _vector(
            grasp.get("tcp_offset_from_flange_m"),
            3,
            "grasp_mapping.tcp_offset_from_flange_m",
        ),
        "rotation_grasp_from_tcp": _matrix(
            grasp.get("rotation_grasp_from_tcp"),
            3,
            3,
            "grasp_mapping.rotation_grasp_from_tcp",
        ),
        "calibration_date": str(document.get("calibration_date") or ""),
        "robot_sn": str(document.get("robot_sn") or ""),
    }
    if result["minimum_common_tags"] < 1:
        raise ValueError("tag.minimum_common_tags must be positive")
    if not np.allclose(result["right_camera_from_flange"][3], [0, 0, 0, 1]):
        raise ValueError("right hand-eye transform must end in [0, 0, 0, 1]")
    return result


def _detect_tags(image: np.ndarray) -> dict[int, np.ndarray]:
    dictionary = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_16h5)
    parameters = cv2.aruco.DetectorParameters()
    parameters.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
    corners, ids, _ = cv2.aruco.ArucoDetector(
        dictionary, parameters
    ).detectMarkers(image)
    if ids is None:
        return {}
    return {
        int(tag_id): corner.reshape(4, 2).astype(np.float64)
        for corner, tag_id in zip(corners, ids.reshape(-1), strict=True)
    }


def _tag_pose(
    corners: np.ndarray,
    tag_size_m: float,
    camera: Mapping[str, Any],
) -> tuple[np.ndarray, float]:
    half = tag_size_m / 2.0
    object_points = np.asarray(
        [[-half, half, 0], [half, half, 0], [half, -half, 0], [-half, -half, 0]],
        dtype=np.float64,
    )
    intrinsic = camera["intrinsic"]
    distortion = camera["distortion"]
    solve_corners = corners
    solve_distortion = distortion
    if camera["model"] == "fisheye":
        solve_corners = cv2.fisheye.undistortPoints(
            corners.reshape(1, -1, 2),
            intrinsic,
            distortion.reshape(-1, 1),
            P=intrinsic,
        ).reshape(4, 2)
        solve_distortion = np.zeros(4, dtype=np.float64)
    ok, rotation_vector, translation_vector = cv2.solvePnP(
        object_points,
        solve_corners,
        intrinsic,
        solve_distortion,
        flags=cv2.SOLVEPNP_IPPE_SQUARE,
    )
    if not ok:
        raise RuntimeError("tag16h5 solvePnP failed")
    rotation, _ = cv2.Rodrigues(rotation_vector)
    transform = np.eye(4, dtype=np.float64)
    transform[:3, :3] = rotation
    transform[:3, 3] = translation_vector.reshape(3)
    if camera["model"] == "fisheye":
        projected, _ = cv2.fisheye.projectPoints(
            object_points.reshape(1, -1, 3),
            rotation_vector,
            translation_vector,
            intrinsic,
            distortion.reshape(-1, 1),
        )
    else:
        projected, _ = cv2.projectPoints(
            object_points,
            rotation_vector,
            translation_vector,
            intrinsic,
            distortion,
        )
    error = corners - projected.reshape(4, 2)
    rms_px = float(math.sqrt(np.mean(np.sum(error * error, axis=1))))
    return transform, rms_px


def _fuse_transforms(transforms: Sequence[np.ndarray]) -> np.ndarray:
    transform = np.eye(4, dtype=np.float64)
    transform[:3, :3] = _project_rotation(
        np.mean([value[:3, :3] for value in transforms], axis=0)
    )
    transform[:3, 3] = np.median(
        [value[:3, 3] for value in transforms], axis=0
    )
    return transform


def estimate_right_camera_from_head(
    head_image_path: str | Path,
    right_image_path: str | Path,
    calibration: Mapping[str, Any],
) -> dict[str, Any]:
    """Estimate a live Head->right-camera transform from shared 16h5 tags."""
    head_image = cv2.imread(str(head_image_path), cv2.IMREAD_COLOR)
    right_image = cv2.imread(str(right_image_path), cv2.IMREAD_COLOR)
    if head_image is None or right_image is None:
        raise ValueError("failed to read Head or right RGB image")
    head_tags = _detect_tags(head_image)
    right_tags = _detect_tags(right_image)
    common = set(head_tags) & set(right_tags)
    preferred = [value for value in calibration["preferred_ids"] if value in common]
    selected_ids = preferred
    if not selected_ids and calibration["allow_other_common_ids"]:
        selected_ids = sorted(common)
    if len(selected_ids) < calibration["minimum_common_tags"]:
        raise RuntimeError(
            "live 16h5 calibration needs at least "
            f"{calibration['minimum_common_tags']} shared preferred tag(s); "
            f"head={sorted(head_tags)}, right={sorted(right_tags)}, "
            f"preferred={list(calibration['preferred_ids'])}"
        )

    accepted: list[tuple[int, np.ndarray, float, float]] = []
    rejected: list[dict[str, Any]] = []
    for tag_id in selected_ids:
        head_from_tag, head_error = _tag_pose(
            head_tags[tag_id], calibration["tag_size_m"], calibration["head"]
        )
        right_from_tag, right_error = _tag_pose(
            right_tags[tag_id], calibration["tag_size_m"], calibration["right"]
        )
        if max(head_error, right_error) > calibration["max_reprojection_rms_px"]:
            rejected.append(
                {
                    "tag_id": tag_id,
                    "reason": "reprojection_error",
                    "head_reprojection_rms_px": head_error,
                    "right_reprojection_rms_px": right_error,
                }
            )
            continue
        accepted.append(
            (
                tag_id,
                right_from_tag @ np.linalg.inv(head_from_tag),
                head_error,
                right_error,
            )
        )
    if len(accepted) < calibration["minimum_common_tags"]:
        raise RuntimeError(
            f"no reliable shared 16h5 tags remain after PnP validation: {rejected}"
        )

    provisional = _fuse_transforms([value[1] for value in accepted])
    inliers: list[tuple[int, np.ndarray, float, float]] = []
    diagnostics: list[dict[str, Any]] = []
    for tag_id, transform, head_error, right_error in accepted:
        translation_spread = float(
            np.linalg.norm(transform[:3, 3] - provisional[:3, 3])
        )
        rotation_spread = _rotation_angle_deg(
            transform[:3, :3] @ provisional[:3, :3].T
        )
        item = {
            "tag_id": tag_id,
            "head_reprojection_rms_px": head_error,
            "right_reprojection_rms_px": right_error,
            "translation_spread_m": translation_spread,
            "rotation_spread_deg": rotation_spread,
        }
        if (
            translation_spread <= calibration["max_translation_spread_m"]
            and rotation_spread <= calibration["max_rotation_spread_deg"]
        ):
            inliers.append((tag_id, transform, head_error, right_error))
            item["inlier"] = True
        else:
            item["inlier"] = False
            item["reason"] = "transform_spread"
        diagnostics.append(item)
    if len(inliers) < calibration["minimum_common_tags"]:
        raise RuntimeError(
            f"shared 16h5 transforms are inconsistent: {diagnostics}"
        )
    fused = _fuse_transforms([value[1] for value in inliers])
    return {
        "transform_right_camera_from_head": fused,
        "head_detected_tag_ids": sorted(head_tags),
        "right_detected_tag_ids": sorted(right_tags),
        "common_tag_ids": sorted(common),
        "used_tag_ids": [value[0] for value in inliers],
        "tag_diagnostics": diagnostics,
        "rejected_tags": rejected,
    }


def right_control_from_head(
    live_calibration: Mapping[str, Any],
    robot_state: Mapping[str, Any],
    calibration: Mapping[str, Any],
) -> np.ndarray:
    """Complete Head->right-neutral from live tags, hand-eye, and flange state."""
    if bool(robot_state.get("busy", False)):
        raise RuntimeError("robot must be stationary while computing live 16h5 calibration")
    right = robot_state.get("right")
    if not isinstance(right, Mapping):
        raise ValueError("robot state is missing the right arm")
    pose = _vector(right.get("end_pose", ()), 7, "right.end_pose")
    neutral_from_flange = np.eye(4, dtype=np.float64)
    neutral_from_flange[:3, :3] = _quaternion_to_rotation(pose[3:])
    neutral_from_flange[:3, 3] = pose[:3]
    return (
        neutral_from_flange
        @ np.linalg.inv(calibration["right_camera_from_flange"])
        @ live_calibration["transform_right_camera_from_head"]
    )


def transform_grasp_poses(
    candidates: Sequence[Mapping[str, Any]],
    transform_right_control_from_head: np.ndarray,
    calibration: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Convert Head-frame AnyGrasp results to right TCP and flange commands."""
    transform = _matrix(
        transform_right_control_from_head, 4, 4, "transform_right_control_from_head"
    )
    output: list[dict[str, Any]] = []
    for rank, candidate in enumerate(candidates, start=1):
        raw_position = _vector(candidate.get("position", ()), 3, "grasp.position")
        raw_rotation = _matrix(candidate.get("orientation"), 3, 3, "grasp.orientation")
        rotation = _project_rotation(raw_rotation)
        if float(np.linalg.det(raw_rotation)) <= 0.0:
            raise ValueError("grasp.orientation must be right-handed")
        depth_m = float(candidate.get("depth") or 0.0)
        if not math.isfinite(depth_m) or not 0.0 <= depth_m <= 0.10:
            raise ValueError("grasp.depth must be in [0, 0.10] metres")
        depth_compensation = rotation[:, 0] * depth_m
        head_tcp_position = raw_position + depth_compensation
        control_tcp_position = (
            transform[:3, :3] @ head_tcp_position + transform[:3, 3]
        )
        control_tcp_rotation = (
            transform[:3, :3]
            @ rotation
            @ calibration["rotation_grasp_from_tcp"]
        )
        control_tcp_rotation = _project_rotation(control_tcp_rotation)
        flange_position = control_tcp_position - (
            control_tcp_rotation @ calibration["tcp_offset_from_flange_m"]
        )
        rpy = _rotation_to_euler_xyz(control_tcp_rotation)
        output.append(
            {
                "rank": rank,
                "score": float(candidate.get("score", 0.0)),
                "width_m": float(candidate.get("width", 0.0)),
                "depth_m": depth_m,
                "arm": "right",
                "control_frame": "right_arm_neutral",
                "tcp_pose": {
                    "xyz_m": control_tcp_position.tolist(),
                    "rpy_xyz_rad": rpy,
                    "rotation": control_tcp_rotation.tolist(),
                },
                "flange_command_pose": {
                    "xyz_m": flange_position.tolist(),
                    "rpy_xyz_rad": rpy,
                },
                "head_camera_grasp": {
                    "raw_position_m": raw_position.tolist(),
                    "depth_compensation_m": depth_compensation.tolist(),
                    "tcp_position_m": head_tcp_position.tolist(),
                    "orientation": rotation.tolist(),
                },
            }
        )
    return output
