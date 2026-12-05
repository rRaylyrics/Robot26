"""Platform-owned recording sampler.

The platform is the owner of task recordings.  A selected System 0 only
provides read-only state and observation RPCs; it never owns the task package
or a recording session.  Samples are written below the platform task package
and are later encoded by :mod:`recordings`.
"""

from __future__ import annotations

from cpu_accounting import cpu_scope

import collections
import concurrent.futures
from contextlib import contextmanager
import itertools
from io import BytesIO
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import socket
import threading
import time
from time import thread_time_ns
from typing import Callable

import motion_client
from action_recording import BufferedFrame
from validators import DEFAULT_SYNC_SKEW_MS
from observations.whep import _WhepConsumer, _WhepStreams, _whep_interface_addresses
from cerebellum_robot.motion_pb2 import GetObsRequest, GetStateRequest
from recording_archive import ARCHIVE_JPEG_QUALITY
from recording_cpu import capture_budget, capture_cpu_percent


CAMERAS = ("front", "left", "right")
_DEFAULT_HZ = 30.0
_DEFAULT_TIMEOUT_S = 2.0


def _endpoint_host(address: str) -> str:
    value = str(address or "").rsplit("/", 1)[-1]
    if value.startswith("[") and "]" in value:
        return value[1:value.index("]")]
    if ":" in value and value.count(":") == 1:
        return value.rsplit(":", 1)[0]
    return value


def _local_addresses() -> set[str]:
    found = {"127.0.0.1", "::1", "localhost"}
    for name in (socket.gethostname(), socket.getfqdn()):
        try:
            for item in socket.getaddrinfo(name, None):
                found.add(item[4][0])
        except OSError:
            continue
    return found


def endpoint_scope(address: str) -> str:
    """Classify a motion endpoint without treating every RFC1918 host local."""
    host = _endpoint_host(address).strip().lower()
    if host in _local_addresses():
        return "local"
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        return "remote"
    return "local" if parsed.is_loopback else "remote"


def recording_policy(address: str, media_stream_base: str = "",
                     quality: str | None = None, custom: dict | None = None) -> dict:
    """Resolve the explicit transport/quality policy for one task.

    WHEP is recorded only when a platform WebRTC receiver is installed.  The
    current portable deployment has the RPC receiver, so a remote WHEP URL is
    recorded as the preferred future transport and safely falls back to the
    same read-only RPC sampler.  This keeps the package truthful and makes the
    switchover observable instead of silently claiming WHEP bytes were saved.
    """
    # Old clients can still send quality/custom, but all new archives use one policy.
    scope = endpoint_scope(address)
    remote_mode = str(os.environ.get(
        "CEREBELLUM_PLATFORM_REMOTE_CAPTURE", "auto")).strip().lower()
    has_whep = bool(str(media_stream_base or "").strip())
    preferred = "whep" if scope == "remote" and has_whep and remote_mode in {
        "auto", "whep"} else "rpc"
    return {
        "scope": scope,
        "quality": "high",
        "sample_hz": _DEFAULT_HZ,
        "max_dimension": 0,
        "jpeg_quality": ARCHIVE_JPEG_QUALITY,
        "preferred_transport": preferred,
        "transport": "rpc",
        "whep_url": str(media_stream_base or ""),
        "fallback_reason": (
            "whep_receiver_unavailable" if preferred == "whep" else "") ,
    }


def _float_env(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _arm_payload(arm) -> dict:
    return {
        "end_pose": list(arm.end_pose),
        "gripper": float(arm.gripper),
        **({"gripper_range": list(arm.gripper_range)} if arm.gripper_range else {}),
        **({"gripper_unit": arm.gripper_unit} if arm.gripper_unit else {}),
        "gripper_effort": float(getattr(arm, "gripper_effort", 0.0) or 0.0),
        "joints_pos": list(arm.joints_pos),
        "joints_vel": list(arm.joints_vel),
        "joints_cur": list(getattr(arm, "joints_cur", None) or []),
        "wrench_local": list(arm.wrench_local),
    }


def _frame_to_observation(frame: dict):
    """RAP 流式帧（{instance_id: Sample}）→ motion_pb2.RobotObservation。

    与 RapTransport.GetObs 的逐拍路径同一形状：三路 RGB + 时间戳取三路最小值。
    缺任何一路都视为坏帧（不拿旧帧顶替，丢帧由 errors 记账）。
    """
    from cerebellum_robot import motion_pb2 as motion_pb
    mapping = {"camera.front": "camera_front", "camera.left_wrist": "camera_left",
               "camera.right_wrist": "camera_right"}
    result = motion_pb.RobotObservation()
    stamps = []
    for instance_id, field in mapping.items():
        sample = frame.get(instance_id)
        if sample is None or not sample.data:
            raise RuntimeError(f"missing camera sample: {instance_id}")
        getattr(result, field).CopyFrom(motion_pb.EncodedImage(
            data=sample.data,
            format=sample.encoding,
            frame_id=sample.frame_id,
            timestamp_unix_ms=sample.timestamp_unix_ns // 1_000_000,
            timestamp_source=sample.timestamp_source))
        stamps.append(sample.timestamp_unix_ns // 1_000_000)
    result.timestamp_unix_ms = min(stamps)
    return result


def _state_payload(state) -> dict:
    return {
        "timestamp_unix_ms": int(state.timestamp_unix_ms),
        "backend": state.backend,
        "busy": bool(state.busy),
        "left": _arm_payload(state.left),
        "right": _arm_payload(state.right),
        "last_stop_reason": state.last_stop_reason,
        "error": state.error,
    }



# ── WHEP 录制后端（2026-10-26）────────────────────────────────────────────
# WHEP 帧保留接入层提供的时钟和时间来源。当前平台接收器提供的是接收墙钟，
# 不能据此声称曝光同步；录制状态仍按最近轮询值附带，索引明确标记未验证对齐。
def _whep_enabled() -> bool:
    """WHEP 录制开关（2026-10-26）：profile 配了媒体地址就默认走，显式可关。

    以前只认 ``CEREBELLUM_PLATFORM_RECORD_TRANSPORT=whep`` 这个 env——重启一次
    环境变量丢了就悄悄退回 gRPC（45Mbit/s + 25fps）。现在媒体地址是 System0
    profile 的一部分，缺省即用；要强制回旧传输就写 rpc / stream / 0。
    另外 aiohttp+aiortc 装不上时自动视为不可用（否则起得来线程但永远没有帧）。
    """
    mode = os.environ.get("CEREBELLUM_PLATFORM_RECORD_TRANSPORT", "").strip().lower()
    if mode in {"0", "false", "off", "no", "rpc", "stream", "observation_stream"}:
        return False
    try:
        import aiortc  # noqa: F401 - 只探可用性
        import aiohttp  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def _whep_ready_timeout_s() -> float:
    """建流就绪等待上限（秒）：三路出首帧即提前返回，坏相机最多拖这么久。"""
    try:
        value = float(os.environ.get("CEREBELLUM_WHEP_READY_TIMEOUT_S", "6.0"))
    except (TypeError, ValueError):
        value = 6.0
    return max(0.0, min(15.0, value))




def _shared_whep_enabled() -> bool:
    """录制是否复用常驻回看流（默认开；设 0 退回每个任务自建 3 路 WHEP）。"""
    return os.environ.get("CEREBELLUM_RECORD_SHARED_WHEP", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def resident_streams() -> "_WhepStreams | None":
    """平台启动时起的常驻 WHEP 流（24×7，喂 h264_ring）；没有/没起来返回 None。"""
    streams = _RESIDENT.get("streams")
    if streams is None:
        return None
    if getattr(streams, "stop_event", None) is not None and streams.stop_event.is_set():
        return None
    return streams


def _whep_frame_jpeg(frame, policy) -> bytes | None:
    """WHEP 解码帧 → 归档 JPEG（与 gRPC 路径共用同一份质量策略）。

    像素来源换成 H.264 之后，包的**数据面契约不变**：每份 sample 目录仍然是
    ``camera_{front,left,right}.jpg`` + ``sample.json``，终局仍走同一套 VFR
    编码（_make_recording_videos）。区别只在"这帧像素从哪来"：gRPC 拿 RAP 相机
    自己的 JPEG 字节，WHEP 拿 H.264 解码帧再按录制质量档重压。重压后的字节与
    watcher 的 snap 字节不同源，所以样本里不写 front_md5（见 recordings），
    统一采集模式按平台 frame_id 关联；WHEP 接收时间不能冒充曝光时间。
    """
    if frame is None:
        return None
    try:
        import cv2
        array = frame.to_ndarray(format="bgr24")
    except Exception:  # noqa: BLE001 - 单帧解不出来由调用方记账
        return None
    if array is None or not getattr(array, "size", 0):
        return None
    policy = policy or {}
    try:
        max_dimension = int(policy.get("max_dimension") or 0)
    except (TypeError, ValueError):
        max_dimension = 0
    height, width = array.shape[:2]
    longest = max(height, width)
    if max_dimension and longest > max_dimension:
        scale = max_dimension / float(longest)
        array = cv2.resize(
            array, (max(2, int(round(width * scale))), max(2, int(round(height * scale)))),
            interpolation=cv2.INTER_AREA)
    try:
        quality = int(policy.get("jpeg_quality") or ARCHIVE_JPEG_QUALITY)
    except (TypeError, ValueError):
        quality = ARCHIVE_JPEG_QUALITY
    try:
        ok, buffer = cv2.imencode(".jpg", array, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    except Exception:  # noqa: BLE001
        return None
    return buffer.tobytes() if ok else None




#: 常驻回看流（2026-10-27）：录制只在任务期间开 WHEP，而 look 需要 24×7 的历史。
#: 这里跟录制解耦：平台启动后起一次，三路 H.264 包直接进 h264_ring（不解码、
#: 不落盘），失败只记状态（look 会如实回退到 GetObs 当前帧）。
_RESIDENT_LOCK = threading.Lock()
_RESIDENT: dict = {"streams": None, "error": "", "started_unix_ms": None}


def start_resident_look_stream(media_stream_base: str = "") -> dict:
    """启动（幂等）常驻 WHEP 回看流。返回状态摘要。"""
    with _RESIDENT_LOCK:
        if _RESIDENT["streams"] is not None:
            return {"ok": True, "already": True, **_resident_status()}  # noqa: F821
        base = str(media_stream_base or "").strip().rstrip("/")
        if not base or not _whep_enabled():
            _RESIDENT["error"] = "media_stream_base 未配置或 WHEP 已关闭"
            return {"ok": False, "error": _RESIDENT["error"]}
        import h264_ring as _ring_module

        ring = _ring_module.get_h264_ring()

        def _observe(camera, payload):
            frame = payload.get("frame")
            if frame is None:
                return
            # 编码包优先（最省）：aiortc 收流时已经解过码，这里重新编码一次
            # 是为了拿到 H.264 包进池——比存 JPEG 小一个数量级（实测 JPEG
            # 231KB/拍 vs H.264 约 2~8KB/帧）。
            ring.push_frame(camera, frame,
                            t_ms=int(payload.get("timestamp_unix_ms") or 0))

        urls = {"front": f"{base}/live/1/whep", "left": f"{base}/live/0/whep",
                "right": f"{base}/live/2/whep"}
        try:
            streams = _WhepStreams(urls, frame_observer=_observe).start()
        except Exception as exc:  # noqa: BLE001 - 回看不可用不影响平台
            _RESIDENT["error"] = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "error": _RESIDENT["error"]}
        _RESIDENT["streams"] = streams
        _RESIDENT["started_unix_ms"] = int(time.time() * 1000)
        _RESIDENT["error"] = ""
        return {"ok": True, **_resident_status()}


def _resident_status() -> dict:
    streams = _RESIDENT.get("streams")
    ring = None
    try:
        import h264_ring as _ring_module

        ring = _ring_module.get_h264_ring()
    except Exception:  # noqa: BLE001
        ring = None
    return {
        "running": streams is not None,
        "error": _RESIDENT.get("error") or "",
        "started_unix_ms": _RESIDENT.get("started_unix_ms"),
        "received": getattr(streams, "received", 0) if streams else 0,
        "ready": sorted(getattr(streams, "ready", set())) if streams else [],
        "reconnects": getattr(streams, "reconnects", 0) if streams else 0,
        "ring": ring.stats() if ring is not None else None,
    }




# 观测流：默认开（CEREBELLUM_PLATFORM_RECORD_STREAM=0 可退回逐拍 GetObs）。
def _stream_enabled() -> bool:
    return os.environ.get("CEREBELLUM_PLATFORM_RECORD_STREAM", "1").strip().lower() not in (
        "0", "false", "off", "no")


class _ObservationStream:
    """相机帧的**推送式**取流（2026-10-26）。

    旧路径每个样本同步做一次 GetState+GetObs（远端往返 ~49ms），采样节拍被往返
    锁死在 13–20Hz——相机源明明是 30fps。现在：
      - 单开一条 ``State.Read(CONTINUOUS, rate_hz=30, RGB)`` 长连接流，每帧落队；
      - 录制线程从队列取帧落盘（写 JPEG/落 sample.json），不再等 RPC；
      - 帧时刻用相机 header（``timestamp_unix_ms``），与动作/波形同一绝对钟。

    队列有上限（掉队时丢最旧帧而不是无限涨内存，丢帧计数如实记账）。断流自动
    重连；连续失败由录制线程按错误计数暴露。
    """

    QUEUE_MAX = 240

    def __init__(self, address: str, *, rate_hz: float, timeout_s: float) -> None:
        self.address = address
        self.rate_hz = max(1.0, min(30.0, float(rate_hz)))
        self.timeout_s = timeout_s
        self.queue: collections.deque = collections.deque(maxlen=self.QUEUE_MAX)
        self.condition = threading.Condition()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.received = 0
        self.dropped = 0
        self.reconnects = 0
        self.last_error = ""
        self._call = None

    def start(self) -> "_ObservationStream":
        self.thread = threading.Thread(target=self._run, name="platform-record-obs", daemon=True)
        self.thread.start()
        return self

    def _frames(self):
        grpc, RapTransport = motion_client._load_motion_protos()
        from cerebellum_robot.rap_protocol import rap_pb2 as rap_pb
        channel = grpc.insecure_channel(self.address)
        call = None
        try:
            transport = RapTransport(channel, address=self.address)
            targets = [rap_pb.TargetRef(instance_id=i, capability="rgb")
                       for i in ("camera.front", "camera.left_wrist", "camera.right_wrist")]
            wanted = {(target.instance_id, target.capability) for target in targets}
            caps = transport.describe(timeout=self.timeout_s).capabilities
            limits = [float(cap.definition.semantics["max_rate_hz"]) if "max_rate_hz" in cap.definition.semantics else 5.0 for cap in caps
                      if (cap.instance_id, cap.capability) in wanted]
            rate = min(self.rate_hz, *limits) if limits else self.rate_hz
            call = transport.state.Read(
                rap_pb.ReadRequest(targets=targets, mode=rap_pb.CONTINUOUS, rate_hz=rate),
                timeout=None)
            self._call = call
            if self.stop_event.is_set():
                return
            for frame in call:
                if self.stop_event.is_set():
                    return
                yield {s.target.instance_id: s for s in frame.samples if s.WhichOneof("payload") == "data"}
        finally:
            if call is not None:
                call.cancel()
            self._call = None
            channel.close()

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                for frame in self._frames():
                    if self.stop_event.is_set():
                        return
                    with self.condition:
                        if len(self.queue) >= self.QUEUE_MAX:
                            self.dropped += 1
                        self.queue.append(frame)
                        self.received += 1
                        self.condition.notify_all()
                if not self.stop_event.is_set():
                    self.last_error = "observation stream ended"
            except Exception as exc:  # noqa: BLE001 - 展示重连，不打断录制
                if self.stop_event.is_set():
                    return
                self.last_error = f"{type(exc).__name__}: {exc}"
            self.reconnects += 1
            self.stop_event.wait(0.5)

    def take(self, timeout: float):
        """取下一帧；超时返回 None（调用方按丢帧/超时记账）。"""
        with self.condition:
            if not self.queue:
                self.condition.wait(timeout)
            return self.queue.popleft() if self.queue else None

    def discard_pending(self):
        with self.condition:
            count = len(self.queue)
            self.queue.clear()
            return count

    def request_stop(self) -> None:
        """Signal capture to stop without joining the reader thread.

        ``freeze()`` must return immediately even when the RPC/socket is
        blocked.  The event makes ``_run`` discard any frame that arrives
        after this call; ``stop()`` below remains the bounded-join path used
        by the recording finish/teardown step.
        """
        self.stop_event.set()
        with self.condition:
            self.condition.notify_all()
        call = self._call
        if call is not None:
            call.cancel()

    def stop(self) -> None:
        try:
            self.request_stop()
        finally:
            if self.thread is not None:
                self.thread.join(timeout=2.0)

    def stats(self) -> dict:
        with self.condition:
            return {"received": self.received, "pending": len(self.queue),
                    "dropped": self.dropped, "reconnects": self.reconnects,
                    "rate_hz": self.rate_hz, "last_error": self.last_error}


class PlatformRecorder:
    """Capture one task's remote observations into a local package directory.

    流式路径每次从队列最多取 STREAM_BATCH 帧，多余的放回 ``_stream_spill``
    在下一轮优先消费（不丢帧、也不让队列无限积压）。

    A failed read creates a gap and is counted in metadata; it never reuses a
    stale image.  Read RPCs are idempotent and may be retried once by the
    shared motion client.  The worker is intentionally independent from the
    motion command loop, so a slow remote camera cannot block execution.
    """

    def __init__(self, task_id: str, address: str, package_dir: str,
                 *, sample_hz: float | None = None,
                 timeout_s: float | None = None,
                 media_stream_base: str = "",
                 quality: str | None = None,
                 custom: dict | None = None,
                 on_stopped: Callable[[bool], None] | None = None,
                 action_buffer=None, pause_probe: Callable[[], bool] | None = None,
                 sparse_pause=False, recording_mode=None) -> None:
        self.task_id = task_id
        self.address = address
        self.package_dir = Path(package_dir)
        self.policy = recording_policy(address, media_stream_base, quality, custom)
        self._recording_mode = recording_mode
        if recording_mode == "collection":
            self.policy["max_dimension"] = 0
        elif recording_mode == "log":
            self.policy["jpeg_quality"] = min(85, self.policy["jpeg_quality"])
            self.policy["preview_archive"] = "jpeg_for_video"
        self._pause_probe = pause_probe
        self._sparse_pause = bool(sparse_pause and pause_probe is not None)
        self._capture_paused = False
        self._pause_boundary_mono = 0.0
        self._next_pause_probe = 0.0
        self._next_pause_sample = 0.0
        self._pause_sample_interval = 2.0
        self._phase_events = []
        self._phase_counts = collections.Counter()
        self._alignment_gaps = collections.Counter()
        self._timings = collections.defaultdict(lambda: collections.deque(maxlen=2048))
        self._cpu_percent = capture_cpu_percent()
        self._rpc_cpu_ns = 0
        self.policy["cpu_limit_percent_of_one_core"] = self._cpu_percent
        self.policy["pause_capture"] = "sparse" if self._sparse_pause else "full"
        if self._sparse_pause:
            self.policy["pause_keyframe_s"] = self._pause_sample_interval
        self.sample_hz = (sample_hz if sample_hz is not None else
                          self.policy["sample_hz"])
        self.timeout_s = (timeout_s if timeout_s is not None else
                          _float_env("CEREBELLUM_PLATFORM_RECORD_RPC_TIMEOUT_S",
                                     _DEFAULT_TIMEOUT_S, .2, 10.0))
        self.root = self.package_dir / ".platform_capture"
        self.samples_root = self.root / "samples"
        self.samples_root.mkdir(parents=True, exist_ok=True)
        self.stop_event = threading.Event()
        self._archive_worker = None
        self._encoded_cameras = {}
        self.worker: threading.Thread | None = None
        # ``lock`` guards short, in-memory state only.  It is never held across
        # a file/RPC operation, so metadata (and therefore freeze) cannot get
        # stuck behind a blocked sidecar/JPEG write.
        self.lock = threading.Lock()
        # Commit admission / freeze linearization.  The writer appends its
        # sample id while holding this lock, releases it, and only then does
        # the potentially blocking os.replace.  Freeze fixes the admitted set
        # here (memory only); a rename admitted before freeze may finish later
        # and is still part of the closed interval, while no new admission is
        # possible after freeze.
        self._freeze_lock = threading.Lock()
        self._frozen = False
        self._freeze_ms: int | None = None
        self._freeze_monotonic_s: float | None = None
        self._admitted_samples: list[str] = []
        self._freeze_admitted: tuple[str, ...] | None = None
        # Store memory operations for this archive (align_history,
        # consumed_refs, ack, seal) are serialized with freeze's lease seal.
        # No file/RPC operation is ever performed while holding this gate.
        self._archive_gate = threading.RLock()
        self._sealed_consumed_refs: tuple = ()
        self._consumed_snapshot_taken = False
        self._lease_sealed = False
        # Serializes consumed_states.jsonl writers.  It may be held across file
        # IO, but freeze/metadata never acquire it.
        self._archive_io_lock = threading.Lock()
        # Teardown is deliberately separate: freeze never joins, flushes or
        # releases the archive lease; finish()/stop() does that exactly once
        # after motion admission has been released.
        self._finish_lock = threading.Lock()
        self._lease_lock = threading.Lock()
        self._archive_flushed = False
        self._archive_flush_pending = False
        self._committed_snapshot: list[str] | None = None
        self._pending_commit_snapshot: list[str] | None = None
        self._worker_stop_error_recorded = False
        self._worker_join_timed_out = False
        self._generation_reported_started = False
        self._on_stopped = on_stopped
        self.samples = 0
        self._missing_camera_groups = 0
        self._missing_state_groups = 0
        self.errors = 0
        self.last_error = ""
        self.failures = []
        self.started_ms = int(time.time() * 1000)
        self.ended_ms: int | None = None
        # 节拍实测（现场归因，2026-10）：远端一轮 GetState+GetObs 往返决定有效
        # 采样率。实测跨楼 run 标称 30Hz、实际 12.6Hz（中位间隔 80ms、p95 130ms）：
        # 每条样本的时刻都是它自己那趟往返结束的时刻，样本之间的墙钟间隔因此
        # 不均匀，mp4 按帧序铺放后画面节奏跟着抖。这里只测量、不改行为——数据面
        # 需要的是「诚实」：几赫兹、多抖，落进 metadata 让回看/验收看得见。
        self._actual_hz = 0.0
        self._gap_median_ms = 0.0
        self._gap_p95_ms = 0.0
        self._gap_max_ms = 0
        self._roundtrip_median_ms = 0.0
        self._roundtrip_max_ms = 0.0
        self._first_ms = 0
        self._last_ms = 0
        self._gaps: list[int] = []
        # Arrival evidence is diagnostic only: no timestamp is synthesized and
        # this queue never participates in cohort selection or state pairing.
        self._whep_receipts: list[dict] = []
        self._whep_source_pre_start_skipped = 0
        self._SOURCE_TIME_KINDS = frozenset({
            'header', 'whep_abs_capture_time',
            'native_render_sensor_read_completed',
        })
        self._roundtrips: list[int] = []
        self._previous_ms = 0
        # 相机推送流（见 _ObservationStream）：帧率跟随相机，不再被 RPC 往返
        # 锁在 13–20Hz。状态仍按 sample_hz 轮询，样本里按时间就近绑定。
        self.media_stream_base = str(media_stream_base or "").strip()
        self.whep: "_WhepStreams | _WhepConsumer | None" = None
        # WHEP 像素落盘记账：pixels=写成功的相机帧数，failed=解码/压缩失败的帧数。
        self._whep_pixels = 0
        self._whep_pixel_failed = 0
        self.stream: "_ObservationStream | None" = None
        self._state = None
        self._shared_service = None
        self._native_frames = None
        self._state_binding = None
        self._state_first_attempt = threading.Event()
        self._archive_lease = None
        # Consumed references selected before recording starts belong to the
        # previous lifecycle, not this package's input archive.
        self._consumed_since = 0.0
        self._capture_ready_unix_ns = None
        self._consumed_states_written = set()
        self._stream_frames = 0
        # 批处理预取的多余帧（下一轮先消费这些，保证顺序与不丢帧）。
        self._stream_spill: list = []
        self.STREAM_BATCH = 4
        # Optional action-window gate: frames are encoded into a draft and only
        # written after the buffer proves an action window.  Sink runs on this
        # recorder thread (or final freeze), never on the gateway observer.
        self.action_buffer = action_buffer
        self._action_report = None
        self._action_buffer_closed = False
        self._render_quality = None
        self._quality_pending_frames = 0
        if action_buffer is not None:
            action_buffer.set_sink(self._commit_record)

    def start(self) -> "PlatformRecorder":
        from rap_render_quality import RecordingQuality
        self._render_quality = RecordingQuality.discover(motion_client.stub_raw(self.address), self.policy,
                                                       address=self.address)
        try:
            if self._render_quality is not None:
                ready = self._render_quality.acquire()
                self.policy = {**self.policy, 'rap_render_minimum': self._render_quality.minimum,
                               'rap_render_dimensions': self._render_quality.dimensions,
                               'rap_quality_ready_unix_ns': ready.get('quality_ready_unix_ns')}
            return self._start()
        except BaseException:
            if self._render_quality is not None:
                self._render_quality.release()
            raise

    def _start(self) -> "PlatformRecorder":
        from cerebellum_robot.platform_observations import configured, local_service
        if configured():
            service = local_service()
            if service is None:
                raise RuntimeError("recording must run inside the resident platform")
            from observations.consumer import Frames
            self._shared_service=service
            # Only references consumed after this recorder owns the package are
            # archived. Earlier store history may belong to another run. The
            # lease gates retention: idle preview/non-recorded reads never
            # accumulate consumed state or hit an archive bound.
            try:
                from observations import native_recording
                native = native_recording.discover(service, self.address)
                if native is None:
                    from recording_archive import ArchiveWorker
                    # Cold process imports must finish before admission. Opening
                    # the bounded camera queue first could overflow it before
                    # the recorder had a worker capable of draining any frame.
                    self._archive_worker = ArchiveWorker(self.root)
                self._consumed_since=time.monotonic()
                self._capture_ready_unix_ns=time.time_ns()
                self._archive_lease=service.store.acquire_archive_lease(
                    self.address, consumer=f"record:{self.task_id}")
                if native is not None:
                    self._native_frames = native_recording.Frames(service, self.address, native)
                    self._sparse_pause = False
                    self.policy = {**self.policy, 'transport': 'platform_native_simulation',
                        'time_basis': 'simulation', 'alignment': 'native_physics_step',
                        'pause_capture': 'native_clock'}
                    self.policy.pop('pause_keyframe_s', None)
                else:
                    self.whep = Frames(service, self.address, f"record:{self.task_id}",
                                       min_received_mono=self._consumed_since)
                    self.policy = {**self.policy, "transport": "platform_shared"}
                    self.policy = {**self.policy, "archive_execution": "process_shared_memory",
                                   "source_archive": "received_h264_with_lossless_decoded_fallback",
                                   "preview_archive": "jpeg_at_finalize"}
                self.worker = threading.Thread(target=self._run,
                    name=f"platform-record-{self.task_id}", daemon=True)
                self.worker.start()
            except BaseException:
                try:
                    self._request_capture_stop()
                    if self._archive_worker is not None:
                        self._archive_worker.close()
                finally:
                    self._release_archive_lease()
                raise
            return self
        # 独立兼容模式传输优先级：WHEP（当前接收时钟）> gRPC 观测流 >
        # 逐拍 GetObs。WHEP 需要 profile 配置了 media_stream_base（媒体服务
        # 地址），没配/起不来/一路都没出帧就自动降级——三条路径对上层是同一份
        # sample 契约。
        whep_urls = self._whep_urls()
        if _shared_whep_enabled() and whep_urls:
            # 复用常驻回看流（24×7 那三路 WHEP）：同一个媒体服务、同一组 URL 时
            # 不再为录制另开 3 路会话；订阅一个独立有界消费者即可。
            resident = resident_streams()
            if resident is not None and resident.whep_urls == whep_urls:
                shared = None
                try:
                    shared = resident.subscribe(f"record:{self.task_id}")
                    began = time.monotonic()
                    shared.wait_some(2.5)
                    if not shared.ready:
                        raise RuntimeError("no camera frame on shared WHEP stream")
                    remaining = max(0.0, _whep_ready_timeout_s()
                                    - (time.monotonic() - began))
                    shared.wait_ready(remaining)
                    self.whep = shared
                    self.policy = {**self.policy, "transport": "whep_shared",
                                   "whep_url": str(self.media_stream_base),
                                   "whep_shared": True,
                                   "whep_ready_ms": round(
                                       (time.monotonic() - began) * 1000.0, 1),
                                   "whep_cameras_ready": sorted(shared.ready),
                                   "whep_preroll_dropped": shared.discard_pending()}
                except Exception as exc:  # noqa: BLE001 - 共享失败退回自建流
                    if shared is not None:
                        shared.stop()
                    self.policy = {**self.policy,
                                   "whep_shared_unavailable": f"{type(exc).__name__}: {exc}"}
        if self.whep is None and _whep_enabled() and whep_urls:
            streams = None
            try:
                streams = _WhepStreams(whep_urls).start()
                # 先快速判断"通不通"（≤2.5s）：一路都没有 = 媒体服务/网络不可用，
                # 立刻降级观测流。通了再在总预算内等齐三路——首帧延迟主因是
                # 相机 GOP（2s），等齐再放任务跑，视频才覆盖得住任务开头。
                began = time.monotonic()
                streams.wait_some(2.5)
                if not streams.ready:
                    raise RuntimeError("no camera frame after WHEP connect")
                remaining = max(0.0, _whep_ready_timeout_s() - (time.monotonic() - began))
                ready_ms = round((time.monotonic() - began) * 1000.0, 1)
                streams.wait_ready(remaining)
                ready_ms = round((time.monotonic() - began) * 1000.0, 1)
                self.whep = streams
                # 建流期的"半套"帧不进包（见 discard_pending）。
                preroll_dropped = streams.discard_pending()
                self.policy = {**self.policy, "transport": "whep",
                               "whep_url": str(self.media_stream_base),
                               "whep_ready_ms": ready_ms,
                               "whep_cameras_ready": sorted(streams.ready),
                               "whep_preroll_dropped": preroll_dropped}
            except Exception as exc:  # noqa: BLE001 - 起不来就降级
                if streams is not None:
                    try:
                        streams.stop()
                    except Exception:  # noqa: BLE001
                        pass
                self.whep = None
                self.last_error = f"whep unavailable: {exc}"
                self.policy = {**self.policy,
                               "fallback_reason": "whep_start_failed"}
        if self.whep is None and _stream_enabled():
            stream = _ObservationStream(
                self.address, rate_hz=self.sample_hz, timeout_s=self.timeout_s)
            try:
                stream.start()
                self.stream = stream
                self.policy = {**self.policy, "transport": "rap_obs_stream"}
            except Exception as exc:  # noqa: BLE001 - 起流失败退回逐拍读
                self.last_error = f"observation stream unavailable: {exc}"
                self.policy = {**self.policy, "transport": "rpc",
                               "fallback_reason": "observation_stream_failed"}
        self.worker = threading.Thread(
            target=self._run, name=f"platform-record-{self.task_id}", daemon=True)
        self.worker.start()
        return self

    def _is_frozen(self) -> bool:
        """Cheap read used only as an early exit; commit takes the real lock."""
        return self._frozen

    def _request_whep_stop(self, whep) -> None:
        """Disable a WHEP source without joining its receiver thread."""
        if isinstance(whep, _WhepConsumer):
            # Unsubscribe + mark closed: a producer that already copied this
            # consumer into its fan-out list will hit ``closed`` and drop the
            # frame instead of queueing it for the old recording.
            whep.stop()
            return
        request_stop = getattr(whep, "request_stop", None)
        if callable(request_stop):
            request_stop()
            return
        stop_event = getattr(whep, "stop_event", None)
        condition = getattr(whep, "condition", None)
        if stop_event is not None and condition is not None:
            stop_event.set()
            with condition:
                frames = getattr(whep, "frames", None)
                if frames is not None:
                    frames.clear()
                condition.notify_all()
            consumer_lock = getattr(whep, "_consumer_lock", None)
            if consumer_lock is not None:
                with consumer_lock:
                    consumers = list(getattr(whep, "_consumers", {}).values())
                for consumer in consumers:
                    consumer.stop()
            return
        # Older/foreign transport objects keep the old blocking fallback.
        whep.stop()

    def _request_capture_stop(self) -> None:
        """Best-effort, non-joining stop of camera and state capture.

        Failures are recorded in the package metadata.  They must not turn a
        freeze into a raised exception: the finish path still joins and makes
        the final state observable.
        """
        if self._native_frames is not None:
            self._native_frames.request_stop()
        whep = self.whep
        if whep is not None:
            try:
                self._request_whep_stop(whep)
            except Exception as exc:  # noqa: BLE001 - explicit freeze failure
                self._record_failure(
                    "capture_freeze", f"whep: {type(exc).__name__}: {exc}")
        stream = self.stream
        if stream is not None:
            try:
                request_stop = getattr(stream, "request_stop", None)
                if callable(request_stop):
                    request_stop()
                else:
                    stream.stop()
            except Exception as exc:  # noqa: BLE001 - explicit freeze failure
                self._record_failure(
                    "capture_freeze", f"stream: {type(exc).__name__}: {exc}")

    def freeze(self) -> dict:
        """Stop accepting samples immediately, without joining or flushing.

        The freeze lock only fixes the timestamp and the set of samples whose
        commit was admitted before it.  The potentially blocking rename is done
        by the writer outside that lock, so freeze never waits for a sidecar,
        JPEG or filesystem write.  In the same short sampling gate, the active
        archive lease is sealed: pending immutable refs and their memory budget
        stay owned by this recorder, while the next same-device recorder can
        acquire the active lease immediately.  ``finish()`` flushes the sealed
        refs and releases the token.
        """
        with self._freeze_lock:
            if not self._frozen:
                self._freeze_ms = int(time.time() * 1000)
                self._freeze_monotonic_s = time.monotonic()
                first = True
            else:
                first = False
        if first:
            # Commit only evidence-proven drafts before closing the interval.
            # This runs before _frozen is set so the sink may publish samples;
            # it is bounded by the action buffer's hard frame/byte limits.
            self._close_action_buffer(self._freeze_ms)
            with self._freeze_lock:
                self._frozen = True
                # Fixed manifest set: admitted pre-freeze writes only.  A
                # blocked rename may finish later, but a post-freeze writer can
                # never be admitted, so it cannot enter the finished archive.
                self._freeze_admitted = tuple(dict.fromkeys(self._admitted_samples))
        self.stop_event.set()
        if first:
            # Seal first: the next same-device recorder must be able to acquire
            # the active lease as soon as freeze returns, even if stopping a
            # legacy capture object is slower.
            self._seal_lease_for_freeze()
            self._request_capture_stop()
        try:
            result = self.metadata()
        except Exception as exc:  # noqa: BLE001 - freeze itself must not raise
            self._record_failure(
                "freeze_metadata", f"{type(exc).__name__}: {exc}")
            result = {}
        result.update({
            "frozen": True,
            "freeze_ms": self._freeze_ms,
            "freeze_monotonic_s": self._freeze_monotonic_s,
            "admitted_sample_count": len(self._freeze_admitted or ()),
            "archive_lease_sealed": bool(self._lease_sealed),
        })
        return result

    def _seal_lease_for_freeze(self) -> None:
        """Seal (or snapshot) retained refs under the short memory gate.

        No file/RPC operation happens here.  With the current Store the token
        becomes a sealed archive token: the next same-device recorder gets the
        active lease, while these exact refs and their budget stay charged.
        Older stores get an immutable snapshot and keep the active lease.
        """
        with self._archive_gate:
            service = self._shared_service
            token = self._archive_lease
            if service is None or token is None:
                self._sealed_consumed_refs = ()
                self._consumed_snapshot_taken = True
                return
            store = service.store
            try:
                seal = getattr(store, "seal_archive_lease", None)
                if callable(seal):
                    refs = seal(self.address, token)
                    self._sealed_consumed_refs = tuple(refs)
                    self._lease_sealed = True
                else:
                    # Compatibility for an older in-flight store implementation:
                    # never re-read the store after freeze.  The immutable
                    # snapshot is flushed at finish and the active lease is
                    # released there.
                    self._sealed_consumed_refs = tuple(store.consumed_refs(
                        None, since_mono=self._consumed_since,
                        connection=self.address))
                self._consumed_snapshot_taken = True
            except Exception as exc:  # noqa: BLE001 - visible, finish retries
                self._record_failure(
                    "archive_lease_seal", f"{type(exc).__name__}: {exc}")

    def _worker_join_timeout(self) -> float:
        return max(5.0, self.timeout_s * 3)

    def _stop_capture_and_join(self) -> bool:
        """Bounded teardown used by finish(); safe to call more than once."""
        whep = self.whep
        if whep is not None:
            try:
                whep.stop()
            except Exception as exc:  # noqa: BLE001 - finalization must continue
                self._record_failure(
                    "capture_stop", f"whep: {type(exc).__name__}: {exc}")
        stream = self.stream
        if stream is not None:
            try:
                stream.stop()
            except Exception as exc:  # noqa: BLE001 - finalization must continue
                self._record_failure(
                    "capture_stop", f"stream: {type(exc).__name__}: {exc}")
        running = False
        if self.worker is not None:
            # Do not repeat the full bounded join on every finish() call once
            # we already know the writer is stuck.  A later call still observes
            # a writer that has since exited.
            if self.worker.is_alive() and not self._worker_join_timed_out:
                self.worker.join(timeout=self._worker_join_timeout())
            running = self.worker.is_alive()
            if running:
                self._worker_join_timed_out = True
                if not self._worker_stop_error_recorded:
                    self._worker_stop_error_recorded = True
                    self._record_failure(
                        "worker_stop",
                        "archive worker did not finish before timeout")
        return not running

    def _publish_sample(self, sample_dir: Path, tmp: Path, *,
                        pixels: int = 0, stream_frame: bool = False) -> bool:
        """Admit then atomically publish a sample unless freeze won the race.

        Admission is the linearization point: it appends the sample id under
        ``_freeze_lock`` and never holds that lock across ``os.replace``.  A
        rename may itself block; that admitted write is still part of the fixed
        pre-freeze set, while a writer arriving after freeze is rejected before
        it can ever add a commit marker to the finished archive.
        """
        name = sample_dir.name
        with self._freeze_lock:
            if self._frozen:
                return False
            self._admitted_samples.append(name)
        try:
            os.replace(tmp, sample_dir / "sample.json")
        except BaseException:
            # A failed admitted write is not a committed sample; report it
            # through the caller's normal sample_archive failure path.
            with self._freeze_lock:
                try:
                    self._admitted_samples.remove(name)
                except ValueError:
                    pass
            raise
        with self.lock:
            self.samples += 1
            if pixels:
                self._whep_pixels += pixels
            if stream_frame:
                self._stream_frames += 1
            self.last_error = ""
            self._note_cadence()
        return True

    def _fixed_sample_names(self) -> tuple[str, ...]:
        """The closed sample set: ids admitted before freeze only."""
        admitted = self._freeze_admitted
        if admitted is None:
            with self._freeze_lock:
                admitted = tuple(dict.fromkeys(self._admitted_samples))
        return admitted

    def _present_committed_samples(self) -> list[str]:
        return [name for name in self._fixed_sample_names()
                if (self.samples_root / name / "sample.json").is_file()]

    def _pending_committed_samples(self, present) -> list[str]:
        present = set(present)
        return [name for name in self._fixed_sample_names()
                if name not in present]

    def _report_stopped(self, worker_stopped: bool) -> None:
        """Tell the generation registry whether this writer is really gone."""
        if self._generation_reported_started and worker_stopped:
            return
        if not worker_stopped:
            return
        callback = self._on_stopped
        if callback is None:
            return
        self._generation_reported_started = True
        try:
            callback(True)
        except Exception as exc:  # noqa: BLE001 - teardown must stay observable
            self._record_failure(
                "recording_generation", f"{type(exc).__name__}: {exc}")

    def finish(self) -> dict:
        """Join sources, flush sealed refs, snapshot, release ownership.

        This is the blocking half of the old ``stop()``; it is called by
        ``_recording_finish`` after motion admission has been released.
        Repeated calls are idempotent.  A still-alive writer is reported and
        keeps package/lease ownership so it cannot be mistaken for a newer
        generation; a blocked archive-IO lock is not waited on indefinitely.
        """
        worker_stopped = False
        acquired = self._finish_lock.acquire(timeout=self._worker_join_timeout())
        try:
            self.freeze()
            if not acquired:
                self._record_failure(
                    "finish_lock", "another finish is still in progress")
                result = self.metadata()
                result.update(
                    sample_count=len(self._committed_snapshot or ()),
                    committed_samples=list(self._committed_snapshot or ()),
                    worker_stopped=False,
                    freeze_ms=self._freeze_ms,
                    archive_flush_pending=True,
                )
                return result
            worker_stopped = self._stop_capture_and_join()
            if not self._archive_flushed:
                # A stopped writer cannot race the sidecar.  A stuck writer
                # gets only a short lock probe: finish must stay bounded and
                # keep the sealed token rather than dropping provenance or
                # handing ownership to a newer generation.  Even the stopped
                # case uses a finite acquisition so an externally stuck
                # sidecar writer cannot make teardown unbounded.
                wait_s = 2.0 if worker_stopped else 0.2
                flush_ok = self._flush_archive_consumed(wait_s=wait_s)
                if flush_ok:
                    self._archive_flushed = True
                    self._archive_flush_pending = False
                else:
                    self._archive_flush_pending = True
                    self._record_failure(
                        "consumed_state_archive",
                        ("archive flush failed before ownership release"
                         if worker_stopped else
                         "archive flush deferred; sealed refs retained"))
                    if worker_stopped:
                        # The writer is gone and its sealed token is released
                        # below; there is no second owner to retry the write.
                        # Keep the explicit failure rather than pretending a
                        # later finish can recover discarded refs.
                        self._archive_flushed = True
            if self.ended_ms is None:
                self.ended_ms = int(self._freeze_ms or time.time() * 1000)
            if worker_stopped and self._whep_receipts:
                try:
                    with (self.root / 'whep_receipts.jsonl').open('x', encoding='utf-8') as stream:
                        for item in self._whep_receipts:
                            stream.write(json.dumps(item, ensure_ascii=False) + '\n')
                except FileExistsError:
                    pass
                except Exception as exc:
                    self._record_failure('whep_receipt_archive', str(exc))
            if self._committed_snapshot is None:
                self._committed_snapshot = self._present_committed_samples()
                self._pending_commit_snapshot = self._pending_committed_samples(
                    self._committed_snapshot)
                if self._pending_commit_snapshot:
                    self._record_failure(
                        "sample_commit_pending",
                        f"{len(self._pending_commit_snapshot)} admitted samples "
                        "not physically committed before the bounded snapshot")
            result = self.metadata()
            result.update(
                sample_count=len(self._committed_snapshot),
                committed_samples=list(self._committed_snapshot),
                admitted_samples=list(self._fixed_sample_names()),
                pending_commit_samples=list(self._pending_commit_snapshot or ()),
                worker_stopped=worker_stopped,
                archive_flush_pending=self._archive_flush_pending,
                freeze_ms=self._freeze_ms,
            )
            return result
        finally:
            if acquired:
                self._finish_lock.release()
            # Ownership is only released once the writer is actually gone.
            # A stuck writer keeps its (sealed) token so provenance is not
            # silently discarded and a same-task rerun stays rejected.  The
            # generation is reported only after this finish has stopped
            # touching the package.
            if worker_stopped:
                if self._archive_worker is not None:
                    try:
                        self._archive_worker.close()
                        if 'result' in locals():
                            result['archive_worker'] = self._archive_worker.status()
                    except Exception as exc:
                        self._record_failure('archive_process_close', str(exc))
                if self._render_quality is not None:
                    try:
                        self._render_quality.release()
                    except Exception as exc:
                        self._record_failure('render_quality_release', str(exc))
                self._release_archive_lease()
                self._report_stopped(True)

    def _read_state(self):
        return motion_client.call(
            "GetState", GetStateRequest(), self.timeout_s,
            retry_once=True, retry_deadline=True, address=self.address)

    def _read_obs(self):
        return motion_client.call(
            "GetObs", GetObsRequest(rgb_only=True), self.timeout_s,
            retry_once=True, retry_deadline=True, address=self.address)

    def _sample_meta(self, sequence: int, obs, state, *, started_s: float,
                     frames_in_payload: int, image_payload: dict,
                     front_bytes: bytes | None = None) -> dict:
        """组装一份 sample 的 meta（图片已经由调用方写好或已编码）。"""
        if front_bytes is None:
            front_bytes = (self._current_dir / "camera_front.jpg").read_bytes()
        self._roundtrips.append(int((time.monotonic() - started_s) * 1000))
        if len(self._roundtrips) > 4000:
            del self._roundtrips[:2000]
        return {
            "schema": "cerebellum-platform-sample-v1",
            "task_id": self.task_id,
            "sequence": sequence,
            "timestamp_unix_ms": int(obs.timestamp_unix_ms or time.time() * 1000),
            "state": _state_payload(state) if state is not None else None,
            "images": image_payload,
            "front_md5": hashlib.md5(front_bytes).hexdigest()[:8],
            "recording_policy": self.policy,
            "frame_source": "observation_stream" if frames_in_payload else "rpc",
        }

    def action_report(self) -> dict:
        if self._action_report is not None:
            return dict(self._action_report)
        if self.action_buffer is not None:
            try:
                return self.action_buffer.report(ended_ms=self.ended_ms)
            except Exception:  # noqa: BLE001
                return {}
        return {}

    def _close_action_buffer(self, freeze_ms: int) -> None:
        if self.action_buffer is None or self._action_buffer_closed:
            return
        self._action_buffer_closed = True
        try:
            self._action_report = self.action_buffer.close(ended_ms=freeze_ms)
        except Exception as exc:  # noqa: BLE001 - never block freeze
            self._record_failure("action_buffer_close",
                                 f"{type(exc).__name__}: {exc}")

    def _commit_record(self, record: dict) -> None:
        draft = (record or {}).get("payload")
        if not isinstance(draft, dict):
            raise RuntimeError("action buffer record has no sample draft")
        with self._capture_cpu() as allowed:
            if not allowed:
                raise RuntimeError("recording CPU budget busy; retry buffered sample")
            if not self._commit_draft(draft, record=record):
                raise RuntimeError("action buffer sample commit rejected")

    def _build_rpc_draft(self, sequence: int, obs, state, *, started_s: float,
                         frames_in_payload: int) -> dict:
        sample_timestamp = int(obs.timestamp_unix_ms or time.time() * 1000)
        image_payload = {}
        image_bytes = {}
        front_bytes = None
        clock_id = ""
        for camera in CAMERAS:
            image = getattr(obs, f"camera_{camera}", None)
            if image is None or not image.data:
                raise RuntimeError(f"camera_{camera} frame is empty")
            original_data = bytes(image.data)
            data = self._archive_image(original_data)
            if not data:
                raise RuntimeError(f"camera_{camera} returned an empty frame")
            filename = f"camera_{camera}.jpg"
            image_bytes[filename] = data
            if camera == "front":
                front_bytes = data
            if not clock_id:
                clock_id = str(getattr(image, "timestamp_source", "") or "")
            image_payload[f"camera_{camera}"] = {
                "frame_id": image.frame_id,
                "timestamp_unix_ms": int(image.timestamp_unix_ms or sample_timestamp),
                "timestamp_source": image.timestamp_source or "rpc",
                "file": filename,
                "byte_length": len(data),
                "original_byte_length": len(original_data),
            }
        meta = self._sample_meta(
            sequence, obs, state, started_s=started_s,
            frames_in_payload=frames_in_payload,
            image_payload=image_payload, front_bytes=front_bytes)
        return {
            "kind": "rpc", "sequence": sequence,
            "bucket_ms": sample_timestamp,
            "source_timestamp_ms": sample_timestamp,
            "clock_id": clock_id, "images": image_bytes,
            "consumed": [], "meta": meta,
            "size_bytes": sum(len(data) for data in image_bytes.values()) + 1024,
        }

    def _archive_write(self, path, data):
        if self._archive_worker is not None:
            return self._archive_worker.write(path, data)
        return path.write_bytes(data)

    def _note_integrity(self, meta):
        with self.lock:
            self._missing_camera_groups += bool(meta.get('missing_cameras'))
            self._missing_state_groups += bool(meta.get('frame_source') == 'whep' and not meta.get('state'))
            phase = meta.get("capture_phase", "active")
            images = meta.get("images") or {}
            self._phase_counts[phase, "samples"] += 1
            self._phase_counts[phase, "camera_groups_complete"] += not (
                not images or meta.get("missing_cameras") or any(
                    not (item.get("file") or item.get("source_file")) for item in images.values()))
            self._phase_counts[phase, "state_groups_paired"] += bool(meta.get("state"))
            self._phase_counts[phase, "image_bytes"] += sum(
                (item.get("byte_length") or 0) + (item.get("source_byte_length") or 0)
                for item in images.values())
            if meta.get("frame_source") == "whep" and not meta.get("state"):
                alignment = meta.get("alignment") or {}
                reason = alignment.get("cause") or alignment.get("reason") or "unavailable"
                self._alignment_gaps[phase, reason] += 1

    def _capture_phase(self):
        """Use effective platform hold state to throttle this recorder only."""
        now = time.monotonic()
        changed = False
        if self._pause_probe is not None and now >= self._next_pause_probe:
            self._next_pause_probe = now + 0.05
            paused = bool(self._pause_probe())
            if paused != self._capture_paused:
                with self.lock:
                    self._capture_paused = paused
                    if self._sparse_pause:
                        self._pause_boundary_mono = now
                    self._next_pause_sample = now
                    self._previous_ms = 0
                    self._phase_events.append({
                        "phase": "paused" if paused else "active",
                        "timestamp_unix_ms": int(time.time() * 1000),
                    })
                changed = self._sparse_pause
        return changed, self._sparse_pause and self._capture_paused and now < self._next_pause_sample

    def _capture_committed(self, meta):
        if self._sparse_pause and self._capture_paused:
            self._next_pause_sample = time.monotonic() + self._pause_sample_interval
        self._note_integrity(meta)

    @contextmanager
    def _capture_cpu(self, frames=0, *, wait=False):
        phase = "paused" if self._capture_paused else "active"

        def worker_cpu():
            return self._rpc_cpu_ns + getattr(self._archive_worker, "cpu_time_ns", 0)

        def charge(used):
            with self.lock:
                self._phase_counts[phase, "capture_cpu_ns"] += used

        delayed = False
        while True:
            with capture_budget.group(self._cpu_percent, worker_cpu, charge) as allowed:
                if allowed:
                    yield True
                    return
            with self.lock:
                if not wait:
                    self._phase_counts[phase, "cpu_budget_skipped_groups"] += 1
                    self._phase_counts[phase, "cpu_budget_skipped_frames"] += frames
                elif not delayed:
                    self._phase_counts[phase, "cpu_budget_delayed_groups"] += 1
            if not wait or self.stop_event.wait(.003):
                yield False
                return
            delayed = True

    def _record_timing(self, stage, duration_ms):
        phase = "paused" if self._capture_paused else "active"
        with self.lock:
            self._timings[phase, stage].append(duration_ms)

    def _timed_since(self, stage, started):
        self._record_timing(stage, (time.monotonic() - started) * 1000)

    def _source_archive(self, cam, info, images, entry):
        source = info.get('_archive_source')
        if source is None:
            return
        filename = f'source_camera_{cam}.rgb.lz4'
        if '_source_rgb' in info:
            images[filename] = info['_source_rgb']
        entry.update(source_file=filename, source_format='rgb8+lz4',
            source_width=source['source_width'], source_height=source['source_height'],
            source_byte_length=source.get('source_byte_length') or len(info.get('_source_rgb') or b''),
            source_file_sha256=source['source_sha256'],
            source_timestamp_unix_ns=info.get('timestamp_unix_ns'),
            source_fidelity='exact_available_rgb_pixels', upstream_fidelity='not_proven_lossless')
        if 'pixel_sha256' in source:
            entry['source_pixel_sha256'] = source['pixel_sha256']
        else:
            entry['preview_deferred'] = True

    def _write_h264_source(self, camera, info, sample_dir, entry, *, allow_dependencies=True):
        from observations.store import ObservationError

        sample = info.get('_sample')
        payload = sample.payload if sample is not None else None
        unit = payload.get('h264_source') if isinstance(payload, dict) else None
        epoch = payload.get('stream_epoch') if unit is not None else None
        last = self._encoded_cameras.pop(camera, None)
        if unit is None or epoch is None:
            return False

        boundary = max(self._consumed_since, self._pause_boundary_mono)
        units = [unit]
        while not units[-1].independent:
            if last == (epoch, units[-1].sequence - 1):
                break
            previous = units[-1].previous
            if not allow_dependencies or previous is None or previous.received_mono < boundary:
                return False
            units.append(previous)
        units.reverse()
        data = unit.data if len(units) == 1 else b''.join(part.data for part in units)
        if self._shared_service.store.sample_state(sample) == 'replaced':
            raise ObservationError('source_replaced')

        path = sample_dir / f'source_camera_{camera}.h264'
        begun = time.monotonic()
        # Small received access units can be written directly by the
        # recorder thread. Avoid round trips to the pixel compression worker.
        if len(data) <= 256 * 1024:
            path.write_bytes(data)
        else:
            self._archive_write(path, data)
        self._timed_since("image_write", begun)
        self._timed_since("image_encode_and_write", begun)
        entry.update(source_file=path.name, source_format='h264-annex-b',
                     source_width=entry['width'], source_height=entry['height'],
                     source_byte_length=len(data), source_file_sha256=hashlib.sha256(data).hexdigest(),
                     source_timestamp_unix_ns=info.get('timestamp_unix_ns'),
                     source_fidelity='exact_received_h264_access_units',
                     upstream_fidelity='not_proven_lossless', preview_deferred=True,
                     source_stream_epoch=epoch, source_sequence=unit.sequence,
                     source_gop_start=units[0].independent)
        if len(units) > 1:
            entry['source_unit_lengths'] = [len(part.data) for part in units]
        return (epoch, unit.sequence)

    def _write_decoded_source(self, camera, info, sample_dir, entry):
        from observations.store import ObservationError
        from recording_archive import archive_yuv420

        sample = info['_sample']
        frame = info.get('frame')
        if frame is not None and isinstance(sample.payload, dict):
            if self._shared_service.store.sample_state(sample) == 'replaced':
                raise ObservationError('source_replaced')
            start = time.monotonic()
            source = archive_yuv420(frame, sample_dir / f'source_camera_{camera}.yuv420.lz4')
            if source:
                self._timed_since("image_encode_and_write", start)
                entry.update(source, source_timestamp_unix_ns=info.get('timestamp_unix_ns'),
                             source_fidelity='exact_available_yuv_planes',
                             upstream_fidelity='not_proven_lossless', preview_deferred=True)
                return
        path = sample_dir / f'source_camera_{camera}.rgb.lz4'
        info['_archive_source'] = self._encode_shared_archive(
            info, archive_paths=(str(path),), source_only=True)
        self._source_archive(camera, info, {}, entry)

    def _encode_shared_archive(self, info, *, archive_paths=None, source_only=False):
        from observations.store import ObservationError
        sample = info['_sample']
        started = time.monotonic()
        try:
            array = self._shared_service.sample_rgb(sample)
        except ObservationError as exc:
            if (exc.code != 'sample_evicted' or info.get('frame') is None
                    or self._shared_service.store.sample_state(sample) != 'evicted'):
                raise
            from observations.service import _rgb_array
            array = _rgb_array(info['frame'])
        self._timed_since("rgb", started)
        started = time.monotonic()
        mode = ({"source_only": True} if source_only else
                {"preview_only": True} if self._recording_mode == "log" else {})
        encoded = self._archive_worker.encode(array, self.policy, archive_paths=archive_paths, **mode)
        self._timed_since("image_encode_and_write", started)
        for key, stage in (("encode_ms", "image_encode"), ("write_ms", "image_write")):
            if key in encoded:
                self._record_timing(stage, encoded.pop(key))
        if self._shared_service.store.sample_state(sample) == 'replaced':
            raise ObservationError('source_replaced')
        return encoded

    def _defer_preview(self, info):
        return (self.policy.get('preview_archive') == 'jpeg_at_finalize'
                and self._archive_worker is not None and info.get('_sample') is not None)

    def _shared_frame_jpeg(self, info):
        from observations.store import ObservationError
        sample = info['_sample']
        if getattr(self, '_archive_worker', None) is not None:
            encoded = self._encode_shared_archive(info)
            data = encoded.pop('jpeg')
            if 'source_rgb' in encoded:
                info['_source_rgb'] = encoded.pop('source_rgb')
                info['_archive_source'] = encoded
            return data
        try:
            return self._shared_service.sample_jpeg(sample,
                quality=int(self.policy.get('jpeg_quality') or ARCHIVE_JPEG_QUALITY),
                max_dimension=int(self.policy.get('max_dimension') or 0))
        except ObservationError as exc:
            # Frames.take already copied these exact source pixels into its
            # bounded consumer-owned frame. Pairing cameras may outlive cache
            # retention: encode that held frame, never recapture or substitute
            # another sample. A replaced source epoch still fails closed.
            if (exc.code != 'sample_evicted' or info.get('frame') is None
                    or self._shared_service.store.sample_state(sample) != 'evicted'):
                raise
            data = _whep_frame_jpeg(info['frame'], self.policy)
            if self._shared_service.store.sample_state(sample) == 'replaced':
                raise ObservationError('source_replaced')
            return data

    @cpu_scope("recording")
    def _build_whep_draft(self, cameras: dict, sequence: int = 0, *, gaps=None) -> dict:
        with self.lock:
            state = self._state
        state, state_refs, alignment, consumed = self._paired_state(cameras, state)
        bucket = int(min(item["timestamp_unix_ms"] for item in cameras.values()))
        stamp = max(int(item["timestamp_unix_ms"]) for item in cameras.values())
        images = {}
        image_bytes = {}
        encoded_sources = {}
        pixels = 0
        for cam, info in cameras.items():
            entry = {
                "timestamp_unix_ms": int(info["timestamp_unix_ms"]),
                "timestamp_source": info["timestamp_source"],
                "frame_id": info.get("frame_id") or f"whep_{cam}",
                "clock_id": info.get("clock_id", ""),
                "pts": info.get("pts"),
                "width": info.get("width"),
                "height": info.get("height"),
                "file": None,
            }
            try:
                payload = getattr(info.get('_sample'), 'payload', None)
                if (self._defer_preview(info) and isinstance(payload, dict)
                        and payload.get('h264_source') is not None):
                    # The action gate may omit this draft. Retain bounded
                    # references and only archive an admitted sample.
                    encoded_sources[cam] = info
                elif self._defer_preview(info):
                    encoded = self._encode_shared_archive(info, source_only=True)
                    info['_source_rgb'] = encoded.pop('source_rgb')
                    info['_archive_source'] = encoded
                    self._source_archive(cam, info, image_bytes, entry)
                else:
                    data = (self._shared_frame_jpeg(info)
                            if self._shared_service is not None and info.get("_sample") is not None
                            else _whep_frame_jpeg(info.get("frame"), self.policy))
                    if not data:
                        raise ValueError("jpeg_encoding_failed")
                    filename = f"camera_{cam}.jpg"
                    image_bytes[filename] = data
                    self._source_archive(cam, info, image_bytes, entry)
                    entry["file"] = filename
                    entry["byte_length"] = len(data)
                entry["pixel_source"] = (
                    "shared_frame" if self.policy.get("transport") == "platform_shared"
                    else "whep_h264")
                pixels += 1
            except Exception as exc:  # noqa: BLE001
                entry["error"] = f"{type(exc).__name__}: {exc}"
                with self.lock:
                    self._whep_pixel_failed += 1
                self._record_failure("camera_archive", entry["error"], camera=cam)
            images[f"camera_{cam}"] = entry
        meta = {
            "schema": "cerebellum-platform-sample-v1",
            "task_id": self.task_id,
            "sequence": 0,
            "timestamp_unix_ms": stamp,
            "state": _state_payload(state) if state is not None else None,
            "images": images,
            "frame_source": "whep",
            "missing_cameras": sorted(
                set(getattr(self.whep, "whep_urls", {})) - set(cameras)),
            "camera_pairing_gaps": list(gaps or []),
            "state_samples": state_refs,
            "alignment": {
                **alignment,
                "camera_clock_ids": sorted({info.get("clock_id", "")
                                             for info in cameras.values()}),
                "camera_span_ms": (stamp - bucket
                                   if len({info.get("clock_id", "")
                                           for info in cameras.values()}) == 1
                                   and all(info.get("clock_id")
                                           for info in cameras.values())
                                   else None),
            },
            "pixel_source": ("shared_frame"
                             if self.policy.get("transport") == "platform_shared"
                             else "whep_h264"),
            "recording_policy": self.policy,
        }
        clock_id = next((str(info.get("clock_id") or "")
                         for info in cameras.values() if info.get("clock_id")), "")
        return {
            "kind": "whep", "sequence": int(sequence), "bucket_ms": bucket,
            "source_timestamp_ms": stamp, "clock_id": clock_id,
            "images": image_bytes, "consumed": consumed, "pixels": pixels,
            "meta": meta, "encoded_sources": encoded_sources,
            "size_bytes": (sum(len(data) for data in image_bytes.values())
                           + sum(info['_sample'].size for info in encoded_sources.values()) + 1024),
        }

    @cpu_scope("recording")
    def _commit_draft(self, draft: dict, *, record: dict | None = None) -> bool:
        if self._is_frozen():
            return False
        sequence = int(draft.get("sequence") or 0)
        sample_dir = self.samples_root / (
            f"sample-{int(draft.get('bucket_ms') or time.time() * 1000)}-{sequence:06d}")
        self._current_dir = sample_dir
        try:
            sample_dir.mkdir(parents=True, exist_ok=True)
            for filename, data in (draft.get("images") or {}).items():
                self._archive_write(sample_dir / filename, data)
            meta = dict(draft.get("meta") or {})
            encoded_cameras = {}
            for camera, info in (draft.get("encoded_sources") or {}).items():
                entry = dict(meta["images"]["camera_" + camera])
                encoded = self._write_h264_source(
                    camera, info, sample_dir, entry, allow_dependencies=False)
                if encoded:
                    encoded_cameras[camera] = encoded
                else:
                    self._write_decoded_source(camera, info, sample_dir, entry)
                meta["images"] = {**meta["images"], "camera_" + camera: entry}
            meta["sequence"] = sequence
            meta["capture_phase"] = "paused" if self._capture_paused else "active"
            if record is not None:
                meta["action"] = {
                    "source_timestamp_ms": record.get("source_timestamp_ms"),
                    "clock_id": record.get("clock_id", ""),
                    "receipt_ms": record.get("receipt_ms"),
                    "output_ts_ms": record.get("output_ts_ms"),
                    "time_basis": record.get("time_basis"),
                    "match": record.get("match"),
                    "evidence_kind": record.get("evidence_kind"),
                    "physical": False,
                    "confirmed": bool(record.get("confirmed", True)),
                    "uncertain": bool(record.get("uncertain", False)),
                    "proof_level": record.get("proof_level"),
                    "reason": record.get("reason", ""),
                    "coverage": ("source" if record.get("source_timestamp_ms")
                                 and record.get("clock_id") else "none"),
                    "window": record.get("window"),
                }
            tmp = sample_dir / "sample.json.tmp"
            encoded_meta = json.dumps(meta, ensure_ascii=False, allow_nan=False).encode('utf-8')
            if draft.get("encoded_sources"):
                tmp.write_bytes(encoded_meta)
            else:
                self._archive_write(tmp, encoded_meta)
            if not self._publish_sample(sample_dir, tmp,
                                        pixels=int(draft.get("pixels") or 0),
                                        stream_frame=bool(draft.get("kind") == "whep")):
                import shutil
                shutil.rmtree(sample_dir, ignore_errors=True)
                return False
            self._encoded_cameras.update(encoded_cameras)
            self._capture_committed(meta)
            consumed = draft.get("consumed") or []
            if consumed and self._shared_service is not None:
                if self._archive_consumed_states(consumed):
                    if not self._is_frozen():
                        with self._archive_gate:
                            self._shared_service.store.ack_consumed(consumed)
            return True
        except Exception:
            import shutil
            shutil.rmtree(sample_dir, ignore_errors=True)
            raise

    def _submit_draft(self, draft: dict) -> bool:
        if draft.get('kind') == 'native_simulation':
            # Holds already consume zero native time. Wall action-window gates
            # would discard the true origin and falsely shift the first frame.
            return self._commit_draft(draft)
        if self.action_buffer is None or not self.action_buffer.enabled:
            return self._commit_draft(draft)
        frame = BufferedFrame(
            frame_id=(f"{self.task_id}:{draft.get('bucket_ms')}:"
                      f"{int(draft.get('sequence') or 0)}"),
            receipt_ms=int(time.time() * 1000),
            source_timestamp_ms=int(draft.get("source_timestamp_ms") or 0) or None,
            clock_id=str(draft.get("clock_id") or ""),
            payload=draft,
            size_bytes=int(draft.get("size_bytes") or 0),
        )
        self.action_buffer.add_frame(frame)
        return True

    @cpu_scope("recording")
    def _write_sample(self, sequence: int, obs, state, *, started_s: float,
                      frames_in_payload: int) -> bool:
        """把一帧观测（+ 绑定好的状态）写成一份 sample。

        两条路径共用：流式（帧来自 _ObservationStream，状态是最近一次轮询的快照）
        与逐拍 RPC（旧路径，帧与状态同一次往返）。返回 False 表示 freeze 在
        commit 之前生效——图片/tmp 只是未提交草稿，由调用方清理。"""
        if self._is_frozen():
            return False
        if self.action_buffer is not None and self.action_buffer.enabled:
            draft = self._build_rpc_draft(
                sequence, obs, state, started_s=started_s,
                frames_in_payload=frames_in_payload)
            self._submit_draft(draft)
            return True
        sample_dir = self._current_dir
        image_payload = {}
        sample_timestamp = int(obs.timestamp_unix_ms or time.time() * 1000)
        for camera in CAMERAS:
            image = getattr(obs, f"camera_{camera}", None)
            if image is None or not image.data:
                raise RuntimeError(f"camera_{camera} frame is empty")
            original_data = bytes(image.data)
            data = self._archive_image(original_data)
            if not data:
                raise RuntimeError(f"camera_{camera} returned an empty frame")
            filename = f"camera_{camera}.jpg"
            (sample_dir / filename).write_bytes(data)
            image_payload[f"camera_{camera}"] = {
                "frame_id": image.frame_id,
                "timestamp_unix_ms": int(image.timestamp_unix_ms or sample_timestamp),
                "timestamp_source": image.timestamp_source or "rpc",
                "file": filename,
                "byte_length": len(data),
                "original_byte_length": len(original_data),
            }
        meta = self._sample_meta(sequence, obs, state, started_s=started_s,
                                 frames_in_payload=frames_in_payload,
                                 image_payload=image_payload)
        meta["capture_phase"] = "paused" if self._capture_paused else "active"
        tmp = sample_dir / "sample.json.tmp"
        tmp.write_text(json.dumps(meta, ensure_ascii=False, allow_nan=False),
                       encoding="utf-8")
        # This is the only publication point for the RPC/stream path; freeze
        # either sees the committed sample or wins the lock and blocks it.
        committed = self._publish_sample(sample_dir, tmp, stream_frame=bool(frames_in_payload))
        if committed:
            self._capture_committed(meta)
        return committed

    @cpu_scope("recording")
    def _capture_one(self, sequence: int) -> bool:
        started_s = time.monotonic()
        # The two read-only calls run together so a remote camera round trip
        # does not unnecessarily add to the state round trip.
        @cpu_scope("recording")
        def timed_read(read):
            started = thread_time_ns()
            try:
                return read()
            finally:
                elapsed = thread_time_ns() - started
                with self.lock:
                    self._rpc_cpu_ns += elapsed

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            state_future = pool.submit(timed_read, self._read_state)
            obs_future = pool.submit(timed_read, self._read_obs)
            state = state_future.result()
            obs = obs_future.result()
        if state.error or obs.error:
            raise RuntimeError(state.error or obs.error)
        return self._write_sample(sequence, obs, state, started_s=started_s,
                                  frames_in_payload=0)

    def _whep_urls(self) -> dict[str, str]:
        """media_stream_base → 三路 WHEP URL（默认 live/1=front, live/0=left, live/2=right）。"""
        base = self.media_stream_base
        if not base:
            return {}
        base = base.rstrip("/")
        return {"front": f"{base}/live/1/whep", "left": f"{base}/live/0/whep",
                "right": f"{base}/live/2/whep"}

    def _read_state_binding(self):
        """Establish the exact target subscription used by recorded state refs."""
        if self._shared_service is None:
            return True
        transport=motion_client.stub_raw(self.address)
        targets=transport.arm_targets(self.timeout_s)
        keys=[self._shared_service.ensure(self.address,target,self.timeout_s)
              for target in transport._tx_targets(targets)]
        with self.lock:
            self._state_binding=(transport,targets,keys)
        return True

    def _poll_state(self) -> None:
        """流式路径下的状态轮询：按 sample_hz 读 GetState，供样本就近绑定。

        状态本身不需要 30Hz（臂的物理动作由动作轨/轨迹台账负责对齐），10–20Hz
        的快照足够让每帧样本带上「当时的状态」。
        """
        period = 1.0 / max(1.0, min(20.0, self.sample_hz))
        while not self.stop_event.is_set():
            try:
                state = self._read_state()
                if not getattr(state, "error", ""):
                    with self.lock:
                        self._state = state
                    self._read_state_binding()
                else:
                    # Application-level GetState error: keep the real backend
                    # text so startup reporting does not collapse it to a
                    # generic "subscription unavailable" message.
                    with self.lock:
                        self.last_error = f"state poll: {state.error}"
                    if not self._state_first_attempt.is_set():
                        self._record_failure("state_subscription", str(state.error), fatal=False)
            except Exception as exc:  # noqa: BLE001 - 状态轮询失败只记错，不停录
                with self.lock:
                    self.last_error = f"state poll: {type(exc).__name__}: {exc}"
                if not self._state_first_attempt.is_set():
                    self._record_failure(
                        "state_subscription", f"{type(exc).__name__}: {exc}", fatal=False)
            finally:
                self._state_first_attempt.set()
                self._drain_consumed_live()
            self.stop_event.wait(period)

    def _drain_consumed_live(self):
        """Persist state provenance independently of video/action selection.

        Action-wait cuts and buffered frames may never commit a video sample.
        They must not keep an entire run's state references in the bounded
        shared pool. Only acknowledged payloads are released, for this lease.
        """
        with self._archive_gate:
            if self._is_frozen() or self._shared_service is None or self._archive_lease is None:
                return
            refs = self._consumed_refs(None)
            token = self._archive_lease
        if refs and self._archive_consumed_states(refs):
            with self._archive_gate:
                if not self._is_frozen() and token is self._archive_lease:
                    self._shared_service.store.ack_consumed(refs, token=token)

    def _await_initial_state(self) -> bool:
        """Wait for the poller's first real attempt before consuming media.

        A failed first read is explicit and retried by the normal poller. A
        timeout cannot invent a state or subscription; the camera may still be
        recorded with the existing unavailable-state quality reason.
        """
        if self._shared_service is None:
            return True
        ready = self._state_first_attempt.wait(self.timeout_s)
        with self.lock:
            bound = self._state_binding is not None
            last_error = self.last_error
        if ready and not bound:
            # Preserve the real backend error text; only fall back to the
            # generic message when the poller reported nothing at all.
            self._record_failure(
                "state_subscription",
                last_error or "initial state subscription unavailable", fatal=False)
        return not ready or bound

    def _run_stream(self) -> None:
        """流式采样：每来一帧相机就落一份样本（帧率跟随相机）。

        先同步取到第一份状态再开始落帧：否则最前面几帧会因为没有状态快照而
        写出 state=null 的样本（下游时间轴按状态点对齐时会缺头）。
        """
        try:
            first_state = self._read_state()
            if not getattr(first_state, "error", ""):
                self._state = first_state
        except Exception as exc:  # noqa: BLE001 - 状态读不到就继续，帧照录
            with self.lock:
                self.last_error = f"state poll: {type(exc).__name__}: {exc}"
        state_thread = threading.Thread(
            target=self._poll_state, name=f"platform-record-state-{self.task_id}",
            daemon=True)
        state_thread.start()
        sequence = 0
        idle_since = time.monotonic()
        while not self.stop_event.is_set() and not self._is_frozen():
            changed, waiting = self._capture_phase()
            if (changed or waiting) and self.stream is not None:
                self._stream_spill.clear()
                self.stream.discard_pending()
            if waiting:
                self.stop_event.wait(0.05)
                continue
            if self._stream_spill:
                frame = self._stream_spill.pop(0)
            else:
                frame = self.stream.take(0.5) if self.stream is not None else None
            # 追赶：队列里还有积压就一次多取几帧——写盘慢于相机时靠批处理
            # 追平，而不是让队列长期堆积（旧实现每帧只取一个，收到 96 帧只
            # 落盘 72 个样本就是被单帧写盘的固定开销拖住的）。
            pending = [frame]
            while frame is not None and len(pending) < self.STREAM_BATCH:
                extra = self.stream.take(0.0) if self.stream is not None else None
                if extra is None:
                    break
                pending.append(extra)
            frame = pending.pop(0) if pending else None
            self._stream_spill.extend(pending)
            if frame is None:
                # 流断/长期无帧：连续 5s 无帧就报一次错，但仍然等（自动重连）。
                if time.monotonic() - idle_since > 5.0:
                    stats = self.stream.stats() if self.stream is not None else {}
                    with self.lock:
                        self.last_error = (stats.get("last_error")
                                           or "no camera frames for 5s")
                    idle_since = time.monotonic()
                continue
            # A frame may have been popped just as freeze won the race.  Do not
            # even create a draft directory for it.
            if self._is_frozen():
                break
            idle_since = time.monotonic()
            with self._capture_cpu(len(frame)) as allowed:
                if not allowed:
                    self._stream_spill.clear()
                    if self.stream is not None:
                        self.stream.discard_pending()
                    continue
                sequence = self._write_stream_group(sequence, frame)
                if sequence is None:
                    break
        state_thread.join(timeout=2.0)

    def _write_stream_group(self, sequence, frame):
        started = time.monotonic()
        sample_dir = self.samples_root / (
            f"sample-{int(time.time() * 1000)}-{sequence:06d}")
        self._current_dir = sample_dir
        try:
            sample_dir.mkdir(parents=True, exist_ok=False)
            obs = _frame_to_observation(frame)
            with self.lock:
                state = self._state
            committed = self._write_sample(
                sequence, obs, state, started_s=started,
                frames_in_payload=1)
            if not committed:
                # freeze linearized before this sample's commit marker;
                # remove only this aborted draft, keep committed samples.
                import shutil
                shutil.rmtree(sample_dir, ignore_errors=True)
                return None
            sequence += 1
        except Exception as exc:  # noqa: BLE001 - 坏帧只丢这一帧
            with self.lock:
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            if sample_dir.exists():
                import shutil
                shutil.rmtree(sample_dir, ignore_errors=True)
        return sequence

    def _run(self) -> None:
        if self._native_frames is not None:
            return self._run_native_simulation()
        if self.whep is not None:
            return self._run_whep()
        if self.stream is not None:
            return self._run_stream()
        period = 1.0 / max(1.0, self.sample_hz)
        sequence = 0
        next_tick = time.monotonic()
        while not self.stop_event.is_set() and not self._is_frozen():
            _, waiting = self._capture_phase()
            if waiting:
                self.stop_event.wait(0.05)
                next_tick = time.monotonic()
                continue
            started = time.monotonic()
            with self._capture_cpu(len(CAMERAS)) as allowed:
                if allowed:
                    sequence = self._write_rpc_group(sequence)
                    if sequence is None:
                        break
            next_tick += period
            wait = max(0.0, next_tick - time.monotonic())
            if wait <= 0:
                next_tick = time.monotonic()
            else:
                self.stop_event.wait(wait)
            # A slow remote request naturally lowers the actual sample rate.
            if time.monotonic() - started > period * 4:
                next_tick = time.monotonic()

    def _write_rpc_group(self, sequence):
        sample_dir = self.samples_root / (
            f"sample-{int(time.time() * 1000)}-{sequence:06d}")
        self._current_dir = sample_dir
        try:
            sample_dir.mkdir(parents=True, exist_ok=False)
            committed = self._capture_one(sequence)
            if not committed:
                import shutil
                shutil.rmtree(sample_dir, ignore_errors=True)
                return None
            sequence += 1
        except Exception as exc:  # noqa: BLE001 - a gap is recorded, not fatal
            with self.lock:
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
            # Do not leave a partial sample for the packager to mistake for
            # a real frame.
            for path in (sample_dir,):
                if path.exists():
                    import shutil
                    shutil.rmtree(path, ignore_errors=True)
            sequence += 1
        return sequence

    def _run_native_simulation(self):
        from observations.store import ObservationError
        try:
            while not self.stop_event.is_set() and not self._is_frozen():
                self._capture_phase()
                try:
                    with self._capture_cpu() as allowed:
                        draft = self._native_frames.take() if allowed else None
                        if draft is not None:
                            draft['meta'].update(task_id=self.task_id, recording_policy=self.policy)
                            self._submit_draft(draft)
                    if not allowed:
                        self.stop_event.wait(.01)
                except ObservationError as exc:
                    if exc.code not in ('stale_or_no_new_sample', 'missing_source'):
                        self._record_failure('native_capture', str(exc), fatal=False)
                        with self.lock:
                            self.errors += 1
                    self.stop_event.wait(.02)
                except Exception as exc:
                    self._record_failure('native_capture', str(exc), fatal=False)
                    with self.lock:
                        self.errors += 1
                    self.stop_event.wait(.05)
                self._drain_consumed_live()
        finally:
            self._native_frames.close()

    WHEP_WINDOW_S = 0.12
    WHEP_WINDOW_MS = 120
    # 「在用相机」判定窗：某路超过这么久没出帧就当作坏了/断了，不再等它齐套。
    WHEP_LIVE_WINDOW_S = 0.5
    # This is the recorder's admission limit, not a relaxation of the package
    # validator. Keep both views on the existing 40ms sync-skew definition.
    WHEP_SYNC_SKEW_MS = DEFAULT_SYNC_SKEW_MS
    WHEP_COHERENCE_GRACE_S = WHEP_SYNC_SKEW_MS / 1000.0

    @classmethod
    def _coherent_whep_batch(cls, slots, cameras, *, gaps=None):
        """Keep the newest mutually coherent subset; report omitted real frames.

        Selection compares timestamps only within one declared clock domain.
        Receipt-only pairing stays explicitly receipt-only; its clock identity
        is never relabeled as exposure/source synchronization.  The old 120ms
        escape window is deliberately not used for this admission decision.
        """
        candidates = [slots[camera] for camera in sorted(cameras) if camera in slots]
        clocks = {item.get("clock_id", "") for item in candidates}
        # Receipt clocks are compared only in their own declared receipt domain;
        # this never upgrades receipt pairing to source/exposure synchronization.
        # Different clock domains cannot be subtracted, so leave that batch's
        # existing explicit receipt/unverified alignment handling untouched.
        same_clock = len(clocks) == 1 and "" not in clocks
        if not same_clock or len(candidates) < 2:
            return candidates
        stamps = {item["camera"]: int(item["timestamp_unix_ms"])
                  for item in candidates}
        newest = max(stamps.values())
        # Three camera slots permit a tiny exhaustive search. Maximize camera
        # coverage first, then freshness; never sacrifice a coherent two-view
        # pair merely because a third, stale slot has a newer singleton peer.
        picked = []
        for size in range(len(candidates), 0, -1):
            groups = [group for group in itertools.combinations(candidates, size)
                      if max(stamps[item["camera"]] for item in group)
                      - min(stamps[item["camera"]] for item in group)
                      <= cls.WHEP_SYNC_SKEW_MS]
            if groups:
                picked = list(max(groups, key=lambda group: (
                    sum(stamps[item["camera"]] for item in group),
                    min(stamps[item["camera"]] for item in group))))
                break
        if gaps is not None:
            kept = {item["camera"] for item in picked}
            for item in candidates:
                if item["camera"] not in kept:
                    gaps.append({
                        "camera": item["camera"],
                        "reason": ("receipt_clock_skew_exceeded"
                                   if clocks == {"platform.receipt"}
                                   else "source_clock_skew_exceeded"),
                        "timestamp_unix_ms": int(item["timestamp_unix_ms"]),
                        "threshold_ms": cls.WHEP_SYNC_SKEW_MS,
                        "span_ms": newest - int(item["timestamp_unix_ms"]),
                    })
        return picked

    def _run_whep(self) -> None:
        """共享媒体采样：每份 sample 使用各路的新帧，保留接入层的时间来源。

        帧像素由 H.264 流承载（回放直接用视频）；平台落**对齐索引 + 归档
        JPEG**：timestamp_unix_ms（绝对）/ camera / pts / 分辨率 + 最近一次
        状态快照。

        合批规则（2026-10-26 现场修）：每路各自一个"待配对槽"，
        - **新鲜度**：这一路的新帧比上次落盘的那帧晚（一帧只用一次，不重复）；
        - 在用各路都新鲜 → 立刻落一份（三路 30Hz 时就是 30Hz，且每帧一一对应）；
        - 死等超过 WHEP_WINDOW_S / 帧间跨度超过 WHEP_WINDOW_MS → 先落，缺的路
          如实缺（不拿旧帧顶替，避免"三视角时间对不上"）。
        为什么不用"三路齐套"硬判据：掉一路时会退化成等 120ms 窗口，整包帧率
        从 30Hz 掉到 7Hz（实测现场症状）；为什么仍要窗口：单路偶发慢一帧时
        不能无限等，宁可这一拍少一路，也不让时间轴停住。
        """
        state_thread = threading.Thread(
            target=self._poll_state, name=f"platform-record-state-{self.task_id}",
            daemon=True)
        state_thread.start()
        # Wait for the first real read/binding attempt; only later state
        # updates are asynchronous, so early frames cannot race initialization.
        self._await_initial_state()
        if self._is_frozen():
            state_thread.join(timeout=2.0)
            return
        sequence = 0
        cohorts: list[dict] = []
        consumed: set[str] = set()
        ready_cameras = set(getattr(self.whep, "ready", ()) or ())
        last_seen: dict[str, float] = {camera: time.monotonic() for camera in ready_cameras}
        last_frame_at = time.monotonic()
        stalled = False

        def retire(candidates):
            nonlocal sequence
            if not candidates:
                return
            gaps = []
            picked = self._coherent_whep_batch(candidates, candidates, gaps=gaps)
            if picked:
                wait_for_budget = self.policy.get('preview_archive') == 'jpeg_at_finalize'
                with self._capture_cpu(len(picked), wait=wait_for_budget) as allowed:
                    if allowed:
                        sequence = self._flush_whep_batch(sequence, picked, gaps=gaps)
            for item in candidates.values():
                consumed.add(item.get("frame_id") or
                             f"{item['camera']}:{item['timestamp_unix_ms']}")

        def drain(now, *, final=False):
            live = {camera for camera, seen in last_seen.items()
                    if now - seen <= self.WHEP_LIVE_WINDOW_S}
            if self._sparse_pause and self._capture_paused:
                # All cameras went quiet from this consumer's point of view
                # while we deliberately discarded frames between keyframes.
                # Allow the usual bounded pairing window before calling a
                # camera missing, even when its first peer arrived earlier.
                live.update(getattr(self.whep, "whep_urls", {}) or {})
            while cohorts:
                cohort = cohorts[0]
                frames = dict(cohort["frames"])
                complete = bool(live and live <= set(cohort["frames"]))
                if complete:
                    complete = len(self._coherent_whep_batch(
                        cohort["frames"], cohort["frames"])) == len(cohort["frames"])
                merged = False
                if (final or not complete) and len(cohorts) > 1:
                    following = cohorts[1]["frames"]
                    if (not set(cohort["frames"]) & set(following)
                            and len({item.get("clock_id") or ""
                                     for item in [*cohort["frames"].values(),
                                                  *following.values()]}) == 1):
                        combined = {**frames, **following}
                        picked = self._coherent_whep_batch(combined, combined)
                        coherent = len(picked) == len(combined)
                        # Retire an expired singleton as a gap of the newer
                        # coherent pair. Preserve standalone frames and other
                        # cohorts that can still supply their own sample.
                        stale_singleton = (
                            len(frames) == 1 and len(following) >= 2
                            and {item["camera"] for item in picked} == set(following)
                            and max(item["timestamp_unix_ms"] for item in frames.values())
                            < min(item["timestamp_unix_ms"] for item in following.values())
                        )
                        if coherent or stale_singleton:
                            frames = combined
                            merged = True
                if complete or final or now - cohort["since"] >= self.WHEP_WINDOW_S:
                    retire(frames)
                    if merged:
                        cohorts.pop(1)
                    cohorts.pop(0)
                    continue
                break

        while not self.stop_event.is_set() and not self._is_frozen():
            changed, waiting = self._capture_phase()
            if changed:
                self._encoded_cameras.clear()
                cohorts.clear()
                last_seen = {camera: time.monotonic() for camera in ready_cameras}
            if (changed or waiting) and self.whep is not None and hasattr(self.whep, "discard_pending"):
                discarded = self.whep.discard_pending()
                with self.lock:
                    self._phase_counts["paused", "frames_discarded"] += discarded
            if waiting:
                cohorts.clear()
                self.stop_event.wait(0.05)
                continue
            frame = (self.whep.take(0.02, materialize=False) if self._archive_worker is not None
                     else self.whep.take(0.02)) if self.whep is not None else None
            if self._is_frozen():
                break
            now = time.monotonic()
            if frame is not None:
                sample = frame.get("_sample")
                received = getattr(sample, "received_mono", now)
                if received < self._pause_boundary_mono:
                    continue
                phase = "paused" if self._capture_paused else "active"
                with self.lock:
                    self._phase_counts[phase, "frames_taken"] += 1
                self._timed_since("frame_queue_age", received)
                self._whep_receipts.append({
                    'camera': frame['camera'], 'frame_id': frame.get('frame_id'),
                    'timestamp_unix_ms': int(frame['timestamp_unix_ms']),
                    'timestamp_source': frame.get('timestamp_source'),
                    'clock_id': frame.get('clock_id'),
                    'received_mono_s': now,
                })
                del self._whep_receipts[:-4096]
                last_frame_at = now
                camera = frame["camera"]
                if (frame.get('timestamp_source') in self._SOURCE_TIME_KINDS
                        and int(frame['timestamp_unix_ms']) < self.started_ms):
                    # Receipt arrival may be after recording admission while
                    # the source capture predates it. Exclude that old frame;
                    # never move its real source clock to the task start.
                    self._whep_source_pre_start_skipped += 1
                    last_seen[camera] = now
                    drain(now)
                    continue
                stamp = int(frame["timestamp_unix_ms"])
                stalled = False
                identity = frame.get("frame_id") or f"{camera}:{stamp}"
                if identity not in consumed:
                    target = None
                    for cohort in reversed(cohorts):
                        if camera in cohort["frames"]:
                            break
                        candidates = {**cohort["frames"], camera: frame}
                        if (len({item.get("clock_id") or ""
                                 for item in candidates.values()}) == 1
                                and len(self._coherent_whep_batch(
                                    candidates, candidates)) == len(candidates)):
                            target = cohort
                            break
                    if target is None:
                        cohorts.append({"frames": {}, "since": now})
                        target = cohorts[-1]
                    target["frames"][camera] = frame
                last_seen[camera] = now
            drain(now)
            if not cohorts and now - last_frame_at >= 5 and not stalled:
                self._record_failure("camera_stream", "no camera frames for 5s")
                stalled = True
        # Pending slots at loop exit are pre-freeze frames that never formed a
        # committed sample. Freeze closed the interval, so they stay pending.
        if cohorts and not self._is_frozen():
            drain(time.monotonic(), final=True)
        state_thread.join(timeout=2.0)

    @staticmethod
    def _state_ref(sample):
        return {"instance":sample.source.instance,"capability":sample.source.capability,
                "frame_id":sample.identity,"clock_id":sample.clock_id,
                "timestamp_unix_ns":sample.timestamp_ns,
                "timestamp_source":sample.timestamp_source}

    @cpu_scope("recording")
    def _archive_consumed_states(self,consumed, *, wait_s=None):
        """Append exact consumed state payloads to ``consumed_states.jsonl``.

        Identity alone is not provenance: the original protobuf bytes and their
        hash are persisted so a validator can prove the values, not just the
        frame id. Returns False when a pending payload was not written, keeping
        the ref unacknowledged for retry.

        The short state lock is never held across file IO.  A separate IO lock
        serializes sidecar writers; ``wait_s`` lets teardown probe it without
        blocking indefinitely behind a stuck writer.
        """
        if not consumed:
            return True
        if wait_s is None:
            acquired = self._archive_io_lock.acquire()
        else:
            acquired = self._archive_io_lock.acquire(timeout=max(0.0, wait_s))
        if not acquired:
            self._record_failure(
                "consumed_state_archive",
                "archive sidecar is busy; retained refs not flushed")
            return False
        try:
            import base64
            entries=[]
            with self.lock:
                already=set(self._consumed_states_written)
            for ref in consumed:
                if ref.identity in already:
                    continue
                if not ref.payload:
                    self._record_failure("consumed_state_archive",
                                         f"missing payload for {ref.identity}")
                    return False
                entries.append({
                    "schema":"cerebellum-consumed-state-v1",
                    "frame_id":ref.identity,
                    "instance":ref.source.instance,
                    "capability":ref.source.capability,
                    "clock_id":ref.clock_id,
                    "timestamp_unix_ns":ref.timestamp_ns,
                    "timestamp_source":ref.timestamp_source,
                    "payload_bytes":len(ref.payload),
                    "payload_sha256":hashlib.sha256(ref.payload).hexdigest(),
                    "payload_b64":base64.b64encode(ref.payload).decode('ascii'),
                })
            if not entries:
                return True
            path=self.package_dir/"consumed_states.jsonl"
            try:
                with open(path,"a",encoding="utf-8") as handle:
                    for entry in entries:
                        handle.write(json.dumps(entry,ensure_ascii=False,allow_nan=False)+"\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                self._record_failure("consumed_state_archive",
                                     f"{type(exc).__name__}: {exc}")
                return False
            with self.lock:
                self._consumed_states_written.update(
                    entry["frame_id"] for entry in entries)
            return True
        finally:
            self._archive_io_lock.release()

    def _consumed_refs(self,keys):
        if self._shared_service is None:
            return ()
        try:
            return self._shared_service.store.consumed_refs(
                None, since_mono=self._consumed_since, connection=self.address,
                token=self._archive_lease)
        except Exception as exc:  # noqa: BLE001 - archive still keeps paired refs
            with self.lock:
                self.last_error=f"consumed refs: {type(exc).__name__}: {exc}"
            return ()

    def _flush_archive_consumed(self, *, wait_s=None) -> bool:
        """Persist the immutable refs retained at freeze, exactly once.

        After freeze this method never queries the store: the sealed snapshot is
        the only input, so a new task that acquired the same-device active lease
        cannot have its selections read or acknowledged by this recorder.  A
        stopped writer gets a blocking sidecar write; a stuck writer only gets a
        bounded probe so teardown remains bounded while provenance is retained.
        """
        if self._shared_service is None or self._archive_lease is None:
            return True
        if self._consumed_snapshot_taken:
            with self._archive_gate:
                refs=tuple(self._sealed_consumed_refs)
        else:
            # finish() always freezes first; this is only a defensive fallback
            # for a caller that invokes the flush directly.
            with self._archive_gate:
                try:
                    refs=tuple(self._shared_service.store.consumed_refs(
                        None,since_mono=self._consumed_since,
                        connection=self.address,token=self._archive_lease))
                except Exception as exc:  # noqa: BLE001 - explicit stop failure
                    self._record_failure(
                        "consumed_state_archive",
                        f"pending refs: {type(exc).__name__}: {exc}")
                    return False
        if not refs:
            return True
        if wait_s is None:
            ok=self._archive_consumed_states(refs)
        else:
            try:
                ok=self._archive_consumed_states(refs, wait_s=wait_s)
            except TypeError:
                # Compatibility with an injected/legacy two-argument writer
                # (kept for the existing stop/flush failure probes).
                ok=self._archive_consumed_states(refs)
        if not ok:
            self._record_failure("consumed_state_archive",
                                 f"{len(refs)} consumed state refs not archived")
            return False
        with self._archive_gate:
            try:
                self._shared_service.store.ack_consumed(refs)
            except Exception as exc:  # noqa: BLE001 - sealed ack is a no-op
                self._record_failure(
                    "consumed_state_archive",
                    f"ack: {type(exc).__name__}: {exc}")
                return False
        return True

    def _release_archive_lease(self) -> None:
        """Release this recorder's store lease, even when start/stop failed.

        The token is cleared under a lock so concurrent finish()/rollback
        callers can never release the same lease twice.
        """
        with self._lease_lock:
            service=self._shared_service
            token=self._archive_lease
            self._archive_lease=None
        if service is None or token is None:
            return
        try:
            service.store.release_archive_lease(self.address,token)
        except Exception as exc:  # noqa: BLE001 - stop must not mask result
            self._record_failure("archive_lease_release",
                                 f"{type(exc).__name__}: {exc}")

    def _paired_state(self,cameras,state):
        with self.lock: binding=self._state_binding
        if self._shared_service is None:
            return state,[],{"quality":"unverified","reason":"latest_polled_state_not_synchronized"},[]
        if binding is None:
            return None,[],{"quality":"unavailable","reason":"state_subscription_not_ready"},[]
        try:
            from cerebellum_robot.rap_protocol import rap_pb2 as pb
            transport,targets,keys=binding
            anchors=[info['_sample'] for info in cameras.values()]
            # Only store memory operations are serialized with freeze's lease
            # seal.  Once frozen, this writer must not select any state for the
            # new generation that may now hold the same-device active lease.
            with self._archive_gate:
                if self._is_frozen():
                    return None,[],{"quality":"unavailable",
                                    "reason":"recording_frozen"},[]
                try:
                    samples,alignment=self._shared_service.store.align_history(
                        anchors,keys,archive_lease=self._archive_lease)
                except Exception as exc:  # noqa: BLE001 - consumed payloads survive
                    consumed=list(self._consumed_refs(keys))
                    alignment = getattr(exc, 'alignment', None) or {}
                    return None, [], {**alignment, "quality": "unavailable",
                                      "reason": str(exc)}, consumed
                # ``state_samples`` stays the exact paired metadata (what the sample
                # values came from). Model selections that align_history did not pick
                # are archived separately with their original payload bytes; never
                # add identity-only refs here, or a resolver would claim values that
                # were never persisted.
                consumed=list(self._consumed_refs(keys))
            frame=pb.DataFrame()
            refs=[]
            for sample in samples:
                item=pb.Sample.FromString(sample.payload)
                item.frame_id=sample.identity
                frame.samples.append(item)
                refs.append(self._state_ref(sample))
            paired=transport._robot_state(frame,targets)
            if state is not None: paired.busy=state.busy
            alignment['runtime_status']='latest_query' if state is not None else 'unavailable'
            return paired,refs,alignment,consumed
        except Exception as exc:
            return None,[],{"quality":"unavailable","reason":str(exc)},[]

    def _record_failure(self,stage,error,fatal=True,**details):
        event={"timestamp_unix_ms":int(time.time()*1000),"stage":stage,
               "error":str(error),**details}
        with self.lock:
            # fatal=True counts toward error_count, which the packager turns
            # into "partial capture retained" → manifest status=error. A state
            # subscription gap is a data-quality issue (some samples lack a
            # state binding), not a capture failure — the camera pixels are
            # still recorded and the gap is already surfaced via the sample's
            # state_subscription_not_ready quality reason. It must not flip the
            # whole package to error.
            if fatal:
                self.errors+=1
            self.last_error=f"{stage}: {error}"
            self.failures.append(event)
            del self.failures[:-64]

    @cpu_scope("recording")
    def _flush_whep_batch(self, sequence: int, batch: list[dict], *, gaps=None) -> int:
        # Freeze already closed the sample interval.  Do not create even a
        # draft directory for a frame that lost the commit race.
        if self._is_frozen():
            return sequence
        if self._sparse_pause and self._capture_paused and time.monotonic() < self._next_pause_sample:
            return sequence
        if self._render_quality is not None:
            accepted = [frame for frame in batch if self._render_quality.accepts(frame['camera'], frame)]
            self._quality_pending_frames += len(batch) - len(accepted)
            batch = accepted
        for cameras_src in ([batch] if batch else []):
            cameras = {item["camera"]: item for item in cameras_src}
            if self.action_buffer is not None and self.action_buffer.enabled:
                self._submit_draft(self._build_whep_draft(cameras, sequence, gaps=gaps))
                sequence += 1
                continue
            bucket = int(min(item["timestamp_unix_ms"] for item in cameras.values()))
            sample_dir = self.samples_root / f"sample-{bucket}-{sequence:06d}"
            self._current_dir = sample_dir
            try:
                sample_dir.mkdir(parents=True, exist_ok=True)
                with self.lock:
                    state = self._state
                started = time.monotonic()
                state,state_refs,alignment,consumed=self._paired_state(cameras,state)
                self._timed_since("state_pairing", started)
                stamp = max(int(c["timestamp_unix_ms"]) for c in cameras.values())
                images = {}
                encoded_cameras = {}
                pixels = 0
                for cam, info in cameras.items():
                    entry = {
                        "timestamp_unix_ms": int(info["timestamp_unix_ms"]),
                        "timestamp_source": info["timestamp_source"],
                        "frame_id": info.get("frame_id") or f"whep_{cam}",
                        "clock_id": info.get("clock_id", ""),
                        "pts": info.get("pts"),
                        "width": info.get("width"),
                        "height": info.get("height"),
                        "file": None,
                    }
                    # 像素落盘：H.264 解码帧 → 归档 JPEG（质量档与 gRPC 路径同一套）。
                    # 解不出来只记 failed，不拖垮整份样本（元数据/时间轴仍然成立）。
                    try:
                        filename = f"camera_{cam}.jpg"
                        encoded = (self._write_h264_source(cam, info, sample_dir, entry)
                                   if self._defer_preview(info) else None)
                        if encoded:
                            encoded_cameras[cam] = encoded
                        elif self._defer_preview(info):
                            self._write_decoded_source(cam, info, sample_dir, entry)
                        elif (self._archive_worker is not None and self._shared_service is not None
                                and info.get('_sample') is not None):
                            paths = (str(sample_dir / filename),)
                            if self._recording_mode != 'log':
                                paths += (str(sample_dir / f'source_camera_{cam}.rgb.lz4'),)
                            encoded = self._encode_shared_archive(info, archive_paths=paths)
                            if self._recording_mode != 'log':
                                info['_archive_source'] = encoded
                                self._source_archive(cam, info, {}, entry)
                            entry['byte_length'] = encoded['byte_length']
                        else:
                            data = (self._shared_frame_jpeg(info) if self._shared_service is not None
                                    and info.get('_sample') is not None else
                                    _whep_frame_jpeg(info.get("frame"), self.policy))
                            if not data: raise ValueError("jpeg_encoding_failed")
                            self._archive_write(sample_dir / filename, data)
                            source_images = {}
                            self._source_archive(cam, info, source_images, entry)
                            for source_name, source_bytes in source_images.items():
                                self._archive_write(sample_dir / source_name, source_bytes)
                            entry["byte_length"] = len(data)
                        if not entry.get("preview_deferred"):
                            entry["file"] = filename
                        entry["pixel_source"] = "shared_frame" if self.policy.get("transport")=="platform_shared" else "whep_h264"
                        pixels += 1
                    except Exception as exc:
                        entry["error"]=f"{type(exc).__name__}: {exc}"
                        with self.lock: self._whep_pixel_failed+=1
                        self._record_failure("camera_archive",entry["error"],camera=cam,
                                             sample_dir=str(sample_dir))
                    images[f"camera_{cam}"] = entry
                meta = {
                    "schema": "cerebellum-platform-sample-v1",
                    "task_id": self.task_id,
                    "sequence": sequence,
                    "timestamp_unix_ms": stamp,
                    "state": _state_payload(state) if state is not None else None,
                    "images": images,
                    "frame_source": "whep",
                    "capture_phase": "paused" if self._capture_paused else "active",
                    "missing_cameras": sorted(set(getattr(self.whep,"whep_urls",{}))-set(cameras)),
                    "camera_pairing_gaps": list(gaps or []),
                    "state_samples":state_refs,
                    "alignment": {**alignment,
                                  "camera_clock_ids":sorted({info.get("clock_id","") for info in cameras.values()}),
                                  "camera_span_ms":stamp-bucket if len({info.get("clock_id","") for info in cameras.values()})==1 and all(info.get("clock_id") for info in cameras.values()) else None},
                    # 共享 frame_id 绑定原始帧；不同归档编码的 JPEG 字节可能不同。
                    "pixel_source": "shared_frame" if self.policy.get("transport")=="platform_shared" else "whep_h264",
                    "recording_policy": self.policy,
                "quality_transition_frames_skipped": self._quality_pending_frames,
                }
                tmp = sample_dir / "sample.json.tmp"
                encoded_meta = json.dumps(meta, ensure_ascii=False, allow_nan=False).encode('utf-8')
                if any(item.get('source_format') in ('h264-annex-b', 'yuv420+lz4') for item in images.values()):
                    tmp.write_bytes(encoded_meta)
                else:
                    self._archive_write(tmp, encoded_meta)
                if not self._publish_sample(
                        sample_dir, tmp, pixels=pixels):
                    # Freeze won the race after the draft images were written.
                    # This is not a failure and not a committed frame; drop
                    # only the aborted draft, leaving older committed samples
                    # and genuine write-failure evidence untouched.
                    import shutil
                    shutil.rmtree(sample_dir, ignore_errors=True)
                    return sequence
                self._encoded_cameras.update(encoded_cameras)
                self._capture_committed(meta)
                # Only release consumed refs after the sample index is committed
                # AND their exact payload is in the sidecar; any failure keeps
                # them for retry instead of falsely claiming recorded values.
                # After freeze the sealed flush owns them, so this writer never
                # touches/store memory for the new generation.
                if consumed and self._shared_service is not None:
                    if self._archive_consumed_states(consumed):
                        if not self._is_frozen():
                            with self._archive_gate:
                                self._shared_service.store.ack_consumed(consumed)
                sequence += 1
            except Exception as exc:  # noqa: BLE001
                self._record_failure("sample_archive",f"{type(exc).__name__}: {exc}",
                                     sample_dir=str(sample_dir))
                # Preserve any files already written and never reuse their sequence.
                sequence += 1
        return sequence

    def _note_cadence(self) -> None:
        """一条样本落盘后的节拍记账（只统计成功样本，丢帧不计入间隔）。

        间隔取样本自己的时间戳（与 mp4 铺放用的是同一个钟），往返耗时取本线程
        墙钟。两串都截尾保留，长期 run 不会无限增长。"""
        now_ms = int(time.time() * 1000)
        if not self._first_ms:
            self._first_ms = now_ms
        elif self._previous_ms:
            self._gaps.append(max(0, now_ms - self._previous_ms))
            if len(self._gaps) > 4000:
                del self._gaps[:2000]
        self._previous_ms = now_ms
        self._last_ms = now_ms

    def _recompute_cadence(self) -> None:
        span_ms = self._last_ms - self._first_ms
        count = self.samples
        if span_ms > 0 and count > 1:
            self._actual_hz = round((count - 1) * 1000.0 / span_ms, 2)
        if self._gaps:
            ordered = sorted(self._gaps)
            self._gap_median_ms = ordered[len(ordered) // 2]
            self._gap_p95_ms = ordered[min(len(ordered) - 1,
                                           int(len(ordered) * 0.95))]
            self._gap_max_ms = ordered[-1]
        if self._roundtrips:
            ordered = sorted(self._roundtrips)
            self._roundtrip_median_ms = ordered[len(ordered) // 2]
            self._roundtrip_max_ms = ordered[-1]

    def stop(self) -> dict:
        """Blocking compatibility entry point; same work as ``finish()``.

        Freeze is the fast path used by the run finalizer.  Direct callers
        (tests, legacy call sites, start-failure rollback) still get the full
        bounded teardown here.
        """
        return self.finish()

    def _stop(self) -> dict:
        return self.finish()

    def _archive_image(self, data: bytes) -> bytes:
        """Apply the archive quality cap without changing local transport."""
        max_dimension = int(self.policy.get("max_dimension") or 0)
        if not max_dimension:
            return data
        try:
            from PIL import Image
            image = Image.open(BytesIO(data))
            if max(image.size) <= max_dimension:
                return data
            image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
            output = BytesIO()
            image.convert("RGB").save(
                output, format="JPEG", quality=int(self.policy["jpeg_quality"]),
                optimize=False)
            return output.getvalue()
        except Exception:  # noqa: BLE001 - keep the original adapter JPEG
            return data

    def metadata(self) -> dict:
        # Copy only in-memory state under the short lock.  Stream stats and any
        # other foreign object are queried after releasing it, so metadata (and
        # therefore freeze) cannot be delayed by a blocked writer/IO lock.
        with self.lock:
            self._recompute_cadence()
            duration_by_phase = collections.Counter()
            phase = "active"
            previous = (self._capture_ready_unix_ns // 1_000_000
                        if self._capture_ready_unix_ns else self.started_ms)
            stop_ms = self._freeze_ms or int(time.time() * 1000)
            for transition in self._phase_events:
                boundary = transition["timestamp_unix_ms"]
                duration_by_phase[phase] += max(0, boundary - previous)
                previous, phase = boundary, transition["phase"]
            duration_by_phase[phase] += max(0, stop_ms - previous)
            phases = {}
            for phase in ("active", "paused"):
                counts = {field: count for (name, field), count in self._phase_counts.items()
                          if name == phase}
                timings = {}
                for (name, stage), values in self._timings.items():
                    if name == phase and values:
                        ordered = sorted(values)
                        timings[stage] = {
                            "measured": len(ordered),
                            "p50": round(ordered[len(ordered) // 2], 3),
                            "p95": round(ordered[int((len(ordered) - 1) * .95)], 3),
                        }
                duration = duration_by_phase[phase]
                groups = counts.get("samples", 0)
                cpu_ns = counts.pop("capture_cpu_ns", 0)
                phases[phase] = {
                    **counts, "duration_ms": duration,
                    "capture_cpu_ms": round(cpu_ns / 1_000_000, 2),
                    "capture_cpu_percent_of_one_core": round(cpu_ns / duration / 10_000, 2) if duration else 0,
                    "groups_hz": round(1000 * groups / duration, 2) if duration else 0,
                    "camera_complete_ratio": round(counts.get("camera_groups_complete", 0) / groups, 3) if groups else None,
                    "state_pair_ratio": round(counts.get("state_groups_paired", 0) / groups, 3) if groups else None,
                    "stage_ms": timings,
                    "state_alignment_gaps": {reason: count for (name, reason), count in
                                             self._alignment_gaps.items() if name == phase},
                }
            result = {
                "backend": "platform_rpc",
                "schema": "cerebellum-platform-recording-v1",
                "task_id": self.task_id,
                "motion_addr": self.address,
                "sample_hz_target": self.sample_hz,
                "recording_policy": self.policy,
                "capture_phases": phases,
                "capture_phase_events": list(self._phase_events),
                "archive_worker": self._archive_worker.status() if self._archive_worker else None,
                "capture_ready_unix_ns": self._capture_ready_unix_ns,
                "sample_count": self.samples,
                "data_integrity": {"missing_camera_groups": self._missing_camera_groups,
                                   "missing_state_groups": self._missing_state_groups},
                "error_count": self.errors,
                "last_error": self.last_error or (
                    f"{self.failures[-1]['stage']}: {self.failures[-1]['error']}" if self.failures else ""),
                "failures": [dict(event) for event in self.failures],
                "last_failure": dict(self.failures[-1]) if self.failures else None,
                "started_at_unix_ms": self.started_ms,
                "ended_at_unix_ms": self.ended_ms,
                # Fast-freeze timestamp is independent from the teardown time.
                # A package importer can always tell when capture was closed,
                # even if finish/collect happened seconds later.
                "freeze_ms": self._freeze_ms,
                "frozen": self._frozen,
                "admitted_sample_count": len(self._freeze_admitted or ()),
                "sample_root": str(self.samples_root),
                # 实测节拍（见 __init__ 注记）：实际hz = (样本数−1)/首末样本跨度；
                # gap_* 是相邻样本时间戳间隔；roundtrip_* 是每轮读 RPC 的墙钟。
                # 目标 30Hz 而实际 12Hz 时，视频仍是实时，只是比相机流稀疏。
                "actual_hz": self._actual_hz,
                "sample_gap_ms": {
                    "median": self._gap_median_ms,
                    "p95": self._gap_p95_ms,
                    "max": self._gap_max_ms,
                },
                "read_roundtrip_ms": {
                    "median": self._roundtrip_median_ms,
                    "max": self._roundtrip_max_ms,
                },
                **({"action_capture": self._action_report}
                   if self._action_report else
                   {"action_capture": self.action_buffer.report(
                       ended_ms=self.ended_ms)}
                   if self.action_buffer is not None else {}),
                # WHEP 像素落盘：写成功的相机帧 / 解码压缩失败的帧。
                **({"whep_pixels": {"written": self._whep_pixels,
                                    "failed": self._whep_pixel_failed},
                    "whep_receipt_file": 'whep_receipts.jsonl',
                    "whep_receipt_count": len(self._whep_receipts),
                    "source_pre_start_skipped": self._whep_source_pre_start_skipped}
                   if self.whep is not None else {}),
            }
            stream = self.stream
            whep = self.whep
        # 流式采样（transport=rap_obs_stream）：相机推送统计。
        if stream is not None:
            try:
                result["observation_stream"] = stream.stats()
            except Exception as exc:  # noqa: BLE001 - metadata must stay readable
                result["observation_stream_error"] = (
                    f"{type(exc).__name__}: {exc}")
        if whep is not None:
            try:
                result["whep_streams"] = whep.stats()
            except Exception as exc:  # noqa: BLE001 - metadata must stay readable
                result["whep_streams_error"] = f"{type(exc).__name__}: {exc}"
        integrity = result['data_integrity']
        integrity['consumer_dropped_frames'] = int((result.get('whep_streams') or {}).get('dropped') or 0)
        integrity['status'] = ('incomplete' if self.errors or any(integrity.values()) else 'no_reported_gaps')
        # This is measured completeness only; receipt pairing is never promoted
        # to sensor exposure synchronization or to a fixed native frame rate.
        return result
