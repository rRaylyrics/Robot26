"""XR Harness 通道层（bindings）——传输实现（transport）。

`bus.py` 只认 `Transport` 协议；本模块提供三种实现，按机器档案里的绑定形态选：

| owner/形态 | 传输 | 用途 |
|---|---|---|
| `owner: vendor` + `topic` | `Ros2TopicTransport` | 厂商 ROS2 话题（惰性订阅，缺 rclpy 时明确报不可用） |
| `owner: vendor` + `service` | `GrpcServiceTransport` | 厂商 gRPC/服务（M3 落地，现为占位） |
| `owner: internal` | `CallableTransport` | 进程内实现（mock 机型 / 我们自己算出来的通道） |
| 测试注入 | `FakeTransport` | CI 与 shadow 比对演练（无硬件、无 ROS2） |

**为什么有 FakeTransport**：D4 要求"影分身双跑 + 逐拍比对"，比对器本身必须能在
无硬件环境里被证伪（喂进已知偏差必须报警）。`FakeTransport` 就是那只假手。

纪律：本模块**不** import motion/platform/robot（L1.5 叶子包，向下依赖）。
传输实现里可以有厂商字面量？——不：连 topic 名都来自机器档案，本模块只处理
"怎么读"（订阅/等待/超时），"读什么"一律由 `bus.py` 传进来。
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence

__all__ = [
    "TransportError",
    "TransportUnavailable",
    "Transport",
    "CallableTransport",
    "FakeTransport",
    "Ros2TopicTransport",
    "GrpcServiceTransport",
    "HttpTransport",
    "build_transport",
    "msg_class_name",
]


class TransportError(RuntimeError):
    """传输层读写失败（通道有绑定但拿不到数据）。"""


class TransportUnavailable(TransportError):
    """传输依赖不可用（如缺 rclpy / 没有厂商 SDK），与环境有关、与代码无关。"""


class Transport(Protocol):
    """一个通道绑定的最小传输接口。实现必须线程安全。"""

    def read(self, timeout_s: float = 0.0) -> Any:
        """取当前值；timeout_s 内没有数据抛 TransportError/TransportUnavailable。"""

    def write(self, value: Any, timeout_s: float = 0.0) -> None:
        """下发一个值；该传输只读时抛 TransportError。"""

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        """注册推送回调，返回退订函数。"""

    def sample_time_s(self) -> float:
        """最近一拍的样本时刻（`time.monotonic()`）；实现可选，缺省按"刚读到"。"""

    def close(self) -> None:
        """释放资源；可重复调用。"""


class CallableTransport:
    """进程内实现：读/写各挂一个可调用对象（mock 机型与自算通道用）。

    - `reader()` 的返回值即通道值；抛异常按 TransportError 上抛；
    - `writer(value)` 缺省表示该通道只读（写会明确报错，不静默丢弃）；
    - `pusher` 缺省表示不支持 push（`subscribe` 只登记回调，不产生推送）。
    """

    def __init__(
        self,
        *,
        name: str,
        reader: Callable[[], Any] | None = None,
        writer: Callable[[Any], None] | None = None,
        pusher: Callable[[Callable[[Any], None]], Callable[[], None]] | None = None,
        description: str = "",
    ):
        self.name = str(name)
        self.description = str(description)
        self._reader = reader
        self._writer = writer
        self._pusher = pusher
        self._callbacks: list[Callable[[Any], None]] = []
        self._unsubscribe: Callable[[], None] | None = None
        self._lock = threading.Lock()
        self._sampled = 0.0

    def read(self, timeout_s: float = 0.0) -> Any:
        if self._reader is None:
            raise TransportUnavailable(
                f"通道传输 {self.name} 没有读实现（internal 只写通道）")
        try:
            value = self._reader()
        except TransportError:
            raise
        except Exception as exc:  # noqa: BLE001 - 统一成通道层错误，带原文
            raise TransportError(
                f"通道传输 {self.name} 读失败: {type(exc).__name__}: {exc}") from exc
        with self._lock:
            self._sampled = time.monotonic()
        return value

    def sample_time_s(self) -> float:
        with self._lock:
            return self._sampled

    def write(self, value: Any, timeout_s: float = 0.0) -> None:
        if self._writer is None:
            raise TransportError(
                f"通道传输 {self.name} 是只读的，拒绝写入（不静默丢弃）")
        try:
            self._writer(value)
        except TransportError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise TransportError(
                f"通道传输 {self.name} 写失败: {type(exc).__name__}: {exc}") from exc

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        with self._lock:
            self._callbacks.append(callback)
            if self._pusher is not None and self._unsubscribe is None:
                self._unsubscribe = self._pusher(self._emit)
        return lambda: self._remove(callback)

    def push(self, value: Any) -> None:
        """测试/内部用：手动喂一拍给所有订阅者。"""
        self._emit(value)

    def _emit(self, value: Any) -> None:
        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(value)
            except Exception:  # noqa: BLE001 - 单个订阅者坏了不拖垮通道
                pass

    def _remove(self, callback: Callable[[Any], None]) -> None:
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)
            if not self._callbacks and self._unsubscribe is not None:
                self._unsubscribe()
                self._unsubscribe = None

    def close(self) -> None:
        with self._lock:
            unsubscribe, self._unsubscribe = self._unsubscribe, None
            self._callbacks.clear()
        if unsubscribe is not None:
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001
                pass


class FakeTransport:
    """测试/演练用：显式喂值，记录写入与订阅，可注入错误。

    `template` 是"正确值"的生成器（缺省为最近一次写入值的深拷贝）——shadow 比对
    演练里用它构造"完全一致 / 差一点 / 缺字段 / NaN"四类样本。
    """

    def __init__(self, *, name: str, template: Any = None):
        self.name = str(name)
        self.writes: list[Any] = []
        self.reads = 0
        self.closed = False
        self._value = template
        self._error: Exception | None = None
        self._callbacks: list[Callable[[Any], None]] = []
        self._lock = threading.Lock()
        self._sampled = time.monotonic()
        self._sampled_override: float | None = None
        # 头戳（毫秒）：shadow 比对靠它判"是不是同一拍"。默认 0 = 不带头戳
        # （此时比对退回纯数值，与没有时刻的传输一致）。
        self._stamp_ms = 0

    def set_sample_time(self, monotonic_s: float | None) -> None:
        """把这一拍的样本时刻钉到指定时刻（`None` = 还原为喂值时刻）。

        陈旧读数的测试靠它：钉到"1 秒前"，`read(strict=True)` 必须拒绝。
        """
        with self._lock:
            self._sampled_override = None if monotonic_s is None else float(monotonic_s)

    def set_sample_stamp_ms(self, stamp_ms: int) -> None:
        """喂这一拍的头戳（测试 shadow 的同拍/skew 判定用）。"""
        with self._lock:
            self._stamp_ms = int(stamp_ms)

    def sample_stamp_ms(self) -> int:
        with self._lock:
            return int(self._stamp_ms)

    def sample_time_s(self) -> float:
        with self._lock:
            if self._sampled_override is not None:
                return self._sampled_override
            return self._sampled

    # ---- 喂值/注错 ----
    def set_value(self, value: Any) -> None:
        with self._lock:
            self._value = value
            self._sampled = time.monotonic()

    def set_error(self, error: Exception | None) -> None:
        with self._lock:
            self._error = error

    def push(self, value: Any) -> None:
        self.set_value(value)
        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            callback(value)

    # ---- Transport ----
    def read(self, timeout_s: float = 0.0) -> Any:
        with self._lock:
            self.reads += 1
            if self._error is not None:
                raise self._error
            return self._value

    def write(self, value: Any, timeout_s: float = 0.0) -> None:
        with self._lock:
            if self._error is not None:
                raise self._error
            self.writes.append(value)
            self._value = value

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        with self._lock:
            self._callbacks.append(callback)
        return lambda: self._callbacks.remove(callback) \
            if callback in self._callbacks else None

    def close(self) -> None:
        self.closed = True
        with self._lock:
            self._callbacks.clear()


class Ros2TopicTransport:
    """厂商 ROS2 话题传输：惰性建节点、可选等待就绪、按最近样本读。

    "读什么话题"由构造参数给定（来自机器档案的 `topic:`），本类不含任何字面量。
    依赖不可用（无 rclpy / 无 DDS）时抛 `TransportUnavailable`——**不是**静默返回旧值：
    D4 的 shadow 比对必须能区分"值不一样"和"根本没读到"。
    """

    def __init__(self, *, name: str, topic: str, msg_type: str | None = None,
                 max_age_s: float = 0.25, node_name: str = "xr_harness_channel_bus",
                 decoder: Callable[[Any], Any] | None = None):
        self.name = str(name)
        self.topic = str(topic)
        self.msg_type = msg_type
        self.max_age_s = float(max_age_s)
        self.node_name = str(node_name)
        # 值规范化（M1 第四片）：把厂商 wire 消息翻成规范通道值（见 decoders.py）。
        # 未给解码器时退回"机械提取"（`_ros2_message_value`）——但那不是规范形状，
        # 只作为没有 schema 的通道的兜底。
        self.decoder = decoder
        self._lock = threading.Lock()
        # (value, monotonic, seq, header_stamp_ms)：header 戳留在**传输层**，
        # 不塞进通道值——值形状由 schema 定，时刻是传输元数据（2026-09-17 真机教训）。
        self._sample: tuple[Any, float, int, int] | None = None
        self._sequence = 0
        self._callbacks: list[Callable[[Any], None]] = []
        self._node = None
        self._rclpy = None
        self._owns_context = False
        self._executor = None
        self._thread: threading.Thread | None = None
        self._subscription = None
        self._closed = False

    def _ensure_started(self) -> None:
        with self._lock:
            if self._closed:
                raise TransportError(f"通道传输 {self.name} 已关闭")
            if self._node is not None:
                return
            try:
                import rclpy  # noqa: PLC0415 - 惰性：无 ROS2 的环境要能 import 本模块
            except Exception as exc:  # noqa: BLE001
                raise TransportUnavailable(
                    f"通道传输 {self.name} 不可用：rclpy 缺失（{type(exc).__name__}: {exc}）"
                ) from exc
            try:
                self._rclpy = rclpy
                if not rclpy.ok():
                    rclpy.init(args=None)
                    self._owns_context = True
                from rclpy.executors import SingleThreadedExecutor  # noqa: PLC0415
                self._node = rclpy.create_node(self.node_name)
                self._executor = SingleThreadedExecutor()
                self._executor.add_node(self._node)
                self._subscription = self._node.create_subscription(
                    _resolve_msg_type(self.msg_type), self.topic, self._on_message, 10)
                self._thread = threading.Thread(
                    target=self._spin, name=f"bus-{self.name}", daemon=True)
                self._thread.start()
            except TransportError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise TransportUnavailable(
                    f"通道传输 {self.name} 启动失败（{self.topic}）: "
                    f"{type(exc).__name__}: {exc}") from exc

    def _spin(self) -> None:
        try:
            self._executor.spin()
        except Exception:  # noqa: BLE001 - 关闭期的正常退出
            pass

    def _on_message(self, message) -> None:
        value = self._decode(message)
        with self._lock:
            self._sequence += 1
            self._sample = (value, time.monotonic(), self._sequence,
                            _header_stamp_ms(message))
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(value)
            except Exception:  # noqa: BLE001
                pass

    def _decode(self, message) -> Any:
        """规范值优先，机械提取兜底；解码器自己坏了不许把订阅打死。"""
        if self.decoder is not None:
            try:
                return self.decoder(message)
            except Exception as exc:  # noqa: BLE001 - 记一次错，退回原始值
                if not getattr(self, "_decode_failed", False):
                    self._decode_failed = True
                    print(
                        f"[channel-bus] {self.name} 解码失败，退回原始消息 "
                        f"({type(exc).__name__}: {exc})",
                        flush=True,
                    )
        return _ros2_message_value(message)

    def read(self, timeout_s: float = 0.0) -> Any:
        self._ensure_started()
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            with self._lock:
                sample = self._sample
            if sample is not None:
                return sample[0]
            if time.monotonic() >= deadline:
                raise TransportError(
                    f"通道传输 {self.name} 暂无数据（{timeout_s:.3f}s 内无样本），"
                    f"topic={self.topic}")
            time.sleep(0.005)

    def sample_stamp_ms(self) -> int:
        """最近一拍的**消息头戳**（毫秒）；无头戳/无样本返回 0。

        头戳是"这条消息就是这条消息"的判据：两条独立订阅读到同一个头戳 ⇒ 同一帧，
        数值必须逐位相同；头戳不同 ⇒ 不是同一拍，不许拿去比数值（真机血泪：
        200Hz 上两次读天然差一拍，用 1e-6 比必然误报偏差）。
        """
        with self._lock:
            sample = self._sample
        return 0 if sample is None else int(sample[3])

    def sample_time_s(self) -> float:
        """最近一拍的接收时刻；无样本时返回 0（调用方会按"刚读到"兜底）。

        注意：这里用**接收时刻**，不是消息头戳——话题头戳可能为零（厂商部
        分流不带头戳），把零当样本时刻会让读数永远判为陈旧。头戳语义在
        `motion/backend/core.py` 的 `timestamp_source` 里如实保留，通道层只
        负责"数据新鲜不新鲜"。
        """
        with self._lock:
            sample = self._sample
        return 0.0 if sample is None else float(sample[1])

    def write(self, value: Any, timeout_s: float = 0.0) -> None:
        raise TransportError(
            f"通道传输 {self.name} 是只读订阅（topic={self.topic}），不接受写入")

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        self._ensure_started()
        with self._lock:
            self._callbacks.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._callbacks:
                    self._callbacks.remove(callback)

        return unsubscribe

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._callbacks.clear()
        if self._executor is not None:
            try:
                self._executor.shutdown(timeout_sec=1.0)
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._node is not None:
            try:
                self._node.destroy_node()
            except Exception:  # noqa: BLE001
                pass
            self._node = None
        if self._owns_context and self._rclpy is not None and self._rclpy.ok():
            try:
                self._rclpy.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self._subscription = None
        self._executor = None


class GrpcServiceTransport:
    """厂商服务/gRPC 通道占位（M3 落地）。

    现在只保留"能力声明"语义：构造即成功，但读写与订阅都明确报
    `TransportUnavailable`——**不**伪造成功值。这样"声明了能力却没接实现"会在
    自检/日志里立刻现形，而不是等到生产现场拿到空数据。
    """

    def __init__(self, *, name: str, target: str, method: str = ""):
        self.name = str(name)
        self.target = str(target)
        self.method = str(method)

    def _unsupported(self) -> TransportUnavailable:
        return TransportUnavailable(
            f"通道传输 {self.name} 的厂商服务实现未接入（M3）：target={self.target}"
            + (f" method={self.method}" if self.method else "")
        )

    def read(self, timeout_s: float = 0.0) -> Any:
        raise self._unsupported()

    def write(self, value: Any, timeout_s: float = 0.0) -> None:
        raise self._unsupported()

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        raise self._unsupported()

    def close(self) -> None:
        return None


class HttpTransport:
    """HTTP 通道（JSON 或二进制）——"服务形式"里最通用的一种。

    厂商不提供 ROS2/DDS 时，网关式 System0（自家 HTTP API）是最常见的形态。绑定写：

    ```yaml
    arm.left.pose:  {owner: vendor, url: "http://10.0.0.9:9100/api/arm/left", json_path: pose}
    camera.face.rgb:{owner: vendor, url: "http://10.0.0.9:9100/cam/front.jpg", binary: true}
    arm.left.pose_cmd: {owner: vendor, url: ".../api/arm/left/cmd", method: POST, json_path: pose}
    ```

    - 读：GET，`json_path` 是点分路径（`"a.b"`），缺省取整个响应体；
    - 写：`method`（POST/PUT/PATCH）把值序列化成 JSON；`json_path` 存在时**包一层**
      （`{"pose": {...}}`）——很多网关要求具名字段；
    - `binary: true` ⇒ 响应体原样返回字节（图像），不尝试 JSON；
    - 只依赖标准库（`urllib`），不引第三方 HTTP 客户端。
    """

    def __init__(self, *, name: str, url: str, method: str = "GET",
                 json_path: str = "", binary: bool = False,
                 headers: Mapping[str, str] | None = None,
                 timeout_s: float = 2.0):
        self.name = str(name)
        self.url = str(url)
        self.method = str(method or "GET").upper()
        self.json_path = str(json_path or "")
        self.binary = bool(binary)
        self.headers = dict(headers or {})
        self.timeout_s = float(timeout_s)
        self._sampled = 0.0
        self._callbacks: list[Callable[[Any], None]] = []
        self._lock = threading.Lock()
        self._closed = False
        self._warned_content_type = False

    # ---- HTTP 细节 ----
    def _request(self, *, data: bytes | None = None) -> tuple[bytes, str]:
        import urllib.request  # noqa: PLC0415 - 只用标准库，避免额外依赖

        headers = dict(self.headers)
        if data is not None:
            headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            self.url, data=data, headers=headers, method=self.method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                body = response.read()
                content_type = str(response.headers.get("Content-Type") or "")
        except Exception as exc:  # noqa: BLE001 - URLError/HTTPError/超时统一上报
            raise TransportError(
                f"通道传输 {self.name} 的 HTTP {self.method} {self.url} 失败: "
                f"{type(exc).__name__}: {exc}") from exc
        return body, content_type

    def _extract(self, body: bytes, content_type: str) -> Any:
        if self.binary:
            return body
        looks_json = "json" in content_type.lower() or not content_type
        if not looks_json:
            if not self._warned_content_type:
                self._warned_content_type = True
                print(
                    f"[channel-bus] {self.name} 的响应 Content-Type={content_type!r} "
                    f"不是 JSON，按原始字节返回（绑定可加 binary: true 消除本提示）",
                    flush=True,
                )
            return body
        try:
            payload = json.loads(body.decode("utf-8") or "null")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TransportError(
                f"通道传输 {self.name} 的响应不是合法 JSON: {exc}") from exc
        if not self.json_path:
            return payload
        current = payload
        for part in self.json_path.split("."):
            if not isinstance(current, Mapping) or part not in current:
                raise TransportError(
                    f"通道传输 {self.name} 的 json_path={self.json_path!r} 在响应里"
                    f"取不到（缺 {part}）")
            current = current[part]
        return current

    # ---- Transport ----
    def read(self, timeout_s: float = 0.0) -> Any:
        if self._closed:
            raise TransportError(f"通道传输 {self.name} 已关闭")
        body, content_type = self._request()
        value = self._extract(body, content_type)
        with self._lock:
            self._sampled = time.monotonic()
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(value)
            except Exception:  # noqa: BLE001 - 单个订阅者坏了不拖垮通道
                pass
        return value

    def write(self, value: Any, timeout_s: float = 0.0) -> None:
        if self._closed:
            raise TransportError(f"通道传输 {self.name} 已关闭")
        payload: Any = value
        if self.json_path:
            payload = {}
            current = payload
            parts = self.json_path.split(".")
            for part in parts[:-1]:
                current[part] = {}
                current = current[part]
            current[parts[-1]] = value
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._request(data=body)

    def subscribe(self, callback: Callable[[Any], None]) -> Callable[[], None]:
        """HTTP 没有推送：只登记回调，`read()` 时按拍触发（轮询即订阅）。"""
        with self._lock:
            self._callbacks.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._callbacks:
                    self._callbacks.remove(callback)

        return unsubscribe

    def sample_time_s(self) -> float:
        with self._lock:
            return self._sampled

    def close(self) -> None:
        self._closed = True
        with self._lock:
            self._callbacks.clear()



# 消息类型解析表：只登记**本项目需要用到的**常见 ROS2 类型，不引第三方映射库。
_MSG_TYPES: dict[str, tuple[str, str]] = {
    "geometry_msgs/msg/PoseStamped": ("geometry_msgs.msg", "PoseStamped"),
    "geometry_msgs/msg/WrenchStamped": ("geometry_msgs.msg", "WrenchStamped"),
    "geometry_msgs/msg/Twist": ("geometry_msgs.msg", "Twist"),
    "sensor_msgs/msg/JointState": ("sensor_msgs.msg", "JointState"),
    "sensor_msgs/msg/Image": ("sensor_msgs.msg", "Image"),
    "sensor_msgs/msg/CompressedImage": ("sensor_msgs.msg", "CompressedImage"),
    "std_msgs/msg/Float64": ("std_msgs.msg", "Float64"),
    "std_msgs/msg/Float64MultiArray": ("std_msgs.msg", "Float64MultiArray"),
    "std_msgs/msg/Bool": ("std_msgs.msg", "Bool"),
}

# 规范 wire 类型 → rclpy 短类名（`geometry_msgs/msg/PoseStamped` → `PoseStamped`）。
# 给"自己订阅、自己解包"的工具用（如遥操诊断 tap）：它们要的是类名而不是模块路径。
_MSG_CLASS_NAMES: dict[str, str] = {
    wire: cls for wire, (_module, cls) in _MSG_TYPES.items()
}


def msg_class_name(wire_type: str | None) -> str:
    """规范 wire 类型 → rclpy 短类名；未登记的类型原样返回最后一段。

    与 `_resolve_msg_type()`（返回可 import 的类对象）互补：自己订阅、自己解包的
    工具（遥操诊断 tap）手上只有类名，用这个就不必去猜
    `geometry_msgs/msg/PoseStamped` 的短名。
    """
    raw = str(wire_type or "").strip()
    if not raw:
        return ""
    known = _MSG_CLASS_NAMES.get(raw)
    if known:
        return known
    return raw.rsplit("/", 1)[-1]


def _resolve_msg_type(msg_type: str | None):
    if not msg_type:
        # 未登记类型：用 AnyMsg 兜底（rclpy 的通用消息），只保证"能订到、能计数"。
        try:
            from rclpy.any_msg import AnyMsg  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            raise TransportUnavailable(
                f"通道未声明消息类型且 AnyMsg 不可用: {exc}") from exc
        return AnyMsg
    entry = _MSG_TYPES.get(str(msg_type))
    if entry is None:
        try:
            from rclpy.any_msg import AnyMsg  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            raise TransportUnavailable(
                f"未登记的消息类型 {msg_type} 且 AnyMsg 不可用: {exc}") from exc
        return AnyMsg
    module = __import__(entry[0], fromlist=[entry[1]])
    return getattr(module, entry[1])


def _ros2_message_value(message) -> Any:
    """把 ROS2 消息压成通道值（dict / float）。

    只做**机械**字段提取（pose/wrench/joint_states 三类），不做语义换算——
    语义换算（四元数、夹爪量程、扳机钳位）属于能力契约里的 data 说明，
    由消费方或 vendor_* 绑定实现，通道层只保证"值原样过桥"。
    """
    for attr in ("pose", "wrench"):
        body = getattr(message, attr, None)
        if body is not None:
            return _body_to_dict(body)
    position = getattr(message, "position", None)
    if position is not None:
        return {
            "position": [float(v) for v in position],
            "velocity": [float(v) for v in getattr(message, "velocity", []) or []],
            "effort": [float(v) for v in getattr(message, "effort", []) or []],
        }
    data = getattr(message, "data", None)
    if data is not None and not isinstance(data, (bytes, bytearray)):
        return float(data) if isinstance(data, (int, float)) else data
    return message


def _body_to_dict(body: Mapping[str, Any] | Any) -> dict:
    result: dict[str, Any] = {}
    for key in ("position", "orientation", "force", "torque"):
        value = getattr(body, key, None)
        if value is None:
            continue
        result[key] = [
            float(getattr(value, axis))
            for axis in ("x", "y", "z") + (("w",) if key == "orientation" else ())
        ]
    return result


def _header_stamp_ms(message: Any) -> int:
    """ROS2 消息头戳（毫秒）；缺头/零戳返回 0（不顶替）。"""
    header = getattr(message, "header", None)
    stamp = getattr(header, "stamp", None) if header is not None else None
    if stamp is None:
        return 0
    try:
        value = int(getattr(stamp, "sec", 0) or 0) * 1000 + \
            int(getattr(stamp, "nanosec", 0) or 0) // 1_000_000
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _node_name_for(base: str, channel: str) -> str:
    """`<base>_<通道名>`（ROS2 节点名只允许字母数字下划线）。"""
    safe = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in str(channel))
    return f"{base}_{safe}"[:200]


def build_transport(
    channel: str,
    binding: Mapping[str, Any],
    *,
    node_name: str = "xr_harness_channel_bus",
    max_age_s: float = 0.25,
    decoder: Callable[[Any], Any] | None = None,
) -> Transport:
    """按机器档案里的一条绑定造传输。

    服务形式（`registry.binding_form()` 判定）→ 传输实现：

    | 形式 | 条件 | 实现 |
    |---|---|---|
    | `internal` | `owner: internal` | `CallableTransport`（工厂由 bus 的 internal 注册表提供） |
    | `http` | 有 `url:` | `HttpTransport`（JSON 或二进制；M2 新增） |
    | `topic` | 有 `topic:` | `Ros2TopicTransport`（带规范化解码器） |
    | `service` | 有 `service:` | `GrpcServiceTransport`（M3 落地，现为占位） |
    | `tool` | 有 `tool:` | `GrpcServiceTransport` 占位（CLI 工具驱动，M3 落地） |

    识别不了 ⇒ `TransportUnavailable`，明确说缺哪种形态（**不猜**）。
    """
    owner = str(binding.get("owner") or "").strip()
    topic = str(binding.get("topic") or "").strip()
    service = str(binding.get("service") or "").strip()
    url = str(binding.get("url") or "").strip()
    if owner == "internal":
        # internal 的实现在调用方（bus）自带的注册表里；此处只声明缺实现。
        raise TransportUnavailable(
            f"通道 {channel} 是 owner: internal，需要调用方注册进程内实现")
    if url:
        return HttpTransport(
            name=channel, url=url,
            method=str(binding.get("method") or "GET"),
            json_path=str(binding.get("json_path") or ""),
            binary=bool(binding.get("binary")),
            headers=binding.get("headers"),
            timeout_s=float(binding.get("timeout_s") or 2.0),
        )
    if topic:
        return Ros2TopicTransport(
            name=channel, topic=topic, msg_type=binding.get("type"),
            # 节点名**按通道唯一**：真机首次联调时 12 条通道共用一个节点名，rclpy
            # 对重名节点刷 `Publisher already registered for node name` 警告，
            # 且 rosout/discovery 上多条流混在一个名字里，排查时分不清哪条出了问题。
            max_age_s=max_age_s, node_name=_node_name_for(node_name, channel),
            decoder=decoder)
    if service:
        return GrpcServiceTransport(name=channel, target=service,
                                    method=str(binding.get("method") or ""))
    tool = str(binding.get("tool") or "").strip()
    if tool:
        return GrpcServiceTransport(name=channel, target=tool,
                                    method=str(binding.get("method") or "tool"))
    raise TransportUnavailable(
        f"通道 {channel} 的绑定形态无法识别（owner={owner!r}）："
        f"需要 topic / url / service / tool / owner: internal 之一"
    )


def value_equal(left: Any, right: Any, *, tolerance: float = 0.0,
                sequence: Sequence[str] | None = None) -> bool:
    """通道值比较（shadow 比对与测试共用）。

    - 浮点按 `tolerance` 绝对比较；NaN 视为"两边都 NaN 才算相等"（NaN 是
      真实语义：厂商用 NaN 表示"该轴无数据"，不是缺失）；
    - 字典按键递归（`sequence` 给出需要按序列比对的键，如 joints 的 position/velocity）；
    - 长度不同、类型不同 ⇒ 不等（缺字段是必须报警的偏差）。
    """
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if set(left) != set(right):
            return False
        return all(
            value_equal(left[key], right[key], tolerance=tolerance, sequence=sequence)
            for key in left
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(
            value_equal(a, b, tolerance=tolerance, sequence=sequence)
            for a, b in zip(left, right)
        )
    if isinstance(left, bool) or isinstance(right, bool):
        return bool(left) == bool(right)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        left_f, right_f = float(left), float(right)
        if left_f != left_f or right_f != right_f:  # NaN
            return left_f != left_f and right_f != right_f
        return abs(left_f - right_f) <= float(tolerance)
    return left == right
