#!/usr/bin/env python3
"""抓夹零点校准（CalibrationMixin）：独立维护操作，挂厂商 auto-zero 例程。

2026-09-19 右夹爪零点漂移事故（显示 -5% 实际未闭合）后落地。厂商
`/gripper_auto_zero/start`（std_srvs/Trigger，登记于 bindings 的
`calibration.gripper_zero` 通道）双侧压硬止点重设编码器零点，全程 ~20s。

设计要点：

- **独立操作，不挂归位**（用户 2026-09-19 定调）：例程耗时 ~20s，归位不该
  为此变长；平台设置页留专门按钮，RPC 名 CalibrateGripperZero。
- **例程副作用已知**：跑完会把 left/right_gripper_controller 打成 inactive
  ——必须重新 activate，否则随后所有夹爪指令静默无效（当日事故后半段的
  处置流程就是再激活 + 全行程验证）。
- **归稳判定两拍**：Trigger 返回后先等最小例程时长（厂商实测 ~20s；位置在
  压止阶段全程定死，单看位置会把「还没写完零点」误判成「完成」），再看
  位置连续数拍不动。超时也要先尝试再激活控制器再抛错——宁可报错，不可留
  一个被停了控制器的夹爪在现场。
- **闭合验证**：校准完命令双侧回到 close_position，读回位置/电机电流，给
  每侧出带判定。电流个体差异大（当日实测空夹堵转 0.03A~0.73A 差 10 倍），
  只记录不作判据。
"""

import time

# ros2_control 控制器名与 pose_mixin 发布话题 /<side>_gripper_controller/commands
# 同源（同一条厂商命名）；厂商方维护服务会 deactivate 它们，校准完要拉回。
_GRIPPER_CONTROLLERS = ("left_gripper_controller", "right_gripper_controller")


class CalibrationMixin:
    """抓夹零点校准：触发厂商例程 → 归稳等待 → 再激活 → 闭合验证。"""

    # 位置「不动了」的判定带（rad）与连续拍数：压止阶段位置被停点钉死，
    # 数值上 400Hz 反馈的相邻样本差远小于 2e-3。
    _SETTLE_EPS_RAD = 2e-3
    _SETTLE_SAMPLES = 3
    # 闭合验证的等待上限：夹爪全行程 <2s，8s 已含足量冗余。
    _CLOSE_TIMEOUT_S = 8.0

    def calibrate_gripper_zero(
        self,
        *,
        recal_timeout_s: float,
        min_run_s: float,
        close_position: float,
        close_band_rad: float,
    ) -> dict:
        """跑一遍厂商抓夹零点校准，成功返回双侧验证读数。

        返回 ``{"left": {...}, "right": {...}}``，每侧
        ``stop_position``/``stop_effort``/``within_band``。例程拒绝、触发超
        时或归稳超时抛 RuntimeError；再激活控制器失败同样抛（现场状态不可
        静默）。出带**不抛**——读数本身对运维有价值，由上层决定 ok/error。
        """
        from std_srvs.srv import Trigger

        from .session_mixin import _require_task_service

        trigger_started = time.monotonic()
        self._ensure_task_ros()
        client = self._task_node.create_client(
            Trigger, _require_task_service("gripper_zero"))
        try:
            # 例程可能在 Trigger 内同步跑完，也可能受理后异步跑；超时上限取
            # recal_timeout_s 对两种形态都够。
            response = self._task_call(client, Trigger.Request(), recal_timeout_s)
        finally:
            try:
                self._task_node.destroy_client(client)
            except Exception:  # noqa: BLE001
                pass
        if not bool(getattr(response, "success", False)):
            raise RuntimeError(
                "抓夹自动归零被拒: "
                f"message={getattr(response, 'message', '')!r}")
        print("[gripper-zero] 厂商 auto-zero 已受理，等待例程归稳", flush=True)

        deadline_trigger = trigger_started + recal_timeout_s
        try:
            self._wait_grippers_settled(
                deadline_trigger,
                min_run_s=min_run_s,
                since=trigger_started,
            )
        except Exception:
            # 归稳超时/读数异常：例程多半已跑完并把控制器停在 inactive，先尽
            # 力拉回可用状态，再把真相抛给上层。
            self._reactivate_gripper_controllers(best_effort=True)
            raise
        self._reactivate_gripper_controllers(best_effort=False)
        print("[gripper-zero] 控制器已再激活，闭合验证", flush=True)

        self._enqueue_grippers(close_position, close_position, force=True)
        close_deadline = time.monotonic() + self._CLOSE_TIMEOUT_S
        settled = self._wait_grippers_settled(close_deadline, min_run_s=0.0)
        state = self.get_state()
        result = {}
        for side in ("left", "right"):
            arm = getattr(state, side)
            position = float(arm.gripper)
            result[side] = {
                "stop_position": position,
                "stop_effort": float(getattr(arm, "gripper_effort", 0.0)),
                "within_band": abs(position - close_position) <= close_band_rad,
                "settled_position": float(settled[side]),
            }
        print(
            "[gripper-zero] 闭合验证: "
            + " ".join(
                f"{side}=pos:{r['stop_position']:+.3f}/"
                f"cur:{r['stop_effort']:+.2f}A/"
                f"{'ok' if r['within_band'] else 'OUT'}"
                for side, r in result.items()),
            flush=True,
        )
        return result

    def _wait_grippers_settled(
        self,
        deadline_s: float,
        *,
        min_run_s: float = 0.0,
        since: float | None = None,
    ) -> dict:
        """轮询夹爪反馈直到双侧位置连续 _SETTLE_SAMPLES 拍不动。

        ``min_run_s`` 自 ``since``（缺省本轮开始）起算：厂商例程压止阶段位置
        被硬件停点钉死，纯位置判稳会把「还在写零点」误判成完成，故设最短等
        待跨过例程全程。返回 ``{"left": pos, "right": pos}``；超时抛
        RuntimeError。
        """
        base = time.monotonic() if since is None else float(since)
        last = {"left": None, "right": None}
        stable = 0
        poll_s = 0.4
        while time.monotonic() < deadline_s:
            time.sleep(poll_s)
            state = self.get_state()
            current = {
                "left": float(state.left.gripper),
                "right": float(state.right.gripper),
            }
            if time.monotonic() - base < min_run_s:
                last = current
                continue
            if all(
                last[side] is not None
                and abs(current[side] - last[side]) <= self._SETTLE_EPS_RAD
                for side in ("left", "right")
            ):
                stable += 1
                if stable >= self._SETTLE_SAMPLES:
                    return current
            else:
                stable = 0
            last = current
        raise RuntimeError(
            "抓夹位置未在时限内归稳 "
            f"(last={{{', '.join(f'{k}: {v}' for k, v in (last or {}).items())}}})"
        )

    def _reactivate_gripper_controllers(self, *, best_effort: bool) -> None:
        """把厂商例程停掉的两侧 gripper_controller 拉回 active。"""
        try:
            self._switch_ros_controllers(
                activate=list(_GRIPPER_CONTROLLERS), deactivate=[])
        except Exception as exc:  # noqa: BLE001
            if not best_effort:
                raise RuntimeError(
                    f"抓夹控制器再激活失败: {type(exc).__name__}: {exc}"
                ) from exc
            print(f"[gripper-zero] 控制器再激活失败（best-effort）: {exc}",
                  flush=True)
