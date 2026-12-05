"""Wall-X 统一模型服务（WebSocket + msgpack）——与旧 harrix-msgpack 并存的第二种传输。

为什么单独一个模块
------------------
以前是一台机器自己部署模型、自己 ws 直连，观测/回包的形状都按"某台机的习惯"写死
（`follow1_pos` / `pred.follow1_pos`）。统一服务化之后，服务端有了**自己的线上契约**：

  入参（客户端 -> 服务端，每轮一帧）
    state        必填，本体状态字典；服务端读 follow_left/right_* 或 follow1/2_pos
    views        必填，三路相机；键名 camera_front/camera_left/camera_right
                 （也接受 face_view / left_wrist_view / right_wrist_view）
    instruction  必填，字符串或长度 1 的字符串数组
    policy_mode / flow_init_noise / use_rtc / prev_action_chunk / inference_delay
    / num_flow_steps / rtc_mode  —— 可选

  出参（服务端 -> 客户端）
    follow1_pos / follow2_pos   [32,7] 绝对末端位姿（x,y,z,rx,ry,rz,gripper）
    predict_action_norm         [1,32,26] 归一化原始输出
    usage / metainfo_echo / server_timing / action_pred（RTC 时）

**兼容策略**：新增 transport 名 `wallx-unified`，旧的 harrix-msgpack / openpi-* 一行不动，
机型配置里选哪个就走哪条。统一服务比旧服务在语义上多了三件事，本模块负责把它们
翻译成平台内部既有的 14 维动作块：

  1. **rot6d -> euler**：服务端 state/policy 内部用 6D 旋转表示，回包 follow*_pos 明确是
     euler(rx,ry,rz)，但 predict_action_norm 是 6D——涉及它时必须显式转换，不许猜；
  2. **26 维状态**：底盘速度 3 / 升降 1 / 头部 2 本平台不发送，服务端补 0；这里如实
     不发送并记录，**不伪造**；
  3. **RTC**：use_rtc 需要 prev_action_chunk + inference_delay，形状/语义不符直接报错，
     绝不静默退化成非 RTC。
"""

from __future__ import annotations

import base64
import math
from collections.abc import Mapping, Sequence
from typing import Any

#: 服务的 transport 名（写进 vla_backends 条目的 transport 字段）。
UNIFIED_TRANSPORT = "wallx-unified"

#: 服务端接受的相机键名（第一组是本平台默认，第二组是别名）。
UNIFIED_VIEW_KEYS = ("camera_front", "camera_left", "camera_right")
UNIFIED_VIEW_ALIASES = ("face_view", "left_wrist_view", "right_wrist_view")

#: 出参里两臂动作的键。
UNIFIED_LEFT_KEY = "follow1_pos"
UNIFIED_RIGHT_KEY = "follow2_pos"

#: 26 维本体感觉里本平台**不发送**的维度（服务端补 0，且不写进状态字符串）。
UNIFIED_UNSENT_DIMS = {
    "velocity_decomposed": 3,   # 底盘速度
    "height": 1,                # 升降
    "head_actions": 2,          # 头部
}


#: follow1_pos / follow2_pos 实际是 **[33, 7]**，不是文档写的 [32, 7] ——
#: 第 0 行就是**当前姿态回显**（与请求 state 逐位相等），后 32 行才是动作。
#: 因此 `skip_first_step=True` 才是默认（与 harrix 同口径），且解码时不做 32 行硬断言：
#: 服务端换 checkpoint（如非 echo 型）时步数可能变，硬断言会把好服务判死。
UNIFIED_DOCUMENTED_STEPS = 32
UNIFIED_OBSERVED_STEPS = 33


class UnifiedProtocolError(RuntimeError):
    """统一服务契约不符（入参/出参形状）。调用方应把它当**推理失败**处理。"""

    def __init__(self, message: str, *, field: str = ""):
        super().__init__(message)
        self.field = field


# ---------------------------------------------------------------------------
# 观测编码：平台内部 state/views -> 统一服务入参
# ---------------------------------------------------------------------------


def _b64_images(views: Mapping[str, Any]) -> dict[str, str]:
    """三路相机 -> base64 字符串。

    服务端按值的类型解码：str=base64、bytes=JPEG/PNG、uint8=已解码 RGB。
    平台内部 views 已经是 base64 字符串（harrix 同款），这里原样透传，
    只做"缺路/空值"的显式报错——缺一路就构建不出合法入参，不能猜。
    """
    out: dict[str, str] = {}
    for canonical, alias in zip(UNIFIED_VIEW_KEYS, UNIFIED_VIEW_ALIASES):
        value = views.get(canonical, views.get(alias))
        if value is None:
            raise UnifiedProtocolError(
                f"统一服务要求三路相机，缺少 {canonical}（或别名 {alias}）", field="views")
        if isinstance(value, (bytes, bytearray)):
            out[canonical] = base64.b64encode(bytes(value)).decode("ascii")
        elif isinstance(value, str) and value.strip():
            out[canonical] = value
        else:
            raise UnifiedProtocolError(
                f"相机 {canonical} 是空值（要求 base64 字符串 / JPEG 字节）", field="views")
    return out


def _instruction(value: str) -> str | list[str]:
    """服务端接受字符串或长度 1 的数组；空指令是非法入参。"""
    text = str(value or "").strip()
    if not text:
        raise UnifiedProtocolError("instruction 不能为空", field="instruction")
    return text


def _finite_list(name: str, values: Sequence[Any], length: int) -> list[float]:
    if not isinstance(values, (list, tuple)) or len(values) != length:
        raise UnifiedProtocolError(
            f"{name} 必须是长度 {length} 的数组（收到 {type(values).__name__}）", field=name)
    out = []
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise UnifiedProtocolError(f"{name} 含非数值元素：{item!r}", field=name)
        value = float(item)
        if not math.isfinite(value):
            raise UnifiedProtocolError(f"{name} 含非有限值：{item!r}", field=name)
        out.append(value)
    return out


def _quaternion_to_euler_xyz(quaternion: Sequence[float]) -> list[float]:
    """xyzw 四元数 -> euler(rx,ry,rz)。

    统一服务 state.rotation 是 euler，平台内部 end_pose 是四元数——跨边界必须显式
    转换，否则 q.x 会被当 rx 发出去（数值上"看起来合法"但完全错）。
    """
    x, y, z, w = (float(v) for v in quaternion)
    norm = math.sqrt(x * x + y * y + z * z + w * w)
    if not math.isfinite(norm) or norm <= 0:
        raise UnifiedProtocolError("state 里的四元数非法（模长为 0 或非有限）", field="state")
    x, y, z, w = x / norm, y / norm, z / norm, w / norm
    return [
        math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y)),
        math.asin(max(-1.0, min(1.0, 2 * (w * y - z * x)))),
        math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z)),
    ]


def _split_pose(name: str, values: Sequence[Any]) -> dict[str, Any]:
    """[x,y,z,rx,ry,rz,grip] -> 服务端接受的 follow_*_{position,rotation,gripper}。

    平台内部 14 维动作块就是 xyz+rpy+gripper（与设备契约一致），而统一服务在
    state 侧读的是 position/rotation/gripper 三组键——这里是**键名映射**，
    不是单位或坐标系转换（两边都是 m / rad / 绝对末端位姿）。
    """
    pose = _finite_list(name, values, 7)
    return {
        "position": pose[:3],
        "rotation": pose[3:6],
        "gripper": pose[6],
    }


def encode_observation(
    *,
    state: Mapping[str, Any],
    views: Mapping[str, Any],
    instruction: str,
    policy_mode: str | None = None,
    flow_init_noise: Any = None,
    use_rtc: bool = False,
    prev_action_chunk: Any = None,
    inference_delay: int | None = None,
    num_flow_steps: int | None = None,
    rtc_mode: str | None = None,
) -> dict[str, Any]:
    """平台内部观测 -> 统一服务入参（**只发服务端真读的字段**）。

    `state` 期望是平台内部的双臂字典 {left: {pose/joints/gripper}, right: {...}}
    或已是 [x,y,z,rx,ry,rz,grip] 的 7 维序列；两种都接受，其余形状显式报错。
    """
    payload: dict[str, Any] = {}

    # ---- state：26 维里本平台只发 20 维（双臂位姿 12 + 夹爪 2 + 其余省略）
    state_out: dict[str, Any] = {}
    for side, key in (("left", "follow_left"), ("right", "follow_right")):
        raw = (state or {}).get(side)
        if raw is None:
            # 兼容：直接给 follow1_pos / follow2_pos 的扁平形式
            flat = (state or {}).get(f"follow{1 if side == "left" else 2}_pos")
            if flat is None:
                raise UnifiedProtocolError(
                    f"state 缺少 {side} 臂状态（{key}_position/_rotation/_gripper）", field="state")
            parts = _split_pose(f"state.{side}", flat)
        else:
            if isinstance(raw, Mapping):
                gripper = raw.get("gripper")
                pose = None
                if "end_pose" in raw:
                    # 平台内部形状：end_pose 是 7 维 xyz+**quat**。统一服务的 rotation
                    # 明确是 euler(rx,ry,rz)，不能把四元数当角度发出去。
                    quat_pose = _finite_list(f"state.{side}.end_pose", raw["end_pose"], 7)
                    pose = quat_pose[:3] + _quaternion_to_euler_xyz(quat_pose[3:])
                elif raw.get("pose") is not None:
                    pose = _finite_list(f"state.{side}.pose", raw["pose"], 7)
                if pose is None or gripper is None:
                    raise UnifiedProtocolError(
                        f"state.{side} 需要 pose(7 维 euler) 或 end_pose(7 维 xyz+quat)，外加 gripper",
                        field="state")
                parts = {"position": pose[:3], "rotation": pose[3:6],
                         "gripper": _finite_list(f"state.{side}.gripper", [gripper], 1)[0]}
            else:
                parts = _split_pose(f"state.{side}", raw)
        state_out[f"{key}_position"] = parts["position"]
        state_out[f"{key}_rotation"] = parts["rotation"]
        state_out[f"{key}_gripper"] = parts["gripper"]
    payload["state"] = state_out
    payload["views"] = _b64_images(views or {})
    payload["instruction"] = _instruction(instruction)

    if policy_mode:
        payload["policy_mode"] = str(policy_mode)
    if flow_init_noise is not None:
        payload["flow_init_noise"] = flow_init_noise
    if num_flow_steps is not None:
        payload["num_flow_steps"] = int(num_flow_steps)

    # ---- RTC：要么三项齐全，要么一项都不给。半套直接报错，不退化成非 RTC。
    rtc_given = {"use_rtc": use_rtc, "prev_action_chunk": prev_action_chunk,
                 "inference_delay": inference_delay}
    if use_rtc:
        if prev_action_chunk is None or inference_delay is None:
            raise UnifiedProtocolError(
                "use_rtc 需要同时给 prev_action_chunk([N,14]) 与 inference_delay",
                field="use_rtc")
        if rtc_mode is not None and rtc_mode not in ("training_time", "inference_time"):
            raise UnifiedProtocolError(
                f"rtc_mode 只能是 training_time / inference_time，收到 {rtc_mode!r}",
                field="rtc_mode")
        rows = prev_action_chunk
        if not isinstance(rows, (list, tuple)) or not rows:
            raise UnifiedProtocolError("prev_action_chunk 必须是非空 [[...14], ...]",
                                        field="prev_action_chunk")
        for index, row in enumerate(rows):
            _finite_list(f"prev_action_chunk[{index}]", row, 14)
        payload["use_rtc"] = True
        payload["prev_action_chunk"] = [list(map(float, row)) for row in rows]
        payload["inference_delay"] = int(inference_delay)
        if rtc_mode:
            payload["rtc_mode"] = str(rtc_mode)
    else:
        # 显式送 false：服务端据此不读 RTC 字段（不给 None 混淆）
        payload["use_rtc"] = False
        if prev_action_chunk is not None or inference_delay is not None:
            raise UnifiedProtocolError(
                "给了 prev_action_chunk/inference_delay 但 use_rtc=false —— 语义矛盾",
                field="use_rtc")
    return payload

# ---------------------------------------------------------------------------
# 回包解码：统一服务出参 -> 平台 14 维动作块
# ---------------------------------------------------------------------------


def _matrix7(name: str, values: Any) -> list[list[float]]:
    """[[x,y,z,rx,ry,rz,grip], ...] -> list[list[float]]，逐行校验。"""
    if not isinstance(values, (list, tuple)) or not values:
        raise UnifiedProtocolError(f"{name} 必须是非空 [[...7], ...]", field=name)
    rows: list[list[float]] = []
    for index, row in enumerate(values):
        if hasattr(row, "tolist"):
            row = row.tolist()  # numpy 数组（msgpack_numpy 解码后）
        rows.append(_finite_list(f"{name}[{index}]", row, 7))
    return rows


def decode_response(response: Mapping[str, Any]) -> dict[str, Any]:
    """统一服务回包 -> {left: [[7]...], right: [[7]...], timing, usage, meta}。

    只认契约里写明的键；缺了就报错。`predict_action_norm` 是 26 维归一化输出，
    **不能**当动作下发（它含底盘/升降/头部，且是归一化空间），这里只透传不解释。
    """
    if not isinstance(response, Mapping):
        raise UnifiedProtocolError(
            f"回包必须是 msgpack 字典，收到 {type(response).__name__}")
    left = _matrix7(UNIFIED_LEFT_KEY, response.get(UNIFIED_LEFT_KEY))
    right = _matrix7(UNIFIED_RIGHT_KEY, response.get(UNIFIED_RIGHT_KEY))
    if len(left) != len(right):
        raise UnifiedProtocolError(
            f"两臂动作步数不一致：left={len(left)} right={len(right)}")

    # 首行回显检测：如果第 0 行与第 1 行差异极小而之后才变化，多半是回显；
    # 这里只**记录**不做判断（丢弃与否由 skip_first_step 决定，见 to_action_chunk）。
    echo_like = False
    if len(left) > 1:
        same = all(abs(a - b) < 1e-9 for a, b in zip(left[0], left[1]))
        echo_like = same

    out: dict[str, Any] = {"left": left, "right": right, "echo_like": echo_like}
    timing = response.get("server_timing")
    if isinstance(timing, Mapping):
        out["timing"] = {k: timing.get(k) for k in
                         ("infer_ms", "t_recv", "t_send", "prev_total_ms")
                         if timing.get(k) is not None}
    usage = response.get("usage")
    if isinstance(usage, Mapping):
        out["usage"] = {k: usage.get(k) for k in
                        ("input_tokens", "output_tokens", "total_tokens")
                        if usage.get(k) is not None}
    meta = response.get("metainfo_echo")
    if isinstance(meta, Mapping):
        out["metainfo"] = dict(meta)
    norm = response.get("predict_action_norm")
    if norm is not None:
        # 原样保留供排查：26 维归一化空间，不是可下发的动作。
        out["predict_action_norm"] = norm
    action_pred = response.get("action_pred")
    if action_pred is not None:
        rows = action_pred.tolist() if hasattr(action_pred, "tolist") else action_pred
        out["action_pred"] = [_finite_list(f"action_pred[{i}]", row, 14)
                              for i, row in enumerate(rows)]
    return out


def to_action_chunk(decoded: Mapping[str, Any], *, skip_first_step: bool = True,
                    max_action_steps: int = 256) -> list[list[float]]:
    """两臂 7 维 -> 平台 14 维动作块（左 7 + 右 7），与 harrix 输出逐位一致。"""
    left = list(decoded["left"])
    right = list(decoded["right"])
    if skip_first_step and len(left) > 1:
        left = left[1:]
        right = right[1:]
    if not left:
        raise UnifiedProtocolError("动作块为空（skip_first_step 后无剩余步）")
    if len(left) > int(max_action_steps):
        raise UnifiedProtocolError(
            f"动作块 {len(left)} 步，超过上限 {max_action_steps}")
    return [lrow + rrow for lrow, rrow in zip(left, right)]
