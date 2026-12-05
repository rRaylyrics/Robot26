"""平台进程内的 RPC 指标（2026-09-14 系统监视 v1.5）。

与 motion/metrics.py 是镜像的两半：motion 侧拦截器打点的是「服务端视角」，
本模块包装 motion_client.stub() 打点的是「平台客户端视角」——同一条链路
两端各有一份频率/延迟账，差值即网络/排队成本（对现场「观测供给挨不挨饿」
有直接读数）。进程内纯内存（probe 直读，不落盘——sysmon 样本本身就是它的
落盘处）。

打点面：platform↔motion 全部 RPC（观测缓存 10Hz GetObs、录制采样 60Hz
GetState、判定/接管/遥操/回放指令……）只经 motion_client.stub() 这一个出
口（2026-08 审计时已统一），在这里包一层即全网打尽。
"""

from __future__ import annotations

import statistics
import threading
import time
from collections import deque

_LAT_RING = 240
_RATE_WINDOW_S = 120.0


class _Method:
    __slots__ = ("count", "errors", "lat", "calls")

    def __init__(self):
        self.count = 0
        self.errors = 0
        self.lat: deque[float] = deque(maxlen=_LAT_RING)
        self.calls: deque[float] = deque()


class ClientRpcMetrics:
    """平台→motion RPC 的进程级收集器（线程安全；打点 O(1)）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._methods: dict[str, _Method] = {}

    def record(self, method: str, ms: float, ok: bool) -> None:
        with self._lock:
            slot = self._methods.setdefault(method, _Method())
            slot.count += 1
            if not ok:
                slot.errors += 1
            slot.lat.append(ms)
            now = time.monotonic()
            slot.calls.append(now)
            while slot.calls and now - slot.calls[0] > _RATE_WINDOW_S:
                slot.calls.popleft()

    def snapshot(self) -> dict:
        with self._lock:
            now = time.monotonic()
            out = {}
            for method, slot in self._methods.items():
                lats = list(slot.lat)
                live = [t for t in slot.calls if now - t <= _RATE_WINDOW_S]
                out[method] = {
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
        return out


REGISTRY = ClientRpcMetrics()


class StatsStub:
    """gRPC stub 的透明计时包装：所有属性/方法透传；调用一次记一次
    （流式响应按消费完成/关闭时记一次总时长）。__getattr__ 转发保证
    不在包装列表里的新方法自动被覆盖。"""

    __slots__ = ("_inner", "_registry")

    def __init__(self, inner, registry: ClientRpcMetrics):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_registry", registry)

    def __getattr__(self, name: str):
        inner = object.__getattribute__(self, "_inner")
        attr = getattr(inner, name)
        if not callable(attr):
            return attr
        registry = object.__getattribute__(self, "_registry")

        def timed(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                result = attr(*args, **kwargs)
            except Exception:
                registry.record(name, (time.perf_counter() - t0) * 1000, ok=False)
                raise
            # 流式 RPC：返回即拿到 call 迭代器，真正的收发在消费里——
            # 包一个生成器，消费完成（或异常/被丢弃）时记一次。
            if hasattr(result, "__iter__") and not isinstance(result, (bytes, str)):
                def consume():
                    ok = True
                    try:
                        for item in result:
                            yield item
                    except Exception:
                        ok = False
                        raise
                    finally:
                        registry.record(
                            name, (time.perf_counter() - t0) * 1000, ok=ok)
                return consume()
            registry.record(name, (time.perf_counter() - t0) * 1000, ok=True)
            return result
        return timed
