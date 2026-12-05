"""motion 进程的高频链路指标收集器（2026-09-14 系统监视 v1.5）。

为什么单独成模块：motion server 是**独立的 Python 进程**（与平台 server.py 不
同进程、同一容器），平台的 sysmon 采不到它的内存——这里收集的数据周期落到
共享卷 /data/cerebellum/sysmon/motion-stats.json（tmp+rename 原子写），平台
sysmon 每拍把它并进自己的样本。零协议变更、零新端口（Health 与既有日志行
照旧），容器重启后平台即刻恢复观看。

收集什么与为什么（对应现场「主臂动了、从臂慢半拍」的排障需求）：

* **gRPC RPC 频率/延迟**（拦截器全方法打点）：平台↔motion 的每一条链路流量
  ——观测缓存 10Hz GetObs、录制采样 60Hz GetState、VLA 循环、接管/遥操指令。
  卡顿现场先看「哪个方法慢/哪个方法暴涨」。
* **位姿发布**（pose_delivery_stats 差分）：160Hz pose_cmd 实际发布速率 +
  superseded/丢弃速率——「从臂跟随慢」的直接物理证据（指令被挤掉）。
* **状态读入**（state-reader status 差分）：厂商 400Hz 状态回调（pose/joints/
  gripper/wrench）入向速率 + 回调耗时——DDS 层是否挨饿。
* **相机集线**（camera-hub 30s 台账）：四路入向帧率 + select/回调耗时/字节
  吞吐——把「源 30fps 但拾取被 GIL 压到 9fps」这类无声退化变成可见读数。
* **遥操**（Teleoperation RPC 计数）：请求频度/错误率；跟随质量由位姿发布
  指标代言。

用法（server.py 两处接线）：
    from metrics import REGISTRY, make_interceptor, start_dump_thread
    server = grpc.server(executor, interceptors=[make_interceptor(REGISTRY)], ...)
    t = start_dump_thread(REGISTRY, link_provider=..., path=...)
"""

from __future__ import annotations

import json
import os
import statistics
import threading
import time
from collections import deque

# 每方法保留近 N 次时延（p99/avg/max 在其上算；240 次 ≈ 10Hz 下 24s 窗——
# 现场排障看「最近这一段」，不是全历史平均）。
_LAT_RING = 240
# RPC 速率窗口：近 120s 计数 × 0.5 得 rate/min。
_RATE_WINDOW_S = 120.0
_DUMP_PATH_DEFAULT = "/data/cerebellum/sysmon/motion-stats.json"


class _RpcMethod:
    __slots__ = ("count", "errors", "lat", "calls")

    def __init__(self):
        self.count = 0
        self.errors = 0
        self.lat: deque[float] = deque(maxlen=_LAT_RING)
        self.calls: deque[float] = deque()  # wall-clock of each call (rate window)


class MetricsRegistry:
    """线程安全收集器。打点=O(1) append；快照=读侧聚合（p99 在 ring 上算）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._rpc: dict[str, _RpcMethod] = {}
        self._links: dict[str, dict] = {}
        self._links_updated: dict[str, float] = {}
        self.started_ms = int(time.time() * 1000)

    # ── RPC（拦截器打点）──

    def record_rpc(self, method: str, ms: float, ok: bool) -> None:
        with self._lock:
            slot = self._rpc.setdefault(method, _RpcMethod())
            slot.count += 1
            if not ok:
                slot.errors += 1
            slot.lat.append(ms)
            now = time.monotonic()
            slot.calls.append(now)
            while slot.calls and now - slot.calls[0] > _RATE_WINDOW_S:
                slot.calls.popleft()

    # ── 链路量表（产源侧差分后写进来）──

    def set_link(self, name: str, data: dict) -> None:
        with self._lock:
            self._links[name] = dict(data)
            self._links_updated[name] = time.time()

    def link_stale_s(self, name: str) -> float | None:
        """该链路量表多少秒没更新了（产源线程死了=无限大）。"""
        with self._lock:
            ts = self._links_updated.get(name)
        return time.time() - ts if ts else None

    # ── 快照（dump 线程每 1s 调一次）──

    def snapshot(self) -> dict:
        with self._lock:
            rpc = {}
            now = time.monotonic()
            for method, slot in self._rpc.items():
                lats = list(slot.lat)
                # calls deque 老化有惰性（record 时才清）——快照读侧再清一次口径。
                live = [t for t in slot.calls if now - t <= _RATE_WINDOW_S]
                rpc[method] = {
                    "count": slot.count,
                    "errors": slot.errors,
                    "rate_per_min": round(len(live) * 60.0 / _RATE_WINDOW_S, 1),
                    "avg_ms": round(statistics.fmean(lats), 1) if lats else None,
                    "p99_ms": (
                        round(sorted(lats)[min(len(lats) - 1,
                                               int(len(lats) * 0.99))], 1)
                        if lats else None),
                    "max_ms": round(max(lats), 1) if lats else None,
                }
            links = {k: dict(v) for k, v in self._links.items()}
            link_age = {k: round(time.time() - v, 1)
                        for k, v in self._links_updated.items()}
        return {
            "schema": 1,
            "updated_ms": int(time.time() * 1000),
            "started_ms": self.started_ms,
            "rpc": rpc,
            "links": links,
            "link_age_s": link_age,
        }


# module 级单例：motion 进程一份（interceptor 与 dump 线程共享）。
REGISTRY = MetricsRegistry()


def make_interceptor(registry: MetricsRegistry):
    """grpc.ServerInterceptor：全方法计时打点（unary + stream 都覆盖；
    stream 的持续时长按首包到流关闭计）。"""
    import grpc  # 延迟 import：本模块单测环境不需要 grpc

    class _MetricsInterceptor(grpc.ServerInterceptor):
        def intercept_service(self, continuation, handler_call_details):
            handler = continuation(handler_call_details)
            if handler is None:
                return None
            method = handler_call_details.method.rsplit("/", 1)[-1] or                 handler_call_details.method

            def _timed_unary(fn):
                def wrapper(request, context):
                    t0 = time.perf_counter()
                    try:
                        result = fn(request, context)
                    except Exception:
                        registry.record_rpc(
                            method, (time.perf_counter() - t0) * 1000, ok=False)
                        raise
                    registry.record_rpc(
                        method, (time.perf_counter() - t0) * 1000, ok=True)
                    return result
                return wrapper

            def _timed_stream(fn):
                def wrapper(request, context):
                    t0 = time.perf_counter()
                    ok = True
                    try:
                        for item in fn(request, context):
                            yield item
                    except Exception:
                        ok = False
                        raise
                    finally:
                        registry.record_rpc(
                            method, (time.perf_counter() - t0) * 1000, ok=ok)
                return wrapper

            if handler.unary_unary:
                return grpc.unary_unary_rpc_method_handler(
                    _timed_unary(handler.unary_unary),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer)
            if handler.unary_stream:
                return grpc.unary_stream_rpc_method_handler(
                    _timed_stream(handler.unary_stream),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer)
            if handler.stream_unary:
                return grpc.stream_unary_rpc_method_handler(
                    lambda it, ctx: _timed_unary(handler.stream_unary)(it, ctx),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer)
            if handler.stream_stream:
                return grpc.stream_stream_rpc_method_handler(
                    _timed_stream(handler.stream_stream),
                    request_deserializer=handler.request_deserializer,
                    response_serializer=handler.response_serializer)
            return handler

    return _MetricsInterceptor()


def start_dump_thread(registry: MetricsRegistry, *, link_provider=None,
                      path: str = _DUMP_PATH_DEFAULT, interval_s: float = 1.0):
    """每 interval 秒把快照原子写到共享卷的 json（tmp+replace）；
    link_provider: callable() -> dict[str, dict]（各链路量表，由 server 装配）。"""
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval_s):
            try:
                if link_provider is not None:
                    for name, data in (link_provider() or {}).items():
                        registry.set_link(name, data)
                snap = registry.snapshot()
                os.makedirs(os.path.dirname(path), exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump(snap, handle, ensure_ascii=False,
                              separators=(",", ":"))
                os.replace(tmp, path)
            except Exception as exc:  # noqa: BLE001 - 指标线程绝不能拖垮服务
                print(f"[motion-metrics] dump failed: {type(exc).__name__}: {exc}",
                      flush=True)

    thread = threading.Thread(target=loop, name="motion-metrics-dump",
                              daemon=True)
    thread.start()
    return stop
