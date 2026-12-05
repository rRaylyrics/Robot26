#!/usr/bin/env python3
"""遥操诊断记录器（teleop_diag）：遥操会话期间的高频被动采样与落盘。

背景（2026-09-16 用户反馈）：快速转抓夹关节非常卡、快速前移/后退机械臂不
跟手，不确定是厂商 SDK、链路还是本端问题。定位需要逐拍数据复盘——主臂每拍
在哪、从臂指令每拍发的是什么、从臂实际跟到哪、每一跳的时延是多少。桥的
A4 打点只有 1s 窗口聚合日志，做不了逐拍对账；这里补一个「被动旁听」层。

纪律（从 2026-09 跟手优化事故学来的，必须遵守）：
  1. **只旁听，不进链路**——订阅话题不发布任何东西，不碰控制路径；
  2. **BEST_EFFORT + depth 1**——绝不给热话题加 RELIABLE 订阅者（RELIABLE
     慢消费会形成 DDS 背压，正是「快速转抓夹不跟手」的主凶之一，A2 教训）；
  3. **回调零负担**——回调里只做 deque.append（微秒级），序列化/落盘全在
     独立 writer 线程；桥 executor 的 200Hz 零排队预算一分不占（B5 教训）；
  4. **诊断永不反噬遥操**——本模块任何异常都被吞掉只打日志，teleoperation()
     的成败绝不受录制影响。

数据格式（JSONL，每行一个 JSON）：
  首行  {"type":"meta",  started_unix_ms, request_id, takeover, channels, max_mb}
  数据  {"t":<wall_unix_ms>, "h":<header_unix_ms 或 0>, "c":"<channel>", ...载荷}
  末行  {"type":"summary", stopped_unix_ms, reason, duration_ms, file_bytes,
         by_channel:{"mpose_L":{"n":样本数,"hz":平均频率}, ...}}

通道载荷：
  mpose_* / scmd_* / spose_*: v=[x,y,z,qx,qy,qz,qw]
  mtrig_* / sgcmd_* / sgripfb_*: v=[...原始浮点]
  sjoint_*: p=[pos], q=[vel], e=[effort=关节电流]（各自非空才带）
  swrench_*: v=[fx,fy,fz,tx,ty,tz]

离线对账口径（分析侧）：
  mpose.h → scmd.h            桥/databridge 转发时延（发布端时间戳差）
  mpose.t → scmd.t            观测到的端到端时延（含 DDS 与排队）
  scmd.h → sjoint 跟随变化     从臂控制器响应
  mtrig → sgcmd → sgripfb     夹爪链路逐跳（含去重跳发——数据里「没发」本身就是证据）
  sjoint.e                    电机关节电流（负载/堵转/振荡判据）

目录与开关（env）：
  CEREBELLUM_MOTION_TELEOP_DIAG_DIR    默认 /data/cerebellum/teleop-diag，
                                        不可写时回落 <motion 工作目录>/teleop-diag
  CEREBELLUM_MOTION_TELEOP_DIAG_MAX_MB 单文件上限，默认 512；超限只停录制不停遥操
  CEREBELLUM_MOTION_TELEOP_DIAG_CHANNELS 逗号分隔通道白名单；缺省 = 全部减 swrench
  CEREBELLUM_MOTION_TELEOP_DIAG        0/false/no = 整体关闭（默认开）
"""

import collections
import json
import os
import sys
import threading
import time
from pathlib import Path

# 通道层（L1.5 叶子包）在 cerebellum/ 根下；motion 进程 sys.path 只有 motion/。
_BINDINGS_ROOT = str(Path(__file__).resolve().parents[1])
if _BINDINGS_ROOT not in sys.path:
    sys.path.insert(0, _BINDINGS_ROOT)
try:
    from bindings import registry as _bindings_registry
    from bindings.transports import msg_class_name as _msg_class_name
    _BINDINGS_ERROR = ""
except Exception as _exc:  # noqa: BLE001 - 诊断工具不许因为通道层缺失就 import 失败
    _bindings_registry = None
    _msg_class_name = None
    _BINDINGS_ERROR = f"{type(_exc).__name__}: {_exc}"

# 通道表（M2 2026-09-17）：诊断通道名是本工具**自己的公开词汇**（落在 JSONL 产物里，
# 不能随便改），但它对应的厂商话题/消息类型**来自机器档案**——从 `bindings` 解析。
# 于是换 system0 不用改这个工具；本机没有 ROS2 话题的通道会被跳掉并说明原因。
#
#   "v"   = 单数组；"pqe" = joint_states 三数组（p/q/e，各自非空才写）
_DIAG_CHANNELS = {
    # 主臂（操作员侧，厂商发布）
    "mpose_L": ("master_arm.left.pose", "v"),
    "mpose_R": ("master_arm.right.pose", "v"),
    "mtrig_L": ("master_gripper.left.trigger", "v"),
    "mtrig_R": ("master_gripper.right.trigger", "v"),
    # 从臂指令（小脑桥 / 厂商 databridge 发布——谁在转发就录到谁）
    "scmd_L": ("arm.left.pose_cmd", "v"),
    "scmd_R": ("arm.right.pose_cmd", "v"),
    "sgcmd_L": ("gripper.left.cmd", "v"),
    "sgcmd_R": ("gripper.right.cmd", "v"),
    # 从臂实际状态（厂商运行时发布）
    "sjoint_L": ("arm.left.joints", "pqe"),
    "sjoint_R": ("arm.right.joints", "pqe"),
    "spose_L": ("arm.left.pose", "v"),
    "spose_R": ("arm.right.pose", "v"),
    "sgripfb_L": ("gripper.left.opening", "v"),
    "sgripfb_R": ("gripper.right.opening", "v"),
    # 可选（默认关，env 白名单打开）：六维力/力矩
    "swrench_L": ("arm.left.wrench", "v"),
    "swrench_R": ("arm.right.wrench", "v"),
}

_DIAG_CHANNEL_NAMES = tuple(_DIAG_CHANNELS)

# 话题解析缓存（每进程一次；运行中不换机器）。`_TOPIC_CACHE` 的第二项是"跳过原因"。
_TOPIC_CACHE: "tuple[dict, dict] | None" = None


def _resolve_channel_table() -> "tuple[dict, dict]":
    """诊断通道 → `(topic, msg_class, shape)`，外加"为什么跳过某个通道"。

    解析不到时**不猜**：该通道进 skipped（由 meta 行与日志打出来），不会静默少录。
    """
    global _TOPIC_CACHE
    if _TOPIC_CACHE is not None:
        return _TOPIC_CACHE
    topics: dict = {}
    skipped: dict = {}
    if _bindings_registry is None:
        reason = f"通道层不可用（{_BINDINGS_ERROR}）"
        for diag in _DIAG_CHANNEL_NAMES:
            skipped[diag] = reason
        _TOPIC_CACHE = (topics, skipped)
        return _TOPIC_CACHE
    try:
        profile = _bindings_registry.load_machine_profile()
    except Exception as exc:  # noqa: BLE001
        reason = f"机器档案载入失败（{type(exc).__name__}: {exc}）"
        for diag in _DIAG_CHANNEL_NAMES:
            skipped[diag] = reason
        _TOPIC_CACHE = (topics, skipped)
        return _TOPIC_CACHE
    table = _bindings_registry.resolve_channels(profile)
    for diag, (channel, shape) in _DIAG_CHANNELS.items():
        spec = table.get(channel)
        if spec is None or spec.get("binding") is None:
            skipped[diag] = f"本机没有 {channel} 的绑定"
            continue
        binding = spec["binding"]
        form = _bindings_registry.binding_form(binding)
        if form != "topic":
            skipped[diag] = (
                f"{channel} 在本机走 {form}（不是 ROS2 话题）；本 tap 是 ROS2 订阅")
            continue
        topics[diag] = (
            str(binding.get("topic") or ""),
            _msg_class_name(binding.get("type")),
            shape,
        )
    _TOPIC_CACHE = (topics, skipped)
    return _TOPIC_CACHE


def diag_channel_report() -> dict:
    """给日志/自检用：本机可录的诊断通道 + 跳过原因（不含像素/时序数据）。"""
    topics, skipped = _resolve_channel_table()
    return {
        "available": sorted(topics),
        "skipped": dict(sorted(skipped.items())),
        "topics": {name: entry[0] for name, entry in sorted(topics.items())},
    }

_DEFAULT_CHANNELS = tuple(
    name for name in _DIAG_CHANNELS if not name.startswith("swrench")
)

# 回调 → writer 的缓冲上限：按最坏 ~4000 样本/s × 60s 撑不破（20 万条）。
# 真到上限 = writer 已病危，丢最旧保最新（诊断价值在最新一拍）。
_QUEUE_MAXLEN = 200_000


def _env_truthy(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return bool(default)
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        value = float(default)
    return min(float(hi), max(float(lo), value))


def _header_stamp_ms(message) -> int:
    """消息头戳（unix ms）；缺头/零戳 → 0（分析侧按缺省处理，不静默顶替）。"""
    header = getattr(message, "header", None)
    stamp = getattr(header, "stamp", None)
    if stamp is None:
        return 0
    value = int(getattr(stamp, "sec", 0)) * 1000 + int(
        getattr(stamp, "nanosec", 0)) // 1_000_000
    return value if value > 0 else 0


def _round6(values):
    return [round(float(v), 6) for v in values]


class TeleopDiagRecorder:
    """遥操会话诊断记录器：被动 tap + 后台落盘。

    生命周期：start(meta) →（遥操期间高频 record）→ stop(reason) → 摘要。
    幂等：重复 start 返回当前会话信息不另开文件；未 start 时 stop 返回 None。
    rclpy 不可用（测试/mock 环境）时 start() 返回 None——遥操照常，只是没录制。
    """

    def __init__(self, *, diag_dir: str | None = None,
                 channels: "tuple[str, ...] | list[str] | None" = None,
                 max_mb: float | None = None):
        self._diag_dir = diag_dir
        self._channels = tuple(channels) if channels else None
        self._max_mb = max_mb
        # 运行态（record 回调读——只做原子性读判，不加锁）
        self._recording = False
        self._start_unix_ms = 0
        self._file = None
        self._file_path: str | None = None
        self._file_bytes = 0
        self._request_id = ""
        self._takeover = False
        self._reason = ""
        # 队列 + writer 线程（start 时起，stop 后收）
        self._queue: "collections.deque[tuple] | None" = None
        self._writer_thread: threading.Thread | None = None
        self._writer_wake = threading.Event()
        self._writer_done = threading.Event()
        # tap 节点（首录时创建、进程内常驻复用——订阅反复建删会踩 rclpy
        # InvalidHandle，_bridge_spin 注释的教训）
        self._tap_node = None
        self._tap_executor = None
        self._tap_thread: threading.Thread | None = None
        self._tap_stop = threading.Event()
        self._tap_owns_context = False
        # 统计（回调侧只自增；stop 时换算 hz）
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    # ---- 对外接口 -------------------------------------------------------

    @property
    def is_active(self) -> bool:
        return self._recording

    @property
    def file_path(self) -> "str | None":
        return self._file_path

    def start(self, meta: dict | None = None) -> "dict | None":
        """开始一次录制会话。已在录 = 返回当前会话；失败 = None（不抛）。

        失败清理：半开的残根文件（只有 meta 行、没录到任何数据）直接删除——
        留着只会污染目录和「最新文件」判据（rclpy 缺失的测试环境每次都会
        走这条路径）。"""
        if self._recording:
            return {"file": self._file_path, "already_active": True}
        meta = meta if isinstance(meta, dict) else {}
        if not _env_truthy("CEREBELLUM_MOTION_TELEOP_DIAG", True):
            return None
        try:
            return self._start_locked(meta)
        except Exception as exc:  # noqa: BLE001
            print(f"[teleop-diag] start failed ({type(exc).__name__}: {exc})",
                  flush=True)
            self._close_file_no_summary()
            path = self._file_path
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
                self._file_path = None
            return None

    def stop(self, reason: str = "") -> "dict | None":
        """结束录制并落摘要。未在录 = None（不抛）。"""
        if not self._recording:
            return None
        try:
            return self._stop_and_summarize(reason)
        except Exception as exc:  # noqa: BLE001
            print(f"[teleop-diag] stop failed ({type(exc).__name__}: {exc})",
                  flush=True)
            self._close_file_no_summary()
            return None

    def status(self) -> dict:
        """当前会话概览（platform 侧 / 测试用）。"""
        with self._lock:
            return {
                "active": bool(self._recording),
                "file": self._file_path,
                "started_unix_ms": self._start_unix_ms,
                "duration_ms": int(time.time() * 1000) - self._start_unix_ms
                if self._recording else 0,
                "bytes": self._file_bytes,
                "request_id": self._request_id,
                "takeover": self._takeover,
            }

    # ---- 通道订阅表 -----------------------------------------------------

    def channels(self) -> "tuple[str, ...]":
        # 通道白名单按**本机可录的**诊断通道过滤：本机走 HTTP 的通道在这里就被
        # 排除掉（`_resolve_channel_table()` 的 skipped 有原因），不会订到空话题。
        topics, _skipped = _resolve_channel_table()
        candidates = tuple(
            name for name in _DIAG_CHANNEL_NAMES if name in topics)
        if self._channels is not None:
            return tuple(c for c in self._channels if c in candidates) or candidates
        raw = os.environ.get(
            "CEREBELLUM_MOTION_TELEOP_DIAG_CHANNELS", "").strip()
        if not raw:
            return tuple(c for c in _DEFAULT_CHANNELS if c in candidates)
        chosen = tuple(
            c.strip() for c in raw.split(",") if c.strip() in candidates)
        return chosen or candidates

    # ---- 录制主体 -------------------------------------------------------

    def _start_locked(self, meta: dict) -> dict:
        diag_dir = self._diag_dir or os.environ.get(
            "CEREBELLUM_MOTION_TELEOP_DIAG_DIR",
            "/data/cerebellum/teleop-diag").strip() or "/data/cerebellum/teleop-diag"
        max_mb = (self._max_mb if self._max_mb is not None
                  else _env_float("CEREBELLUM_MOTION_TELEOP_DIAG_MAX_MB", 512.0,
                                  16.0, 8192.0))
        channels = self.channels()
        try:
            os.makedirs(diag_dir, exist_ok=True)
            probe = os.path.join(diag_dir, ".probe")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("")
            os.remove(probe)
        except OSError:
            diag_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "teleop-diag")
            os.makedirs(diag_dir, exist_ok=True)

        started_ms = int(time.time() * 1000)
        name = time.strftime("%Y%m%d-%H%M%S", time.localtime(started_ms / 1000.0))
        path = os.path.join(diag_dir, f"{name}-teleopdiag.jsonl")
        self._file = open(path, "w", encoding="utf-8", buffering=1 << 18)
        self._file_path = path
        self._file_bytes = 0
        self._request_id = str(meta.get("request_id") or "")
        self._takeover = bool(meta.get("takeover"))
        self._reason = ""
        self._counts = {ch: 0 for ch in channels}
        self._queue = collections.deque(maxlen=_QUEUE_MAXLEN)
        head = {
            "type": "meta",
            "started_unix_ms": started_ms,
            "request_id": self._request_id,
            "takeover": self._takeover,
            "kind": str(meta.get("kind") or ""),
            "channels": list(channels),
            "max_mb": max_mb,
        }
        self._write_line(head)
        # tap 节点 + writer 线程
        self._ensure_tap(channels)
        self._recording = True
        self._start_unix_ms = started_ms
        self._writer_done.clear()
        self._writer_wake.set()
        if self._writer_thread is None:
            self._writer_thread = threading.Thread(
                target=self._writer_loop, name="teleop-diag-writer", daemon=True)
            self._writer_thread.start()
        print(f"[teleop-diag] 录制开始 -> {path} (channels={len(channels)})",
              flush=True)
        return {"file": path, "started_unix_ms": started_ms}

    def _stop_and_summarize(self, reason: str) -> dict:
        self._recording = False
        self._reason = str(reason or "stop")
        stopped_ms = int(time.time() * 1000)
        # 唤醒 writer 清队列
        self._writer_wake.set()
        self._writer_done.wait(timeout=5.0)
        duration_ms = stopped_ms - self._start_unix_ms
        with self._lock:
            by_channel = {}
            for ch, n in sorted(self._counts.items()):
                hz = (n / (duration_ms / 1000.0)) if duration_ms > 0 else 0.0
                by_channel[ch] = {"n": n, "hz": round(hz, 1)}
            summary = {
                "type": "summary",
                "stopped_unix_ms": stopped_ms,
                "reason": self._reason,
                "duration_ms": duration_ms,
                "file_bytes": self._file_bytes,
                "by_channel": by_channel,
            }
        self._write_line(summary)
        path = self._file_path
        self._close_file_no_summary()
        print(f"[teleop-diag] 录制结束 ({self._reason}): {path} "
              f"{duration_ms}ms", flush=True)
        return {
            "file": path,
            "reason": self._reason,
            "duration_ms": duration_ms,
            "bytes": summary["file_bytes"],
            "by_channel": by_channel,
        }

    def _close_file_no_summary(self) -> None:
        self._recording = False
        try:
            if self._file is not None:
                self._file.flush()
                self._file.close()
        except Exception:  # noqa: BLE001
            pass
        self._file = None
        # _file_path 保留给 status/stop 返回值用；下次 start 覆盖。

    # ---- writer 线程 ----------------------------------------------------

    def _writer_loop(self) -> None:
        while True:
            self._writer_wake.wait(timeout=0.5)
            self._writer_wake.clear()
            queue = self._queue
            if queue is None:
                if not self._recording:
                    continue
            drained = 0
            while queue:
                try:
                    item = queue.popleft()
                except IndexError:
                    break
                self._emit(item)
                drained += 1
                # 分批让路：一tick最多消化 4096 条，防单一 writer 长占
                if drained >= 4096:
                    break
            if self._file is not None:
                try:
                    self._file.flush()
                except Exception:  # noqa: BLE001
                    pass
            if drained:
                self._writer_wake.set()
            if not self._recording and queue is not None and not queue:
                self._writer_done.set()

    def _emit(self, item: tuple) -> None:
        """一条队列记录 → 一行 JSONL。writer 线程独占调用。"""
        ch, t_ms, h_ms, payload = item
        record = {"t": int(t_ms), "h": int(h_ms), "c": ch}
        if isinstance(payload, dict):
            record.update(payload)
        else:
            record["v"] = payload
        try:
            line = json.dumps(record, separators=(",", ":"))
        except (TypeError, ValueError):
            return
        fh = self._file
        if fh is None:
            return
        try:
            fh.write(line)
            fh.write("\n")
            self._file_bytes += len(line) + 1
        except Exception:  # noqa: BLE001
            pass
        # 尺寸保险：超限只停录制（遥操不受影响）
        cap_bytes = self._cap_bytes
        if cap_bytes and self._file_bytes >= cap_bytes:
            print(f"[teleop-diag] 文件达到 {cap_bytes} 上限，停止录制"
                  "（遥操不受影响）", flush=True)
            self._recording = False
            self._reason = "size_cap"
            self._writer_wake.set()

    @property
    def _cap_bytes(self) -> int:
        if self._max_mb is not None:
            mb = float(self._max_mb)
        else:
            raw = os.environ.get(
                "CEREBELLUM_MOTION_TELEOP_DIAG_MAX_MB", "").strip()
            try:
                mb = float(raw) if raw else 512.0
            except ValueError:
                mb = 512.0
        return int(max(16.0, min(8192.0, mb)) * (1024 * 1024))

    def _write_line(self, obj: dict) -> None:
        fh = self._file
        if fh is None:
            return
        try:
            line = json.dumps(obj, separators=(",", ":"))
            fh.write(line)
            fh.write("\n")
            self._file_bytes += len(line) + 1
        except Exception:  # noqa: BLE001
            pass

    # ---- record（tap 回调直接调用，零负担） ----------------------------

    def record(self, ch: str, t_ms: int, h_ms: int, payload) -> None:
        """tap 回调 → 队列。非录制态直接返回（一次属性读，微秒级）。"""
        if not self._recording:
            return
        queue = self._queue
        if queue is None:
            return
        with self._lock:
            self._counts[ch] = self._counts.get(ch, 0) + 1
        queue.append((ch, int(t_ms), int(h_ms), payload))

    # ---- ROS2 tap（独立 node/executor/spin，B5 同款隔离） ----------------

    def _ensure_tap(self, channels: "tuple[str, ...]") -> None:
        if self._tap_node is not None:
            return
        import rclpy
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.qos import (
            DurabilityPolicy,
            HistoryPolicy,
            QoSProfile,
            ReliabilityPolicy,
        )
        from geometry_msgs.msg import PoseStamped, WrenchStamped
        from sensor_msgs.msg import JointState
        from std_msgs.msg import Float64MultiArray

        msg_types = {
            "PoseStamped": PoseStamped,
            "JointState": JointState,
            "Float64MultiArray": Float64MultiArray,
            "WrenchStamped": WrenchStamped,
        }
        if not rclpy.ok():
            rclpy.init(args=None)
            self._tap_owns_context = True
        self._tap_node = rclpy.create_node("cerebellum_teleop_diag")
        self._tap_executor = SingleThreadedExecutor()
        self._tap_executor.add_node(self._tap_node)
        # BEST_EFFORT + depth 1：绝不给发布端引入 RELIABLE 消费者的 DDS 背压
        # （A2 教训：厂商记录器 RELIABLE 订阅是「快速转抓夹不跟手」主凶之一）。
        # BEST_EFFORT 订阅者与任何发布端 QoS 都兼容，掉帧即丢，不重传不阻塞。
        qos = QoSProfile(
            history=HistoryPolicy.KEEP_LAST,
            depth=1,
            reliability=ReliabilityPolicy.BEST_EFFORT,
            durability=DurabilityPolicy.VOLATILE,
        )
        topics, skipped = _resolve_channel_table()
        if skipped:
            # 跳过的通道必须被看见：诊断产物少了哪几路、为什么，一眼可查。
            print(
                "[teleop-diag] 本机跳过的诊断通道: "
                + "; ".join(f"{name}={reason}" for name, reason in sorted(skipped.items())),
                flush=True,
            )
        for ch in channels:
            entry = topics.get(ch)
            if entry is None:
                continue
            topic, msg_class, shape = entry
            if msg_class and msg_class not in msg_types:
                print(
                    f"[teleop-diag] 通道 {ch} 的消息类型 {msg_class} 未在本地登记，"
                    f"跳过（topic={topic}）", flush=True)
                continue
            self._tap_node.create_subscription(
                msg_types[msg_class], topic,
                self._tap_callback(ch, shape), qos)
        self._tap_thread = threading.Thread(
            target=self._tap_spin, name="teleop-diag-tap", daemon=True)
        self._tap_thread.start()

    def _tap_spin(self) -> None:
        while not self._tap_stop.is_set():
            try:
                self._tap_executor.spin_once(timeout_sec=0.05)
            except Exception:  # noqa: BLE001
                if self._tap_stop.is_set():
                    return
                time.sleep(0.02)

    def _tap_callback(self, ch: str, shape: str):
        """闭包按通道形态取值——回调内只做取值 + record（µs 级）。"""
        recorder = self

        def _on_message(message) -> None:
            t_ms = int(time.time() * 1000)
            h_ms = _header_stamp_ms(message)
            if shape == "v":
                recorder.record(ch, t_ms, h_ms, _values_v(message))
            else:  # "pqe"
                recorder.record(ch, t_ms, h_ms, _values_pqe(message))

        return _on_message

    def close(self) -> None:
        """进程退出清理（best-effort）。"""
        self.stop("close")
        self._tap_stop.set()
        if self._tap_executor is not None:
            try:
                self._tap_executor.shutdown()
            except Exception:  # noqa: BLE001
                pass
        if self._tap_node is not None:
            try:
                self._tap_node.destroy_node()
            except Exception:  # noqa: BLE001
                pass
        self._tap_node = None


def _values_v(message):
    """按消息类型提取单数组载荷（pose/wrench/joint_states 取 pos/命令取 data）。"""
    kind = type(message).__name__
    if kind == "PoseStamped":
        pose = message.pose
        return _round6((
            pose.position.x, pose.position.y, pose.position.z,
            pose.orientation.x, pose.orientation.y,
            pose.orientation.z, pose.orientation.w,
        ))
    if kind == "WrenchStamped":
        w = message.wrench
        return _round6((
            w.force.x, w.force.y, w.force.z,
            w.torque.x, w.torque.y, w.torque.z,
        ))
    if kind == "Float64MultiArray":
        return _round6(message.data or [])
    if kind == "JointState":
        return _round6(message.position or [])
    return None


def _values_pqe(message):
    """JointState 三数组：p=位置, q=速度, e=effort(电流)。非空才带键。"""
    payload = {}
    positions = list(message.position or [])
    if positions:
        payload["p"] = _round6(positions)
    velocities = list(message.velocity or [])
    if velocities:
        payload["q"] = _round6(velocities)
    efforts = list(message.effort or [])
    if efforts:
        payload["e"] = _round6(efforts)
    return payload or None


def diag_dir_default() -> str:
    """诊断目录的最终解析结果（platform 侧状态/文件列表用同一口径）。"""
    raw = os.environ.get(
        "CEREBELLUM_MOTION_TELEOP_DIAG_DIR",
        "/data/cerebellum/teleop-diag").strip()
    return raw or "/data/cerebellum/teleop-diag"
