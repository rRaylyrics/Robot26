"""Calibrated depth-to-color alignment helpers for MCP policies."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import yaml
from PIL import Image, ImageFilter


def _intrinsics(section: Mapping[str, Any], name: str) -> dict[str, float | int]:
    required = ("fx", "fy", "cx", "cy", "width", "height")
    missing = [key for key in required if key not in section]
    if missing:
        raise ValueError(f"{name} intrinsics missing fields: {missing}")
    result: dict[str, float | int] = {
        "fx": float(section["fx"]),
        "fy": float(section["fy"]),
        "cx": float(section["cx"]),
        "cy": float(section["cy"]),
        "width": int(section["width"]),
        "height": int(section["height"]),
    }
    if result["fx"] <= 0 or result["fy"] <= 0:
        raise ValueError(f"{name} focal lengths must be positive")
    return result


def _load_calibration(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(document, Mapping):
        raise ValueError("RGB-D calibration root must be a mapping")
    depth = _intrinsics(document.get("depth") or {}, "depth")
    color = _intrinsics(document.get("color") or {}, "color")
    extrinsics = document.get("depth_to_color") or {}
    rotation = np.asarray(extrinsics.get("rotation"), dtype=np.float64)
    translation = np.asarray(
        extrinsics.get("translation_m"), dtype=np.float64
    )
    if rotation.shape != (3, 3) or not np.isfinite(rotation).all():
        raise ValueError("depth_to_color.rotation must be a finite 3x3 matrix")
    if translation.shape != (3,) or not np.isfinite(translation).all():
        raise ValueError(
            "depth_to_color.translation_m must contain three finite metres"
        )
    return {
        "depth": depth,
        "color": color,
        "rotation": rotation,
        "translation": translation,
        "frame_id": str(
            document.get("color_frame_id")
            or "camera_head_front_color_optical_frame"
        ),
        "calibration_date": str(document.get("calibration_date") or ""),
        "camera_serial": str(document.get("camera_serial") or ""),
    }


def align_depth_to_color_target_cloud(
    *,
    depth_path: str | Path,
    mask_path: str | Path,
    calibration_path: str | Path,
    output_dir: str | Path,
    min_depth_mm: int = 50,
    max_depth_mm: int = 3000,
    mask_dilation_px: int = 2,
) -> dict[str, Any]:
    """Align raw depth to color pixels and save scene/target point clouds.

    The transform convention is ``p_color = R @ p_depth + t``.  Projection
    uses a nearest-pixel z-buffer.  Target points are selected from the color
    mask and filtered by a 1.5-IQR depth gate.
    """
    depth_path = Path(depth_path).expanduser().resolve(strict=True)
    mask_path = Path(mask_path).expanduser().resolve(strict=True)
    calibration_path = Path(calibration_path).expanduser().resolve(strict=True)
    output_dir = Path(output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    if not 1 <= int(min_depth_mm) < int(max_depth_mm) <= 20_000:
        raise ValueError("depth range must satisfy 1 <= min < max <= 20000 mm")
    if not 0 <= int(mask_dilation_px) <= 20:
        raise ValueError("mask_dilation_px must be in [0, 20]")

    calibration = _load_calibration(calibration_path)
    depth_intrinsics = calibration["depth"]
    color_intrinsics = calibration["color"]
    depth = np.asarray(Image.open(depth_path))
    if depth.ndim != 2 or depth.dtype != np.uint16:
        raise ValueError(
            f"raw depth must be uint16 HxW millimetres, got {depth.dtype} {depth.shape}"
        )
    expected_depth_shape = (
        int(depth_intrinsics["height"]),
        int(depth_intrinsics["width"]),
    )
    if depth.shape != expected_depth_shape:
        raise ValueError(
            f"depth shape {depth.shape} does not match calibration {expected_depth_shape}"
        )

    mask = np.asarray(Image.open(mask_path).convert("L")) > 127
    expected_color_shape = (
        int(color_intrinsics["height"]),
        int(color_intrinsics["width"]),
    )
    if mask.shape != expected_color_shape:
        raise ValueError(
            f"mask shape {mask.shape} does not match color calibration {expected_color_shape}"
        )
    dilation = int(mask_dilation_px)
    selection_mask = mask
    if dilation:
        selection_mask = np.asarray(
            Image.fromarray(mask.astype(np.uint8) * 255).filter(
                ImageFilter.MaxFilter(2 * dilation + 1)
            )
        ) > 127

    valid = (
        (depth >= int(min_depth_mm))
        & (depth <= int(max_depth_mm))
    )
    rows, cols = np.nonzero(valid)
    if not len(rows):
        raise RuntimeError("raw depth contains no valid pixels in the requested range")
    z_depth = depth[valid].astype(np.float64) / 1000.0
    x_depth = (
        (cols.astype(np.float64) - float(depth_intrinsics["cx"]))
        * z_depth
        / float(depth_intrinsics["fx"])
    )
    y_depth = (
        (rows.astype(np.float64) - float(depth_intrinsics["cy"]))
        * z_depth
        / float(depth_intrinsics["fy"])
    )
    points_depth = np.column_stack((x_depth, y_depth, z_depth))
    points_color = (
        points_depth @ calibration["rotation"].T
        + calibration["translation"]
    )

    z_color = points_color[:, 2]
    projectable = np.isfinite(points_color).all(axis=1) & (z_color > 1e-6)
    points_color = points_color[projectable]
    z_color = points_color[:, 2]
    projected_x = np.rint(
        points_color[:, 0]
        * float(color_intrinsics["fx"])
        / z_color
        + float(color_intrinsics["cx"])
    ).astype(np.int64)
    projected_y = np.rint(
        points_color[:, 1]
        * float(color_intrinsics["fy"])
        / z_color
        + float(color_intrinsics["cy"])
    ).astype(np.int64)
    color_width = int(color_intrinsics["width"])
    color_height = int(color_intrinsics["height"])
    inside = (
        (projected_x >= 0)
        & (projected_x < color_width)
        & (projected_y >= 0)
        & (projected_y < color_height)
    )
    projected_x = projected_x[inside]
    projected_y = projected_y[inside]
    z_color = z_color[inside]

    aligned_flat = np.full(color_width * color_height, np.inf, dtype=np.float64)
    pixel_indices = projected_y * color_width + projected_x
    np.minimum.at(aligned_flat, pixel_indices, z_color)
    aligned_m = aligned_flat.reshape(color_height, color_width)
    aligned_valid = np.isfinite(aligned_m)
    aligned_mm = np.zeros((color_height, color_width), dtype=np.uint16)
    aligned_mm[aligned_valid] = np.clip(
        np.rint(aligned_m[aligned_valid] * 1000.0), 1, 65535
    ).astype(np.uint16)

    scene_rows, scene_cols = np.nonzero(aligned_valid)
    scene_z = aligned_m[aligned_valid]
    scene_x = (
        (scene_cols.astype(np.float64) - float(color_intrinsics["cx"]))
        * scene_z
        / float(color_intrinsics["fx"])
    )
    scene_y = (
        (scene_rows.astype(np.float64) - float(color_intrinsics["cy"]))
        * scene_z
        / float(color_intrinsics["fy"])
    )
    scene_points = np.column_stack((scene_x, scene_y, scene_z))

    target_selector = selection_mask[scene_rows, scene_cols]
    target_points = scene_points[target_selector]
    if len(target_points) < 20:
        raise RuntimeError(
            f"aligned target has only {len(target_points)} points; need at least 20"
        )
    q1, q3 = np.percentile(target_points[:, 2], [25, 75])
    iqr = float(q3 - q1)
    if iqr > 1e-6:
        keep = (
            (target_points[:, 2] >= q1 - 1.5 * iqr)
            & (target_points[:, 2] <= q3 + 1.5 * iqr)
        )
        if int(keep.sum()) >= 20:
            target_points = target_points[keep]

    identifier = uuid.uuid4().hex
    aligned_depth_path = output_dir / f"d2c-depth-{identifier}.png"
    pointcloud_path = output_dir / f"d2c-scene-{identifier}.npy"
    target_pointcloud_path = output_dir / f"d2c-target-{identifier}.npy"
    Image.fromarray(aligned_mm).save(aligned_depth_path)
    np.save(pointcloud_path, scene_points.astype(np.float32))
    np.save(target_pointcloud_path, target_points.astype(np.float32))

    bbox_min = np.percentile(target_points, 5, axis=0)
    bbox_max = np.percentile(target_points, 95, axis=0)
    return {
        "aligned_depth_path": str(aligned_depth_path),
        "pointcloud_path": str(pointcloud_path),
        "target_pointcloud_path": str(target_pointcloud_path),
        "scene_point_count": int(len(scene_points)),
        "target_point_count": int(len(target_points)),
        "target_position": target_points.mean(axis=0).tolist(),
        "target_position_median": np.median(target_points, axis=0).tolist(),
        "target_bbox_3d": {
            "min": bbox_min.tolist(),
            "max": bbox_max.tolist(),
            "center": ((bbox_min + bbox_max) / 2.0).tolist(),
            "extent": (bbox_max - bbox_min).tolist(),
        },
        "camera_intrinsics": color_intrinsics,
        "frame_id": calibration["frame_id"],
        "calibration_date": calibration["calibration_date"],
        "camera_serial": calibration["camera_serial"],
        "calibration_path": str(calibration_path),
        "mask_path": str(mask_path),
        "depth_path": str(depth_path),
        "mask_dilation_px": dilation,
    }


__all__ = ["align_depth_to_color_target_cloud"]
