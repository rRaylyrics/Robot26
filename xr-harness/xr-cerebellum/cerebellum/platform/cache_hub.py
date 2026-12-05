"""统一缓存池读面（2026-11-01）：单一 ingest + 多消费者读。

## 职责

此模块保留页面和 Agent 的状态/输入/历史查询读面；底层设备采集由共享观测
服务持有。这里按 5Hz 聚合已有消费者结果，平台墙钟仅标识聚合时刻，不把不同
设备源时钟声明为硬件同步。提供三种读法：

* ``snapshot()``   瘦当前值 + revision + etag（UI/Agent；带 If-None-Match → 304）
* ``window()``     时间窗（state/inputs 采样 + 视频帧），回看/标注/预录用
* ``snapshot_metadata()`` 共享元数据及 ETag（SSE 仅通知内容变化）

## 数据来源（不新增 RAP 订阅）

| 流 | 来源 | 说明 |
|---|---|---|
| status | ``status._snapshot()``（进程内） | 任务/忙闲/cycle/指令，5Hz 本地快照 |
| inputs | ``system0_inputs`` 推送订阅池 | 主端 state 20Hz；这里 5Hz 采样并去掉能力清单 |
| video | ``h264_ring``（共享观测的编码历史） | 窗口帧按需解码；bag 导出带每个镜头的 JPEG |

时间轴统一用平台墙钟（``time.time()`` 毫秒），另存 ``t_mono_ms`` 供内部对齐；
视频帧保留接入层给出的时间来源与时钟；当前 WHEP 为平台接收时间，
RAP 可保留设备源时间。bag 的 manifest 保留原始 ``source`` 字段。
"""
from __future__ import annotations

from cpu_accounting import cpu_scope

import hashlib
import io
import json
import threading
import time
import zipfile

SAMPLE_HZ = 5.0
WINDOW_S = 300.0
MAX_ITEMS = int(WINDOW_S * SAMPLE_HZ) + 120
BAG_MAX_SECONDS = 120.0

_lock = threading.Lock()
_cond = threading.Condition(_lock)
_started = False
_revision = 0
_metadata_lock = threading.Lock()
_metadata_cache: dict | None = None
_status_ring: "Ring" = None  # type: ignore[assignment]
_inputs_ring: "Ring" = None  # type: ignore[assignment]
_robot_ring: "Ring" = None   # type: ignore[assignment]
_robot_tick = 0
ROBOT_SAMPLE_EVERY = 3     # 5Hz 采样里每 3 拍取一次机器人状态（~1.7Hz，共享 RPC）


def _srv():
    import sys

    return sys.modules["server"]


class Ring:
    """带统一时间轴的环形缓存（线程安全）。"""

    def __init__(self, name: str, *, window_s: float = WINDOW_S,
                 max_items: int = MAX_ITEMS) -> None:
        self.name = name
        self.window_s = float(window_s)
        self.max_items = int(max_items)
        self.items: list[dict] = []
        self.seq = 0
        self.lock = threading.Lock()

    def push(self, payload, *, t_wall_ms: int | None = None) -> int:
        now_wall = int(t_wall_ms if t_wall_ms is not None else time.time() * 1000)
        now_mono = int(time.monotonic() * 1000)
        with self.lock:
            self.seq += 1
            self.items.append({"seq": self.seq, "t_wall_ms": now_wall,
                               "t_mono_ms": now_mono, "data": payload})
            cutoff = now_wall - int(self.window_s * 1000)
            if len(self.items) > self.max_items:
                del self.items[:len(self.items) - self.max_items]
            while self.items and self.items[0]["t_wall_ms"] < cutoff:
                self.items.pop(0)
            return self.seq

    def window(self, *, since_ms=None, until_ms=None, last_s=None) -> list[dict]:
        with self.lock:
            items = list(self.items)
        if not items:
            return []
        end = int(until_ms) if until_ms else items[-1]["t_wall_ms"]
        if since_ms:
            start = int(since_ms)
        else:
            span = float(last_s or WINDOW_S) * 1000.0
            start = end - int(span)
        return [item for item in items if start <= item["t_wall_ms"] <= end]

    def last(self) -> dict | None:
        with self.lock:
            return dict(self.items[-1]) if self.items else None

    def stats(self) -> dict:
        with self.lock:
            count = len(self.items)
            oldest = self.items[0]["t_wall_ms"] if self.items else None
            newest = self.items[-1]["t_wall_ms"] if self.items else None
            seq = self.seq
        return {"seq": seq, "items": count, "oldest_ms": oldest, "newest_ms": newest,
                "window_s": self.window_s}

    def clear(self) -> None:
        with self.lock:
            self.items.clear()


def _rings():
    global _status_ring, _inputs_ring, _robot_ring
    with _lock:
        if _status_ring is None:
            _status_ring = Ring("status")
        if _inputs_ring is None:
            _inputs_ring = Ring("inputs")
        if _robot_ring is None:
            _robot_ring = Ring("robot")
        return _status_ring, _inputs_ring, _robot_ring


STATUS_KEYS = (
    "busy", "active_task_id", "active_instruction", "active_cycles",
    "active_cycle", "active_vla_backend", "paused", "human_hold",
    "active_run_mode", "active_execution_scheme", "active_recording",
    "started_at", "state_revision", "recording_clock",
)


def _status_sample() -> dict:
    try:
        snapshot = _srv()._snapshot()
    except Exception as exc:  # noqa: BLE001 - 缓存采样不能拖垮平台
        return {"error": f"{type(exc).__name__}: {exc}"}
    return {key: snapshot.get(key) for key in STATUS_KEYS if key in snapshot}


def _inputs_sample() -> dict:
    """system0_inputs 推送池的快照：去掉能力清单（那是慢变数据，走 /system0）。"""
    try:
        pool = getattr(_srv(), "_system0_inputs", None)
        if pool is None:
            return {"inputs": []}
        snapshot = pool.snapshot()
    except Exception as exc:  # noqa: BLE001
        return {"inputs": [], "error": f"{type(exc).__name__}: {exc}"}
    items = []
    for item in snapshot.get("inputs") or []:
        thin = {key: value for key, value in item.items() if key != "capabilities"}
        items.append(thin)
    return {"inputs": items}


def _video_ring():
    try:
        import h264_ring

        from cerebellum_robot.platform_observations import local_service
        if local_service() is not None:
            from server_obs import _look_ring
            ring = _look_ring()
        else:
            ring = h264_ring.get_h264_ring()
    except Exception:  # noqa: BLE001
        return None
    try:
        stats = ring.stats()
        empty = not (stats.get("packets_total") or stats.get("frames_total")
                     or stats.get("bytes") or stats.get("cameras"))
        if empty:
            # 启动时常驻回看流可能因为 Describe 还没回来而没起（media_stream_base
            # 为空、camera_streams 也还没发现）。这里在真正要视频时补一次。
            starter = getattr(_srv(), "_start_resident_look", None)
            if callable(starter):
                starter()
    except Exception:  # noqa: BLE001
        pass
    return ring


def _robot_sample() -> dict | None:
    """共享一次 GetState（2Hz 级别）：替代每个标签页各拉一次 /state。"""
    try:
        payload = _srv()._state_payload(display=True) or {}
    except Exception as exc:  # noqa: BLE001 - 缓存采样不能拖垮平台
        return {"robot": None,
                "robot_error": f"{type(exc).__name__}: {exc}"}
    return {"robot": payload.get("robot"),
            # A failed GetState must travel with the shared sample, otherwise a
            # consumer that only sees the SSE robot event cannot distinguish
            # "recovered" from "no new data" and keeps a stale error banner.
            "robot_error": payload.get("robot_error"),
            "robot_loading": payload.get("robot_loading"),
            "snapshot": {key: payload.get(key) for key in (
                "system0", "state_revision", "paused", "busy") if key in payload}}


def _obs_sample() -> dict | None:
    try:
        stream = getattr(_srv(), "_observation_stream", None)
        if stream is None:
            return None
        return stream().stats()
    except Exception:  # noqa: BLE001
        return None


@cpu_scope("monitoring")
def _sample_once() -> None:
    global _robot_tick
    status_ring, inputs_ring, robot_ring = _rings()
    status_ring.push(_status_sample())
    inputs_ring.push(_inputs_sample())
    _robot_tick += 1
    if _robot_tick % ROBOT_SAMPLE_EVERY == 0:
        robot_ring.push(_robot_sample())
    global _revision
    with _cond:
        _revision += 1
        _cond.notify_all()


def _loop() -> None:
    interval = 1.0 / SAMPLE_HZ
    while True:
        started = time.monotonic()
        try:
            _sample_once()
        except Exception:  # noqa: BLE001 - 采样线程永不退出
            pass
        elapsed = time.monotonic() - started
        time.sleep(max(0.02, interval - elapsed))


def ensure_started() -> None:
    global _started
    with _lock:
        if _started:
            return
        _started = True
    try:
        _sample_once()  # 先同步采一拍：第一个 /cache/snapshot 就有内容
    except Exception:  # noqa: BLE001
        pass
    threading.Thread(target=_loop, name="cache-hub", daemon=True).start()


def revision() -> int:
    with _cond:
        return _revision


def _etag(payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return '"' + hashlib.sha1(raw.encode()).hexdigest()[:20] + '"'


def robot_snapshot() -> dict | None:
    """机器人状态的薄快照（SSE 单独事件用，~1.5KB）：不含 images。"""
    _status_ring, _inputs_ring, robot_ring = _rings()
    sample = robot_ring.last()
    if not sample:
        return None
    data = sample["data"] or {}
    return {"revision": sample["seq"], "t_wall_ms": sample["t_wall_ms"],
            "robot": data.get("robot"),
            "robot_error": data.get("robot_error"),
            "robot_loading": data.get("robot_loading"),
            "snapshot": data.get("snapshot")}


def _etag_view(payload: dict) -> dict:
    """ETag 只跟「慢变元数据」走：状态/机器清单/输入流状态。

    robot 位姿（2Hz 噪声）、obs 的 age_ms、video 字节统计每拍都在变，若算进
    ETag 则 304 永不命中；它们分别走 SSE 的 robot 事件与 200 全量快照更新。
    """
    inputs = payload.get("inputs") or {}
    normalized_inputs = []
    for item in inputs.get("inputs") or []:
        streams = {}
        for kind, stream in (item.get("streams") or {}).items():
            if isinstance(stream, dict):
                streams[kind] = {key: stream.get(key) for key in ("status", "error")
                                 if key in stream}
        normalized_inputs.append({"system0_id": item.get("system0_id"),
                                  "rate_hz": item.get("rate_hz"),
                                  "streams": streams})
    view = {key: payload.get(key) for key in ("status", "machines")}
    view["inputs"] = normalized_inputs
    return view


def snapshot_metadata() -> dict:
    """Share the metadata and its ETag across readers of the same sample."""
    global _metadata_cache
    ensure_started()
    with _metadata_lock:
        current = revision()
        if _metadata_cache is not None and _metadata_cache["revision"] == current:
            return _metadata_cache
        status_ring, inputs_ring, _ = _rings()
        status = status_ring.last()
        inputs = inputs_ring.last()
        try:
            machines = _srv()._system0_machines_payload().get("machines", [])
        except Exception:  # noqa: BLE001
            machines = []
        payload = {
            "revision": current,
            "status": status["data"] if status else None,
            "machines": machines,
            "inputs": inputs["data"] if inputs else {"inputs": []},
            "cursors": {"status": status["seq"] if status else 0,
                        "inputs": inputs["seq"] if inputs else 0},
        }
        payload["etag"] = _etag(_etag_view(payload))
        _metadata_cache = payload
        return payload


def timeline_stats() -> dict:
    """Read active timelines without starting the sampler."""
    with _lock:
        rings = (_status_ring, _inputs_ring, _robot_ring)
    return {ring.name: ring.stats() for ring in rings if ring is not None}


def snapshot(metadata=None) -> dict:
    """瘦当前值：UI/Agent 的单一读面（目标 <5KB，带 revision/etag）。"""
    if metadata is None:
        metadata = snapshot_metadata()
    status_ring, inputs_ring, robot_ring = _rings()
    robot = robot_ring.last()
    video = None
    ring = _video_ring()
    if ring is not None:
        try:
            video = ring.stats()
        except Exception:  # noqa: BLE001
            video = None
    return {
        **metadata,
        "ok": True,
        "t_wall_ms": int(time.time() * 1000),
        "robot": robot["data"] if robot else None,
        "obs": _obs_sample(),
        "video": video,
        "cursors": {**metadata["cursors"],
                    "robot": robot["seq"] if robot else 0},
        "streams": {"status": status_ring.stats(), "inputs": inputs_ring.stats()},
    }


def window(*, since_ms=None, until_ms=None, last_s=None, fps: float = 1.0,
           cameras=None, streams=None) -> dict:
    """统一时间窗：state/inputs 采样 + 视频帧（解码只在被选中的时刻做）。"""
    ensure_started()
    status_ring, inputs_ring, robot_ring = _rings()
    wanted = set(streams or ("status", "inputs", "video", "robot"))
    payload: dict = {"ok": True, "revision": revision(),
                     "clock": {"source": "platform_wall",
                               "video_source": "whep_abs_capture_time"}}
    status_items = status_ring.window(since_ms=since_ms, until_ms=until_ms, last_s=last_s)
    payload["since_ms"] = status_items[0]["t_wall_ms"] if status_items else None
    payload["until_ms"] = status_items[-1]["t_wall_ms"] if status_items else None
    if "status" in wanted:
        payload["status"] = status_items
    if "inputs" in wanted:
        payload["inputs"] = inputs_ring.window(since_ms=since_ms, until_ms=until_ms, last_s=last_s)
    if "robot" in wanted:
        payload["robot"] = robot_ring.window(since_ms=since_ms, until_ms=until_ms,
                                             last_s=last_s)
    if "video" in wanted:
        ring = _video_ring()
        payload["video"] = None
        if ring is not None:
            try:
                payload["video"] = ring.window(since_ms=payload["since_ms"],
                                               until_ms=payload["until_ms"],
                                               last_s=last_s, fps=fps,
                                               cameras=list(cameras) if cameras else None)
            except Exception as exc:  # noqa: BLE001
                payload["video"] = {"error": f"{type(exc).__name__}: {exc}"}
    return payload


def bag(*, seconds: float = 30.0, fps: float = 2.0, cameras=None) -> bytes:
    """导出「触发前后 N 秒」的数据包（zip）：统一时间轴 + 视频帧 + state/inputs。

    视频帧来自 h264_ring 的编码包环（最多 15 分钟），所以触发时可以把**前 30 秒**
    一起带走，不需要录制任务提前开始。解码成本只在被选中的采样点上。
    """
    ensure_started()
    span = max(1.0, min(float(seconds or 30.0), BAG_MAX_SECONDS))
    data = window(last_s=span, fps=fps, cameras=cameras)
    buff = io.BytesIO()
    with zipfile.ZipFile(buff, "w", zipfile.ZIP_DEFLATED) as archive:
        manifest = {
            "format": "xr-cache-bag/1",
            "created_unix_ms": int(time.time() * 1000),
            "span_s": span,
            "fps": fps,
            "revision": data.get("revision"),
            "clock": data.get("clock"),
            "since_ms": data.get("since_ms"),
            "until_ms": data.get("until_ms"),
            "streams": {"status": len(data.get("status") or []),
                        "inputs": len(data.get("inputs") or []),
                        "robot": len(data.get("robot") or []),
                        "video_frames": len(((data.get("video") or {}).get("frames")) or [])},
            "notes": [
                "status/inputs 为平台墙钟采样（5Hz），inputs 来源=RAP State.Read 推送订阅",
                "video 帧来自常驻 WHEP 编码包环，按目标时刻解码；原始 timestamp_source 见帧内字段",
            ],
        }
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.writestr("status.jsonl", "\n".join(
            json.dumps(item, ensure_ascii=False) for item in data.get("status") or []))
        archive.writestr("inputs.jsonl", "\n".join(
            json.dumps(item, ensure_ascii=False) for item in data.get("inputs") or []))
        video = data.get("video") or {}
        index = []
        for frame in video.get("frames") or []:
            camera = str(frame.get("stream_id") or frame.get("camera") or "camera")
            t_ms = int(frame.get("t_ms") or 0)
            data_b64 = frame.get("jpeg") or frame.get("data")
            if not data_b64:
                continue
            import base64

            try:
                raw = base64.b64decode(data_b64)
            except (ValueError, TypeError):
                continue
            name = f"video/{camera}/{t_ms}.jpg"
            archive.writestr(name, raw)
            index.append({"camera": camera, "t_ms": t_ms, "path": name,
                          "timestamp_source": frame.get("timestamp_source")})
        archive.writestr("video/index.json", json.dumps(index, ensure_ascii=False, indent=2))
    return buff.getvalue()


def reset_for_tests() -> None:
    """测试用：清空环形缓存与 revision（不动采样线程）。"""
    global _revision, _metadata_cache
    with _metadata_lock, _lock:
        _metadata_cache = None
        if _status_ring is not None:
            _status_ring.clear()
        if _inputs_ring is not None:
            _inputs_ring.clear()
        if _robot_ring is not None:
            _robot_ring.clear()
        _revision = 0
