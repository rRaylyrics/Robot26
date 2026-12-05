"""Lightweight client for the independent grasp service."""

from __future__ import annotations

import io
import os
import threading
from pathlib import Path
from typing import Any

import grpc
import numpy as np
import PIL.Image

from . import grasp_service_pb2 as pb
from . import grasp_service_pb2_grpc as pbg


_address = os.environ.get("GRASP_GRPC_ADDR", "localhost:50053")
_channel = None
_stub = None
_lock = threading.Lock()
_OPTIONS = [
    ("grpc.max_send_message_length", 128 * 1024 * 1024),
    ("grpc.max_receive_message_length", 128 * 1024 * 1024),
]


def set_address(address: str) -> None:
    global _address, _channel, _stub
    with _lock:
        _address = address
        if _channel is not None:
            _channel.close()
        _channel = _stub = None


def _get_stub():
    global _channel, _stub
    if _stub is None:
        with _lock:
            if _stub is None:
                _channel = grpc.insecure_channel(_address, options=_OPTIONS)
                _stub = pbg.GraspServiceStub(_channel)
    return _stub


def _pointcloud_payload(pointcloud: Any) -> tuple[bytes, str]:
    if isinstance(pointcloud, (bytes, bytearray)):
        return bytes(pointcloud), "ply"
    if isinstance(pointcloud, (str, Path)):
        path = Path(pointcloud)
        return path.read_bytes(), "npy" if path.suffix == ".npy" else "ply"
    if isinstance(pointcloud, np.ndarray):
        buffer = io.BytesIO()
        np.save(buffer, pointcloud.astype(np.float32))
        return buffer.getvalue(), "npy"
    if hasattr(pointcloud, "points"):
        buffer = io.BytesIO()
        np.save(buffer, np.asarray(pointcloud.points, dtype=np.float32))
        return buffer.getvalue(), "npy"
    raise TypeError(f"unsupported pointcloud type: {type(pointcloud).__name__}")


def _mask_bytes(mask: Any) -> bytes:
    if mask is None:
        return b""
    if isinstance(mask, (bytes, bytearray)):
        return bytes(mask)
    buffer = io.BytesIO()
    PIL.Image.fromarray(np.asarray(mask).astype(bool).astype(np.uint8) * 255, mode="L").save(buffer, "PNG")
    return buffer.getvalue()


def _depth_bytes(depth: Any) -> bytes:
    if depth is None:
        return b""
    if isinstance(depth, (bytes, bytearray)):
        return bytes(depth)
    if isinstance(depth, (str, Path)):
        return Path(depth).read_bytes()
    array = np.asarray(depth)
    if np.issubdtype(array.dtype, np.integer):
        array = array.astype(np.uint16)
    else:
        array = (array * 1000).astype(np.uint16)
    buffer = io.BytesIO()
    PIL.Image.fromarray(array, mode="I;16").save(buffer, "PNG")
    return buffer.getvalue()


def estimate_grasp_poses(
    pointcloud: Any,
    *,
    target_mask_3d: np.ndarray | None = None,
    target_mask_2d: np.ndarray | None = None,
    depth: Any = None,
    camera_intrinsics: dict | None = None,
    gripper_width: float = 0.08,
    top_k: int = 10,
    backend: str = "auto",
) -> list[dict]:
    pointcloud_bytes, pointcloud_format = _pointcloud_payload(pointcloud)
    request = pb.GraspRequest(
        pointcloud=pointcloud_bytes,
        pointcloud_format=pointcloud_format,
        target_mask_png=_mask_bytes(target_mask_2d),
        image_depth=_depth_bytes(depth),
        gripper_width=float(gripper_width),
        top_k=int(top_k),
        backend=backend,
    )
    if target_mask_3d is not None:
        request.target_mask_3d = np.asarray(target_mask_3d, dtype=np.uint8).tobytes()
    if target_mask_2d is not None:
        if depth is None or camera_intrinsics is None:
            raise ValueError("target_mask_2d requires depth and camera_intrinsics")
        request.camera.CopyFrom(pb.CameraIntrinsics(
            fx=float(camera_intrinsics["fx"]), fy=float(camera_intrinsics["fy"]),
            cx=float(camera_intrinsics["cx"]), cy=float(camera_intrinsics["cy"]),
            width=int(camera_intrinsics["width"]), height=int(camera_intrinsics["height"]),
        ))
    response = _get_stub().EstimateGraspPoses(request)
    if response.error:
        raise RuntimeError(f"grasp server error: {response.error}")
    result = []
    for grasp in response.grasps:
        orientation = list(grasp.orientation)
        result.append({
            "position": list(grasp.position),
            "orientation": np.asarray(orientation).reshape(3, 3).tolist(),
            "quaternion": list(grasp.quaternion),
            "width": float(grasp.width),
            "score": float(grasp.score),
            "approach": grasp.approach,
            "depth": float(grasp.depth),
            "backend": response.backend,
        })
    return result


def health(timeout_s: float | None = None) -> dict:
    response = _get_stub().Health(pb.HealthRequest(), timeout=timeout_s)
    return {
        "healthy": response.healthy, "version": response.version,
        "model_loaded": response.model_loaded, "device": response.device,
        "backend": response.backend,
    }


def close() -> None:
    """Close the module-level channel without changing its address."""
    global _channel, _stub
    with _lock:
        if _channel is not None:
            _channel.close()
        _channel = None
        _stub = None


__all__ = ["set_address", "estimate_grasp_poses", "health", "close"]
