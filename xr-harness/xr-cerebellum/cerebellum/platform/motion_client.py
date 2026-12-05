"""motion 服务的共享 gRPC 客户端(进程级常驻 channel)。

为什么要有这个模块(2026-08 审计结论):
- 同一个 motion 服务此前有 5 处 channel-per-call 调用点(memory_lane.grab_snapshot /
  memory_lane._fetch_robot_state / server._stub 等),每次 `grpc.insecure_channel()`
  新建连接、用完即弃。仓库自己已在接管回放轴上实测记录过该反模式的故障形态:
  「重复建连最终拖垮发送方,并让 motion 侧 300ms 看门狗把长 hold 误判为 neutral」
  (见 server.py 常驻通道注释)。
- 观察者采集是 10Hz 热路径:每帧多付 ~2ms 握手 + 客户端数百个 TIME_WAIT 稳态。
  常驻通道把建连成本摊到进程生命周期,gRPC channel 自带断线重连。

设计约束:
- 【不做超时打包】各调用点超时粒度差异极大(0.25s 控制流 ~ 45s 长操作),
  timeout 一律由调用方显式传入,避免"一刀切"超时改变既有行为。
- 【线程安全】ThreadingHTTPServer 多线程并发调用:懒初始化/重建用锁保护;
  RPC 调用本身不持锁(gRPC stub 线程安全,持锁会把所有调用串行化)。
- 【按地址缓存】watcher 进程与平台进程传入的 address 理论上可变,以地址为
  key 缓存 channel;单地址部署下就是一条常驻连接。
- 【重试只给幂等读】连接级错误(UNAVAILABLE)对 GetObs/GetState/Health 这类
  幂等读可以安全重试一次;写操作(StartTeleoperation 等)由调用方自行决定,
  本模块不默认重试,防止非幂等操作重复执行。
"""

from __future__ import annotations

import threading

# 平台侧 RPC 打点（2026-09-14 系统监视 v1.5）：stub() 返回值是透明计时包装。
import metrics_rpc
from metrics_rpc import StatsStub


def _load_motion_protos():
    """Load only the installed, hardware-independent System0 SDK contract."""
    import grpc
    from cerebellum_robot.rap_transport import RapTransport
    return grpc, RapTransport


DEFAULT_ADDRESS = "127.0.0.1:50055"

# ── 进程级 channel 缓存 ────────────────────────────────────────────────
# {address: (channel, stub)};懒加载 + 失败重建,所有访问都在 _lock 内。
_lock = threading.Lock()
_channels: dict[str, tuple] = {}


def stub(address: str | None = None):
    """返回 address 对应的常驻 stub(懒加载,线程安全)。

    调用方拿到 stub 后自行带 timeout 调用 RPC;连接由 gRPC 自动维护。
    连接级失败后想强制重建时调 reset(address)。
    2026-09-14:返回值改为 StatsStub 透明计时包装(metrics_rpc.REGISTRY)——
    平台侧 RPC 频率/延迟全部由这里一出口打点,调用方无任何感知(属性/
    方法签名/流式语义全透传);裸 stub 需要时走 stub_raw。"""
    grpc, RapTransport = _load_motion_protos()
    addr = address or DEFAULT_ADDRESS
    with _lock:
        entry = _channels.get(addr)
        if entry is None:
            channel = grpc.insecure_channel(addr)
            raw = RapTransport(channel, address=addr)
            entry = (channel, raw, StatsStub(raw, metrics_rpc.REGISTRY))
            _channels[addr] = entry
        return entry[2]


def stub_raw(address: str | None = None):
    """未经打点包装的裸 stub（指标面自身/需要 absolute 零开销的特殊路径用）。"""
    grpc, RapTransport = _load_motion_protos()
    addr = address or DEFAULT_ADDRESS
    with _lock:
        entry = _channels.get(addr)
        if entry is None:
            channel = grpc.insecure_channel(addr)
            raw = RapTransport(channel, address=addr)
            entry = (channel, raw, StatsStub(raw, metrics_rpc.REGISTRY))
            _channels[addr] = entry
        return entry[1]


def call(method_name: str, request, timeout: float, *, retry_once: bool = False,
         retry_deadline: bool = False, address: str | None = None):
    """在常驻通道上发起一次 RPC。

    retry_once=True 仅建议幂等读使用:捕获 UNAVAILABLE(连接级错误)时 reset
    通道并重试一次。``retry_deadline`` 允许把 DEADLINE_EXCEEDED 也视为
    可恢复的连接/启动抖动；仅用于有幂等语义的初始化或读请求，普通写操作
    默认仍不重试，避免未知结果导致重复动作。
    """
    grpc, _ = _load_motion_protos()
    target = stub(address)
    try:
        return getattr(target, method_name)(request, timeout=timeout)
    except grpc.RpcError as exc:
        code = _code(exc, grpc)
        retryable = code == grpc.StatusCode.UNAVAILABLE or (
            retry_deadline and code == grpc.StatusCode.DEADLINE_EXCEEDED)
        if not retry_once or not retryable:
            raise
        # 连接级失败:丢弃旧通道,重建后重试一次
        reset(address)
        target = stub(address)
        return getattr(target, method_name)(request, timeout=timeout)


def reset(address: str | None = None):
    """关闭并丢弃 address 的常驻通道(下次 stub() 时重建)。

    用途:调用方捕获到 gRPC 异常后怀疑通道状态损坏时的逃生口;
    也供测试在用例间隔离连接状态。
    """
    grpc, _ = _load_motion_protos()
    addr = address or DEFAULT_ADDRESS
    with _lock:
        entry = _channels.pop(addr, None)
    if entry is not None:
        try:
            close=getattr(entry[1],'close',None)
            if close is not None: close()
            entry[0].close()
        except Exception:
            pass  # 关闭失败只能泄漏到 GC;不让逃生口自身抛错


def _code(exc, grpc):
    """取 RpcError 的状态码;非标准异常对象时返回 None(按"不可重试"处理)。"""
    return getattr(exc, "code", lambda: None)()
