#!/usr/bin/env python3
"""观测 / 标定 / 读口域（2026-09 从 server.py 平移）：

* 观测：GetState 快照、三路相机抓帧、ObservationStreamCache 单飞流（/state /obs）
* 标定：手眼标定会话（start/status/cancel + 结果落设置）与 grounding 冻结/校验
* 读口：日志与邮件的按偏移增量读（/logs /mail 尾随）

保留 main 的模块边界；凡是要读 server 的模块级工具/状态/常量（_snapshot / _run_dir /
_settings / SETTINGS_LOCK / LOG_READ_MAX_BYTES …）一律经 _srv() 延迟取——server 会
import 本模块，模块级反向依赖会成环；延迟取同时保住这些名字的 patch 语义
（例如测试 patch server._hand_eye_rpc 来伪造 RPC 结果）。"""

import base64
import io
import json
import os
import shutil
import threading
import time
import uuid
from typing import Any
from urllib.parse import parse_qs

from PIL import Image

import data_sources.json_store as json_store
import motion_client
import perf_timeline
from data_sources.selected_read_source import read_source
from grounding import (
    GROUNDINGS_ROOT,
    GroundingError,
    STREAM_ORDER as GROUNDING_STREAM_ORDER,
    grounding_dir as _grounding_dir,
    grounding_manifest as _grounding_manifest,
    validate_grounding_submission,
)
from cerebellum_robot.motion_pb2 import (
    GetObsRequest,
    GetStateRequest,
    HandEyeCalibrationCancelRequest,
    HandEyeCalibrationStartRequest,
    HandEyeCalibrationStatusRequest,
)
from observation_cache import ObservationStreamCache

__all__ = [
    '_arm_dict',
    '_stub',
    '_preflight_robot_state',
    '_state_payload',
    '_capture_obs_payload',
    '_observation_stream',
    '_start_observation_stream',
    '_frame_ring',
    '_look_ring',
    '_start_resident_look',
    '_obs_payload',
    'FrameRefError',
    '_resolve_frame_ref',
    '_hand_eye_rpc',
    '_hand_eye_start',
    '_hand_eye_status',
    '_hand_eye_store',
    '_hand_eye_cancel',
    '_capture_grounding_payload',
    '_save_grounding_payload',
    '_grounding_payload',
    '_read_from_offset',
    '_offset_from_query',
    '_logs_payload',
    '_mail_payload',
    '_watch_verdict',
]


# ObservationStreamCache 的单例与互斥：整个平台只有本模块的 _observation_stream
# 读写它（原先住在 server.py，随函数一起搬来，避免跨模块 global 的坑）。
_OBS_STREAM_LOCK = threading.RLock()
_OBS_STREAM = None


def _srv() -> Any:
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


def _arm_dict(arm):
    return {
        "end_pose": list(arm.end_pose),
        "gripper": float(arm.gripper),
        **({'policy_state': list(arm.policy_state), 'policy_pose_reference': arm.policy_pose_reference}
           if arm.policy_state else {}),
        **({"gripper_native": arm.gripper_native} if arm.HasField("gripper_native") else {}),
        **({"gripper_range": list(arm.gripper_range)} if arm.gripper_range else {}),
        **({"gripper_unit": arm.gripper_unit} if arm.gripper_unit else {}),
        # 夹爪电机电流（A；2026-09-19 零点漂移事故修复链新增，motion ArmState
        # .gripper_effort 原样透传）——失能冻结签名是「位置定死 + 电流贴 0」。
        "gripper_effort": float(getattr(arm, "gripper_effort", 0.0) or 0.0),
        "joints_pos": list(arm.joints_pos),
        "joints_vel": list(arm.joints_vel),
        "joints_cur": list(getattr(arm, "joints_cur", None) or []),
        "wrench_local": list(arm.wrench_local),
    }


def _stub(timeout=5.0, *, motion_addr=None):
    # 【卡顿修复(2026-08 审计)】此前每请求 grpc.insecure_channel() 新建连接、
    # 用完即弃：观察者/状态面是 10Hz 级热路径，每次调用多付一次建连握手，客户端
    # 侧还积压数百个 TIME_WAIT 稳态；仓库在接管回放轴上实测过该反模式会
    # "重复建连拖垮发送方"（见 motion_client 模块头）。改走 motion_client 的
    # 进程级常驻 stub（按地址缓存，gRPC 断线自动重连），签名与返回值不变。

    address = (_srv()._system0_motion_addr() if motion_addr is None else motion_addr)
    address = str(address or "").strip()
    if not address:
        # motion_client's omitted-address compatibility default is a Desktop
        # endpoint. An explicit unbind must never reach that default.
        raise ValueError("no selected RAP execution endpoint")
    return motion_client.stub(address), timeout


def _preflight_robot_state(*, motion_addr=None):
    """Cheap liveness gate run BEFORE a launch: one GetState round-trip. The backend's
    arm-state read hard-fails when the vendor-side end_pose/joints stream has no recent
    data (fail-closed at the SDK bridge, surfaced as 'No recent end_pose data available').
    Without this gate that exact condition kills the vendor motion loop at its very first
    execute_action_chunk — an 8 s 'launch, die, mail incomplete' run that looks like a
    task failure but is really a dead robot-state link. Raises on failure."""
    # Resolve once, including the recovery path. A next-task selection or a
    # registry refresh cannot change the endpoint of this admission attempt.
    address = (_srv()._system0_motion_addr() if motion_addr is None else motion_addr)
    address = str(address or "").strip()
    stub, timeout = _stub(timeout=3.0, motion_addr=address)
    request = GetStateRequest()
    for attempt in range(2):
        try:
            stub.GetState(request, timeout=timeout)
            return
        except Exception as exc:  # noqa: BLE001 - grpc implementations vary
            try:
                code = exc.code()
                code_name = str(getattr(code, "name", code) or "").upper()
            except (AttributeError, TypeError):
                code_name = ""
            if attempt or code_name not in {"DEADLINE_EXCEEDED", "UNAVAILABLE"}:
                raise
            # GetState is read-only. Rebuild the cached channel once so a stale
            # connectivity/HTTP2 state does not turn a transient timeout into a
            # user-visible failed run. The second attempt is still bounded.
            try:
                motion_client.reset(address)
                stub, _ = _stub(timeout=timeout, motion_addr=address)
            except Exception:
                pass
            print(
                f"[motion-recovery] preflight GetState {code_name}; retrying once",
                flush=True,
            )


def _state_payload(*, display=False):
    """motion GetState merged with the cerebellum run snapshot."""
    source = read_source(_srv())
    payload = _srv()._snapshot()
    try:
        execution = getattr(_srv(), '_system0_execution_id', None)
        machine_id = source.machine_id if source is not None else (execution() if callable(execution) else None)
        stub, timeout = (_stub(motion_addr=source.motion_addr)
                         if source is not None else _stub())
        options = {"display_status_age_s": 2 if payload.get("busy") else 5} if display else {}
        rs = stub.GetState(GetStateRequest(), timeout=timeout, **options)
        payload["robot"] = {
            "timestamp_unix_ms": rs.timestamp_unix_ms,
            "timestamp_source": rs.timestamp_source,
            "backend": rs.backend,
            "busy": bool(rs.busy),
            "left": _arm_dict(rs.left),
            "right": _arm_dict(rs.right),
            "last_stop_reason": rs.last_stop_reason,
            "error": rs.error,
        }
        if machine_id is not None:
            payload['robot']['system0'] = machine_id
        if source is not None:
            payload['read_target'] = source.public_target()
    except Exception as exc:
        payload["robot"] = None
        if getattr(exc, "code", None) == "device_suspended" and str(exc) == "environment reset":
            payload["robot_loading"] = "场景切换中，等待新的机器人状态"
        else:
            payload["robot_error"] = f"{type(exc).__name__}: {exc}"
    return payload


# Preview reads the already-owned platform source. These follow the existing
# snapshot contract: receipt age is store freshness, source skew only applies
# when every sample shares one real source clock, and this budget bounds only
# the store snapshot wait (nested JPEG conversion can outlive it).
_LOCAL_PREVIEW_MAX_AGE_S = 0.5
_LOCAL_PREVIEW_MAX_SKEW_S = 0.1
_LOCAL_PREVIEW_SNAPSHOT_TIMEOUT_S = 3.0
# Source timestamps feed ObservationStreamCache; old/frozen ones must not be
# relabeled as fresh just because the receipt is recent.
_LOCAL_PREVIEW_MAX_SOURCE_AGE_NS = 500_000_000


def _preview_stream_id(slot, descriptors):
    """Map a canonical camera slot (front/left/right) to the UI stream id.

    The common store keys cameras by canonical slot, while the UI selects JPEG
    fallback frames by the descriptor's stream_id. Keep descriptor identity
    (including custom stream ids) instead of inventing a new name.
    """
    canonical = f"camera_{slot}"
    for item in descriptors:
        if not isinstance(item, dict):
            continue
        if canonical in {str(item.get("id") or ""), str(item.get("stream_id") or "")}:
            return str(item.get("stream_id") or item.get("id") or canonical)
    role = {"front": "head", "left": "left_wrist", "right": "right_wrist"}.get(slot)
    if role:
        for item in descriptors:
            if isinstance(item, dict) and str(item.get("role") or "") == role:
                return str(item.get("stream_id") or item.get("id") or canonical)
    return canonical


def _preview_descriptor_slot(item, slots):
    """Find the shared-store slot named by one platform camera descriptor."""
    if not isinstance(item, dict):
        return None
    names = {str(item.get("id") or ""), str(item.get("stream_id") or "")}
    for slot in slots:
        if f"camera_{slot}" in names:
            return slot
    role = str(item.get("role") or "")
    roles = {"front": "head", "left": "left_wrist", "right": "right_wrist"}
    for slot in slots:
        if role and role == roles.get(slot):
            return slot
    # Adapters may use a custom stream id (for example ``front_rgb``) while
    # still omitting a role. Match the canonical slot token in either name.
    text = " ".join(names).lower()
    for slot in slots:
        if slot in text:
            return slot
    return None


def _capture_platform_obs_payload(service, *, source=None):
    """Capture a preview from the platform's shared samples, never from a device.

    WHEP receipt clocks and RAP source clocks are not interchangeable. The
    generic ReadRequest contract stays strict; this preview explicitly asks the
    shared store for prefer_source alignment, which falls back to bounded
    receipt pairing and is reported as receipt_only. Pixels come from the exact
    selected Sample's cached JPEG derivative, so no second WHEP/RAP connection
    and no private capture is opened.
    """
    from observations.consumer import camera_sources
    from observations.store import ObservationError

    started = time.monotonic()
    if source is None:
        source = read_source(_srv())
    address = source.motion_addr if source is not None else _srv()._system0_motion_addr()
    sources = camera_sources(service, address)
    if not sources:
        raise RuntimeError("no RGB camera sources")
    descriptors = list((_srv()._system0_camera_streams(
        source.machine_id, execution_source=source) if source is not None else
        _srv()._system0_camera_streams()) or [])

    # The selected descriptor owns the preview slots, exactly as the legacy
    # GetObs loop did. A stale/extra device capability must not add images the
    # UI does not know about. If no descriptor maps (custom legacy naming), fall
    # back to the shared sources in their declared order.
    ordered = []
    used = set()
    for item in descriptors:
        slot = _preview_descriptor_slot(item, sources)
        if slot is None or slot in used:
            continue
        stream_id = str(item.get("stream_id") or item.get("id") or f"camera_{slot}")
        ordered.append((stream_id, sources[slot], slot))
        used.add(slot)
    if not ordered:
        for slot, key in sources.items():
            ordered.append((_preview_stream_id(slot, descriptors), key, slot))

    keys = [key for _stream_id, key, _slot in ordered]
    remaining = _LOCAL_PREVIEW_SNAPSHOT_TIMEOUT_S - (time.monotonic() - started)
    snapshot_wait_budget_s = max(0.0, remaining)
    samples = service.store.snapshot(
        keys,
        max_age_s=_LOCAL_PREVIEW_MAX_AGE_S,
        max_source_age_s=_LOCAL_PREVIEW_MAX_SOURCE_AGE_NS / 1_000_000_000,
        max_skew_s=_LOCAL_PREVIEW_MAX_SKEW_S,
        timeout_s=snapshot_wait_budget_s,
        align_by="prefer_source",
    )

    # Keep Service.snapshot's source-time gate before any pixel conversion.
    # Receipt freshness is not a substitute for a usable UNIX source stamp:
    # ObservationStreamCache ages images by these exact timestamps, so frozen
    # or unknown ones would be displayed but immediately considered stale.
    now_ns = time.time_ns()
    if any(sample.timestamp_ns <= 0
           or now_ns - sample.timestamp_ns > _LOCAL_PREVIEW_MAX_SOURCE_AGE_NS
           for sample in samples):
        raise ObservationError("stale_source_timestamp")

    clocks = {sample.clock_id for sample in samples}
    receipt_only = bool(len(clocks) != 1 or "" in clocks or "platform.receipt" in clocks)
    observed = [sample.timestamp_ns for sample in samples if sample.timestamp_ns > 0]
    images = []
    for (stream_id, _key, _slot), sample in zip(ordered, samples):
        data = service.sample_jpeg(sample)
        if not data:
            raise RuntimeError(f"{stream_id} produced an empty JPEG")
        images.append({
            "stream_id": stream_id,
            "media_type": "image/png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg",
            "base64": base64.b64encode(data).decode("ascii"),
            "byte_length": len(data),
            # The store identity is the exact shared Sample this JPEG came from.
            "frame_id": sample.identity,
            "timestamp_unix_ms": sample.timestamp_ns // 1_000_000,
            "clock_id": sample.clock_id,
            "timestamp_source": sample.timestamp_source,
            "source_instance": sample.source.instance,
            "source_capability": sample.source.capability,
            "received_age_ms": round(
                max(0.0, time.monotonic() - sample.received_mono) * 1000, 3),
        })
    return {
        "observation_id": f"obs-{int(time.time() * 1000)}",
        "captured_at_unix_ms": (min(observed) // 1_000_000) if observed else 0,
        "images": images,
        "error": "",
        "source": "platform_shared",
        "alignment_quality": "receipt_only" if receipt_only else "source",
        "max_age_ms": _LOCAL_PREVIEW_MAX_AGE_S * 1000,
        "max_skew_ms": _LOCAL_PREVIEW_MAX_SKEW_S * 1000,
        # Bounds only the common-store snapshot wait, not nested JPEG conversion.
        "snapshot_wait_budget_ms": round(snapshot_wait_budget_s * 1000, 3),
        "source_timestamp_max_age_ms": _LOCAL_PREVIEW_MAX_SOURCE_AGE_NS / 1_000_000,
    }


def _capture_legacy_obs_payload(started_ns):
    """Standalone legacy capture; used only when no shared platform exists."""
    source = read_source(_srv())
    try:
        stub, timeout = (_stub(motion_addr=source.motion_addr)
                         if source is not None else _stub())
        # rgb_only: the UI stream only touches the 3 RGB views; depth costs a
        # full extra vendor read on cache misses.
        obs = stub.GetObs(GetObsRequest(rgb_only=True), timeout=timeout)
        images = []
        # A RAP machine may have one, two or three cameras. Use the descriptor's
        # actual slots instead of assuming all three vendor fields are populated;
        # empty optional views are omitted rather than treated as a failed frame.
        cameras = (_srv()._system0_camera_streams(source.machine_id, execution_source=source)
                   if source is not None else _srv()._system0_camera_streams())
        slots = [item["id"] for item in cameras]
        for stream_id in slots or _srv()._CAMERA_VIEW_FIELDS:
            img = getattr(obs, stream_id, None)
            if img is None or not img.data:
                continue
            images.append({
                "stream_id": stream_id,
                "media_type": "image/png" if img.data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg",
                "base64": base64.b64encode(img.data).decode("ascii"),
                "byte_length": len(img.data),
                "frame_id": img.frame_id,
                "timestamp_unix_ms": img.timestamp_unix_ms,
            })
        payload = {
            "observation_id": f"obs-{int(time.time() * 1000)}",
            "captured_at_unix_ms": obs.timestamp_unix_ms,
            "images": images,
            "error": obs.error,
        }
        perf_timeline.record("observation.capture", start_ns=started_ns,
                             image_count=len(images), error=bool(obs.error))
        return payload
    except Exception as exc:
        perf_timeline.record("observation.capture", start_ns=started_ns,
                             image_count=0, error=True,
                             detail=f"{type(exc).__name__}: {exc}")
        return {"observation_id": None, "images": [],
                "error": f"{type(exc).__name__}: {exc}"}


def _capture_obs_payload():
    """Capture one fresh System 0 frame set (the only blocking camera read)."""
    started_ns = perf_timeline.now_ns()
    from cerebellum_robot.platform_observations import configured, local_service

    service = local_service()
    if service is not None:
        try:
            payload = _capture_platform_obs_payload(service)
        except Exception as exc:  # noqa: BLE001 - explicit error envelope
            if getattr(exc, "code", None) == "device_suspended" and str(exc) == "environment reset":
                return {"observation_id": None, "images": [], "captured_at_unix_ms": 0,
                        "error": "", "state": "loading", "code": "environment_reset",
                        "detail": "仿真正在切换场景，当前画面为上一帧（非实时）", "source": "platform_shared"}
            perf_timeline.record("observation.capture", start_ns=started_ns,
                                 image_count=0, error=True,
                                 detail=f"{type(exc).__name__}: {exc}")
            return {"observation_id": None, "images": [],
                    "captured_at_unix_ms": 0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "source": "platform_shared"}
        perf_timeline.record("observation.capture", start_ns=started_ns,
                             image_count=len(payload["images"]),
                             error=bool(payload.get("error")))
        return payload
    if configured():
        # A shared platform endpoint is configured but this process has no
        # shared service. Do not silently reopen a private device capture.
        error = "shared observation platform is configured but its local service is unavailable"
        perf_timeline.record("observation.capture", start_ns=started_ns,
                             image_count=0, error=True, detail=error)
        return {"observation_id": None, "images": [],
                "captured_at_unix_ms": 0,
                "error": error,
                "source": "platform_shared"}
    return _capture_legacy_obs_payload(started_ns)


def _observation_stream():
    global _OBS_STREAM
    with _OBS_STREAM_LOCK:
        if _OBS_STREAM is None:
            _OBS_STREAM = ObservationStreamCache(
                _capture_obs_payload, hz=_srv().OBS_CACHE_HZ,
                max_age_s=_srv().OBS_CACHE_MAX_AGE_S,
                enabled=_srv().OBS_CACHE_ENABLED, source_key=_srv()._system0_observation_key,
                idle_timeout_s=_srv().OBS_CACHE_IDLE_TIMEOUT_S,
            )
        return _OBS_STREAM


def _look_ring():
    """H.264 回看池（2026-10-27 取代 JPEG 帧环）。

    窗口/字节上限是**平台设置**（frame_ring_window_s / _max_mb）：每次取用时按
    当前设置热配一次，改设置立刻生效、不用重启（与 _frame_ring 同款纪律——
    否则「加大回看窗口」这类调参要等重启才认，用户会以为没保存上）。
    frame_ring_hz 对 H.264 池无意义（存每一帧，不抽帧），只喂 JPEG 回退池。
    """
    import h264_ring
    from cerebellum_robot.platform_observations import local_service
    service=local_service()
    ring = service.history_ring(_srv()._system0_motion_addr()) if service else h264_ring.get_h264_ring()
    try:
        settings = _srv()._settings_snapshot() or {}
        kwargs = {}
        if settings.get("frame_ring_window_s"):
            kwargs["window_s"] = settings["frame_ring_window_s"]
        if settings.get("frame_ring_max_mb"):
            kwargs["max_mb"] = settings["frame_ring_max_mb"]
        if kwargs:
            ring.configure(**kwargs)
    except Exception:  # noqa: BLE001 - 配置异常不得影响读帧
        pass
    return ring


def _start_resident_look():
    """Start the selected device history consumer without owning capture."""
    from cerebellum_robot.platform_observations import configured, local_service
    service = local_service()
    if service is not None:
        return service.start_history(_srv()._system0_motion_addr(), _look_ring())
    if configured():
        return {"ok": False, "error": "history must run inside the resident platform"}
    try:
        import platform_recording
        base = ""
        try:
            system0 = _srv()._system0_snapshot() or {}
            base = str(system0.get("media_stream_base") or "")
            if not base:
                # media_stream_base 是老的显式配置；RAP v2 的机型在 Describe 里
                # 直接给每路 WHEP 地址（http://host:port/live/N/whep）。从它反推
                # 媒体根，让常驻回看池/缓存池能收到流——这也是「统一缓存」的
                # 视频 ingest 入口，不再依赖额外手工配置。
                for stream in system0.get("camera_streams") or []:
                    whep = str(stream.get("whep_url") or "")
                    if whep.endswith("/whep") and "/live/" in whep:
                        base = whep[: -len("/whep")].rsplit("/", 2)[0]
                        break
        except Exception:  # noqa: BLE001 - 快照失败也要尝试用 env
            base = ""
        return platform_recording.start_resident_look_stream(base)
    except Exception as exc:  # noqa: BLE001 - 回看不可用不影响平台
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _frame_ring():
    """帧环形缓存（最近 N 秒三路画面，供 look 回查）。懒启动。

    窗口/采样率/字节上限是**平台设置**（frame_ring_window_s / _hz / _max_mb），
    每次取用时按当前设置热配一次——改设置不需要重启平台。
    """
    global _FRAME_RING
    if _FRAME_RING is None:
        import frame_ring as _ring
        _FRAME_RING = _ring.get_frame_ring(_capture_obs_payload)
    if _FRAME_RING is not None:
        settings = _srv()._settings_snapshot() or {}
        try:
            _FRAME_RING.configure(
                window_s=settings.get("frame_ring_window_s") or None,
                hz=settings.get("frame_ring_hz") or None,
                max_mb=settings.get("frame_ring_max_mb") or None)
        except Exception:  # noqa: BLE001 - 配置异常不得影响读帧
            pass
    return _FRAME_RING


_FRAME_RING = None


def _start_observation_stream():
    """Explicitly warm the cache for callers that need it; normal startup is lazy."""
    stream = _observation_stream()
    started = stream.start()
    if started:
        print(f"observation stream cache warming at {_srv().OBS_CACHE_HZ:g} Hz "
              f"(max_age={_srv().OBS_CACHE_MAX_AGE_S:g}s)", flush=True)
        # 帧环：独立节拍（默认 5Hz）缓存最近 window_s 秒（默认 5 分钟）的三路画面，
        # 供 look() 按时间窗回查；失败不影响主流程。
        try:
            ring = _frame_ring()
        except Exception as exc:  # noqa: BLE001
            print(f"frame ring unavailable: {type(exc).__name__}: {exc}", flush=True)
        else:
            if ring is not None:
                print(f"frame ring warming at {ring.hz:g} Hz "
                      f"(window={ring.window_s:g}s)", flush=True)
    return stream


def _obs_payload(force_fresh=False, include_images=True):
    """Return the latest cached RGB frame set; cold/forced reads capture once."""
    started_ns = perf_timeline.now_ns()
    payload = _observation_stream().get(force_fresh=bool(force_fresh))
    cache = payload.get("cache") if isinstance(payload.get("cache"), dict) else {}
    perf_timeline.record(
        "observation.read", start_ns=started_ns,
        cache_source=cache.get("source"), cache_age_ms=cache.get("age_ms"),
        cache_sequence=cache.get("sequence"), stale=cache.get("stale"),
        image_count=len(payload.get("images") or []),
    )
    if not include_images:
        payload = dict(payload)
        payload["images"] = [
            {k: value for k, value in image.items() if k != "base64"}
            for image in (payload.get("images") or [])
            if isinstance(image, dict)
        ]
    return payload


class FrameRefError(LookupError):
    """An exact frame reference that cannot be resolved without lying."""

    def __init__(self, message: str, *, code: str = "frame_not_found",
                 status: int = 404, details: dict | None = None):
        super().__init__(message)
        self.code = str(code)
        self.status = int(status)
        self.details = details or {}


def _frame_stream_id(value) -> str:
    """Normalize a camera stream name for the exact-frame read path."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        from bindings.vendor_camera import canonical_stream
    except Exception:  # noqa: BLE001 - minimal platform image
        return text
    return canonical_stream(text)


def _frame_camera_slot(stream_id: str) -> str:
    prefix = "camera_"
    return stream_id[len(prefix):] if stream_id.startswith(prefix) else stream_id


def _frame_payload(jpeg: bytes, *, stream_id: str, frame_id: str, source: str,
                   timestamp_unix_ms=None, timestamp_source="",
                   content_type: str = "") -> dict:
    data = bytes(jpeg or b"")
    media = str(content_type or "")
    if not media.startswith("image/"):
        media = ("image/png" if data.startswith(b"\x89PNG\r\n\x1a\n")
                 else "image/jpeg")
    return {
        "jpeg": data,
        "content_type": media,
        "stream_id": stream_id,
        "frame_id": frame_id,
        "source": source,
        "timestamp_unix_ms": timestamp_unix_ms,
        "timestamp_source": timestamp_source,
        "byte_length": len(data),
    }


def _frame_meta(payload, candidate: dict) -> dict:
    """Pick metadata for the exact image row, not merely the same stream."""
    wanted_stream = _frame_stream_id(candidate.get("stream_id"))
    wanted_frame = str(candidate.get("frame_id") or "")
    for image in (payload or {}).get("images") or []:
        if not isinstance(image, dict):
            continue
        if _frame_stream_id(image.get("stream_id")) != wanted_stream:
            continue
        if str(image.get("frame_id") or "") != wanted_frame:
            continue
        return image
    return {}


def _resolve_frame_ref(stream_id, frame_id) -> dict:
    """Resolve an ``attachment://frame/<stream>/<frame_id>`` reference exactly.

    Resolution only reads bounded structures that already exist: the live
    observation cache, the shared observation store's retained samples, the
    bounded JPEG history ring, and the bounded H.264 history ring.  It never
    captures a fresh frame and never substitutes the current/latest frame for
    an unknown id.  ``latest`` is handled by the caller as an explicit request.
    """
    raw_stream = str(stream_id or "").strip()
    raw_frame = str(frame_id or "").strip()
    canonical = _frame_stream_id(raw_stream)
    if not canonical or not raw_frame:
        raise FrameRefError(
            "帧引用需要 stream_id 与 frame_id：attachment://frame/<stream_id>/<frame_id>"
            "（stream_id 例如 camera_front）。若确实要当前最新帧，请显式用 "
            "attachment://frame/<stream_id>/latest。",
            code="invalid_frame_ref", status=400)
    slot = _frame_camera_slot(canonical)
    is_h264_ref = raw_frame.startswith("h264-")

    # 1) Live observation cache: exact identity, no force-fresh capture.
    try:
        cache = _observation_stream()
    except Exception:  # noqa: BLE001 - resolver still tries bounded history
        cache = None
    if cache is not None:
        try:
            jpeg, payload = cache.frame_bytes(canonical, frame_id=raw_frame)
        except LookupError:
            pass
        else:
            meta = _frame_meta(payload, {"stream_id": canonical,
                                         "frame_id": raw_frame})
            return _frame_payload(
                jpeg, stream_id=canonical, frame_id=raw_frame,
                source="observation_cache",
                timestamp_unix_ms=meta.get("timestamp_unix_ms"),
                timestamp_source=str(meta.get("timestamp_source") or ""),
                content_type=str(meta.get("media_type") or ""))

    # 2) H.264 look pool: decode the exact packet time already in the ring.
    try:
        look_ring = _look_ring()
    except Exception:  # noqa: BLE001
        look_ring = None
    frame_lookup = getattr(look_ring, "frame", None) if look_ring is not None else None
    if callable(frame_lookup):
        for camera in (slot, canonical):
            try:
                decoded = frame_lookup(camera, raw_frame)
            except Exception:  # noqa: BLE001 - a bad ring must not become a 500
                decoded = None
            if not isinstance(decoded, dict):
                continue
            raw = decoded.get("jpeg") or decoded.get("data")
            if raw is None and decoded.get("base64"):
                try:
                    raw = base64.b64decode(decoded["base64"], validate=True)
                except (ValueError, TypeError):
                    raw = None
            if raw:
                return _frame_payload(
                    raw, stream_id=canonical,
                    frame_id=str(decoded.get("frame_id") or raw_frame),
                    source="h264_ring",
                    timestamp_unix_ms=decoded.get("t_ms"),
                    timestamp_source=str(decoded.get("timestamp_source") or ""))

    # 3) JPEG fallback ring: exact retained entry.
    try:
        jpeg_ring = _frame_ring()
    except Exception:  # noqa: BLE001
        jpeg_ring = None
    frame_lookup = getattr(jpeg_ring, "frame", None) if jpeg_ring is not None else None
    if callable(frame_lookup):
        for camera in (canonical, slot):
            try:
                decoded = frame_lookup(camera, raw_frame)
            except Exception:  # noqa: BLE001
                decoded = None
            if not isinstance(decoded, dict):
                continue
            raw = decoded.get("jpeg") or decoded.get("data")
            if raw is None and decoded.get("base64"):
                try:
                    raw = base64.b64decode(decoded["base64"], validate=True)
                except (ValueError, TypeError):
                    raw = None
            if raw:
                return _frame_payload(
                    raw, stream_id=canonical,
                    frame_id=str(decoded.get("frame_id") or raw_frame),
                    source="jpeg_frame_ring",
                    timestamp_unix_ms=decoded.get("t_ms"),
                    timestamp_source=str(decoded.get("timestamp_source") or ""))

    # 4) Shared observation store: exact retained Sample (same bounded pool
    #    that current reads come from), reusing its cached JPEG derivative.
    if not is_h264_ref:
        try:
            from cerebellum_robot.platform_observations import local_service
            from observations.consumer import camera_sources
            service = local_service()
            if service is not None:
                address = _srv()._system0_motion_addr()
                sources = camera_sources(service, address)
                key = sources.get(slot) or sources.get(canonical)
                sample = service.store.sample_by_identity(raw_frame, key=key)
                if sample is not None:
                    jpeg = service.sample_jpeg(sample)
                    if jpeg:
                        return _frame_payload(
                            jpeg, stream_id=canonical, frame_id=raw_frame,
                            source="shared_store",
                            timestamp_unix_ms=sample.timestamp_ns // 1_000_000,
                            timestamp_source=sample.timestamp_source)
        except Exception:  # noqa: BLE001 - optional resident/store paths
            pass

    if is_h264_ref:
        raise FrameRefError(
            f"帧 {canonical}/{raw_frame} 已不在有界回看窗口内（frame_expired）。"
            "请用 look(what=\"recent\") 或 look(what=\"window\") 重新取帧"
            "（可加大 frame_ring_window_s / frame_ring_max_mb）；"
            "未验证过的旧 ref 不会回退成最新帧。",
            code="frame_expired", status=410,
            details={"stream_id": canonical, "frame_id": raw_frame})
    raise FrameRefError(
        f"找不到精确帧 {canonical}/{raw_frame}（frame_not_found）：它从未存在或"
        "已超出当前观测缓存/有界历史窗口。请用 look(what=\"current\") 取当前帧、"
        "look(what=\"recent\"/\"window\") 取历史帧；确实要最新帧时请显式使用 "
        "attachment://frame/<stream_id>/latest。",
        code="frame_not_found", status=404,
        details={"stream_id": canonical, "frame_id": raw_frame})


def _hand_eye_rpc(method_name: str, request, timeout: float):
    stub, default_timeout = _stub(timeout=timeout)
    method = getattr(stub, method_name)
    return method(request, timeout=default_timeout)


def _hand_eye_start(body: dict) -> tuple[dict, int]:
    """POST /calibrate/hand-eye/start：要素校验（平台视角能拒就拒）→ motion。
    返回 response_dict + http 状态码（busy/invalid 在 motion 端也是 400 系列）。"""
    if not _srv()._system0_capability("hand_eye_available"):
        return {"ok": False, "error": "当前 System0 不支持手眼标定"}, 409
    # 内参是唯一可信源；未配 = 手动标定引导（先存内参再回来）。
    with _srv().SETTINGS_LOCK:
        overlay = _srv()._settings.get("trajectory_overlay") or {}
    intr = {k: overlay.get(k) for k in ("fx", "fy", "cx", "cy")}
    missing = [k for k, v in intr.items() if not isinstance(v, (int, float))]
    if missing:
        return {"ok": False,
                "error": "内参未配置（settings.trajectory_overlay 缺 "
                         + "/".join(missing) + "）：请先在下方手动填内参并保存，"
                         "自动标定只解手眼外参"}, 409
    speed = body.get("speed_mps")
    if speed is not None and not isinstance(speed, (int, float)):
        return {"ok": False, "error": "speed_mps must be numeric"}, 400
    request = HandEyeCalibrationStartRequest(
        token="", request_id=str(body.get("request_id") or ""),
        arm=str(body.get("arm") or "right"),
        marker_color=str(body.get("marker_color") or "red"),
        fx=float(intr["fx"]), fy=float(intr["fy"]),
        cx=float(intr["cx"]), cy=float(intr["cy"]),
        speed_hint_mps=float(speed) if speed is not None else 0.0)
    try:
        reply = _srv()._hand_eye_rpc("StartHandEyeCalibration", request, timeout=10.0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"motion RPC: {exc}"}, 502
    if not reply.accepted:
        status = 409 if reply.reason == "busy" else 400
        return {"ok": False, "accepted": False, "reason": reply.reason,
                "error": reply.error}, status
    return {"ok": True, "accepted": True, "message": reply.message}, 200


def _hand_eye_status() -> tuple[dict, int]:
    try:
        reply = _srv()._hand_eye_rpc(
            "HandEyeCalibrationStatus", HandEyeCalibrationStatusRequest(),
            timeout=5.0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"motion RPC: {exc}"}, 502
    payload = {
        "ok": True,
        "busy": bool(reply.busy),
        "arm": reply.arm,
        "marker_color": reply.marker_color,
        "applied_speed_mps": round(reply.applied_speed_mps, 4),
        "done": int(reply.done),
        "sampled": int(reply.sampled),
        "points": [{
            "index": int(p.index),
            "target": [round(v, 4) for v in p.target],
            "phase": p.phase,
            "neutral_xyz": [round(v, 4) for v in p.neutral_xyz],
            "camera_xyz": [round(v, 4) for v in p.camera_xyz],
            "residual_px": (round(p.residual_px, 2)
                            if p.residual_px >= 0 else None),
        } for p in reply.points],
        "active_waypoint": int(reply.active_waypoint),
        "error": reply.error,
        "solved": bool(reply.solved),
        "result": None,
    }
    if reply.solved:
        matrix = [round(v, 6) for v in reply.camera_from_neutral]
        payload["result"] = {
            "camera_from_neutral": matrix,
            "rms_px": round(float(reply.rms_px), 2),
            "pairs": int(reply.pairs_used),
            "rejected": int(reply.pairs_rejected),
        }
        # 落地纪律：完成即入库——存 settings.trajectory_overlay（保守更新：
        # width/height 以旧值为准，没存过就让 UI 显式要求补；矩阵/报告
        # 覆盖写）。客户端随后重读 settings 即得新标定。
        _hand_eye_store(payload["result"])
    return payload, 200


def _hand_eye_store(result: dict) -> None:
    """把求解出的矩阵写进 settings.trajectory_overlay（merge 语义）。

    - 旧的**内参**完全保留（它不是这次求解的对象）；
    - width/height 沿用旧值；若从未配过则留 0（sanitizer 拒绝存 → UI 引导
      先手动保存一次内参，再回来跑自动标定）；
    - 单源：写入走既有 settings 保存路径（_save_settings），复用清洗器——
      病态矩阵/有限性由 _sanitize_trajectory_overlay 兜底。"""
    with _srv().SETTINGS_LOCK:
        overlay = _srv()._settings.get("trajectory_overlay") or {}
        merged = dict(overlay) if isinstance(overlay, dict) else {}
        for key in ("left_camera_from_neutral", "right_camera_from_neutral",
                    "tcp_offset"):
            merged.pop(key, None)
        merged["camera_from_neutral"] = list(
            result["camera_from_neutral"])  # 16 行主序
        merged["calibrated_at"] = time.strftime("%Y-%m-%d %H:%M")
        rejected = result.get("rejected", 0)
        base_note = (
            f"手眼自动标定 · {result['pairs']} 点"
            + (f"（弃 {rejected} 点）" if rejected else "")
            + f"，重投影 RMS {result['rms_px']:.2f}px")
        # 保留既有 note 的前半（操作员写的记录），合并自动报告。
        old_note = str(overlay.get("note") or "").strip() if isinstance(
            overlay, dict) else ""
        merged["note"] = (old_note + "；" if old_note else "") + base_note
        _srv()._settings["trajectory_overlay"] = merged
    _srv()._write_settings(dict(_srv()._settings))


def _hand_eye_cancel(body: dict) -> tuple[dict, int]:
    try:
        reply = _srv()._hand_eye_rpc(
            "CancelHandEyeCalibration",
            HandEyeCalibrationCancelRequest(
                token="", request_id=str(body.get("request_id") or "")),
            timeout=5.0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"motion RPC: {exc}"}, 502
    return {"ok": bool(reply.ok), "message": reply.message}, 200


def _capture_grounding_payload():
    """Freeze and persist the exact 3-camera JPEG set the operator annotates."""
    obs = _obs_payload(force_fresh=True)
    if obs.get("error") or not obs.get("observation_id"):
        return {"error": obs.get("error") or "camera observation unavailable"}, 503
    images = obs.get("images") if isinstance(obs.get("images"), list) else []
    by_stream = {
        image.get("stream_id"): image for image in images if isinstance(image, dict)
    }
    if set(by_stream) != set(_srv().GROUNDING_STREAM_ORDER):
        return {"error": "camera observation must contain exactly three RGB views"}, 503
    grounding_id = f"grd-{uuid.uuid4().hex[:12]}"
    os.makedirs(_srv().GROUNDINGS_ROOT, exist_ok=True)
    target = _grounding_dir(grounding_id)
    temporary = f"{target}.tmp-{os.getpid()}-{threading.get_ident()}"
    try:
        os.makedirs(temporary)
        manifest_views = []
        for stream_id in _srv().GROUNDING_STREAM_ORDER:
            image = by_stream[stream_id]
            try:
                data = base64.b64decode(str(image.get("base64") or ""), validate=True)
            except (ValueError, TypeError) as exc:
                raise GroundingError(f"{stream_id} contains invalid base64 JPEG") from exc
            if not data:
                raise GroundingError(f"{stream_id} image is empty")
            try:
                with Image.open(io.BytesIO(data)) as decoded:
                    if decoded.format != "JPEG":
                        raise GroundingError(f"{stream_id} is not a JPEG image")
                    width, height = decoded.size
                    decoded.verify()
            except GroundingError:
                raise
            except Exception as exc:
                raise GroundingError(f"{stream_id} JPEG cannot be decoded") from exc
            if not (1 <= width <= 20000 and 1 <= height <= 20000):
                raise GroundingError(f"{stream_id} has invalid image dimensions")
            filename = _srv()._GROUNDING_IMAGE_FILES[stream_id]
            with open(os.path.join(temporary, filename), "wb") as handle:
                handle.write(data)
            manifest_views.append({
                "stream_id": stream_id,
                "frame_id": image.get("frame_id"),
                "timestamp_unix_ms": image.get("timestamp_unix_ms"),
                "image_file": filename,
                "width": width,
                "height": height,
            })
            image["width"] = width
            image["height"] = height
        manifest = {
            "schema_version": 1,
            "grounding_id": grounding_id,
            "observation_id": obs.get("observation_id"),
            "captured_at_unix_ms": obs.get("captured_at_unix_ms"),
            "status": "captured",
            "views": manifest_views,
        }
        _srv()._write_json(os.path.join(temporary, "manifest.json"), manifest)
        os.replace(temporary, target)
    except (OSError, GroundingError) as exc:
        shutil.rmtree(temporary, ignore_errors=True)
        return {"error": f"grounding capture failed: {exc}"}, 500
    return {
        "grounding_id": grounding_id,
        "observation_id": obs.get("observation_id"),
        "captured_at_unix_ms": obs.get("captured_at_unix_ms"),
        "images": images,
    }, 201


def _save_grounding_payload(grounding_id, payload):
    capture = _grounding_manifest(grounding_id)
    if capture is None:
        return {"error": "grounding capture not found"}, 404
    if capture.get("status") == "ready":
        return {"error": "grounding is immutable after it is applied; create a new capture"}, 409
    try:
        document = validate_grounding_submission(capture, payload)
        _srv()._write_json(os.path.join(_grounding_dir(grounding_id), "manifest.json"), document)
        return document, 200
    except GroundingError as exc:
        return {"error": str(exc)}, 400
    except OSError as exc:
        return {"error": f"grounding save failed: {exc}"}, 500


def _grounding_payload(task_id):
    """Latest SAM3 grounding sample for the WebUI live overlay. The motion loop
    writes <run>/grounding/latest.json after every cycle when grounding is on;
    404 until the first cycle lands (or when the run has grounding off)."""
    if not _srv()._valid_task_id(task_id):
        return {"error": "invalid task_id"}, 400
    data = json_store.read_dict(os.path.join(_srv()._run_dir(task_id), "grounding", "latest.json"))
    if not isinstance(data, dict):
        return {"error": "no grounding data"}, 404
    return {"ok": True, "task_id": task_id, **data}, 200


def _read_from_offset(path, offset):
    """Byte-cursor file tail for /logs + /mail: serve the range [offset..EOF], but at most the
    LAST _srv().LOG_READ_MAX_BYTES (the caller's cursor just jumps over the skipped middle — logs are
    observability, not the event log of record). truncated=true tells the caller bytes were
    skipped (stale offset after truncation/recreate, or an oversize backlog): it should drop
    its buffered partial state and continue from the returned cursor. A missing file answers
    missing=True with cursor 0 so the client can keep polling until the task creates it."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return {"missing": True, "size": 0, "offset": 0, "truncated": False, "data": ""}
    truncated = False
    start = offset
    if offset < 0 or offset > size:
        truncated = start != 0  # not-from-start reads get their byte range skipped
        start = 0
    if size - start > _srv().LOG_READ_MAX_BYTES:
        start = size - _srv().LOG_READ_MAX_BYTES
        truncated = True
    with open(path, "rb") as f:
        f.seek(start)
        raw = f.read(_srv().LOG_READ_MAX_BYTES + 1)
    raw = raw[:_srv().LOG_READ_MAX_BYTES]  # tolerate the file growing between getsize() and read()
    return {
        "missing": False,
        "size": size,
        "offset": start + len(raw),
        "truncated": truncated,
        # Lines are JSONL appended whole, but a read may cut a multi-byte UTF-8 char at either
        # end of the served slice; replace keeps every intact line parseable.
        "data": raw.decode("utf-8", "replace"),
    }


def _offset_from_query(params):
    """offset query param (missing/blank → 0). Returns None when present but not an int."""
    raw = params.get("offset", ["0"])[0] or "0"
    try:
        return int(raw)
    except ValueError:
        return None


def _logs_payload(query):
    params = parse_qs(query)
    task_id = (params.get("task_id", [""])[0] or "").strip()
    if not task_id:
        task_id = _srv()._snapshot()["active_task_id"] or ""
    if not task_id:
        return {"error": "provide task_id (no active task)"}, 400
    if not _srv()._valid_task_id(task_id):
        return {"error": "invalid task_id"}, 400
    stream = (params.get("stream", ["vla"])[0] or "vla").strip()
    if stream not in ("vla", "watch"):
        return {"error": "stream must be vla or watch"}, 400
    offset = _offset_from_query(params)
    if offset is None:
        return {"error": "offset must be an integer"}, 400
    path = _srv()._stream_path(task_id, stream)
    payload = _read_from_offset(path, offset)
    payload.update({"task_id": task_id, "stream": stream, "path": path,
                    # null when this process never launched the task (logs from an earlier
                    # server lifetime); a change means the logs were recreated — restart from 0.
                    "generation": _srv()._TASK_GENERATIONS.get(task_id)})
    return payload, 200


def _mail_payload(query):
    params = parse_qs(query)
    offset = _offset_from_query(params)
    if offset is None:
        return {"error": "offset must be an integer"}, 400
    payload = _read_from_offset(_srv().MAIL_OUTBOX, offset)
    payload["path"] = _srv().MAIL_OUTBOX
    return payload, 200


def _watch_verdict(task_id):
    """Best-effort terminal verdict from the watch log tail: the LAST watcher_stop line's
    state (complete/error; ongoing is never a stop state). None when the watcher hasn't
    stopped yet (running) or never got to stop (killed mid-run). Works on both the
    run-dir layout and legacy /tmp."""
    path = _srv()._stream_path(task_id, "watch")
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    verdict = None
    for line in tail.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("phase") == "watcher_stop":
            state = ev.get("state")
            if state:
                verdict = state
    return verdict


def invalidate_observations():
    """Discard cached and in-flight observations after an executor switch."""
    from cerebellum_robot.platform_observations import local_service
    if local_service() is not None:
        _start_resident_look()
    with _OBS_STREAM_LOCK:
        if _OBS_STREAM is not None:
            _OBS_STREAM.invalidate()
