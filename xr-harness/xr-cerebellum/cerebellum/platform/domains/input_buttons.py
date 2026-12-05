#!/usr/bin/env python3
"""实体输入域（2026-09 从 server.py 平移）：

* 按键映射：手柄/摇操器的 topic+field（env 可换成 sw1~sw4）与弹窗确认/取消两键
* 按下沿：_RisingEdgeButton 去抖 + 浏览器消费的按下沿信箱（_physical_button_*）
* 按键分发：_takeover_button_toggle → 接管切换；_human_button_action → 完成/失败/犯错/纠偏
* 弹窗：_human_dialog_payload 开关浏览器模态并同步 pause owner；弹窗内实体键走 button_seq
* Adapter 输入订阅：_start_takeover_button_listener 常驻线程（main 里拉起）

保留 main 的模块边界；凡是要读 server 的模块级状态/工具/常量（_human_dialog / _state_lock /
_takeover / _snapshot / _emit_system_event / _TAKEOVER_REPLAY_* …）一律经 _srv() 延迟取
——server 会 import 本模块，模块级反向依赖会成环；延迟取同时保住补丁语义（测试
patch server._snapshot / server._human_button_action 继续生效）。

本模块的再导入放在 server.py 的**最后一段**旧位置：_takeover_button_status 这张表在
导入期就要读 _HUMAN_STREAK_WINDOW_S / _TAKEOVER_REPLAY_* ，而它们在本文件里位于首段
之后——放首段会 AttributeError。_extract_lib 的自证 3 就是拦这个的。"""

import math
import os
import queue
import threading
import time

import human_interaction

__all__ = [
    '_TAKEOVER_BUTTON_TOPIC',
    '_TAKEOVER_BUTTON_FIELD',
    '_COMPLETE_BUTTON_FIELD',
    '_ERROR_BUTTON_FIELD',
    '_MISTAKE_BUTTON_FIELD',
    '_DIALOG_CONFIRM_BUTTON_FIELD',
    '_DIALOG_CANCEL_BUTTON_FIELD',
    '_TAKEOVER_BUTTON_ENABLED',
    '_takeover_button_lock',
    '_takeover_button_action_lock',
    '_takeover_button_status',
    '_physical_button_event_lock',
    '_physical_button_event',
    '_physical_button_events',
    '_record_physical_button',
    '_physical_button_snapshot',
    '_physical_button_events_snapshot',
    '_clear_physical_button_events',
    '_human_dialog_button',
    '_human_dialog_payload',
    '_human_button_action',
    '_RisingEdgeButton',
    '_takeover_button_toggle',
    '_msg_stamp_unix_ms',
    '_operator_input_target',
    '_adapter_input_target',
    '_rap_operator_input_target',
    '_adapter_input_status',
    '_rap_input_status',
    '_handle_adapter_input',
    '_start_takeover_button_listener',
]

# Judgment actions the operator-handle edge path can emit.  Aliases may only
# produce these three; correction/cancel/takeover are never available here.
_JUDGMENT_ACTIONS = ("complete", "error", "mistake")


def _srv():
    """The server module itself (lazy: the host imports this module)."""
    import sys

    return sys.modules['server']


_TAKEOVER_BUTTON_TOPIC = os.environ.get(
    "CEREBELLUM_TAKEOVER_BUTTON_TOPIC", "input.joystick.right").strip()
_TAKEOVER_BUTTON_FIELD = os.environ.get(
    "CEREBELLUM_TAKEOVER_BUTTON_FIELD", "joy_button").strip()
# RAP desktop publishes the handle press as "joy_button"; legacy adapters may
# rename it to "takeover". Accept both under the default mapping.
_TAKEOVER_BUTTON_ALIASES = {_TAKEOVER_BUTTON_FIELD}
if _TAKEOVER_BUTTON_FIELD in {"joy_button", "takeover"}:
    _TAKEOVER_BUTTON_ALIASES.update({"joy_button", "takeover"})
_COMPLETE_BUTTON_FIELD = os.environ.get(
    "CEREBELLUM_COMPLETE_BUTTON_FIELD", "sw2").strip()
_ERROR_BUTTON_FIELD = os.environ.get(
    "CEREBELLUM_ERROR_BUTTON_FIELD", "sw1").strip()
_MISTAKE_BUTTON_FIELD = os.environ.get(
    "CEREBELLUM_MISTAKE_BUTTON_FIELD", "sw3").strip()
# Dialog mappings are intentionally independent from the normal judgment map.
# Keep these defaults fixed to the operator contract even when normal mappings
# are customized through environment variables.
_DIALOG_CONFIRM_BUTTON_FIELD = "sw2"
_DIALOG_CANCEL_BUTTON_FIELD = "sw1"

# Device names and controls have no task semantics in System0. Bind them here.
_INPUT_EXECUTION_DEVICE = os.environ.get("CEREBELLUM_INPUT_EXECUTION_DEVICE", "left_joystick")
_INPUT_JUDGMENT_DEVICE = os.environ.get("CEREBELLUM_INPUT_JUDGMENT_DEVICE", "right_joystick")
_legacy_replay_axis = os.environ.get(
    "CEREBELLUM_TAKEOVER_REPLAY_AXIS_FIELD", "").strip()
_INPUT_REPLAY_AXIS = os.environ.get(
    "CEREBELLUM_INPUT_REPLAY_AXIS",
    {"joystick_x": "x", "joystick_y": "y"}.get(_legacy_replay_axis, "auto"),
).strip().lower()
if _INPUT_REPLAY_AXIS not in {"auto", "x", "y", "trigger"}:
    _INPUT_REPLAY_AXIS = "auto"


_TAKEOVER_BUTTON_ENABLED = os.environ.get(
    "CEREBELLUM_TAKEOVER_BUTTON_ENABLED", "true").strip().lower() \
    not in {"0", "false", "no", "off"}
try:
    _RAP_JOYSTICK_RATE_HZ = max(1.0, min(100.0, float(os.environ.get(
        "CEREBELLUM_RAP_JOYSTICK_RATE_HZ", "100"))))
except ValueError:
    _RAP_JOYSTICK_RATE_HZ = 100.0
_takeover_button_lock = threading.Lock()
_takeover_button_action_lock = threading.Lock()
_takeover_button_status = {
    "enabled": _TAKEOVER_BUTTON_ENABLED,
    "ready": False,
    "topic": "Adapter/StreamInputs",
    "field": _TAKEOVER_BUTTON_FIELD,
    "input_mode": None,
    "complete_field": _COMPLETE_BUTTON_FIELD,
    "error_field": _ERROR_BUTTON_FIELD,
    "mistake_field": _MISTAKE_BUTTON_FIELD,
    "dialog_confirm_field": _DIALOG_CONFIRM_BUTTON_FIELD,
    "dialog_cancel_field": _DIALOG_CANCEL_BUTTON_FIELD,
    "streak_window_s": _srv()._HUMAN_STREAK_WINDOW_S,
    "replay_axis_field": _INPUT_REPLAY_AXIS,
    "replay_axis_invert": _srv()._TAKEOVER_REPLAY_AXIS_INVERT,
    "replay_deadzone": _srv()._TAKEOVER_REPLAY_DEADZONE,
    "replay_axis_timeout_s": _srv()._TAKEOVER_REPLAY_AXIS_TIMEOUT_S,
    "debounce_s": _srv()._TAKEOVER_BUTTON_DEBOUNCE_S,
    "error": None,
    # F5.2: 最近一次实体按压的 ROS header.stamp（ms；None=消息无头戳）。
    "last_pressed_unix_ms": None,
    "last_event_at": None,
    "last_result": None,
    "quick_trigger": {
        "left_topic": "master_gripper.left.trigger",
        "right_topic": "master_gripper.right.trigger",
        "ready": False,
        "last_event_at": None,
        "last_result": None,
    },
}
# A small edge mailbox for the browser.  It is intentionally separate from the
# dialog mailbox: idle SW1/SW2 presses must be observable so the execution-mode
# UI can implement a double-click gesture, while dialog/human-judge handling
# continues to consume its existing semantic events.
_physical_button_event_lock = threading.Lock()
_physical_button_event = {"seq": 0, "button": None, "source": None, "at": None}
_physical_button_events = []

# System0 input streams must remain drainable while a takeover transition waits
# for the motion hold/teleoperation handshake.  Running that transition inline
# used to stop reading the stream; its bounded upstream queue could then reset,
# making quick physical clicks appear to be ignored.  Keep one small serial
# action queue so every accepted rising edge is handled in order without
# blocking axes or release samples.
_takeover_button_queue: queue.Queue[int | None] = queue.Queue(maxsize=8)
_takeover_button_worker_lock = threading.Lock()
_takeover_button_worker_thread: threading.Thread | None = None

# Latest replay axis sample per physical device.  Aggregating fresh samples
# lets either hand controller scrub the cursor and tolerates controllers whose
# mounted horizontal direction is published as y rather than x.
_replay_axis_samples: dict[str, tuple[float, float]] = {}


def _record_physical_button(button: str, *, source: str = "left") -> None:
    """Publish a physical execution-button edge to the browser mailbox.

    The mailbox is consumed only by the left-gripper run controls. Right
    joystick judgment/takeover edges remain visible in status but must not be
    interpreted by the WebUI as SW1/SW2 run gestures.
    """
    source = str(source or "unknown").strip().lower()
    with _physical_button_event_lock:
        _physical_button_event["seq"] += 1
        _physical_button_event["button"] = str(button)
        _physical_button_event["source"] = source
        _physical_button_event["at"] = time.time()
        _physical_button_events.append(dict(_physical_button_event))
        del _physical_button_events[:-32]
    # 「按钮按下、按了谁」：实体手柄的每一次边沿都进统一事件流（含来源与序号）。
    _srv()._emit_system_event("input.button", f"实体按钮 {button} 按下（{source}）",
                       button=str(button), source_name=source,
                       seq=_physical_button_event["seq"])


def _physical_button_snapshot() -> dict:
    with _physical_button_event_lock:
        return dict(_physical_button_event)


def _physical_button_events_snapshot() -> list[dict]:
    with _physical_button_event_lock:
        return [dict(item) for item in _physical_button_events]


def _clear_physical_button_events() -> None:
    """Drop queued edges when the selected operator-input source changes."""
    with _physical_button_event_lock:
        _physical_button_events.clear()
        _physical_button_event.update(button=None, source=None, at=None)


def _human_dialog_button(action):
    """Record one dialog-local hardware action for the browser to consume."""
    with _srv()._human_dialog_lock:
        if not _srv()._human_dialog["open"] or not _srv()._human_dialog.get("task_id"):
            return False
        _srv()._human_dialog["button_seq"] += 1
        _srv()._human_dialog["button_action"] = str(action)
        _srv()._human_dialog["button_at"] = time.time()
        return True


def _human_dialog_payload(open_, kind=None, task_id=None):
    """Open/close a browser dialog and synchronize its modal pause owner."""
    open_ = bool(open_)
    kind = str(kind or "").strip().lower() or None
    task_id = str(task_id or "").strip() or None
    if open_ and kind not in {"correction", "error", "takeover", "complete_reason"}:
        return {"ok": False, "error": "弹窗类型需为 correction、error、takeover 或 complete_reason"}, 400
    snap = _srv()._snapshot()
    active_task = snap.get("active_task_id")
    if open_ and (not task_id or task_id != active_task):
        return {"ok": False, "error": "当前任务已变化，无法绑定弹窗"}, 409
    with _srv()._human_dialog_lock:
        prior_task = _srv()._human_dialog.get("task_id")
        prior_open = bool(_srv()._human_dialog.get("open"))
        prior_kind = _srv()._human_dialog.get("kind")
        prior_snapshot = dict(_srv()._human_dialog)
    # 幂等短路：本来就关着、又收到关闭请求 —— 控制台每个快照轮询都会同步一次
    # 「弹窗已关」（App/CurrentTaskCard 的 dialog 同步 watch），不动状态、不发事件。
    # 2026-09-11 实测：前端那个 watch 的源写成了「每次求值返回新数组」，于是每拍
    # 轮询都 POST 一次关闭，一次 50 秒的 run 里灌进 430 条「关闭弹窗」把事件流刷屏。
    if not open_ and not prior_open:
        return {"ok": True, "dialog": prior_snapshot}, 200
    # 状态真的变了才进事件流：同状态重复同步（反复打开同一 kind）不再刷屏。
    dialog_changed = (
        prior_open != open_
        or (prior_kind if open_ else None) != (kind if open_ else None)
        or (prior_task if open_ else None) != (task_id if open_ else None)
    )
    try:
        # takeover（modal 接管理由）弹窗只同步 SW1/SW2 弹窗语义给实体键——悬停
        # 归接管门的 sentinel 管（/takeover 时已落），dialog pause owner 只服务
        # 纠偏/失败原因弹窗；跳过后关闭顺序不同也不会误删接管悬停。
        if open_:
            if prior_open and prior_task and prior_task != task_id \
                    and prior_kind != "takeover":
                _srv()._pause_release_owner(prior_task, "dialog")
            if kind != "takeover":
                _srv()._pause_acquire_owner(task_id, "dialog")
        elif prior_task and prior_kind != "takeover":
            _srv()._pause_release_owner(prior_task, "dialog")
    except OSError as exc:
        return {"ok": False, "error": f"弹窗暂停同步失败: {exc}"}, 500
    with _srv()._human_dialog_lock:
        _srv()._human_dialog.update({
            "open": open_, "kind": kind if open_ else None,
            "task_id": task_id if open_ else None,
            "button_action": None, "button_at": None,
        })
        dialog = dict(_srv()._human_dialog)
    if dialog_changed:
        _srv()._emit_system_event(
            "ui.dialog",
            ("打开" if open_ else "关闭") + f"弹窗（{dialog.get('kind') or kind or '-'}）",
            open=bool(open_), dialog_kind=dialog.get("kind") or kind)
    return {"ok": True, "dialog": dialog}, 200


def _human_button_action(action: str, *, pause: bool = True,
                         source: str = "button",
                         pressed_at_unix_ms: int | None = None) -> None:
    """实体手柄的判定/纠偏按键（与网页 /verdict、/human/assist 同一状态机）。
    pressed_at_unix_ms 仅留档（header.stamp 折算，见 _takeover_button_toggle）
    ——判定事件走各自链路的时钟，不在此改写。"""
    snap = _srv()._snapshot(); task_id = snap.get("active_task_id")
    if pressed_at_unix_ms:
        with _takeover_button_lock:
            _takeover_button_status["last_pressed_unix_ms"] = int(
                pressed_at_unix_ms)
    plan_view = snap.get("active_plan")
    key_step = plan_view.get("active") if isinstance(plan_view, dict) else None
    # 规则判定头与 Link 同款走 /human/assist 通道（本 run 开过人工辅助才被
    # 服务端受理——_human_assist_payload 的 active_human_assist 门）。
    if task_id and snap.get("active_watcher_type") in ("vlm", "human", "rules"):
        # 人工 Watcher 的实体完成判定必须复用网页 /verdict：这里包含 confirm_n
        # 连判、Plan complete 推进、末步才终局等完整状态机。
        if snap.get("active_watcher_type") == "human" and action == "complete":
            # 手柄连击同样防复计到旧步：随键随带触发时刻看到的活动子步序号；
            # 上一次按键已同步推进后，本次的晚到按键按 stale 幂等丢弃。
            # 理由不外灌占位词：按钮/接管按其自身语义记账，没有理由理由栏就
            # 保持空（事件原因由消费侧按状态回落标准文案）。「完成必须填理由」
            # 开 = 与网页同走空理由 pending；关（缺省）= 硬键直接确认终局。
            # 底稿（真人按键 / 接管等效触发）由 drop 的 source 机读字段承载，
            # 不走 reason 文本——回看据此标「接管触发」，与理由互不混淆。
            payload, code = _srv()._verdict_payload(action, "", step=key_step,
                                             source=source)
            with _takeover_button_lock:
                _takeover_button_status["last_event_at"] = time.time()
                _takeover_button_status["last_result"] = str(payload.get("verdict") or payload.get("note") or payload.get("error") or code)
            print(f"[watcher-button] {action} -> {payload.get('verdict') or payload.get('note') or payload.get('error') or code}", flush=True)
            return
        # error 与网页「✗ 判定失败」同走 /human/assist 路径。理由恒空——不外
        # 灌「手柄按钮触发」「接管触发」这类占位词：必填开 = 空理由进
        # pending_reason（机械臂悬停、网页按快照被动弹原因框，理由随「确认」
        # 提交才形成终局）；必填关（缺省）= 硬键直接终局，理由栏保持空。真人
        # 按键 / 接管等效触发的底稿一律走 drop 的 source 机读字段。
        payload, code = _srv()._human_assist_payload(
            action, "", source=source,
            # AI+human-assist also stamps the displayed Plan step.  Without
            # this fence, the second rising edge of a physical double-click
            # could be mistaken for the first judgment of the next step while
            # the UI snapshot is still catching up.
            step=key_step)
    else:
        payload, code = {"ok": False, "error": "no active watcher"}, 409
    with _takeover_button_lock:
        _takeover_button_status["last_event_at"] = time.time()
        _takeover_button_status["last_result"] = str(payload.get("action") or payload.get("error") or code)
    print(f"[watcher-button] {action} -> {payload.get('action') or payload.get('error') or code}", flush=True)
    _srv()._emit_system_event(
        "input.judgment",
        "实体按键判定 " + str(action) + " → " + str(
            payload.get("action") or payload.get("error") or code),
        action=action, source_name=source, code=int(code),
        confirmed=payload.get("confirmed"), streak=payload.get("streak"),
        need=payload.get("need"), step=payload.get("active_step"))


class _RisingEdgeButton:
    """启动安全的按下沿 + 防抖门；首帧只建基线，不在服务重启时误触发。"""

    def __init__(self, debounce_s: float):
        self.debounce_s = max(0.0, float(debounce_s))
        self.initialized = False
        self.pressed = False
        self.last_fire = float("-inf")

    def update(self, pressed: bool, now: float | None = None) -> bool:
        pressed = bool(pressed)
        now = time.monotonic() if now is None else float(now)
        if not self.initialized:
            self.initialized = True
            self.pressed = pressed
            return False
        rising = pressed and not self.pressed
        self.pressed = pressed
        if not rising or now - self.last_fire < self.debounce_s:
            return False
        self.last_fire = now
        return True


def _takeover_button_toggle(pressed_at_unix_ms: int | None = None) -> None:
    """实体键与页面共用唯一状态机；后台执行避免阻塞 ROS 订阅回调。

    pressed_at_unix_ms 是本次按压的 ROS 消息 header.stamp 折算毫秒（见
    _msg_stamp_unix_ms）——落进 takeover.jsonl 的物理按压时刻；None = 该
    消息无头戳或入口不是实体键。"""
    if not _takeover_button_action_lock.acquire(blocking=False):
        return
    try:
        snap = _srv()._snapshot()
        if (snap.get("active_watcher_type") == "human"
                and snap.get("active_execution_scheme") == "manual"):
            # 人工遥操 run 已经持有机械臂驱动权，摇杆按键直接作为 mistake
            # 进入暂停/纠偏状态，不再重复请求一次 takeover。
            _srv()._human_button_action("mistake", pause=False, source="takeover",
                                 pressed_at_unix_ms=pressed_at_unix_ms)
            return
        payload, code = _srv()._takeover_payload(
            source="physical_button",
            pressed_at_unix_ms=pressed_at_unix_ms)
        result = str(payload.get("takeover") or payload.get("error") or code)
        with _takeover_button_lock:
            _takeover_button_status["last_event_at"] = time.time()
            _takeover_button_status["last_result"] = result
        if code == 200:
            # 接管等效判定（系统设置 · 接管，缺省关）：开 = 接管成功同时按选定
            # 判定状态同记一笔人工判定（等效网页按下该判定键——硬件入口与网页
            # 判定入口在时间轴上保持同一语义），事件底稿标 source=takeover，
            # 回看可分辨「接管触发」；关 = 接管只是接管，标识不挂判定。
            if result in {"requested", "active"}:
                snap = _srv()._snapshot()
                equivalent = _srv()._takeover_judge_equivalent_target(snap)
                if equivalent and (snap.get("active_watcher_type") == "human"
                                   or snap.get("active_human_assist")):
                    _srv()._human_button_action(equivalent, pause=False,
                                         source="takeover")
            print(
                f"[takeover-button] 实体键切换成功: {result}",
                flush=True,
            )
        else:
            # 空闲/人工任务时按键是安全 no-op；保留状态供 /status 排查，
            # 不把它升级为服务错误。
            print(
                f"[takeover-button] 本次按键未切换 ({code}): {result}",
                flush=True,
            )
    except Exception as exc:  # noqa: BLE001
        with _takeover_button_lock:
            _takeover_button_status["last_event_at"] = time.time()
            _takeover_button_status["last_result"] = (
                f"{type(exc).__name__}: {exc}")
        print(
            f"[takeover-button] 切换异常: {type(exc).__name__}: {exc}",
            flush=True,
        )
    finally:
        _takeover_button_action_lock.release()


def _takeover_button_worker() -> None:
    while True:
        pressed_at_unix_ms = _takeover_button_queue.get()
        try:
            _srv()._takeover_button_toggle(pressed_at_unix_ms)
        finally:
            _takeover_button_queue.task_done()


def _queue_takeover_button_toggle(pressed_at_unix_ms: int | None = None) -> None:
    """Queue one physical click without blocking the System0 input stream."""
    global _takeover_button_worker_thread
    with _takeover_button_worker_lock:
        if (_takeover_button_worker_thread is None
                or not _takeover_button_worker_thread.is_alive()):
            _takeover_button_worker_thread = threading.Thread(
                target=_takeover_button_worker,
                name="takeover-button-actions",
                daemon=True,
            )
            _takeover_button_worker_thread.start()
    try:
        _takeover_button_queue.put_nowait(pressed_at_unix_ms)
    except queue.Full:
        # Eight unhandled clicks already represent several contradictory mode
        # changes.  Preserve the live input stream and make the overload
        # visible in status instead of blocking it again.
        with _takeover_button_lock:
            _takeover_button_status["last_event_at"] = time.time()
            _takeover_button_status["last_result"] = "实体接管按键队列已满"


def _event_replay_axis(axes: dict) -> float:
    """Map a standard input sample to the replay axis.

    ``auto`` accepts both x/y because the two Desktop hand-controller mounts
    expose the physical left/right direction on different ROS axes across
    hardware revisions.  Explicit x/y/trigger remains available by env for a
    System0 with a fixed control contract.
    """
    if _INPUT_REPLAY_AXIS != "auto":
        return float(axes.get(_INPUT_REPLAY_AXIS, 0.0))
    candidates = (float(axes.get("x", 0.0)), float(axes.get("y", 0.0)))
    return max(candidates, key=abs)


def _update_replay_axis(device: str, event: dict) -> float:
    now = time.monotonic()
    axis = _event_replay_axis(event["axes"])
    if event["buttons"].get(_TAKEOVER_BUTTON_FIELD):
        axis = 0.0
    _replay_axis_samples[device] = (axis, now)
    fresh = [
        value for value, sampled_at in _replay_axis_samples.values()
        if now - sampled_at <= _srv()._TAKEOVER_REPLAY_AXIS_TIMEOUT_S
    ]
    axis = max(fresh, key=abs) if fresh else 0.0
    if _srv()._TAKEOVER_REPLAY_AXIS_INVERT:
        axis = -axis
    return 0.0 if abs(axis) < _srv()._TAKEOVER_REPLAY_DEADZONE else axis


def _msg_stamp_unix_ms(msg) -> int | None:
    """ROS 消息 header.stamp → unix 毫秒；无 header/零戳/非有限 → None。

    F5.2（replay-alignment-audit.md 症状 3）：Joystick 等实体输入消息自带
    硬件侧打的消息头戳，比平台受理时刻更接近操作员手上的物理动作。ROS 约定
    stamp 未设置时 sec=nanosec=0——视为无戳，绝不当 1970 年用。跨机部署时
    该戳与平台不同钟域，仅在同机（默认部署）作物理按压时刻采信。"""
    header = getattr(msg, "header", None)
    stamp = getattr(header, "stamp", None)
    if stamp is None:
        return None
    try:
        sec = int(getattr(stamp, "sec", 0) or 0)
        nanosec = int(getattr(stamp, "nanosec", 0) or 0)
    except (TypeError, ValueError):
        return None
    if sec <= 0 and nanosec <= 0:
        return None
    return sec * 1000 + nanosec // 1_000_000




def _operator_input_target():
    """Resolve operator input from the *master* machine, never the executor.

    Split master/slave setups put the physical handles on the master while the
    selected executor may be a simulator. Legacy adapters still advertise
    ``inputs.available``; unified RAP runtimes advertise joystick state
    capabilities instead.
    """
    from rap_operator_inputs import choose_operator_input
    with _srv().SYSTEM0_LOCK:
        return choose_operator_input(
            _srv()._system0,
            _srv().SYSTEM0_BY_ID,
            _srv()._system0_motion_addr,
            _srv()._system0_observation_key,
        )


def _adapter_input_target():
    key, mode, address, _targets = _operator_input_target()
    return key, address if mode == "adapter" else None


def _rap_operator_input_target():
    key, mode, address, targets = _operator_input_target()
    if mode != "rap_state":
        return key, None, []
    return key, address, targets


def _set_input_status(ready, error, mode):
    with _srv()._takeover_button_lock:
        _srv()._takeover_button_status.update(
            ready=ready,
            error=error,
            input_mode=mode,
            topic="State.Read" if mode == "rap_state" else "Adapter/StreamInputs",
            field="buttons" if mode == "rap_state" else "takeover",
        )


def _adapter_input_status(ready, error):
    if _operator_input_target()[1] == "adapter":
        _set_input_status(ready, error, "adapter")


def _rap_input_status(ready, error):
    if _operator_input_target()[1] == "rap_state":
        _set_input_status(ready, error, "rap_state")


def _resolved_judgment_actions(rising, bindings):
    """Map raw rising button fields to at most one host judgment action each.

    The canonical host bindings are consulted first.  Declarative aliases are
    then consulted only for fields that are *not* one of those canonical
    bindings, and only through the host-owned ``operator_input`` channel.  A
    single raw field therefore cannot emit both its canonical action and a
    provider alias; a duplicate target from two fields is collapsed to one
    judgment event.

    Takeover is a raw-field decision.  Every configured takeover spelling is
    reserved for the takeover toggle, so it never resolves to a canonical
    judgment or a package alias here -- even when an ``error``/``confirm``
    binding happens to use the same field name.  Other raw edges in the same
    sample are resolved normally.
    """
    if not rising:
        # Most 100 Hz handle samples have no rising edge.  Do not touch the
        # registry/alias table for them.
        return {}
    available = set(rising) - _TAKEOVER_BUTTON_ALIASES
    if not available:
        return {}
    resolved: dict[str, str] = {}
    for action in _JUDGMENT_ACTIONS:
        button = bindings[action]
        if button in available:
            resolved[action] = button
    canonical_fields = {str(value).casefold() for value in bindings.values()}
    canonical_fields.update(
        str(token).casefold() for token in _TAKEOVER_BUTTON_ALIASES)
    alias_tokens = [token for token in available
                    if str(token).casefold() not in canonical_fields]
    if not alias_tokens:
        return resolved
    srv = _srv()
    resolve = getattr(srv, "_human_input_aliases", None)
    channel = getattr(srv, "HUMAN_INPUT_OPERATOR_CHANNEL", "operator_input")
    aliases = resolve(channel) if callable(resolve) else {}
    if not aliases:
        return resolved
    for token in sorted(alias_tokens):
        target = aliases.get(str(token).casefold())
        if target in _JUDGMENT_ACTIONS and target not in resolved:
            resolved[target] = token
    return resolved


def _handle_adapter_input(key, event):
    # One serial worker preserves modal/edge ordering. Re-check at dispatch time
    # so an event queued by a previous adapter can never act on the new one.
    with _srv()._SYSTEM0_INPUT_LOCK:
        if _srv()._adapter_input_target()[0] != key:
            return
        device = event["source"]
        source = ("execution" if device == _INPUT_EXECUTION_DEVICE else
                  "judgment" if device == _INPUT_JUDGMENT_DEVICE else None)
        if source is None:
            return
        bindings = {"takeover": _TAKEOVER_BUTTON_FIELD, "complete": _COMPLETE_BUTTON_FIELD,
                    "error": _ERROR_BUTTON_FIELD, "mistake": _MISTAKE_BUTTON_FIELD,
                    "confirm": _DIALOG_CONFIRM_BUTTON_FIELD, "cancel": _DIALOG_CANCEL_BUTTON_FIELD}
        raw_rising = set(event["rising"])
        # Takeover is a raw-field decision.  On the judgment handle its raw
        # edge is reserved before any action lookup: a custom takeover field
        # that collides with error/confirm/cancel must toggle takeover and not
        # also emit that judgment.  Execution and other independent raw edges
        # in the same sample keep their historical mapping.
        takeover_rising = (_TAKEOVER_BUTTON_ALIASES & raw_rising
                           if source == "judgment" else set())
        judgment_rising = raw_rising - takeover_rising
        rising = {action for action, button in bindings.items()
                  if button in raw_rising}
        with _srv()._human_dialog_lock:
            modal = _srv().human_interaction.joystick_dialog_swallows(
                bool(_srv()._human_dialog.get("open")), _srv()._human_dialog.get("kind"))
        if modal:
            for action in ("confirm", "cancel"):
                if bindings[action] in judgment_rising:
                    _srv()._human_dialog_button(action)
            return
        if source == "execution":
            for action in ("complete", "error"):
                if action in rising:
                    _srv()._record_physical_button(action, source="execution")
        else:
            timestamp = event.get("timestamp_unix_ms")
            if takeover_rising:
                _srv()._record_physical_button("takeover", source="judgment")
                _queue_takeover_button_toggle(timestamp)
            canonical_fields = {str(value).casefold()
                                for value in bindings.values()}
            for action, button in _resolved_judgment_actions(
                    judgment_rising, bindings).items():
                # Keep the historical mailbox label for canonical bindings
                # (complete/error/mistake); a package-only field is recorded by
                # its real raw name.
                label = (action if str(button).casefold() in canonical_fields
                         else button)
                _srv()._record_physical_button(label, source="judgment")
                _srv()._human_button_action(action, pressed_at_unix_ms=timestamp)
        with _srv()._state_lock:
            replaying = _srv()._takeover.get("phase") == "replay"
        if replaying:
            axis = _update_replay_axis(device, event)
            _srv()._takeover_replay_axis_sender_update(axis)
        else:
            _replay_axis_samples.clear()


class _CombinedInputClient:
    def __init__(self, *clients):
        self.clients = clients

    def close(self):
        for client in self.clients:
            try:
                client.close()
            except Exception:
                pass


def _start_takeover_button_listener():
    if not _srv()._TAKEOVER_BUTTON_ENABLED:
        return None
    from adapter_inputs import AdapterInputClient
    from rap_operator_inputs import RapOperatorInputClient

    def route_adapter(key, event):
        if _operator_input_target()[1] == "adapter":
            _srv()._handle_adapter_input(key, event)

    def route_rap(key, event):
        if _operator_input_target()[1] == "rap_state":
            _srv()._handle_adapter_input(key, event)

    neutral = _srv()._takeover_replay_axis_sender_stop
    debounce = _srv()._TAKEOVER_BUTTON_DEBOUNCE_S
    adapter = AdapterInputClient(
        _srv()._adapter_input_target, route_adapter, _srv()._adapter_input_status,
        neutral, debounce)
    rap = RapOperatorInputClient(
        _srv()._rap_operator_input_target, route_rap, _srv()._rap_input_status,
        neutral, rate_hz=_RAP_JOYSTICK_RATE_HZ, debounce_s=debounce)
    return _CombinedInputClient(adapter, rap)
