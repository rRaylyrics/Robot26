#!/usr/bin/env python3
"""备用直控通道（StandbyMixin）：databridge 直控与纯直接停机。

从 motion/backend.py（2026-09 拆分）平移：方法体逐行未改，只换了宿主 mixin。VendorSdkBackend 在 vendor.py 里按 MRO 组合这些 mixin，运行期仍是同一个类。厂商 SDK 之外的第二条控制通道在此隔离，主链路不依赖它。"""

import collections
import json
import math
import os
import threading
import time
import uuid
from typing import Callable, Mapping, Protocol, Sequence

import grpc

import vendor_sdk as sdkpb

from .core import (REALTIME_MODE_IDLE, REALTIME_MODE_POSE_INFERENCE_FOLLOW,
                   REALTIME_MODE_SLAVE_END_POSE)

# 夹爪扣压→从臂位置的映射分界点（原 VendorSdkBackend 类常量，原 1052 行）。
# 随唯一使用点（下面两个静态方法）挪到模块级：静态方法里既没有 self 也不
# 能反向 import vendor.py（成环），模块级常量是唯一不用改方法体的落点。
_G_GRIPPER_JOY_SPLIT = 0.8


def _gripper_joy_split() -> float:
    """G-gripper 扳机映射折点，CEREBELLUM_MOTION_G_GRIPPER_JOY_SPLIT 可覆盖。

    A3（2026-09-16 跟手优化）：现场怀疑「接通后仍肉」时动这里（0.8 折点前
    段被压缩映射），不动代码。非法/缺省回内置默认，钳到 (0,1) 防除零。"""
    raw = os.environ.get("CEREBELLUM_MOTION_G_GRIPPER_JOY_SPLIT", "").strip()
    if not raw:
        return _G_GRIPPER_JOY_SPLIT
    try:
        value = float(raw)
    except ValueError:
        return _G_GRIPPER_JOY_SPLIT
    return min(0.95, max(0.05, value))

class StandbyMixin:
    """databridge 直控与纯直接停机（原 1056-1276 段）。"""

    def _master_align_begin(self, teleoperator_type: int):
        """开始主臂映射对齐：投入 INFERENCE_FOLLOW 矩阵 + 后台线程 50Hz 把从臂
        当前 end_pose 持续投给主臂 QPIK，先等 hold_s 让主臂物理收敛，随后返回
        ctx——调用方推进遥操 START 期间投送不中断，最终必须
        `_master_align_finish(ctx, restore=...)` 收尾。

        跳过场景返回 None：主从跟随在投（主臂镜像中，本已无缝）/ 非主臂遥操
        设备（数据手套/摇杆等）/ hold_s<=0（对齐关闭）。best-effort 由调用方
        包住——对齐是增强不是闸门。"""
        if self._master_follow_active:
            # 主臂实时镜像从臂——主从位姿已经一致，天然无缝。
            print("[teleop-align] 主从跟随在投（主臂镜像从臂中），接管衔接本已无缝", flush=True)
            return None
        if teleoperator_type != self._TELE_OPERATOR_DEFAULT:
            return None  # 非主臂遥操设备（数据手套/摇杆等）没有主臂可对齐
        try:
            hold_s = float(os.environ.get(
                "CEREBELLUM_MOTION_TELEOP_ALIGN_S", str(self._TELEOP_ALIGN_DEFAULT_S)))
        except ValueError:
            hold_s = self._TELEOP_ALIGN_DEFAULT_S
        if hold_s <= 0:
            return None
        self._ensure_task_ros()
        from geometry_msgs.msg import PoseStamped
        self._switch_realtime_mode(REALTIME_MODE_POSE_INFERENCE_FOLLOW)
        publishers = {}
        for side in ("left", "right"):
            publishers[side] = self._task_node.create_publisher(
                PoseStamped,
                f"/master_{side}_arm_cartesian_controller/pose_cmd", 20)
        stop_event = threading.Event()
        latest = {"poses": {}}

        def _stream() -> None:
            """50Hz 投送从臂当前 end_pose → 主臂 QPIK。get_state 走缓存的状
            态阅读器（不给控制链路加压）；读失败沿用上一帧，投送不断。"""
            period = 1.0 / self._TELEOP_ALIGN_PUB_HZ
            while not stop_event.is_set():
                try:
                    state = self.get_state()
                    for side in ("left", "right"):
                        pose = getattr(state, side).end_pose
                        if len(pose) >= 7:
                            latest["poses"][side] = list(pose[:7])
                except Exception:
                    pass
                for side, pose in latest["poses"].items():
                    if side not in publishers:
                        continue
                    # 同跟随镜像：同一笛卡尔目标直接喂给主臂 QPIK
                    # （_pose_values 顺序 xyz + xyzw 四元数）。
                    msg = PoseStamped()
                    msg.header.stamp = self._task_node.get_clock().now().to_msg()
                    msg.pose.position.x = pose[0]
                    msg.pose.position.y = pose[1]
                    msg.pose.position.z = pose[2]
                    msg.pose.orientation.x = pose[3]
                    msg.pose.orientation.y = pose[4]
                    msg.pose.orientation.z = pose[5]
                    msg.pose.orientation.w = pose[6]
                    try:
                        publishers[side].publish(msg)
                    except Exception:
                        pass
                stop_event.wait(period)

        thread = threading.Thread(
            target=_stream, name="teleop-align-publisher", daemon=True)
        thread.start()
        # 收敛时间窗：主臂从当前位姿物理走到从臂映射位（默认 1s，可用
        # CEREBELLUM_MOTION_TELEOP_ALIGN_S 调）。窗后投送由调用方继续保持，
        # 直至遥操 RUNNING。
        stop_event.wait(hold_s)
        print(
            f"[teleop-align] 主臂映射对齐中（收敛窗 {hold_s:.1f}s；"
            f"投送持续至遥操 RUNNING，交接无悬空帧）",
            flush=True,
        )
        return {
            "publishers": publishers,
            "stop": stop_event,
            "thread": thread,
            "hold_s": hold_s,
        }

    def _master_align_finish(self, ctx: dict, restore: bool,
                             reason: str = "") -> None:
        """结束对齐投送。restore=True（遥操 START 失败）：回退全局模式——SDK
        会话在 → 从臂独控，不在 → IDLE。restore=False（遥操已 RUNNING）：
        不回退——厂商遥操任务已切换控制器矩阵直接承接主臂，此时回退只会让
        主臂在交接瞬间失保持回落。全部 best-effort。"""
        try:
            ctx["stop"].set()
            ctx["thread"].join(timeout=1.0)
        except Exception:
            pass
        for publisher in ctx["publishers"].values():
            try:
                self._task_node.destroy_publisher(publisher)
            except Exception:
                pass
        if restore:
            try:
                self._switch_realtime_mode(
                    REALTIME_MODE_SLAVE_END_POSE if self._control_active
                    else REALTIME_MODE_IDLE)
            except Exception as exc:
                print(f"[teleop-align] realtime 回退失败: {exc}", flush=True)
        print(
            f"[teleop-align] 主臂映射投送结束（{reason or '遥操已接管矩阵'}）",
            flush=True,
        )

    @staticmethod
    def _master_trigger_percent(position: float, released: float = 1.53,
                                pressed: float = 0.0) -> float:
        """把主扳机原始关节位置换算为扣压百分比（支持反向配置）。"""
        span = float(pressed) - float(released)
        if abs(span) < 1e-9:
            raise ValueError("master trigger released/pressed positions must differ")
        value = (float(position) - float(released)) / span * 100.0
        return max(0.0, min(100.0, value))

    @classmethod
    def _takeover_request_alive(cls, request_id: str) -> bool:
        """平台请求用接管哨兵作跨进程取消信号；其它调用方由超时兜底。"""
        request_id = str(request_id or "")
        if not request_id.startswith(cls._TAKEOVER_REQUEST_PREFIX):
            return True
        task_id = request_id[len(cls._TAKEOVER_REQUEST_PREFIX):]
        return bool(task_id) and os.path.exists(f"/tmp/vla_takeover_{task_id}")

    # 旧双扳机快速接管链（_takeover_pickup_path / _consume_takeover_pickup /
    # _wait_takeover_triggers）已随 platform 侧写入方一并移除（2026-08 死链
    # 清理）：接管一律由页面/实体按钮直接触发，不再等待双扳机确认。

    def _set_databridge_control(self, enabled: bool) -> None:
        """启停厂商 databridge 的遥操设备控制通道。

        厂商 TeleoperationTask 进入 RUNNING 时也是调这个 SetBool
        服务；我们对 SDK/VLA 接管直接复用它，避开 PURE START
        强制组装的 ALL_HOMING 任务。

        client 常驻（2026-10 接管回环提速）：这是接管/退出接管链路的第一物理
        步，每次 create_client + destroy_client 白付节点操作与发现开销；按
        _task_node 生命周期缓存，节点重建自动失效重建。调用仍经 _task_call
        （wait_for_service + 单锁），并发语义不变。
        """
        self._ensure_task_ros()
        from std_srvs.srv import SetBool

        # 服务名来自机器档案（M3 第一片）：此前写死 `/databridge/enable_control`，
        # 换机器就得改 motion 代码；内置兜底表在 bindings/vendor_task.py 那一层。
        from .session_mixin import _require_task_service

        node = self._task_node
        client = getattr(self, "_databridge_client", None)
        if client is None or getattr(self, "_databridge_client_node", None) is not node:
            client = node.create_client(
                SetBool, _require_task_service("databridge_enable"))
            self._databridge_client = client
            self._databridge_client_node = node
        response = self._task_call(
            client, SetBool.Request(data=bool(enabled)), 2.0)
        if not bool(getattr(response, "success", False)):
            raise RuntimeError(
                "databridge enable_control rejected: "
                f"enabled={bool(enabled)} "
                f"message={getattr(response, 'message', '')!r}"
            )

    @staticmethod
    def _trigger_percent_to_gripper(percent: float,
                                    max_position: float = 1.53,
                                    *, reverse: bool = False) -> float:
        """把主臂的扣压百分比映射为从臂夹爪目标。

        主臂 ``joint_states`` 的原始量是 1.53=松开、0=扣下，而厂商
        databridge 按原始量方向直传到从臂（0=闭合、1.53=打开）。这里的
        ``percent`` 是由 ``_master_trigger_percent`` 得到的扣压百分比，
        所以默认需要反向一次才能与人工/PURE 遥操一致。System0 的
        ``gripper_reverse`` 显式开启后恢复相反方向。
        """
        joy = max(0.0, min(1.0, float(percent) / 100.0))
        split = _gripper_joy_split()
        if joy <= split:
            normalized = joy * (0.5 / split)
        else:
            normalized = 0.5 + (joy - split) * (0.5 / (1.0 - split))
        mapped = normalized * float(max_position)
        return mapped if reverse else float(max_position) - mapped

    @staticmethod
    def _gripper_to_trigger_percent(position: float,
                                    max_position: float = 1.53,
                                    *, reverse: bool = False) -> float:
        """求夹爪实值对应的主臂扣压百分比（与上式严格互逆）。"""
        maximum = float(max_position)
        if maximum <= 0:
            raise ValueError("gripper max position must be positive")
        mapped = float(position) if reverse else maximum - float(position)
        normalized = max(0.0, min(1.0, mapped / maximum))
        split = _gripper_joy_split()
        if normalized <= 0.5:
            joy = normalized * (split / 0.5)
        else:
            joy = split + (normalized - 0.5) * ((1.0 - split) / 0.5)
        return joy * 100.0

    def _system0_gripper_reverse(self) -> bool:
        """读取 System0 所有的夹爪方向开关；主从双臂缺省 OFF。

        文件位于 platform/motion 共享数据卷，接管桥每次建立时读取一次；因此
        页面修改无需重启，并在下一次进入接管时生效。坏文件 fail-safe 回默认 OFF。
        """
        path = os.environ.get(
            "CEREBELLUM_SYSTEM0_PATH", self._SYSTEM0_CONFIG_PATH)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                value = json.load(handle)
            configured = value.get("gripper_reverse", False)
            return configured if isinstance(configured, bool) else False
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def set_trajectory_recorder(self, recorder: Callable[..., None] | None) -> None:
        """Install/remove the task trajectory sink used by formal teleop."""
        self._trajectory_recorder = recorder if callable(recorder) else None
