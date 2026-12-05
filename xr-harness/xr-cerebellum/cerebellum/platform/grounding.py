"""Validation and prompt serialization for frozen multi-view image grounding.

存储布局（Step 3/4 从 server.py 平移拆出，行为零变化）：grounding 工件根目录
常量 GROUNDINGS_ROOT 与只读取视图 grounding_dir / grounding_manifest /
ready_grounding 也归本模块——它们是 grounding 域的文件形状知识（<root>/<id>/
manifest.json），/run 请求校验（run_request.py，未应用/不存在的 grounding_id
要在拿锁前 400）与 server 的 grounding 捕获/保存端点共用同一份路径与就绪判定，
不再各自拼写。写路径（manifest 落盘、目录创建）仍留 server 端点，经 import
别名调用本模块的目录/清单函数。
"""

from __future__ import annotations

import math
import os
import re
import sys
from pathlib import Path

from data_sources.data_root import data_path
import data_sources.json_store as json_store

# 通道层（L1.5 叶子包）在 cerebellum/bindings/：流名归一（`front_rgb` →
# `camera_front`）是通道层的职责，本模块只调用。缺包时降级为恒等函数并记下原因
# ——历史清单（旧 stream_id）仍可读，但"归一能力缺失"会在日志里明说，不静默。
_CEREBELLUM_ROOT = Path(__file__).resolve().parent.parent
if str(_CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(_CEREBELLUM_ROOT))
try:
    from bindings.vendor_camera import canonical_stream as _canonical_stream
    _STREAM_NORMALIZER_ERROR = ""
except Exception as _exc:  # noqa: BLE001
    def _canonical_stream(name):  # type: ignore[misc]
        return str(name or "")

    _STREAM_NORMALIZER_ERROR = f"{type(_exc).__name__}: {_exc}"


# Frozen multi-view grounding 工件根目录（随数据卷持久；见 server.py 顶部部署
# env 清单：CEREBELLUM_GROUNDINGS_ROOT，缺省 /data/cerebellum/groundings）。
GROUNDINGS_ROOT = os.environ.get(
    "CEREBELLUM_GROUNDINGS_ROOT", data_path("groundings")
)
# grounding_id 形状（server 侧历史名 _valid_grounding_id 的正则原样迁入）：
# grd- + 12 位小写十六进制——server 捕获端点铸造、目录名即 id，路径拼接前先过
# 白名单，杜绝以目录穿越形态指定任意读取路径。
GROUNDING_ID_RE = re.compile(r"grd-[a-f0-9]{12}")


def valid_grounding_id(value):
    # server 侧历史名 _valid_grounding_id。
    return bool(GROUNDING_ID_RE.fullmatch(str(value or "")))


def grounding_dir(grounding_id):
    # server 侧历史名 _grounding_dir：非法 id 抛 GroundingError（捕获端点映射
    # 400；_ready_grounding 经 grounding_manifest 吞成 None 再按「未应用」400）。
    if not valid_grounding_id(grounding_id):
        raise GroundingError("invalid grounding_id")
    return os.path.join(GROUNDINGS_ROOT, grounding_id)


def normalize_manifest_streams(manifest):
    """把清单里各 view 的 `stream_id` 归一到规范流名（**返回副本，不改入参**）。

    这是历史的兼容读口：2026-09 之前落盘的清单存的是 `front_rgb` /
    `left_wrist_rgb` / `right_wrist_rgb`。写侧只写规范名，读侧在**唯一入口**
    `grounding_manifest()` 上归一——于是 prompt 文本、WebUI、/run 校验拿到的
    一律是规范名，历史目录也不会读不出来。

    未知流名**原样保留**（`canonical_stream()` 的契约）：宁可让上层按
    "不是三路之一" 报错，也不在这里把它悄悄改成某一路。
    """
    if not isinstance(manifest, dict):
        return manifest
    views = manifest.get("views")
    if not isinstance(views, list):
        return manifest
    normalized = []
    changed = False
    for view in views:
        if not isinstance(view, dict):
            normalized.append(view)
            continue
        raw = view.get("stream_id")
        if raw is None:
            normalized.append(view)
            continue
        canonical = _canonical_stream(str(raw))
        if canonical == str(raw):
            normalized.append(view)
            continue
        copy = dict(view)
        copy["stream_id"] = canonical
        normalized.append(copy)
        changed = True
    if not changed:
        return manifest
    result = dict(manifest)
    result["views"] = normalized
    return result


def grounding_manifest(grounding_id):
    # server 侧历史名 _grounding_manifest：dict-or-None 尽力读（缺文件/坏 JSON/
    # 顶层非 dict/非法 id 一律 None，由调用方按业务判定）。**读出来先归一
    # stream_id**：历史清单里的旧键名在此一次性收敛，下游只见规范名。
    try:
        return normalize_manifest_streams(
            json_store.read_dict(
                os.path.join(grounding_dir(grounding_id), "manifest.json")))
    except GroundingError:
        return None


def ready_grounding(grounding_id):
    # server 侧历史名 _ready_grounding（/run 校验链调用）：空的 grounding_id 直通
    # (None, None)；manifest 不是 dict 或 status != ready 则 GroundingError（handler
    # 映射 400）。提前构建一次 prompt 文本，让超长的文本适配在 run 锁与 motion
    # 预检之前就失败。
    if not grounding_id:
        return None, None
    manifest = grounding_manifest(grounding_id)
    if not isinstance(manifest, dict) or manifest.get("status") != "ready":
        raise GroundingError("grounding_id is missing or has not been applied")
    # Build once here so an overlong text adapter fails before the run lock or motion preflight.
    grounding_prompt(manifest)
    return manifest, os.path.join(grounding_dir(grounding_id), "manifest.json")


STREAM_ORDER = ("camera_left", "camera_front", "camera_right")
TARGET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
POINT_ROLES = ("object_point", "interaction_point")
COORDINATE_CONVENTION = {
    "origin": "top-left",
    "axes": "x-right-y-down",
    "scale": 1000,
    "point_pixel_range": "[0,width-1] x [0,height-1]",
    "bbox_pixel_range": "[0,width] x [0,height]",
    "formula": "coord_1000 = round(pixel / image_dimension * 1000)",
}


class GroundingError(ValueError):
    pass


def _integer(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GroundingError(f"{label} must be an integer")
    if not math.isfinite(value) or int(value) != value:
        raise GroundingError(f"{label} must be an integer")
    return int(value)


def _coord1000(pixel, dimensions):
    # 必须与前端(web/src/grounding.ts 的 pointCoord1000/bboxCoord1000)按 JS Math.round(半数进位)
    # 对齐: 服务端会对客户端提交的 coord_1000 逐值强校验, 不等即 400。Python 内建 round 是
    # 银行家舍入(round(12.5)=12), 偶数宽相机(如 1280)下 pixel=16 → 16/1280*1000=12.5 这类边界
    # 双端必然分歧, 标注点恰好落在这些像素时提交必败。故显式 half-up: floor(x+0.5),
    # 在本函数的 0..1000 正值域上与 JS Math.round 完全一致。
    return [
        max(0, min(1000, int(math.floor(value / dimension * 1000 + 0.5))))
        for value, dimension in zip(pixel, dimensions)
    ]


def _annotation(value, *, width, height, label):
    if not isinstance(value, dict):
        raise GroundingError(f"{label} must be an object")
    kind = str(value.get("type") or "")
    if kind not in ("point", "bbox"):
        raise GroundingError(f"{label}.type must be point or bbox")
    target_id = str(value.get("target_id") or "").strip()
    if not TARGET_ID_RE.fullmatch(target_id):
        raise GroundingError(f"{label}.target_id is invalid")
    text_label = str(value.get("label") or "").strip()
    if len(text_label) > 80 or any(ord(char) < 32 for char in text_label):
        raise GroundingError(f"{label}.label is invalid")
    pixel = value.get("pixel")
    expected_len = 2 if kind == "point" else 4
    if not isinstance(pixel, list) or len(pixel) != expected_len:
        raise GroundingError(f"{label}.pixel must contain {expected_len} integers")
    pixel = [_integer(item, f"{label}.pixel") for item in pixel]
    if kind == "point":
        if not (0 <= pixel[0] < width and 0 <= pixel[1] < height):
            raise GroundingError(f"{label}.pixel point is outside the image")
        dimensions = (width, height)
        role = str(value.get("role") or "interaction_point")
        if role not in POINT_ROLES:
            raise GroundingError(f"{label}.role must be object_point or interaction_point")
    else:
        x1, y1, x2, y2 = pixel
        if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
            raise GroundingError(f"{label}.pixel bbox is outside the image or empty")
        dimensions = (width, height, width, height)
        role = None
    expected_coord = _coord1000(pixel, dimensions)
    submitted_coord = value.get("coord_1000")
    if submitted_coord is not None:
        if not isinstance(submitted_coord, list) or len(submitted_coord) != expected_len:
            raise GroundingError(f"{label}.coord_1000 must contain {expected_len} integers")
        submitted_coord = [_integer(item, f"{label}.coord_1000") for item in submitted_coord]
        if submitted_coord != expected_coord:
            raise GroundingError(f"{label}.coord_1000 does not match original image dimensions")
    result = {
        "target_id": target_id,
        "type": kind,
        "pixel": pixel,
        "coord_1000": expected_coord,
    }
    if role:
        result["role"] = role
    if text_label:
        result["label"] = text_label
    return result


def validate_grounding_submission(capture, payload):
    """Join a browser annotation payload to its immutable capture metadata."""
    if not isinstance(capture, dict) or capture.get("status") not in ("captured", "ready"):
        raise GroundingError("grounding capture is unavailable")
    submitted = payload.get("views") if isinstance(payload, dict) else None
    if not isinstance(submitted, list):
        raise GroundingError("views must be an array")
    # 捕获元数据里的 stream_id 先归一（历史 capture 可能带旧键名）。
    expected = {}
    for view in capture.get("views", []):
        if not isinstance(view, dict):
            continue
        key = _canonical_stream(view.get("stream_id"))
        if key:
            expected[key] = view
    if set(expected) != set(STREAM_ORDER):
        raise GroundingError("capture must contain exactly the three canonical RGB views")
    by_stream = {}
    total = 0
    for index, view in enumerate(submitted):
        if not isinstance(view, dict):
            raise GroundingError(f"views[{index}] must be an object")
        # 浏览器可能回传历史键名（缓存里的旧 capture）；这里归一后再比对。
        stream_id = _canonical_stream(view.get("stream_id"))
        if stream_id not in expected or stream_id in by_stream:
            raise GroundingError(f"views[{index}].stream_id is invalid or duplicated")
        source = expected[stream_id]
        if str(view.get("frame_id") or "") != str(source.get("frame_id") or ""):
            raise GroundingError(f"views[{index}].frame_id does not match the frozen frame")
        width = _integer(view.get("width"), f"views[{index}].width")
        height = _integer(view.get("height"), f"views[{index}].height")
        if not (1 <= width <= 20000 and 1 <= height <= 20000):
            raise GroundingError(f"views[{index}] has invalid image dimensions")
        if width != _integer(source.get("width"), f"capture.{stream_id}.width") or height != _integer(
            source.get("height"), f"capture.{stream_id}.height"
        ):
            raise GroundingError(f"views[{index}] dimensions do not match the frozen image")
        annotations = view.get("annotations")
        if not isinstance(annotations, list) or len(annotations) > 100:
            raise GroundingError(f"views[{index}].annotations must be an array of at most 100")
        normalized = [
            _annotation(item, width=width, height=height, label=f"views[{index}].annotations[{ann_index}]")
            for ann_index, item in enumerate(annotations)
        ]
        total += len(normalized)
        by_stream[stream_id] = {
            "stream_id": stream_id,
            "frame_id": source.get("frame_id"),
            "timestamp_unix_ms": source.get("timestamp_unix_ms"),
            "image_file": source.get("image_file"),
            "width": width,
            "height": height,
            "annotations": normalized,
        }
    if set(by_stream) != set(expected):
        raise GroundingError("submission must include all three frozen views")
    if total == 0:
        raise GroundingError("at least one point or bbox is required")
    return {
        "schema_version": 1,
        "grounding_id": capture.get("grounding_id"),
        "observation_id": capture.get("observation_id"),
        "captured_at_unix_ms": capture.get("captured_at_unix_ms"),
        "status": "ready",
        "coordinate_convention": dict(COORDINATE_CONVENTION),
        "views": [by_stream[stream_id] for stream_id in STREAM_ORDER],
    }


def grounding_prompt(document):
    """Serialize validated grounding through today's text-only VLA contract."""
    if not isinstance(document, dict) or document.get("status") != "ready":
        raise GroundingError("grounding is not ready")
    lines = [
        "[Target grounding: coordinates are 0-1000 relative to each original image; origin top-left]"
    ]
    # ⚠️ 提示词里的流名用的是**规范名**（`camera_left` 等）。旧清单存的是
    # `left_wrist_rgb`，这里靠 `grounding_manifest()` 的读侧归一兜住；提示词文本
    # 因此与 2026-09 之前不同（VLA 输入文本有变化，真机 grounding 需回归一次）。
    views = {
        _canonical_stream(view.get("stream_id")): view
        for view in document.get("views", [])
        if isinstance(view, dict)
    }
    for stream_id in STREAM_ORDER:
        view = views.get(stream_id)
        if not view:
            continue
        for annotation in view.get("annotations", []):
            if not isinstance(annotation, dict):
                continue
            details = [
                f"target={annotation.get('target_id')}",
                f"{annotation.get('type')}={annotation.get('coord_1000')}",
            ]
            if annotation.get("role"):
                details.append(f"role={annotation.get('role')}")
            if annotation.get("label"):
                details.append(f"label={annotation.get('label')}")
            lines.append(f"{stream_id}: " + ", ".join(details))
    return "\n".join(lines)
