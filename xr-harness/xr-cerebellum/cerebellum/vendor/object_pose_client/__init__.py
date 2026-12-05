"""Lightweight client for the independent object-pose service."""

from __future__ import annotations

import io
import os
import threading
from pathlib import Path
from typing import Any

import grpc
import numpy as np
import PIL.Image

from . import object_pose_service_pb2 as pb
from . import object_pose_service_pb2_grpc as pbg


_address = os.environ.get("OBJECT_POSE_GRPC_ADDR", "localhost:50052")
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
                _stub = pbg.ObjectPoseServiceStub(_channel)
    return _stub


def _image_bytes(image: Any) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    if isinstance(image, (str, Path)):
        return Path(image).read_bytes()
    buffer = io.BytesIO()
    if isinstance(image, np.ndarray):
        image = PIL.Image.fromarray(image)
    if isinstance(image, PIL.Image.Image):
        image.convert("RGB").save(buffer, "PNG")
        return buffer.getvalue()
    raise TypeError(f"unsupported image type: {type(image).__name__}")


def _depth_bytes(depth: Any) -> bytes:
    if depth is None:
        return b""
    if isinstance(depth, (bytes, bytearray)):
        return bytes(depth)
    if isinstance(depth, (str, Path)):
        return Path(depth).read_bytes()
    if isinstance(depth, np.ndarray):
        array = np.asarray(depth)
        if np.issubdtype(array.dtype, np.integer):
            array = array.astype(np.uint16)
        else:
            array = (array * 1000).astype(np.uint16)
        buffer = io.BytesIO()
        PIL.Image.fromarray(array, mode="I;16").save(buffer, "PNG")
        return buffer.getvalue()
    raise TypeError(f"unsupported depth type: {type(depth).__name__}")


def _mask_bytes(mask: Any) -> bytes:
    if mask is None:
        return b""
    if isinstance(mask, (bytes, bytearray)):
        return bytes(mask)
    buffer = io.BytesIO()
    PIL.Image.fromarray(np.asarray(mask).astype(bool).astype(np.uint8) * 255, mode="L").save(buffer, "PNG")
    return buffer.getvalue()


def _mesh_payload(mesh: Any) -> tuple[bytes, str]:
    if mesh is None:
        return b"", ""
    if isinstance(mesh, (bytes, bytearray)):
        return bytes(mesh), "obj"
    if isinstance(mesh, (str, Path)):
        path = Path(mesh)
        return path.read_bytes(), path.suffix.lstrip(".") or "obj"
    if hasattr(mesh, "export"):
        exported = mesh.export(file_type="obj")
        return exported.encode() if isinstance(exported, str) else bytes(exported), "obj"
    raise TypeError(f"unsupported mesh type: {type(mesh).__name__}")


def estimate_object_pose(
    rgb: Any,
    prompt: str | None = None,
    *,
    depth: Any = None,
    mask: Any = None,
    mesh: Any = None,
    server_mesh_path: str | None = None,
    camera_intrinsics: dict | None = None,
    backend: str = "auto",
    use_sam3: bool = True,
    sam3_address: str | None = None,
    confidence_threshold: float = 0.5,
) -> dict:
    if mesh is not None and server_mesh_path:
        raise ValueError("pass either mesh or server_mesh_path, not both")
    if camera_intrinsics is None:
        if isinstance(rgb, (str, Path)):
            width, height = PIL.Image.open(rgb).size
        elif isinstance(rgb, PIL.Image.Image):
            width, height = rgb.size
        elif isinstance(rgb, np.ndarray):
            height, width = rgb.shape[:2]
        else:
            raise ValueError("camera_intrinsics is required when image size cannot be inspected")
        focal = max(width, height)
        camera_intrinsics = {
            "fx": focal, "fy": focal, "cx": width / 2, "cy": height / 2,
            "width": width, "height": height,
        }
    mesh_bytes, mesh_format = _mesh_payload(mesh)
    intrinsics = camera_intrinsics
    request = pb.ObjectPoseRequest(
        image_rgb=_image_bytes(rgb),
        image_depth=_depth_bytes(depth),
        prompt=prompt or "",
        mask_png=_mask_bytes(mask),
        mesh_bytes=mesh_bytes,
        mesh_format=mesh_format,
        mesh_path=server_mesh_path or "",
        camera=pb.CameraIntrinsics(
            fx=float(intrinsics["fx"]), fy=float(intrinsics["fy"]),
            cx=float(intrinsics["cx"]), cy=float(intrinsics["cy"]),
            width=int(intrinsics["width"]), height=int(intrinsics["height"]),
        ),
        backend=backend,
        sam3_address=sam3_address or "",
        confidence_threshold=float(confidence_threshold),
        use_sam3=bool(use_sam3),
    )
    response = _get_stub().EstimateObjectPose(request)
    if response.error:
        raise RuntimeError(f"object-pose server error: {response.error}")
    rotation = list(response.R)
    translation = list(response.t)
    return {
        "found": bool(response.found),
        "R": np.asarray(rotation).reshape(3, 3).tolist() if rotation else None,
        "t": translation or None,
        "score": float(response.score),
        "box": list(response.box) or None,
        "mask": np.asarray(PIL.Image.open(io.BytesIO(response.mask_png))) > 127 if response.mask_png else None,
        "backend": response.backend,
        "prompt": response.prompt,
        "image_size": [response.image_width, response.image_height],
        "inference_ms": float(response.inference_ms),
    }


def locate_object(
    sam3_result: dict,
    depth: Any,
    camera_intrinsics: dict,
    *,
    frame_id: str | None = None,
    min_depth_m: float = 0.05,
    max_depth_m: float = 10.0,
    min_valid_pixels: int = 20,
    outlier_iqr_scale: float = 1.5,
) -> dict:
    """Locate the instance returned by SAM3 using D2C-aligned depth."""
    if not isinstance(sam3_result, dict):
        raise TypeError("sam3_result must be the dict returned by segment_object")
    score = sam3_result.get("score")
    request = pb.LocateObjectRequest(
        image_depth=_depth_bytes(depth),
        mask_png=_mask_bytes(sam3_result.get("mask")),
        camera=pb.CameraIntrinsics(
            fx=float(camera_intrinsics["fx"]),
            fy=float(camera_intrinsics["fy"]),
            cx=float(camera_intrinsics["cx"]),
            cy=float(camera_intrinsics["cy"]),
            width=int(camera_intrinsics["width"]),
            height=int(camera_intrinsics["height"]),
        ),
        frame_id=frame_id or "",
        min_depth_m=float(min_depth_m),
        max_depth_m=float(max_depth_m),
        min_valid_pixels=int(min_valid_pixels),
        outlier_iqr_scale=float(outlier_iqr_scale),
        prompt=sam3_result.get("prompt") or "",
        source_found=bool(sam3_result.get("found", sam3_result.get("mask") is not None)),
        source_score=0.0 if score is None else float(score),
        source_box=sam3_result.get("box") or [],
    )
    response = _get_stub().LocateObject(request)
    if response.error:
        raise RuntimeError(f"object-locator server error: {response.error}")
    bbox = None
    if response.bbox_min:
        bbox = {
            "min": list(response.bbox_min),
            "max": list(response.bbox_max),
            "center": list(response.bbox_center),
            "extent": list(response.bbox_extent),
        }
    return {
        "found": bool(response.found),
        "reason": response.reason,
        "position": list(response.position) or None,
        "position_median": list(response.position_median) or None,
        "bbox_3d": bbox,
        "pixel_center": list(response.pixel_center) or None,
        "box": list(response.box) or None,
        "mask_size": [response.mask_width, response.mask_height],
        "valid_depth_ratio": float(response.valid_depth_ratio),
        "num_points": int(response.num_points),
        "frame_id": response.frame_id or None,
        "source_score": float(response.source_score),
        "source_box": list(response.source_box) or None,
        "prompt": response.prompt or None,
        "inference_ms": float(response.inference_ms),
    }


locate_obj = locate_object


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


__all__ = [
    "set_address", "estimate_object_pose", "locate_object", "locate_obj",
    "health", "close"
]
