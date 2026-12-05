"""Client library — same 3-function API as before, but routed via gRPC.

The client only needs numpy + Pillow + grpcio, NOT torch or sam3. This is the
whole point of the microservice split.

Usage:
    from sam3_client import detect_object, segment_object, detect_object_all
    # optional: set_address("192.0.2.69:50051")

    r = detect_object("cat.jpg", prompt="cat")
    m = segment_object("cat.jpg", prompt="cat ear")["mask"]
    all_ = detect_object_all("cat.jpg", prompt="cat")
"""

from __future__ import annotations

import io
import os
import threading
from pathlib import Path
from typing import Any

import grpc
import numpy as np
import PIL.Image

from . import sam3_service_pb2 as pb
from . import sam3_service_pb2_grpc as pbg


_DEFAULT_ADDR = os.environ.get("SAM3_GRPC_ADDR", "localhost:50051")
_addr = _DEFAULT_ADDR
_channel = None
_stub = None
_lock = threading.Lock()

_CHANNEL_OPTS = [
    ("grpc.max_send_message_length", 128 * 1024 * 1024),
    ("grpc.max_receive_message_length", 128 * 1024 * 1024),
]


def set_address(addr: str) -> None:
    """Point client at a different host:port. Resets channel."""
    global _addr, _channel, _stub
    with _lock:
        _addr = addr
        if _channel is not None:
            _channel.close()
        _channel = None
        _stub = None


def _get_stub() -> pbg.SAM3ServiceStub:
    global _channel, _stub
    if _stub is not None:
        return _stub
    with _lock:
        if _stub is None:
            _channel = grpc.insecure_channel(_addr, options=_CHANNEL_OPTS)
            _stub = pbg.SAM3ServiceStub(_channel)
    return _stub


def _to_jpeg_bytes(image: Any) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    if isinstance(image, (str, Path)):
        with open(image, "rb") as f:
            return f.read()
    if isinstance(image, PIL.Image.Image):
        buf = io.BytesIO()
        image.convert("RGB").save(buf, format="JPEG", quality=92)
        return buf.getvalue()
    if isinstance(image, np.ndarray):
        buf = io.BytesIO()
        PIL.Image.fromarray(image).convert("RGB").save(buf, format="JPEG", quality=92)
        return buf.getvalue()
    raise TypeError(f"unsupported image type: {type(image).__name__}")


def _decode_mask_png(data: bytes) -> np.ndarray:
    if not data:
        return None
    return np.array(PIL.Image.open(io.BytesIO(data))) > 127


def _instance_to_dict(inst: pb.Instance, with_mask: bool) -> dict:
    d = {
        "box": [float(inst.x1), float(inst.y1), float(inst.x2), float(inst.y2)],
        "score": float(inst.score),
    }
    if with_mask:
        d["mask"] = _decode_mask_png(inst.mask_png)
    return d


def detect_object(image: Any, prompt: str, confidence_threshold: float = 0.5) -> dict:
    """Fast: boxes + scores only, no mask decoding."""
    req = pb.DetectRequest(
        image=_to_jpeg_bytes(image),
        prompt=prompt,
        confidence_threshold=float(confidence_threshold),
        include_masks=False,
    )
    resp = _get_stub().Detect(req)
    if resp.error:
        raise RuntimeError(f"server error: {resp.error}")
    return {
        "count": len(resp.instances),
        "prompt": prompt,
        "image_size": [resp.image_width, resp.image_height],
        "boxes": [[i.x1, i.y1, i.x2, i.y2] for i in resp.instances],
        "scores": [float(i.score) for i in resp.instances],
        "inference_ms": float(resp.inference_ms),
    }


def segment_object(image: Any, prompt: str, confidence_threshold: float = 0.5) -> dict:
    """Top-1 instance with mask."""
    req = pb.DetectRequest(
        image=_to_jpeg_bytes(image),
        prompt=prompt,
        confidence_threshold=float(confidence_threshold),
        include_masks=True,
    )
    resp = _get_stub().Segment(req)
    if resp.error:
        raise RuntimeError(f"server error: {resp.error}")
    if not resp.found:
        return {"found": False, "mask": None, "box": None, "score": None, "prompt": prompt}
    d = _instance_to_dict(resp.instance, with_mask=True)
    d["found"] = True
    d["prompt"] = prompt
    return d


def detect_object_all(image: Any, prompt: str, confidence_threshold: float = 0.5) -> list[dict]:
    """All instances with masks, sorted by score descending."""
    req = pb.DetectRequest(
        image=_to_jpeg_bytes(image),
        prompt=prompt,
        confidence_threshold=float(confidence_threshold),
        include_masks=True,
    )
    resp = _get_stub().DetectAll(req)
    if resp.error:
        raise RuntimeError(f"server error: {resp.error}")
    return [_instance_to_dict(i, with_mask=True) for i in resp.instances]


def health(timeout_s: float | None = None) -> dict:
    resp = _get_stub().Health(pb.HealthRequest(), timeout=timeout_s)
    return {
        "healthy": bool(resp.healthy),
        "version": resp.version,
        "model_loaded": bool(resp.model_loaded),
        "device": resp.device,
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
    "set_address",
    "detect_object",
    "segment_object",
    "detect_object_all",
    "health",
    "close",
]
